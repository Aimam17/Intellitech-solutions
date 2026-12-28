"""Document processing agent (section 03, steps 1-3): uploads become per-student submissions with extracted answers.

* Answer sheets: corner markers align the page, the signed code names the assignment, student and page, bubbles are
  read by fill ratio and each answer box is cropped and sent to OCR (only the crop, never the whole sheet).
* Free-form pages (a photo uploaded for a known student): read by the multimodal provider, question by question.
* Anything that cannot be matched or read goes to the teacher (``needs_match`` / ``unreadable``), never guessed.
* Students under 13 without the school's authorization or a parent's consent: the work is held, not processed.
"""

from __future__ import annotations

import cv2
from sqlalchemy import select

from eduflow import plans
from eduflow import queue as q
from eduflow.agents.base import AgentContext, handles
from eduflow.models import Assignment, CurriculumDocument, PageUsage, Question, Student, StudentAnswer, Submission, utcnow
from eduflow.services import answersheet, curriculum, privacy
from eduflow.storage import extract_text


def _layout(ctx: AgentContext, assignment_id: str):
    a = ctx.owned(Assignment, assignment_id)
    if a is None:
        return None
    qs = list(ctx.session.scalars(select(Question).where(Question.assignment_id == a.id)))
    return answersheet.layout(qs)


def _submission(ctx: AgentContext, assignment: Assignment, student_id: str | None, batch_id: str, source: str) -> Submission:
    if student_id:
        sub = ctx.session.scalar(select(Submission).where(Submission.assignment_id == assignment.id, Submission.student_id == student_id,
                                                          Submission.status.not_in(["released"])).order_by(Submission.created_at.desc()))
        if sub is not None and sub.status not in ("approved",):
            sub.status = "processing"  # more pages for the same student: grade again
            return sub
    sub = Submission(tenant_id=ctx.tenant_id, assignment_id=assignment.id, student_id=student_id, batch_id=batch_id, source=source,
                     status="processing", late=bool(assignment.due_at and utcnow() > assignment.due_at))
    ctx.session.add(sub)
    ctx.session.flush()
    return sub


def _answer(ctx: AgentContext, sub: Submission, question_id: str) -> StudentAnswer:
    a = ctx.session.scalar(select(StudentAnswer).where(StudentAnswer.submission_id == sub.id, StudentAnswer.question_id == question_id))
    if a is None:
        a = StudentAnswer(tenant_id=ctx.tenant_id, submission_id=sub.id, question_id=question_id)
        ctx.session.add(a)
    return a


def _png(img) -> bytes:
    return cv2.imencode(".png", img)[1].tobytes()


def _meter(ctx: AgentContext, sub: Submission, pages: int) -> None:
    period = utcnow().strftime("%Y-%m")
    row = ctx.session.scalar(select(PageUsage).where(PageUsage.tenant_id == ctx.tenant_id, PageUsage.submission_id == sub.id))
    if row is None:
        ctx.session.add(PageUsage(tenant_id=ctx.tenant_id, submission_id=sub.id, period=period, pages=pages))
    else:
        row.pages = pages


def _allowed(ctx: AgentContext, sub: Submission) -> bool:
    if not sub.student_id:
        return True
    ok, why = privacy.processing_allowed(ctx.session, ctx.session.get(Student, sub.student_id))
    if not ok:
        sub.status, sub.extraction = "held", {**(sub.extraction or {}), "held": why}
        ctx.notify("consent_needed", "teacher", f"Work held: {why}", key=f"held:{sub.id}", student_id=sub.student_id,
                   classroom_id=ctx.session.get(Assignment, sub.assignment_id).classroom_id)
    return ok


@handles("submission.process", "document_processing")
def process(ctx: AgentContext) -> dict:
    p = ctx.payload
    data = ctx.store.get(p["document_key"])
    status = ctx.store.malware_status(p["document_key"])
    if status is None:
        raise q.Reschedule(30, "malware scan pending")
    if status != "NO_THREATS_FOUND":
        raise q.PermanentError(f"upload rejected by the malware scan ({status})")
    pages = answersheet.pages_from_upload(p.get("ext", ".pdf"), data)
    ctx.decide("submission.extract")
    plans.check_pages(ctx.session, ctx.tenant, len(pages))
    assignment = ctx.owned(Assignment, p.get("assignment_id")) if p.get("assignment_id") else None
    touched: dict[str, Submission] = {}
    unmatched = 0
    for i, gray in enumerate(pages):
        read = answersheet.read_sheet(gray, ctx.settings.portal_secret, lookup=lambda aid: _layout(ctx, aid),
                                      fill_threshold=ctx.settings.omr_fill_threshold, margin=ctx.settings.omr_ambiguity_margin)
        if read.ok:
            a = ctx.owned(Assignment, read.assignment_id)
            student = ctx.owned(Student, read.student_id)
            if a is None or student is None or (assignment is not None and a.id != assignment.id):
                unmatched += 1
                continue
            sub = touched.get(student.id) or _submission(ctx, a, student.id, p["batch_id"], "answer_sheet")
            sub.match_method = "qr"
            touched[student.id] = sub
            key = f"{ctx.tenant_id}/submissions/{sub.id}/page{read.page}.png"
            ctx.store.put(key, _png(read.canonical))
            sub.page_keys = sorted(set(sub.page_keys or []) | {key})
            if not _allowed(ctx, sub):
                continue
            for m in read.marks:
                ans = _answer(ctx, sub, m.question_id)
                if m.kind == "box":
                    crop_key = f"{ctx.tenant_id}/submissions/{sub.id}/q{m.number}.png"
                    ctx.store.put(crop_key, m.crop)
                    ans.crop_key = crop_key
                    q_ = ctx.session.get(Question, m.question_id)
                    if not m.has_ink:
                        ans.response = ans.extracted_response = ""
                        ans.extraction_confidence = 0.99
                    else:
                        r = ctx.ocr.read_box(m.crop, {"number": m.number, "kind": q_.kind, "has_ink": True})
                        ans.response = ans.extracted_response = r.text
                        ans.extraction_confidence = r.confidence
                else:
                    ans.response = ans.extracted_response = m.value or ""
                    ans.extraction_confidence = m.confidence
                    if m.reason:
                        ans.review_reasons = sorted(set(ans.review_reasons or []) | {f"answer sheet: {m.reason}"})
                        ans.needs_review = True
            continue
        # Not an answer sheet: a photo or scan of free-form work
        student = ctx.owned(Student, p.get("student_id")) if p.get("student_id") else None
        if assignment is None or student is None:
            unmatched += 1
            if assignment is not None:
                sub = _submission(ctx, assignment, None, p["batch_id"], p.get("source", "scan"))
                key = f"{ctx.tenant_id}/submissions/{sub.id}/page{i}.png"
                ctx.store.put(key, _png(gray))
                sub.page_keys, sub.status = [key], "needs_match"
                sub.extraction = {"problem": read.problem}
            continue
        sub = touched.get(student.id) or _submission(ctx, assignment, student.id, p["batch_id"], p.get("source", "photo"))
        sub.match_method = sub.match_method or "portal"
        touched[student.id] = sub
        key = f"{ctx.tenant_id}/submissions/{sub.id}/page{i}.png"
        ctx.store.put(key, _png(gray))
        sub.page_keys = sorted(set(sub.page_keys or []) | {key})
        if not _allowed(ctx, sub):
            continue
        if not ctx.ocr.reads_freeform:
            sub.status = "unreadable"
            sub.extraction = {"problem": "free-form pages need the multimodal reader; print answer sheets instead"}
            continue
        questions = list(ctx.session.scalars(select(Question).where(Question.assignment_id == assignment.id)))
        readings = ctx.ocr.read_freeform(_png(gray), [{"number": x.number, "prompt": x.prompt} for x in questions])
        for x in questions:
            if x.number in readings:
                ans = _answer(ctx, sub, x.id)
                ans.response = ans.extracted_response = readings[x.number].text
                ans.extraction_confidence = readings[x.number].confidence
                ans.review_reasons = sorted(set(ans.review_reasons or []) | {"free-form page: check the reading"})
                ans.needs_review = True
    for sub in touched.values():
        sub.pages = len(sub.page_keys or [])
        _meter(ctx, sub, sub.pages)
        if sub.status == "processing":
            sub.status = "received"
            sub.extraction = {"method": "answer_sheet" if sub.match_method == "qr" else "freeform", "ocr": ctx.ocr.name}
            ctx.enqueue("submission.grade", "grading", {"submission_id": sub.id}, key=f"grade:{sub.id}:{len(sub.page_keys)}",
                        student_id=sub.student_id)
    if unmatched and assignment is not None:
        ctx.notify("needs_match", "teacher", f"{unmatched} page(s) need you to choose the student",
                   key=f"match:{p['batch_id']}", classroom_id=assignment.classroom_id)
    ctx.audit("submission.processed", "batch", p["batch_id"], pages=len(pages), students=len(touched), unmatched=unmatched)
    return {"pages": len(pages), "submissions": len(touched), "unmatched": unmatched}


@handles("curriculum.ingest", "document_processing")
def ingest_curriculum(ctx: AgentContext) -> dict:
    doc = ctx.owned(CurriculumDocument, ctx.payload["document_id"])
    if doc is None:
        raise q.PermanentError("document not found")
    ctx.decide("curriculum.ingest")
    raw = ctx.store.get(doc.storage_key)
    text = extract_text(ctx.payload.get("ext", "txt"), raw) or ""
    if not text.strip():
        doc.status = "rejected"
        return {"chunks": 0, "reason": "no text"}
    n = curriculum.ingest(ctx.session, doc, text, ctx.embeddings)
    ctx.audit("curriculum.ingested", "curriculum_document", doc.id, chunks=n)
    return {"chunks": n}
