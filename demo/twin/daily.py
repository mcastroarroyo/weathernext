"""Daily run (Cloud Run Job): pipeline -> BigQuery -> twin page and GIS exports -> Cloud Storage, then verification.

The twin is published before the verification step, so a slow or failing verification can never leave the twin on an old
forecast. CHIRPS days already downloaded are kept in gs://$TWIN_BUCKET/cache/chirps/ (the CHIRPS server rate-limits).
The web service reads the published files from gs://$TWIN_BUCKET/twin/ (cached a few minutes), so no rebuild or redeploy is needed.
Env: GCP_PROJECT_ID, TWIN_BUCKET, FLOOD_API_KEY (from Secret Manager; optional).
"""
import json, mimetypes, os, pathlib, shutil, subprocess, sys
from google.cloud import storage

HERE = pathlib.Path(__file__).parent
PROJECT, BUCKET, PREFIX = os.environ['GCP_PROJECT_ID'], os.environ['TWIN_BUCKET'], 'twin/'
OUT = HERE / 'pipeline' / 'out'
CHIRPS = HERE / 'pipeline' / 'data' / 'chirps'
VERIFY_TIMEOUT = int(os.environ.get('VERIFY_TIMEOUT', 7200))       # seconds; the job itself has a longer limit
mimetypes.add_type('application/geo+json', '.geojson')


def run(*args, timeout=None):
    print('$', ' '.join(args), flush=True)
    subprocess.run([sys.executable, *args], cwd=HERE, check=True, timeout=timeout)


def publish(bucket, files):
    for name, path in files.items():
        b = bucket.blob(PREFIX + name); b.cache_control = 'no-cache'
        b.upload_from_filename(path, content_type=mimetypes.guess_type(name)[0] or 'application/octet-stream')


def main():
    bucket = storage.Client(project=PROJECT).bucket(BUCKET)
    OUT.mkdir(parents=True, exist_ok=True); CHIRPS.mkdir(parents=True, exist_ok=True)
    # previous forecast: fallback for river gauges if the GEOGloWS API is down
    old = sorted(bucket.list_blobs(prefix=PREFIX + 'archive/'), key=lambda b: b.name)
    if old: old[-1].download_to_filename(OUT / 'prev_forecast.json')
    run('pipeline/pipeline.py', '--crop', '--bq', PROJECT)

    # 1) the twin, the GIS exports and yesterday's verification, published right away
    prev = OUT / 'prev_verification.json'
    blob = bucket.blob(PREFIX + 'verification.json')
    if blob.exists(): blob.download_to_filename(prev); shutil.copy(prev, OUT / 'verification.json')
    run('build_page.py')
    files = {f'data/{p.name}': p for p in (HERE / 'deploy' / 'data').iterdir() if p.is_file()}
    init = json.loads((OUT / 'forecast.json').read_text())['init']
    files[f'archive/forecast-{init[:13].replace("T", "_")}Z.json'] = OUT / 'forecast.json'
    files['index.html'] = HERE / 'deploy' / 'index.html'
    publish(bucket, files)
    for b in bucket.list_blobs(prefix=PREFIX + 'data/'):
        if b.name[len(PREFIX):] not in files: b.delete()
    print(f'published the twin: {len(files)} files to gs://{BUCKET}/{PREFIX} (forecast {init})', flush=True)

    # 2) verification: runs already verified for all 15 days are reused from yesterday's file
    have = set()
    for b in bucket.list_blobs(prefix='cache/chirps/'):
        f = CHIRPS / b.name.rsplit('/', 1)[-1]; have.add(f.name)
        if not f.exists(): b.download_to_filename(f)
    try:
        run('pipeline/verify.py', '--project', PROJECT, '--reuse', str(prev), timeout=VERIFY_TIMEOUT)
    finally:                                     # keep every CHIRPS day fetched, even if verification failed
        for f in CHIRPS.glob('*.npy'):
            if f.name not in have: bucket.blob('cache/chirps/' + f.name).upload_from_filename(f)
    run('build_page.py')
    vfiles = {f'verificacion/data/{p.name}': p for p in (HERE / 'deploy' / 'verificacion' / 'data').glob('*.json')}
    vfiles['verification.json'] = OUT / 'verification.json'
    vfiles['verificacion.html'] = HERE / 'deploy' / 'verificacion.html'
    vfiles['index.html'] = HERE / 'deploy' / 'index.html'
    publish(bucket, vfiles)
    print(f'published the verification: {len(vfiles)} files')


if __name__ == '__main__':
    main()
