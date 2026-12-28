# EduFlow: AI education and student performance platform

A teacher-first platform that grades tests and homework, finds curriculum-level learning gaps, generates targeted
practice and tracks progress. It implements the *AI Education Platform Business Plan & MVP* (December 2026). The
teacher approves official grades and instructional decisions. The AI prepares, proposes and checks; it never
releases a grade, contacts a parent or labels a student on its own.

> **Status.** This is an MVP codebase with tests, infrastructure and CI. It is not a deployed service. The plan's
> figures (accuracy targets, time savings, revenue scenarios) are planning assumptions. Pilot metrics are measured
> from teacher decisions once real classes use the product. "Aligned with FERPA/COPPA" describes the controls built
> in; it is not a certification or legal advice.

## The loop

```
Teacher portal ──► orchestrator ──► document processing ──► grading ──► grading QA ──► teacher review
 (answer keys,       (routing,         (answer sheets: ArUco     (exact, SymPy,  (calibrated      (approve /
  rubrics,            budgets,          alignment, signed QR,     sandboxed      thresholds,      override with
  curriculum)         approvals)        OMR bubbles, OCR crops)   tests, rubric  consistency)     a reason)
                                                                  drafts)                              │
     ┌─────────────────────────────────────────────────────────────────────────────────────────────────┘
     ▼
 release (teacher) ──► LMS passback ──► analytics (evidence, 60-day mastery estimates, gaps) ──► assessment
                                                                                                generation
 parent reports ◄── communication (drafts; teacher approves) ◄── tutoring (supervised hints) ◄── (validated,
                                                                                                 teacher assigns)
 monitoring: failures, costs, approvals waiting, agreements, retention ── runs across every stage
```

Nine agents (`eduflow/workforce.py`): **orchestrator**, **document_processing**, **grading**, **grading_qa**,
**analytics**, **assessment_generation**, **tutoring**, **communication** and **monitoring**. They run as jobs on a
PostgreSQL leased queue. Each agent can be paused or capped through the separate management API.

## What is in the plan, and where it is

| Plan section | Implementation |
|---|---|
| 01 Agent workflow, 9 agents | `eduflow/agents/` (documents, grading, learning, operations), `workforce.py`, `policy.py` (what each action needs: automatic, teacher approval, human only, forbidden) |
| 02 Grading by format | `services/grading.py`: exact match (MC/TF), approved alternates + SymPy + optional semantic check (fill-in), SymPy equivalence with partial credit (math, `services/mathcheck.py`), rubric drafts with verbatim evidence (short answer; essays always reviewed), multimodal + review (diagrams), sandboxed tests (code, `services/sandbox.py`) |
| 02 Example batch (600 answers → 564 / 36) | `services/quality.py` routes uncertain answers. Confidence thresholds are **calibrated** per method from teacher decisions (99% target, 30-sample minimum) |
| Handwritten / scanned work | `services/answersheet.py`: printable sheets with ArUco corner markers and an HMAC-signed QR code; perspective correction; bubble fill ratios; answer-box crops to OCR (`services/ocr.py`: Textract, Claude vision, PaddleOCR optional). Free-form photos are read by the multimodal provider and always reviewed |
| 02 Personalized cycle | Approved grades → `LearningEvidence` → 60-day, half-life-weighted mastery estimates (≥3 items) → gaps open below 60%, close at 75% → builder weights topics by need → teacher assigns → new results update the profile. No permanent labels |
| 03 Teacher dashboard | `apps/teacher`: class KPIs, topic estimates, students table, review queue with crops, assignments, answer-sheet printing, scan upload, release, practice builder, roster and login cards, alerts and approvals, reports, tutoring log. Question-level stats (difficulty, discrimination, common wrong answers) |
| 04 Student experience | `apps/student`: assignments, digital answers, photo upload, released grades with feedback and explanations, practice with instant checks, supervised tutor; English/Spanish |
| 04 Assessment builder | `services/assessments.py`: grades 1-12; beginner/intermediate/advanced/adaptive; MC/short/written/mixed; individual/group/class; 5-50 questions; answer key, explanations, rubric. Every draft is validated (keys solve the equation, options distinct, rubric present, on topic, deduplicated); acceptance is measured |
| 04 Notification rules | `services/rules.py`: grade drop ≥10 pts, difficulty on a topic in 3 assessments, 40% of a class below 60%, missing work, uncertain grading, +10 points or topic mastery (0.85), weekly/semester reports, processing failures (worker → admin alert). Thresholds are settings |
| 04 Tutoring rules | `services/tutoring.py`: paused while a graded test or quiz is open; never on a graded question; hint levels 1-3 that never state the final answer; safety messages flag the teacher and point to a trusted adult and 988; consent and plan allowance |
| 05 Architecture | FastAPI on ECS Fargate, ALB + WAF (+ optional CloudFront), Cognito (default) or school OIDC, RDS PostgreSQL 16 + pgvector, KMS-encrypted S3 + GuardDuty malware scanning, EventBridge Scheduler, Secrets Manager, CloudWatch/OTel/Prometheus/Grafana, Teams alerts. See [docs/architecture.md](docs/architecture.md) for how LangGraph, Step Functions, SQS, DynamoDB, Next.js, Vault, Ansible and Datadog map |
| 05 Separate management API | `eduflow/management.py`: its own service and ALB rule; platform admin **and** `X-Management-Token`; agent pause/caps, dead-letter replay, incidents, live command center (WebSocket) |
| 06 Curriculum knowledge base | `services/curriculum.py`: licensed or teacher-approved documents only (licence recorded), chunked, tagged by standard and topic, embedded (pgvector), retrieved with classroom-level access control. Common Core and Florida B.E.S.T. sample standards in `data/standards.json` |
| 06 Integrations | `integrations/lms.py`: Google Classroom, Canvas, Microsoft Teams for Education (Graph), Clever (rosters only), ClassLink OneRoster. Rosters import, coursework is created, approved grades pass back. LTI 1.3 is documented as to-be-confirmed per platform |
| 06 Database entities | `eduflow/models.py`, migration `0001_baseline_schema`; see [database/README.md](database/README.md) |
| 07 Commercial model | `eduflow/plans.py`: Free / Teacher Pro / Premium limits enforced (students, pages, tutoring, LMS, reports); institutional contracts; Stripe checkout and signed webhook |
| 08 Budget and projections | `services/finance.py` (`GET /platform/finance`): the plan's budget, monthly costs, scenarios, productivity value, beside live recurring revenue and AI/page usage. See [docs/commercial.md](docs/commercial.md) |
| 09 Roadmap and pilot targets | `services/pilot.py`: objective accuracy, extraction accuracy, rubric agreement (exact, within one, weighted kappa), time savings, generated-question acceptance, satisfaction, observational improvement, each with its sample size; launch gates (`eduflow-admin launch-check`). See [docs/roadmap.md](docs/roadmap.md) |
| 09B Governance | Privacy (`services/privacy.py`, [security/](security/)): DPA and COPPA school authorization before processing; export; deletion; retention after contract end + 60 days; approved AI vendors only; district analytics suppress groups under 10; WCAG 2.2 AA target; fairness tests |

## Run it

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest -q                 # unit, workflow, security/privacy, operations
eduflow-demo              # the whole loop with stand-in AI/OCR/mail: data/demo/answer-sheets.pdf, scanned-stack.pdf
uvicorn eduflow.api:app --reload      # http://localhost:8000 (teacher), /student, /parent; /docs for the API
eduflow-worker            # in another terminal: runs the agents
```

In development, sign in on the teacher page with the *Dev sign-in* box (it sends `X-User-Email`). Create an
organization as a platform admin (`EDUFLOW_PLATFORM_ADMINS`) with `POST /tenants`, or use `eduflow-admin create-org`.

The full stack (PostgreSQL + pgvector, ClamAV, migrations, API, management API on :8001, worker, scheduler):

```bash
cp .env.example .env && echo "POSTGRES_PASSWORD=$(openssl rand -hex 16)" >> .env
docker compose up -d
```

Production: [docs/deployment.md](docs/deployment.md) (Terraform in `infrastructure/terraform`, GitHub Actions
deploy with OIDC, migrations as a one-off task).

## Typical teacher flow (API)

1. `POST /tenants/{org}/classrooms`, then `POST .../roster` (CSV) and `POST .../login-cards`.
2. `POST .../classrooms/{id}/assignments` with questions and answer keys (or rubrics), then `.../publish`.
3. Paper: `GET .../assignments/{id}/answer-sheets` (PDF), scan the stack, `POST .../uploads`. Digital: students answer in the portal.
4. `GET .../classrooms/{id}/review`: decide the routed answers (`POST /answers/{id}/decision`; a changed grade needs a reason).
5. `POST .../assignments/{id}/approve-ready` (or per paper), then `POST .../release` (optionally `lms_passback`).
6. `GET .../dashboard`, `.../students/{id}/profile`, `.../assignments/{id}/stats`.
7. `POST .../generate` → review drafts (`/verdicts`) → `/assign`.
8. `POST /tenants/{org}/reports/generate` → approve in `GET /approvals` → parents receive them.

## Layout

```
apps/             teacher, student, parent and manage pages (static, no build step)
eduflow/
  agents/         the nine agents' job handlers
  services/       grading, mathcheck, answersheet, ocr, sandbox, quality, analytics, curriculum, assessments,
                  tutoring, rules, reports, privacy, pilot, finance
  integrations/   llm (Claude), embeddings (Voyage), lms, mail (SES), billing (Stripe), alerts (Teams)
  api.py          staff API; api_insights.py (analytics, builder, approvals, billing, pilot); portal.py; management.py
  migrations/     Alembic (PostgreSQL with pgvector; SQLite for development)
infrastructure/   Terraform (ECS, RDS, S3, WAF, Cognito, sandbox task, management service, alarms)
security/         privacy and compliance, data security, AI vendors, accessibility, incident response
monitoring/       Grafana dashboard and alert notes
database/         entity map and migration notes
tests/            unit, workflow, fairness, security, privacy, operations
```
