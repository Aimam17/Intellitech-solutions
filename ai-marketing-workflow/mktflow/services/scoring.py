"""Lead qualification (proposal section 04): a weighted heuristic, not a purchase probability.

| Factor                 | Weight |
|------------------------|--------|
| ICP fit                | 30%    |
| Intent                 | 25%    |
| Budget                 | 20%    |
| Decision-maker access  | 15%    |
| Timing                 | 10%    |

80-100: prioritize; 60-79: nurture; below 60: low priority. Missing evidence is flagged, never treated as confirmed:
an unknown factor contributes nothing, and the result shows the range it could reach once known.

Each factor value is 0-100 and comes from rules over recorded facts (``rules``) or from a person, with a note. The
proposal's example (90, 75, 80, 85, 70) scores 81.5.
"""

from __future__ import annotations

from dataclasses import dataclass, field

WEIGHTS = {"icp_fit": 0.30, "intent": 0.25, "budget": 0.20, "access": 0.15, "timing": 0.10}
LABELS = {"icp_fit": "ICP fit", "intent": "Intent", "budget": "Budget", "access": "Decision-maker access", "timing": "Timing"}

SENIOR = ("owner", "founder", "ceo", "president", "principal", "partner", "director", "vp", "vice president", "head of",
          "chief", "cto", "cfo", "coo", "cio", "ciso", "managing")
MANAGER = ("manager", "lead", "superintendent", "administrator", "coordinator")
INTENT_EVENTS = {"demo.requested": 95, "reply.interested": 85, "form.submitted": 75, "trial.started": 90, "pricing.viewed": 65,
                 "content.downloaded": 50, "visit": 35}


@dataclass
class Score:
    score: float
    band: str
    potential_max: float
    factors: dict
    flags: list[str] = field(default_factory=list)


def band(score: float) -> str:
    return "prioritize" if score >= 80 else "nurture" if score >= 60 else "low"


def compute(factors: dict[str, dict | float | None]) -> Score:
    """``factors``: name -> value (0-100) or {"value", "evidence", "by"} or None (unknown)."""
    clean, flags, total, unknown_weight = {}, [], 0.0, 0.0
    for name, w in WEIGHTS.items():
        f = factors.get(name)
        f = f if isinstance(f, dict) else {"value": f}
        v = f.get("value")
        if v is None:
            unknown_weight += w
            flags.append(f"{LABELS[name]}: no evidence yet")
            clean[name] = {"value": None, "evidence": f.get("evidence"), "by": f.get("by")}
            continue
        v = max(0.0, min(100.0, float(v)))
        if not f.get("evidence"):
            flags.append(f"{LABELS[name]}: value given without evidence")
        clean[name] = {"value": v, "evidence": f.get("evidence"), "by": f.get("by", "rules")}
        total += w * v
    s = round(total, 2)
    return Score(s, band(s), round(s + 100 * unknown_weight, 2), clean, flags)


def rules(*, profile: dict, account: dict | None, contact: dict | None, events: list[str], declared: dict | None = None) -> dict:
    """Factor values from recorded facts only. ``declared``: what the prospect told us (budget, timeline)."""
    icp = profile.get("icp") or {}
    declared = declared or {}
    out: dict[str, dict | None] = {}

    # ICP fit: industry, size, geography, locations against the business's ICP
    if account:
        checks, hits, ev = 0, 0, []
        if icp.get("industries"):
            checks += 1
            ok = (account.get("industry") or "").lower() in [i.lower() for i in icp["industries"]]
            hits += ok
            ev.append(f"industry {account.get('industry') or 'unknown'}{'' if ok else ' (outside ICP)'}")
        if icp.get("min_employees") or icp.get("max_employees"):
            if account.get("employees") is not None:
                checks += 1
                ok = icp.get("min_employees", 0) <= account["employees"] <= icp.get("max_employees", 10**9)
                hits += ok
                ev.append(f"{account['employees']} employees")
        if icp.get("regions"):
            if account.get("region"):
                checks += 1
                ok = any(r.lower() in account["region"].lower() for r in icp["regions"])
                hits += ok
                ev.append(f"region {account['region']}")
        if icp.get("min_locations") and account.get("locations") is not None:
            checks += 1
            ok = account["locations"] >= icp["min_locations"]
            hits += ok
            ev.append(f"{account['locations']} locations")
        out["icp_fit"] = {"value": round(100 * hits / checks), "evidence": "; ".join(ev)} if checks else None
    else:
        out["icp_fit"] = None

    # Intent: the strongest observed event, plus recorded signals (expansion, hiring, ads, no visualizer...)
    best = max((INTENT_EVENTS.get(e, 0) for e in events), default=0)
    sig = [s for s in (account or {}).get("signals", []) if s.get("type") in (icp.get("intent_signals") or [])]
    if sig:
        best = max(best, min(80, 50 + 10 * len(sig)))
    out["intent"] = {"value": best, "evidence": ", ".join(events + [s["type"] for s in sig])} if best else None

    # Budget: declared, or inferred from company size against the offer's minimum
    if declared.get("budget_monthly") is not None:
        need = float(icp.get("min_budget_monthly") or 0)
        v = 100 if float(declared["budget_monthly"]) >= need else 40
        out["budget"] = {"value": v, "evidence": f"declared ${declared['budget_monthly']}/month"}
    elif account and account.get("employees") and icp.get("budget_employees_threshold"):
        v = 80 if account["employees"] >= icp["budget_employees_threshold"] else 50
        out["budget"] = {"value": v, "evidence": f"size proxy: {account['employees']} employees"}
    else:
        out["budget"] = None

    # Access: the contact's title
    title = ((contact or {}).get("title") or "").lower()
    if title:
        v = 85 if any(k in title for k in SENIOR) else 60 if any(k in title for k in MANAGER) else 30
        out["access"] = {"value": v, "evidence": f"title: {contact.get('title')}"}
    else:
        out["access"] = None

    # Timing: declared timeline, or a recent request
    tl = (declared.get("timeline") or "").lower()
    if tl:
        v = 90 if tl in ("now", "this_month", "asap") else 70 if tl in ("this_quarter", "1-3_months") else 30
        out["timing"] = {"value": v, "evidence": f"declared timeline: {tl}"}
    elif "demo.requested" in events or "trial.started" in events:
        out["timing"] = {"value": 70, "evidence": "recent demo request or trial"}
    else:
        out["timing"] = None
    return out


def merge(rule_values: dict, overrides: dict) -> dict:
    """A person's values (with notes) take precedence over rules."""
    out = dict(rule_values)
    for k, v in (overrides or {}).items():
        if k in WEIGHTS and isinstance(v, dict) and (v.get("by") or "").startswith("user:"):
            out[k] = v
    return out
