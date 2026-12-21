# AI E-commerce E-book Workflow (Ebookflow)

An AI-assisted children's publishing studio: it researches demand from data the studio is authorized to use,
writes original illustrated stories, renders EPUB, PDF and print-ready books, produces narrated videos and promo
clips, sells through Shopify and Amazon KDP, fulfils digital downloads and print-on-demand orders, and turns sales
and contribution per story back into new story proposals.

**Editors decide what children read.** Agents draft, render, check and prepare. People approve every idea, every
character design, every manuscript and every final book and video. Anything that publishes, spends or reaches a
customer waits for a named person with the right role.

> Status: a deployable implementation of the MVP specification. The prices, costs, sales figures and automation
> targets in the specification are planning assumptions, not measured results. The governance features help the
> studio meet its obligations. They are not legal advice. Confirm current KDP, Shopify and advertising terms,
> trademark searches, and COPPA applicability with counsel before launch.

## The eleven agents

| # | Agent | Module | What it does | Who decides |
|---|---|---|---|---|
| — | Master publishing director | `worker.py`, `queue.py`, `scheduler.py`, `agents/base.py`, `policy.py`, `pipeline.py` | Leased job queue with idempotency keys, retries with backoff and a dead-letter state. Also: policy decisions, per-agent and per-story budgets, the production state machine, Teams alerts. | Policy table |
| 01 | Trend discovery | `agents/research.py` | Imports authorized exports (Google/Pinterest Trends, KDP and Shopify reports, seasonal calendars). Scores topics 0–100 and attaches evidence. Blocks third-party IP and unsafe themes whatever the score. Writes the weekly top-ten report. | Editors approve ideas |
| 02 | Story writer | `agents/studio.py` | Original manuscripts in structured JSON, checked against the age band (pages, words per page, sentence length) and the content policy. Retries with the problems listed. | Editor approves the manuscript version |
| 03 | Illustrator | `agents/studio.py` | Character reference sheets, page art and covers built from the character bible and franchise style guide, with reference images for consistency. Records provenance and terms for every image. | Editor approves characters; runs only on an approved manuscript |
| 04 | Book producer | `agents/production.py`, `render/epub.py`, `render/pdf.py` | Accessible EPUB 3 (EPUBCheck in CI and wherever Java is installed; structural checks otherwise), digital PDF, KDP-spec print interior (bleed, safe area, embedded fonts, 300 DPI check) and wraparound cover with computed spine. | — |
| 05 | Video producer | `agents/production.py`, `render/video.py` | Licensed narration with word timings, motion-illustration segments (FFmpeg), soft captions plus WebVTT, licensed music under the voice, a 9:16 promo of 15–30 s with burned-in text. | — |
| 06 | QA | `agents/qa.py` | Age suitability, content policy, originality (n-gram overlap with the catalog), rights and provenance, visual consistency, accessibility, formatting, audio/video sync, disclosure, trademark clearance, production cost. | Editor's final sign-off on book and video, with checklists |
| 07 | Amazon manager | `agents/commerce.py` | KDP package: files, metadata, 7 keywords, price, royalty option, the AI-content disclosure answers and an upload checklist. Imports royalty reports. | A person uploads to KDP and records the ASIN; KDP Select is a human decision |
| 08 | Shopify manager | `agents/commerce.py`, `storefront.py` | Draft products and variants (GraphQL `productSet`), publishing, signed download links, fulfillment, refunds and support reply drafts. | Publisher approves publishing, prices, refunds and replies |
| 09 | Inventory manager | `agents/growth.py` | Print-on-demand jobs (Lulu) for paid orders. For stocked items: reorder point = average daily sales × lead time + safety stock, then a purchase-order draft. | Publisher approves purchase orders |
| 10 | Marketing & analytics | `agents/growth.py` | Reconciles Shopify orders and KDP royalties. Computes contribution by SKU, story and category, and an action per category (Prioritize / Expand / Sequel / Investigate / Pause). Feeds sequel ideas back, drafts campaigns aimed at adults within spending caps. | Publisher approves campaigns |

## Production state machine

```
TREND_DISCOVERED (idea) → IDEA_APPROVED → STORY_GENERATED → ILLUSTRATIONS_GENERATED → BOOK_RENDERED →
VIDEO_RENDERED → QA_REVIEW → HUMAN_APPROVED → PUBLISHED → MONITORING → OPTIMIZATION
```

`pipeline.advance` is the only way a story changes state, and each transition checks its preconditions:
- illustrations need an approved manuscript **version**;
- renders must validate;
- HUMAN_APPROVED needs a passing QA report and an editor's sign-off on both the final book and the final video;
- PUBLISHED needs a live listing of that version.

Requesting changes bumps the story version, which invalidates earlier renders, QA and approvals. An art-only revision
keeps the manuscript approval. A publish approval for an old version is refused.

## How decisions stay with people

| Mode | Actions |
|---|---|
| Automatic (audited, budgeted) | trend import/scoring/report, idea proposals, drafts, illustration, rendering, narration, QA checks, KDP package preparation, Shopify **draft** products, digital delivery, print-on-demand for paid orders, reconciliation, reorder calculations, campaign drafts, support classification |
| Approval (named role) | publishing on Shopify, price changes, discounts, ad campaigns and budget increases, purchase orders, refunds, support replies, opt-in marketing email |
| People only | approving ideas, characters, manuscripts and final books/videos; verifying licences; KDP upload and KDP Select enrolment |
| Never | third-party characters or brands, collecting children's data, targeting ads at children, publishing without AI disclosure, scraping marketplaces, unofficial KDP automation, incentivized reviews |

Unknown actions fail closed (owner approval). Approvers cannot approve their own requests.

## Run it locally

```bash
python -m venv .venv && . .venv/bin/activate
make install                  # needs FFmpeg and a TrueType font (fonts-dejavu-core); with Java, EPUBCheck runs too
make test                     # 47 tests on SQLite; set EBOOKFLOW_TEST_DATABASE_URL to run them on PostgreSQL
make demo                     # the whole lifecycle with stand-in providers, through the real API and worker
```

The demo goes from trend import to scored ideas, a character bible, an approved idea, an original manuscript and
editor revisions. It then renders illustrations, EPUB/PDF/print and the narrated video with promo, runs QA and the
editor's sign-off, and builds the KDP package and Shopify drafts. A publisher approves, an order arrives by signed
webhook, and the customer downloads while print-on-demand runs. The last steps import KDP royalties, run the
weekly optimization report, launch a capped ad campaign, raise a reorder-point purchase order and process a refund.

For the full stack (PostgreSQL, ClamAV, migrations, API, worker, scheduler): `make up`, then open
http://localhost:8000 and sign in (development mode) with an address listed in `EBOOKFLOW_PLATFORM_ADMINS`.

Switch providers one at a time in `.env` (see `.env.example`):
- Claude (`EBOOKFLOW_LLM_PROVIDER=claude`)
- OpenAI images (`EBOOKFLOW_IMAGE_PROVIDER=openai`, model configurable; `gpt-image-2` by default)
- ElevenLabs narration with timestamps
- Shopify (a Dev Dashboard app using the client-credentials grant)
- Lulu print API
- Amazon SES

## Pricing and economics

Default prices follow the specification and are changed through approvals:
- e-book $4.99, video $7.99, book + video bundle $10.99
- paperback $14.99, complete bundle $17.99

The e-book stays inside KDP's 70% royalty band, which runs from $2.99 to $12.99 on Amazon.com since July 2026. The
price-change approval warns when a new price leaves the band. Per-story production costs come from the `spend`
table: every paid model, image, voice and print call, tagged with agent and story. The default story cap is $105,
the top of the specification's range. A story stops before it would overspend, rather than after.

## Layout

```
ebookflow/
  api.py, storefront.py      studio API and approval centre; customer downloads and Shopify webhooks
  policy.py, pipeline.py     what agents may do; the production state machine
  agents/                    research, studio (writer, illustrator), production, qa, commerce, growth
  render/                    EPUB 3, PDF/print, video
  integrations/              Claude, OpenAI images, ElevenLabs, Shopify, Lulu, SES, Teams
  content/                   content-engine: safety policy, age bands, character-bible template, franchises
  importers.py               trend exports and KDP royalty reports (CSV/TSV/XLSX)
  static/dashboard.html      studio dashboard (no external assets)
tests/                       workflow, rendering/commerce, security
infra/terraform/             AWS: ECS Fargate, RDS, ALB + Cognito + WAF, S3 + GuardDuty, SES, Secrets Manager
deploy/ecs-deploy.sh         release script used by the deploy workflow
```

See [docs/governance.md](docs/governance.md) for rights, child safety and platform rules, and
[docs/deployment.md](docs/deployment.md) for the AWS runbook.
