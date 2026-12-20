"""Remove identity and protected-characteristic signals before text reaches a model.

The qualification agent sees job-related content only: no name, contact details, links, street address or ZIP
code (Illinois bars ZIP codes as a proxy for protected classes), date of birth, age, graduation years (an age
proxy), photos, or statements about sex, marital or family status, religion, national origin, disability,
pregnancy or veteran status. Employment date ranges stay, because experience length is job-related.

This is defence in depth, not a guarantee: reviewers still see what they need, and bias monitoring
(compliance.impact_ratios) checks outcomes.
"""

from __future__ import annotations

import re

_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "[EMAIL]"),
    (re.compile(r"https?://\S+|www\.\S+|linkedin\.com/\S+|github\.com/\S+", re.I), "[LINK]"),
    (re.compile(r"(?<!\d)(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}(?!\d)"), "[PHONE]"),
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[ID]"),
    # street address lines: number + street word
    (re.compile(r"\b\d{1,6}\s+(?:[A-Z][\w.]*\s){1,4}(?:St|Street|Ave|Avenue|Rd|Road|Blvd|Lane|Ln|Dr|Drive|Ct|Court|Way|Pl|Place|Terrace|Pkwy)\b\.?",
                re.I), "[ADDRESS]"),
    (re.compile(r"\b[A-Z]{2}\s+\d{5}(?:-\d{4})?\b"), "[REGION]"),  # "VA 22102"
    (re.compile(r"\b(?:zip(?:\s*code)?|postal code)\s*:?\s*\d{5}(?:-\d{4})?\b", re.I), "[REGION]"),
    (re.compile(r"\b(?:date of birth|d\.?o\.?b\.?|born(?: on| in)?)\b[^\n]{0,40}", re.I), "[REDACTED]"),
    (re.compile(r"\b(?:age|aged)\s*:?\s*\d{2}\b|\b\d{2}\s*(?:years old|yrs old|y/o)\b", re.I), "[REDACTED]"),
    (re.compile(r"\b(?:class of|graduated(?: in)?|graduation(?: year)?:?)\s*'?(?:19|20)?\d{2}\b", re.I), "[GRADUATION]"),
    (re.compile(r"\b(?:he/him|she/her|they/them|mr\.|mrs\.|ms\.|miss)\b", re.I), "[REDACTED]"),
]

# Lines that state a protected characteristic are dropped entirely.
_PROTECTED_LINE = re.compile(
    r"\b(?:marital status|married|divorced|widowed|single (?:mother|father|parent)|children|pregnan\w*|maternity|"
    r"religio\w*|church|mosque|synagogue|temple|nationality|citizen of|national origin|ethnicity|race:|gender|sex:|"
    r"disabilit\w*|veteran status|sexual orientation|height|weight|photo)\b",
    re.I,
)

# Education lines: years there indicate age, so they are removed from those lines only.
_EDU_LINE = re.compile(r"\b(?:B\.?S\.?|B\.?A\.?|M\.?S\.?|MBA|Ph\.?D|Bachelor|Master|Associate|Doctorate|University|College|Institute)\b", re.I)
_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")


def redact_text(text: str, names: list[str] | None = None) -> str:
    out: list[str] = []
    for line in text.splitlines():
        if _PROTECTED_LINE.search(line):
            continue
        if _EDU_LINE.search(line):
            line = _YEAR.sub("[YEAR]", line)
        out.append(line)
    result = "\n".join(out)
    for pattern, repl in _PATTERNS:
        result = pattern.sub(repl, result)
    for name in names or []:
        name = name.strip()
        if len(name) >= 2:
            result = re.sub(rf"\b{re.escape(name)}\b", "[CANDIDATE]", result, flags=re.I)
    return result


_WS = re.compile(r"\s+")


def normalize(s: str) -> str:
    return _WS.sub(" ", s).strip().lower()


def quote_in(quote: str, source_normalized: str) -> bool:
    """True if the quote appears (whitespace/case-insensitive) in the source. Quotes the model invented are
    discarded by callers; a reviewer only ever sees text the candidate actually wrote."""
    q = normalize(quote).strip(" .\"'…")
    return len(q) >= 8 and q in source_normalized


# Criteria that are not job-related, or are proxies for protected characteristics, are refused.
_BANNED_CRITERIA = re.compile(
    r"\b(?:young|youthful|energetic|digital native|recent grad\w*|new grad|culture fit|native (?:english )?speaker|"
    r"born in|no older than|under \d{2}|over \d{2}|max(?:imum)? \d+ years|male|female|man|woman|married|single|"
    r"christian|muslim|jewish|hindu|citizen(?:ship)? of|nationality|zip code|neighbo(?:u)?rhood|photo|attractive|"
    r"able-bodied|no disabilit\w*|(?:no )?(?:employment|career|resume|résumé) gaps?|"
    r"gaps? in (?:employment|work history)|clean[- ]cut|pregnan\w*|childless|no children|age)\b",
    re.I,
)


def criterion_problem(text: str) -> str | None:
    m = _BANNED_CRITERIA.search(text)
    if m:
        return f"'{m.group(0)}' is not a job-related requirement or may act as a proxy for a protected characteristic"
    if len(text.strip()) < 5:
        return "criterion is too short to be job-related"
    return None
