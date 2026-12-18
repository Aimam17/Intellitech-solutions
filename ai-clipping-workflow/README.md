# clipflow — rights-gated AI clipping and distribution

This is the build of the *AI-powered viral media network* proposal (revision 02, December 2026). It finds
standout moments in **authorized** livestream and podcast footage and turns them into captioned 9:16 clips.
Each clip goes to a person for review before it is published to the brand accounts. It also tracks
performance, paid-campaign revenue and cost.

> **Status: ready for staging.** The automated suite runs on SQLite and PostgreSQL. It covers every bot,
> real FFmpeg renders, migrations, the GPU worker, and each external API against a mock of its real wire
> format. Images are built and checked in CI, and there's a deploy script, Terraform and a smoke test.
> The live services (YouTube, Twitch, Instagram, Ollama/Gemini/OpenAI/Claude, RunPod) still need their
> staging checks with real credentials; see [TESTING.md](TESTING.md). The rights agreements and policy
> checks in [Before launch](#before-launch) come first: **no rights evidence, no publication.**

## Stack (proposal section 07)

| Component | MVP (built) | AWS scale path |
|---|---|---|
| Compute | Hetzner VPS + Docker Compose (`infrastructure/terraform/hetzner-r2`, `docker-compose.yml`) | ECS / EC2 |
| Queue | Valkey + Celery; job state lives in PostgreSQL (idempotency keys, retries, dead-letter) | SQS |
| Scheduler | Celery Beat | EventBridge |
| Database | PostgreSQL + Alembic migrations | RDS |
| Storage | Cloudflare R2 with lifecycle retention (raw 7 days / work 2 / out 90 / backups 30) | S3 (`terraform/aws-s3`) |
| GPU | Pull-based GPU agent on a local GPU or an on-demand RunPod pod (started when there's work, stopped when idle) | EC2 GPU Spot |
| Monitoring | Prometheus `/metrics`, alert rules, Alertmanager, provisioned Grafana dashboard | CloudWatch |
| Secrets | SOPS + age (`.sops.yaml`, `deploy/secrets/`) | Secrets Manager |
| Orchestration | Python state machine (`shared/states.py`) | Step Functions |

### Model routing

| Step | Model | Where |
|---|---|---|
| Metrics, duplicates | Python/SQL, transcript shingles + perceptual hash | `bots/analytics.py`, `engines/dedupe.py` |
| Transcription | Creator transcript, or local faster-whisper on the GPU worker | `engines/transcription.py` |
| Tracking | MediaPipe BlazeFace, smoothed moving crop (OpenCV fallback) | `engines/tracking.py` |
| First-pass analysis | Ollama (Qwen/Llama), or the rule screen | `integrations/llm.py` |
| Hard cases and titles | Gemini Flash, an OpenAI small model, or Claude. Used only for scores near the thresholds, sensitive flags, contradictory judgments, and titles for clips going to production | `ModelRouter` |
| Weekly strategy | A higher-capability model writes an advisory memo, only once there are 20+ publications a week | `analytics.weekly_strategy` |

Models only rate, flag and suggest. Their output is validated before use: scores are clamped, flags must
come from the list in `policies/editorial.yaml`, and **quotations must appear word for word in the
transcript**. Code makes every routing, spending and publishing decision. Prompts are in
`clipflow/prompts/`, and policy is in `clipflow/policies/`.

## Six bots, one control plane

| # | Bot | What it does |
|---|-----|--------------|
| 1 | Master (`bots/master.py`) | Applies the rights and policy gates and routes moments by score: the first pass, then escalation when needed. Enforces brand capacity and the 80/20 split between proven formats and experiments, and holds sensitive content. Schedules approved clips, keeps the budget, applies retention, and runs RunPod autoscaling. |
| 2 | Discovery (`bots/discovery.py`) | Ingests only rights-cleared footage and transcribes it. Detects moments from audio spikes, chat velocity against the creator's baseline, viewer clips and transcript cues. |
| 3 | Campaign (`bots/campaign.py`) | Checks campaign eligibility twice, calculates expected contribution with per-post and budget caps, prepares submissions, and reconciles payouts. |
| 4 | Production (`bots/production.py`) | Applies the editorial template, renders (on CPU or the GPU worker), runs QC, then sends the clip to the human review queue. |
| 5 | Publishing (`bots/publishing.py`) | YouTube via the Data API (private by default), Instagram via the Graph API once access is verified, TikTok via a manual export. Each publication is idempotent, uncertain uploads are checked before any retry, and kill switches apply. |
| 6 | Analytics (`bots/analytics.py`) | Snapshots at 1h, 6h, 24h, 72h and 7d, a daily report, bounded strategy proposals, and the weekly memo. |

## Repository layout

```
clipflow/
  bots/          master, discovery, campaign, production, publishing, analytics
  engines/       clipping_adapter (builtin + OpenShorts), transcription, rendering, tracking,
                 highlight_detection, scoring, dedupe, production_task
  integrations/  youtube, twitch, tiktok, instagram, storage, llm, runpod, publishers
  shared/        database, models, schemas, queue, states, security, licensing, policies, budget, audit, gpu
  dashboard/     editorial review UI          prompts/  model prompts      policies/  editorial + platform rules
  migrations/    Alembic                      api.py, gpu_api.py, gpu_agent.py, metrics.py, ops.py, worker.py
monitoring/      Prometheus, alert rules, Alertmanager, Grafana
infrastructure/terraform/   hetzner-r2 (MVP), aws-s3 (scale path)
deploy/          Caddyfile, deploy.sh, backup cron, SOPS-encrypted secrets
scripts/         smoke_test.py, benchmark_engines.py, youtube_oauth.py
tests/           38 tests
```

## Gates that override any score

From section 13 of the proposal:

- **Rights.** Checked at ingestion, render, scheduling and upload: status, evidence, dates, platforms,
  commercial and campaign use, and AI-editing permission.
- **Third-party IP.** No GTA (or other listed IP) clearance means no monetized use.
- **Human sign-off.** Every clip needs the reviewer to confirm context, quote accuracy and rights before
  it can be approved.
- **Sensitive content.** Held for an editor; never produced automatically.
- **Disputes.** Block the footage, cancel anything queued, and open takedown reviews.
- **Kill switches.** One global and one per account. Work waits while a switch is on and resumes when it's
  off.
- **Platform rules** (`policies/platforms.yaml`):
  - TikTok can't be set to API publishing.
  - Instagram stays manual until Meta access is verified.
  - YouTube uploads stay private until sign-off.
  - The same asset is never posted twice on one platform.
  - Disclosures go on paid clips.
  - There is no code for fake engagement or for getting around caps.

## Budget

All costs are recorded in `operational_costs`:

- **Recorded automatically:** model tokens at each provider's rate, CPU render minutes, RunPod pod hours,
  and review time (kept separate from the technology budget).
- **Entered by hand:** VPS, storage, tools.

The $300 monthly ceiling raises alerts at 50%, 80% and 100%. Once it's used up, non-essential jobs pause
and no GPU pods are started.

## Run it

```bash
cd ai-clipping-workflow
pip install -e ".[dev]"            # needs ffmpeg
pytest -q                          # 38 tests (~2 min, real renders)
python -m clipflow.demo            # full pilot run on a generated stream
```

**Deploying and testing:** [TESTING.md](TESTING.md) covers CI, the one-time server setup (Terraform → SOPS →
`deploy.sh`), the staging checks for each live service, and the pilot acceptance gates.

### Connecting services

| Service | Setup |
|---|---|
| Ollama | `docker compose --profile local-llm up -d`, then `docker compose exec ollama ollama pull qwen3:8b`. Set `FIRST_PASS_PROVIDER=ollama`. |
| Gemini / OpenAI / Claude | Set `REVIEW_PROVIDER` and that provider's key. Model IDs and rates are settings; check them against current price lists. |
| GPU | Build or pull `ghcr.io/aimam17/clipflow-gpu`. Run it on your GPU box (`GPU_BACKEND=agent`) or as a stopped RunPod pod (`GPU_BACKEND=runpod`, plus the pod ID and API key; uses RunPod REST API v2). |
| YouTube | Run `scripts/youtube_oauth.py`, then set `YOUTUBE_PROVIDER=google`. Check the project's upload quota and audit status. |
| Instagram | Get verified Meta access (`instagram_business_content_publish`). Put `{ig_user_id, access_token}` in `tokens/instagram_<account>.json`, set `INSTAGRAM_PROVIDER=graph`, and switch the account to `api`. Needs R2/S3 storage, because Instagram fetches the video from a presigned URL. |
| Twitch | EventSub webhooks pointed at `https://<domain>/webhooks/twitch`. Only message counts are stored, never chat text. |
| OpenShorts | Run it from its own repository. `OpenShortsEngine` uses its upload → process → status API for benchmarking. No OpenShorts code is copied into this project (its core is MIT-licensed). |

## What isn't built yet

- **Live capture.** Footage enters by upload (creator uploads, licensed VODs, or recordings from authorized
  feeds). A rolling buffer recorder for RTMP and Kick feeds comes next.
- **Learned ranking.** LightGBM/XGBoost waits until there are enough labeled outcomes (time-based holdout).
- **TikTok one-minute variants and the Creator Rewards workflow.**
- **Marketplace submission.** Submissions are prepared for a person; none is automated unless its terms
  allow it.
- **Sign-in.** The dashboard is behind Tailscale and an API key. Add SSO before giving more people access.

## Before launch

- [ ] Signed creator agreements, recorded with `POST /api/rights`.
- [ ] Commercial GTA rights clearance, or keep the GTA brand inactive.
- [ ] Campaign terms that allow AI-assisted edits. Record `terms_checked_on`; the API enforces this.
- [ ] Recheck YouTube's reused-content and Shorts monetization rules, TikTok's Content Sharing Guidelines
      and Creator Rewards rules, Meta publishing access, and FTC disclosure guidance.
- [ ] Review model-provider data terms. Gemini's paid tier now stores generateContent requests by default
      for new projects, so check your project's setting.
- [ ] Trademark and availability search for the brand names, which are placeholders.
- [ ] Pass the benchmark gate (≥80% acceptance, ≤3 minutes review, ≤$1 per approved clip) before adding a
      second brand.
