# Sales inbox, candidate briefs and client access

Phase 5 of the SaaS build plan.

## Edit-conflict protection

Inquiries and briefs carry a version. A read returns it as `ETag`; an edit must send `If-Match: "<version>"`.

| Case | Answer |
|---|---|
| No `If-Match` | 428: send the version you last read |
| Someone changed it first | 412 with `current_version`; nothing is overwritten |
| Current version | the change, and the new `ETag` |

## Sales inbox

* `GET /tenants/{id}/inbox`: open inquiries by stage (new, contacted, qualified, proposal), overdue follow-ups first,
  and the open pipeline value. `?owner=` and `?due=true` filter.
* `PATCH /tenants/{id}/inquiries/{iid}` (If-Match): owner (must be a member), stage (including won and lost),
  follow-up time, deal value in USD, company, a note.
* `POST /tenants/{id}/inquiries/{iid}/convert` (If-Match): makes the inquiry a prospect client with its sender as a contact.

## Candidate briefs (Growth and Scale)

```
POST /tenants/{id}/applications/{aid}/briefs        brief agent drafts a new version
PATCH /tenants/{id}/briefs/{bid}                     edit (If-Match) = a new version; published versions never change
POST /tenants/{id}/briefs/{bid}/send-to-candidate    the candidate gets a link to read it
POST /portal/api/candidate/briefs/{bid}/review       candidate confirms, or sends corrections (then a new version)
POST /tenants/{id}/briefs/{bid}/approve              a lead, not the person who wrote it, approves a confirmed version
```

The brief agent uses only what is on record and writes nothing new about the candidate:

| Section | Comes from |
|---|---|
| The candidate's account | quotes from their own résumé, already checked word for word by the qualification agent |
| What was observed | interviewers' notes, scores a reviewer gave on the exercise, the recruiter's evidence review |
| Still open | approved criteria with no evidence yet |

## Client access per search

* `POST /tenants/{id}/requisitions/{rid}/grants` (lead): a client contact may read approved briefs for that search
  for 1 to 90 days. `DELETE /tenants/{id}/grants/{gid}` revokes at once.
* `GET /portal/api/employer/briefs` and `.../briefs/{bid}`: only the latest approved version, only for searches
  with a live grant. Another client's brief, an old version, an expired or revoked grant all answer 404. Corrections,
  authors and internal notes never reach the client. Every view is in the audit log.

## Client assistant (Scale)

`POST /portal/api/employer/assistant` with a search and a question, then `GET .../assistant/{job_id}`. It quotes the
approved briefs the client can see that share words with the question, and declines anything they do not cover.
It does not use a language model, so it cannot invent facts.

## ATS sync (Scale)

Daily (05:00) the ATS agent reads where Greenhouse, Lever or Bullhorn has each submitted candidate. A difference from
the pipeline becomes a task for a person; the sync never changes a stage itself. An outage retries in 15 minutes.
The status reads for the live ATS APIs follow each vendor's documented endpoints and need checking against a
sandbox account before going live.

## GovTalent (Scale or add-on)

`POST /tenants/{id}/lcats/{lcat_id}/screen` asks the GovTalent agent to check the talent pool against a labour
category, from recruiter-confirmed facts only. Results come back in name order, never ranked; a stated clearance is
"unverified" and clearance is never inferred.
