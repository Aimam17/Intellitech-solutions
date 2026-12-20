#!/usr/bin/env bash
# Render oauth2-proxy's configuration from .env into deploy/runtime/ (mode 600, never committed).
# Required in .env:
#   OAUTH2_PROXY_CLIENT_ID / OAUTH2_PROXY_CLIENT_SECRET   Google OAuth web client (redirect http://localhost:4180/oauth2/callback)
#   OAUTH2_PROXY_COOKIE_SECRET                            32 random bytes, base64 (openssl rand -base64 32 | tr -- '+/' '-_')
#   OAUTH2_PROXY_EMAIL_DOMAINS                            the firm's Workspace domain(s), comma separated
#   INTELLITECH_PROXY_SECRET                              shared with the API; at least 32 random characters
set -euo pipefail
cd "$(dirname "$0")/.."
# Read .env the way Docker Compose does (KEY=VALUE, optional quotes), without executing it as shell.
eval "$(python3 - <<'PY'
import re, shlex
for line in open(".env", encoding="utf-8"):
    m = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", line)
    if not m or line.lstrip().startswith("#"):
        continue
    key, val = m.groups()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"":
        val = val[1:-1]
    if key.startswith(("OAUTH2_PROXY_", "INTELLITECH_PROXY_SECRET")):
        print(f"{key}={shlex.quote(val)}")
PY
)"
for v in OAUTH2_PROXY_CLIENT_ID OAUTH2_PROXY_CLIENT_SECRET OAUTH2_PROXY_COOKIE_SECRET OAUTH2_PROXY_EMAIL_DOMAINS INTELLITECH_PROXY_SECRET; do
  [[ -n "${!v:-}" ]] || { echo "render-config: $v is not set in .env" >&2; exit 1; }
done
umask 077
mkdir -p deploy/runtime
secret_b64=$(printf '%s' "$INTELLITECH_PROXY_SECRET" | base64 -w0)
json() { python3 -c 'import json,sys; print(json.dumps(sys.argv[1]))' "$1"; }  # safe YAML/TOML string

cat > deploy/runtime/alpha.yaml <<YAML
upstreamConfig:
  upstreams:
    - id: api
      path: /
      uri: http://api:8000
      passHostHeader: true
injectRequestHeaders:
  # Replaces anything the browser sent under these names.
  - name: X-Forwarded-Email
    values:
      - claim: email
  - name: X-Proxy-Secret
    values:
      - value: ${secret_b64}
server:
  BindAddress: 0.0.0.0:4180
providers:
  - id: google
    provider: google
    clientID: $(json "$OAUTH2_PROXY_CLIENT_ID")
    clientSecret: $(json "$OAUTH2_PROXY_CLIENT_SECRET")
    scope: openid email profile
    oidcConfig:
      issuerURL: https://accounts.google.com
      emailClaim: email
      userIDClaim: email
      audienceClaims: [aud]
      insecureSkipNonce: false
YAML

domains=$(python3 -c 'import json,sys; print(", ".join(json.dumps(d.strip()) for d in sys.argv[1].split(",") if d.strip()))' "$OAUTH2_PROXY_EMAIL_DOMAINS")
cat > deploy/runtime/oauth2-proxy.cfg <<CFG
email_domains = [${domains}]
cookie_secret = $(json "$OAUTH2_PROXY_COOKIE_SECRET")
cookie_secure = true          # browsers treat http://localhost (the SSM tunnel) as secure
cookie_httponly = true
cookie_samesite = "strict"
cookie_expire = "12h"
cookie_refresh = "1h"
skip_provider_button = true
reverse_proxy = false
request_logging = true
auth_logging = true
skip_auth_routes = ["GET=^/health$"]
CFG
# oauth2-proxy runs as uid 65532 in its image. On the host (root) the files belong to that uid and stay private;
# elsewhere (CI, a developer machine) they are made world-readable so the container can open them.
if [[ "$(id -u)" == 0 ]]; then
  chown -R 65532:65532 deploy/runtime
  chmod 700 deploy/runtime && chmod 600 deploy/runtime/alpha.yaml deploy/runtime/oauth2-proxy.cfg
else
  chmod 755 deploy/runtime && chmod 644 deploy/runtime/alpha.yaml deploy/runtime/oauth2-proxy.cfg
fi
echo "rendered deploy/runtime/{alpha.yaml,oauth2-proxy.cfg}"
