"""The proposal's example: a client emails November statements and receipts, asks for expenses to be
updated and for a meeting next week."""

from decimal import Decimal

from sqlalchemy import select

from intellitech import approvals
from intellitech import queue as q
from intellitech.bots.accounting_bot import expense_summary
from intellitech.db import session_scope
from intellitech.demo import _sample_files
from intellitech.models import (
    Appointment,
    Approval,
    ApprovalStatus,
    AuditEvent,
    Document,
    EmailMessage,
    FollowUpTask,
    StagedTransaction,
)
from tests.conftest import drain

BODY = ("Hi Dana, attached are my November bank statement and receipts. Can you update my expenses? "
        "Also could we schedule a meeting next week?")


def _ingest(tenant_id):
    with session_scope() as s:
        q.enqueue(s, tenant_id=tenant_id, type="email.ingest", bot="email")
    drain(tenant_id)


def _approve_all(tenant_id, who="Dana Rivera, CPA"):
    for _ in range(5):
        with session_scope() as s:
            pending = s.scalars(select(Approval).where(Approval.tenant_id == tenant_id,
                                                       Approval.status == ApprovalStatus.pending)).all()
            if not pending:
                return
            for a in pending:
                approvals.decide(s, a, approve=True, decided_by=who)
        drain(tenant_id)


def test_example_workflow(tenant, mail):
    mail.deliver("Maria Gomez <maria@gomezdesign.com>", "November statements and receipts", BODY, _sample_files())
    _ingest(tenant["id"])

    with session_scope() as s:
        email = s.scalar(select(EmailMessage))
        assert email.client_id == tenant["client_id"]
        assert {"receipts_or_statements", "appointment_request"} <= set(email.categories)
        assert email.status == "drafted"
        docs = s.scalars(select(Document)).all()
        assert len(docs) == 3 and all(d.status == "extracted" for d in docs)
        assert s.scalars(select(Appointment)).all(), "meeting options were proposed"
        actions = sorted(a.action for a in s.scalars(select(Approval)))
        assert actions == ["accounting.post", "email.send"]

    # Nothing has been sent and nothing posted before a person approves.
    assert mail.sent == []
    with session_scope() as s:
        assert not s.scalars(select(StagedTransaction).where(StagedTransaction.status.in_(["approved", "posted"]))).all()

    _approve_all(tenant["id"])

    assert len(mail.sent) == 1
    sent = mail.sent[0]
    assert sent["to"] == "maria@gomezdesign.com"
    assert "Available meeting times" in sent["body"]
    assert "2 bank transaction(s) were matched" in sent["body"]

    with session_scope() as s:
        summary = expense_summary(s, tenant["id"], tenant["client_id"], "2026-11")
        assert Decimal(summary["total"]) == Decimal("2486.00")
        cats = {r["category"]: r["amount"] for r in summary["categories"]}
        assert cats == {"Office": "1605.00", "Software": "150.00", "Technology": "425.00", "Travel": "86.00",
                        "Utilities": "220.00"}
        assert s.scalars(select(StagedTransaction).where(StagedTransaction.status == "approved")).all()
        exceptions = s.scalars(select(FollowUpTask).where(FollowUpTask.kind == "bookkeeping_exception")).all()
        assert len(exceptions) == 1  # AWS, Microsoft and AT&T have no receipts
        sent_event = s.scalar(select(AuditEvent).where(AuditEvent.action == "email.sent"))
        assert sent_event.detail["approval_id"]


def test_resending_same_documents_is_deduplicated(tenant, mail):
    mail.deliver("maria@gomezdesign.com", "November statements", BODY, _sample_files())
    _ingest(tenant["id"])
    mail.deliver("maria@gomezdesign.com", "Resending November statements", "Statements again, sorry!", _sample_files())
    _ingest(tenant["id"])
    with session_scope() as s:
        assert len(s.scalars(select(Document)).all()) == 3
        assert len(s.scalars(select(StagedTransaction)).all()) == 8


def test_rejecting_reply_sends_nothing(tenant, mail):
    mail.deliver("maria@gomezdesign.com", "Meeting?", "Could we schedule a meeting next week?")
    _ingest(tenant["id"])
    with session_scope() as s:
        a = s.scalar(select(Approval).where(Approval.action == "email.send"))
        approvals.decide(s, a, approve=False, decided_by="Dana", note="I'll call her")
    drain(tenant["id"])
    assert mail.sent == []
