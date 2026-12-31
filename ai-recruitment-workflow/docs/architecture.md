# Architecture

This page maps the workflow overview's technical architecture (section 05) to what is built. Where the overview
names a tool and RecruitOps uses an equivalent, the reason is given. "Built" means it is in this folder and tested
in CI. "Optional" means it is in the code and the Terraform, but switched off until you configure it.

## The agent workforce

`recruitops/workforce.py` defines the master orchestrator and fourteen workers. Every job in the queue belongs to
exactly one of them, so controls, budgets, metrics and the command center all use the same names. The agency's
package decides which agents run ([saas-packages.md](saas-packages.md)). The table lists the original nine;
the six added with the packages are Intake (`intake.notify`, `intake.agency_verification`), Candidate brief
(`brief.draft`), Contracts and finance (`contracts.invoice`, `contracts.reserve_check`), ATS sync (`ats.reconcile`),
Client assistant (`assistant.answer`) and GovTalent (`govcon.screen_pool`).

| Agent | Jobs it owns | Who decides |
|---|---|---|
| Master orchestrator | the queue, policy table and approvals (`queue.py`, `policy.py`, `approvals.py`, `pipeline.py`); `placement.invoice`, `employer.apply_agreement`, `billing.report_usage` | The policy table, then named people |
| Business discovery | `discovery.scan`, `discovery.brief`, `discovery.pitch` | A recruiter approves each pitch |
| Candidate sourcing | `sourcing.search`, `sourcing.embed`, `sourcing.import`, `document.process` | A lead approves licensed imports; a lead merges duplicates |
| Qualification | `requisition.draft_criteria`, `qualification.extract` | A recruiter approves criteria and reviews evidence |
| Technical assessment | `assessment.assign`, `assessment.summarize` | A person scores every rubric item |
| Verification | `verification.run` | A person resolves every discrepancy |
| Communication | outreach, templates, replies, opt-outs, follow-ups, status updates, submissions to employers, AI-use notices | First contact, follow-ups and free text are reviewed |
| Interview coordination | `interview.propose`, `book`, `reschedule`, `guide`, `summarize` | Interviewers; the employer decides |
| Monitoring & analytics | `monitoring.daily`, `compliance.retention_sweep` | Compliance officers get tasks |

The orchestrator can pause any agent or cap its monthly AI spend per agency (`PUT /tenants/{id}/agents/{agent}`,
owner only). A paused agent's jobs wait in the queue; nothing is skipped. Agents run concurrently wherever their
jobs are independent: workers lease jobs with `FOR UPDATE SKIP LOCKED`, and each job carries its own idempotency key.

## Overview stack → RecruitOps

| Overview | RecruitOps | Status |
|---|---|---|
| Next.js / React portals | Five portals as dependency-free pages served by the API (`static/`): admin/finance and recruiter (dashboard tabs), employer, candidate, compliance | Built. Same capabilities without a second runtime to patch and scan. A Next.js front end can call the same API later. |
| CloudFront + WAF + Cognito | WAF (regional, on the ALB) is always on. CloudFront in front of the ALB: `enable_cloudfront`. Staff sign-in: the agency's own IdP through the ALB's OIDC action, or Cognito with MFA (`auth_provider = "cognito"`). | Built; CloudFront and Cognito optional |
| API Gateway / ALB + FastAPI on ECS Fargate | ALB + FastAPI on Fargate (API, worker, scheduler, migration task) | Built |
| Multi-tenant isolation | Agency scoping in every query, plus PostgreSQL row-level security on all 52 agency tables, bound per request, portal session and job ([data-separation.md](data-separation.md)) | Built |
| LangGraph master orchestrator | Policy-gated orchestrator: a durable Postgres job queue, a policy table every action passes through, approvals with an `on_approve` job, and a pipeline that refuses skipped gates | Built. Equivalent control without a graph runtime. The workflow is a state machine (`pipeline.TRANSITIONS`) plus durable jobs, which is what LangGraph would add; adding LangGraph would not change who decides. |
| Step Functions + EventBridge + SQS / DLQ | EventBridge Scheduler runs the scheduler every 5 minutes (`scheduler_mode = "eventbridge"`, the default). The leased Postgres queue gives durable states, idempotency keys, bounded retries with backoff, a dead-letter state with replay, and Teams escalation. | Built. One transactional store means an agent's writes and its job state commit together, which SQS cannot do. |
| Eight worker agents + authorized integrations | See above. Integrations: Claude, Gmail/Google Calendar, Greenhouse Harvest v3, Lever, Bullhorn, public job boards, Stripe, verification vendors, Voyage embeddings | Built (Lever and Bullhorn need credentials per employer) |
| RDS PostgreSQL / pgvector + encrypted S3 | RDS PostgreSQL 16 (encrypted, Multi-AZ, TLS only) with pgvector for semantic talent-pool search; KMS-encrypted S3 with GuardDuty malware scanning | Built; semantic search optional (`embedding_provider`) |
| Terraform | `infra/terraform` | Built |
| Ansible | Not used: Fargate has no hosts to configure. Configuration is the task definition (Terraform), the image (Dockerfile) and the release script. | Not needed |
| Docker | `Dockerfile`, `docker-compose.yml` | Built |
| GitHub Actions or GitLab CI | GitHub Actions (CI and a gated deploy) | Built |
| Vault | AWS Secrets Manager with KMS (two secrets: app and integrations) injected as ECS secrets | Built. Same role in an AWS-only stack; Vault can be added through the ECS secrets interface if the agency already runs it. |
| IAM / KMS | Least-privilege task, execution, deploy (GitHub OIDC) and scheduler roles; one KMS key for RDS, S3, logs and secrets | Built |
| Trivy, Checkov, GuardDuty | Trivy scans the image; Checkov scans Terraform (justified exceptions are inline); GuardDuty scans uploads | Built |
| Docling / PyMuPDF for résumés | pypdf and a DOCX reader by default; Docling optional (`document_parser = "docling"`, `pip install .[docling]`) | Built. PyMuPDF is not used: its AGPL licence does not suit a hosted SaaS without a commercial licence. |
| Greenhouse / Lever / Bullhorn | `integrations/ats.py` | Built |
| Authorized sourcing APIs | Public job-board APIs for discovery; licensed imports with a recorded licence; the agency's own talent pool. Scraping is forbidden by policy. | Built |
| Email / calendar | Gmail and Google Calendar | Built |
| Stripe | Placement invoices, SaaS subscriptions, add-ons, CareerAI, per-use invoice items, signed webhooks | Built |

## Live command center

| Overview | RecruitOps |
|---|---|
| Next.js + React Flow + WebSockets | Dashboard → Command center: the agents as a dependency graph with live state, queue counts, AI spend, caps and pause/resume. Updates over a WebSocket (`/tenants/{id}/ws/command-center`) behind the ALB sign-in; development falls back to polling. |
| Langfuse for AI traces and costs | OpenTelemetry spans with GenAI attributes (model, tokens, cost, agent), exported over OTLP/HTTP to Langfuse's `/api/public/otel` endpoint (or any collector). No prompt or output text is sent. |
| Grafana / Prometheus and OpenTelemetry | `/metrics` (bearer token) with job, queue, approval, AI cost and API latency metrics. With `enable_managed_prometheus`, an ADOT sidecar remote-writes to Amazon Managed Prometheus. Import `deploy/grafana/recruitops.json` into Grafana. |
| CloudWatch / Datadog | CloudWatch logs and alarms (SNS). Datadog can receive the same OTLP traces and Prometheus metrics. |
| Teams for alerts | A dead-lettered job, approvals waiting longer than 24 hours, overdue legal explanations and fairness flags post to a Teams Workflows webhook |
| Restrict controls; redact candidate data from telemetry | Agent controls are owner-only. Metrics, spans, alerts and command-center activity carry ids, job types, route templates, counts and costs only. Alerts strip anything that looks like an email address or phone number. |

## Failure handling

* **Durable states:** every job has a status, attempt count, lease and last error.
* **Idempotency:** each job has an idempotency key. Messages, invoices, ATS submissions and usage items also carry provider-side keys, so a retry never sends or bills twice.
* **Bounded retries:** retries use exponential backoff up to `job_max_attempts`.
* **Dead letter:** after the last attempt a job is dead-lettered. Teams is alerted and the job can be replayed from the Jobs tab.
* **Escalation:** the daily report raises tasks and Teams alerts for dead jobs, stale approvals, overdue legal explanations and fairness flags.
