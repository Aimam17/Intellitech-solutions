"""Government contractor recruitment: labor category (LCAT) qualification checklists.

Deterministic, not AI: a candidate's *recruiter-confirmed* facts (years of experience, education, certifications,
and a clearance confirmed through the authorized process) are compared with the contract's LCAT requirements.
Clearance is never inferred; a candidate's own statement is shown as "stated, not verified".
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from recruitops.models import Candidate, CandidateFact, Lcat

EDU_LEVEL = {"none": 0, "high_school": 1, "associate": 2, "bachelor": 3, "master": 4, "doctorate": 5}
CLEARANCE_LEVEL = {"public trust": 1, "confidential": 2, "secret": 3, "top secret": 4, "ts": 4, "ts/sci": 5, "top secret/sci": 5}


def _clearance(value: str | None) -> int:
    return CLEARANCE_LEVEL.get((value or "").strip().lower(), 0)


def qualify(session: Session, candidate: Candidate, lcat: Lcat) -> dict:
    facts = list(session.scalars(select(CandidateFact).where(CandidateFact.candidate_id == candidate.id)))
    years = max((float(f.value) for f in facts if f.kind == "years_experience" and _num(f.value)), default=0.0)
    edu = max((EDU_LEVEL.get(f.value.lower(), 0) for f in facts if f.kind == "education"), default=0)
    certs = {f.value.strip().lower(): f.verified for f in facts if f.kind == "certification"}
    checks = []

    need_edu = EDU_LEVEL.get((lcat.min_education or "none").lower(), 0)
    extra_years = max(0.0, years - lcat.min_years)
    edu_ok = edu >= need_edu or (lcat.education_substitution_years and extra_years >= lcat.education_substitution_years)
    checks.append({"requirement": f"Education: {lcat.min_education or 'none'}"
                                  + (f" (or {lcat.education_substitution_years} extra years)" if lcat.education_substitution_years else ""),
                   "status": "met" if edu_ok else "not_met"})
    checks.append({"requirement": f"{lcat.min_years}+ years of experience", "status": "met" if years >= lcat.min_years else "not_met",
                   "detail": f"{years:g} years confirmed"})
    for group in lcat.required_certs or []:
        names = [g.strip().lower() for g in group]
        held = [n for n in names if n in certs]
        status = "met" if any(certs[n] for n in held) else ("unverified" if held else "not_met")
        checks.append({"requirement": "Certification: one of " + ", ".join(group), "status": status})
    if lcat.clearance_required:
        need = _clearance(lcat.clearance_required)
        if _clearance(candidate.clearance_verified) >= need:
            status, detail = "met", f"verified by {candidate.clearance_verified_by} on {candidate.clearance_verified_on}"
        elif candidate.clearance_stated:
            status, detail = "unverified", f"candidate states '{candidate.clearance_stated}'; confirm through the authorized process"
        else:
            status, detail = "not_met", "no clearance stated or verified"
        checks.append({"requirement": f"Clearance: {lcat.clearance_required}", "status": status, "detail": detail})
    overall = ("qualified" if all(c["status"] == "met" for c in checks)
               else "pending_verification" if all(c["status"] in ("met", "unverified") for c in checks) else "not_qualified")
    return {"lcat": lcat.code, "overall": overall, "checks": checks}


def _num(v: str) -> bool:
    try:
        float(v)
        return True
    except ValueError:
        return False
