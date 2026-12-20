#!/usr/bin/env bash
# Deploy one release on the pilot host (run by the GitHub deploy workflow through SSM, or by hand as root):
#   deploy.sh <image-tag>
# 1. Unpacks the release bundle (compose file + deploy scripts) fetched from the ops bucket.
# 2. Writes .env from Secrets Manager, renders the proxy config, pulls the pinned image from ECR.
# 3. Backs up the database, runs migrations, starts the new release and waits until it is healthy.
# 4. If anything fails after the switch, the previous release is started again (the database backup taken
#    in step 3 is kept for a manual restore if a migration must be reversed).
set -euo pipefail
TAG="${1:?image tag (git sha)}"
ROOT=/opt/intellitech
REL="$ROOT/releases/$TAG"
# Host settings written by Terraform's user data: OPS_BUCKET, ECR_REPOSITORY_URL, APP_ENV_SECRET_ARN,
# AWS_REGION, KMS_KEY_ARN, LOG_GROUP.
set -a; . /etc/intellitech/host.env; set +a
: "${OPS_BUCKET:?}" "${ECR_REPOSITORY_URL:?}" "${APP_ENV_SECRET_ARN:?}" "${AWS_REGION:?}" "${KMS_KEY_ARN:?}"
log() { echo "[deploy $(date -Is)] $*"; }

mkdir -p "$REL"
aws s3 cp --only-show-errors "s3://$OPS_BUCKET/releases/$TAG.tar.gz" "/tmp/release-$TAG.tar.gz"
tar -xzf "/tmp/release-$TAG.tar.gz" -C "$REL" && rm -f "/tmp/release-$TAG.tar.gz"

umask 077
aws secretsmanager get-secret-value --region "$AWS_REGION" --secret-id "$APP_ENV_SECRET_ARN" \
  --query SecretString --output text > "$REL/.env"
{
  echo "INTELLITECH_IMAGE=$ECR_REPOSITORY_URL:$TAG"
  echo "AWS_REGION=$AWS_REGION"
  echo "LOG_GROUP=${LOG_GROUP:-/intellitech/app}"
  echo "INTELLITECH_APP_VERSION=$TAG"
} >> "$REL/.env"
umask 022
"$REL/deploy/render-config.sh"

compose() { docker compose --project-name intellitech --env-file "$1/.env" -f "$1/docker-compose.yml" -f "$1/docker-compose.aws.yml" "${@:2}"; }

aws ecr get-login-password --region "$AWS_REGION" | docker login --username AWS --password-stdin "${ECR_REPOSITORY_URL%%/*}" >/dev/null
compose "$REL" pull --quiet

PREV=$(readlink -f "$ROOT/current" 2>/dev/null || true)
PREV_REV=""
if [[ -n "$PREV" && -d "$PREV" ]]; then
  log "backing up the database before migrating"
  "$PREV/deploy/backup.sh" "pre-deploy-$TAG" || { log "backup failed: aborting before any change"; exit 1; }
  PREV_REV=$(compose "$PREV" exec -T db psql -U intellitech -d intellitech -tAc "select version_num from alembic_version" 2>/dev/null || true)
  log "schema revision before deploy: ${PREV_REV:-none}"
fi

rollback() {
  log "release $TAG failed: $1"
  compose "$REL" logs --tail 80 api worker migrate || true
  if [[ -n "$PREV" && -d "$PREV" ]]; then
    if [[ -n "$PREV_REV" ]]; then
      # The new image carries the downgrade steps for any migration it applied.
      log "returning the schema to $PREV_REV"
      compose "$REL" run --rm --no-deps migrate intellitech-migrate downgrade "$PREV_REV" \
        || log "schema downgrade failed: restore the pre-deploy backup (docs/deployment.md)"
    fi
    log "restoring previous release $(basename "$PREV")"
    compose "$REL" down --remove-orphans || true
    compose "$PREV" up -d --remove-orphans
    ln -sfn "$PREV" "$ROOT/current"
  fi
  exit 1
}

log "starting $TAG"
compose "$REL" up -d --remove-orphans || rollback "containers failed to start"
"$REL/deploy/wait-healthy.sh" 900 -- --project-name intellitech --env-file "$REL/.env" \
  -f "$REL/docker-compose.yml" -f "$REL/docker-compose.aws.yml" || rollback "containers did not become healthy"
compose "$REL" exec -T api python -c \
  "import urllib.request,json,sys; r=json.load(urllib.request.urlopen('http://127.0.0.1:8000/ready',timeout=10)); sys.exit(0 if r.get('ready') else 1)" \
  || rollback "/ready did not report ready"
ln -sfn "$REL" "$ROOT/current"
install -m 644 "$REL"/deploy/systemd/intellitech-backup.* /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now intellitech-backup.timer
log "release $TAG is live"

# Keep the five newest releases.
ls -1dt "$ROOT"/releases/* | tail -n +6 | xargs -r rm -rf
docker image prune -af --filter "until=168h" >/dev/null || true
