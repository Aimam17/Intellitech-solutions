# SaaS packages, sign-up and agent checks

This is phases 0 and 1 of the SaaS build plan. Agencies choose one of three packages; each higher package switches on
more AI agents. Prices and limits are **proposed test figures, not confirmed pricing** (`recruitops/plans.py`).

| | Starter | Growth | Scale |
|---|---|---|---|
| Proposed price | $299 / month | $999 / month | $2,499 / month |
| Agents | Orchestrator, Intake, Sourcing, Qualification, Communication, Interview | + Discovery, Candidate brief, Assessment, Contracts and finance, Monitoring | + Verification, ATS sync, Client assistant, GovTalent |
| Agents in total | 6 | 11 | 15 |
| Staff seats | 2 | 10 | 30 |
| Open roles at once | 5 | 25 | unlimited |
| Clients | 3 | 15 | unlimited |
| AI budget a month | $50 | $200 | $600 |
| Contract recruiting | no | yes | yes |
| White label | no | no | yes |

`internal` (the founders' own agency) and `managed` (the done-for-you service) have no limits and are set by the
platform operator. Agencies stored under the old names keep working: `professional` reads as Growth and
`enterprise` as Scale.

## How a package is enforced

* **Jobs.** The worker checks the agency's package before running any job. A job owned by an agent outside the
  package is closed without running (`package.blocked` in the audit log, error names the package that includes
  it). The scheduler does not queue such jobs at all.
* **Duties every agency needs run whatever the package:** the retention sweep, AI-use notices, adverse-outcome
  explanations, the daily health report, per-use billing and the daily package sweep (`plans.ALWAYS_ON_JOBS`).
* **API.** Features answer 402 with the package that includes them (`plans.require_feature`).
* **Limits.** Adding a staff member, a client or opening a role past the limit answers 402.
* **AI budget.** Each agency's monthly budget is its package allowance plus owner-approved top-ups
  (`POST /tenants/{id}/ai-topups`, billed as a usage item when Stripe is connected). At 80% the owner gets a task
  once a month; at 100% model work waits until next month or a top-up. Recruiting work itself keeps going.

## Changing package

`POST /tenants/{id}/package/change` (owner). Upgrades take effect at once and Stripe prorates. Downgrades wait for
the end of the billing period (`pending_change` on `GET /tenants/{id}/package`); the daily sweep applies them.
Nothing is deleted: jobs for agents the new package does not include are closed, not run. Choosing the current
package again cancels a scheduled downgrade.

Stripe prices: `RECRUITOPS_STRIPE_PRICES` keys `starter`, `growth`, `scale`.

## Self-serve sign-up and the free trial

```
POST /api/v1/agencies          (Idempotency-Key header) -> 201 {receipt_id, status: pending_verification}
  intake agent emails a verification link from the platform mailbox
GET  /api/v1/agencies/verify   -> pending_approval
POST /platform/agencies/{id}/approve   (platform admin) -> trialing, Growth, 14 days, owner membership created
daily package sweep: trial over and nothing bought -> paused (features answer 402; data is kept)
```

* Sign-up needs agency name, owner name, work email, package and acceptance of the terms; phone, website and markets
  are optional. A retry with the same key returns the same receipt; the same key with different content is a 409.
* A trial agency works with **test data only**: candidate and client emails must be on example.com, example.org,
  example.net or a `.test` domain, and licensed imports are refused. Live data unlocks when the agency has paid
  (`active`) **and** completed onboarding.
* **Onboarding form** (`PUT /tenants/{id}/onboarding`, owner): legal name, address, billing email, sender email,
  recruiting types (direct hire and/or contract; contract needs Growth or Scale), hiring states; logo, default fee
  and markup are optional.
* The platform mailbox sends sign-up mail: in production add a `platform` entry to `RECRUITOPS_GOOGLE_TOKENS`.

## Agent checks

`recruitops-admin agent-check --all --out agent-check-report` proves each agent works before any website is built.
It starts an isolated copy of the platform (temporary SQLite database and file store), seeds a Scale agency and a
Starter agency with fixed synthetic people, walks the whole flow through the real API and worker, and checks each
agent. Mail, calendar and billing are always fakes, so a check never contacts anyone.

Every built agent must pass:

1. its own scenario (for example: quotes appear word for word in the résumé; nothing is scored automatically;
   companies are ranked, never people);
2. at least one job succeeded and none was dead-lettered;
3. every job has an audit entry;
4. a retried job repeats nothing (same key, same job);
5. AI cost is recorded against a known agent;
6. no scores, rankings or verdicts in its output;
7. no candidate names or email addresses in the logs;
8. the Starter agency's data is untouched;
9. an agent outside Starter is refused for the Starter agency.

All 15 agents now have their own scenario and pass with the fake model; an agent without code would be reported as
"not built yet". CI runs the fake-model check on every change and keeps the report for 30 days.

`--live` uses the configured model (`RECRUITOPS_LLM_PROVIDER=claude` and its key) under `--max-usd` (default $5 per
test agency, enforced through `RECRUITOPS_LLM_BUDGET_CEILING_USD`). An agent is **verified** when it passes with the
fake model and with the real model and a founder has read the outputs the report lists.

To run it without putting a key on anyone's laptop: create the GitHub environment `recruitops-agent-check` with the
secret `RECRUITOPS_ANTHROPIC_API_KEY`, then run the workflow *ai-recruitment-workflow agent check (real model)* by
hand (choose the cap and, optionally, the agents). Download the report artifact, read each agent's outputs, then
record the sign-off and commit it in a pull request:

```bash
recruitops-admin agent-signoff --report agent-check.json --agent intake --agent qualification --by "Dana Lee" \
  --notes "read every output; criteria and quotes accurate"
```

The command refuses a report that is not from a live run, an agent that did not pass, or a missing name. Sign-offs
live in [agent-verification-log.md](agent-verification-log.md).

## Engineering checks added in phase 0

* `mypy` on the modules listed in `pyproject.toml` (the new SaaS modules first; widen the list over time).
* `api-contract.json`: routes, parameters, request fields, response codes and schemas. CI fails when the API
  changes without the file; regenerate with `recruitops-admin openapi > api-contract.json` and review the diff.
* Secret scan with gitleaks on every change.
