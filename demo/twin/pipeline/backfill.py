"""Add an extra rain source for runs already in BigQuery, so it can be verified on past days right away.

  python pipeline/backfill.py --project <PROJECT> --source weathernext_2 [--inits 2026-10-08T00:00,...]
Without --inits: every ECMWF IFS init in ectwin_commons.area_exceedance that this source does not have yet.
"""
import argparse, datetime as dt
import pipeline as P
from verify import bq

ap = argparse.ArgumentParser(); ap.add_argument('--project', required=True); ap.add_argument('--source', required=True); ap.add_argument('--inits')
a = ap.parse_args()
inits = a.inits.split(',') if a.inits else [r['t'] for r in bq(a.project, f'''
    SELECT DISTINCT FORMAT_TIMESTAMP("%FT%R", init_time) t FROM ectwin_commons.area_exceedance WHERE source = "ecmwf_ifs_ens"
    AND init_time NOT IN (SELECT DISTINCT init_time FROM ectwin_commons.area_exceedance WHERE source = "{a.source}") ORDER BY t''')]
print(f'{a.source}: backfilling {len(inits)} runs', inits)
P.OUT.mkdir(parents=True, exist_ok=True)
for t in inits:
    init = dt.datetime.fromisoformat(t).replace(tzinfo=dt.timezone.utc)
    for f in P.OUT.glob('*.ndjson'): f.unlink()
    (P.OUT / 'river_forecast.ndjson').touch()
    P.extra_sources(init, [a.source])
    P.bq_load(a.project, init)
