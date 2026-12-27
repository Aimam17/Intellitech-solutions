"""Candidate records: duplicate detection, merging, preferences and the text used for semantic search.

Duplicates are flagged for a person, never merged automatically: two people can share a name, and a wrong merge
would mix two people's data. ``merge`` is a human-only action (policy ``candidate.merge``).
"""

from __future__ import annotations

import hashlib
import re

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from recruitops import audit
from recruitops.db import Base
from recruitops.models import (
    Application,
    Candidate,
    CandidateEmbedding,
    CareerSubscription,
    DemographicResponse,
    PortalToken,
    Task,
    utcnow,
)
from recruitops.redact import redact_text

PREFERENCE_KEYS = {"roles", "locations", "work_modes", "min_base_salary", "relocate", "contact_channel", "notes"}
WORK_MODES = {"remote", "hybrid", "onsite"}


def _digits(phone: str | None) -> str:
    return re.sub(r"\D", "", phone or "")[-10:]


def possible_duplicates(session: Session, cand: Candidate) -> list[Candidate]:
    """Other live records in the agency that may be the same person: the same phone number, or the same full name in
    the same city or state (or with no location on one side)."""
    base = select(Candidate).where(Candidate.tenant_id == cand.tenant_id, Candidate.id != cand.id,
                                   Candidate.anonymized_at.is_(None), Candidate.merged_into_id.is_(None))
    out: dict[str, Candidate] = {}
    phone = _digits(cand.phone)
    if len(phone) == 10:
        for c in session.scalars(base.where(Candidate.phone.is_not(None))):
            if _digits(c.phone) == phone:
                out[c.id] = c
    same_name = base.where(Candidate.first_name.ilike(cand.first_name.strip()), Candidate.last_name.ilike(cand.last_name.strip()))
    if cand.first_name.strip() and cand.last_name.strip():
        for c in session.scalars(same_name):
            places = {(c.city or "").lower(), (c.region or "").lower()} - {""}
            mine = {(cand.city or "").lower(), (cand.region or "").lower()} - {""}
            if not places or not mine or places & mine:
                out[c.id] = c
    return list(out.values())


def flag_duplicates(session: Session, cand: Candidate, actor: str) -> int:
    dups = possible_duplicates(session, cand)
    if dups:
        session.add(Task(tenant_id=cand.tenant_id, candidate_id=cand.id, kind="possible_duplicate",
                         title=f"Possible duplicate record ({len(dups)}): check and merge if it is the same person",
                         detail={"candidate_id": cand.id, "duplicates": [d.id for d in dups]}))
        audit.record(session, cand.tenant_id, actor, "candidate.duplicate_flagged", "candidate", cand.id,
                     duplicates=[d.id for d in dups])
    return len(dups)


class MergeError(Exception):
    pass


def merge(session: Session, keep: Candidate, dup: Candidate, actor: str, note: str) -> dict:
    """Move everything recorded for ``dup`` onto ``keep``, then retire ``dup`` (kept as a pointer, identity removed)."""
    if keep.tenant_id != dup.tenant_id or keep.id == dup.id:
        raise MergeError("both records must be different candidates of the same agency")
    if dup.anonymized_at or dup.merged_into_id:
        raise MergeError("the duplicate was already deleted or merged")
    clash = session.scalar(select(Application.requisition_id).where(Application.candidate_id == dup.id).where(
        Application.requisition_id.in_(select(Application.requisition_id).where(Application.candidate_id == keep.id))))
    if clash:
        raise MergeError("both records applied to the same requisition: withdraw one application first")
    if session.scalar(select(CareerSubscription.id).where(CareerSubscription.candidate_id == dup.id)) and \
            session.scalar(select(CareerSubscription.id).where(CareerSubscription.candidate_id == keep.id)):
        raise MergeError("both records hold a CareerAI subscription: cancel one first")
    if session.scalar(select(DemographicResponse.id).where(DemographicResponse.candidate_id == dup.id)) and \
            session.scalar(select(DemographicResponse.id).where(DemographicResponse.candidate_id == keep.id)):
        session.execute(DemographicResponse.__table__.delete().where(DemographicResponse.candidate_id == dup.id))
    session.execute(CandidateEmbedding.__table__.delete().where(CandidateEmbedding.candidate_id == dup.id))
    moved = {}
    for table in Base.metadata.sorted_tables:
        if table.name in ("candidates", "candidate_embeddings") or "candidate_id" not in table.c:
            continue
        n = session.execute(update(table).where(table.c.candidate_id == dup.id).values(candidate_id=keep.id)).rowcount
        if n:
            moved[table.name] = n
    session.execute(update(PortalToken).where(PortalToken.subject_type == "candidate", PortalToken.subject_id == dup.id)
                    .values(revoked=True))
    # Fill gaps on the kept record; never overwrite what is there.
    for f in ("phone", "city", "region", "country", "headline", "work_authorization_stated", "clearance_stated"):
        if not getattr(keep, f) and getattr(dup, f):
            setattr(keep, f, getattr(dup, f))
    if dup.skills_text and dup.skills_text not in keep.skills_text:
        keep.skills_text = f"{keep.skills_text}\n{dup.skills_text}".strip()[:20000]
    keep.preferences = {**(dup.preferences or {}), **(keep.preferences or {})}
    keep.do_not_contact = keep.do_not_contact or dup.do_not_contact
    keep.last_activity_at = max(keep.last_activity_at, dup.last_activity_at)
    dup.merged_into_id = keep.id
    dup.first_name, dup.last_name, dup.phone, dup.headline, dup.skills_text = "Merged", "Record", None, None, ""
    dup.email = f"merged+{dup.id}@invalid"
    dup.do_not_contact, dup.anonymized_at = True, utcnow()
    audit.record(session, keep.tenant_id, actor, "candidate.merged", "candidate", keep.id, merged=dup.id, moved=moved, note=note)
    return moved


def clean_preferences(prefs: dict) -> dict:
    unknown = set(prefs) - PREFERENCE_KEYS
    if unknown:
        raise ValueError(f"unknown preference fields: {sorted(unknown)}")
    out = dict(prefs)
    modes = set(out.get("work_modes") or [])
    if modes - WORK_MODES:
        raise ValueError(f"work_modes must be among {sorted(WORK_MODES)}")
    if out.get("min_base_salary") is not None and float(out["min_base_salary"]) < 0:
        raise ValueError("min_base_salary must be positive")
    for k in ("roles", "locations"):
        if k in out and not isinstance(out[k], list):
            raise ValueError(f"{k} must be a list")
    if "notes" in out:
        out["notes"] = str(out["notes"])[:1000]
    return out


def preference_notes(cand: Candidate, req) -> list[str]:
    """Where a role conflicts with what the candidate said they want. Shown to the recruiter, not used to rank."""
    p = cand.preferences or {}
    notes = []
    if p.get("work_modes") and req.work_mode not in p["work_modes"]:
        notes.append(f"prefers {', '.join(p['work_modes'])}; role is {req.work_mode}")
    if p.get("min_base_salary") and req.salary_max and float(req.salary_max) < float(p["min_base_salary"]):
        notes.append("role's salary range is below the candidate's stated minimum")
    if p.get("locations") and req.work_mode != "remote" and req.location and not any(
            loc.lower() in req.location.lower() for loc in p["locations"]) and not p.get("relocate"):
        notes.append(f"prefers {', '.join(p['locations'])}; not open to relocating")
    return notes


def embedding_text(cand: Candidate) -> str:
    """The only text embedded for search: headline and skills summary, with identity and protected-trait proxies
    removed."""
    return redact_text(f"{cand.headline or ''}\n{cand.skills_text or ''}", names=[cand.first_name, cand.last_name]).strip()


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def live(stmt):
    return stmt.where(Candidate.anonymized_at.is_(None), Candidate.merged_into_id.is_(None),
                      Candidate.do_not_contact.is_(False))


__all__ = ["possible_duplicates", "flag_duplicates", "merge", "MergeError", "clean_preferences", "preference_notes",
           "embedding_text", "text_hash", "live"]
