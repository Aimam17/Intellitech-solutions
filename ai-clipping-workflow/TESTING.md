# Deploying and testing clipflow

Four stages. Each one has to pass before you move on to the next.

## 1. Automated tests (every push)

GitHub Actions (`.github/workflows/ai-clipping-workflow.yml`) runs:

| Job | What it proves |
|---|---|
| `test (sqlite)` / `test (postgres)` | 38 tests: rights gate, scoring, detection, state machine, queue retries and dead-lettering, budget pause, Twitch signature and replay checks, model routing against mocked Ollama/Gemini/OpenAI/Claude APIs, MediaPipe tracking (the model is downloaded in CI), GPU agent round trip and RunPod autoscaling, OpenShorts/Instagram/TikTok adapters, and full pipelines with real FFmpeg renders. Also runs the demo. |
| migrations (postgres) | `alembic upgrade head`, `alembic check` (schema matches the models), downgrade, then upgrade again |
| `monitoring-config` | `promtool` checks the alert rules and Prometheus config, `amtool` checks Alertmanager, the Grafana JSON parses, and `docker compose config` passes |
| `terraform` | `fmt`, `init`, `validate` for `hetzner-r2` and `aws-s3` |
| `image` | Builds and pushes `ghcr.io/aimam17/clipflow:<sha>`, boots it, checks `/ready`, and confirms MediaPipe and its model are inside |

Locally:

```bash
pip install -e ".[dev,postgres]"
pytest -q                                                # SQLite
CLIPFLOW_TEST_DATABASE_URL=postgresql+psycopg://... pytest -q   # PostgreSQL
python -m clipflow.demo
```

## 2. Deploy to the pilot server

One-time setup:

1. **Infrastructure.** Run `cd infrastructure/terraform/hetzner-r2 && terraform init && terraform apply`. Set
   `TF_VAR_hcloud_token`, `TF_VAR_cloudflare_api_token` and `TF_VAR_tailscale_auth_key` first. This creates
   a 4 vCPU / 8 GB server with only 80/443 open, Tailscale, Docker, SOPS and the backup cron, plus an R2
   bucket with the retention rules.
2. **R2 credentials.** In the Cloudflare dashboard, create an R2 API token scoped to the bucket (Object Read
   & Write). Its key pair goes in the env file as `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY`.
3. **Secrets.**
   - Run `age-keygen` and put the public key in `.sops.yaml`.
   - `cp .env.example deploy/secrets/production.env`, fill it in, then
     `sops --encrypt --in-place deploy/secrets/production.env` and commit the encrypted file.
   - Copy the age *private* key to `/home/deploy/.config/sops/age/keys.txt` on the server, and nowhere else.
4. **DNS.** Point `CLIPFLOW_DOMAIN` at the server's IP. Caddy obtains TLS on its own.
5. **Deploy.** Run `ai-clipping-workflow/deploy/deploy.sh <sha>` on the server, or the **deploy** workflow
   (it needs the Tailscale OAuth and SSH secrets listed in that file). Migrations run before the app
   starts, and the script waits for `/ready`.
6. **Private access.** On the server, run `tailscale serve --bg 8000` for the dashboard, and add ports
   3000/9090 for Grafana and Prometheus if you want them.

## 3. Staging checks (on the deployed server)

| Check | How | Pass when |
|---|---|---|
| Smoke test | Runs automatically after the deploy workflow, or by hand: `docker compose exec api python scripts/smoke_test.py --key $CLIPFLOW_API_KEY` | Ready → ingest → detect → render + QC → review queue → reject. Nothing is published. |
| Readiness | `curl 127.0.0.1:8000/ready` | Database, migrations, broker and storage all `ok` |
| Public surface | From outside: `curl https://$DOMAIN/api/brands` → 404; `/health` → 200 | Only webhooks, GPU and health routes are public |
| Model routing | Set `FIRST_PASS_PROVIDER=ollama` and `REVIEW_PROVIDER=gemini` (or `openai`/`claude`), run `docker compose --profile local-llm up -d`, then `docker compose exec ollama ollama pull qwen3:8b`, and run the smoke test again | Candidate `model_version` shows `ollama:…`; edge cases show `+ gemini:…`; `ai_api` costs appear under `/api/budget` |
| GPU worker | Create a RunPod pod from `ghcr.io/aimam17/clipflow-gpu` with `CLIPFLOW_AGENT_API_URL` and `CLIPFLOW_GPU_AGENT_TOKEN`, then stop it. Set `GPU_BACKEND=runpod`, the pod ID and the API key. Run the smoke test. | The pod starts, renders with `h264_nvenc`, stops after 10 idle minutes, and its time shows up as `gpu` cost |
| Twitch | Create EventSub subscriptions pointing to `https://$DOMAIN/webhooks/twitch` | The challenge succeeds and chat counts appear in `signal_snapshots` |
| YouTube | Run `scripts/youtube_oauth.py` for the brand account, then publish one approved clip | Video uploaded as **private** with the `cf-<id>` tag; metrics collected |
| Instagram | Only after Meta access is verified: put the token file in place, set `INSTAGRAM_PROVIDER=graph` and the account to `api` | Reel published from a presigned R2 URL; permalink recorded |
| Backups | `docker compose exec api python -m clipflow.ops backup`, then restore into a scratch database with `gunzip -c … \| psql` | The restore succeeds and the row counts match |
| Alerts | Put a webhook URL in `monitoring/secrets/alert_webhook_url` and stop the worker for 15 minutes | `QueueBacklog` fires and resolves |
| Kill switch | Turn it on in the dashboard, then approve a clip | Nothing publishes until it's turned off again |

## 4. Pilot acceptance (proposal sections 07 and 14)

These need real licensed footage and real reviewers. Grafana tracks them on the **clipflow operations**
dashboard.

- **Engine benchmark:** 20 authorized sources, with 30–50 labeled drafts. Run
  `python scripts/benchmark_engines.py labels.json --engines builtin,openshorts`, with OpenShorts running
  from its own `docker compose up`. Keep whichever engine is better.
- **≥ 80%** of drafts accepted (`clipflow_approval_rate_7d`).
- **≤ 3 minutes** of review per clip (`clipflow_median_review_seconds_7d`).
- **≤ $1** technical cost per approved clip (`clipflow_cost_per_approved_clip_7d`).
- No rights, safety or platform-policy incident. Check the audit log for `action.blocked`, takedowns and
  disputes.
- Before switching `YOUTUBE_PRIVACY` to public or launching a second brand, recheck platform policies and
  campaign terms (see the README's *Before launch* list).
