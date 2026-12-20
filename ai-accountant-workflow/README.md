# Intellitech — governed AI back office for accounting firms

Six AI workers that handle email, documents, bookkeeping prep, scheduling and monitoring for a small or
midsize U.S. accounting firm. Accountants stay responsible for professional judgment and every financial
decision. This repository is the first build of the *AI Accounting Automation* proposal (December 2026).

> **Status: deployment-ready for a single-firm pilot.** Sign-in through the firm's Google Workspace SSO (with
> 2-Step Verification), role-based access per firm, database migrations, ClamAV scanning, crash-safe job leases,
> a pinned-image deploy over SSM with automatic rollback, nightly backups and CloudWatch alarms. CI runs the real
> production stack on every change. Before any real taxpayer data touches it, complete the compliance review in
> [Before the pilot](#before-the-pilot). Operator guide: [docs/deployment.md](docs/deployment.md).

## The six workers

| # | Worker | Module | What it does |
|---|--------|--------|--------------|
| 1 | Master orchestrator | `bots/orchestrator.py` | Routes each request to the other workers, waits until each one confirms its work, runs the monitoring check, writes the status reply from verified facts only, and escalates IRS mail, advice questions and unknown senders to a person. |
| 2 | Email management | `bots/email_bot.py` | Polls Gmail, identifies the client by verified address only, classifies the message, quarantines phishing, drafts replies, and sends them only once policy or an approval allows. |
| 3 | Document processing | `bots/document_bot.py` | Checks each file's type, magic bytes and size and scans for malware, removes duplicates by SHA-256, extracts fields, checks that subtotal + tax = total, and files the document by client, period and type. |
| 4 | Spreadsheet & accounting | `bots/accounting_bot.py` | Stages transactions, proposes categories (below 80% confidence they go to an accountant), matches bank debits to receipts, flags transactions with no receipt, and proposes postings for approval. All arithmetic uses `Decimal`. |
| 5 | AI secretary | `bots/secretary_bot.py` | Reads Google Calendar free/busy, proposes meeting slots in business hours, books the slot the client picks, follows up on missing documents, and prepares the daily briefing. |
| 6 | Monitoring, QA & compliance | `bots/monitoring_bot.py` | Checks each request for completeness and duplicates, reports daily metrics and AI spend against budget, and escalates dead jobs, overdue tasks and budget overruns. |

## How a request flows

The example from the proposal: a client emails her November bank statement and receipts, asks for her
expenses to be updated, and asks to meet next week.

```
email.ingest ─▶ email.triage ─▶ orchestrator.route ─┬▶ document.process ×3 ─▶ accounting.stage_document ─▶ accounting.reconcile
                                                    ├▶ secretary.propose_meeting
                                                    └▶ orchestrator.finalize (waits for all of the above)
                                                           └▶ monitoring.check_workflow ─▶ email.prepare_reply
                                                                                               └▶ [approval] ─▶ email.send
accounting.reconcile ─▶ [approval] ─▶ accounting.post_batch
```

Run it yourself, from this folder:

```bash
cd ai-accountant-workflow
pip install -e ".[dev]"
python -m intellitech.demo
```

The demo prints the inbox triage, the review queue, the reply that goes out after approval, the draft
expense report (Technology $425, Travel $86, Software $150, Office $1,605, Utilities $220 — **$2,486**, the
proposal's example) and the day's monitoring metrics. It also shows a phishing email being quarantined and
an email from an unknown sender being routed to staff, with no files stored.

## Governance

The permission table in section 09 of the proposal is implemented in `intellitech/policy.py`. It controls
every action a worker takes:

| Action | Mode |
|---|---|
| Categorize email, extract documents, file verified records, calculate totals | Automatic (audited) |
| Appointment reminders | Approval until `REMINDER_AUTO_SEND_ENABLED` after the pilot |
| Routine email replies | Draft-only until `EMAIL_AUTO_SEND_ENABLED` after the pilot |
| Financial reports | Draft only |
| Uncertain transaction categories (below the confidence threshold) | Accountant approval |
| Changes to official accounting records | Accountant approval |
| Sending sensitive financial information | Approval, even when auto-send is enabled |
| Tax advice, tax submissions, IRS correspondence | An authorized professional only. The worker opens a task and never acts itself. |
| Transferring funds, changing banking details | Forbidden |
| Any action not listed | Approval (unknown actions are refused by default) |

The policy is enforced in several layers, not only in the prompt:

- **Execution guard.** Any job that sends email, posts entries or changes records first calls
  `require_authorization`. The job runs only if the policy allows it or a recorded, approved request exists
  for *that same action*. A job someone forges or replays is refused, and the attempt is written to the
  audit log.
- **The model never routes work.** Claude returns labels from a fixed list, and code decides what happens
  next. Labels outside the list are dropped. Email and document text is passed to the model as delimited,
  untrusted data. The model has no tools.
- **Client identity.** Mail is linked to a client only on an exact match with one of that verified client's
  addresses. Display names don't count, and if two clients share an address, the mail matches neither.
- **Audit trail.** `audit_events` records who did what, by job, approval and correlation id. It redacts
  SSNs, account numbers and message bodies.
- **Tenant isolation.** Every row carries a `tenant_id`, and every API route and worker lookup checks it.
- **Identity and roles.** In production, staff sign in through oauth2-proxy with the firm's Google Workspace
  account. The proxy forwards the verified email with a secret only it knows, so nothing else can claim an
  identity. Each person has one role per firm (viewer, staff, accountant, cpa, owner). An approval is recorded
  against the signed-in person, never a typed name, and needs at least the role the policy names for that action.
  Someone who isn't a member of a firm gets the same "not found" as for a firm that doesn't exist.

## Reliability

These are the requirements from section 05 of the proposal. Jobs persist in the database, with:

- **Idempotency keys.** Polling, document intake, approvals and sends all deduplicate.
- **Retries with backoff.** Transient errors are retried with exponential backoff and jitter.
- **Dead-letter state.** A job that fails permanently stops and is marked dead. Staff can replay it with
  `POST /jobs/{id}/replay`.
- **Correlation ids.** One id ties together every job that belongs to a single client request.
- **No early "done".** A request counts as complete only once every job is confirmed and no approval is
  still waiting. An email is marked sent only after Gmail returns the sent message id.
- **All or nothing.** If a worker fails partway through, everything it wrote in that run is rolled back.

On PostgreSQL, workers claim jobs with `FOR UPDATE SKIP LOCKED`, so you can run several side by side. Each
claimed job carries a lease: if a worker dies mid-job, another worker picks the job up when the lease runs out,
and a job that was already on its last attempt goes to the dead-letter state instead. Workers finish their
current job before stopping on `SIGTERM`.

## Running it

### Local

All commands run from `ai-accountant-workflow/`.

```bash
pip install -e ".[dev]"
pytest -q                                   # 66 tests
uvicorn intellitech.api:app --reload        # API + review dashboard at http://localhost:8000/
intellitech-worker                          # in a second terminal
intellitech-scheduler                       # optional: mail polling + daily jobs
```

Create a firm and a client, then simulate an inbound email:

```bash
T=$(curl -s -XPOST localhost:8000/tenants -H 'content-type: application/json' \
      -d '{"name":"Rivera & Co. CPAs","slug":"rivera-cpas"}' | jq -r .id)
curl -s -XPOST localhost:8000/tenants/$T/clients -H 'content-type: application/json' \
      -d '{"name":"Maria Gomez","email_addresses":["maria@gomezdesign.com"],"verified":true}'
curl -s -XPOST localhost:8000/tenants/$T/email/simulate -H 'content-type: application/json' \
      -d '{"sender":"maria@gomezdesign.com","subject":"Meeting","body":"Can we meet next week?"}'
```

Locally the API runs in development mode: no sign-in, and each caller is treated as a platform administrator
(add `X-User-Email: you@example.com` to act as someone specific). Set `INTELLITECH_API_KEY` to require a key.
None of this is available in production.

The stand-in mailbox and calendar keep their state in `./data/fake`, so the API and the worker share them.
Open `http://localhost:8000/` and paste in the tenant id. You'll see the review queue and can approve
or reject each item there. The interactive API docs are at `/docs`.

### Connecting Gmail, Google Calendar and Claude

1. In the firm's Google Cloud project, enable the Gmail API and the Calendar API. Then create an OAuth
   client of type *Desktop*.
2. `pip install -e ".[google]"`, then run
   `python scripts/google_oauth.py --client-secrets client_secret.json --out data/google_token_<TENANT_ID>.json`.
   The script requests only the scopes it needs: read and label mail, create and send drafts, read free/busy,
   and create events.
3. Set the following in `.env`:

   ```
   INTELLITECH_MAIL_PROVIDER=google
   INTELLITECH_CALENDAR_PROVIDER=google
   INTELLITECH_GOOGLE_TOKEN_FILE=./data/google_token_{tenant}.json
   INTELLITECH_LLM_PROVIDER=claude
   INTELLITECH_ANTHROPIC_API_KEY=...
   ```

4. Run `intellitech-scheduler`. It polls mail every `INTELLITECH_POLL_MAIL_MINUTES` and runs the briefing at
   `INTELLITECH_DAILY_BRIEFING_AT` and the report at `INTELLITECH_DAILY_REPORT_AT` on business days, in the firm's
   time zone. The production stack runs it as its own container.

Processed Gmail messages get the label `Intellitech/Processed`. Quarantined messages get
`Intellitech/Quarantine` and are moved out of the inbox; nothing is deleted.

### AWS pilot

`infra/terraform` builds the single-firm pilot from section 08 of the proposal, hardened for real client data:

- one encrypted EC2 host (`t3.medium`, IMDSv2, termination protection) that accepts **no inbound traffic**. Staff
  reach the dashboard through SSM port forwarding to oauth2-proxy;
- images in ECR (immutable tags, scanned on push), deployed by a GitHub workflow through OIDC and SSM, with no
  stored AWS keys and no code built on the host;
- a KMS key with rotation for the volume, documents, backups, logs and images;
- an S3 document bucket that is versioned, KMS-encrypted, TLS-only and blocks public access, plus an ops bucket for
  release bundles and nightly database backups;
- Secrets Manager for the `.env` file;
- CloudTrail (including S3 data events), GuardDuty, VPC flow logs, CloudWatch alarms emailed to you, AWS Backup and
  weekly Patch Manager updates.

Setup, deploys, monitoring, backups, restore and rollback: **[docs/deployment.md](docs/deployment.md)**.

## API summary

All routes below sit under `/tenants/{tenant_id}` and check the caller's role in that firm (see the table in
[docs/deployment.md](docs/deployment.md#5-first-firm-and-first-users)). `GET /me` shows who you are signed in as.
`/health` (liveness) and `/ready` (database, migrations, ClamAV) need no sign-in.

| Route | Purpose |
|---|---|
| `GET /members`, `PUT /members`, `DELETE /members/{email}` | Who may act for the firm, and in which role (owner) |
| `POST /clients`, `PATCH /clients/{id}` | Manage clients, verified addresses, and the approved return-status text |
| `POST /email/poll`, `POST /email/simulate` | Poll the mailbox (`simulate` is for local testing only) |
| `POST /documents` | Upload a document through the secure portal (multipart) |
| `GET /approvals`, `POST /approvals/{id}/decision` | The review queue: `{"approve": true}`. For category reviews, add `"overrides":{"category":"Travel"}` |
| `GET /workflows/{correlation_id}` | Status of one request: `in_progress`, `awaiting_approval`, `complete` or `needs_attention` |
| `GET /jobs`, `POST /jobs/{id}/replay` | Jobs and dead-letter replay |
| `GET /tasks`, `PATCH /tasks/{id}` | Follow-ups for staff |
| `GET /transactions`, `GET /reports/expenses?client_id=&period=YYYY-MM&format=csv` | Bookkeeping staging and the draft expense report |
| `POST /appointments/{id}/book` | Book the slot the client picked |
| `GET /reports/daily`, `GET /audit` | Monitoring metrics and the audit trail |
| `POST /schedule/{daily-briefing,daily-report,poll-mail}` | Run a scheduled job now (the scheduler process does this on its own) |

## What's not built yet

These are deliberately left for later phases, following the proposal's "build first" order:

- **QuickBooks / Xero posting.** `QuickBooksLedger` is a placeholder. For the pilot, approved entries are
  marked `approved` and exported for the accountant to post by hand. Enable posting only after the review
  period.
- **OCR for scanned files and images.** These are filed and flagged `needs_review`. Plug Textract or
  Tesseract into `storage.extract_text`.
- **Microsoft Entra ID sign-in.** oauth2-proxy is configured for Google Workspace. Entra ID is a provider change
  in `deploy/render-config.sh`.
- **Outlook / Microsoft 365, Excel, the voice receptionist, DocuSign, Stripe and practice-management
  integrations.** Each one plugs in behind the existing `MailProvider`, `CalendarProvider` or
  `LedgerAdapter` interfaces.
- **High availability.** One host and one PostgreSQL. AWS recovers the instance from hardware failure and the
  database is backed up nightly and before each deploy, but there is no hot standby. Move to RDS and ECS Fargate
  when more than one firm depends on it.
- **A queue service.** The pilot uses a queue table in PostgreSQL. The proposal's SQS/EventBridge setup
  can replace it as volume grows.

## Before the pilot

These come from sections 09 and 12 of the proposal:

- [ ] Assess the FTC Safeguards Rule, the IRS taxpayer-data requirements (Pub. 4557), IRC §7216 (taxpayer
      consent before data goes to third parties such as model providers), and the applicable state privacy
      laws.
- [ ] Review the Anthropic, Google and AWS data-processing and retention terms. Use zero-data-retention
      where it's available.
- [ ] Measure a baseline of staff time, task volumes, error rates and response times *before* turning
      anything on.
- [ ] Test tenant isolation, prompt injection, backup restoration and the blocking of unauthorized actions
      against the real deployment. `tests/test_security.py` gives you a starting point.
- [ ] Get sign-off before setting `EMAIL_AUTO_SEND_ENABLED` or enabling accounting writes.

All targets and estimates (minutes saved per task, costs, accuracy) are hypotheses until the pilot measures
them.
