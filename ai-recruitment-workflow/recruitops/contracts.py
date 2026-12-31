"""Contract recruiting and the cash reserve (build plan phase 4; Growth and Scale packages).

The contracts and finance agent records and calculates. It never sends money, approves hours or changes a rate:

* the client's approver approves each week's hours (employer portal);
* the owner starts an engagement, enters cleared cash and records any decision on a reserve shortfall;
* an owner or lead records invoices and supplier bills as paid.

Amounts are whole cents with a currency code; hours are hundredths of an hour. Invoice and bill amounts round half
up to the cent: ``hours_x100 * rate_cents / 100``.

The reserve rule (business plan): after each planned payment, cleared cash must still cover the next month's
supplier and payroll obligations. Unpaid client invoices are not cash; wages a client pays directly are left out.
A projected shortfall blocks a new contract start and a profit distribution until the owner records a decision.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from recruitops import audit, plans
from recruitops import queue as q
from recruitops.auth import PortalSubject, Principal, employer_portal, member
from recruitops.config import get_settings
from recruitops.db import get_session
from recruitops.models import (
    Candidate,
    CashBalance,
    ClientInvoice,
    Employer,
    EmployerContact,
    Engagement,
    Supplier,
    SupplierBill,
    Tenant,
    Timesheet,
    utcnow,
)
from recruitops.saas import EMAIL, require_test_data

staff = APIRouter(prefix="/tenants/{tenant_id}", tags=["contracts"])
portal = APIRouter(prefix="/portal/api/employer", tags=["portal"])
VIEWER, RECRUITER, LEAD, OWNER = member("viewer"), member("recruiter"), member("lead"), member("owner")
CENT = Decimal("0.01")


def cents(amount: Decimal) -> int:
    return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def usd(c: int | None) -> str | None:
    return None if c is None else f"{Decimal(c) / 100:.2f}"


def line_amount(hours_x100: int, rate_cents: int) -> int:
    return int((Decimal(hours_x100) * rate_cents / 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _tenant(s: Session, tenant_id: str) -> Tenant:
    t = s.get(Tenant, tenant_id)
    if t is None:
        raise HTTPException(404, "agency not found")
    if not plans.has_feature(t.plan, "contracts"):
        raise HTTPException(402, f"contract recruiting is not in the {plans.package(t.plan)['title']} package; "
                                 "it is included from Growth")
    plans.require_active(t)
    return t


def _owned(s: Session, model, rid: str, tenant_id: str, what: str):
    row = s.get(model, rid)
    if row is None or row.tenant_id != tenant_id:
        raise HTTPException(404, f"{what} not found")
    return row


# ============================================================================================ suppliers
@staff.post("/suppliers", status_code=201)
async def create_supplier(tenant_id: str, company: str = Form(min_length=2, max_length=200),
                          contact_name: str = Form(min_length=1, max_length=120), contact_email: str = Form(max_length=254),
                          payment_terms_days: int = Form(default=15, ge=0, le=90),
                          insurance_expires_on: date | None = Form(default=None),
                          w9: UploadFile | None = File(default=None), insurance: UploadFile | None = File(default=None),
                          p: Principal = Depends(LEAD), s: Session = Depends(get_session)) -> dict:
    """Contractor and supplier onboarding: company, contact, tax form (W-9) and insurance certificate."""
    import re

    t = _tenant(s, tenant_id)
    if not re.match(EMAIL, contact_email.strip()):
        raise HTTPException(422, [{"loc": ["body", "contact_email"], "msg": "enter a valid email address"}])
    require_test_data(t, contact_email)
    sup = Supplier(tenant_id=tenant_id, company=company.strip(), contact_name=contact_name.strip(),
                   contact_email=contact_email.strip().lower(), payment_terms_days=payment_terms_days,
                   insurance_expires_on=insurance_expires_on, documents={})
    s.add(sup)
    s.flush()
    docs = {}
    for kind, f in (("w9", w9), ("insurance", insurance)):
        if f is not None and f.filename:
            docs[kind] = await _store(s, tenant_id, sup.id, kind, f)
    sup.documents = docs
    audit.record(s, tenant_id, p.actor, "supplier.created", "supplier", sup.id, documents=sorted(docs))
    return supplier_dict(sup)


async def _store(s: Session, tenant_id: str, supplier_id: str, kind: str, f: UploadFile) -> dict:
    from recruitops import providers
    from recruitops.storage import IntakeRejected, ScannerUnavailable, safe_name, sha256, validate_upload

    data = await f.read(5 * 1024 * 1024 + 1)
    if len(data) > 5 * 1024 * 1024:
        raise HTTPException(413, f"{kind}: files can be at most 5 MB")
    try:
        ext = validate_upload(f.filename or "file", f.content_type or "", data)
    except IntakeRejected as e:
        raise HTTPException(422, [{"loc": ["body", kind], "msg": str(e)}]) from e
    except ScannerUnavailable as e:
        raise HTTPException(503, "malware scanning is temporarily unavailable; the file was not accepted") from e
    if ext not in (".pdf", ".png", ".jpg", ".jpeg"):
        raise HTTPException(422, [{"loc": ["body", kind], "msg": "use a PDF or an image"}])
    digest = sha256(data)
    key = f"{tenant_id}/suppliers/{supplier_id}/{kind}-{digest[:16]}{ext}"
    providers.store_for(get_settings()).put(key, data)
    clean = get_settings().malware_scanner != "guardduty"
    return {"filename": safe_name(f.filename or kind + ext), "storage_key": key, "sha256": digest,
            "scan_status": "clean" if clean else "pending", "uploaded_at": utcnow().isoformat()}


def supplier_ready(sup: Supplier, on: date | None = None) -> list[str]:
    on = on or date.today()
    missing = [f"{k} on file" for k in ("w9", "insurance") if (sup.documents or {}).get(k, {}).get("scan_status") != "clean"]
    if sup.insurance_expires_on is None or sup.insurance_expires_on < on:
        missing.append("insurance valid from the start date")
    return missing


def supplier_dict(sup: Supplier) -> dict:
    return {"id": sup.id, "company": sup.company, "contact_name": sup.contact_name, "contact_email": sup.contact_email,
            "payment_terms_days": sup.payment_terms_days,
            "insurance_expires_on": sup.insurance_expires_on.isoformat() if sup.insurance_expires_on else None,
            "documents": {k: {"filename": v["filename"], "scan_status": v["scan_status"]} for k, v in (sup.documents or {}).items()},
            "missing": supplier_ready(sup)}


@staff.get("/suppliers")
def list_suppliers(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    _tenant(s, tenant_id)
    return [supplier_dict(x) for x in s.scalars(select(Supplier).where(Supplier.tenant_id == tenant_id))]


# ============================================================================================ engagements
class EngagementIn(BaseModel):
    employer_id: str = Field(min_length=8, max_length=32)
    candidate_id: str = Field(min_length=8, max_length=32)
    supplier_id: str | None = Field(default=None, max_length=32)
    requisition_id: str | None = Field(default=None, max_length=32)
    bill_rate: Decimal = Field(gt=0, le=2000)
    pay_rate: Decimal = Field(gt=0, le=2000)
    expected_hours_month: int = Field(default=160, ge=1, le=300)
    start_date: date
    end_date: date | None = None
    client_terms_days: int = Field(default=30, ge=0, le=120)
    client_pays_wages: bool = False
    approver_contact_id: str = Field(min_length=8, max_length=32)


@staff.post("/engagements", status_code=201)
def create_engagement(tenant_id: str, body: EngagementIn, p: Principal = Depends(LEAD), s: Session = Depends(get_session)) -> dict:
    _tenant(s, tenant_id)
    _owned(s, Employer, body.employer_id, tenant_id, "employer")
    _owned(s, Candidate, body.candidate_id, tenant_id, "candidate")
    contact = _owned(s, EmployerContact, body.approver_contact_id, tenant_id, "timesheet approver")
    if contact.employer_id != body.employer_id:
        raise HTTPException(422, [{"loc": ["body", "approver_contact_id"], "msg": "the approver must work for the client"}])
    if body.supplier_id:
        _owned(s, Supplier, body.supplier_id, tenant_id, "supplier")
    if body.pay_rate >= body.bill_rate:
        raise HTTPException(422, [{"loc": ["body", "pay_rate"], "msg": "the pay rate must be below the bill rate"}])
    if body.end_date and body.end_date < body.start_date:
        raise HTTPException(422, [{"loc": ["body", "end_date"], "msg": "the end date is before the start date"}])
    e = Engagement(tenant_id=tenant_id, employer_id=body.employer_id, candidate_id=body.candidate_id,
                   supplier_id=body.supplier_id, requisition_id=body.requisition_id,
                   bill_rate_cents=cents(body.bill_rate), pay_rate_cents=cents(body.pay_rate),
                   expected_hours_month=body.expected_hours_month, start_date=body.start_date, end_date=body.end_date,
                   client_terms_days=body.client_terms_days, client_pays_wages=body.client_pays_wages,
                   approver_contact_id=contact.id, status="draft", reserve_decision={})
    s.add(e)
    s.flush()
    audit.record(s, tenant_id, p.actor, "engagement.created", "engagement", e.id)
    return engagement_dict(e)


def engagement_dict(e: Engagement) -> dict:
    return {"id": e.id, "employer_id": e.employer_id, "candidate_id": e.candidate_id, "supplier_id": e.supplier_id,
            "currency": e.currency, "bill_rate": usd(e.bill_rate_cents), "pay_rate": usd(e.pay_rate_cents),
            "spread_per_hour": usd(e.bill_rate_cents - e.pay_rate_cents), "expected_hours_month": e.expected_hours_month,
            "start_date": e.start_date.isoformat(), "end_date": e.end_date.isoformat() if e.end_date else None,
            "status": e.status, "client_pays_wages": e.client_pays_wages, "reserve_decision": e.reserve_decision or None}


@staff.get("/engagements")
def list_engagements(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    _tenant(s, tenant_id)
    return [engagement_dict(e) for e in s.scalars(select(Engagement).where(Engagement.tenant_id == tenant_id)
                                                  .order_by(Engagement.created_at))]


class StartIn(BaseModel):
    shortfall_decision: str | None = Field(default=None, min_length=10, max_length=1000)


@staff.post("/engagements/{engagement_id}/start")
def start_engagement(tenant_id: str, engagement_id: str, body: StartIn, p: Principal = Depends(OWNER),
                     s: Session = Depends(get_session)) -> dict:
    """The owner starts a contract. A supplier must have its tax form and valid insurance on file; a projected
    reserve shortfall blocks the start until the owner records a decision."""
    _tenant(s, tenant_id)
    e = _owned(s, Engagement, engagement_id, tenant_id, "engagement")
    if e.status != "draft":
        raise HTTPException(409, f"the engagement is {e.status}")
    if e.supplier_id:
        missing = supplier_ready(_owned(s, Supplier, e.supplier_id, tenant_id, "supplier"), max(e.start_date, date.today()))
        if missing:
            raise HTTPException(409, "the supplier is missing: " + ", ".join(missing))
    r = reserve(s, tenant_id, extra=[e])
    if r["shortfall_cents"] > 0:
        if not body.shortfall_decision:
            raise HTTPException(409, {"message": "starting this contract leaves a projected reserve shortfall; "
                                                 "record your decision to go ahead", "reserve": reserve_view(r)})
        e.reserve_decision = {"by": p.email, "at": utcnow().isoformat(), "decision": body.shortfall_decision,
                              "shortfall": usd(r["shortfall_cents"])}
        audit.record(s, tenant_id, p.actor, "reserve.decision", "engagement", e.id, shortfall=usd(r["shortfall_cents"]))
    e.status, e.started_by = "active", p.email
    audit.record(s, tenant_id, p.actor, "engagement.started", "engagement", e.id)
    return engagement_dict(e)


@staff.post("/engagements/{engagement_id}/end")
def end_engagement(tenant_id: str, engagement_id: str, p: Principal = Depends(LEAD), s: Session = Depends(get_session)) -> dict:
    _tenant(s, tenant_id)
    e = _owned(s, Engagement, engagement_id, tenant_id, "engagement")
    e.status = "ended"
    e.end_date = e.end_date or date.today()
    audit.record(s, tenant_id, p.actor, "engagement.ended", "engagement", e.id)
    return engagement_dict(e)


# ============================================================================================ timesheets
class TimesheetIn(BaseModel):
    week_start: date
    hours: Decimal = Field(gt=0, le=80)


@staff.post("/engagements/{engagement_id}/timesheets", status_code=201)
def submit_timesheet(tenant_id: str, engagement_id: str, body: TimesheetIn, p: Principal = Depends(RECRUITER),
                     s: Session = Depends(get_session)) -> dict:
    _tenant(s, tenant_id)
    e = _owned(s, Engagement, engagement_id, tenant_id, "engagement")
    if e.status != "active":
        raise HTTPException(409, "hours can only be submitted for an active engagement")
    if body.week_start.weekday() != 0:
        raise HTTPException(422, [{"loc": ["body", "week_start"], "msg": "weeks start on a Monday"}])
    if body.week_start < e.start_date - timedelta(days=6):
        raise HTTPException(422, [{"loc": ["body", "week_start"], "msg": "that week is before the engagement started"}])
    if (body.hours * 4) % 1:
        raise HTTPException(422, [{"loc": ["body", "hours"], "msg": "record hours in quarter hours"}])
    ts = s.scalar(select(Timesheet).where(Timesheet.engagement_id == e.id, Timesheet.week_start == body.week_start))
    if ts is not None and ts.status == "approved":
        raise HTTPException(409, "that week is already approved")
    if ts is None:
        ts = Timesheet(tenant_id=tenant_id, engagement_id=e.id, week_start=body.week_start, submitted_by=p.email)
        s.add(ts)
    ts.hours_x100, ts.status, ts.decided_by, ts.decided_at = int(body.hours * 100), "submitted", None, None
    s.flush()
    audit.record(s, tenant_id, p.actor, "timesheet.submitted", "timesheet", ts.id, hours=str(body.hours))
    return timesheet_dict(ts)


def timesheet_dict(ts: Timesheet) -> dict:
    return {"id": ts.id, "engagement_id": ts.engagement_id, "week_start": ts.week_start.isoformat(),
            "hours": f"{Decimal(ts.hours_x100) / 100:.2f}", "status": ts.status, "decided_by": ts.decided_by,
            "invoiced": bool(ts.client_invoice_id)}


@portal.get("/timesheets")
def employer_timesheets(p: PortalSubject = Depends(employer_portal), s: Session = Depends(get_session)) -> list[dict]:
    contact = p.contact
    if contact is None:
        raise HTTPException(404, "not found")
    rows = s.execute(select(Timesheet, Engagement).join(Engagement, Engagement.id == Timesheet.engagement_id)
                     .where(Engagement.approver_contact_id == contact.id).order_by(Timesheet.week_start.desc()))
    return [timesheet_dict(ts) for ts, _ in rows]


class DecisionIn(BaseModel):
    approve: bool
    note: str | None = Field(default=None, max_length=500)


@portal.post("/timesheets/{timesheet_id}/decision")
def decide_timesheet(timesheet_id: str, body: DecisionIn, p: PortalSubject = Depends(employer_portal),
                     s: Session = Depends(get_session)) -> dict:
    """Only the client's named approver can approve a week's hours."""
    contact = p.contact
    ts = s.get(Timesheet, timesheet_id)
    e = s.get(Engagement, ts.engagement_id) if ts else None
    if contact is None or ts is None or e is None or e.approver_contact_id != contact.id:
        raise HTTPException(404, "not found")
    if ts.status != "submitted":
        raise HTTPException(409, f"this week is {ts.status}")
    ts.status = "approved" if body.approve else "rejected"
    ts.decided_by, ts.decided_at, ts.note = f"contact:{contact.id}", utcnow(), body.note
    audit.record(s, e.tenant_id, p.actor, f"timesheet.{ts.status}", "timesheet", ts.id)
    if ts.status == "approved":
        q.enqueue(s, tenant_id=e.tenant_id, type="contracts.invoice", bot="contracts",
                  idempotency_key=f"invoice:{ts.id}", payload={"timesheet_id": ts.id})
    return timesheet_dict(ts)


def invoice_timesheet(s: Session, ts: Timesheet) -> dict:
    """One client invoice and (unless the client pays wages directly) one supplier bill per approved week."""
    e = s.get(Engagement, ts.engagement_id)
    if e is None or ts.status != "approved" or ts.client_invoice_id:
        return {"skipped": True}
    today = date.today()
    inv = ClientInvoice(tenant_id=e.tenant_id, engagement_id=e.id, hours_x100=ts.hours_x100,
                        amount_cents=line_amount(ts.hours_x100, e.bill_rate_cents), currency=e.currency,
                        issued_on=today, due_on=today + timedelta(days=e.client_terms_days))
    s.add(inv)
    s.flush()
    ts.client_invoice_id = inv.id
    out: dict = {"invoice": inv.id, "invoice_amount": usd(inv.amount_cents)}
    if not e.client_pays_wages:
        terms = 15
        if e.supplier_id:
            sup = s.get(Supplier, e.supplier_id)
            terms = sup.payment_terms_days if sup else terms
        bill = SupplierBill(tenant_id=e.tenant_id, engagement_id=e.id, supplier_id=e.supplier_id, hours_x100=ts.hours_x100,
                            amount_cents=line_amount(ts.hours_x100, e.pay_rate_cents), currency=e.currency,
                            due_on=today + timedelta(days=terms))
        s.add(bill)
        s.flush()
        ts.supplier_bill_id = bill.id
        out |= {"bill": bill.id, "bill_amount": usd(bill.amount_cents)}
    return out


# ============================================================================================ money records
class PaidIn(BaseModel):
    paid_on: date


@staff.post("/client-invoices/{invoice_id}/paid")
def invoice_paid(tenant_id: str, invoice_id: str, body: PaidIn, p: Principal = Depends(LEAD), s: Session = Depends(get_session)) -> dict:
    _tenant(s, tenant_id)
    inv = _owned(s, ClientInvoice, invoice_id, tenant_id, "invoice")
    inv.status, inv.paid_on, inv.recorded_by = "paid", body.paid_on, p.email
    audit.record(s, tenant_id, p.actor, "client_invoice.paid", "client_invoice", inv.id, amount=usd(inv.amount_cents))
    return {"id": inv.id, "status": inv.status}


@staff.post("/supplier-bills/{bill_id}/paid")
def bill_paid(tenant_id: str, bill_id: str, body: PaidIn, p: Principal = Depends(LEAD), s: Session = Depends(get_session)) -> dict:
    _tenant(s, tenant_id)
    bill = _owned(s, SupplierBill, bill_id, tenant_id, "supplier bill")
    bill.status, bill.paid_on, bill.recorded_by = "paid", body.paid_on, p.email
    audit.record(s, tenant_id, p.actor, "supplier_bill.paid", "supplier_bill", bill.id, amount=usd(bill.amount_cents))
    return {"id": bill.id, "status": bill.status}


@staff.get("/client-invoices")
def list_invoices(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    _tenant(s, tenant_id)
    return [{"id": i.id, "engagement_id": i.engagement_id, "hours": f"{Decimal(i.hours_x100) / 100:.2f}",
             "amount": usd(i.amount_cents), "currency": i.currency, "due_on": i.due_on.isoformat(), "status": i.status}
            for i in s.scalars(select(ClientInvoice).where(ClientInvoice.tenant_id == tenant_id).order_by(ClientInvoice.created_at))]


@staff.get("/supplier-bills")
def list_bills(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> list[dict]:
    _tenant(s, tenant_id)
    return [{"id": b.id, "engagement_id": b.engagement_id, "hours": f"{Decimal(b.hours_x100) / 100:.2f}",
             "amount": usd(b.amount_cents), "currency": b.currency, "due_on": b.due_on.isoformat(), "status": b.status}
            for b in s.scalars(select(SupplierBill).where(SupplierBill.tenant_id == tenant_id).order_by(SupplierBill.created_at))]


class CashIn(BaseModel):
    as_of: date
    operating: Decimal = Field(ge=0)
    reserve: Decimal = Field(default=Decimal(0), ge=0)


@staff.post("/cash-balances", status_code=201)
def enter_cash(tenant_id: str, body: CashIn, p: Principal = Depends(OWNER), s: Session = Depends(get_session)) -> dict:
    _tenant(s, tenant_id)
    if body.as_of > date.today():
        raise HTTPException(422, [{"loc": ["body", "as_of"], "msg": "cleared cash cannot be dated in the future"}])
    cb = CashBalance(tenant_id=tenant_id, as_of=body.as_of, operating_cents=cents(body.operating),
                     reserve_cents=cents(body.reserve), entered_by=p.email)
    s.add(cb)
    s.flush()
    audit.record(s, tenant_id, p.actor, "cash.entered", "cash_balance", cb.id)
    q.enqueue(s, tenant_id=tenant_id, type="contracts.reserve_check", bot="contracts",
              idempotency_key=f"reserve:{cb.id}", payload={})
    return reserve_view(reserve(s, tenant_id))


# ============================================================================================ reserve and margin
def reserve(s: Session, tenant_id: str, extra: list[Engagement] | None = None, distribution_cents: int = 0,
            today: date | None = None) -> dict:
    today = today or date.today()
    cb = s.scalar(select(CashBalance).where(CashBalance.tenant_id == tenant_id)
                  .order_by(CashBalance.as_of.desc(), CashBalance.created_at.desc()).limit(1))
    cash = (cb.operating_cents + cb.reserve_cents) if cb else 0
    horizon = today + timedelta(days=30)
    planned = s.scalar(select(func.coalesce(func.sum(SupplierBill.amount_cents), 0))
                       .where(SupplierBill.tenant_id == tenant_id, SupplierBill.status == "open",
                              SupplierBill.due_on <= horizon)) or 0
    engagements = list(s.scalars(select(Engagement).where(Engagement.tenant_id == tenant_id, Engagement.status == "active")))
    engagements += [e for e in extra or [] if e not in engagements]
    month = [e for e in engagements if not e.client_pays_wages and (e.end_date is None or e.end_date >= today)]
    obligations = sum(e.pay_rate_cents * e.expected_hours_month for e in month)
    after = cash - planned - distribution_cents
    return {"as_of": cb.as_of.isoformat() if cb else None, "cleared_cash_cents": cash, "planned_payments_cents": planned,
            "distribution_cents": distribution_cents, "cash_after_payments_cents": after,
            "next_month_obligations_cents": obligations, "shortfall_cents": max(0, obligations - after),
            "engagements_counted": len(month), "cash_entered": cb is not None}


def reserve_view(r: dict) -> dict:
    return {"as_of": r["as_of"], "cash_entered": r["cash_entered"], "cleared_cash": usd(r["cleared_cash_cents"]),
            "planned_supplier_payments_30_days": usd(r["planned_payments_cents"]),
            "distribution": usd(r["distribution_cents"]), "cash_after_payments": usd(r["cash_after_payments_cents"]),
            "next_month_obligations": usd(r["next_month_obligations_cents"]), "shortfall": usd(r["shortfall_cents"]),
            "covered": r["shortfall_cents"] == 0, "engagements_counted": r["engagements_counted"],
            "rule": "Cleared cash after planned payments must cover next month's supplier and payroll obligations. "
                    "Unpaid invoices are not cash; wages a client pays directly are left out."}


@staff.get("/contracts/reserve")
def get_reserve(tenant_id: str, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> dict:
    _tenant(s, tenant_id)
    return reserve_view(reserve(s, tenant_id))


class DistributionIn(BaseModel):
    amount: Decimal = Field(gt=0)
    shortfall_decision: str | None = Field(default=None, min_length=10, max_length=1000)


@staff.post("/contracts/distribution-check")
def distribution_check(tenant_id: str, body: DistributionIn, p: Principal = Depends(OWNER), s: Session = Depends(get_session)) -> dict:
    """Before the owners take a distribution. Nothing is paid here; the check and any decision are recorded."""
    _tenant(s, tenant_id)
    r = reserve(s, tenant_id, distribution_cents=cents(body.amount))
    if r["shortfall_cents"] > 0 and not body.shortfall_decision:
        raise HTTPException(409, {"message": "this distribution leaves a projected reserve shortfall; record your "
                                             "decision to go ahead", "reserve": reserve_view(r)})
    audit.record(s, tenant_id, p.actor, "distribution.checked", "tenant", tenant_id, amount=str(body.amount),
                 shortfall=usd(r["shortfall_cents"]), decision=body.shortfall_decision)
    return {"allowed": True, "reserve": reserve_view(r), "decision_recorded": bool(body.shortfall_decision)}


@staff.get("/contracts/margin")
def margin(tenant_id: str, month: str | None = None, _: Principal = Depends(VIEWER), s: Session = Depends(get_session)) -> dict:
    """Bill minus pay per engagement for a month (from approved weeks starting in that month)."""
    _tenant(s, tenant_id)
    month = month or date.today().strftime("%Y-%m")
    try:
        start = date.fromisoformat(f"{month}-01")
    except ValueError as err:
        raise HTTPException(422, "month must look like 2027-03") from err
    end = (start + timedelta(days=32)).replace(day=1)
    rows = []
    total = {"billed": 0, "paid": 0}
    for e in s.scalars(select(Engagement).where(Engagement.tenant_id == tenant_id)):
        hours = s.scalar(select(func.coalesce(func.sum(Timesheet.hours_x100), 0)).where(
            Timesheet.engagement_id == e.id, Timesheet.status == "approved", Timesheet.week_start >= start,
            Timesheet.week_start < end)) or 0
        if not hours:
            continue
        billed, paid = line_amount(hours, e.bill_rate_cents), line_amount(hours, e.pay_rate_cents)
        total["billed"] += billed
        total["paid"] += paid
        rows.append({"engagement_id": e.id, "hours": f"{Decimal(hours) / 100:.2f}", "billed": usd(billed),
                     "supplier_pay": usd(paid), "spread": usd(billed - paid),
                     "margin_percent": f"{Decimal(billed - paid) * 100 / billed:.1f}" if billed else None})
    return {"month": month, "engagements": rows, "billed": usd(total["billed"]), "supplier_pay": usd(total["paid"]),
            "spread": usd(total["billed"] - total["paid"])}
