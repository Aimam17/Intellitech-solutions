"""Remove student identity before any text reaches a model, a log or a trace.

Prompts carry question text and the answer only. Names written on the page, emails, phone numbers, student ids
and addresses are replaced. This is defence in depth: grading does not need identity, and name-blind grading is
also tested for consistency (tests/test_fairness.py).
"""

from __future__ import annotations

import re

_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "[EMAIL]"),
    (re.compile(r"https?://\S+|www\.\S+", re.I), "[LINK]"),
    (re.compile(r"(?<!\d)(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}(?!\d)"), "[PHONE]"),
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[ID]"),
    (re.compile(r"\b(?:student\s*(?:id|number|#)|id\s*#?)\s*:?\s*[A-Z0-9-]{4,}\b", re.I), "[ID]"),
    (re.compile(r"\bname\s*:\s*[^\n]{1,60}", re.I), "Name: [STUDENT]"),
    (re.compile(r"\b\d{1,6}\s+(?:[A-Z][\w.]*\s){1,4}(?:St|Street|Ave|Avenue|Rd|Road|Blvd|Lane|Ln|Dr|Drive|Ct|Court|Way)\b\.?",
                re.I), "[ADDRESS]"),
]


def redact_text(text: str, names: list[str] | None = None) -> str:
    result = text or ""
    for pattern, repl in _PATTERNS:
        result = pattern.sub(repl, result)
    for name in names or []:
        name = (name or "").strip()
        if len(name) >= 2:
            result = re.sub(rf"\b{re.escape(name)}\b", "[STUDENT]", result, flags=re.I)
    return result


_WS = re.compile(r"\s+")


def normalize(s: str) -> str:
    return _WS.sub(" ", (s or "").replace("\u2019", "'").replace("\u201c", '"').replace("\u201d", '"')).strip().lower()


def quote_in(quote: str, source_normalized: str) -> bool:
    """True when a quote appears verbatim (whitespace- and case-insensitive) in the source. Rubric evidence that the
    model invents is discarded: a teacher only ever sees text the student actually wrote."""
    q = normalize(quote)
    return len(q) >= 3 and q in source_normalized
