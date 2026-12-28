"""Grading methods by assessment format (section 02). Deterministic services first; the model only drafts what
needs judgement, and the teacher approves everything.

| Format                     | Method                                                            |
|----------------------------|-------------------------------------------------------------------|
| Multiple choice/true-false | exact answer matching                                             |
| Fill-in-the-blank          | approved alternates; numeric via SymPy; semantic check if allowed |
| Mathematics                | SymPy equivalence with explicit partial-credit rules              |
| Short answer / essay       | rubric draft with verbatim evidence, always reviewed for essays   |
| Science / diagrams         | multimodal reading with uncertainty review                        |
| Programming                | sandboxed unit tests                                              |
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from eduflow.redact import normalize
from eduflow.services import mathcheck


@dataclass
class Proposal:
    points: float
    confidence: float
    method: str
    rationale: str
    error_tags: list[str] = field(default_factory=list)
    needs_review: bool = False
    review_reasons: list[str] = field(default_factory=list)
    feedback: str | None = None
    evidence: list = field(default_factory=list)
    pending: bool = False  # waiting for an asynchronous runner


def _norm_choice(value: str | None, options: list[str]) -> str | None:
    if value is None:
        return None
    v = value.strip().upper().rstrip(".)")
    if len(v) == 1 and v.isalpha():
        return v
    for i, opt in enumerate(options):  # the option's text instead of its letter
        if normalize(opt) == normalize(value):
            return "ABCDE"[i]
    return v or None


def _norm_text(value: str) -> str:
    return re.sub(r"[^\w\s./-]", "", normalize(value)).strip()


def _review(p: Proposal, reason: str) -> Proposal:
    p.needs_review = True
    if reason not in p.review_reasons:
        p.review_reasons.append(reason)
    return p


def grade(question, response: str | None, *, extraction_confidence: float = 1.0, llm=None, rubric: list | None = None,
          runner=None, run_id: str | None = None) -> Proposal:
    pts = float(question.points)
    key = question.answer_key or {}
    blank = response is None or not str(response).strip()
    kind = question.kind

    if kind in ("mc", "tf"):
        if blank:
            return Proposal(0.0, extraction_confidence, "exact", "no answer marked")
        expected = str(key.get("answer", "")).strip()
        if kind == "tf":
            tf = {"t": "true", "true": "true", "f": "false", "false": "false"}
            ok = tf.get(str(response).strip().lower()) == tf.get(expected.lower())
        else:
            ok = _norm_choice(response, question.options) == _norm_choice(expected, question.options)
        return Proposal(pts if ok else 0.0, extraction_confidence, "exact", "matches the key" if ok else f"key is {expected}")

    if kind == "fill":
        if blank:
            return Proposal(0.0, extraction_confidence, "exact", "blank")
        accepted = [str(key.get("answer", ""))] + [str(a) for a in key.get("alternates", [])]
        if any(_norm_text(response) == _norm_text(a) for a in accepted if a):
            return Proposal(pts, extraction_confidence, "alternates", "matches an approved answer")
        if key.get("numeric"):
            r = mathcheck.check(response, accepted[0], tolerance=float(key.get("tolerance", 0) or 0))
            return Proposal(pts * r.credit, min(extraction_confidence, r.confidence), "sympy", r.note, r.tags)
        if key.get("semantic") and llm is not None:
            same, conf = llm.semantic_match(question.prompt, accepted, response)
            p = Proposal(pts if same else 0.0, min(extraction_confidence, conf), "semantic",
                         "same meaning as an approved answer (model check)" if same else "does not match an approved answer")
            return _review(p, "meaning check by the model")
        return Proposal(0.0, min(extraction_confidence, 0.85), "alternates", "does not match an approved answer")

    if kind == "math":
        if blank:
            return Proposal(0.0, extraction_confidence, "sympy", "blank")
        r = mathcheck.check(str(response), str(key.get("answer", "")), tolerance=float(key.get("tolerance", 0) or 0),
                            form=key.get("form"), partial=key.get("partial"))
        p = Proposal(round(pts * r.credit, 2), min(extraction_confidence, r.confidence), "sympy", r.note, r.tags)
        if "unreadable" in r.tags:
            _review(p, "could not read the math expression")
        if 0 < r.credit < 1:
            p.rationale += f"; partial credit {r.credit:.0%} per the rubric"
        return p

    if kind in ("short", "essay"):
        if blank:
            return Proposal(0.0, extraction_confidence, "rubric_ai", "blank")
        if not rubric or llm is None:
            return _review(Proposal(0.0, 0.0, "rubric_ai", "no rubric: teacher grades"), "no rubric")
        draft = llm.rubric_draft(question.prompt, rubric, str(response))
        total = min(pts, draft.total * (pts / max(1e-9, sum(float(c["points"]) for c in rubric))))
        p = Proposal(round(total, 2), min(extraction_confidence, draft.confidence), "rubric_ai",
                     "; ".join(f"{s.criterion_id}: {s.points:g} ({s.note})" for s in draft.scores),
                     feedback=draft.feedback,
                     evidence=[{"criterion_id": s.criterion_id, "points": s.points, "quotes": s.evidence} for s in draft.scores])
        if kind == "essay":
            _review(p, "essays are always reviewed")
        if draft.dropped_quotes:
            _review(p, "the draft cited text the student did not write")
        return p

    if kind == "diagram":
        p = Proposal(0.0, min(extraction_confidence, 0.4), "multimodal", "diagram or science reasoning: teacher decides")
        return _review(p, "diagrams always need the teacher")

    if kind == "code":
        if blank:
            return Proposal(0.0, 1.0, "tests", "no program")
        tests = question.tests or []
        if not tests or runner is None:
            return _review(Proposal(0.0, 0.0, "tests", "no tests or runner"), "no tests")
        res = runner.run(run_id or question.id, str(response), tests)
        if res.status == "pending":
            return Proposal(0.0, 0.0, "tests", "tests running", pending=True)
        if res.status == "unavailable":
            return _review(Proposal(0.0, 0.0, "tests", res.message), "code execution is off")
        share = res.passed / len(tests)
        p = Proposal(round(pts * share, 2), 1.0 if res.status == "ok" else 0.6, "tests",
                     f"{res.passed} of {len(tests)} tests passed" + (f" ({res.status}: {res.message})" if res.status != "ok" else ""),
                     evidence=[{"call": t.call, "passed": t.passed, "detail": t.detail} for t in res.tests])
        if res.status != "ok":
            _review(p, f"program {res.status}")
        return p

    return _review(Proposal(0.0, 0.0, "manual", f"no automatic method for {kind}"), "teacher grades this format")
