from decimal import Decimal

import pytest

from intellitech import policy
from intellitech import queue as q
from intellitech.config import get_settings
from intellitech.db import session_scope
from intellitech.integrations.llm import amounts_consistent
from intellitech.models import Job, JobStatus
from intellitech.money import parse_amount, total
from intellitech.worker import run_one


@pytest.mark.parametrize("raw,expected", [
    ("$1,605.00", Decimal("1605.00")), ("(86.00)", Decimal("-86.00")), ("-425", Decimal("-425.00")),
    (105, Decimal("105.00")), (0.1, Decimal("0.10")), ("", None), ("n/a", None), ("1.005", Decimal("1.01")),
])
def test_parse_amount(raw, expected):
    assert parse_amount(raw) == expected


def test_total_is_exact():
    assert total(["0.10"] * 3) == Decimal("0.30")
    assert total(["425", "86", "150", "1605", "220"]) == Decimal("2486.00")


def test_amounts_consistent():
    assert amounts_consistent("$1,500", "$105", "$1,605") == (True, None)
    ok, err = amounts_consistent("1500", "105", "1650")
    assert not ok and "1650" in err


def test_policy_matrix():
    s = get_settings()
    assert policy.decide("funds.transfer", s).mode is policy.Mode.FORBIDDEN
    assert policy.decide("banking.change_details", s).mode is policy.Mode.FORBIDDEN
    assert policy.decide("tax.submit", s).mode is policy.Mode.PROFESSIONAL_ONLY
    assert policy.decide("accounting.post", s).mode is policy.Mode.APPROVAL
    assert policy.decide("report.financial", s).mode is policy.Mode.DRAFT_ONLY
    assert policy.decide("email.categorize", s).bot_may_execute
    # Draft-only email until the pilot enables routine sends; sensitive mail always needs approval.
    assert policy.decide("email.send", s).mode is policy.Mode.APPROVAL
    s2 = s.model_copy(update={"email_auto_send_enabled": True})
    assert policy.decide("email.send", s2).bot_may_execute
    assert policy.decide("email.send", s2, sensitive=True).mode is policy.Mode.APPROVAL
    # Confidence gate on categories
    assert policy.decide("transaction.categorize", s, confidence=0.95).bot_may_execute
    assert not policy.decide("transaction.categorize", s, confidence=0.4).bot_may_execute
    # Unknown actions fail closed
    assert policy.decide("something.new", s).mode is policy.Mode.APPROVAL


def test_idempotent_enqueue(tenant):
    with session_scope() as s:
        a = q.enqueue(s, tenant_id=tenant["id"], type="x", bot="b", idempotency_key="same")
        b = q.enqueue(s, tenant_id=tenant["id"], type="x", bot="b", idempotency_key="same")
        assert a.id == b.id


def test_retry_then_dead_letter(tenant):
    from intellitech.bots.base import REGISTRY, HandlerSpec

    calls = {"n": 0}

    def flaky(ctx):
        calls["n"] += 1
        raise ConnectionError("provider timeout")

    REGISTRY["test.flaky"] = HandlerSpec("test.flaky", "test", flaky)
    try:
        with session_scope() as s:
            job = q.enqueue(s, tenant_id=tenant["id"], type="test.flaky", bot="test")
            job.max_attempts = 3
            job_id = job.id
        for _ in range(3):
            run_one(tenant["id"])
        with session_scope() as s:
            job = s.get(Job, job_id)
            assert job.status is JobStatus.dead
            assert job.attempts == 3
            assert "provider timeout" in job.last_error
        assert calls["n"] == 3
    finally:
        REGISTRY.pop("test.flaky")


def test_handler_failure_rolls_back_its_writes(tenant):
    from intellitech.bots.base import REGISTRY, HandlerSpec
    from intellitech.models import FollowUpTask

    def half_done(ctx):
        ctx.create_task("x", "should not persist")
        raise q.PermanentError("bad input")

    REGISTRY["test.half"] = HandlerSpec("test.half", "test", half_done)
    try:
        with session_scope() as s:
            q.enqueue(s, tenant_id=tenant["id"], type="test.half", bot="test")
        run_one(tenant["id"])
        with session_scope() as s:
            assert s.query(FollowUpTask).count() == 0
            assert s.query(Job).filter(Job.type == "test.half").one().status is JobStatus.dead
    finally:
        REGISTRY.pop("test.half")
