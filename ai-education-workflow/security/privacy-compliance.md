# Student privacy: FERPA, COPPA and state laws

The plan's launch requirement is to **determine the applicable requirements** for each customer and back them
with school agreements, authorization, privacy and deletion controls. This page describes the controls the
platform provides. It is not legal advice, and using the platform does not make a school compliant. Counsel should
review the agreements and each state's law before a district launch (a launch gate).

## FERPA (education records)

Schools and districts disclose records to the platform as a **school official** with a legitimate educational
interest, under the school's direct control. The platform supports that by:

| Requirement | Control |
|---|---|
| Written terms with each school or district | `DataAgreement` kind `dpa` or `district_contract` (who signed, when, expiry, reference). Student work in a school organization is held until one is on file |
| Use only for the school's purposes | Policy forbids training vendor models on student records, advertising, public ranking and labels. Approved AI vendors only |
| Access limited to legitimate interest | Teachers see only the classrooms they teach; school admins see their school; district admins see suppressed aggregates (groups under 10 hidden); no cross-organization access (tests) |
| Parents' right to inspect | `GET /students/{id}/export` (school admin) returns every record held; parents see released grades, approved reports and messages in their portal |
| Amendment | Teachers correct grades with a recorded reason; overrides keep history |
| Record of access | Append-only audit log (actor, action, entity id; no content) |
| Deletion at the end of the relationship | `DELETE /students/{id}` (school admin, with a reason) and automatic deletion 60 days after `contract_ends_on` |

## COPPA (children under 13)

Schools may authorize collection for educational use in place of parents, where the use is solely for the school.
The platform:

* records `under_13` per student (set by the school, defaulting to `true`);
* processes an under-13 student's work only when the school's `coppa_school_authorization` agreement is on file, or the
  student has a `school_authorization` or `parental_consent` record. Otherwise the upload is **held**, nothing is
  extracted, and the teacher is told why;
* lets parents record or withdraw consent for processing and for AI tutoring in the parent portal;
* collects no more than needed: no student email is required, students sign in with login-card links, and there is
  no advertising, tracking or profiling beyond the teacher's own instructional analytics;
* deletes on request and on contract end.

Review the FTC's amended COPPA Rule (2025) with counsel, especially for direct-to-teacher accounts (Free and paid
teacher plans): a teacher using the platform without a school agreement must have school or parental authorization
for under-13 students.

## State student-privacy laws

Many states have student online privacy laws: California SOPIPA and AB 1584, New York Education Law 2-d (with its
Parents' Bill of Rights and data security plan), Illinois SOPPA, Connecticut's student data privacy law, and
Florida's education-records statutes for B.E.S.T. districts, among others. Common requirements and where they live:

| Common requirement | Where |
|---|---|
| No targeted advertising, no sale, no profiling for non-educational purposes | `policy.py` FORBIDDEN actions; no advertising code; vendor terms (`ai-vendors.md`) |
| Contract terms per district (often a state DPA template, e.g. the Student Data Privacy Consortium NDPA) | `DataAgreement` records the signed agreement; operational terms are in this folder |
| Reasonable security, breach notification within state deadlines | `data-security.md`, `incident-response.md`, `Incident` records with `notified_schools_at` |
| Deletion on request / at contract end | `services/privacy.py` |
| Public list of subprocessors | `ai-vendors.md` |

Which laws apply depends on where the students are and who contracts. Track that per organization in its agreement
`reference` and settings.

## AI-specific commitments

* AI never makes final decisions about grades or interventions. The teacher approves official grades, releases,
  generated assignments, reports and messages.
* No permanent ability, risk or behaviour labels. Mastery estimates use the last 60 days of approved work and are
  shown as estimates.
* Tutoring is supervised: transcripts are visible to the teacher, it is paused during graded tests and quizzes,
  and safety concerns notify the teacher.
* Student names are not sent to models; prompts carry answer text, rubric criteria and ids.
