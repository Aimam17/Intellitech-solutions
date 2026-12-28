# Commercial model, budget and projections

All prices and figures are the business plan's proposals and planning assumptions, to be validated with pilots.
They are not vendor quotes, forecasts or results.

## Teacher plans (enforced in `eduflow/plans.py`)

| | Free | Teacher Pro | Premium |
|---|---|---|---|
| Price | $0 | $19.99/month | $39.99/month |
| Students | 15 | 150 | 300 |
| Processed pages / month | 30 | 500 | 1,500 |
| Grading / assessments | limited (5 graded assignments, 2 generated sets a month) | yes | yes |
| Dashboards | basic | advanced | advanced |
| Tutoring | none | limited (300 tutor replies a month) | allowance (2,000) |
| LMS sync / parent reports | no | yes | yes |

Limits return `402` with the reason. Pages are metered per submission (`PageUsage`). Teacher plans check out
through Stripe (`POST /billing/checkout`); the signed webhook (`/billing/webhook`) activates or downgrades the plan.
The tutoring allowances are this implementation's reading of "limited" and "allowance": adjust in `plans.py`.

## Institutional contracts

| Customer | Proposed price |
|---|---|
| Tutoring center | $199-$499/month |
| Small private school | $499-$999/month |
| Mid-sized school | $999-$2,499/month |
| Large school | $2,499-$4,999/month |
| District | $15,000-$150,000+/year |
| Implementation / white-label | $2,500-$15,000 / custom |

Institutional limits come from the contract recorded on the organization (`settings.contract`: students, pages,
`monthly_usd` or `annual_usd`), invoiced by contract. White-label branding (display name, colors, logo) is stored
per organization and shown on the portals and printed sheets. Teachers covered by a school or district contract
belong to that organization, so they are not counted as separate subscribers.

## MVP budget ($40,000)

| Item | Budget |
|---|---|
| Business formation / legal; UX | $4,000 |
| Teacher/student portals; backend | $10,000 |
| AI agents; OCR and grading | $9,000 |
| LMS integrations; curriculum knowledge base | $4,500 |
| Cloud; security and privacy | $4,000 |
| Educational consultant / QA; marketing | $4,500 |
| Contingency | $4,000 |

Initial funding target: $40,000 development + $39,000 six-month lean reserve = $79,000.

## Monthly operations

| Resource | Lean | Growth |
|---|---|---|
| AWS infrastructure | $300 | $1,500 |
| AI model usage | $500 | $4,000 |
| OCR processing | $200 | $2,000 |
| Database and storage | $150 | $750 |
| Monitoring and security | $150 | $750 |
| Software integrations | $200 | $1,000 |
| Customer support | $1,500 | $6,000 |
| Educational consultants | $1,000 | $3,000 |
| Marketing and sales | $1,500 | $8,000 |
| Legal and insurance | $750 | $2,000 |
| Miscellaneous | $250 | $1,000 |
| **Total** | **$6,500** | **$30,000** |

AI spend is capped per organization (`EDUFLOW_LLM_MONTHLY_BUDGET_USD`) and per agent (management API); actual
usage is in `GET /tenants/{org}/billing` and `GET /platform/finance`.

## First-year scenarios

| | Conservative | Base | Aggressive |
|---|---|---|---|
| Paying teachers | 500 | 2,000 | 6,000 |
| School contracts | 5 | 20 | 60 |
| District contracts | 0 | 2 | 5 |
| Revenue | $117,000 | $504,000 | $1,848,000 |
| Operating expenses | $140,000 | $300,000 | $900,000 |
| Operating surplus | -$23,000 | $204,000 | $948,000 |
| Margin | -19.7% | 40.5% | 51.3% |

Base case: teachers 2,000 × $24 × 6 paid months = $288,000; schools 20 × $1,200 × 6 = $144,000; districts 2 × $36,000
recognized = $72,000. Exit MRR $78,000 (ARR $936,000 with full retention); surplus after the $40,000 startup cost
$164,000. If districts deliver only 6 months of service, revenue is $468,000 and surplus $168,000 before startup
costs. Scenarios exclude churn, refunds, collection failures, founder pay and taxes.

Scale milestone: 10,000 teachers × $24 + 100 schools × $1,200 + 10 districts × $5,000 = $410,000 MRR ($4.92M ARR).

Productivity illustration: 10 hours/week × 65% = 6.5 hours/week, 234 hours over 36 weeks, $8,190 at $35/hour of
productivity value (not necessarily payroll savings). The pilot measures the real figure (`docs/roadmap.md`).

## Positioning

Gradescope, MagicSchool AI, Brisk Teaching, Khanmigo, Wayground, IXL, SchoolAI and Formative show the category is
real. The plan differentiates through the connected grading-to-reassessment loop, supported handwriting through
answer sheets, teacher-controlled review and measured outcomes, not through presumed competitor gaps.
Go-to-market: 5-10 teacher pilots, tutoring companies and private schools, then district procurement and
partnerships; teacher referrals and the free plan support acquisition.

Future products named in the plan: AI Grader, Assessment Studio, Tutor, Classroom Analytics, School Intelligence,
District Intelligence, test preparation, corporate training and an education API.
