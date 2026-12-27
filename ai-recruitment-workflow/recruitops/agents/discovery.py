"""Business discovery, requisition intake and sourcing agents."""

from __future__ import annotations

import csv
import io
import re

from sqlalchemy import or_, select, type_coerce

from recruitops import candidates, providers
from recruitops.agents.base import AgentContext, handles
from recruitops.agents.communication import is_suppressed, queue_message, sender_name
from recruitops.integrations.embeddings import cosine
from recruitops.integrations.jobboards import focus_of
from recruitops.models import (
    EMBEDDING_DIM,
    Candidate,
    CandidateEmbedding,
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
    focus_areas = set((ctx.tenant.settings or {}).get("focus_areas", DEFAULT_FOCUS))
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
    for company in {w["company"] for w in watch}:
        prioritize(ctx.session, ctx.tenant, company)
    for company in companies:
        ctx.enqueue("discovery.brief", "discovery", {"company": company}, key=f"brief:{company}:{utcnow().date()}")
    return {"new_leads": created}


# Documented hiring signals for prioritizing prospects (companies, never candidates). Weights sum to 100.
DEFAULT_FOCUS = ["cloud_devops", "security", "data_ml", "software", "govcon"]
SIGNALS = {
    "open_roles": (35, "Open technical roles at the company in the agency's focus areas (5 or more = full weight)"),
    "seniority": (15, "Share of those roles at senior, staff, principal or lead level (higher placement fees)"),
    "recency": (15, "How recently the roles appeared (full weight today, none after 30 days)"),
    "location_fit": (10, "Share of roles that are remote or in the agency's target locations"),
    "govcon": (10, "Cleared or federal roles, when government contracting is a focus area"),
    "relationship": (15, "An existing client with an approved agreement (easier to win new requisitions)"),
}
_SENIOR = ("senior", "sr.", "sr ", "staff", "principal", "lead", "architect", "manager", "head of")


def prioritize(session, tenant, company: str) -> int:
    """Score a company's open leads 0-100 from the documented SIGNALS and store each signal's contribution, so the
    founder can see why a prospect is near the top. Nothing here concerns individual people."""
    leads = list(session.scalars(select(Lead).where(Lead.tenant_id == tenant.id, Lead.company == company,
                                                    Lead.status.in_(["new", "researching", "contacted", "qualified"]))))
    if not leads:
        return 0
    settings = tenant.settings or {}
    targets = [t.lower() for t in settings.get("target_locations", [])]
    focus = set(settings.get("focus_areas", DEFAULT_FOCUS))
    n = len(leads)
    now = utcnow()
    newest_days = min((now - lead.created_at).days for lead in leads)
    contributions = {
        "open_roles": SIGNALS["open_roles"][0] * min(n, 5) / 5,
        "seniority": SIGNALS["seniority"][0] * sum(any(w in lead.job_title.lower() for w in _SENIOR) for lead in leads) / n,
        "recency": SIGNALS["recency"][0] * max(0.0, 1 - newest_days / 30),
        "location_fit": SIGNALS["location_fit"][0] * sum(
            1 for lead in leads if "remote" in (lead.location or "").lower()
            or any(t in (lead.location or "").lower() for t in targets)) / n,
        "govcon": SIGNALS["govcon"][0] if "govcon" in focus and any(lead.focus_area == "govcon" for lead in leads) else 0,
        "relationship": SIGNALS["relationship"][0] if session.scalar(select(Employer.id).where(
            Employer.tenant_id == tenant.id, Employer.name == company, Employer.agreement_status == "approved")) else 0,
    }
    score = round(sum(contributions.values()))
    detail = {k: round(v, 1) for k, v in contributions.items()} | {"open_roles_count": n}
    for lead in leads:
        lead.priority_score, lead.signals = score, detail
    return score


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
@handles("requisition.draft_criteria", "qualification")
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
    a licensed source). Keyword terms, plus semantic matches against each approved criterion when embeddings are
    on. Results are listed for a recruiter, newest activity first — never ranked by fit or similarity."""
    req = ctx.requisition(ctx.payload["requisition_id"])
    if req is None or not req.criteria_approved_at:
        return {"skipped": "criteria not approved"}
    terms = ctx.payload.get("terms") or ctx.llm.search_terms(req.criteria)
    conds = [or_(Candidate.skills_text.ilike(f"%{t}%"), Candidate.headline.ilike(f"%{t}%")) for t in terms]
    by_id: dict[str, Candidate] = {}
    if conds:
        for c in ctx.session.scalars(candidates.live(select(Candidate).where(Candidate.tenant_id == ctx.tenant_id, or_(*conds)))
                                     .order_by(Candidate.last_activity_at.desc()).limit(200)):
            by_id[c.id] = c
    semantic = _semantic_matches(ctx, req)
    if semantic:
        for c in ctx.session.scalars(candidates.live(select(Candidate).where(Candidate.tenant_id == ctx.tenant_id,
                                                                             Candidate.id.in_(list(semantic))))):
            by_id[c.id] = c
    found = [{"candidate_id": c.id, "name": c.full_name, "headline": c.headline,
              "matched_terms": [t for t in terms if t.lower() in f"{c.skills_text} {c.headline or ''}".lower()],
              "related_criteria": sorted(semantic.get(c.id, [])),
              "preference_notes": candidates.preference_notes(c, req)}
             for c in sorted(by_id.values(), key=lambda c: c.last_activity_at, reverse=True)
             if not is_suppressed(ctx.session, ctx.tenant_id, c.email)]
    ctx.create_task("sourcing_review", f"{len(found)} pool matches for {req.title}", assignee=req.owner,
                    detail={"requisition_id": req.id, "terms": terms, "semantic": bool(semantic)})
    return {"terms": terms, "candidates": found}


def _semantic_matches(ctx: AgentContext, req) -> dict[str, set[str]]:
    """candidate id -> ids of approved criteria their redacted skills summary relates to (cosine >= threshold)."""
    emb = providers.embeddings_for(ctx.settings)
    if emb is None or not req.criteria:
        return {}
    vectors = emb.embed([c["text"] for c in req.criteria], "query")
    limit = 1 - ctx.settings.semantic_min_similarity
    out: dict[str, set[str]] = {}
    pg = ctx.session.bind.dialect.name == "postgresql"
    rows = None if pg else list(ctx.session.scalars(select(CandidateEmbedding).where(
        CandidateEmbedding.tenant_id == ctx.tenant_id, CandidateEmbedding.model == emb.model)))
    for crit, vec in zip(req.criteria, vectors, strict=True):
        if pg:  # pgvector's cosine distance operator (<=>), on the column seen as a vector type
            from pgvector.sqlalchemy import Vector

            column = type_coerce(CandidateEmbedding.embedding, Vector(EMBEDDING_DIM))
            ids = ctx.session.scalars(select(CandidateEmbedding.candidate_id).where(
                CandidateEmbedding.tenant_id == ctx.tenant_id, CandidateEmbedding.model == emb.model,
                column.cosine_distance(vec) <= limit).limit(200))
        else:
            ids = [r.candidate_id for r in rows if 1 - cosine(r.embedding, vec) <= limit]
        for cid in ids:
            out.setdefault(cid, set()).add(crit["id"])
    return out


@handles("sourcing.embed", "sourcing")
def embed(ctx: AgentContext) -> dict:
    emb = providers.embeddings_for(ctx.settings)
    cand = ctx.candidate()
    if emb is None or cand is None or cand.anonymized_at:
        return {"skipped": True}
    text = candidates.embedding_text(cand)
    if not text:
        return {"skipped": "no skills text"}
    digest = candidates.text_hash(text)
    row = ctx.session.get(CandidateEmbedding, cand.id)
    if row is not None and row.text_hash == digest and row.model == emb.model:
        return {"unchanged": True}
    vector = emb.embed([text], "document")[0]
    if row is None:
        ctx.session.add(CandidateEmbedding(candidate_id=cand.id, tenant_id=ctx.tenant_id, model=emb.model,
                                           text_hash=digest, embedding=vector))
    else:
        row.model, row.text_hash, row.embedding = emb.model, digest, vector
    return {"embedded": True}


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
    created = skipped = flagged = 0
    for row in csv.DictReader(io.StringIO(ctx.payload["csv"])):
        email = (row.get("email") or "").strip().lower()
        if not _EMAIL.match(email) or is_suppressed(ctx.session, ctx.tenant_id, email):
            skipped += 1
            continue
        if ctx.session.scalar(select(Candidate.id).where(Candidate.tenant_id == ctx.tenant_id, Candidate.email == email)):
            skipped += 1
            continue
        c = Candidate(tenant_id=ctx.tenant_id, first_name=(row.get("first_name") or "")[:120],
                      last_name=(row.get("last_name") or "")[:120], email=email, phone=(row.get("phone") or None),
                      city=(row.get("city") or None), region=(row.get("region") or row.get("state") or None),
                      headline=(row.get("headline") or None), skills_text=(row.get("skills") or "")[:5000],
                      source="licensed_import", source_detail=lic.provider, license_id=lic.id)
        ctx.session.add(c)
        ctx.session.flush()
        flagged += candidates.flag_duplicates(ctx.session, c, f"agent:{ctx.agent}") > 0
        ctx.enqueue("sourcing.embed", "sourcing", {"candidate_id": c.id}, key=f"embed:{c.id}:import", candidate_id=c.id)
        created += 1
    ctx.audit("candidates.imported", "data_license", lic.id, created=created, skipped=skipped, possible_duplicates=flagged)
    return {"created": created, "skipped": skipped, "possible_duplicates": flagged}


def employer_for(ctx: AgentContext, employer_id: str) -> Employer | None:
    return ctx.owned(Employer, employer_id)
