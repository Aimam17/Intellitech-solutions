# Privacy

## What is collected

| Data | Source | Kept |
|---|---|---|
| Contact (name, work email, title, region) and company facts | authorized imports, landing-page forms, booking requests, CRM | until erased, or deleted after 730 days without activity and no customer relationship |
| Source, lawful basis, consent text and evidence notes | the import or form | with the contact |
| Messages (sent and received) | outreach and replies | 400 days |
| Events and touches | product events, sends, page visits | for attribution and reporting |
| Suppressions | unsubscribes, bounces, complaints, erasures | permanently, so the person is never contacted again |

## Rules

* **Authorized sources only**, each recorded with its lawful basis. Consent imports carry the text people saw.
* **Minimal data.** Work contact details and company facts; no sensitive categories. Patient, student and candidate
  data is refused at import and at the event API; those people are never marketing audiences, even when the same
  portfolio runs a health, education or recruitment business.
* **Personal details are never invented.** A personal note in an email comes from recorded evidence on that contact.
* **Opt-out at any time** through the one-click link or a reply; it takes effect at once.
* **Access and erasure.** `GET /tenants/{id}/contacts/{cid}/export` returns everything held about a contact;
  `DELETE` erases details, messages and leads and keeps only the suppressed address.
* **Booking requests** may be answered but are not used for marketing unless the person also gives consent.

Each business is responsible for its notices and for the rules in its markets (for example CAN-SPAM in the US,
and consent-based rules where they apply). These controls support those duties; they are not legal advice.
