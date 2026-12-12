"""Verify stored ECMWF ENS area forecasts against CHIRPS v3 preliminary daily rain.

  .venv/bin/python verify.py --project <PROJECT> [--init 2026-10-01T12:00] [--reuse previous/verification.json]

CHIRPS days are UTC calendar days. A 00Z run's lead d is exactly the UTC day init + d - 1; a 12Z run's window (12Z->12Z)
is approximated as 0.5 * CHIRPS(init day + d - 1) + 0.5 * CHIRPS(init day + d).
Scores per level (canton, parroquia) and threshold: Brier score and skill vs the sample base rate, reliability,
hits / misses / false alarms at P >= 0.5, and bias / MAE / correlation of the forecast median vs observed rain.
Every source in area_exceedance is verified (ECMWF IFS ENS, AIFS ENS, NOAA GEFS, WeatherNext 2 and their blend). Each run also gets a shadow calibration
(calibrate.py) fitted only on pairs observed before it was issued, so its scores are out of sample.
"""
import argparse, datetime as dt, functools, json, pathlib, resource, sys, tempfile, time
import numpy as np, rasterio, requests
from rasterio.windows import from_bounds
from pipeline import inside, GEO, OUT, LAT_N, LAT_S, LON_W, LON_E
import calibrate

CHIRPS = 'https://data.chc.ucsb.edu/products/CHIRPS/v3.0/daily/prelim/sat/{y}/chirps-v3.0.prelim.{y}.{m:02d}.{d:02d}.tif'
CACHE = pathlib.Path(__file__).parent / 'data' / 'chirps'
THRS = [20, 30, 50]
WINDOW = 'v2'                                       # observation windows: v2 = exact UTC day for 00Z runs (v1 used the 12Z approximation)
RUNS_DIR = OUT / 'verif_runs'                       # compact per-run files (with parishes) for the page; verification.json keeps cantons only


class NotYet(Exception): pass
_missing = set()


def valid_days(t0, L):
    """UTC days (and weights) that make up lead L of a run issued at t0."""
    d = t0.date() + dt.timedelta(days=L - 1)
    return [(d, 1.0)] if t0.hour == 0 else [(d, .5), (d + dt.timedelta(days=1), .5)]


BINS = [0, .1, .3, .5, .7, 1.0001]


def chirps_day(day):
    CACHE.mkdir(parents=True, exist_ok=True)
    f = CACHE / f'{day:%Y%m%d}.npy'
    if f.exists(): return np.load(f)
    if day in _missing: raise NotYet(day)            # already asked in this run
    url = CHIRPS.format(y=day.year, m=day.month, d=day.day)
    for k in range(5):                                # one plain download per day; back off when the server rate-limits
        try: r = requests.get(url, timeout=180)
        except requests.RequestException:
            if k == 4: raise
            time.sleep(20 * (k + 1)); continue
        # the server answers 404, or lately 403, for a day it has not published; a 403 on an older day is a real refusal
        if r.status_code == 404 or (r.status_code == 403 and (dt.datetime.now(dt.timezone.utc).date() - day).days <= 20):
            print(f'CHIRPS {day}: not published yet (HTTP {r.status_code})'); _missing.add(day); raise NotYet(day)
        if r.status_code in (429, 500, 502, 503, 504) and k < 4: time.sleep(int(r.headers.get('Retry-After') or 0) or 20 * (k + 1)); continue
        r.raise_for_status(); break
    with tempfile.NamedTemporaryFile(suffix='.tif') as tmp:
        tmp.write(r.content); tmp.flush()
        with rasterio.open(tmp.name) as src:
            w = from_bounds(LON_W, LAT_S, LON_E, LAT_N, src.transform)
            a = src.read(1, window=w).astype('float32'); a[a < 0] = np.nan
            tr = src.window_transform(w)
    np.save(f, a); np.save(CACHE / 'transform.npy', np.array(tr)[:6])
    return a


@functools.lru_cache(maxsize=4)                        # same masks for every run
def area_masks(level_file, shape):
    tr = np.load(CACHE / 'transform.npy')            # a, b, c, d, e, f of the Ecuador window
    lon = tr[2] + (np.arange(shape[1]) + .5) * tr[0]; lat = tr[5] + (np.arange(shape[0]) + .5) * tr[4]
    gx, gy = np.meshgrid(lon, lat); out = {}
    for f in json.load(open(GEO / level_file))['features']:
        g = f['geometry']; pts = np.concatenate([np.asarray(r) for poly in ([g['coordinates']] if g['type'] == 'Polygon' else g['coordinates']) for r in poly[:1]])
        (x0, y0), (x1, y1) = pts.min(0), pts.max(0)
        sel = (gx >= x0) & (gx <= x1) & (gy >= y0) & (gy <= y1)
        m = np.zeros(shape, bool); m[sel] = inside(gx[sel], gy[sel], g)
        if not m.any():                              # very small area: nearest CHIRPS cell to its centre
            m[np.abs(lat - (y0 + y1) / 2).argmin(), np.abs(lon - (x0 + x1) / 2).argmin()] = True
        out[f['properties']['code']] = m
    return out


def bq(project, sql):
    from google.cloud import bigquery
    return [dict(r) for r in bigquery.Client(project=project).query(sql).result()]


def scores(p, o_mm, med, thr, cut=.5):
    o = (o_mm > thr).astype(float); n = len(o); base = o.mean()
    bs = float(np.mean((p - o) ** 2)); bs_ref = float(base * (1 - base))
    rel = []
    for lo, hi in zip(BINS[:-1], BINS[1:]):
        k = (p >= lo) & (p < hi)
        if k.any(): rel.append({'bin': f'{lo:.1f}–{min(hi, 1):.1f}', 'n': int(k.sum()), 'p_mean': round(float(p[k].mean()), 3), 'obs_freq': round(float(o[k].mean()), 3)})
    yes = p >= cut                                     # alert cut-off: 50 % raw, 30 % calibrated
    hits, misses, fa = int((yes & (o == 1)).sum()), int((~yes & (o == 1)).sum()), int((yes & (o == 0)).sum())
    return {'threshold_mm': thr, 'n': n, 'observed_rate': round(float(base), 3), 'mean_forecast_p': round(float(p.mean()), 3),
            'brier': round(bs, 4), 'brier_ref': round(bs_ref, 4), 'bss': round(1 - bs / bs_ref, 3) if bs_ref > 0 else None,
            'hits': hits, 'misses': misses, 'false_alarms': fa,
            'pod': round(hits / (hits + misses), 3) if hits + misses else None, 'far': round(fa / (hits + fa), 3) if hits + fa else None,
            'reliability': rel}


def main():
    ap = argparse.ArgumentParser(); ap.add_argument('--project', required=True); ap.add_argument('--init')
    ap.add_argument('--reuse', help='previous verification.json: runs already verified for all 15 days are copied, not recomputed'); a = ap.parse_args()
    where = f'WHERE init_time = TIMESTAMP("{a.init}:00+00")' if a.init else ''
    todo = [(r['t'], r['source']) for r in bq(a.project, f'SELECT DISTINCT FORMAT_TIMESTAMP("%FT%R", init_time) AS t, source FROM ectwin_commons.area_exceedance {where} ORDER BY t')]
    done = {}
    if a.reuse and pathlib.Path(a.reuse).exists():
        done = {(r['init'], r.get('source', 'ecmwf_ifs_ens')): r for r in json.loads(pathlib.Path(a.reuse).read_text())['runs']
                if len(r['leads']) == 15 and r.get('window') == WINDOW and r['levels']['canton'].get('calibrated', {}).get('cut') == calibrate.CUT}
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    for f in RUNS_DIR.glob('*.json'): f.unlink()
    runs, models, gates = [], {}, {}
    for source in sorted({s for _, s in todo}):
        mine = []
        for init, _ in [x for x in todo if x[1] == source]:
            r = done.get((init, source))
            if not r:
                r = verify_run(a.project, init, source)
                if r:
                    calibrate_run(r, mine)
                    (RUNS_DIR / run_file(r)).write_text(json.dumps(page_run(r), ensure_ascii=False, separators=(',', ':')))
                    r['levels']['parroquia'].pop('areas', None)     # parish pairs live only in the per-run file
            if r: mine.append(r)
        runs += mine
        today = dt.datetime.now(dt.timezone.utc).date()
        models[source] = calibrate.fit(train_pairs(mine, today - dt.timedelta(days=2)))
        gates[source] = gate(mine)
    runs.sort(key=lambda r: (r['init'], r['source']))
    # one file for the verification page: every verified run, newest first, and the calibration that would apply today
    (OUT / 'verification.json').write_text(json.dumps({'generated': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'), 'runs': runs[::-1],
                                                       'calibration': models, 'gate': gates}, ensure_ascii=False, separators=(',', ':')))
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 ** 2 if sys.platform == 'darwin' else 1024)
    files = sum(f.stat().st_size for f in RUNS_DIR.glob('*.json')) / 1024 ** 2
    print('wrote', OUT / 'verification.json', f'({len(runs)} runs) · peak memory {peak:.0f} MB · run files {files:.0f} MB')


def page_run(r):
    """What the verification page needs of one run: area records as columns instead of one object per area and day.
    On Cloud Run the job's disk is memory, so these files have to stay small."""
    out = {k: r[k] for k in ('init', 'source', 'window', 'leads')} | {'levels': {}}
    for lv, v in r['levels'].items():
        rows = v['areas']; codes = sorted({x['code'] for x in rows}); at = {c: i for i, c in enumerate(codes)}
        keys = [k for k in rows[0] if k != 'code'] if rows else []
        out['levels'][lv] = {'calibrated': {'active': bool(v.get('calibrated', {}).get('active'))}, 'codes': codes,
                             'cols': {'code': [at[x['code']] for x in rows], **{k: [x[k] for x in rows] for k in keys}}}
    return out


def run_file(r): return f"{r['source']}_{r['init'].replace(':', '')}.json"


def gate(runs):
    """Approval rule for switching the twin to calibrated probabilities, on out-of-sample canton pairs only:
    calibrated (alert at 30 %) must beat raw (alert at 50 %) in Brier skill, must not lower detection (POD),
    and the evidence must include at least GATE_EVENTS observed events, at each threshold that has enough events.
    Passing makes it eligible; switching it on still needs the administrator's approval."""
    rows = [x for r in runs if r['levels']['canton'].get('calibrated', {}).get('active') for x in r['levels']['canton']['areas']]
    out = {'n_pairs': len(rows), 'runs': sum(1 for r in runs if r['levels']['canton'].get('calibrated', {}).get('active')), 'cut': calibrate.CUT, 'thresholds': []}
    if not rows: return out | {'passes': False, 'reason': 'Aún no hay pronósticos calibrados con días observados'}
    O = np.array([x['obs'] for x in rows]); M = np.array([x['med'] for x in rows])
    for t in (20, 30):
        raw = scores(np.array([x[f'p{t}'] for x in rows]), O, M, t, .5)
        cal = scores(np.array([x[f'cp{t}'] for x in rows]), O, M, t, calibrate.CUT)
        ev = raw['hits'] + raw['misses']
        out['thresholds'].append({'threshold_mm': t, 'events': ev, 'enough': ev >= calibrate.GATE_EVENTS,
                                  'bss_raw': raw['bss'], 'bss_cal': cal['bss'], 'pod_raw': raw['pod'], 'pod_cal': cal['pod'], 'far_raw': raw['far'], 'far_cal': cal['far'],
                                  'ok': ev >= calibrate.GATE_EVENTS and (cal['bss'] or -9) > (raw['bss'] or -9) and (cal['pod'] or 0) >= (raw['pod'] or 0)})
    judged = [g for g in out['thresholds'] if g['enough']]
    out['passes'] = bool(judged) and all(g['ok'] for g in judged)
    out['reason'] = ('Cumple: mejora la habilidad sin perder detección' if out['passes'] else
                     f'Faltan eventos observados (mínimo {calibrate.GATE_EVENTS})' if not judged else
                     'No cumple: ' + '; '.join(f">{g['threshold_mm']} mm " + ('baja la detección' if (g['pod_cal'] or 0) < (g['pod_raw'] or 0) else 'no mejora la habilidad') for g in judged if not g['ok']))
    return out


def train_pairs(runs, until):
    """Canton pairs whose valid day was already observed by `until` (CHIRPS arrives ~2 days late)."""
    out = []
    for r in runs:
        t0 = dt.datetime.fromisoformat(r['init'])
        out += [x for x in r['levels']['canton']['areas'] if valid_days(t0, x['lead'])[-1][0] <= until]
    return out


def calibrate_run(result, earlier):
    """Shadow calibration of one run from earlier runs only, and its scores next to the raw ones."""
    pairs = train_pairs(earlier, dt.date.fromisoformat(result['init'][:10]) - dt.timedelta(days=2))
    model = calibrate.fit(pairs)
    for lv, v in result['levels'].items():
        for x in v['areas']: x.update(calibrate.apply(model, x))
        P = {t: np.array([x[f'cp{t}'] for x in v['areas']]) for t in THRS}
        O = np.array([x['obs'] for x in v['areas']]); M = np.array([x['cmed'] for x in v['areas']])
        v['calibrated'] = {'n_train': len(pairs), 'groups': len(model), 'active': bool(model),
                           'amount': {'bias_mm': round(float((M - O).mean()), 2), 'mae_mm': round(float(np.abs(M - O).mean()), 2)},
                           'cut': calibrate.CUT, 'by_threshold': [{k: w for k, w in scores(P[t], O, M, t, calibrate.CUT).items() if k != 'reliability'} for t in THRS]}


def verify_run(project, init, source='ecmwf_ifs_ens'):
    t0 = dt.datetime.fromisoformat(init)
    # leads whose observed days are all published (stop at the first missing day)
    leads = []
    for L in range(1, 16):
        try: [chirps_day(d) for d, _ in valid_days(t0, L)]
        except NotYet: break
        except Exception as e: print(f'CHIRPS unavailable for lead {L}: {type(e).__name__}: {e}'); break
        leads.append(L)
    if not leads: print(f'{source} {init}Z: no observed days yet'); return None
    print(f'{source} {init}Z · verifiable leads {leads[0]}–{leads[-1]}')
    obs = {L: sum(w * chirps_day(d) for d, w in valid_days(t0, L)) for L in leads}
    shape = tuple(next(iter(obs.values())).shape)
    rows = bq(project, f'SELECT level, dpa_code, name, lead_day, threshold_mm, probability, median_mm FROM ectwin_commons.area_exceedance '
                         f'WHERE init_time = TIMESTAMP("{init}:00+00") AND source = "{source}" AND level IN ("canton","parroquia") AND lead_day <= {max(leads)} AND threshold_mm IN (20,30,50)')
    fc = {}
    for r in rows: fc[(r['level'], r['dpa_code'], int(r['lead_day']), int(r['threshold_mm']))] = (float(r['probability']), float(r['median_mm']), r['name'])
    result = {'init': init, 'source': source, 'window': WINDOW, 'leads': leads, 'levels': {},
              'observed': 'CHIRPS v3 preliminary daily (0.05°); 00Z runs: lead d = UTC day init + d − 1' + ('' if t0.hour == 0 else '; 12Z windows approximated from two UTC days')}
    for level, gfile in (('canton', 'cantones.json'), ('parroquia', 'parroquias.json')):
        masks = area_masks(gfile, shape)
        P = {t: [] for t in THRS}; O, M, worst, per_area = [], [], [], []
        for code, m in masks.items():
            for L in leads:
                if (level, code, L, 20) not in fc: continue
                o = float(np.nanmean(obs[L][m])); med = fc[(level, code, L, 20)][1]; O.append(o); M.append(med)
                for t in THRS: P[t].append(fc[(level, code, L, t)][0])
                p50 = fc[(level, code, L, 50)][0]
                per_area.append({'code': code, 'lead': L, 'obs': round(o, 1), 'med': med, **{f'p{t}': fc[(level, code, L, t)][0] for t in THRS}})
                if o > 50 and p50 < .2: worst.append({'name': fc[(level, code, L, 20)][2], 'lead': L, 'obs_mm': round(o, 1), 'p_gt50': p50, 'median_mm': med})
        O, M = np.array(O), np.array(M)
        result['levels'][level] = {
            'n_forecasts': int(len(O)),
            'amount': {'obs_mean_mm': round(float(O.mean()), 2), 'fc_median_mean_mm': round(float(M.mean()), 2), 'bias_mm': round(float((M - O).mean()), 2),
                       'mae_mm': round(float(np.abs(M - O).mean()), 2), 'corr': round(float(np.corrcoef(M, O)[0, 1]), 3)},
            'by_threshold': [scores(np.array(P[t]), O, M, t) for t in THRS],
            'big_misses': sorted(worst, key=lambda w: -w['obs_mm'])[:10],
            'by_lead': [dict(lead=L, valid=str(valid_days(t0, L)[0][0] if t0.hour == 0 else valid_days(t0, L)[1][0]), **{k: v for k, v in scores(np.array([r['p20'] for r in per_area if r['lead'] == L]), np.array([r['obs'] for r in per_area if r['lead'] == L]), None, 20).items() if k != 'reliability'},
                             obs_mean_mm=round(float(np.mean([r['obs'] for r in per_area if r['lead'] == L])), 2), fc_median_mean_mm=round(float(np.mean([r['med'] for r in per_area if r['lead'] == L])), 2)) for L in leads],
            'areas': per_area}
    for lv, v in result['levels'].items():
        s20 = v['by_threshold'][0]
        print(f"  {lv}: n={v['n_forecasts']} bias {v['amount']['bias_mm']} mm · corr {v['amount']['corr']} · >20 mm BSS {s20['bss']} POD {s20['pod']} FAR {s20['far']}")
    return result


if __name__ == '__main__':
    main()
