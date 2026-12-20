#!/usr/bin/env bash
# wait-healthy.sh <timeout-seconds> -- <docker compose args...>
# Waits until every long-running service is healthy (or running, if it has no health check) and the one-shot
# migrate service has exited 0. Fails fast if any container exits non-zero or is unhealthy at the deadline.
set -euo pipefail
timeout="${1:?timeout}"; shift
[[ "${1:-}" == "--" ]] && shift
deadline=$(( $(date +%s) + timeout ))
while :; do
  state=$(docker compose "$@" ps --all --format json | python3 -c '
import json, sys
raw = sys.stdin.read().strip()
rows = json.loads(raw) if raw.startswith("[") else [json.loads(l) for l in raw.splitlines() if l.strip()]
bad, waiting = [], []
for r in rows:
    svc, st, health, code = r["Service"], r["State"], r.get("Health") or "", r.get("ExitCode", 0)
    if svc == "migrate":
        if st == "exited" and code != 0: bad.append(f"migrate exited {code}")
        elif st != "exited": waiting.append("migrate")
        continue
    if st in ("exited", "dead") or (st == "restarting"): bad.append(f"{svc} {st} ({code})")
    elif health == "unhealthy": bad.append(f"{svc} unhealthy")
    elif health not in ("", "healthy"): waiting.append(f"{svc} {health}")
print("BAD " + "; ".join(bad) if bad else ("WAIT " + ", ".join(waiting) if waiting else "OK"))
')
  if [[ "$state" == OK ]]; then
    # oauth2-proxy's image has no shell for a health check: ask its /ping endpoint, a few times in a row,
    # so a proxy that crash-loops between checks is not mistaken for a healthy one.
    ok=0
    for _ in 1 2 3; do
      curl -fsS --max-time 3 http://127.0.0.1:4180/ping >/dev/null 2>&1 && ok=$((ok + 1))
      sleep 2
    done
    [[ $ok -eq 3 ]] || state="WAIT oauth2-proxy /ping"
  fi
  case "$state" in
    OK) echo "all services healthy"; exit 0 ;;
    BAD*) echo "$state" >&2; exit 1 ;;
  esac
  if (( $(date +%s) > deadline )); then echo "timed out: $state" >&2; exit 1; fi
  sleep 5
done
