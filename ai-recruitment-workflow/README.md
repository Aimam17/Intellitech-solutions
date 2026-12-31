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

The build follows the *AI Recruitment Workflow Overview*: one master orchestrator coordinates specialized agents
(`recruitops/workforce.py`). Every job in the queue belongs to one agent, so controls, budgets, metrics and the
command center use the same names. Agencies pick one of three packages (Starter, Growth, Scale), and each higher
package switches on more agents: see [docs/saas-packages.md](docs/saas-packages.md), which also covers self-serve
sign-up, the free trial and `recruitops-admin agent-check`, the harness that proves each agent works.
[docs/intake-forms.md](docs/intake-forms.md) lists the public and portal forms (employer inquiry, candidate sign-up,
profile, résumé upload and builder, client onboarding, role requests).
[docs/contract-recruiting.md](docs/contract-recruiting.md) covers contracts, timesheets, invoices, margin and the cash
reserve rule; [docs/briefs-and-inbox.md](docs/briefs-and-inbox.md) the sales inbox, versioned candidate briefs, client
access per search, the client assistant, ATS sync and GovTalent screening.
[docs/data-separation.md](docs/data-separation.md) explains how agencies' data is kept apart in the code and by
PostgreSQL row-level security; [docs/demo-agency.md](docs/demo-agency.md) the `seed-demo` command; and
[docs/text-reminders.md](docs/text-reminders.md) opt-in interview reminders by text. See [docs/architecture.md](docs/architecture.md) for how the overview's
stack maps to this build.

| Agent | What it does here | Who decides |
|---|---|---|
| Master orchestrator | Leased job queue, policy table, approvals, retries, dead-letter escalation to Teams, per-agent pause and monthly AI caps, agreement and invoice execution, per-use billing | Policy table; named people |
| Business discovery | Scans public Greenhouse / Lever / Ashby job boards on a watchlist; prioritizes **companies** from documented hiring signals (open roles, seniority, recency, location fit, cleared roles, existing client); drafts pitches | A recruiter approves each pitch |
| Candidate sourcing | Talent-pool keyword and semantic search (pgvector; listed in neutral order, never ranked), licensed imports, malware-gated résumé parsing, duplicate flags, candidate preferences. **No scraping.** | A lead approves imports and merges duplicates |
| Qualification | Drafts **job-related** criteria (refuses proxies); finds **verbatim quotes** as evidence for each approved criterion, and reports gaps as "not found" | A recruiter approves criteria and reviews evidence; **no score, no rank** |
| Technical assessment | Standard exercises per requisition with accommodations; quotes passages against the rubric | A person scores every rubric item |
| Verification | Consent-based certification, employment, education and background checks; flags objective discrepancies | A person resolves every discrepancy; clearance is never inferred |
| Communication | Reviewed outreach and one reviewed follow-up, status updates, AI-use notices, submissions to the employer, opt-outs, daily send limits | First contact, follow-ups and free text need approval |
| Interview coordination | Calendar slots, booking, candidate rescheduling (limited, then a coordinator), structured guides, note summaries | Interviewers; the employer decides |
| Monitoring & analytics | Daily report: funnel conversion, cost, placements, revenue, retention, satisfaction, impact ratios, stale approvals, access-review reminders | Compliance officers and owners get tasks and alerts |

### The twelve lifecycle steps

| Step | Output / control | Where |
|---|---|---|
| 1 Discover employer | Prioritized prospect list | Dashboard → Prospects; `GET /leads`, `GET /discovery/signals` |
| 2 Secure agreement | Human-approved fees and terms | A lead proposes (`POST /employers/{id}/agreement`), the owner approves; submissions and placements wait for it |
| 3 Import requisition | Documented job criteria | Recruiter, or the employer portal (job arrives as a draft); criteria approved by a person |
| 4 Source candidates | Authorized candidate records | Applications, referrals, licensed imports, talent pool; duplicates flagged |
| 5 Qualify | Evidence and missing information | Evidence report per criterion |
| 6 Assess and verify | Job-relevant results; consent | Exercises with accommodations; consent-gated verification, FCRA steps |
| 7 Recruiter review | Approved shortlist | Human-only stage moves with job-related reasons |
| 8 Submit candidates | Employer receives approved profiles | Candidate **and** a second staff member approve; portal, Greenhouse, Lever or Bullhorn |
| 9 Coordinate interviews | Calendar and feedback | Booking, rescheduling, employer decisions in the portal |
| 10 Offer and acceptance | Employer decision; candidate acceptance | Employer records salary and start date; **only the candidate** accepts (portal, or recorded with evidence) |
| 11 Onboard and invoice | Start date and placement fee | Placement within the approved fee range; a lead approves the Stripe invoice |
| 12 Follow up | Guarantee, retention and satisfaction | Day 30/60/90 check-ins with 1–5 ratings from candidate and employer; guarantee-end task; retention in analytics |

Failure handling: durable job states, idempotency keys (jobs, messages, invoices, ATS submissions, usage items),
bounded retries with backoff, a dead-letter state with replay, and escalation to Teams. Retries never repeat outreach
or invoices.

### Portals

* **Command center and admin/finance** (dashboard): live agent graph over a WebSocket, pause/resume and AI caps (owner), expenses and the finance report against the overview's planning scenarios.
* **Recruiter** (dashboard): review queue, tasks, prospects, requisitions and pipelines, evidence, candidates, employers and agreements. Staff sign in through the load balancer (the agency's identity provider, or Cognito with MFA).
* **Candidate** (`/portal/candidate#t=…`): status, consents, human-only review, accommodations, résumé, preferences, submission approval, assessments, interview booking and rescheduling, offer acceptance, check-ins, data rights, voluntary self-identification and optional CareerAI.
* **Employer** (`/portal/employer#t=…`): submit roles, review candidates and recruiter-reviewed evidence, record interview/offer/decline, check-ins.
* **Compliance** (dashboard): consents, notices, privacy requests, audit trail, access reviews and fairness monitoring.

Public job pages (`/jobs/{agency}`) take applications with consent and an AI-use explanation. Portal links are
single-purpose magic links: the token travels in the URL fragment (never in server logs), is stored only as an
HMAC, and expires.

## How decisions stay with people

`recruitops/policy.py` is the single table every agent action goes through. Unknown actions fail closed (they
need a lead's approval).

| Mode | Actions |
|---|---|
| Automatic (audited) | lead discovery and briefs, criteria **drafts**, talent-pool search, text and evidence extraction, interview slots/booking/rescheduling/guides/summaries, verification requests, reply classification, AI-use notices, retention check-ins, per-use billing, CareerAI advice, daily report |
| Approval (named role) | first outreach, follow-ups and free-text messages, pitches, submissions, adverse-outcome explanations, FCRA pre-adverse and final notices, employer fees and terms (owner), invoices, refunds (owner), licensed imports (lead) |
| Human only | advancing or rejecting a candidate, scoring assessments, resolving verification discrepancies, verifying clearance, employer selection, approving criteria, merging duplicates, accepting an offer (the candidate), pausing agents (owner), access reviews |
| Forbidden | ranking candidates, inferring protected characteristics, inferring deception (face, voice or otherwise), inferring clearance, scraping, automatic rejection |

Further guardrails, each covered by tests:

* Stage changes go through `pipeline.move` only. It refuses skipped stages and rejections without a job-related reason code. It refuses submissions the candidate has not approved, and placements that have not been recorded.
* Evidence quotes must appear verbatim in the redacted document the model saw. Invented quotes are dropped and counted. A requirement with no evidence is reported as "not found", never guessed.
* The model never sees names, contact details, addresses, ZIP codes, graduation years, ages, pronouns or protected-trait lines.
* Demographic self-identification lives in its own table. Only compliance officers see it, in aggregate impact-ratio reports. No recruiter view or model prompt contains it.
* Approvers cannot approve their own requests. Submissions need the candidate's approval and a second staff member.
* Monthly model spend has a budget per agency, and optionally per agent. Jobs pause, rather than fail, when it is reached.
* Placements need the owner-approved agreement, the candidate's own acceptance of the offer, and a fee inside the agency's range.
* Telemetry, alerts and the command center carry ids, counts and costs only, never candidate data.

## Run it locally

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest -q                     # 76 tests (SQLite); set RECRUITOPS_TEST_DATABASE_URL to run them on PostgreSQL (needs pgvector)
python -m recruitops.demo     # agreement → intake → apply → AI notice → evidence → interview → submission → offer → acceptance → placement → invoice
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

## Commercial offerings

All seven offerings from the overview are implemented; prices are proposed planning figures
([docs/commercial.md](docs/commercial.md)):

| Offering | Price | Mechanism |
|---|---|---|
| AI Recruiter SaaS | $299 / $999 / $2,499 a month | Packages `starter` (6 agents), `growth` (11) and `scale` (15, white label), with seat, role, client and AI budget limits ([docs/saas-packages.md](docs/saas-packages.md)) |
| Direct-hire agency | 12–20% of base salary | Owner-approved per-employer agreements; Stripe invoices after a lead's approval |
| Managed recruitment workforce | $4,999+ a month | Plan `managed` |
| TalentVerify | $25–$150 per verification | Metered per completed verification; billed monthly to the subscription |
| TalentAssess | $49–$199 per assessment | Metered per assigned exercise |
| GovTalent AI | $999–$4,999 a month | Add-on unlocking LCAT mapping and staffing plans on any plan |
| Candidate career plan | $9.99 a month after a 30-day free trial | Free account for every candidate; trial then one plan (résumé feedback, job matches, interview practice, salary guide); live charges off until counsel signs off; never visible to recruiters ([docs/candidate-plan.md](docs/candidate-plan.md)) |

## Government contractors

LCATs (`/lcats`) hold each labor category's minimum years, education with substitution rules, certification
alternatives and clearance. `govcon.qualify` is a deterministic checklist over **confirmed** candidate facts and
**verified** clearance only. It never uses model output. The staffing-plan CSV names a candidate only after they
consent to being named in that bid; until then it shows a placeholder.

## Integrations

| System | Module | Notes |
|---|---|---|
| Claude | `integrations/llm.py` | Temperature 0, JSON output, candidate text wrapped in `<data>` delimiters, guardrail system prompt; every output validated |
| Gmail, Google Calendar | `integrations/mail.py`, `calendar.py` | Per-agency OAuth tokens (Secrets Manager on ECS); events cancelled on reschedule |
| Greenhouse | `integrations/ats.py` | Harvest **v3** (OAuth client credentials). v1/v2 were retired on 31 Aug 2026. |
| Lever | `integrations/ats.py` | `POST /opportunities?perform_as=…` with the résumé as `resumeFile`; origin `agency` |
| Bullhorn | `integrations/ats.py` | OAuth refresh → `/rest-services/login` (BhRestToken) → `PUT entity/Candidate` and `entity/JobSubmission` |
| Lever, Ashby, Greenhouse job boards | `integrations/jobboards.py` | Public posting APIs only, for business discovery |
| Stripe | `integrations/billing.py` | Invoices with idempotency keys; subscriptions, add-ons, CareerAI; per-use invoice items; signed webhooks with replay protection |
| Voyage AI | `integrations/embeddings.py` | Embeddings of the redacted skills summary for pgvector search (`voyage-4`, 1024 dimensions) |
| Microsoft Teams | `integrations/alerts.py` | Workflows webhook; ids and counts only |
| Prometheus, OpenTelemetry, Langfuse | `telemetry.py` | `/metrics` (bearer token), OTLP/HTTP spans with GenAI attributes; no candidate data |
| Verification vendors | `integrations/verification.py` | `manual` (staff record results) or a fake; plug a vendor in behind the same interface |
| Malware scanning | `storage.py` | ClamAV (compose) or GuardDuty Malware Protection for S3 (ECS) |
| Résumé parsing | `storage.py` | pypdf and DOCX by default; Docling optional |

## Deploying to AWS

`infra/terraform` builds the overview's target: ECS Fargate (API, workers, migration task, and the scheduler run by
EventBridge Scheduler every 5 minutes) in private subnets, RDS PostgreSQL 16 with pgvector (encrypted, Multi-AZ,
TLS-only), an ALB with staff sign-in (the agency's OIDC provider or Cognito with MFA), optional CloudFront in front,
and WAF managed rules with rate limits on the public surface. Optional Amazon Managed Prometheus with an ADOT sidecar
feeds the Grafana dashboard in `deploy/grafana`. Checkov runs on the Terraform in CI. It also creates a KMS-encrypted S3 document bucket with GuardDuty Malware
Protection, Secrets Manager, ECR with immutable tags, CloudWatch alarms and a GitHub OIDC deploy role scoped to one
protected environment. `.github/workflows/ai-recruitment-workflow-deploy.yml` builds, scans and pushes the image,
runs migrations and rolls the services. See [docs/deployment.md](docs/deployment.md) for the runbook and
[docs/compliance.md](docs/compliance.md) for how the features map to NYC Local Law 144, Colorado SB 26-189,
Illinois HB 3773, California's ADS regulations and the FCRA. [docs/roadmap.md](docs/roadmap.md) has the 60-day
roadmap and the launch gates (`recruitops-admin launch-check`).

## Layout

```
recruitops/
  workforce.py               the agents and which jobs each owns
  plans.py                   packages: agents, limits, AI budget per package
  saas.py                    sign-up, trial, onboarding form, package changes, Idempotency-Key handling
  agentcheck.py              recruitops-admin agent-check: proves each agent works with synthetic data
  api.py, api_ext.py         staff API: pipeline; agents, command center, agreements, finance, access reviews
  portal.py, portal_ext.py   portals (offers, preferences, check-ins, CareerAI), public jobs, Stripe webhook
  candidates.py, launch.py   duplicates, merges, preferences; launch gates
  finance.py, telemetry.py   analytics and finance report; metrics and traces
  auth.py                    ALB OIDC verification, roles, portal magic links
  policy.py, pipeline.py     what agents may do; the only way stages change
  compliance.py, redact.py   consents, notices, explanations, impact ratios, deletion; redaction and quote checks
  agents/                    discovery, qualification, assessment, communication, delivery, lifecycle
  integrations/              Claude, Gmail, Calendar, Greenhouse, Lever, Bullhorn, job boards, Stripe, Voyage, Teams
  queue.py, worker.py, scheduler.py, migrations/
  static/                    dashboard and portals (no external assets)
tests/                       workflow, governance, security, overview features
infra/terraform/             AWS
deploy/ecs-deploy.sh         release script used by the deploy workflow
deploy/grafana/              Grafana dashboard for the Prometheus metrics
```
