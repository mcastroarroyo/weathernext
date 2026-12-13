#!/usr/bin/env bash
# Build and schedule the daily run as a Cloud Run Job, and point the web service at the published files.
# Usage: GCP_PROJECT_ID=<project> job/deploy_job.sh      (REGION, SERVICE, JOB, SCHEDULE, RUNNER, BUCKET can be overridden)
# Also schedules gde-nino-inamhi (INAMHI station rain every 3 h, ~1 min at 1 vCPU / 512 MiB).
# Cost: the daily run uses 1 vCPU / 4 GiB for about 1-2 h, close to the monthly free tier (a few US$ at most); Cloud Scheduler ~US$0.20/month.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${GCP_PROJECT_ID:?set GCP_PROJECT_ID}"; P="$GCP_PROJECT_ID"
REGION="${REGION:-us-central1}"; SERVICE="${SERVICE:-gde-nino-demo}"; JOB="${JOB:-gde-nino-daily}"
SCHEDULE="${SCHEDULE:-30 10 * * *}"                     # 10:30 UTC = 05:30 Ecuador, after the 00Z ECMWF ENS run is complete
RUNNER="${RUNNER:-ectwin-runner@$P.iam.gserviceaccount.com}"; BUCKET="${BUCKET:-$P-ectwin-curated}"
[ -f data/geo/parroquias.json ] || data/prep_geo.sh

# build context: only what the job needs (boundaries and page templates; MIT roads stay in the private image)
STAGE="$(mktemp -d)"; trap 'rm -rf "$STAGE"' EXIT
mkdir -p "$STAGE/pipeline" "$STAGE/data/geo" "$STAGE/data/web" "$STAGE/deploy"
cp job/Dockerfile daily.py build_page.py export_gis.py twin.template.html verif.template.html "$STAGE/"
cp pipeline/pipeline.py pipeline/verify.py pipeline/sources.py pipeline/calibrate.py pipeline/wn2.py pipeline/backfill.py pipeline/inamhi.py pipeline/requirements.txt "$STAGE/pipeline/"
cp data/geo/provincias.json data/geo/cantones.json data/geo/parroquias.json "$STAGE/data/geo/"
cp data/web/*.json "$STAGE/data/web/"

gcloud secrets add-iam-policy-binding floodforecasting-api-key --project "$P" --member "serviceAccount:$RUNNER" --role roles/secretmanager.secretAccessor --quiet >/dev/null
gcloud run jobs deploy "$JOB" --source "$STAGE" --project "$P" --region "$REGION" --service-account "$RUNNER" \
  --cpu 1 --memory 4Gi --task-timeout 10800 --max-retries 1 --labels app=ectwin \
  --set-env-vars "GCP_PROJECT_ID=$P,TWIN_BUCKET=$BUCKET" --set-secrets FLOOD_API_KEY=floodforecasting-api-key:latest --quiet
gcloud run jobs add-iam-policy-binding "$JOB" --project "$P" --region "$REGION" --member "serviceAccount:$RUNNER" --role roles/run.invoker --quiet >/dev/null

schedule() {   # schedule NAME CRON
  local uri="https://run.googleapis.com/v2/projects/$P/locations/$REGION/jobs/$1:run" verb=create
  gcloud scheduler jobs describe "$1" --project "$P" --location "$REGION" >/dev/null 2>&1 && verb=update
  gcloud scheduler jobs "$verb" http "$1" --project "$P" --location "$REGION" --schedule "$2" --time-zone UTC \
    --uri "$uri" --http-method POST --oauth-service-account-email "$RUNNER" --attempt-deadline 60s --quiet >/dev/null
}
schedule "$JOB" "$SCHEDULE"

# INAMHI open data: same image, small job every 3 h (the API keeps only the last 12 h)
IJOB="${IJOB:-gde-nino-inamhi}"
IMAGE="$(gcloud run jobs describe "$JOB" --project "$P" --region "$REGION" --format='value(spec.template.spec.template.spec.containers[0].image)')"
gcloud run jobs deploy "$IJOB" --image "$IMAGE" --project "$P" --region "$REGION" --service-account "$RUNNER" \
  --cpu 1 --memory 512Mi --task-timeout 900 --max-retries 1 --labels app=ectwin \
  --args "pipeline/inamhi.py,--project,$P,--bucket,$BUCKET" --quiet
gcloud run jobs add-iam-policy-binding "$IJOB" --project "$P" --region "$REGION" --member "serviceAccount:$RUNNER" --role roles/run.invoker --quiet >/dev/null
schedule "$IJOB" "${ISCHEDULE:-15 */3 * * *}"

# web service: read pages and data from the bucket (no daily redeploys)
gcloud run services update "$SERVICE" --project "$P" --region "$REGION" --update-env-vars "TWIN_BUCKET=$BUCKET" --quiet >/dev/null
echo "jobs $JOB ($SCHEDULE UTC) and $IJOB (every 3 h) scheduled. Run now: gcloud run jobs execute $JOB --project $P --region $REGION"
