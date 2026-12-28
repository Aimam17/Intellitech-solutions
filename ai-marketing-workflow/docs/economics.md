# Economics (scenarios, not forecasts)

`mktflow/services/economics.py` reproduces the proposal's examples so they can be recalculated with real pilot
numbers (`GET /economics/cohort`, `GET /economics/arr`, `mktflow-admin cohort`). All figures below are the
proposal's scenarios and **proposed test prices, not confirmed pricing or forecasts**. ARR is a point-in-time run
rate, not first-year revenue.

## B2B cohort

1,000 prospects × 10% qualified × 10% close = **10 customers**. At $499/mo: **$4,990 MRR**; six months:
**$29,940**. $1,500 acquisition spend → **$150** spend-only CAC. At 75% gross margin, six-month contribution after
that spend: **$20,955** (excluding fixed costs and other acquisition expenses).

## Optional SaaS tiers (`mktflow/plans.py`)

| Tier | Suggested monthly price |
|---|---|
| Starter | $299 |
| Pro | $999 |
| Agency | $2,499 |
| Managed workforce | $4,999+ |

At $999/mo, 10 / 25 / 50 / 100 / 250 customers = $119,880 / $299,700 / $599,400 / $1,198,800 / $2,997,000 ARR.

## Example $5,000 monthly allocation (`business-configs/*.json`)

| Business | Test budget |
|---|---|
| Flooring | $1,500 |
| DevSecOps | $1,250 |
| Recruitment | $1,000 |
| Education | $750 |
| E-books | $500 |

## Proposed test prices in the business configs

Flooring $499/mo, recruitment $999/mo, DevSecOps $2,500/mo, education $19.99/mo, Pristine $14.99/mo, e-book
bundle $10.99. Accounting and clipping have no offers yet. The claims checker blocks any other price in content.

The proposal's MVP budget is about $10K over eight weeks (suggested range $5K–$15K over 6–10 weeks), excluding ad
spend, payroll and commissions.
