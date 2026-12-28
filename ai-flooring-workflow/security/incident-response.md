# Incident response

Applies to any suspected unauthorized access to, disclosure of, or loss of homeowner or company data (photos, plans,
addresses, contact details, prices); a weakness that could lead to one; and a proposal or message sent without the
required approval.

## Roles

* **Incident lead**: a platform administrator on call.
* **Company contacts**: the owner of each affected company.
* **Counsel**: decides notification duties under state law and contracts.

## Steps

1. **Record.** `POST /manage/incidents` with severity, title, what is known and people affected if known. Updates are
   timestamped and attributed (`PATCH /manage/incidents/{id}`).
2. **Contain.** As needed: pause the affected agent; remove a member; revoke a share or a homeowner's links; rotate the
   affected secret or the portal secret (`docs/deployment.md`); clear a widget key; block at WAF.
3. **Assess.** Audit log (`GET /tenants/{id}/audit`), CloudWatch logs (ids only), CloudTrail, VPC flow logs, S3 access.
   Decide which companies, homeowners and records are affected.
4. **Notify.** Notify affected companies and homeowners within the applicable legal and contractual deadlines; record
   it on the incident (`notified`).
5. **Recover.** Fix the cause, restore from backups if needed, replay dead-lettered jobs once safe.
6. **Review.** Within two weeks, a blameless review: what happened, why the controls missed it, what changes.

## Severity guide

| Severity | Examples |
|---|---|
| critical | home photos, addresses or contact details exposed outside the shared scopes; credentials or keys leaked |
| high | a company saw another company's project; a final proposal sent without sign-off or approval |
| medium | a malware upload reached storage; an unauthorized texture shown publicly; a vendor used outside its terms |
| low | a control failed without exposure |
