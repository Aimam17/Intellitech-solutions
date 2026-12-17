"""Bot 4: spreadsheet & accounting. Stages transactions, proposes categories, reconciles bank activity to
receipts, and proposes postings. Every figure is computed with Decimal; nothing reaches the system of
record without an accountant's approval."""

from __future__ import annotations

import csv
import hashlib
import io
import re
from collections import defaultdict
from datetime import date
from decimal import Decimal

from sqlalchemy import select

from intellitech import queue as q
from intellitech.bots.base import BotContext, handles
from intellitech.integrations.accounting import ExpenseEntry
from intellitech.models import Document, StagedTransaction
from intellitech.money import CENT, fmt, parse_amount

BOT = "accounting"
MATCH_WINDOW_DAYS = 5


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def fingerprint(*parts) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()


def _tokens(text: str) -> set[str]:
    return {t for t in _norm(text).split() if len(t) > 2 and not t.isdigit()}


@handles("accounting.stage_document", BOT)
def stage_document(ctx: BotContext) -> dict:
    ctx.decide("accounting.stage")
    doc = ctx.session.get(Document, ctx.payload["document_id"])
    if doc is None or doc.tenant_id != ctx.tenant_id:
        raise q.PermanentError("document not found")
    fields = doc.extracted or {}
    created, duplicates = [], 0

    def add(source, txn_date, vendor, description, amount, fp):
        nonlocal duplicates
        exists = ctx.session.scalar(select(StagedTransaction).where(
            StagedTransaction.tenant_id == ctx.tenant_id, StagedTransaction.fingerprint == fp))
        if exists:
            duplicates += 1
            return
        t = StagedTransaction(tenant_id=ctx.tenant_id, client_id=doc.client_id, source=source, txn_date=txn_date,
                              vendor=vendor[:200], description=(description or "")[:500], amount=amount,
                              document_id=doc.id, fingerprint=fp)
        ctx.session.add(t)
        created.append(t)

    if doc.doc_type in ("invoice", "receipt"):
        amount = parse_amount(fields.get("total"))
        txn_date = date.fromisoformat(fields["date"])
        vendor = fields.get("vendor") or "Unknown vendor"
        ref = fields.get("invoice_number") or ""
        add(doc.doc_type, txn_date, vendor, ref, amount,
            fingerprint(doc.client_id, doc.doc_type, _norm(vendor), ref, txn_date, amount))
    elif doc.doc_type == "bank_statement":
        for row in fields.get("bank_rows", []):
            if "error" in row:
                continue
            amount = parse_amount(row["amount"])
            add("bank", date.fromisoformat(row["date"]), row["description"], row["description"], amount,
                fingerprint(doc.client_id, "bank", doc.sha256, row["row"]))
    ctx.session.flush()

    needs_review = 0
    for t in created:
        if t.source == "bank" and t.amount > 0:
            t.category, t.category_confidence, t.status = "Income/Transfer", 1.0, "proposed"
            continue
        category, confidence = ctx.llm.categorize_expense(t.vendor, t.description)
        t.category_confidence = confidence
        decision = ctx.decide("transaction.categorize", confidence=confidence)
        if decision.bot_may_execute:
            t.category, t.status = category, "proposed"
        else:
            t.status = "needs_category"
            needs_review += 1
            ctx.request_approval(
                "transaction.categorize_uncertain",
                f"Confirm category for {t.vendor} {fmt(abs(t.amount))} on {t.txn_date}: suggested {category} "
                f"({confidence:.0%} confidence)",
                payload={"transaction_id": t.id, "suggested_category": category},
                on_approve={"type": "accounting.apply_category", "bot": BOT,
                            "payload": {"transaction_id": t.id, "category": category}},
                key=f"category:{t.id}",
            )

    ctx.enqueue("accounting.reconcile", BOT, {"client_id": doc.client_id},
                key=f"reconcile:{ctx.job.correlation_id}:{doc.client_id}", client_id=doc.client_id, delay_seconds=0,
                priority=6)
    ctx.audit("accounting.staged", "document", doc.id, created=len(created), duplicates=duplicates,
              needs_review=needs_review)
    return {"created": len(created), "duplicates": duplicates, "needs_category_review": needs_review}


@handles("accounting.apply_category", BOT)
def apply_category(ctx: BotContext) -> dict:
    ctx.require_authorization("transaction.categorize_uncertain")
    t = ctx.session.get(StagedTransaction, ctx.payload["transaction_id"])
    if t is None or t.tenant_id != ctx.tenant_id:
        raise q.PermanentError("transaction not found")
    t.category = ctx.payload["category"]
    t.category_confidence = 1.0
    t.status = "proposed"
    ctx.audit("accounting.category_applied", "transaction", t.id, category=t.category)
    return {"transaction_id": t.id, "category": t.category}


@handles("accounting.reconcile", BOT)
def reconcile(ctx: BotContext) -> dict:
    """Match bank debits to receipts/invoices: same amount, within the date window, best vendor overlap."""
    # Let sibling staging jobs in this request finish first so the match sees every document.
    from intellitech.models import Job, JobStatus

    pending_stage = ctx.session.scalars(select(Job).where(
        Job.tenant_id == ctx.tenant_id, Job.correlation_id == ctx.job.correlation_id,
        Job.type.in_(["document.process", "accounting.stage_document"]),
        Job.status.not_in([JobStatus.succeeded, JobStatus.dead, JobStatus.cancelled]))).all()
    if pending_stage:
        raise q.Reschedule(2, "waiting for staging to finish")

    client_id = ctx.payload["client_id"]
    txns = list(ctx.session.scalars(select(StagedTransaction).where(
        StagedTransaction.tenant_id == ctx.tenant_id, StagedTransaction.client_id == client_id,
        StagedTransaction.matched_transaction_id.is_(None))))
    bank = [t for t in txns if t.source == "bank" and t.amount < 0]
    support = [t for t in txns if t.source in ("receipt", "invoice")]

    matched = 0
    for b in sorted(bank, key=lambda t: t.txn_date):
        candidates = [s for s in support if s.matched_transaction_id is None and s.amount == abs(b.amount)
                      and abs((s.txn_date - b.txn_date).days) <= MATCH_WINDOW_DAYS]
        if not candidates:
            continue
        best = max(candidates, key=lambda s: (len(_tokens(s.vendor) & _tokens(b.vendor)),
                                              -abs((s.txn_date - b.txn_date).days)))
        b.matched_transaction_id, best.matched_transaction_id = best.id, b.id
        if best.category and b.status == "needs_category":
            pass  # leave to the accountant's pending review
        elif best.category and not b.category:
            b.category = best.category
        matched += 1

    unmatched_bank = [t for t in bank if t.matched_transaction_id is None]
    unmatched_support = [t for t in support if t.matched_transaction_id is None]
    if unmatched_bank:
        ctx.create_task("bookkeeping_exception", f"{len(unmatched_bank)} bank transaction(s) without receipts",
                        client_id=client_id, detail={"transactions": [
                            {"id": t.id, "date": t.txn_date.isoformat(), "vendor": t.vendor, "amount": str(t.amount)}
                            for t in unmatched_bank]})

    # Propose posting: bank debits are the expenses; unmatched receipts/invoices are proposed on their own.
    ready = [t for t in bank + unmatched_support if t.status == "proposed" and t.category]
    if ready:
        total = sum((abs(t.amount) for t in ready), Decimal(0)).quantize(CENT)
        ctx.request_approval(
            "accounting.post",
            f"Record {len(ready)} categorized expense(s) totalling {fmt(total)} in the accounting system",
            payload={"transaction_ids": [t.id for t in ready], "total": str(total),
                     "lines": [{"date": t.txn_date.isoformat(), "vendor": t.vendor, "category": t.category,
                                "amount": str(abs(t.amount))} for t in ready]},
            on_approve={"type": "accounting.post_batch", "bot": BOT,
                        "payload": {"transaction_ids": [t.id for t in ready]}},
            key=f"post:{ctx.job.correlation_id}:{client_id}",
        )
    ctx.audit("accounting.reconciled", "client", client_id, matched=matched, unmatched_bank=len(unmatched_bank),
              unmatched_support=len(unmatched_support), proposed=len(ready))
    return {"matched": matched, "unmatched_bank": len(unmatched_bank), "unmatched_support": len(unmatched_support),
            "proposed_for_posting": len(ready)}


@handles("accounting.post_batch", BOT)
def post_batch(ctx: BotContext) -> dict:
    ctx.require_authorization("accounting.post")
    posted, staged_only = 0, 0
    for tid in ctx.payload["transaction_ids"]:
        t = ctx.session.get(StagedTransaction, tid)
        if t is None or t.tenant_id != ctx.tenant_id or t.status in ("posted", "approved"):
            continue  # idempotent replay
        external = ctx.ledger.post_expense(ExpenseEntry(t.txn_date, t.vendor, abs(t.amount), t.category,
                                                        t.description, reference=t.id))
        if external:
            t.external_id, t.status = external, "posted"
            posted += 1
        else:
            t.status = "approved"  # staging-only ledger: the accountant posts from the export
            staged_only += 1
    ctx.audit("accounting.posted", ledger=ctx.ledger.name, posted=posted, approved_for_manual_posting=staged_only,
              approval_id=ctx.payload.get("approval_id"))
    return {"posted": posted, "approved_for_manual_posting": staged_only, "ledger": ctx.ledger.name}


def expense_summary(session, tenant_id: str, client_id: str, period: str | None = None) -> dict:
    """Draft expense report by category (report.financial is draft-only by policy)."""
    stmt = select(StagedTransaction).where(StagedTransaction.tenant_id == tenant_id,
                                           StagedTransaction.client_id == client_id,
                                           StagedTransaction.status.in_(["proposed", "approved", "posted"]))
    rows = list(session.scalars(stmt))
    if period:
        rows = [r for r in rows if r.txn_date.strftime("%Y-%m") == period]
    # Avoid double counting: a receipt matched to a bank line is the same expense.
    expenses = [r for r in rows if (r.source == "bank" and r.amount < 0)
                or (r.source != "bank" and r.matched_transaction_id is None)]
    by_cat: dict[str, Decimal] = defaultdict(lambda: Decimal(0))
    for r in expenses:
        by_cat[r.category or "Uncategorized"] += abs(r.amount)
    total = sum(by_cat.values(), Decimal(0)).quantize(CENT)
    return {
        "status": "draft",
        "period": period,
        "categories": [{"category": k, "amount": str(v.quantize(CENT))} for k, v in sorted(by_cat.items())],
        "total": str(total),
        "transaction_count": len(expenses),
    }


def expense_summary_csv(summary: dict) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Category", "Amount"])
    for row in summary["categories"]:
        w.writerow([row["category"], row["amount"]])
    w.writerow(["Total", summary["total"]])
    return buf.getvalue()
