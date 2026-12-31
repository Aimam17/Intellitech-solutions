# Intake and onboarding forms

Phase 2 of the SaaS build plan. Every form is an API endpoint first, tested without a website; the website later
only draws them. Public creates need an `Idempotency-Key` header: a retry returns the same receipt, the same key
with different content is a 409. Every response carries `X-Request-ID`.

| Form | Endpoint | Who | Required | Optional |
|---|---|---|---|---|
| Agency sign-up | `POST /api/v1/agencies` | Agency owner | agency name, owner name, work email, package, terms | phone, website, markets |
| Agency onboarding | `PUT /tenants/{id}/onboarding` | Owner | legal name, address, billing and sender email, recruiting types, hiring states | logo, default fee and markup |
| Employer inquiry | `POST /api/v1/agencies/{slug}/inquiries` | Anyone | full name, email, phone, message | company |
| Client onboarding | `PUT /tenants/{id}/employers/{eid}/onboarding` | Lead or owner | billing contact and email, engagement types, hiring contacts | direct-hire terms (go to the owner for approval), contract payment terms, PO number, staffing partner |
| Role request | `POST /tenants/{id}/role-requests`, `POST /portal/api/employer/role-requests` | Recruiter or client | title, business outcome, essential skills, location and work mode, type; salary range (direct hire) or bill rate (contract) | teachable skills, start date, interview steps |
| Candidate sign-up | `POST /api/v1/agencies/{slug}/candidates` (form data) | Candidate | full name, email, consent to processing | phone, LinkedIn URL, message, talent-pool consent, résumé |
| Candidate profile | `PUT /portal/api/candidate/profile` | Candidate | roles wanted, work modes | city, region, headline, phone, skills, available from, minimum salary, relocation, contact channel, LinkedIn |
| Résumé | `POST`/`GET`/`DELETE /portal/api/candidate/resume`; builder `POST .../resume/builder/preview` and `.../save` | Candidate | a PDF or Word file, or the builder: name, email, at least one role | education, certifications, projects, links |

The contractor and supplier onboarding form arrives with contract recruiting (phase 4).

## Rules

* Limits: name up to 120 characters, email up to 254, message up to 4,000, phone 7 to 15 digits. A bad field
  answers 422 and names the field.
* A résumé is never required. When sent it must be PDF or Word (.docx), at most 5 MB (413 above, 422 for another
  type), and passes the malware scan before anyone reads it. If the scanner is down, candidate sign-up still
  succeeds without the file.
* Replacing a résumé keeps the old one until the new file is accepted; an invalid replacement is refused and the
  file on record stays. Removing deletes the stored file.
* The builder's preview stores nothing; saving stores the same PDF as the candidate's résumé.
* The intake agent records one task and sends one email to the agency's owners and leads per inquiry or sign-up.
  Those notifications name what arrived and link to it; they never carry the person's details.
* The candidate gets one welcome email with a private link to their profile, sent as a reply to their own sign-up.
* Contract roles and contract clients need the Growth or Scale package. Direct-hire client terms take effect only
  when the owner approves them.
* Trial agencies accept test addresses only (see saas-packages.md).
