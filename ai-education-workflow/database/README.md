# Database

PostgreSQL 16 with pgvector in production (RDS), SQLite for local development and tests. The schema is in
`eduflow/models.py`; migrations are Alembic (`eduflow/migrations/versions`). CI applies them on PostgreSQL,
checks that they match the models, downgrades to base and upgrades again.

```bash
eduflow-migrate upgrade      # deploys run this as a one-off task before new containers start
eduflow-migrate check        # fails if models and migrations disagree
eduflow-migrate current
```

Production never creates tables at startup (`checks.require_migrated`). Migration `0001` runs
`CREATE EXTENSION IF NOT EXISTS vector`.

## Entities by the plan's domains (section 06)

| Domain | Tables |
|---|---|
| Identity | `tenants` (organizations: teacher, tutoring center, school, district; district → schools), `memberships`, `classrooms`, `classroom_teachers`, `students`, `enrollments`, `guardians`, `consents`, `data_agreements`, `portal_tokens` |
| Curriculum | `standards` (Common Core, Florida B.E.S.T., the organization's own), `curriculum_documents`, `curriculum_chunks` (`embedding vector(1024)`), `rubrics`, `assignments`, `questions` (answer keys, tests, topics, standards) |
| Submission and scoring | `submissions` (proposed and approved score, match method, review time), `student_answers` (reading, confidence, crop, method, proposal, evidence, error tags, teacher decision), `grade_overrides` |
| Learning | `learning_evidence` (only from approved grades), `mastery_snapshots` (weekly), `learning_gaps`, `generation_requests` (builder specs, drafts, validation, verdicts), `tutor_sessions`, `tutor_messages` |
| Operations | `jobs`, `approvals`, `notifications`, `messages`, `reports`, `audit_events`, `llm_usage`, `agent_controls`, `incidents`, `lms_connections`, `page_usage`, `billing_events`, `feedback` |

## Design rules visible in the schema

* Grades exist twice: the proposal (method, confidence, evidence) and the teacher's decision. Only approved grades
  are released, reported, synced or used as evidence.
* There is no "at risk", ability or behaviour column. Mastery is computed from recent evidence on demand.
* Consent and agreements are records with who, when and how.
* Every row carries `tenant_id`.
* Deleting a student removes their work, answers, crops, evidence, tutoring, reports, messages, guardians and consents.
  It leaves a tombstone with no identity.
