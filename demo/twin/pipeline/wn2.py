"""WeatherNext 2 (Google DeepMind / Google Research) precipitation for Ecuador, read straight from the Zarr store.

64 ensemble members, 0.25°, total_precipitation_6hr out to 360 h. Each chunk is one global field (one member, one step),
so a run is ~13 GB of chunks: read them in parallel from inside Google Cloud (same US multi-region, no egress) and keep
only the Ecuador window. Returns arrays shaped like pipeline.read_ens() so the same area / grid code applies.

Data terms: forecasts for future times are "Real-Time Experimental Data" (GDM terms of use: internal use; sharing only as
non-retrievable value-added products or via controlled distribution); anything about times > 1 h ago is CC BY 4.0.
Attribution: © 2024-6 Google LLC, WeatherNext 2. https://storage.googleapis.com/weathernext-public/terms-of-use.pdf
"""
import concurrent.futures as cf, datetime as dt, json
import numpy as np, numcodecs
from google.cloud import storage
from pipeline import LAT_N, LAT_S, LON_W, LON_E, DAYS

BUCKET, ROOT = 'weathernext', 'weathernext_2_0_0/zarr/2025_to_present/'
MEMBERS, STEPS6 = 64, 4 * DAYS          # 6-hour steps needed to reach 360 h
_blosc = numcodecs.Blosc()


def run_prefix(init):
    return f'{ROOT}{init:%Y%m%d_%H}hr_01_preds/predictions.zarr/'


def available(client, init):
    """True when the run is complete (its last precipitation chunk exists)."""
    return client.bucket(BUCKET).blob(run_prefix(init) + f'total_precipitation_6hr/{MEMBERS - 1}.{STEPS6 - 1}.0.0').exists()


def latest(client, before=None):
    """Most recent complete run at or before `before` (UTC), checking 00/06/12/18Z backwards over two days."""
    t = (before or dt.datetime.now(dt.timezone.utc)).replace(minute=0, second=0, microsecond=0)
    t -= dt.timedelta(hours=t.hour % 6)
    for k in range(8):
        cand = t - dt.timedelta(hours=6 * k)
        if available(client, cand): return cand
    return None


def fetch(init, workdir=None):
    """sources.SOURCES entry: same init as the IFS run."""
    return read(init)


def read(init, client=None, workers=32):
    """Return init, lat (descending), lon, steps (h, 0..360 every 24) and cumulative tp[member, step, lat, lon] in metres."""
    client = client or storage.Client()
    from requests.adapters import HTTPAdapter
    client._http.mount('https://', HTTPAdapter(pool_connections=workers, pool_maxsize=workers))   # one connection per thread
    b = client.bucket(BUCKET); pre = run_prefix(init)
    dec = lambda name: _blosc.decode(b.blob(pre + name).download_as_bytes())
    lat = np.frombuffer(dec('lat/0'), '<f4'); lon = np.frombuffer(dec('lon/0'), '<f4')
    hours = np.frombuffer(dec('time/0'), '<i8')
    lon180 = (lon + 180) % 360 - 180
    rows = np.where((lat >= LAT_S) & (lat <= LAT_N))[0]; cols = np.where((lon180 >= LON_W) & (lon180 <= LON_E))[0]
    nlat, nlon = len(lat), len(lon)
    out = np.zeros((MEMBERS, STEPS6, len(rows), len(cols)), 'float32')

    def one(ms):
        m, s = ms
        a = np.frombuffer(dec(f'total_precipitation_6hr/{m}.{s}.0.0'), '<f4').reshape(nlat, nlon)
        out[m, s] = np.nan_to_num(a[np.ix_(rows, cols)])
    with cf.ThreadPoolExecutor(workers) as ex:
        list(ex.map(one, [(m, s) for m in range(MEMBERS) for s in range(STEPS6)]))

    assert hours[STEPS6 - 1] == 24 * DAYS, hours[:STEPS6]
    cum = np.concatenate([np.zeros_like(out[:, :1]), np.cumsum(out, axis=1)], axis=1)     # 0, 6, 12 … 360 h
    tp = cum[:, ::4]                                                                          # 0, 24 … 360 h
    lat_c, lon_c = lat[rows][::-1], lon180[cols]                                              # descending lat like ECMWF
    tp = tp[:, :, ::-1, :]
    order = np.argsort(lon_c); tp, lon_c = tp[..., order], lon_c[order]
    steps = list(range(0, 24 * DAYS + 1, 24))
    print(f'WeatherNext 2: {MEMBERS} members, steps 0–{steps[-1]} h, grid {len(lat_c)}×{len(lon_c)}, init {init:%Y-%m-%d %HZ}')
    return init, lat_c.astype(float), lon_c.astype(float), steps, tp
