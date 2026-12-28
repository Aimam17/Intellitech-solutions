"""Deterministic services: symbolic math, OMR on photos, the code sandbox, grading by format, generated-question checks."""

from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from eduflow.integrations.llm import FakeLLM
from eduflow.services import answersheet, assessments, grading, mathcheck
from eduflow.services.sandbox import LocalRunner


@pytest.mark.parametrize("answer,key,credit", [
    ("5", "5", 1), ("x = 5", "5", 1), ("10/2", "5", 1), ("-5", "5", 0.5), ("4", "5", 0),
    ("3/4", "0.75", 1), ("6/8", "3/4", 1), ("2(x+1)", "2x+2", 1), ("x^2 - 1", "(x-1)(x+1)", 1),
    ("1 1/2", "3/2", 1), ("x > 3", "x > 3", 1), ("x < 3", "x > 3", 0),
])
def test_math_equivalence_and_partial_credit(answer, key, credit):
    r = mathcheck.check(answer, key, partial={"sign_error": 0.5})
    assert r.credit == credit, (answer, key, r)


def test_math_form_and_injection():
    assert mathcheck.check("6/8", "3/4", form="simplified").credit < 1
    for evil in ("__import__('os').system('id')", "x" * 500, "9^99999", "lambda: 1"):
        r = mathcheck.check(evil, "5")
        assert r.credit == 0 and "unreadable" in r.tags
    assert mathcheck.solves("5", "3*x - 5 = 10") and not mathcheck.solves("4", "3*x - 5 = 10")


def _q(**kw):
    base = {"id": "q", "number": 1, "kind": "mc", "prompt": "p", "options": ["a", "b", "c", "d"], "points": 1.0,
            "answer_key": {}, "tests": []}
    return SimpleNamespace(**{**base, **kw})


def test_grading_by_format():
    assert grading.grade(_q(answer_key={"answer": "B"}), "b").points == 1
    assert grading.grade(_q(answer_key={"answer": "B"}), "b) ").points == 1
    assert grading.grade(_q(kind="tf", answer_key={"answer": "false"}), "F").points == 1
    fill = _q(kind="fill", answer_key={"answer": "photosynthesis", "alternates": ["photo-synthesis"]})
    assert grading.grade(fill, "Photo-synthesis").method == "alternates"
    p = grading.grade(_q(kind="essay", points=4.0), "An essay", llm=FakeLLM(),
                      rubric=[{"id": "claim", "description": "States a clear claim", "points": 4}])
    assert p.needs_review and "essays are always reviewed" in p.review_reasons
    assert grading.grade(_q(kind="diagram"), "drawing").needs_review
    # Low extraction confidence carries into the proposal's confidence
    assert grading.grade(_q(answer_key={"answer": "A"}), "A", extraction_confidence=0.4).confidence == 0.4


def test_rubric_evidence_must_be_quoted():
    class Liar(FakeLLM):
        def _rubric(self, prompt, criteria, answer):
            return {"scores": [{"criterion_id": "c", "points": 2, "evidence": ["text the student never wrote"]}], "confidence": 0.99}

    p = grading.grade(_q(kind="short", points=2.0), "The answer is short.", llm=Liar(),
                      rubric=[{"id": "c", "description": "uses evidence", "points": 2}])
    assert p.points == 0 and p.needs_review and p.confidence <= 0.5


def test_code_sandbox():
    runner = LocalRunner(timeout=3, memory_mb=256)
    tests = [{"call": "add(2, 3)", "expected": 5}, {"call": "add(4, 0)", "expected": 4}]
    q = _q(kind="code", points=2.0, tests=tests)
    assert grading.grade(q, "def add(a, b):\n    return a + b", runner=runner).points == 2
    assert grading.grade(q, "def add(a, b):\n    return a - b", runner=runner).points == 1
    slow = grading.grade(q, "def add(a, b):\n    while True: pass", runner=runner)
    assert slow.points == 0 and slow.needs_review
    escape = grading.grade(q, "import os\ndef add(a, b):\n    return len(os.environ)", runner=runner)
    assert escape.points < 2  # empty environment: no secrets to read


def test_omr_on_a_phone_photo():
    secret = "k" * 32
    qs = [SimpleNamespace(id=f"q{i}", number=i, kind=k, options=["a", "b", "c", "d"]) for i, k in enumerate(["mc", "tf", "mc", "math"], 1)]
    a, st = SimpleNamespace(id="a" * 32), SimpleNamespace(id="b" * 32, first_name="Ava", last_name="Lopez")
    import pypdfium2 as pdfium

    pdf = answersheet.render_sheets(secret, a, [st], qs, "Quiz", "School")
    img = pdfium.PdfDocument(pdf)[0].render(scale=200 / 72, grayscale=True).to_numpy()
    img = img if img.ndim == 2 else cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    rows = answersheet.layout(qs)[0]
    for row, letter in zip(rows[:3], ["C", "F", "A"], strict=True):
        cv2.circle(img, answersheet.bubble_pixel(row, letter, 200), 20, 0, -1)
    cv2.circle(img, answersheet.bubble_pixel(rows[2], "B", 200), 20, 0, -1)  # double mark on Q3
    h, w = img.shape
    m = cv2.getRotationMatrix2D((w / 2, h / 2), 3, 0.92)
    photo = cv2.warpAffine(img, m, (w, h), borderValue=200)
    photo = np.clip(photo.astype(float) + np.random.default_rng(1).normal(0, 8, photo.shape), 0, 255).astype(np.uint8)
    read = answersheet.read_sheet(photo, secret, {0: rows})
    assert read.ok and read.assignment_id == a.id and read.student_id == st.id
    marks = {m.number: m for m in read.marks}
    assert marks[1].value == "C" and marks[1].confidence > 0.9
    assert marks[2].value == "false"
    assert marks[3].value is None and marks[3].reason == "more than one bubble filled"
    assert marks[4].kind == "box" and marks[4].crop[:4] == b"\x89PNG"
    assert answersheet.read_sheet(photo, "another-secret" * 3, {0: rows}).ok is False  # forged or foreign sheet


def test_generated_question_checks():
    spec = assessments.validate_spec({"subject": "math", "grade": 8, "topics": ["algebra"], "length": 5, "format": "mixed",
                                      "outputs": ["explanations"]})
    good = {"kind": "math", "topic": "algebra", "prompt": "Solve for x: 2x + 3 = 11", "answer": "4", "check": "2*x + 3 = 11",
            "explanation": "Subtract 3, divide by 2."}
    wrong_key = {**good, "prompt": "Solve for x: 2x + 4 = 11", "answer": "4", "check": "2*x + 4 = 11"}
    bad_mc = {"kind": "mc", "topic": "algebra", "prompt": "Pick the value of 2+2", "options": ["4", "4", "5"], "answer": "A",
              "explanation": "2+2=4"}
    off_topic = {**good, "prompt": "Solve for y: y + 1 = 2", "topic": "geometry"}
    out = assessments.validate([good, good, wrong_key, bad_mc, off_topic], spec)
    assert len(out) == 4  # duplicate dropped
    assert out[0]["valid"]
    assert "math key does not solve the stated equation" in out[1]["problems"]
    assert "multiple choice needs 3+ distinct options" in out[2]["problems"]
    assert "topic not among those requested" in out[3]["problems"]
    split = assessments.topic_split(["algebra", "fractions"], 15, {"algebra": 0.4, "fractions": 0.8})
    assert sum(split.values()) == 15 and split["algebra"] > split["fractions"] >= 1  # weaker topic gets more
    with pytest.raises(assessments.SpecError):
        assessments.validate_spec({"subject": "math", "grade": 13, "topics": ["x"]})
    with pytest.raises(assessments.SpecError):
        assessments.validate_spec({"subject": "math", "grade": 5, "topics": ["x"], "length": 51})
