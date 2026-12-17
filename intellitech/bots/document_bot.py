"""Bot 3: document processing. Intake checks, dedupe, classification, extraction, validation, secure filing."""

from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime

from sqlalchemy import select

from intellitech import queue as q
from intellitech.bots.base import BotContext, handles
from intellitech.integrations.llm import amounts_consistent
from intellitech.models import Document
from intellitech.money import parse_amount
from intellitech.storage import IntakeRejected, extract_text, safe_name, sha256, validate_upload

BOT = "document"
NEEDS_TOTAL = {"invoice", "receipt"}

_DATE_FORMATS = ["%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%Y/%m/%d"]


def parse_date(value) -> date | None:
    if not value:
        return None
    if isinstance(value, date):
        return value
    text = re.sub(r"\s+", " ", str(value).strip().rstrip("."))
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def parse_bank_csv(text: str) -> list[dict]:
    """Parse a bank statement CSV with date/description/amount (or debit/credit) columns."""
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        return []
    cols = {c.lower().strip(): c for c in reader.fieldnames}

    def col(*names):
        return next((cols[n] for n in names if n in cols), None)

    c_date = col("date", "posted date", "transaction date", "posting date")
    c_desc = col("description", "payee", "memo", "details", "name")
    c_amt, c_debit, c_credit = col("amount"), col("debit", "withdrawal"), col("credit", "deposit")
    if not c_date or not c_desc or not (c_amt or c_debit):
        raise ValueError("bank statement CSV needs date, description and amount (or debit/credit) columns")
    rows = []
    for i, row in enumerate(reader):
        d = parse_date(row.get(c_date))
        if c_amt:
            amt = parse_amount(row.get(c_amt))
        else:
            debit = parse_amount(row.get(c_debit)) if c_debit else None
            credit = parse_amount(row.get(c_credit)) if c_credit else None
            amt = -abs(debit) if debit else (abs(credit) if credit else None)
        if d is None or amt is None:
            rows.append({"row": i + 2, "error": "unparseable row"})
            continue
        rows.append({"row": i + 2, "date": d.isoformat(), "description": (row.get(c_desc) or "").strip(),
                     "amount": str(amt)})
    return rows


@handles("document.process", BOT)
def process(ctx: BotContext) -> dict:
    p = ctx.payload
    client = ctx.client(ctx.job.client_id)
    ctx.decide("document.file")
    if client is None or not client.verified:
        raise q.PermanentError("documents are filed only for verified clients")

    if "email_id" in p:
        from intellitech.models import EmailMessage

        email = ctx.session.get(EmailMessage, p["email_id"])
        msg = ctx.mail.get(email.provider_message_id)
        att = msg.attachments[p["attachment_index"]]
        filename, mime, data, source_email = att.filename, att.mime_type, att.data, email.id
    else:  # uploaded through the portal API
        filename, mime, source_email = p["filename"], p.get("mime_type", ""), None
        data = ctx.store.get(p["incoming_key"])

    try:
        ext = validate_upload(filename, mime, data)
    except IntakeRejected as e:
        ctx.audit("document.rejected", reason=str(e), filename=filename)
        ctx.create_task("document_rejected", f"Rejected {filename} from {client.name}: {e}",
                        assignee=client.assigned_accountant)
        return {"rejected": True, "reason": str(e), "filename": filename}

    digest = sha256(data)
    dup = ctx.session.scalar(select(Document).where(Document.tenant_id == ctx.tenant_id, Document.sha256 == digest))
    if dup:
        ctx.audit("document.duplicate", "document", dup.id, filename=filename)
        return {"duplicate": True, "document_id": dup.id, "filename": filename}

    ctx.decide("document.extract")
    text = extract_text(ext, data)
    errors: list[str] = []
    if text is None:
        fields = {"doc_type": "other", "confidence": 0.0}
        errors.append("needs OCR: no text layer (route to Textract/Tesseract)")
    else:
        fields = ctx.llm.extract_document(text, filename)

    doc_type = fields.get("doc_type") or "other"
    doc_date = parse_date(fields.get("date"))
    bank_rows: list[dict] = []
    if doc_type == "bank_statement" and ext == ".csv":
        try:
            bank_rows = parse_bank_csv(text or "")
        except ValueError as e:
            errors.append(str(e))
        bad = [r for r in bank_rows if "error" in r]
        if bad:
            errors.append(f"{len(bad)} statement row(s) could not be read: rows {[r['row'] for r in bad][:10]}")
        dates = [date.fromisoformat(r["date"]) for r in bank_rows if "date" in r]
        doc_date = doc_date or (max(dates) if dates else None)

    if doc_type in NEEDS_TOTAL:
        total = parse_amount(fields.get("total"))
        if total is None:
            errors.append("total not found")
        ok, err = amounts_consistent(fields.get("subtotal"), fields.get("tax"), fields.get("total"))
        if not ok and err:
            errors.append(err)
        if not fields.get("vendor"):
            errors.append("vendor not found")
        if doc_date is None:
            errors.append("date not found")
        fields["total"] = str(total) if total is not None else None
        for k in ("subtotal", "tax"):
            v = parse_amount(fields.get(k))
            fields[k] = str(v) if v is not None else None
    if doc_date:
        fields["date"] = doc_date.isoformat()

    period = fields.get("period") or (doc_date.strftime("%Y-%m") if doc_date else "unknown")
    key = f"{ctx.tenant_id}/{client.id}/{period}/{doc_type}/{digest[:12]}_{safe_name(filename)}"
    ctx.store.put(key, data)
    doc = Document(
        tenant_id=ctx.tenant_id, client_id=client.id, filename=filename, sha256=digest, mime_type=mime or "",
        size_bytes=len(data), doc_type=doc_type, period=period if period != "unknown" else None, storage_path=key,
        extracted={**fields, "bank_rows": bank_rows} if bank_rows else fields,
        validation_errors=errors, status="needs_review" if errors else "extracted", source_email_id=source_email,
    )
    ctx.session.add(doc)
    ctx.session.flush()
    ctx.audit("document.filed", "document", doc.id, doc_type=doc_type, period=period, errors=len(errors))

    if errors:
        ctx.create_task("document_review", f"Review {filename} for {client.name}", assignee=client.assigned_accountant,
                        detail={"document_id": doc.id, "errors": errors})
    elif doc_type in NEEDS_TOTAL or doc_type == "bank_statement":
        ctx.enqueue("accounting.stage_document", "accounting", {"document_id": doc.id},
                    key=f"stage:{doc.id}", client_id=client.id)
    return {"document_id": doc.id, "doc_type": doc_type, "errors": errors, "filename": filename}
