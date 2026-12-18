#!/usr/bin/env bash
# Deploy or update clipflow on the VPS. Run from the repo checkout as the deploy user:
#   ai-clipping-workflow/deploy/deploy.sh [git-ref]
# Needs: docker compose, sops, and the age key at ~/.config/sops/age/keys.txt.
set -euo pipefail
cd "$(dirname "$0")/.."                       # ai-clipping-workflow/
REF="${1:-main}"

git fetch --quiet origin
git checkout --quiet "$REF"
git pull --quiet --ff-only origin "$REF" 2>/dev/null || true

umask 077
sops --decrypt deploy/secrets/production.env > .env
if [ -f monitoring/secrets/alert_webhook_url.enc ]; then
  sops --decrypt --input-type binary --output-type binary monitoring/secrets/alert_webhook_url.enc > monitoring/secrets/alert_webhook_url
fi
touch monitoring/secrets/alert_webhook_url

export CLIPFLOW_IMAGE="${CLIPFLOW_IMAGE:-ghcr.io/aimam17/clipflow:${REF}}"
docker compose pull --quiet || docker compose build
docker compose up -d --remove-orphans          # migrate runs before api/worker/beat start

for i in $(seq 1 30); do
  if curl -fsS http://127.0.0.1:8000/ready >/dev/null; then echo "ready"; docker image prune -f >/dev/null; exit 0; fi
  sleep 5
done
echo "clipflow did not become ready; recent logs:" >&2
docker compose logs --tail 80 api migrate worker >&2
exit 1
