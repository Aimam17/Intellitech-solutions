# Incident response

Applies to any suspected unauthorized access to, disclosure of, or loss of student data. It also covers a security
weakness that could lead to one, and any AI behaviour that put a student at risk.

## Roles

* **Incident lead**: a platform administrator on call.
* **School contacts**: the signatory and privacy contact on each affected organization's `DataAgreement`.
* **Counsel**: decides notification duties under state law and the contract.

## Steps

1. **Record.** Open the incident in the management API: `POST /manage/incidents` with severity, title, what is known,
   and students affected if known. Every update is timestamped and attributed (`PATCH /manage/incidents/{id}`).
2. **Contain.** As needed:
   * pause the affected agent (management API);
   * revoke access links (reissue login cards);
   * remove a member;
   * rotate the affected secret (`docs/deployment.md`);
   * block at WAF.
   Pausing an agent stops its jobs but keeps them queued.
3. **Assess.** Use the audit log (`GET /tenants/{org}/audit`), CloudWatch logs (ids only), CloudTrail, VPC flow logs and S3 access. Decide which organizations and students are affected.
4. **Notify.** Notify the schools first. They own the records and decide on notifying families. Meet the contract's deadline and each applicable state's breach-notification deadline. Record `schools_notified` on the incident.
5. **Recover.** Fix the cause, and restore from backups if needed. Replay dead-lettered jobs once safe.
6. **Review.** Within two weeks, write a blameless post-incident review: what happened, why the controls missed it, and what changes. Resolve the incident. Open incidents block the launch gate.

## Severity guide

| Severity | Examples |
|---|---|
| critical | student records exposed outside the organization; credentials or keys leaked |
| high | cross-classroom access within a school; a released grade not approved by a teacher; an unsafe tutor reply |
| medium | a malware upload that reached storage; a vendor sent data outside its terms |
| low | a control failed without exposure (e.g. an alarm misfired) |

Tutoring safety flags are not incidents by themselves. They go to the teacher at once, and the school follows its
own safeguarding process.
