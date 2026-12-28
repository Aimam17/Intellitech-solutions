# Grading, extraction and calibration

## Answer sheets

`GET /tenants/{org}/assignments/{id}/answer-sheets` prints one sheet per student (more pages for long tests):

* four ArUco markers (`DICT_4X4_50`, ids 0-3) at the corners, used to undo rotation, scale and perspective from a
  scanner or phone photo;
* a QR code with `E2` + assignment id + student id + page + a 96-bit HMAC-SHA256 tag (keyed by the portal
  secret). A sheet from another school, a photocopy edited to another student's id, or a hand-made code is refused;
* bubbles for multiple choice and true/false, and one writing box per other question.

Reading (`services/answersheet.py`): contrast normalization (CLAHE) and denoising, marker detection and
homography to a canonical 144 dpi page, QR decode (several attempts: crop, binarized, enlarged, whole page,
original image), Otsu threshold, then per bubble the share of dark pixels inside the ring. A bubble counts at
`omr_fill_threshold` (0.45). Two filled bubbles, or two within `omr_ambiguity_margin`, go to the teacher. Each
writing box is cropped and sent to OCR alone; the crop is kept and shown beside the reading in the review queue.

Pages that are not answer sheets (a photo of a worksheet) are kept for the teacher to match (`needs_match`), or,
when a student uploads a photo from the portal and the organization uses the multimodal reader, read question by
question and always reviewed.

## Methods (plan section 02)

| Format | Method | Goes to the teacher when |
|---|---|---|
| Multiple choice / true-false | exact match (letter or option text) | the mark is faint, doubled or ambiguous |
| Fill-in-the-blank | approved alternates; numeric via SymPy; semantic check by the model only if the key allows it | a semantic check was used, or the reading is uncertain |
| Mathematics | SymPy equivalence (expressions, equations, inequalities, solution sets, mixed numbers, percent), required form (e.g. simplified), partial credit rules (`{"sign_error": 0.5}`), error tags (sign, reciprocal, place value, rounding) | the expression cannot be read, or confidence is below the method's threshold |
| Short answer | rubric draft: points per criterion with verbatim quotes as evidence | points without evidence, quotes the student did not write, low confidence |
| Essay | rubric draft | always |
| Diagram / science reasoning | multimodal reading | always |
| Programming | the student's program runs in the sandbox against the teacher's calls; expected values stay outside | a test times out, crashes, or code execution is off |

QA (`services/quality.py`) also checks that identical answers to the same question got identical proposals across
the class, and that points are within range.

## Calibration

Confidence is not accuracy until it is checked. `calibration.update` (daily, or `POST /calibration/run`) compares
proposals with the teacher's final grades per method. For each method it finds the lowest confidence above which,
with at least `calibration_min_samples` (30) decisions, agreement reaches `calibration_target_accuracy` (99%), and
never goes below `high_confidence_threshold` (0.90). Until a method has enough decisions, the default applies.
`GET /calibration` shows samples, accuracy, the threshold and accuracy by confidence bucket.

## Mastery and gaps

Only approved grades become evidence. An estimate needs at least 3 items on a topic within 60 days, weighted with
a 21-day half-life, so old results fade and a student is never defined by them. A gap opens below 60% and closes
at 75%. Estimates are labelled as estimates wherever they appear.

## Fairness and consistency

* Prompts carry no names; tests check that the same work from differently named students gets the same proposal.
* Accommodations (extended time, read-aloud, large print) are recorded per student and shown to the student.
* Overrides keep the original proposal, the new points, a reason and who decided.
