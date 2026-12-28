# Commercial model

All prices, budgets and timelines below come from the overview and are proposed or illustrative. They are not
validated, negotiated or results. No partnerships are implied.

## Customers

| Customer | Value | Product here |
|---|---|---|
| Homeowner | Free basic visualization, material selection, early budget estimates, contractor requests | Homeowner app, showcase catalog, budget ranges, consent-based sharing |
| Flooring contractor | Recurring SaaS for takeoffs, estimates, proposals, customer management and job costing | Contractor app, modules below |
| Retailer / manufacturer | Product catalog integration and a white-label visualizer for their websites | Catalog import, authorized textures, `/v/{key}` embed |

Primary revenue: contractor subscriptions. Secondary: white-label licensing, qualified leads, premium features.

## Modules (one platform; `floorflow/plans.py`)

| Module | Proposed price | What it unlocks |
|---|---|---|
| AI Floor Visualizer | Free / premium | Photo previews and design comparison (free for homeowners; premium flag for companies) |
| AI Floor Measure | $99+/month | Plan calibration and tracing, scan import, site verification |
| AI Floor Estimate | $149+/month | Estimates, review and sign-off, proposals |
| AI Flooring CRM | $299+/month | KPIs and funnel, crews and scheduling, material orders, invoices, job costing |
| AI Flooring Marketplace | Qualified lead fees | Appear in homeowner suggestions; receive authorized requests |
| White-label Visualizer | $499+/month | Embeddable visualizer with the company's catalog and quote requests |

Self-serve checkout uses Stripe prices per module (`stripe_prices`); the webhook turns a module on after payment.

**Marketplace fees** follow the overview's advice to introduce them only after building supply and demand: fees are
off by default. A lead carries a fee only when the platform has enabled fees (`floorflow-admin marketplace-fees
--enable`) and the company has accepted a disclosed per-lead amount in its settings. Suggestions are never ranked by
payment: verified companies first, then alphabetical.

## Competitive landscape (from the overview)

| Competitor | Existing focus |
|---|---|
| Roomvo | Flooring and product visualization for retail sites |
| MeasureSquare | Takeoff, material estimation, waste optimization and bids |
| magicplan | Room scanning, floor plans, estimates and approvals |
| Planner 5D | Interior design and 3D modeling |
| Houzz Pro | Contractor sales and project management |
| Matterport | Digital twins and spatial visualization |

The overview's positioning: one integrated homeowner-to-contractor design and quoting workflow, where the same
geometry drives the preview, the takeoff and the price. Market figures in the overview were carried forward from
earlier research and were not refreshed.

## Investment and timeline (illustrative)

MVP target $35K–$60K over 12–16 weeks, founder-led engineering, ten agents. Running costs to watch: Claude usage
(capped per company and per agent), worker CPU for rendering (or a GPU host if SAM 2 is used), RDS, NAT, S3 and SES.
The command center figures in the overview (booked revenue, conversion, margin) were simulated; the dashboard here
computes them from real records per reporting period.
