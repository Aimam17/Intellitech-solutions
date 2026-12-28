# Analytics and attribution

## Inputs

| Input | How it arrives |
|---|---|
| Product events | `POST /events/{tenant_id}`, HMAC-signed with the business's event secret; each needs an idempotency key (repeats are ignored) |
| Touches | sends, landing-page visits and form submissions, bookings, with campaign and channel |
| Spend | CSV import from ad platforms, or a manual entry per campaign and day |
| Payments | Stripe `checkout.session.completed` → `subscription.started` or `sale.completed` |

Event types: `lead.created`, `demo.requested`, `trial.started`, `proposal.sent`, `sale.completed`,
`cart.abandoned`, `subscription.started`, `subscription.renewed`, `subscription.cancelled`, `product.launched`,
`campaign.budget_exceeded`, `page.visited`.

## Attribution

1. An event with a `campaign_code` is credited to that campaign.
2. Otherwise the contact's last touch within the attribution window (30 days by default) gets the credit; the first
   touch is recorded alongside.
3. Otherwise the event is unattributed and shown as such.

## Reports

* **Channels:** leads, qualified leads, customers, revenue, spend, revenue per dollar of spend, CAC.
* **KPIs:** revenue, MRR, spend, CAC, pipeline by stage, meetings, proposals.
* **Portfolio:** the same figures per business for platform admins, and a monthly trend.

## Recommendations

`analytics.daily` produces recommendations; nothing changes until a manager applies one.

* **Too early to tell** while no channel has 30 leads and 5 customers in the period.
* **Consider testing more budget** on the channel with the best revenue per spend, with a reminder to check
  attribution, delayed conversions, customer quality, margin and caps first (the proposal's warning against
  shifting spend automatically).
* **Test** suggestions for channels with a low qualified rate.
