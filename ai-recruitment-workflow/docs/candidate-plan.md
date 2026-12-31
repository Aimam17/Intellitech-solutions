# Candidate plan

Phase 3 of the SaaS build plan. Every candidate has a free account. The career tools come with a 30-day free trial,
then one monthly plan at a **proposed test price of $9.99, not confirmed** (`recruitops/career.py`).

| | Free, always | 30-day trial, then paid |
|---|---|---|
| Profile, résumé upload or résumé builder | yes | yes |
| Apply to jobs, see status, give interview availability | yes | yes |
| Consent controls, data export, account deletion | yes | yes |
| Correct a candidate brief before a client sees it | yes | yes |
| AI résumé feedback (5 a month) | no | yes |
| Job matches from the candidate's own preferences | no | yes |
| Interview practice for a role they applied to | no | yes |
| Salary and skills guide from the agency's published roles | no | yes |

## Trial

```
POST /portal/api/candidate/career/trial      start: no card; one trial per email per agency
daily sweep (08:00): reminder on day 23 and day 28 (price + one-click cancel link)
day 31: no card -> free plan, nothing charged; card on file -> plan starts, renews monthly
POST /portal/api/candidate/career/checkout   add a card; during the trial Stripe charges only when it ends
POST /portal/api/candidate/career/cancel     one click: a trial without a card ends now; a paid month runs to its end
GET  /portal/api/candidate/career            status, days left, card on file, renewal, tools
```

The trial claim is stored as a hash of agency and email, so deleting an account does not reset it. Stripe price:
`RECRUITOPS_STRIPE_PRICES` key `careerai_monthly`.

## Rules

* **Paying never affects whether or how a candidate is considered.** Recruiter and agent views of candidates,
  applications and pipelines are identical with or without a subscription (tested). Interview practice uses only
  the public job description, never the agency's interview guide.
* **Counsel first.** The plan needs `RECRUITOPS_CAREERAI_ENABLED=true` and the agency's own `careerai_enabled`
  setting. With a live Stripe key, checkout refuses until `RECRUITOPS_CAREERAI_COUNSEL_SIGNED_OFF=true`.
  Employment-agency laws in New York and other states can restrict fees charged to job seekers, and auto-renewal
  rules apply to trials; have counsel review the plan, the reminder wording and the cancel flow before any live charge.
* The salary guide is a small sample of the agency's own published roles, labelled as such, not a market survey.
