# Privacy

The overview's rule: share home images, contact details and property plans only with permission; keep project access
tenant-scoped; allow retention and deletion controls. This page explains how the build follows it. It describes
alignment with common privacy laws (for example US state consumer privacy laws and the GDPR where they apply), not a
certification or legal advice; review it with counsel before launch (a launch gate).

## Who holds what

| Data | Controller | Notes |
|---|---|---|
| Homeowner account, projects, photos, plans, scans | The platform (homeowner tenant) | Created by the homeowner; private until shared |
| A contractor's own customers and projects | The contractor | The platform processes them for the contractor |
| Shared homeowner projects | Both, within the shared scopes | The contractor keeps its own proposals, invoices and job records |
| White-label quote requests | The retailer receives a share; the platform holds the account | Only after the visitor ticks the consent box |

## Controls

* **Consent before sharing.** Homeowners choose up to three contractors and the scopes. Contact details and the
  street address are separate scopes; the address is off by default. Revoking a share hides the project at once.
* **Minimization.** EXIF removed from photos; leads show ZIP prefixes, not addresses; logs carry no personal data;
  language models receive downscaled photos for room hints, and redacted text (names, emails, phones, addresses replaced) for message drafts.
* **Stateless visualizer.** White-label renders are not stored.
* **Access and portability.** `GET /homeowner/me/export` returns the account, projects, captures, designs, shares and proposals received.
* **Deletion.** `DELETE /homeowner/me` deletes photos, plans, renders and messages, revokes shares and sign-in links,
  clears contact fields and pseudonymizes the account. Contractors' business records (accepted proposals, invoices)
  are kept as the law requires.
* **Retention.** Inactive homeowner accounts without an accepted proposal are deleted after
  `FLOORFLOW_HOMEOWNER_RETENTION_DAYS` (730 by default).
* **No sale of contact data.** `contact.sell` and undisclosed lead fees are forbidden actions in `policy.py`.
* **Marketing.** No marketing email is sent; customer messages are drafted per project and approved by a person.

## Before launch

Publish a privacy notice and terms for homeowners and contractors (data categories, purposes, recipients, retention,
rights, contact), sign data processing terms with contractors and retailers, and record the reviews with
`PUT /tenants/{id}/pilot/reviews`.
