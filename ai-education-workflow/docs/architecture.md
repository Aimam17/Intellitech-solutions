# Architecture

## Shape

One modular backend (the plan: "a modular backend is sufficient for MVP; avoid unnecessary microservices"), run as
five ECS Fargate roles from one image:

| Role | Command | Does |
|---|---|---|
| api | `uvicorn eduflow.api:app` | teacher, student and parent pages and APIs |
| management | `uvicorn eduflow.management:app` | agent controls, dead letters, incidents, command center (separate service and ALB rule) |
| worker | `eduflow-worker` | claims jobs and runs the nine agents |
| scheduler | `eduflow-scheduler --once` | started every 5 minutes by EventBridge Scheduler; enqueues daily/weekly work |
| sandbox | `eduflow-sandbox` | one-shot task per student program: no secrets, no database, S3 endpoint only |

Data: RDS PostgreSQL 16 with pgvector (Multi-AZ in production), S3 with SSE-KMS for scans, crops and curriculum
files (GuardDuty Malware Protection tags each object; the document agent waits for a clean tag), Secrets Manager
for keys.

## Jobs, approvals and the agents

* **Queue.** `jobs` rows are claimed with `SELECT … FOR UPDATE SKIP LOCKED` and a lease; a crashed worker's lease
  expires and another picks the job up. Retries back off exponentially; after `job_max_attempts` a job is
  dead-lettered, an admin notification is recorded and Teams is alerted. Each job has an idempotency key, so a
  retried upload or a second scheduler never duplicates work.
* **Transactions.** A handler's writes commit with the job's success, or roll back together.
* **Policy.** Every consequential action is in `policy.py`. AUTOMATIC actions run; APPROVAL actions need an
  approved `Approval` row for exactly that action (a forged job is refused and audited); HUMAN_ONLY actions exist
  only as API calls made by a person (approve or override a grade, match a student, record consent, delete a
  student); FORBIDDEN actions (auto-release, labels, discipline, public ranking, tutoring on graded work, vendor
  training, advertising, inferring protected traits) have no code path. Unknown actions fail closed.
* **Agent controls.** A paused agent's jobs wait in the queue. Monthly AI budgets apply per organization and per
  agent; model work reschedules when a budget is reached (nothing breaks).

## How the plan's stack maps

The plan names a reference stack. The MVP keeps the parts that carry weight now and documents how the rest fits
("add, don't replace"):

| Plan | Here | Why / how to adopt later |
|---|---|---|
| Next.js / React portals | Static pages in `apps/` served by FastAPI (no build step), same-origin APIs | The APIs are the contract; a Next.js app can replace any page without backend changes. The CSP allows `'self'` only |
| CloudFront, WAF, Cognito or school SSO, API Gateway / ALB | ALB + WAF (managed rules, rate limits), optional CloudFront, Cognito (MFA, no self sign-up) by default or the school's OIDC | API Gateway adds nothing over the ALB for one backend; the ALB's signed OIDC header is verified by the API |
| FastAPI on ECS Fargate; S3 uploads; EventBridge, SQS | Same, with the PostgreSQL queue in place of SQS and EventBridge Scheduler for the clock | One durable store keeps jobs, approvals and grades in one transaction. SQS can feed the same handlers (`REGISTRY`) if volume needs it |
| Step Functions for durable jobs and approvals | Job rows + `Approval` rows with `on_approve` continuations | The same states (pending, approved, rejected; retries, dead letters) without a second state store. A Step Functions workflow could call the API per step |
| LangGraph for AI reasoning | Plain Python per agent, model calls only where judgement is needed, validated outputs | The plan's key decision: deterministic services first. A LangGraph graph can sit inside any handler without changing the gates |
| RDS PostgreSQL, pgvector, encrypted S3, optional DynamoDB job state | PostgreSQL holds job state too | DynamoDB is not needed at MVP scale |
| Textract, OpenCV, multimodal models | Textract or Claude vision for answer boxes; OpenCV for alignment, OMR and cleanup; PaddleOCR and Docling as optional extras (`.[paddle]`, `.[docling]`) | Answer sheets make OCR a small, checkable problem: one box at a time, with the crop shown to the teacher |
| SymPy | `services/mathcheck.py` with a whitelisted tokenizer, size limits and no `eval` of student input | |
| Terraform, Ansible, Docker | Terraform for AWS, immutable Docker images | Fargate tasks are not configured after boot, so Ansible has nothing to manage; use it for any self-hosted runners or on-premise district installs |
| Vault / Secrets Manager, KMS, IAM | Secrets Manager + KMS, least-privilege task roles | Vault can back the same environment variables through the ECS secrets integration if a district requires it |
| GitHub Actions or GitLab CI | GitHub Actions: lint, tests on SQLite and PostgreSQL+pgvector, migrations up/down, image scan (Trivy), read-only non-root container, stack test with ClamAV, Terraform validate + Checkov; deploy through OIDC to a protected environment | |
| CloudWatch, OpenTelemetry, Langfuse, Grafana, Datadog, Teams | CloudWatch logs and alarms, OTLP traces (Langfuse or any OTLP endpoint), Prometheus metrics + Grafana dashboard (`monitoring/grafana/eduflow.json`), Teams alerts | Datadog can ingest the same OTLP traces and Prometheus metrics. Logs and traces carry ids and counts only: no student names or answers |
| Kubernetes later | ECS now | The plan: ECS first to minimize overhead |
| Moodle, Canvas LMS, Open edX | Canvas through its REST API; Moodle and Open edX through LTI 1.3 Advantage (to be confirmed per platform) | |
| Metabase | Not bundled | Point it at a read replica with a role limited to aggregate views; never at raw student tables |
| React Flow | The management command center draws agents and their dependencies from `workforce.AGENTS` | A React Flow canvas can consume the same WebSocket snapshot |

## Isolation

Every row carries `tenant_id` (a teacher's own account, a tutoring center, a school, a district). Within a school,
teachers see only the classrooms they teach (`ClassroomTeacher`); school administrators see the school; district
administrators see aggregates across their schools with groups under 10 suppressed. Students and parents use
hashed, expiring, revocable access links (the token travels in the URL fragment, never in server logs). The
management API is a separate service. Shared command-center code is reused across businesses; data is not.

## Security of student work

* Uploads: type and magic-byte checks, size limits, no executables, ClamAV (or GuardDuty) before anything is read.
* OCR sees one answer-box crop at a time; free-form pages are read only by an approved multimodal vendor.
* Model prompts carry answer text and rubric criteria, never names; tutor messages are redacted of names, emails,
  phone numbers and links before they reach the model; rubric evidence must be a verbatim quote of the student's
  answer or the points are dropped.
* Student programs run in the sandbox: `python -I -S`, empty environment, CPU/memory/file/process limits, and in
  production a separate Fargate task whose security group only reaches S3. Expected outputs never enter it.
