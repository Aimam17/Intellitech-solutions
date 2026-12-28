"""Assessment builder (section 04) and validation of generated questions.

Controls: subject and grade (1-12); topics (usually the teacher-selected gaps) and difficulty (beginner,
intermediate, advanced or adaptive); format (multiple choice, short answer, written or mixed); audience
(individual, group or class); length (5-50 questions); outputs (answer key, explanations, rubric).

Generated questions are drafts. Before a teacher sees them, code checks each one: multiple choice has distinct
options and exactly one keyed answer; math keys parse and, when the problem states an equation, the key solves it
(SymPy); requested explanations and rubrics are present; topics are among those asked for; duplicates are dropped.
The teacher accepts, edits or rejects each question and assigns the set; acceptance is measured (pilot target 95%).
"""

from __future__ import annotations

from dataclasses import dataclass

from eduflow.redact import normalize
from eduflow.services import mathcheck

DIFFICULTIES = {"beginner", "intermediate", "advanced", "adaptive"}
FORMATS = {"mc": ["mc"], "short": ["short", "math"], "written": ["short"], "mixed": ["mc", "math", "short", "tf"]}
AUDIENCES = {"individual", "group", "class"}
OUTPUTS = {"answer_key", "explanations", "rubric"}
SUBJECTS = {"math", "english", "science", "social_studies", "computer_science", "other"}


class SpecError(ValueError):
    pass


def validate_spec(spec: dict) -> dict:
    s = dict(spec)
    if s.get("subject") not in SUBJECTS:
        raise SpecError(f"subject must be one of {sorted(SUBJECTS)}")
    if not isinstance(s.get("grade"), int) or not 1 <= s["grade"] <= 12:
        raise SpecError("grade must be 1-12")
    topics = [str(t).strip().lower() for t in s.get("topics") or [] if str(t).strip()]
    if not topics or len(topics) > 8:
        raise SpecError("name 1-8 topics")
    s["topics"] = topics
    if s.get("difficulty", "intermediate") not in DIFFICULTIES:
        raise SpecError(f"difficulty must be one of {sorted(DIFFICULTIES)}")
    s.setdefault("difficulty", "intermediate")
    if s.get("format", "mixed") not in FORMATS:
        raise SpecError(f"format must be one of {sorted(FORMATS)}")
    s.setdefault("format", "mixed")
    if s.get("audience", "class") not in AUDIENCES:
        raise SpecError(f"audience must be one of {sorted(AUDIENCES)}")
    s.setdefault("audience", "class")
    if s["audience"] in ("individual", "group") and not s.get("student_ids"):
        raise SpecError("individual and group practice need student_ids")
    if s["audience"] == "individual" and len(s["student_ids"]) != 1:
        raise SpecError("individual practice is for exactly one student")
    n = s.get("length", 10)
    if not isinstance(n, int) or not 5 <= n <= 50:
        raise SpecError("length must be 5-50 questions")
    s["length"] = n
    outputs = set(s.get("outputs") or ["answer_key", "explanations"])
    if outputs - OUTPUTS:
        raise SpecError(f"outputs must be among {sorted(OUTPUTS)}")
    s["outputs"] = sorted(outputs | {"answer_key"})
    return s


def topic_split(topics: list[str], length: int, estimates: dict[str, float | None]) -> dict[str, int]:
    """Weight topics by need: weaker estimates get more questions (e.g. 15 -> 10 algebra, 5 fractions)."""
    need = {t: (1 - estimates[t]) if estimates.get(t) is not None else 0.5 for t in topics}
    total = sum(need.values()) or 1
    counts = {t: max(1, round(length * need[t] / total)) for t in topics}
    while sum(counts.values()) > length:
        t = max(counts, key=counts.get)
        counts[t] -= 1
    while sum(counts.values()) < length:
        t = max(need, key=need.get)
        counts[t] += 1
    return counts


def adaptive_level(estimate: float | None) -> str:
    if estimate is None:
        return "intermediate"
    return "beginner" if estimate < 0.5 else "intermediate" if estimate < 0.8 else "advanced"


@dataclass
class Checked:
    question: dict
    problems: list[str]

    @property
    def valid(self) -> bool:
        return not self.problems


def check_question(q: dict, spec: dict) -> Checked:
    problems = []
    kind = q.get("kind")
    allowed = FORMATS[spec["format"]]
    if kind not in allowed:
        problems.append(f"format {kind} not requested")
    prompt = str(q.get("prompt", "")).strip()
    if len(prompt) < 8 or len(prompt) > 800:
        problems.append("prompt missing or too long")
    if str(q.get("topic", "")).lower() not in spec["topics"]:
        problems.append("topic not among those requested")
    ans = q.get("answer")
    if ans in (None, ""):
        problems.append("no answer key")
    if kind == "mc":
        opts = [str(o).strip() for o in q.get("options") or []]
        if len(opts) < 3 or len({normalize(o) for o in opts}) != len(opts):
            problems.append("multiple choice needs 3+ distinct options")
        if str(ans).strip().upper() not in "ABCDE"[: len(opts)] or len(str(ans).strip()) != 1:
            problems.append("multiple-choice key must be one option letter")
    elif kind == "tf":
        if str(ans).lower() not in ("true", "false"):
            problems.append("true/false key must be true or false")
    elif kind == "math" and ans not in (None, ""):
        try:
            mathcheck.parse(str(ans))
        except mathcheck.MathParseError:
            problems.append("math key does not parse")
        else:
            if q.get("check") and not mathcheck.solves(str(ans), str(q["check"])):
                problems.append("math key does not solve the stated equation")
    elif kind == "short" and "rubric" in spec["outputs"]:
        rub = q.get("rubric") or []
        if not rub or not all(isinstance(c, dict) and c.get("id") and c.get("description") and float(c.get("points", 0)) > 0 for c in rub):
            problems.append("short answer needs a rubric")
    if "explanations" in spec["outputs"] and not str(q.get("explanation", "")).strip():
        problems.append("explanation missing")
    return Checked(q, problems)


def validate(drafts: list[dict], spec: dict) -> list[dict]:
    """Checked drafts, duplicates removed; each carries ``problems`` and ``verdict`` (for the teacher)."""
    seen, out = set(), []
    for q in drafts:
        key = normalize(str(q.get("prompt", "")))
        if key in seen:
            continue
        seen.add(key)
        c = check_question(q, spec)
        out.append({**q, "problems": c.problems, "valid": c.valid, "verdict": None})
    return out


def answer_key(q: dict) -> dict:
    kind = q["kind"]
    if kind == "math":
        return {"answer": str(q["answer"]), "form": q.get("form"), "partial": q.get("partial") or {"sign_error": 0.5}}
    if kind == "tf":
        return {"answer": str(q["answer"]).lower()}
    return {"answer": str(q["answer"])}
