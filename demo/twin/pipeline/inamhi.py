"""INAMHI open data: hourly rain at the telemetry stations (API BANADIH), archived in BigQuery and published for the twin.

  python pipeline/inamhi.py --project <PROJECT> [--bucket <BUCKET>]

The API only returns the last 12 hours, so this runs every 3 hours (Cloud Run Job gde-nino-inamhi): every reading is
appended to ectwin_commons.inamhi_lluvia_horaria (duplicates removed when reading) and the stations with their 1/3/12/24 h
rain go to gs://<BUCKET>/twin/inamhi/estaciones.json, which the twin reads. Source: INAMHI, https://apis.inamhi.gob.ec
Once a day it also reads the daily rain of every operating weather station, manual ones included (datos/diarios, up to
90 days back), into ectwin_commons.inamhi_lluvia_diaria: the ground truth for verifying the forecasts.
Field names follow the API as of December 2026 (valor_1h; the older 1h is still accepted).
"""
import argparse, concurrent.futures as cf, datetime as dt, json, pathlib, time
import requests

API = 'https://apis.inamhi.gob.ec/api/v1'
RAIN = '017140801h'                  # hourly precipitation (mm)
OUT = pathlib.Path(__file__).parent / 'out'
SCHEMA = 'fetched_at:TIMESTAMP,id_estacion:INTEGER,codigo:STRING,obs_time:TIMESTAMP,rain_mm:FLOAT,quality:INTEGER'
DAILY = '017140801d'                 # daily precipitation (mm)
DSCHEMA = 'fetched_at:TIMESTAMP,id_estacion:INTEGER,codigo:STRING,obs_date:DATE,rain_mm:FLOAT,quality:INTEGER,raw:STRING'


def get(path, params, tries=3):
    for k in range(tries):
        try:
            r = requests.get(f'{API}/{path}/', params=params, timeout=60); r.raise_for_status(); return r.json()
        except Exception:
            if k == tries - 1: raise
            time.sleep(3 * (k + 1))


GEO = 'https://geoservicios.inamhi.gob.ec/geoserver'


def wrf_times():
    """Valid times of the INAMHI WRF 24 h rain forecast (WMS time dimension), so the twin asks for the matching day."""
    import re
    try:
        t = requests.get(f'{GEO}/inamhi/wrf_24h_precipitacion/ows', params={'service': 'WMS', 'version': '1.3.0', 'request': 'GetCapabilities'}, timeout=60).text
        m = re.search(r'<Dimension name="time"[^>]*>([^<]+)', t)
        return m.group(1).split(',') if m else []
    except Exception as e:
        print('WRF times:', type(e).__name__); return []


MESES = ['enero', 'febrero', 'marzo', 'abril', 'mayo', 'junio', 'julio', 'agosto', 'septiembre', 'octubre', 'noviembre', 'diciembre']


def legend(layer):
    """Colour map of a raster layer (GetLegendGraphic JSON): [[value, colour], ...]."""
    try:
        j = requests.get(f'{GEO}/ows', params={'service': 'WMS', 'version': '1.1.1', 'request': 'GetLegendGraphic', 'format': 'application/json', 'layer': layer}, timeout=90).json()
        sym = j['Legend'][0]['rules'][0]['symbolizers'][0]['Raster']['colormap']['entries']
        return [[float(e['quantity']), e['color']] for e in sym]
    except Exception as e:
        print('legend', layer, type(e).__name__); return []


def all_stations():
    return get('estaciones', {'captores': '*'})['datos']


def value(d, *keys):
    """First present value among the API's field names (they changed in Nov 2026: 1h -> valor_1h)."""
    for k in keys:
        if d.get(k) is not None: return d[k]
    return None


def daily_rain(bq, table, catalogue, now):
    """Daily rain of operating weather stations, once a day (when the newest fetch is older than 20 h)."""
    from google.cloud import bigquery
    try: last = list(bq.query(f'SELECT MAX(fetched_at) t FROM `{table}`').result())[0].t
    except Exception: last = None                                 # table not created yet
    if last and (now - last).total_seconds() < 20 * 3600: return
    days = 15 if last else 90                                     # first fill: as far back as the API allows
    st = [s for s in catalogue if s['categoria'] != 'HIDROLOGICA' and s['estado_estacion'] in ('OPERATIVA', 'PARCIALMENTE OPERATIVA')]
    probe = get('datos/diarios', {'id_estacion': st[0]['id_estacion'], 'nemonico': DAILY, 'dias': days}) if st else {}
    if probe.get('status') == 'error':
        print('INAMHI daily data unavailable:', probe.get('code'), probe.get('message')); return
    def one(s):
        try: return s, get('datos/diarios', {'id_estacion': s['id_estacion'], 'nemonico': DAILY, 'dias': days}).get('datos') or []
        except Exception: return s, []
    with cf.ThreadPoolExecutor(4) as ex: res = list(ex.map(one, st))
    rows = [{'fetched_at': now.isoformat(), 'id_estacion': s['id_estacion'], 'codigo': s['codigo'], 'obs_date': str(d.get('fecha_toma_dato', ''))[:10],
             'rain_mm': value(d, 'valor_1d', 'valor_24h', 'valor_diario', 'valor', '1d'), 'quality': value(d, 'nivel_calidad_1d', 'nivel_calidad', 'nivel_calidad_24h'),
             'raw': json.dumps(d, ensure_ascii=False)} for s, ds in res for d in ds if d.get('fecha_toma_dato')]
    print(f'INAMHI daily: {len(st)} operating weather stations, {sum(1 for _, d in res if d)} with data, {len(rows)} station-days ({days} days back)')
    if rows:
        cfg = bigquery.LoadJobConfig(source_format='NEWLINE_DELIMITED_JSON', write_disposition='WRITE_APPEND',
                                     schema=[bigquery.SchemaField(*c.split(':')) for c in DSCHEMA.split(',')])
        bq.load_table_from_json(rows, table, job_config=cfg).result()


def hourly(s):
    try: return s, get('datos/horarios', {'id_estacion': s['id_estacion'], 'nemonico': RAIN}).get('datos', [])
    except Exception as e:
        print(f"{s['codigo']}: {type(e).__name__}"); return s, None


def main():
    ap = argparse.ArgumentParser(); ap.add_argument('--project', required=True); ap.add_argument('--bucket'); a = ap.parse_args()
    from google.cloud import bigquery
    now = dt.datetime.now(dt.timezone.utc)
    catalogue = all_stations()
    st = [s for s in catalogue if s['estado_transmision'] == 'TRANSMITIENDO']
    with cf.ThreadPoolExecutor(6) as ex: res = list(ex.map(hourly, st))      # gentle on the INAMHI server
    rows = [{'fetched_at': now.isoformat(), 'id_estacion': s['id_estacion'], 'codigo': s['codigo'], 'obs_time': d['fecha_toma_dato'],
             'rain_mm': value(d, 'valor_1h', '1h'), 'quality': d.get('nivel_calidad_1h')} for s, ds in res if ds for d in ds if value(d, 'valor_1h', '1h') is not None]
    print(f'INAMHI: {len({x["codigo"] for x in st})} stations transmitting ({len(st)} ids), {sum(1 for _, d in res if d)} with rain data, {len(rows)} hourly readings')

    bq = bigquery.Client(project=a.project); table = f'{a.project}.ectwin_commons.inamhi_lluvia_horaria'
    if rows:
        cfg = bigquery.LoadJobConfig(source_format='NEWLINE_DELIMITED_JSON', write_disposition='WRITE_APPEND',
                                     schema=[bigquery.SchemaField(*c.split(':')) for c in SCHEMA.split(',')])
        bq.load_table_from_json(rows, table, job_config=cfg).result()
    # accumulations from the archive (one value per station and hour; latest fetch wins)
    acc = {r['codigo']: dict(r) for r in bq.query(f'''
      WITH h AS (SELECT * FROM `{table}` WHERE obs_time > TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 26 HOUR)
                 QUALIFY ROW_NUMBER() OVER (PARTITION BY codigo, obs_time ORDER BY fetched_at DESC) = 1),
           last AS (SELECT codigo, MAX(obs_time) t FROM h GROUP BY codigo)
      SELECT h.codigo, MAX(last.t) last_obs, COUNT(*) n24,
        SUM(IF(h.obs_time > TIMESTAMP_SUB(last.t, INTERVAL 1 HOUR), rain_mm, 0)) r1,
        SUM(IF(h.obs_time > TIMESTAMP_SUB(last.t, INTERVAL 3 HOUR), rain_mm, 0)) r3,
        SUM(IF(h.obs_time > TIMESTAMP_SUB(last.t, INTERVAL 12 HOUR), rain_mm, 0)) r12,
        SUM(IF(h.obs_time > TIMESTAMP_SUB(last.t, INTERVAL 24 HOUR), rain_mm, 0)) r24,
        ARRAY_AGG(STRUCT(FORMAT_TIMESTAMP('%FT%H:00Z', h.obs_time) AS t, rain_mm AS mm) ORDER BY h.obs_time) serie
      FROM h JOIN last USING (codigo) WHERE h.obs_time > TIMESTAMP_SUB(last.t, INTERVAL 24 HOUR) GROUP BY h.codigo''').result()}
    out, seen = [], set()
    for s, ds in sorted(res, key=lambda x: not x[1]):          # the catalogue lists some stations twice (two ids, same code)
        if s['codigo'] in seen: continue
        seen.add(s['codigo']); r = acc.get(s['codigo'])
        out.append({'codigo': s['codigo'], 'nombre': s['punto_obs'].title(), 'tipo': s['categoria'].lower(), 'lat': s['latitud'], 'lon': s['longitud'],
                    'alt': s['altitud'], 'lluvia': bool(r), 'ultima': r['last_obs'].isoformat() if r else None, 'horas': r['n24'] if r else 0,
                    **({k: round(r[k], 1) for k in ('r1', 'r3', 'r12', 'r24')} if r else {}),
                    'serie': [{'t': x['t'], 'mm': x['mm']} for x in r['serie']] if r else []})
    doc = {'generado': now.isoformat(timespec='seconds'), 'fuente': 'INAMHI · API BANADIH (datos abiertos), estaciones en tiempo real',
           'wms': GEO + '/ows', 'wrf_times': wrf_times(),
           'leyendas': {'wrf': legend('inamhi:wrf_24h_precipitacion'), **{m: legend(f'geonode:{m}1985_2015') for m in {MESES[now.month - 1], MESES[now.month % 12]}}},
           'n_transmitiendo': len(seen), 'n_con_lluvia': sum(1 for o in out if o['lluvia']), 'estaciones': out}
    OUT.mkdir(exist_ok=True); p = OUT / 'inamhi_estaciones.json'
    p.write_text(json.dumps(doc, ensure_ascii=False, separators=(',', ':')))
    if a.bucket:
        from google.cloud import storage
        b = storage.Client(project=a.project).bucket(a.bucket).blob('twin/inamhi/estaciones.json'); b.cache_control = 'no-cache'
        b.upload_from_filename(p, content_type='application/json')
    try: daily_rain(bq, f'{a.project}.ectwin_commons.inamhi_lluvia_diaria', catalogue, now)
    except Exception as e: print('INAMHI daily skipped:', type(e).__name__, e)     # never costs the hourly layer
    wet = sorted([o for o in out if o.get('r24')], key=lambda o: -o['r24'])[:5]
    print(f"published {doc['n_con_lluvia']} stations · wettest 24 h: " + ', '.join(f"{o['nombre']} {o['r24']} mm" for o in wet))


if __name__ == '__main__':
    main()
