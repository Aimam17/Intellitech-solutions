# Database

PostgreSQL 16 in production (RDS), SQLite for local development and tests. The schema is in `mktflow/models.py`;
migrations are Alembic (`mktflow/migrations/versions`). CI applies them on PostgreSQL, checks that they match the
models, downgrades to base and upgrades again.

```bash
mktflow-migrate upgrade      # deploys run this as a one-off task before new containers start
mktflow-migrate check        # fails if models and migrations disagree
mktflow-migrate current
```

Production never creates tables at startup.

## Entities

| Domain | Tables |
|---|---|
| Businesses and access | `tenants` (mode, profile, compliance, sender, budgets, booking, pause, event key id, plan), `memberships` |
| Knowledge | `claims` (approved claims with evidence and expiry), `research_notes` |
| Campaigns and content | `campaigns` (code, kind, channels, offer, audience, caps, status), `content_items` (versions, claims findings, approvals, schedule), `assets`, `keywords` |
| CRM | `accounts`, `contacts` (source, lawful basis, consent, evidence), `suppressions`, `leads` (stage, five factors with evidence, flags, score, band), `meetings`, `proposals`, `subscriptions` |
| Outreach | `sequences`, `enrollments`, `messages` |
| Measurement | `events` (idempotency key per business), `touches`, `spend`, `recommendations` |
| Platform | `jobs`, `approvals`, `notifications`, `audit_events`, `llm_usage`, `agent_controls`, `incidents`, `billing_events` |

## Design rules visible in the schema

* Every row carries `tenant_id`.
* Pipeline stages: discovered → researched → qualified → outreach_approved → contacted → responded → demo_booked →
  proposal_sent → negotiation → closed_won / closed_lost → retention.
* Each lead factor keeps its value, evidence and who set it; unknowns stay null.
* `(tenant_id, idempotency_key)` is unique on events, so retries from products never double-count revenue.
* Erasing a contact deletes it and its messages and leads, and leaves a suppression row.
