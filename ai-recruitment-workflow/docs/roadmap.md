# 60-day MVP roadmap and launch gates

The overview's delivery plan (section 07), with what this build covers in each week and how to check the launch gates.

| Week | Deliverable | In this build |
|---|---|---|
| 1 | Business agreements, AWS foundation, database and CI/CD | Owner-approved employer agreements; Terraform (VPC, RDS, ECS, ALB, WAF, S3, KMS, Secrets Manager); Alembic migrations; CI with tests, scans and a gated deploy |
| 2 | Master agent and employer discovery | Orchestrator (queue, policy table, approvals, per-agent controls); business discovery from public job boards with documented prioritization signals |
| 3 | Candidate sourcing, resume parsing and deduplication | Talent-pool and semantic search, licensed imports, malware-gated text extraction (pypdf, optional Docling), duplicate flags and merges by a lead, candidate preferences |
| 4 | Evidence-based matching and approval gates | Verbatim-quote evidence per approved criterion, no score or rank; pipeline gates; human-only decisions |
| 5 | Communication and interview coordination | Reviewed outreach and follow-ups, status updates, opt-outs, slots, booking, rescheduling, structured guides, note summaries |
| 6 | Technical assessment and verification integrations | Standardized exercises with accommodations; consent-based verification with FCRA steps |
| 7 | Dashboards, billing and reporting | Command center, analytics (conversion, cost, revenue, retention, satisfaction), finance report, Stripe invoices, subscriptions, add-ons and per-use billing |
| 8 | Security, fairness testing and controlled pilot launch | Impact-ratio monitoring, access reviews, Checkov/Trivy, launch-readiness check |

## Launch gates

Check them at any time with `GET /tenants/{id}/launch-readiness` (owner) or
`recruitops-admin launch-check --agency <slug>`:

| Gate | Passes when |
|---|---|
| `pilot_employers` | At least three employers have owner-approved fees and terms |
| `authorized_data_access` | No live candidate record comes from an expired data licence |
| `orchestration` | No dead-lettered job in 7 days and a daily report in the last 4 days |
| `consent` | Every active application has the candidate's processing consent |
| `matching_evidence` | No candidate past screening has AI evidence that no person reviewed |
| `human_approvals` | Every sensitive action needs a person or is forbidden |
| `tenant_isolation` | Covered by the automated security tests on every build |
| `billing` | Stripe is configured and every approved employer has a billing email |
| `accessible_assessments` | No exercise with an open accommodation request is overdue |
| `access_review` | An access review was completed in the last 90 days |
| `fairness_testing` | No stage is below the impact-ratio threshold |
| `approved_criteria` | Every open requisition has approved criteria |
| `counsel_review` | The owner recorded counsel's review (`PUT /tenants/{id}/launch/counsel-review`) of: employment discrimination, ADA, FCRA, NYC Local Law 144, privacy, and agency licensing |

Passing every gate shows that the controls are in place and in use. Human review alone does not guarantee legal
compliance.

## Next steps (from the overview)

* Validate employers' willingness to pay, and recruitment data costs, before major development.
* Start with the internal agency.
* Introduce SaaS in months 4–5, and white-label and government workflows in month 6, subject to pilot results.

The platform already supports each step: plans, white-label branding (enterprise) and GovTalent are switched on per
agency when the pilot results justify it.
