"""Business discovery, requisition intake and sourcing agents."""

from __future__ import annotations

import csv
import io
import re

from sqlalchemy import or_, select

from recruitops import providers
from recruitops.agents.base import AgentContext, handles
from recruitops.agents.communication import is_suppressed, queue_message, sender_name
from recruitops.integrations.jobboards import focus_of
from recruitops.models import (
    Candidate,
    DataLicense,
    Employer,
    EmployerContact,
    Lead,
    utcnow,
)


# ------------------------------------------------------------------------------------------ discovery
@handles("discovery.scan", "discovery")
def scan(ctx: AgentContext) -> dict:
    """Read the public job boards of the companies on the watchlist; record technical roles as leads."""
    watch = (ctx.tenant.settings or {}).get("watchlist", [])
    boards = providers.job_boards_for(ctx.settings)
    focus_areas = set((ctx.tenant.settings or {}).get("focus_areas", ["cloud_devops", "security", "data_ml", "software"]))
    created, companies = 0, set()
    for w in watch:
        try:
            postings = boards.postings(w["ats"], w["token"])
        except Exception as e:  # noqa: BLE001 - one broken board must not stop the scan
            ctx.audit("discovery.board_error", company=w.get("company"), error=type(e).__name__)
            continue
        for p in postings:
            area = focus_of(p.title)
            if area not in focus_areas:
                continue
            exists = ctx.session.scalar(select(Lead.id).where(Lead.tenant_id == ctx.tenant_id, Lead.source == p.source,
                                                              Lead.source_ref == p.ref))
            if exists:
                continue
            ctx.session.add(Lead(tenant_id=ctx.tenant_id, company=w["company"], source=p.source, source_ref=p.ref,
                                 job_title=p.title[:300], job_url=p.url, location=p.location, focus_area=area))
            created += 1
            companies.add(w["company"])
    ctx.session.flush()
    for company in companies:
        ctx.enqueue("discovery.brief", "discovery", {"company": company}, key=f"brief:{company}:{utcnow().date()}")
    return {"new_leads": created}


@handles("discovery.brief", "discovery")
def brief(ctx: AgentContext) -> dict:
    company = ctx.payload["company"]
    leads = list(ctx.session.scalars(select(Lead).where(Lead.tenant_id == ctx.tenant_id, Lead.company == company,
                                                        Lead.status.in_(["new", "researching"]))))
    if not leads:
        return {"skipped": "no open leads"}
    text = ctx.llm.lead_brief(company, [{"title": lead.job_title, "location": lead.location} for lead in leads])
    for lead in leads:
        lead.brief = text
    ctx.create_task("sales", f"New hiring signals at {company} ({len(leads)} technical roles)", detail={"company": company})
    return {"leads": len(leads)}


@handles("discovery.pitch", "discovery")
def pitch(ctx: AgentContext) -> dict:
    """Draft an introduction to a hiring contact. Always reviewed before it is sent."""
    lead = ctx.owned(Lead, ctx.payload["lead_id"])
    contact = ctx.owned(EmployerContact, ctx.payload["contact_id"])
    if lead is None or contact is None:
        return {"skipped": "not found"}
    if is_suppressed(ctx.session, ctx.tenant_id, contact.email):
        return {"skipped": "do not contact"}
    body = (f"Hi {contact.name.split()[0]},\n\nI noticed {lead.company} is hiring for {lead.job_title}. "
            f"{sender_name(ctx)} specializes in senior cloud, DevOps and security hiring, and we vet each "
            "candidate's documented evidence for the role's requirements before you see them. Would a short call "
            f"this week be useful?\n\n{sender_name(ctx)}")
    msg = queue_message(ctx, to=contact.email, subject=f"{lead.job_title} search at {lead.company}", body=body,
                        purpose="pitch", employer_contact_id=contact.id, lead_id=lead.id, key=f"pitch:{lead.id}")
    lead.status = "contacted" if msg.status == "sent" else "researching"
    return {"message_id": msg.id}


# ------------------------------------------------------------------------------------------ requisition intake
@handles("requisition.draft_criteria", "intake")
def draft_criteria(ctx: AgentContext) -> dict:
    req = ctx.requisition(ctx.payload["requisition_id"])
    if req is None:
        return {"skipped": "not found"}
    criteria, refused = ctx.llm.draft_criteria(req.title, req.description)
    req.criteria = criteria
    req.criteria_version += 1
    req.criteria_approved_by = req.criteria_approved_at = None
    ctx.create_task("criteria_review", f"Review and approve the criteria for {req.title}",
                    assignee=req.owner, detail={"requisition_id": req.id, "refused": refused})
    ctx.audit("requisition.criteria_drafted", "requisition", req.id, count=len(criteria), refused=len(refused))
    return {"criteria": len(criteria), "refused": refused}


# ------------------------------------------------------------------------------------------ sourcing
@handles("sourcing.search", "sourcing")
def search(ctx: AgentContext) -> dict:
    """Search the agency's own pool (people who applied, consented to the talent pool, were referred, or came from
    a licensed source). Results are listed for a recruiter, newest activity first — not ranked by fit."""
    req = ctx.requisition(ctx.payload["requisition_id"])
    if req is None or not req.criteria_approved_at:
        return {"skipped": "criteria not approved"}
    terms = ctx.payload.get("terms") or ctx.llm.search_terms(req.criteria)
    conds = [or_(Candidate.skills_text.ilike(f"%{t}%"), Candidate.headline.ilike(f"%{t}%")) for t in terms]
    if not conds:
        return {"terms": [], "candidates": []}
    rows = ctx.session.scalars(select(Candidate).where(Candidate.tenant_id == ctx.tenant_id,
                                                       Candidate.anonymized_at.is_(None),
                                                       Candidate.do_not_contact.is_(False), or_(*conds))
                               .order_by(Candidate.last_activity_at.desc()).limit(200))
    found = [{"candidate_id": c.id, "name": c.full_name, "headline": c.headline,
              "matched_terms": [t for t in terms if t.lower() in f"{c.skills_text} {c.headline or ''}".lower()]}
             for c in rows if not is_suppressed(ctx.session, ctx.tenant_id, c.email)]
    ctx.create_task("sourcing_review", f"{len(found)} pool matches for {req.title}", assignee=req.owner,
                    detail={"requisition_id": req.id, "terms": terms})
    return {"terms": terms, "candidates": found}


_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@handles("sourcing.import", "sourcing")
def import_licensed(ctx: AgentContext) -> dict:
    """Import candidates from a licensed provider's export, after a lead approved the batch and its licence."""
    ctx.require_authorization("candidate.import_licensed")
    lic = ctx.owned(DataLicense, ctx.payload["license_id"])
    if lic is None:
        return {"skipped": "licence not found"}
    if lic.expires_on and lic.expires_on < utcnow().date():
        return {"skipped": "licence expired"}
    created = skipped = 0
    for row in csv.DictReader(io.StringIO(ctx.payload["csv"])):
        email = (row.get("email") or "").strip().lower()
        if not _EMAIL.match(email) or is_suppressed(ctx.session, ctx.tenant_id, email):
            skipped += 1
            continue
        if ctx.session.scalar(select(Candidate.id).where(Candidate.tenant_id == ctx.tenant_id, Candidate.email == email)):
            skipped += 1
            continue
        ctx.session.add(Candidate(tenant_id=ctx.tenant_id, first_name=(row.get("first_name") or "")[:120],
                                  last_name=(row.get("last_name") or "")[:120], email=email,
                                  city=(row.get("city") or None), region=(row.get("region") or row.get("state") or None),
                                  headline=(row.get("headline") or None), skills_text=(row.get("skills") or "")[:5000],
                                  source="licensed_import", source_detail=lic.provider, license_id=lic.id))
        created += 1
    ctx.audit("candidates.imported", "data_license", lic.id, created=created, skipped=skipped)
    return {"created": created, "skipped": skipped}


def employer_for(ctx: AgentContext, employer_id: str) -> Employer | None:
    return ctx.owned(Employer, employer_id)
