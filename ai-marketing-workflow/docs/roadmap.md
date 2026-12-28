# Roadmap

The proposal's eight-week MVP plan against this code.

| Week | Proposal | Status here |
|---|---|---|
| 1 | Infrastructure, business configuration, auth, tenant permissions | Terraform (ECS, RDS, S3, WAF, Cognito), eight business configs, ALB sign-in, roles per business |
| 2 | Master orchestrator and research agent | job queue, approvals, policy, per-agent controls; research notes and briefs |
| 3 | Lead discovery, scoring, CRM and suppression list | CSV imports with source and basis, five-factor scoring with evidence, pipeline, suppression |
| 4 | Content, outreach drafts, review and approval queue | drafts against approved claims, claims checker, versions, approvals, sequences |
| 5 | Sales routing, demo scheduling, proposal workflow | booking page, meetings, proposal PDFs with signed links, checkout links, follow-ups |
| 6 | Analytics, attribution and live agent dashboard | signed events, touches, attribution window, KPIs, portfolio, command center |
| 7 | Approved ads, creative generation, spend limits and controls | ad drafts for approval, creative cards, spend import, caps and `spend.guard` |
| 8 | Pilot first business; measure, refine, document | the demo runs AI Flooring end to end; a real pilot needs the steps below |

## Before the first pilot

1. Fill in AI Flooring's sender (verified SES identity) and postal address, approved claims with evidence, and the
   real website.
2. Confirm the test price ($499/mo) or change the offer.
3. Import an authorized dealer list with its lawful basis.
4. Connect product events (demo requests, trials) with the business's event secret.
5. Run for several weeks before reading channel comparisons; the platform says "too early" below its minimum
   samples.

## Later (not built)

* A contracted lead data adapter (Apollo or similar) once its terms allow outreach use.
* Direct ad-platform reporting imports (Google, Meta, LinkedIn APIs) and social scheduling APIs.
* Shopify and Amazon order events for e-books.
* A Next.js front end and React Flow view of agent runs, if the static apps become limiting.
* pgvector retrieval over reviewed brand material.
* Launch order after flooring: DevSecOps, recruitment, accounting, education, e-books, clipping, health (health
  only after clinical partnerships and compliance review).
