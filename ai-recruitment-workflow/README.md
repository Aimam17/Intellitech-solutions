# AI Recruitment Workflow (RecruitOps)

A governed, multi-agent recruiting platform for a founder-led technical recruitment agency, built to be sold as
SaaS to other agencies. Agents do the repetitive work around a hire: finding employers that are hiring, drafting
job-related criteria, searching the agency's own talent pool, finding evidence in résumés, scheduling, outreach,
verification requests, submissions, invoicing and monitoring. **People make every hiring decision.** The agents
prepare, quote and propose. Anything that affects a candidate's chances, reaches a new person or costs money waits
for a named person with the right role.

> Status: a deployable implementation of the business proposal. Pricing, fee levels and time savings in the
> proposal are planning figures, not measured results. The compliance features help an agency meet its own
> obligations. They are not a certification, a bias audit or legal advice. Have employment counsel review your
> notices, retention periods and adverse-action steps before go-live.

## What is in the box

| Proposal agent | Where it lives | What it does | Who decides |
|---|---|---|---|
| Master orchestrator | `recruitops/worker.py`, `queue.py`, `policy.py` | Leased job queue; every agent action goes through the policy table and is audited | Policy table (below) |
| Business discovery | `agents/discovery.py` | Scans public Greenhouse / Lever / Ashby job boards on a watchlist for technical hiring, briefs leads, drafts pitches | A recruiter approves each pitch |
| Requisition intake | `agents/discovery.py` (`requisition.draft_criteria`) | Drafts **job-related** criteria from the job description; refuses proxies (age, "culture fit", native speaker, employment gaps…) | A recruiter edits and approves the criteria before anyone is evaluated |
| Candidate sourcing | `agents/discovery.py` (`sourcing.*`) | Searches the agency's own talent pool and imports licensed lists. **No scraping.** | Licensed imports need a lead's approval |
| Qualification | `agents/qualification.py` | Malware-gated text extraction; redacts identity and protected-trait proxies; extracts **verbatim quotes** as evidence for each criterion | A recruiter reviews; there is **no score and no rank** |
| Technical assessment | `agents/assessment.py` | Standard exercises per requisition; quotes passages against the rubric | A person scores every rubric item |
| Verification | `agents/assessment.py` (`verification.run`) | Requests certification, employment and education checks; flags objective discrepancies | A person resolves every discrepancy. Clearance is never inferred. |
| Communication | `agents/communication.py` | Templates, outreach drafts, reply classification, opt-outs, daily send limits | First contact and free text need approval |
| Interview coordination | `agents/assessment.py` (`interview.*`) | Offers calendar slots, books, drafts interview guides from the criteria, summarizes notes | Interviewers |
| Submission | `agents/delivery.py` | Sends the candidate-approved package to the employer portal or Greenhouse (Harvest v3) | Candidate **and** a second staff member |
| Billing | `agents/delivery.py` (`placement.invoice`) | Stripe invoice for the placement fee (12–20%, per employer), guarantee period tracking | A lead approves each invoice |
| Monitoring | `agents/delivery.py` (`monitoring.daily`, `compliance.*`) | Daily metrics, selection-rate impact ratios, retention sweep, AI-use notices, adverse-outcome explanations | Compliance officer gets tasks |

Three portals, all served by the same API:

* **Recruiter dashboard** (`/`) — review queue, tasks, requisitions and pipelines, evidence, compliance and jobs. Staff sign in through the load balancer's OIDC action (the agency's Google Workspace, Entra ID or Okta).
* **Candidate portal** (`/portal/candidate#t=…`) — status of each application, consents with the exact text, human-only review, accommodations, résumé upload, submission approval, assessments, interview booking, data export, correction/deletion/human-review requests, and voluntary self-identification.
* **Employer portal** (`/portal/employer#t=…`) — candidates presented, recruiter-reviewed evidence, résumé download and the employer's own interview/offer/decline decisions.

Public job pages (`/jobs/{agency}`) take applications with consent and an AI-use explanation. Portal links are
single-purpose magic links: the token travels in the URL fragment (never in server logs), is stored only as an
HMAC, and expires.

## How decisions stay with people

`recruitops/policy.py` is the single table every agent action goes through. Unknown actions fail closed (they
need a lead's approval).

| Mode | Actions |
|---|---|
| Automatic (audited) | lead discovery and briefs, criteria **drafts**, talent-pool search, text and evidence extraction, interview slots/booking/guides/summaries, verification requests, reply classification, AI-use notices, daily report |
| Approval (named role) | first outreach and free-text messages, pitches, submissions, adverse-outcome explanations, FCRA pre-adverse and final notices, invoices, refunds (owner), licensed imports (lead) |
| Human only | advancing or rejecting a candidate, scoring assessments, resolving verification discrepancies, verifying clearance, employer selection, approving criteria |
| Forbidden | ranking candidates, inferring protected characteristics, inferring deception (face, voice or otherwise), inferring clearance, scraping, automatic rejection |

Further guardrails, each covered by tests:

* Stage changes go through `pipeline.move` only. It refuses skipped stages and rejections without a job-related reason code. It refuses submissions the candidate has not approved, and placements that have not been recorded.
* Evidence quotes must appear verbatim in the redacted document the model saw. Invented quotes are dropped and counted. A requirement with no evidence is reported as "not found", never guessed.
* The model never sees names, contact details, addresses, ZIP codes, graduation years, ages, pronouns or protected-trait lines.
* Demographic self-identification lives in its own table. Only compliance officers see it, in aggregate impact-ratio reports. No recruiter view or model prompt contains it.
* Approvers cannot approve their own requests. Submissions need the candidate's approval and a second staff member.
* Monthly model spend has a budget. Jobs pause, rather than fail, when it is reached.

## Run it locally

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest -q                     # 51 tests (SQLite); set RECRUITOPS_TEST_DATABASE_URL to run them on PostgreSQL
python -m recruitops.demo     # intake → apply → AI notice → evidence → interview → submission → offer → placement → invoice
```

The demo drives the real HTTP API and worker with fake mail, calendar, model, ATS and billing providers, and prints
each step. For the full stack (PostgreSQL, ClamAV, migrations, API, worker, scheduler):

```bash
cp .env.example .env           # set POSTGRES_PASSWORD
docker compose up -d --build
open http://localhost:8000     # dev sign-in: enter an email listed in RECRUITOPS_PLATFORM_ADMINS
docker compose exec api recruitops-admin create-agency --name "Summit Talent" --slug summit --owner you@agency.test
```

Switch providers one at a time in `.env`: `RECRUITOPS_LLM_PROVIDER=claude` with `RECRUITOPS_ANTHROPIC_API_KEY`,
`RECRUITOPS_MAIL_PROVIDER=google`, `RECRUITOPS_BILLING_PROVIDER=stripe`, and so on. See `recruitops/config.py`.

## Plans

`recruitops/plans.py` gates features by subscription, matching the proposal's tiers (Stripe subscriptions, checkout
at `POST /tenants/{id}/billing/checkout`):

| Plan | Monthly | Employers | Adds |
|---|---|---|---|
| Starter | $299 | 3 | evidence extraction, outreach, scheduling, talent-pool sourcing |
| Professional | $999 | 15 | ATS (Greenhouse), assessments, verification, gov-contractor LCAT mapping, analytics |
| Enterprise | $2,499 | unlimited | white-label branding on portals and email |
| Managed | $4,999+ | unlimited | everything; the agency's team operates it for the client |

Direct-hire placement fees are set per employer (default 15%, guarantee 90 days) and invoiced through Stripe.

## Government contractors

LCATs (`/lcats`) hold each labor category's minimum years, education with substitution rules, certification
alternatives and clearance. `govcon.qualify` is a deterministic checklist over **confirmed** candidate facts and
**verified** clearance only. It never uses model output. The staffing-plan CSV names a candidate only after they
consent to being named in that bid; until then it shows a placeholder.

## Integrations

| System | Module | Notes |
|---|---|---|
| Claude | `integrations/llm.py` | Temperature 0, JSON output, candidate text wrapped in `<data>` delimiters, guardrail system prompt; every output validated |
| Gmail, Google Calendar | `integrations/mail.py`, `calendar.py` | Per-agency OAuth tokens (Secrets Manager on ECS) |
| Greenhouse | `integrations/ats.py` | Harvest **v3** (OAuth client credentials). v1/v2 were retired on 31 Aug 2026. |
| Lever, Ashby, Greenhouse job boards | `integrations/jobboards.py` | Public posting APIs only, for business discovery |
| Stripe | `integrations/billing.py` | Invoices with idempotency keys; subscriptions; signed webhooks with replay protection |
| Verification vendors | `integrations/verification.py` | `manual` (staff record results) or a fake; plug a vendor in behind the same interface |
| Malware scanning | `storage.py` | ClamAV (compose) or GuardDuty Malware Protection for S3 (ECS) |

## Deploying to AWS

`infra/terraform` builds the proposal's target: ECS Fargate (API, workers, scheduler, migration task) in private
subnets, RDS PostgreSQL (encrypted, Multi-AZ, TLS-only), an ALB with OIDC sign-in for staff, and WAF managed rules
with rate limits on the public surface. It also creates a KMS-encrypted S3 document bucket with GuardDuty Malware
Protection, Secrets Manager, ECR with immutable tags, CloudWatch alarms and a GitHub OIDC deploy role scoped to one
protected environment. `.github/workflows/ai-recruitment-workflow-deploy.yml` builds, scans and pushes the image,
runs migrations and rolls the services. See [docs/deployment.md](docs/deployment.md) for the runbook and
[docs/compliance.md](docs/compliance.md) for how the features map to NYC Local Law 144, Colorado SB 26-189,
Illinois HB 3773, California's ADS regulations and the FCRA.

## Layout

```
recruitops/
  api.py, portal.py          staff API; portals, public jobs, Stripe webhook
  auth.py                    ALB OIDC verification, roles, portal magic links
  policy.py, pipeline.py     what agents may do; the only way stages change
  compliance.py, redact.py   consents, notices, explanations, impact ratios, deletion; redaction and quote checks
  agents/                    discovery, qualification, assessment, communication, delivery
  integrations/              Claude, Gmail, Calendar, Greenhouse, job boards, Stripe, verification
  queue.py, worker.py, scheduler.py, migrations/
  static/                    dashboard and portals (no external assets)
tests/                       workflow, governance, security
infra/terraform/             AWS
deploy/ecs-deploy.sh         release script used by the deploy workflow
```
