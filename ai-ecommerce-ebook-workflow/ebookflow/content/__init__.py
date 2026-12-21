"""Content engine: editorial and child-safety rules, originality checks and reading-level measures.

The rules live in ``safety_policy.json`` so editors can change them without code changes. Everything here is
deterministic: the same text always gets the same result, and every finding names the word or rule that caused it.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

HERE = Path(__file__).parent


@lru_cache
def policy() -> dict:
    return json.loads((HERE / "safety_policy.json").read_text())


@lru_cache
def franchises_seed() -> list[dict]:
    return json.loads((HERE / "franchises.json").read_text())


def bible_template() -> dict:
    return json.loads((HERE / "character_bible_template.json").read_text())


def age_rules(age_band: str) -> dict:
    bands = policy()["age_bands"]
    if age_band not in bands:
        raise ValueError(f"unknown age band {age_band}; use one of {sorted(bands)}")
    return bands[age_band]


def _phrase_re(phrases: list[str]) -> re.Pattern:
    alts = sorted((re.escape(p.lower()) for p in phrases), key=len, reverse=True)
    return re.compile(r"(?<![\w])(" + "|".join(alts) + r")(?![\w])", re.I)


@lru_cache
def _compiled() -> dict[str, re.Pattern]:
    p = policy()
    return {k: _phrase_re(p[k]) for k in ("blocked_themes", "review_terms", "unsafe_imitation", "third_party_ip",
                                          "living_author_style")}


@dataclass
class Findings:
    blocked: list[str] = field(default_factory=list)  # fail: not for children
    review: list[str] = field(default_factory=list)  # warn: an editor looks closely
    unsafe: list[str] = field(default_factory=list)  # fail: shows a child doing something dangerous
    ip: list[str] = field(default_factory=list)  # fail: someone else's characters or brands
    style: list[str] = field(default_factory=list)  # fail: imitating a living author

    @property
    def failed(self) -> bool:
        return bool(self.blocked or self.unsafe or self.ip or self.style)

    def as_dict(self) -> dict:
        return {k: sorted(set(v)) for k, v in vars(self).items() if v}


def scan(text: str) -> Findings:
    c = _compiled()
    f = Findings()
    f.blocked = [m.group(1).lower() for m in c["blocked_themes"].finditer(text)]
    f.review = [m.group(1).lower() for m in c["review_terms"].finditer(text)]
    f.unsafe = [m.group(1).lower() for m in c["unsafe_imitation"].finditer(text)]
    f.ip = [m.group(1).lower() for m in c["third_party_ip"].finditer(text)]
    f.style = [m.group(1).lower() for m in c["living_author_style"].finditer(text)]
    return f


_WORD = re.compile(r"[A-Za-z']+")
_SENT = re.compile(r"[^.!?]+[.!?]*")


def words(text: str) -> list[str]:
    return _WORD.findall(text)


def sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENT.findall(text) if s.strip()]


def reading_issues(pages: list[str], age_band: str) -> list[str]:
    """Page count, words per page and sentence length for the age band."""
    rules = age_rules(age_band)
    issues = []
    lo, hi = rules["pages"]
    if not lo <= len(pages) <= hi:
        issues.append(f"{len(pages)} pages; ages {age_band} need {lo}-{hi}")
    for i, text in enumerate(pages, start=1):
        n = len(words(text))
        if n > rules["max_words_per_page"]:
            issues.append(f"page {i}: {n} words (max {rules['max_words_per_page']})")
        if n == 0:
            issues.append(f"page {i}: no text")
        for s in sentences(text):
            if len(words(s)) > rules["max_sentence_words"]:
                issues.append(f"page {i}: sentence of {len(words(s))} words (max {rules['max_sentence_words']})")
                break
    return issues


def shingles(text: str, n: int = 5) -> set[str]:
    w = [x.lower() for x in words(text)]
    return {" ".join(w[i:i + n]) for i in range(max(0, len(w) - n + 1))}


def similarity(a: str, b: str, n: int = 5) -> float:
    """Jaccard similarity of word 5-grams: 1.0 identical, near 0 unrelated."""
    sa, sb = shingles(a, n), shingles(b, n)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)
