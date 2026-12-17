# clipflow — rights-gated AI clipping and distribution

This is the first build of the *AI-powered viral media network* proposal (revision 02, December 2026). It
finds standout moments in **authorized** livestream and podcast footage, turns them into captioned 9:16
clips, sends them to a person for review, and publishes them to the brand accounts. It also tracks
performance, paid-campaign revenue and cost.

> **Status: pilot skeleton.** Every stage runs end to end, and FFmpeg produces real renders. The YouTube,
> Twitch and Claude connections are written but haven't been tested against the live services. The rights
> agreements, campaign enrolments and platform-policy checks in [Before launch](#before-launch) come first:
> **no rights evidence, no publication.**

## Six bots, one control plane

The proposal describes these as roles, not six separate agents. They are job handlers sharing one
FastAPI + PostgreSQL + Celery/Valkey control plane.

| # | Bot | Module | Responsibilities |
|---|-----|--------|------------------|
| 1 | Master orchestrator | `bots/master.py` | Enforces the rights and policy gates. Scores each moment and routes it to a brand, within daily capacity and the 80/20 split between proven formats and experiments. Holds sensitive content for an editor and removes duplicates. Schedules approved clips to eligible accounts. Enforces the budget and the retention rules. |
| 2 | Discovery & viral intelligence | `bots/discovery.py`, `engines/event_detection.py` | Ingests only rights-cleared footage. Detects moments from transcripts, audio spikes, chat velocity against the creator's own baseline, and viewer clips. Merges nearby signals into one event and keeps context before and after it. |
| 3 | Campaign intelligence | `bots/campaign.py` | Checks campaign eligibility before production and again before submission. Calculates expected contribution, capped by the per-post limit and remaining budget. Prepares submission records and reconciles payouts. |
| 4 | Production | `bots/production.py`, `engines/rendering.py` | Applies the editorial template (IRL, podcast or GTA). Renders a 1080×1920 clip, either a face-tracked crop or the full frame on a blurred background. Adds captions inside the platform safe areas, normalizes loudness to -14 LUFS, runs QC, then sends the clip to the human review queue. |
| 5 | Publishing | `bots/publishing.py`, `integrations/publishers.py` | Uploads to YouTube Shorts through the Data API. TikTok and Instagram go to a manual queue. Each publication is idempotent, an unclear upload response is checked before any retry, and kill switches apply at every level. |
| 6 | Analytics & learning | `bots/analytics.py` | Takes snapshots at 1h, 6h, 24h, 72h and 7d. Produces a daily report by brand, creator and template. Proposes a new allocation strategy; the master can apply up to ±10 points a day, and anything larger waits for a person. |

The models make bounded judgment calls only. Claude rates each moment (does it stand alone, how strong is
the hook and emotion), flags sensitive content from a fixed list, and suggests a title. Its output is
validated before use. **A title can only quote words that were actually said:** any quotation not found
word-for-word in the transcript is removed. Arithmetic, routing and spending are handled by code.

## Candidate lifecycle

```
discovered → rights_verified → scored → queued → processing → quality_check → human_approved
          → scheduled → published → monitored            (blocked / deferred / rejected at any gate)
```

`shared/states.py` enforces this table and logs every transition to the audit trail. Publications have
their own lifecycle: `scheduled → submitting → published → verified → monitoring`, or `manual_pending`
for platforms without an approved API.

## Gates that override any score

From section 13 of the proposal:

- **Rights gate** (`shared/rights.py`). It runs at ingestion, at render time, at scheduling and again just
  before upload. It checks the license status, signed-agreement evidence, start and expiry dates, allowed
  platforms, commercial use, campaign use and AI-editing permission.
- **GTA rule.** No commercial GTA rights clearance means no monetized GTA clip. GTA-tagged footage needs
  `rockstar_gta_commercial` in the license's third-party clearances before any monetized or campaign use.
- **Human sign-off.** At launch, every clip needs a reviewer to confirm three things: the context is
  preserved, the captions and any quote are accurate, and the rights and destinations are right. Without
  all three, the API refuses the approval.
- **Sensitive content.** Allegations, minors, violence, medical, personal information and tragedy are held
  in an editorial review queue. They're never produced automatically.
- **Disputes.** `POST /api/rights/{id}/dispute` blocks every candidate using that footage, cancels
  anything still scheduled or waiting for manual upload, and opens a takedown review for each live post.
- **Kill switches.** One global switch and one per account. Scheduling and uploads wait while a switch
  is on and resume when it's off.
- **Platform rules.**
  - TikTok can't be set to API publishing, because its Direct Post guidelines exclude internal-only tools.
  - Instagram stays manual until Meta publishing access is verified.
  - The same clip is never posted to two accounts on the same platform.
  - Paid campaign clips carry the campaign's disclosure text.
  - There is no code for fake engagement, buying views, or reposting to get around caps.

## Budget and economics

Every cost is recorded in `operational_costs`:

- **Recorded automatically:** model calls (from token counts), compute per minute of media analysed and
  rendered, and review time (kept separate from the technology budget).
- **Entered by hand:** VPS, storage, tools.

The $300 monthly ceiling raises alerts at 50%, 80% and 100%, and pauses non-essential jobs (analytics,
reports) once it's used up. Campaign payouts use `Decimal` arithmetic: verified views × rate / 1,000, capped
per post, less the marketplace fee.

## Run it

```bash
cd ai-clipping-workflow
pip install -e ".[dev]"          # needs ffmpeg on PATH
pytest -q                        # 21 tests, including real renders (~90 s)
python -m clipflow.demo          # full pilot run on a generated "stream"
```

The demo:

1. Sets up StreamRadar as the active brand, with CultureWire and GTA Culture held back as the proposal's
   staged launch says.
2. Records a license for a fictional creator and enrols a paid campaign.
3. Ingests 90 seconds of generated footage.
4. Finds the moment and renders a 31-second clip. A second moment, containing an allegation, is held for
   an editor.
5. Refuses an approval that skips the editorial checks.
6. After a proper approval, publishes to YouTube and queues TikTok for manual upload. Instagram is
   skipped because its access isn't verified.
7. Collects the 24-hour metrics and reconciles the campaign: $45.00 for 40k views once capped, plus $24.30
   for 18k views.

### Control plane

```bash
cp .env.example .env    # set POSTGRES_PASSWORD at least
docker compose up -d    # api, worker, beat, valkey, postgres
```

The review dashboard is at `http://localhost:8000/`, and the API docs are at `/docs`. The dashboard plays
each clip and shows its score breakdown and QC results. It also has the three sign-off checkboxes, the
manual-upload queue, the budget meter and a kill switch.

### Connecting real services

| Service | Setup |
|---|---|
| Claude | Set `CLIPFLOW_LLM_PROVIDER=claude` and `CLIPFLOW_ANTHROPIC_API_KEY`. A small model ranks candidates; set the cost rates to your contracted prices. |
| YouTube | Create an OAuth client (Desktop) in a Google Cloud project with the YouTube Data API enabled. Run `python scripts/youtube_oauth.py --client-secrets client_secret.json --account-id <id>`, then set `CLIPFLOW_YOUTUBE_PROVIDER=google`. Check the project's upload quota and audit status first. |
| Twitch | Create EventSub webhook subscriptions (`stream.online`, `stream.offline`, `channel.chat.message`) pointing at `/webhooks/twitch`, with `CLIPFLOW_TWITCH_EVENTSUB_SECRET`. Only message *counts* are stored, never chat text. `integrations/twitch.py` also covers the Clips API. |
| Transcripts | Upload the creator's or partner's transcript with the source, or set `CLIPFLOW_TRANSCRIBER=faster_whisper` and install the `whisper` extra. |
| Storage | Set `CLIPFLOW_STORAGE_BACKEND=s3` with a bucket, or use R2 via `CLIPFLOW_S3_ENDPOINT_URL`. `infrastructure/terraform` creates a private S3 bucket whose lifecycle rules match the retention policy (raw 7 days, work 2 days, out 90 days). |

## What isn't built yet

- **Live capture.** Footage enters by upload: a creator upload, a licensed VOD, or a recording from an
  authorized feed. A rolling buffer recorder for authorized RTMP and Kick feeds is the next step. Kick's
  developer events and scopes still need checking.
- **Engine benchmark.** `engines/clipping_adapter.py` has the adapter interface and a precision/recall
  harness. The proposal's gate — 20 authorized sources and 30–50 labeled drafts compared against OpenShorts,
  Chopify, AutoClip and a commercial baseline — needs real footage. The HTTP adapter for external engines
  hasn't been tested.
- **Face tracking.** It uses OpenCV's Haar model when available. Where it isn't, the clip falls back to a
  centred crop or the blurred-background layout. MediaPipe would be an upgrade.
- **Learned ranking.** LightGBM/XGBoost should wait until enough labeled outcomes exist, evaluated on a
  time-based holdout as the proposal says.
- **TikTok one-minute variants.** TikTok's Creator Rewards program needs videos over a minute. Longer
  editorial variants aren't generated yet.
- **Marketplace submission.** Submissions are always prepared for a person to send. No marketplace API is
  integrated, and none is automated unless its terms expressly allow it.
- **Database migrations.** Add Alembic before the schema changes with real data in it.

## Before launch

- [ ] Signed creator agreements covering footage, platforms, commercial and campaign use, duration,
      royalties, music and guests. Record each one with `POST /api/rights`.
- [ ] Commercial rights clearance for GTA footage, or keep the GTA brand inactive.
- [ ] Campaign terms that explicitly allow AI-assisted edits. Record `terms_checked_on` before enrolling;
      the API enforces this.
- [ ] Recheck the current YouTube reused-content and Shorts monetization policies, TikTok's Content Sharing
      Guidelines and Creator Rewards rules, Meta publishing access, and FTC disclosure guidance.
- [ ] Trademark and availability search for the brand names, which are placeholders.
- [ ] Run the benchmark gate (≥80% of drafts accepted, ≤$1 technical cost per approved clip, ≤3 minutes of
      review per clip) before expanding beyond one brand.
