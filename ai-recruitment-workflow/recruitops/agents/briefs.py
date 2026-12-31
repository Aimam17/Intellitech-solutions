"""Candidate brief agent and client assistant agent.

The brief agent assembles a draft only from what is on record: résumé quotes already verified word for word by the
qualification agent, notes interviewers wrote, scores a person gave, and the recruiter's evidence review. It writes
nothing new about the candidate and never rates them.
"""

from __future__ import annotations

from sqlalchemy import select

from recruitops.agents.base import AgentContext, handles
from recruitops.models import (
    Application,
    AssessmentAssignment,
    CandidateBrief,
    EmployerContact,
    EvidenceReport,
    Interview,
    Requisition,
)


@handles("brief.draft", "brief")
def draft(ctx: AgentContext) -> dict:
    app = ctx.owned(Application, ctx.payload["application_id"])
    if app is None:
        return {"skipped": "application not found"}
    req = ctx.session.get(Requisition, app.requisition_id)
    criteria = {c["id"]: c["text"] for c in (req.criteria if req else [])}
    report = ctx.session.scalar(select(EvidenceReport).where(EvidenceReport.application_id == app.id)
                                .order_by(EvidenceReport.created_at.desc()).limit(1))
    account: list[dict] = []
    open_q: list[dict] = []
    for item in (report.items if report else []):
        text = criteria.get(item.get("criterion_id"), item.get("criterion_id", ""))
        quotes = [q for q in item.get("quotes") or [] if q]
        if item.get("status") == "evidence_found" and quotes:
            account.append({"text": f'{text}: "{quotes[0]}"', "source": "candidate's résumé"})
        else:
            open_q.append({"text": f"{text}: not shown in the résumé yet; ask or verify.", "criterion_id": item.get("criterion_id")})
    observed: list[dict] = []
    if report and report.reviewed_by and report.reviewer_notes:
        observed.append({"text": report.reviewer_notes, "source": "recruiter's evidence review", "by": report.reviewed_by})
    for itv in ctx.session.scalars(select(Interview).where(Interview.application_id == app.id)):
        for n in itv.notes or []:
            observed.append({"text": n["note"], "source": f"{itv.kind} interview notes", "by": n["by"]})
    for asg in ctx.session.scalars(select(AssessmentAssignment).where(AssessmentAssignment.application_id == app.id,
                                                                     AssessmentAssignment.scored_by.is_not(None))):
        observed.append({"text": "Exercise scored by a reviewer: " + ", ".join(f"{k} {v:g}" for k, v in (asg.scores or {}).items()),
                         "source": "technical exercise", "by": asg.scored_by})
    n = len(list(ctx.session.scalars(select(CandidateBrief.id).where(CandidateBrief.application_id == app.id))))
    for old in ctx.session.scalars(select(CandidateBrief).where(CandidateBrief.application_id == app.id,
                                                                CandidateBrief.status.in_(["draft", "corrected"]))):
        old.status = "superseded"
    b = CandidateBrief(tenant_id=ctx.tenant_id, application_id=app.id, version=n + 1, status="draft",
                       headline=f"Candidate for {req.title}" if req else "Candidate brief",
                       account=account[:20], observed=observed[:20], open_questions=open_q[:20], corrections=[],
                       created_by="agent:brief")
    ctx.session.add(b)
    ctx.session.flush()
    ctx.audit("brief.drafted", "candidate_brief", b.id, version=b.version)
    return {"brief_id": b.id, "version": b.version, "account": len(account), "observed": len(observed), "open": len(open_q)}


@handles("assistant.answer", "client_assistant")
def assistant(ctx: AgentContext) -> dict:
    from recruitops.briefs import answer

    contact = ctx.owned(EmployerContact, ctx.payload["contact_id"])
    if contact is None:
        return {"answer": "I can only answer from approved briefs you have access to.", "quotes": []}
    out = answer(ctx.session, contact, ctx.payload["requisition_id"], ctx.payload["question"])
    ctx.audit("assistant.answered", "employer_contact", contact.id, quotes=len(out["quotes"]))
    return out
