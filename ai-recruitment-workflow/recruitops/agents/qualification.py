"""Document processing and the qualification agent (evidence extraction)."""

from __future__ import annotations

from datetime import date

from sqlalchemy import select

from recruitops import compliance
from recruitops.agents.base import AgentContext, NotAuthorized, handles
from recruitops.models import Application, Document, EvidenceReport, Requisition
from recruitops.queue import Reschedule
from recruitops.redact import redact_text
from recruitops.storage import extract_text


@handles("document.process", "documents")
def process_document(ctx: AgentContext) -> dict:
    """Wait for a clean malware verdict, extract text, and start evidence extraction for open applications."""
    doc = ctx.owned(Document, ctx.payload["document_id"])
    if doc is None:
        return {"skipped": "not found"}
    if doc.scan_status == "pending":
        verdict = ctx.store.malware_status(doc.storage_key)
        if verdict is None:
            raise Reschedule(30, "waiting for the malware scan")
        if verdict != "NO_THREATS_FOUND":
            doc.scan_status = "rejected"
            ctx.store.delete(doc.storage_key)
            ctx.create_task("document_rejected", f"Document {doc.filename} was rejected by the malware scan ({verdict})",
                            candidate_id=doc.candidate_id)
            ctx.audit("document.rejected", "document", doc.id, verdict=verdict)
            return {"rejected": verdict}
        doc.scan_status = "clean"
    if doc.text_key is None:
        ext = "." + doc.filename.rsplit(".", 1)[-1].lower() if "." in doc.filename else ""
        text = extract_text(ext, ctx.store.get(doc.storage_key), ctx.settings.document_parser)
        if text is None:
            ctx.create_task("ocr_needed", f"{doc.filename} has no text layer: request a text PDF/DOCX or transcribe",
                            candidate_id=doc.candidate_id)
            return {"text": False}
        doc.text_key = f"{doc.storage_key}.txt"
        ctx.store.put(doc.text_key, text.encode())
    if doc.kind == "resume" and doc.candidate_id:
        for app in ctx.session.scalars(select(Application).where(Application.candidate_id == doc.candidate_id,
                                                                 Application.stage == "screening")):
            req = ctx.session.get(Requisition, app.requisition_id)
            ctx.enqueue("qualification.extract", "qualification", {"application_id": app.id},
                        key=f"evidence:{app.id}:v{req.criteria_version}:{doc.id}")
    return {"text": True}


def _latest_resume(ctx: AgentContext, candidate_id: str) -> Document | None:
    return ctx.session.scalar(select(Document).where(Document.candidate_id == candidate_id, Document.kind == "resume",
                                                     Document.scan_status == "clean", Document.text_key.is_not(None))
                              .order_by(Document.created_at.desc()).limit(1))


@handles("qualification.extract", "qualification")
def extract(ctx: AgentContext) -> dict:
    app = ctx.application()
    if app is None or app.stage != "screening":
        return {"skipped": "application not in screening"}
    req = ctx.session.get(Requisition, app.requisition_id)
    cand = ctx.candidate(app.candidate_id)

    # Gates, in order. None of these can be waived by the agent.
    if not req.criteria_approved_at:
        raise NotAuthorized("qualification.extract_evidence", "criteria are not approved")
    if app.review_mode != "ai_assisted":
        return {"skipped": "candidate chose the alternative process (human-only review)"}
    if not compliance.has_consent(ctx.session, cand.id, "processing"):
        raise NotAuthorized("qualification.extract_evidence", "no processing consent")
    if compliance.notice_required(req.jurisdictions or []):
        if app.notice_sent_at is None:
            raise Reschedule(300, "waiting for the AI-use notice to be sent")
        if app.ai_review_allowed_from and date.today() < app.ai_review_allowed_from:
            days = (app.ai_review_allowed_from - date.today()).days
            raise Reschedule(min(days, 1) * 86400, f"notice period runs until {app.ai_review_allowed_from}")

    doc = _latest_resume(ctx, cand.id)
    if doc is None:
        ctx.create_task("resume_needed", f"No readable résumé for {cand.full_name}", application_id=app.id)
        return {"skipped": "no résumé"}
    existing = ctx.session.scalar(select(EvidenceReport).where(EvidenceReport.application_id == app.id,
                                                               EvidenceReport.criteria_version == req.criteria_version))
    if existing:
        return {"report_id": existing.id}

    text = ctx.store.get(doc.text_key).decode("utf-8", "replace")
    redacted = redact_text(text, names=[cand.first_name, cand.last_name])
    result = ctx.llm.extract_evidence(req.criteria, redacted)
    report = EvidenceReport(tenant_id=ctx.tenant_id, application_id=app.id, criteria_version=req.criteria_version,
                            items=[{"criterion_id": i.criterion_id, "status": i.status, "quotes": i.quotes,
                                    "document_id": doc.id} for i in result.items],
                            interview_topics=result.interview_topics, model=ctx.llm.name,
                            dropped_unverifiable_quotes=result.dropped_quotes)
    ctx.session.add(report)
    app.ai_involved = True
    ctx.session.flush()
    ctx.create_task("evidence_review", f"Review evidence for {cand.full_name} ({req.title})", application_id=app.id,
                    assignee=req.owner, detail={"report_id": report.id})
    ctx.audit("evidence.extracted", "evidence_report", report.id, items=len(report.items),
              dropped_quotes=result.dropped_quotes)
    return {"report_id": report.id}
