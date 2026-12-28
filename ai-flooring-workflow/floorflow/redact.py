"""Remove personal details before text reaches a model, a log, an alert or a trace.

Customer messages and notes can contain emails, phone numbers and street addresses. A model drafting a reply does
not need them, so they are replaced. Defence in depth: prompts are built from ids and approved facts anyway.
"""

from __future__ import annotations

import re

_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "[EMAIL]"),
    (re.compile(r"https?://\S+|www\.\S+", re.I), "[LINK]"),
    (re.compile(r"(?<!\d)(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}(?!\d)"), "[PHONE]"),
    (re.compile(r"\b\d{1,6}\s+(?:[A-Z][\w.]*\s){1,4}(?:St|Street|Ave|Avenue|Rd|Road|Blvd|Boulevard|Lane|Ln|Dr|Drive|Ct|"
                r"Court|Way|Terrace|Ter|Pl|Place|Hwy|Highway)\b\.?(?:\s*(?:Apt|Unit|#)\s*\w+)?", re.I), "[ADDRESS]"),
]


def redact_text(text: str, names: list[str] | None = None) -> str:
    result = text or ""
    for pattern, repl in _PATTERNS:
        result = pattern.sub(repl, result)
    for name in names or []:
        name = (name or "").strip()
        if len(name) >= 2:
            result = re.sub(rf"\b{re.escape(name)}\b", "[NAME]", result, flags=re.I)
    return result
