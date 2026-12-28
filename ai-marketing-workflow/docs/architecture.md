# Architecture

## Components

```
Browser apps (dashboard, portal, studio, sales) ──▶ API (FastAPI) ──▶ PostgreSQL ◀── worker ×N (13 agents)
Prospects: landing pages, booking, unsubscribe, proposal links ──▶ API (public routes)       ▲
Products / n8n: signed events ──▶ /events/{tenant}          scheduler (every 5 min) ──▶ jobs ┘
Mail pipeline: replies, bounces, complaints ──▶ /hooks/{tenant}/email
Stripe ──▶ /billing/webhook                                 management API (:8001, operator network)
```

| Process | Entry point | Does |
|---|---|---|
| api | `uvicorn mktflow.api:app` | staff API and apps, public routes, approvals, audit |
| management | `mktflow.management` | agent controls (pause, budget), incidents, command center across businesses; platform admin + `X-Management-Token` |
| worker | `mktflow-worker` | claims jobs with `SELECT … FOR UPDATE SKIP LOCKED`, runs the agent handler, retries with backoff, dead-letters after 5 attempts |
| scheduler | `mktflow-scheduler` | enqueues periodic jobs with idempotency keys (below) |
| migrate | `mktflow-migrate upgrade` | one-off task before each release |

## Agents and jobs

Each job type belongs to one agent (`mktflow/workforce.py`), so a pause, a budget or a dashboard panel for an agent
covers all its jobs.

| Agent | Jobs |
|---|---|
| master | `campaign.launch`, `campaign.pause`, `event.process`, `privacy.retention` |
| market_research | `research.brief` |
| lead_discovery | `leads.import`, `leads.discover` |
| strategy | `strategy.plan` |
| content | `content.draft`, `content.publish` |
| creative | `creative.render` |
| seo | `seo.brief`, `seo.import` |
| social | `social.publish_due` |
| paid_ads | `ads.prepare`, `spend.guard`, `ads.spend_import` |
| email_outreach | `outreach.enroll`, `outreach.approve_sequence`, `outreach.send_due`, `reply.process`, `message.send` |
| qualification | `lead.score` |
| sales_crm | `meeting.confirm`, `proposal.draft`, `proposal.send`, `sales.followups` |
| analytics | `analytics.daily`, `monitoring.daily` |

`mktflow/policy.py` sorts every action into **automatic** (research, drafting, scoring, reply classification,
spend guard, analytics), **approval** (with the role that may approve), **human only** and **forbidden**
(inventing contacts, sensitive audiences, sending to suppressed addresses, spending over a cap, unapproved claims,
unauthorized sources, autonomous payments). When the person asking already holds the approving role, their action
is the approval and the job runs at once; otherwise a pending approval is created and nobody may approve their own
request.

## Schedule

| Every | Jobs |
|---|---|
| 15 minutes | `spend.guard` (also while paused), `outreach.send_due`, `social.publish_due` |
| hour | `sales.followups` |
| day | `analytics.daily`, `monitoring.daily`, `privacy.retention` |

## Multi-business isolation

* Every row carries `tenant_id`; every staff route is under `/tenants/{tenant_id}` and checks a membership.
* Roles: viewer < marketer < manager < owner, plus a compliance-reviewer flag. Platform admins create businesses
  and see the portfolio.
* Public routes resolve the business from a signed token (unsubscribe, proposal) or verify an HMAC signature made
  with that business's own event secret (`/events`, `/hooks`). A secret for one business cannot sign for another.
* The pause switch is per business and checked by every send, post and launch.

## Identity

In production the ALB signs staff in (Cognito with MFA, or OIDC) and the API verifies the ALB's signed
`x-amzn-oidc-data` token. `MKTFLOW_AUTH_MODE=dev` trusts an `X-User-Email` header and is refused in production.

## Storage

Assets, imports and proposal PDFs go to S3 (KMS) in production or a local folder in development. Uploads are
type-checked by content and scanned (ClamAV locally, GuardDuty Malware Protection for S3 in AWS) before use.
