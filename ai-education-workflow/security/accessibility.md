# Accessibility and fairness

## WCAG 2.2 AA (design target)

The portals in `apps/` are built to these rules. Whether they meet the target is a launch gate: an audit with
assistive technology, recorded with `PUT /pilot/reviews` (area `accessibility`).

* Semantic structure: one `h1`, headings in order, `label` on every control, `fieldset`/`legend` for answer choices,
  `lang` set from the student's or parent's language (English/Spanish).
* Keyboard: everything reachable in order; a visible focus ring (3 px, high contrast); a skip link on the teacher page.
* Target size: buttons and inputs at least 44 px high in the student and parent portals (2.5.8 asks for 24 px).
* Contrast: body text #1d2330 on white or #f6f7f9; muted text #5b6475 (above 4.5:1); status shown with text and color, not color alone.
* Live regions: content updates announce through `aria-live`; scanned crops have text alternatives.
* No timing traps: tutoring and practice have no timeouts. Extended time is recorded per student and shown on assignments.
* Printed answer sheets: large bubbles, high-contrast markers. Large-print and read-aloud accommodations are recorded for the teacher.

## Fairness and consistency (plan: grading consistency tests)

* Models never see names. `tests/test_security_privacy.py::test_same_work_same_proposal_whatever_the_name` checks
  that identical work from 12 differently named students gets identical proposals.
* QA flags identical answers that received different proposals across a class.
* Calibration is per method, from the teacher's own decisions. Agreement is reported with sample sizes, so small
  pilots are not over-read.
* No labels, rankings or automatic discipline (policy FORBIDDEN). District analytics suppress small groups.
* Review the rubric agreement split by accommodation status and by language once enough data exists. A gap is a
  reason to change the rubric or the method, not the student's grade.
