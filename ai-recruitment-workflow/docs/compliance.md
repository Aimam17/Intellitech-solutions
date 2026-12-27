# Compliance guide

How RecruitOps features line up with the hiring rules an agency is most likely to meet. This guide is a map, not
legal advice. The software gives you notices, records, checks and workflows. Whether your process complies depends on
how you use them, on your notices' wording and on facts the software cannot see. Have employment counsel review your
setup, including the notice texts in `recruitops/compliance.py` and `templates.py`, before you use it with real
candidates. Laws in this area are changing quickly. Re-check the rules below at least every quarter.

## Design commitments (apply everywhere)

| Commitment | Where it is enforced |
|---|---|
| People make hiring decisions; software does not score, rank or reject | `policy.py` (FORBIDDEN: `candidate.rank`, `application.auto_reject`; HUMAN_ONLY: advance, reject, score, select) |
| Criteria are job-related and approved by a person before use | `redact.criterion_problem`, `POST …/approve-criteria`; editing criteria resets approval |
| The model sees no identity or protected-trait proxies | `redact.redact_text` (names, contact details, addresses, ZIP codes, dates of birth, ages, graduation years, pronouns, protected-trait lines) |
| Evidence is quoted, never invented | `LLM.extract_evidence` keeps only quotes found verbatim in the redacted text and counts what it drops |
| No inference of protected traits, deception or clearance | FORBIDDEN in `policy.py`; the model prompt forbids it; clearance is recorded only by a lead after confirmation |
| No scraping | `sourcing.scrape` is FORBIDDEN; sourcing covers only the agency's own pool, applicants, referrals and licensed lists (with licence expiry and permitted uses) |
| Candidates can opt out of AI-assisted review | Candidate portal "review without AI assistance" and the public application form; `qualification.extract` refuses `human_only` applications |
| Everything is attributable | `audit_events` records every agent action, approval, stage change, consent, notice and export |

## New York City — Local Law 144 (automated employment decision tools)

Set `NYC` in a requisition's `jurisdictions`.

* **Notice.** When an application enters screening, `compliance.ai_notice` sends the AI-use notice. It covers what the tool evaluates (the approved criteria), the right to an alternative process or accommodation, and data handling. It records a `NoticeRecord` and sets `ai_review_allowed_from` to ten business days later. Evidence extraction refuses to run before that date. The public job page also explains AI use up front.
* **Alternative process.** "Review without AI assistance" puts the application in `human_only` mode and creates a task for the recruiter.
* **Bias audit.** The law requires an *independent* audit within one year before use, with a published summary. RecruitOps does not perform that audit. It supplies the data an auditor needs: selection rates and impact ratios by sex, race/ethnicity and intersectional categories (`GET …/compliance/bias-report`, compliance officers only), from voluntary self-identification kept apart from recruiting data. The daily monitor opens a task when any ratio falls below `RECRUITOPS_IMPACT_RATIO_ALERT_THRESHOLD` (default 0.8).
* Whether evidence extraction "substantially assists" a decision under the rule is a legal question. Treat it as covered unless counsel advises otherwise.

## Colorado — SB 26-189 (effective 1 January 2027)

Set `CO` in a requisition's `jurisdictions`.

* **Notice before use.** The same AI-use notice is sent before evidence extraction runs.
* **Explanation after an adverse outcome.** When AI assistance was involved (`applications.ai_involved`) and the candidate is rejected, a `compliance.adverse_explanation` job drafts an explanation. It states the main reason (from the required reason code), how the software was involved, and the candidate's rights to more information, correction and human review. It also creates a task due within `RECRUITOPS_ADVERSE_EXPLANATION_DAYS` (default 30). A lead approves the message. The task cannot be closed until it has been sent.
* **Correction and human review.** Candidates ask for these in the portal. Requests become `data_requests` with a due date, handled by a lead.
* **Records.** Keep records for at least three years. `RECRUITOPS_RECORD_RETENTION_YEARS` defaults to 4 (see California).

## Illinois — HB 3773 (in force from 1 January 2026)

Set `IL` in a requisition's `jurisdictions`.

* AI-use notice as above.
* **No ZIP codes as proxies.** ZIP codes are redacted before any model call. Requisition locations cannot contain digits. Licensed imports ignore ZIP columns. Bias monitoring reports outcomes; it does not use location.

## California — Civil Rights Council ADS regulations

* Automated-decision data and related records must be kept for four years. Hence the default `RECRUITOPS_RECORD_RETENTION_YEARS=4`. The retention sweep anonymizes *inactive candidates* after `RECRUITOPS_CANDIDATE_RETENTION_DAYS` (default 730), but keeps the audit trail, stage history and notices.
* Anti-bias testing evidence: the impact-ratio report and its history in the audit log.

## Fair Credit Reporting Act (background checks)

* **Authorization** must be a separate written disclosure that the candidate signs. In the portal the candidate types their full name. Staff cannot record this consent on a candidate's behalf.
* **Pre-adverse action.** `POST …/verifications/{id}/adverse-action?stage=pre_adverse` (leads only) requires two uploaded PDFs: the consumer report and the CFPB *A Summary of Your Rights Under the Fair Credit Reporting Act*. Both are published to the candidate's private page, and the notice links there. Confirm with counsel that this electronic delivery suits your candidates; otherwise send paper copies as well. The final notice is blocked until `RECRUITOPS_FCRA_PRE_ADVERSE_WAIT_BUSINESS_DAYS` (default 5) have passed.
* **Final adverse action** notice text covers the agency's name, that the agency did not decide, and the right to a free copy and to dispute.
* State and local fair-chance rules (for example NYC's Fair Chance Act) add steps before any criminal-history inquiry. Configure your verification vendor and process with counsel.

## Consent, privacy and candidate rights

* Consents are per purpose (`processing`, `talent_pool`, `ai_assisted_review`, `verification`, `background_check`, per-employer `submission:{requisition}`, per-bid `proposal_naming:{bid}`). Each record stores the exact text version shown.
* Withdrawing processing consent withdraws open applications.
* Export: candidates download their data from the portal; leads can export it too. Deletion anonymizes the candidate, deletes stored files (S3 old versions expire after 7 days) and leaves a hashed suppression marker. The hash keeps them from being re-added and contacted.
* Opt-out: every non-mandatory message has an opt-out line. Replies asking to stop are honoured automatically.
* Outreach volume is capped per day (`RECRUITOPS_OUTREACH_DAILY_LIMIT`). First contact always needs a recruiter's approval.

## Access reviews, telemetry and new products

* **Access reviews.** Every 90 days the daily report raises a task for a compliance officer. The review snapshots every member's role and last sign-in, needs a keep/change/revoke decision for each, applies revocations at once, and never lets a reviewer decide on their own access.
* **Telemetry.** Metrics, traces (including Langfuse), Teams alerts and the command center carry ids, job types, route templates, counts and costs. They never carry names, contact details, document text, prompts or model output.
* **Semantic search.** Only the redacted skills summary is embedded. Results are listed in neutral order with the criteria they relate to; there is no similarity score or rank.
* **Duplicates.** Possible duplicates are flagged, never merged automatically; a lead merges with a written reason.
* **Offers.** Only the candidate accepts or declines an offer. A recruiter may record an answer given outside the portal, with evidence.
* **CareerAI.** Off by default. See [commercial.md](commercial.md): fee rules for employment agencies, no pay-to-win, privacy.
* **Launch gates.** [roadmap.md](roadmap.md) lists the gates, including counsel's review of employment discrimination, ADA, FCRA, NYC Local Law 144, privacy and agency licensing. Passing them shows the controls are in place; it is not a legal opinion.

## What remains the agency's job

* Commission the independent bias audit, where required, and publish its summary.
* Review and localize the notice and explanation texts.
* Sign data-processing agreements with Anthropic, Google, Stripe and any verification vendor. Confirm each vendor's data-retention settings.
* Train staff: evidence is a reading aid, not a verdict. The résumé and the conversation are the source.
* Keep the jurisdictions list on each requisition accurate.
