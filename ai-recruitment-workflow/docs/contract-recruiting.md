# Contract recruiting and the cash reserve

Phase 4 of the SaaS build plan, in the Growth and Scale packages. The contracts and finance agent records and
calculates; it never sends money, approves hours or changes a rate.

| Record | Endpoint | Who confirms it |
|---|---|---|
| Supplier (contractor's company): contact, W-9, insurance certificate and expiry | `POST /tenants/{id}/suppliers` (form data) | Lead or owner |
| Engagement: client, candidate, supplier, bill and pay rate, start and end, client terms, timesheet approver | `POST /tenants/{id}/engagements`, then `POST .../engagements/{eid}/start` | Owner starts it |
| Timesheet: hours per week (Mondays, quarter hours) | `POST .../engagements/{eid}/timesheets` | The client's named approver, in the employer portal |
| Client invoice and supplier bill | made by the agent from each approved week | Owner or lead records payment |
| Cleared cash (operating and reserve accounts) | `POST /tenants/{id}/cash-balances` | Owner |

Amounts are stored in whole cents with a currency code; hours in hundredths. Each line is hours × rate, rounded
half up to the cent. The business plan's example: $120 bill rate, $90 pay rate, 160 hours = $19,200 invoiced,
$14,400 supplier pay, $4,800 spread. `GET /tenants/{id}/contracts/margin?month=YYYY-MM` reports billed, supplier pay,
spread and margin per engagement from approved weeks.

## Reserve rule

`GET /tenants/{id}/contracts/reserve`:

```
cash after payments = latest cleared cash − open supplier bills due in the next 30 days − any distribution
next month         = Σ active engagements (pay rate × expected monthly hours), leaving out wages a client pays
shortfall          = next month − cash after payments, if positive
```

Unpaid client invoices never count as cash. A projected shortfall:

* blocks `POST .../engagements/{eid}/start` (409 with the figures) until the owner sends a written
  `shortfall_decision`, which is stored on the engagement and in the audit log;
* blocks `POST /tenants/{id}/contracts/distribution-check` the same way (nothing is paid by the platform);
* appears on the dashboard as a task, from the daily reserve check (06:00) and after every cash entry.

## Other rules

* A supplier needs a clean W-9, a clean insurance certificate and insurance valid from the start date (and today).
* The pay rate must be below the bill rate. Hours can be corrected until the client approves the week.
* Supplier documents: PDF or image, 5 MB, malware-scanned.
* Starter agencies answer 402 on every contracts route.
