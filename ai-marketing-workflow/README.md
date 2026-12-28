# AI Marketing Workflow (MktFlow)

A multi-tenant marketing operating system shared by the portfolio businesses: one master agent and 12 specialized
workers research the market, find authorized leads, score them with evidence, draft content against approved claims,
run approved outreach with opt-outs and sending limits, book demos, send proposals, take payment through checkout
links, and attribute revenue back to campaigns and channels. People approve spend, claims and outreach; the
platform enforces caps, suppression and a pause switch per business.

It implements the *AI Marketing Workflow* proposal: 1 + 12 agents, the eight-week MVP plan and the recommended first
release (lead discovery, qualification, approved outreach, CRM, demo scheduling and attribution), with ads and
creative behind spend limits and approvals.

```
business-configs/*.json ─▶ business (brand, offers, ICP, channels, budgets, compliance, sender)
        │
research ─▶ strategy ─▶ content + creative + SEO ─▶ claims check ─▶ approval ─▶ publish / launch
        │                                                                     │
authorized imports, inbound forms, product events ─▶ leads ─▶ score (5 factors, evidence) ─▶ approved sequence
        │                                                                     │
replies / bounces / opt-outs ─▶ suppression        demo booking ─▶ proposal (signed PDF link) ─▶ checkout
        │                                                                     │
touches + events + spend ─▶ attribution ─▶ KPIs, CAC, portfolio view ─▶ recommendations (people decide)
```

## What is in the folder

| Path | Contents |
|---|---|
| `mktflow/` | FastAPI API, PostgreSQL job queue, worker, scheduler, management API, models, migrations |
| `mktflow/agents/` | the 13 agents' job handlers (`growth.py`: research, strategy, content, creative, SEO, social, ads, spend; `sales.py`: outreach, replies, qualification, meetings, proposals, events, analytics) |
| `mktflow/services/` | deterministic engines: lead scoring, claims checker, contacts and suppression, outreach rendering and send checks, booking, attribution and analytics, economics, creative cards, proposal PDFs, privacy |
| `mktflow/integrations/` | Claude (or a fake model), SES (or fake mail), Stripe (or fake billing), lead data (CSV by default) |
| `apps/` | marketing dashboard (command center), business portal, creative studio, sales portal, management console |
| `business-configs/` | flooring, DevSecOps, recruitment, accounting, education, e-books, clipping and Pristine Health |
| `infrastructure/terraform/` | ECS Fargate, RDS PostgreSQL 16, S3 + KMS, ALB + WAF, Cognito, Secrets Manager, alarms |
| `deploy/`, `.github/workflows/` | ECS deploy script; CI (tests, PostgreSQL, image scan, full stack, Terraform + Checkov) and a gated deploy |
| `docs/`, `security/`, `monitoring/`, `database/` | the documents listed below |

## How the proposal maps to this code

| Proposal | Here | Why |
|---|---|---|
| Master + 12 agents (section 03) | `mktflow/workforce.py`: each job type belongs to one agent; per-agent pause, budget and metrics | the same names appear in the queue, the command center and Grafana |
| LangGraph + Step Functions, EventBridge, SQS/DLQ | PostgreSQL job queue (`SKIP LOCKED`, leases, retries, dead letters), approvals as first-class rows, EventBridge Scheduler for the scheduler | one transactional store keeps a job, its approval and its audit entry consistent; LangGraph or Step Functions can drive the same job API later |
| Next.js / React / React Flow apps | static HTML apps served by the API (`apps/`) | no second build or runtime; the API is the contract, so a Next.js front end can replace them |
| n8n for selected connectors | signed webhooks in and out (`/events/{tenant}`, `/hooks/{tenant}/email`, Teams alerts) | n8n can send product events or receive alerts without holding platform credentials |
| Apollo, Clay, Crunchbase, HubSpot, Smartlead, Instantly | CSV imports with source and lawful basis; a lead data adapter (`none`, `fake`, `apollo` placeholder); SES for sending | data providers' terms decide what may be used for outreach; an adapter is added once a contract allows it |
| Google / Meta / LinkedIn Ads | `ads.prepare` drafts an approved campaign; spend is imported or entered; `spend.guard` pauses at the cap | the platform never holds ad-account write access; people launch in the ad tools |
| Calendly, Stripe | built-in booking page; Stripe checkout links and webhook | |
| pgvector brand knowledge | approved claims and business facts passed to the model as structured context | a small, reviewed set is safer than retrieval over unreviewed text; pgvector can be added |
| CloudWatch, Datadog, Grafana, Langfuse, Teams | CloudWatch logs and alarms, Prometheus metrics + Grafana dashboard, OpenTelemetry traces (Langfuse or Datadog), Teams alerts | Datadog ingests the same OTLP and Prometheus data without code changes |
| Vault, Ansible | AWS Secrets Manager; Terraform and container images | the deployment is fully managed services, with no hosts to configure |

## The rules the code enforces

* **People approve spend, claims and outreach.** Publishing content, launching a campaign, approving a sequence,
  sending a proposal and applying a recommendation need a manager; raising a budget needs the owner; regulated
  content needs a compliance reviewer. Nobody approves their own request.
* **Only approved claims.** `services/claims.py` flags figures, prices, results, testimonials, superlatives,
  guarantees and (for regulated businesses) health language that are not in the approved claims or offers.
  Blocking findings stop publication.
* **No invented personal details.** Drafts use placeholders; a personal note comes only from recorded evidence on the
  contact, and the sentence is dropped when there is none.
* **Opt-outs and suppression.** Every email carries the business name, postal address, reason and a one-click
  unsubscribe link (with `List-Unsubscribe` headers). Unsubscribes, bounces and complaints suppress at once;
  erasure keeps the address suppressed.
* **Authorized sources and lawful basis.** Every contact records its source and basis; free-mail addresses are
  refused for B2B outreach; sources that look like patient, student or candidate data are refused.
* **Caps and limits.** Daily and hourly sending limits per business and per sequence; channel and monthly budget
  caps; `spend.guard` pauses paid channels at the cap; a pause switch per business stops sends, posts and launches.
* **Recommendations, not automatic shifts.** Analytics says "too early" below minimum samples and never moves budget
  by itself.

## Run it locally

```bash
pip install -e ".[dev]"
pytest -q                       # 39 tests
python -m mktflow.demo          # end-to-end: AI Flooring from config to a paid subscription, with fake providers
```

The demo onboards AI Flooring from `business-configs/flooring.json`, imports five dealer contacts, scores them,
approves content and a two-step sequence, sends two emails, processes an interested reply and an unsubscribe, books
a demo, sends a proposal and records a checkout, then prints KPIs. It writes a social card, the proposal PDF and a
sample email under `data/demo/`.

With Docker: `cp .env.example .env && docker compose up` (PostgreSQL, ClamAV, API on :8000, management on :8001,
worker, scheduler). Open `http://localhost:8000/` and enter a dev sign-in email.

## Documents

| Document | Contents |
|---|---|
| [docs/architecture.md](docs/architecture.md) | components, agents, queue, approvals, scheduler, multi-business isolation |
| [docs/qualification-and-claims.md](docs/qualification-and-claims.md) | lead scoring factors, bands and evidence; the claims checker |
| [docs/outreach-compliance.md](docs/outreach-compliance.md) | sending rules, footer, suppression, lawful basis, regulated businesses |
| [docs/analytics-attribution.md](docs/analytics-attribution.md) | events, touches, attribution window, KPIs, recommendations |
| [docs/economics.md](docs/economics.md) | the proposal's cohort, ARR and budget examples, reproduced as scenarios |
| [docs/roadmap.md](docs/roadmap.md) | the eight-week plan against what is built, and what is left |
| [docs/deployment.md](docs/deployment.md) | AWS setup, secrets, rotation, operating |
| [security/](security/) | data security, privacy, AI vendors, incident response |
| [monitoring/README.md](monitoring/README.md), [database/README.md](database/README.md) | signals and dashboards; schema and migrations |

Prices, budgets, funnel rates and ARR figures come from the proposal and are **scenarios and proposed test prices,
not forecasts or confirmed pricing**. Compliance features support CAN-SPAM-style requirements and platform ad
policies; they are not legal advice or a certification. Confirm current requirements before launch.
