"""End-to-end demo of the proposal's example workflow, using the in-memory mailbox and calendar.

A client emails November bank statements and receipts, asks for her expenses to be updated, and asks
for a meeting next week. Run with ``intellitech-demo`` (or ``python -m intellitech.demo``).
"""

from __future__ import annotations

import os
import tempfile
from datetime import UTC, datetime, timedelta

from sqlalchemy import select


def _sample_files() -> list:
    from intellitech.integrations.mail import Attachment

    statement = (
        "Date,Description,Amount\n"
        "2026-11-03,AWS EMEA aws.amazon.com,-425.00\n"
        "2026-11-07,UBER *TRIP,-86.00\n"
        "2026-11-12,MICROSOFT*365 BUSINESS,-150.00\n"
        "2026-11-14,ABC OFFICE SUPPLIES,-1605.00\n"
        "2026-11-20,AT&T BILL PAYMENT,-220.00\n"
        "2026-11-25,CLIENT PAYMENT - THANK YOU,4200.00\n"
    )
    invoice = (
        "Vendor: ABC Office Supplies\n"
        "Invoice #: INV-1028\n"
        "Date: November 12, 2026\n"
        "Subtotal: $1,500.00\n"
        "Tax: $105.00\n"
        "Total: $1,605.00\n"
    )
    receipt = "Vendor: Uber\nReceipt\nDate: 11/07/2026\nTotal: $86.00\n"
    return [
        Attachment("November_2026_bank_statement.csv", "text/csv", statement.encode()),
        Attachment("ABC_invoice_INV-1028.txt", "text/plain", invoice.encode()),
        Attachment("uber_receipt_nov7.txt", "text/plain", receipt.encode()),
    ]


def main() -> None:
    workdir = tempfile.mkdtemp(prefix="intellitech-demo-")
    os.environ.setdefault("INTELLITECH_DATABASE_URL", f"sqlite:///{workdir}/demo.db")
    os.environ.setdefault("INTELLITECH_DOCUMENT_STORE_PATH", f"{workdir}/documents")
    os.environ.setdefault("INTELLITECH_FAKE_STATE_DIR", f"{workdir}/fake")

    from intellitech import approvals, providers
    from intellitech import queue as q
    from intellitech.config import get_settings
    from intellitech.db import init_db, session_scope
    from intellitech.models import Approval, ApprovalStatus, Client, EmailMessage, FollowUpTask, Tenant
    from intellitech.worker import run_until_idle

    get_settings.cache_clear()
    settings = get_settings()
    init_db()

    with session_scope() as s:
        tenant = Tenant(name="Rivera & Co. CPAs", slug="rivera-cpas")
        s.add(tenant)
        s.flush()
        s.add(Client(tenant_id=tenant.id, name="Maria Gomez", email_addresses=["maria@gomezdesign.com"],
                     verified=True, assigned_accountant="Dana Rivera, CPA"))
        tenant_id = tenant.id

    mail = providers.mail_for(tenant_id, settings)
    cal = providers.calendar_for(tenant_id, settings)
    # The firm is busy Monday 10-11 next week, to show slot selection skipping it.
    now = datetime.now(UTC).replace(tzinfo=None)
    next_monday = (now + timedelta(days=7 - now.weekday())).replace(hour=15, minute=0, second=0, microsecond=0)
    cal.add_busy(next_monday, next_monday + timedelta(hours=1))

    mail.deliver(
        "Maria Gomez <maria@gomezdesign.com>",
        "November statements and receipts",
        "Hi Dana,\n\nAttached are my November bank statement and receipts. Can you update my expenses? "
        "Also, could we schedule a meeting next week to go over Q4?\n\nThanks,\nMaria",
        _sample_files(),
    )
    # A phishing attempt and a mail from an unknown sender, to show they are contained.
    mail.deliver("Security Team <alerts@paypa1-secure.com>", "Action required",
                 "Please verify your account and update your bank details at the link below.")
    mail.deliver("someone@unknown.net", "Here are my receipts", "Please file these for me.")

    with session_scope() as s:
        q.enqueue(s, tenant_id=tenant_id, type="email.ingest", bot="email", idempotency_key="demo-ingest")
    ran = run_until_idle(tenant_id)
    # finalize/reconcile may reschedule briefly while siblings finish; keep draining
    for _ in range(20):
        _force_due(tenant_id)
        ran += run_until_idle(tenant_id)

    print("\n=== Inbox triage ===")
    with session_scope() as s:
        for e in s.scalars(select(EmailMessage).where(EmailMessage.tenant_id == tenant_id)):
            print(f"  {e.sender:32} {e.status:12} {', '.join(e.categories)}")

        print("\n=== Human review queue ===")
        pending = s.scalars(select(Approval).where(Approval.tenant_id == tenant_id,
                                                   Approval.status == ApprovalStatus.pending)).all()
        for a in pending:
            print(f"  [{a.action}] {a.summary}")
        print("\n=== Open tasks ===")
        for t in s.scalars(select(FollowUpTask).where(FollowUpTask.tenant_id == tenant_id)):
            print(f"  [{t.kind}] {t.title}")

    print("\n=== Accountant approves everything in the queue ===")
    for _ in range(5):
        with session_scope() as s:
            pending = s.scalars(select(Approval).where(Approval.tenant_id == tenant_id,
                                                       Approval.status == ApprovalStatus.pending)).all()
            if not pending:
                break
            for a in pending:
                approvals.decide(s, a, approve=True, decided_by="Dana Rivera, CPA")
                print(f"  approved: {a.action}")
        _force_due(tenant_id)
        run_until_idle(tenant_id)

    print("\n=== Sent mail ===")
    for m in mail.sent:
        print(f"  To: {m['to']}\n  Subject: {m['subject']}\n")
        print("    " + m["body"].replace("\n", "\n    "))
    print(f"\nQuarantined: {len(mail.quarantined)} message(s)")

    from intellitech.bots.accounting_bot import expense_summary
    from intellitech.bots.monitoring_bot import daily_metrics

    with session_scope() as s:
        client = s.scalar(select(Client).where(Client.tenant_id == tenant_id))
        rep = expense_summary(s, tenant_id, client.id, "2026-11")
        print("\n=== Draft expense report, November 2026 ===")
        for row in rep["categories"]:
            print(f"  {row['category']:18} ${row['amount']:>10}")
        print(f"  {'Total':18} ${rep['total']:>10}")
        print("\n=== Monitoring ===")
        for k, v in daily_metrics(s, tenant_id, budget_usd=settings.llm_monthly_budget_usd).items():
            print(f"  {k}: {v}")
    print(f"\n(demo data in {workdir})")


def _force_due(tenant_id: str) -> None:
    """Demo only: make rescheduled jobs due now instead of waiting a few seconds."""
    from intellitech.db import session_scope
    from intellitech.models import Job, JobStatus, utcnow

    with session_scope() as s:
        for j in s.scalars(select(Job).where(Job.tenant_id == tenant_id,
                                             Job.status.in_([JobStatus.pending, JobStatus.failed]))):
            j.next_run_at = utcnow()


if __name__ == "__main__":
    main()
