# 120-day roadmap, pilot and launch gates

## Roadmap (plan section 09) and what exists

| Weeks | Deliverable | Status in this repository |
|---|---|---|
| 1-2 | Business, privacy and educational requirements; AWS, Terraform and CI/CD | Terraform, CI and deploy workflow; privacy controls and [security/](../security/) docs. Legal review is a launch gate, not code |
| 3-4 | Auth, classes, student records, uploads and teacher portal | Cognito/OIDC at the ALB, roles, classrooms, rosters (CSV, LMS), consent, uploads with malware scanning, teacher page |
| 5-6 | OCR, deterministic grading, rubric evaluation and teacher review | Answer sheets + OMR + OCR crops, grading by format, QA, review queue, overrides |
| 7-8 | Gradebook, topic analytics and student profiles | Gradebook, dashboard, question statistics, profiles, mastery, gaps |
| 9-10 | Curriculum retrieval, question generation and validation | Knowledge base (pgvector), builder, validation, verdicts, assignment |
| 11-12 | Student practice, notifications and Google Classroom | Student portal, practice checks, tutor, notification rules, Google Classroom (plus Canvas, Microsoft, Clever, ClassLink adapters) |
| 13-14 | Agent monitoring, billing, reporting and security controls | Management API, alarms, metrics, Stripe, weekly/semester reports, audit log |
| 15-16 | Teacher pilot, accuracy evaluation, privacy/security review, controlled launch | Pilot metrics and launch gates below; the pilot itself has not happened |

## Pilot acceptance targets and how they are measured

`GET /tenants/{org}/pilot/metrics` (school admin). Each figure comes with its sample size.

| Measure | Target | Measured as |
|---|---|---|
| Objective grading | 99%+ validated accuracy | share of deterministic proposals (exact, alternates, SymPy, tests, OMR) the teacher kept unchanged |
| Answer extraction | 95%+ on supported formats | share of OCR/OMR readings the teacher did not correct |
| Rubric scoring | agreement with independent teacher grading | exact and within-one agreement and quadratic weighted kappa between drafts and teacher grades. For an *independent* check, have a second teacher grade a sample blind before seeing drafts |
| Time savings | 50-70% measured reduction | review time recorded per approval against the teacher's own baseline minutes per paper (set on the assignment) |
| Generated assessments | 95%+ teacher acceptance after review | accepted or edited / reviewed questions |
| Teacher satisfaction | 4.5/5 or higher | in-app ratings (`POST /feedback`) |
| Uptime | 99.9% target | CloudWatch ALB and service alarms (not computed by the app) |
| Student improvement | against baseline and comparable instruction | topic change over 30 days for students who completed targeted practice vs. those who did not. Observational, not a controlled study |

## Launch gates

`GET /tenants/{org}/pilot/launch-gates` or `eduflow-admin launch-check --org <slug>` (exit code 2 until ready):
objective grading ≥99% on ≥100 decisions, extraction ≥95% on ≥100, rubric within-one ≥90%, time savings ≥50%,
generated acceptance ≥95%, satisfaction ≥4.5, a DPA or district contract on file, no open incidents, and recorded
privacy/security, accessibility and legal reviews (`PUT /pilot/reviews`). The plan's recommendation stands: prove
accuracy, time savings and learning improvement with 5-10 teachers before scaling.

## Expansion stages

* **Stage 1 (months 1-3):** mathematics grading and the teacher dashboard ($15K-$25K).
* **Stage 2 (months 3-6):** targeted assessments, student portal, supervised tutoring, classroom integrations
  ($40K cumulative MVP).
* **Stage 3 (months 6-18):** parent and mobile portals, school/district analytics, multilingual and white-label.
  Already present in MVP form: the parent portal, school and district analytics with suppression, English/Spanish
  portals and reports, organization branding. Mobile apps, more languages and more subjects' standards are next.
