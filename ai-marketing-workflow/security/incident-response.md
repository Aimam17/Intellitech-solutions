# Incident response

Applies to suspected unauthorized access to, disclosure of, or loss of contact, message or payment data; a message
sent to a suppressed address or without the required approval; spend over a cap; and a weakness that could lead to
any of these.

## Roles

* **Incident lead**: a platform administrator on call.
* **Business contacts**: the owner of each affected business.
* **Counsel**: decides notification duties under applicable law and contracts.

## Steps

1. **Record.** `POST /manage/incidents` with severity, title, what is known and people affected if known.
2. **Contain.** As needed: pause the business (pause switch) or the agent; remove a member; rotate the business's
   event key, the link secret or a provider key (`docs/deployment.md`); block at WAF.
3. **Assess.** Audit log (`GET /tenants/{id}/audit`), CloudWatch logs (ids only), CloudTrail, VPC flow logs, S3
   access. Decide which businesses, contacts and records are affected.
4. **Notify.** Notify affected businesses and people within legal and contractual deadlines; record it on the incident.
5. **Recover.** Fix the cause, restore from backups if needed, replay dead-lettered jobs once safe.
6. **Review.** Within two weeks, a blameless review: what happened, why the controls missed it, what changes.

## Severity guide

| Severity | Examples |
|---|---|
| critical | contact lists or messages exposed; credentials or keys leaked |
| high | one business saw another's data; email sent to suppressed people or without an approved sequence |
| medium | spend over a cap; an unapproved claim published; a malware upload reached storage |
| low | a control failed without exposure |
