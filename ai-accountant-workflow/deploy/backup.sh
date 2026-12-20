#!/usr/bin/env bash
# Logical PostgreSQL backup to the ops bucket (KMS-encrypted). Runs nightly (systemd timer) and before deploys.
#   backup.sh [label]
# Restore: see docs/deployment.md "Restore the database".
set -euo pipefail
cd "$(dirname "$0")/.."
: "${OPS_BUCKET:?set in /etc/intellitech/host.env}" "${KMS_KEY_ARN:?set in /etc/intellitech/host.env}"
label="${1:-nightly}"
stamp=$(date -u +%Y%m%dT%H%M%SZ)
file="intellitech-${stamp}-${label}.dump"
docker compose --project-name intellitech --env-file .env -f docker-compose.yml -f docker-compose.aws.yml \
  exec -T db pg_dump -U intellitech -d intellitech --format=custom --compress=9 > "/tmp/$file"
test -s "/tmp/$file"
aws s3 cp --only-show-errors --sse aws:kms --sse-kms-key-id "$KMS_KEY_ARN" "/tmp/$file" "s3://$OPS_BUCKET/db-backups/$file"
rm -f "/tmp/$file"
echo "backup s3://$OPS_BUCKET/db-backups/$file"
