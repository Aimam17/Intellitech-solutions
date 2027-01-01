# Commercial offerings and portals

The overview's offerings (section 04) and how each one is sold and enforced. Prices are the overview's proposed
prices: planning figures to validate with customers. Validate vendor costs, licensing and trademark availability
for the product names before using them publicly.

| Offering | Proposed price | How it works in RecruitOps |
|---|---|---|
| AI Recruiter SaaS | $299 / $999 / $2,499 a month | Packages `starter`, `growth`, `scale` (`plans.py`; old names `professional` and `enterprise` map to Growth and Scale). Each package switches on agents and sets limits ([saas-packages.md](saas-packages.md)). Stripe subscription checkout: `POST /tenants/{id}/billing/checkout`; changes: `POST /tenants/{id}/package/change`. |
| Direct-hire agency | 12–20% of annual salary | Each employer's fee and terms are proposed by a lead and applied only when the owner approves (`POST /employers/{id}/agreement`). Fees outside `fee_percent_min`–`fee_percent_max` are refused. A placement is invoiced only after the candidate accepted the offer and a lead approved the invoice. |
| Managed recruitment workforce | $4,999+ a month | Plan `managed`: every feature; the agency's team operates the platform for the client. Priced per client. |
| TalentVerify | $25–$150 per verification | Metered: each completed verification for a SaaS agency records one unit at the agency's price (`unit_prices`, set by the platform operator within the range). Units are reported to the agency's Stripe subscription on the 1st of each month (`billing.report_usage`). |
| TalentAssess | $49–$199 per assessment | Metered per assigned exercise, the same way. |
| GovTalent AI | $999–$4,999 a month | Add-on with tiers `team` ($999), `program` ($2,499) and `enterprise` ($4,999). It unlocks the government-contracting features (LCAT mapping, staffing plans) on any plan. Checkout: `POST /tenants/{id}/billing/checkout-addon`. The platform operator can also grant it (`PUT /platform/tenants/{id}/commercial`). |
| Candidate career plan | $9.99 a month after a 30-day free trial | One plan replaces the earlier CareerAI tiers: résumé feedback (5 a month), job matches, interview practice and a salary guide, on top of a free account. Details: [candidate-plan.md](candidate-plan.md). |

The founder's own agency is the `internal` plan and is never metered. `GET /platform/finance` (platform admins)
shows recurring revenue by plan, add-ons, CareerAI and metered usage, next to the overview's planning figures.

## CareerAI safeguards

CareerAI is **off** until two switches are on: the platform setting `RECRUITOPS_CAREERAI_ENABLED` and the agency's
setting `careerai_enabled`. Have counsel review it first, because:

* **Fees to job seekers.** Many states restrict or forbid employment agencies from charging applicants fees. Even when a career-tools subscription is legal, it must be clearly separate from placement services.
* **No pay-to-win.** Subscribing must never change how an application is handled. Recruiters cannot see who subscribes. Résumé feedback is stored only on the subscription, not as evidence or notes. The job list shows the same public roles anyone sees on the agency's job page.
* **Privacy.** Feedback is generated from the redacted résumé, appears in the candidate's data export, and is deleted with the rest of their data.

The launch gate `counsel_review` includes agency licensing and fee rules for this reason.

## Application portals

| Portal | Where | Capabilities |
|---|---|---|
| Admin / finance | Dashboard: Command center, Finance, Jobs; `/platform/*` for the operator | Agent controls (pause, monthly AI caps), billing (plans, add-ons, per-use charges), expenses, the finance report against the planning scenarios, dead-letter replay |
| Recruiter | Dashboard: Review queue, Tasks, Prospects, Requisitions, Candidates, Employers | Requisitions and criteria, candidate pipeline, duplicates and merges, preferences, assessments, approvals, agreements |
| Employer | `/portal/employer` (magic link) | Submit jobs, review candidates and evidence, record interview, offer (salary and start date) or decline, 30/60/90-day check-ins |
| Candidate | `/portal/candidate` (magic link) | Profile, résumé, preferences, assessments and accommodations, interview booking and rescheduling, accept or decline an offer, application status, check-ins, data rights, CareerAI |
| Compliance | Dashboard → Compliance; `/compliance/*` | Consents, notices and privacy requests; audit trail; access reviews; fairness monitoring (impact ratios); the policy table |
