"""Contacts: import, deduplication, suppression and lawful basis (proposal: authorized sources, consent, contact
suppression; never patient, student or candidate data as marketing audiences).

Rules enforced here:
* Every import names its source and the lawful basis: ``consent`` (opted in, with what and when),
  ``legitimate_interest_b2b`` (a business contact at a business address, for a relevant business offer), or
  ``existing_customer``. People who asked for something (a form, a booking) without opting in to marketing are
  recorded with ``request``: they get answers about their request, never sequences.
* B2B legitimate interest needs a work address: free-mail domains are refused for it.
* Sources that are product or service records of people (patients, students, candidates, job applicants, members of
  a health program) are refused as marketing audiences, whatever the file says.
* Suppressed emails and domains are skipped; duplicates merge (facts added, nothing overwritten with blanks).
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from mktflow.models import Account, Contact, Suppression, utcnow

EMAIL = re.compile(r"^[^@\s]+@([^@\s]+\.[^@\s]+)$")
BASES = {"consent", "legitimate_interest_b2b", "existing_customer", "request"}
MARKETING_BASES = {"consent", "legitimate_interest_b2b", "existing_customer"}  # "request": replies about their request only
FREEMAIL = {"gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "aol.com", "icloud.com", "proton.me", "protonmail.com",
            "gmx.com", "mail.com", "live.com", "msn.com", "yandex.com", "zoho.com"}
SENSITIVE_SOURCES = re.compile(r"\b(patients?|students?|pupils?|candidates?|applicants?|job seekers?|medical|health records?|"
                               r"ehr|emr|sis|ats|parents? of)\b", re.I)


class ImportRefused(ValueError):
    pass


@dataclass
class ImportReport:
    created: int = 0
    merged: int = 0
    suppressed: int = 0
    errors: list[dict] = field(default_factory=list)
    contact_ids: list[str] = field(default_factory=list)


def domain_of(email: str | None) -> str | None:
    m = EMAIL.match((email or "").strip().lower())
    return m.group(1) if m else None


def is_suppressed(session: Session, tenant_id: str, email: str | None) -> str | None:
    """The suppression reason, or None."""
    email = (email or "").strip().lower()
    if not email:
        return None
    dom = domain_of(email)
    row = session.scalar(select(Suppression).where(Suppression.tenant_id == tenant_id,
                                                   Suppression.value.in_([email] + ([dom] if dom else []))))
    return row.reason if row else None


def suppress(session: Session, tenant_id: str, value: str, reason: str, source: str) -> Suppression:
    value = value.strip().lower()
    kind = "email" if "@" in value else "domain"
    row = session.scalar(select(Suppression).where(Suppression.tenant_id == tenant_id, Suppression.value == value))
    if row is None:
        row = Suppression(tenant_id=tenant_id, kind=kind, value=value, reason=reason, source=source)
        session.add(row)
    if kind == "email":
        c = session.scalar(select(Contact).where(Contact.tenant_id == tenant_id, Contact.email == value))
        if c is not None and c.status == "active":
            c.status = "bounced" if reason == "bounce" else "opted_out"
    session.flush()
    return row


def check_source(source: str) -> None:
    if not source or len(source.strip()) < 3:
        raise ImportRefused("name the source of these contacts (for example 'apollo export 2026-12', 'webinar sign-ups')")
    if SENSITIVE_SOURCES.search(source):
        raise ImportRefused("patient, student and candidate records are never used as marketing audiences")


def upsert_account(session: Session, tenant_id: str, row: dict, source: str) -> Account | None:
    name = (row.get("company") or row.get("account") or "").strip()
    dom = (row.get("domain") or "").strip().lower() or None
    if not name and not dom:
        return None
    acc = session.scalar(select(Account).where(Account.tenant_id == tenant_id, Account.domain == dom)) if dom else None
    if acc is None and name:
        acc = session.scalar(select(Account).where(Account.tenant_id == tenant_id, Account.name == name, Account.domain.is_(None)))
    if acc is None:
        acc = Account(tenant_id=tenant_id, name=name or dom, domain=dom, source=source, signals=[])
        session.add(acc)
    for k in ("industry", "region"):
        if row.get(k):
            setattr(acc, k, str(row[k])[:120])
    for k in ("employees", "locations"):
        if str(row.get(k) or "").strip().isdigit():
            setattr(acc, k, int(row[k]))
    for sig in row.get("signals") or []:
        if sig not in (acc.signals or []):
            acc.signals = [*(acc.signals or []), sig]
    session.flush()
    return acc


def upsert_contact(session: Session, tenant_id: str, row: dict, *, source: str, basis: str, consent: dict | None = None,
                   report: ImportReport | None = None) -> Contact | None:
    report = report or ImportReport()
    if basis not in BASES:
        raise ImportRefused(f"lawful basis must be one of {sorted(BASES)}")
    if basis == "consent" and not consent:
        raise ImportRefused("consent imports need a description of what people agreed to, where and when")
    email = (row.get("email") or "").strip().lower()
    dom = domain_of(email)
    if not dom:
        raise ValueError("a valid email is required")
    if basis == "legitimate_interest_b2b" and dom in FREEMAIL:
        raise ValueError("B2B outreach needs a work address; this is a personal mailbox (needs consent)")
    if is_suppressed(session, tenant_id, email):
        report.suppressed += 1
        return None
    acc = upsert_account(session, tenant_id, {**row, "domain": row.get("domain") or (dom if dom not in FREEMAIL else None)},
                         source)
    c = session.scalar(select(Contact).where(Contact.tenant_id == tenant_id, Contact.email == email))
    if c is None:
        c = Contact(tenant_id=tenant_id, email=email, source=source, lawful_basis=basis, consent=consent, evidence=[])
        session.add(c)
        report.created += 1
    else:
        if c.status in ("opted_out", "bounced", "deleted"):
            report.suppressed += 1
            return None
        report.merged += 1
        if basis == "consent" and c.lawful_basis != "consent":
            c.lawful_basis, c.consent = "consent", consent
    for k in ("first_name", "last_name", "title", "phone", "region"):
        if row.get(k):
            setattr(c, k, str(row[k]).strip()[:200])
    if acc is not None:
        c.account_id = acc.id
    for fact in row.get("evidence") or []:
        if fact.get("text") and fact.get("source") and fact not in (c.evidence or []):
            c.evidence = [*(c.evidence or []), {"text": fact["text"][:300], "source": fact["source"][:200]}]
    c.last_activity_at = c.last_activity_at or utcnow()
    session.flush()
    report.contact_ids.append(c.id)
    return c


def import_csv(session: Session, tenant_id: str, data: bytes, *, source: str, basis: str, consent_text: str | None = None) -> ImportReport:
    """Columns: email (required), first_name, last_name, title, phone, company, domain, industry, employees, locations,
    region, note, note_source (a fact for personalization and where it came from), signal, signal_detail,
    signal_source (an observed company signal such as expansion or running_ads, and where it was observed)."""
    check_source(source)
    rep = ImportReport()
    consent = {"text": consent_text, "recorded_at": utcnow().isoformat(), "via": f"import:{source}"} if basis == "consent" else None
    reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig", "replace")))
    for line, raw in enumerate(reader, start=2):
        row = {k.strip().lower(): (v or "").strip() for k, v in raw.items() if k}
        if row.get("note") and row.get("note_source"):
            row["evidence"] = [{"text": row["note"], "source": row["note_source"]}]
        if row.get("signal") and row.get("signal_source"):
            row["signals"] = [{"type": row["signal"].strip().lower(), "detail": row.get("signal_detail", "")[:300],
                               "source": row["signal_source"][:200], "observed_on": utcnow().date().isoformat()}]
        try:
            upsert_contact(session, tenant_id, row, source=source, basis=basis, consent=consent, report=rep)
        except ImportRefused:
            raise
        except ValueError as e:
            rep.errors.append({"line": line, "error": str(e)[:200]})
        if line > 20001:
            rep.errors.append({"line": line, "error": "import stopped at 20,000 rows"})
            break
    return rep
