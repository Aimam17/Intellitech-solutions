"""Claims check: public content may state only approved claims (proposal: human-approved claims; no invented
statistics, results or testimonials).

The check is deterministic and errs on the side of asking. Each sentence that contains a figure (numbers,
percentages, money, multipliers), a superlative or guarantee, a result or testimonial, or (for regulated businesses)
a health claim must be covered by an approved claim: the figure appears in an approved claim, or the sentence
contains an approved claim's text. Prices must match an offer in the business profile. Anything else is a blocking
finding: the content cannot be approved until it is rewritten or a manager approves the claim with its evidence.
Placeholders the drafting model was told to write ([NEEDS APPROVED CLAIM]) are blocking too.
"""

from __future__ import annotations

import re

_SENT = re.compile(r"(?<=[.!?])\s+|\n+")
_NUM = re.compile(r"(?:\$\s?\d[\d,]*(?:\.\d+)?[kKmM]?|\d[\d,]*(?:\.\d+)?\s?(?:%|percent|x\b|times\b)|\b\d[\d,]*(?:\.\d+)?\b)")
_SUPER = re.compile(r"\b(best|#1|number one|no\.? ?1|leading|top-rated|fastest|cheapest|guarantee[ds]?|guaranteed|"
                    r"risk[- ]free|proven|unbeatable|award[- ]winning|only (?:platform|solution|tool)|world[- ]class|"
                    r"100% (?:accurate|secure|compliant)|certified|clinically)\b", re.I)
_RESULT = re.compile(r"\b(customers? (?:say|said|love|report)|testimonial|case study|helped \w+ (?:increase|reduce|save|grow)|"
                     r"increase[sd]? (?:revenue|sales|leads)|save[sd]? \d|reduc(?:e|ed|es) (?:costs?|time) by)\b", re.I)
_HEALTH = re.compile(r"\b(cure[sd]?|treat(?:s|ed|ment)?|diagnos(?:e|es|is)|prevent(?:s|ion)?|heal(?:s|ing)?|"
                     r"clinically|FDA|doctor[- ]recommended|weight loss|reverse[sd]?)\b", re.I)
_PLACEHOLDER = re.compile(r"\[NEEDS APPROVED CLAIM\]", re.I)
_TEMPLATE = re.compile(r"\{\{\s*\w+\s*\}\}")
_IGNORE_NUM = re.compile(r"^(?:19|20)\d\d$")  # years
_DURATION = re.compile(r"\b\d{1,3}[- ]?(?:minute|min)s?\b", re.I)  # "a 15-minute demo" is logistics, not a claim


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w%$.\s]", " ", s.lower())).strip()


def _figures(text: str) -> set[str]:
    out = set()
    for m in _NUM.findall(_DURATION.sub("", text)):
        v = re.sub(r"[\s,]", "", m.lower()).replace("percent", "%").replace("times", "x")
        if not _IGNORE_NUM.match(v):
            out.add(v)
    return out


def check(text: str, *, claims: list[str], offer_prices: list[str], regulated: bool = False) -> dict:
    """Returns {"ok", "findings": [{"sentence", "issue", "severity": block|review}], "used_claims": [...]}. Only
    blocking findings stop approval; review findings are shown to the approver."""
    findings, used = [], set()
    claim_norms = [(c, _norm(c)) for c in claims if c.strip()]
    claim_figs = set().union(*[_figures(c) for c in claims]) if claims else set()
    price_figs = set().union(*[_figures(p) for p in offer_prices]) if offer_prices else set()
    for raw in _SENT.split(text or ""):
        sentence = _TEMPLATE.sub("", raw).strip()
        if not sentence:
            continue
        if _PLACEHOLDER.search(sentence):
            findings.append({"sentence": sentence[:300], "issue": "needs an approved claim here", "severity": "block"})
            continue
        n = _norm(sentence)
        covering = [c for c, cn in claim_norms if cn and cn in n]
        used.update(covering)
        if covering:
            continue
        figs = _figures(sentence)
        loose = {f for f in figs - claim_figs - price_figs if not re.fullmatch(r"[1-9]", f)}  # "1 call", "3 steps" are fine
        reused = (figs & claim_figs) - price_figs
        if reused:
            findings.append({"sentence": sentence[:300], "issue": f"uses an approved figure ({', '.join(sorted(reused))}) in "
                             "new wording: check it says the same as the approved claim", "severity": "review"})
        if any(f.startswith("$") for f in figs - price_figs - claim_figs):
            findings.append({"sentence": sentence[:300], "issue": "price not in the business's offers", "severity": "block"})
        elif loose:
            findings.append({"sentence": sentence[:300], "issue": f"figure not in an approved claim: {', '.join(sorted(loose))}",
                             "severity": "block"})
        if _SUPER.search(sentence):
            findings.append({"sentence": sentence[:300], "issue": f"superlative or guarantee: '{_SUPER.search(sentence).group(0)}'",
                             "severity": "block"})
        if _RESULT.search(sentence):
            findings.append({"sentence": sentence[:300], "issue": "result or testimonial not in approved claims", "severity": "block"})
        if regulated and _HEALTH.search(sentence):
            findings.append({"sentence": sentence[:300], "issue": f"health claim: '{_HEALTH.search(sentence).group(0)}' "
                             "(regulated: compliance review required)", "severity": "block"})
    return {"ok": not any(f["severity"] == "block" for f in findings), "findings": findings, "used_claims": sorted(used)}
