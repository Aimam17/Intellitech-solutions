"""Phase 3 of the SaaS build plan: free candidate accounts, a 30-day trial of the career tools, one $9.99 plan."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from recruitops import providers
from recruitops import queue as q
from recruitops.config import get_settings
from recruitops.db import session_scope
from recruitops.models import Application, CareerSubscription, Message
from tests.conftest import OWNER, RECRUITER, apply, drain, portal_token


@pytest.fixture
def career_on(api, agency, monkeypatch):
    monkeypatch.setenv("RECRUITOPS_CAREERAI_ENABLED", "true")
    get_settings.cache_clear()
    api("PATCH", f"/tenants/{agency['tenant']}/settings", OWNER, json={"careerai_enabled": True})
    A = apply(api, agency)
    with session_scope() as s:
        cand = s.get(Application, A).candidate_id
    return {"app": A, "cand": cand, "tok": portal_token(agency["tenant"], "candidate", cand)}


def _age_trial(cand, days):
    with session_scope() as s:
        sub = s.scalar(select(CareerSubscription).where(CareerSubscription.candidate_id == cand))
        sub.trial_started_at -= timedelta(days=days)
        sub.trial_ends_at -= timedelta(days=days)


def _sweep(T, key):
    with session_scope() as s:
        q.enqueue(s, tenant_id=T, type="careerai.trial_sweep", bot="communication", idempotency_key=key)
    drain()


def test_free_account_trial_and_paid_tools(api, agency, career_on):
    tok = career_on["tok"]
    view = api("GET", "/portal/api/candidate/career", token=tok)
    assert view["trial_available"] and not view["access"] and view["plan"]["price_usd"] == "9.99"
    api("POST", "/portal/api/candidate/career/resume-feedback", token=tok, expect=402)  # paid tool before a trial
    started = api("POST", "/portal/api/candidate/career/trial", token=tok)
    assert started["access"] and started["subscription"]["days_left_in_trial"] == 30
    assert started["subscription"]["card_on_file"] is False
    api("POST", "/portal/api/candidate/career/trial", token=tok, expect=409)  # one trial
    api("POST", "/portal/api/candidate/career/resume-feedback", token=tok)
    drain()
    view = api("GET", "/portal/api/candidate/career", token=tok)
    assert view["subscription"]["feedback"][0]["suggestions"]
    api("PUT", "/portal/api/candidate/profile", token=tok, json={"roles": ["Platform Engineer"], "work_modes": ["remote", "hybrid", "onsite"]})
    assert [j["title"] for j in api("GET", "/portal/api/candidate/career/jobs", token=tok)] == ["Senior Platform Engineer"]
    practice = api("POST", "/portal/api/candidate/career/interview-practice", token=tok, json={"application_id": career_on["app"]})
    assert practice["prompts"] and practice["role"] == "Senior Platform Engineer"
    assert api("GET", "/portal/api/candidate/career/salary-guide", token=tok)["roles"] == 0
    with session_scope() as s:
        from recruitops.models import Requisition

        r = s.get(Requisition, agency["req"])
        r.salary_min, r.salary_max = 160000, 190000
    guide = api("GET", "/portal/api/candidate/career/salary-guide", token=tok)
    assert guide["roles"] == 1 and guide["source"] == "this agency's published open roles"
    assert guide["base_salary_usd"]["lowest"] == 160000


def test_reminders_on_day_23_and_28_then_free_without_a_card(api, agency, career_on):
    T, tok, cand = agency["tenant"], career_on["tok"], career_on["cand"]
    api("POST", "/portal/api/candidate/career/trial", token=tok)
    _age_trial(cand, 22)  # now day 23
    _sweep(T, "sweep-23")
    _sweep(T, "sweep-23b")  # a second run the same day sends nothing new
    _age_trial(cand, 5)  # day 28
    _sweep(T, "sweep-28")
    with session_scope() as s:
        msgs = list(s.scalars(select(Message).where(Message.candidate_id == cand, Message.purpose == "career_trial_reminder")))
    assert [m.status for m in msgs] == ["sent", "sent"] and "$9.99 a month" in msgs[0].body and "#t=" in msgs[0].body
    _age_trial(cand, 3)  # trial over
    _sweep(T, "sweep-31")
    view = api("GET", "/portal/api/candidate/career", token=tok)
    assert view["subscription"]["status"] == "free" and not view["access"]
    api("POST", "/portal/api/candidate/career/resume-feedback", token=tok, expect=402)
    assert api("GET", "/portal/api/candidate/me", token=tok)["applications"]  # the free account keeps everything


def test_card_during_trial_charges_only_after_it_and_cancel_is_one_click(api, agency, career_on):
    T, tok, cand = agency["tenant"], career_on["tok"], career_on["cand"]
    api("POST", "/portal/api/candidate/career/trial", token=tok)
    out = api("POST", "/portal/api/candidate/career/checkout", token=tok, json={})
    assert out["first_charge"] == "when your trial ends"
    billing = providers.billing_for(get_settings())
    assert billing.checkouts[-1]["price"] == "price_careerai_monthly" and billing.checkouts[-1]["trial_end"]
    with session_scope() as s:  # what Stripe's webhook records when the card is saved
        sub = s.scalar(select(CareerSubscription).where(CareerSubscription.candidate_id == cand))
        sub.stripe_subscription_id = "sub_career_1"
    _age_trial(cand, 31)
    _sweep(T, "sweep-end")
    view = api("GET", "/portal/api/candidate/career", token=tok)
    assert view["subscription"]["status"] == "active" and view["subscription"]["renews"]
    out = api("POST", "/portal/api/candidate/career/cancel", token=tok)
    assert out["effective"] == "at the end of the current period" and not out["subscription"]["renews"]
    assert billing.cancels[-1] == {"subscription": "sub_career_1", "at_period_end": True}


def test_trial_without_card_cancels_now_and_one_trial_per_email(api, agency, career_on):
    tok, cand = career_on["tok"], career_on["cand"]
    api("POST", "/portal/api/candidate/career/trial", token=tok)
    assert api("POST", "/portal/api/candidate/career/cancel", token=tok)["effective"] == "now"
    with session_scope() as s:  # even after the subscription row is gone, the email's trial is remembered
        s.delete(s.scalar(select(CareerSubscription).where(CareerSubscription.candidate_id == cand)))
    assert api("GET", "/portal/api/candidate/career", token=tok)["trial_available"] is False
    api("POST", "/portal/api/candidate/career/trial", token=tok, expect=409)


def test_live_charges_wait_for_counsel(api, agency, career_on, monkeypatch):
    api("POST", "/portal/api/candidate/career/trial", token=career_on["tok"])
    monkeypatch.setenv("RECRUITOPS_BILLING_PROVIDER", "stripe")
    monkeypatch.setenv("RECRUITOPS_STRIPE_API_KEY", "sk_live_example")
    get_settings.cache_clear()
    r = api("POST", "/portal/api/candidate/career/checkout", token=career_on["tok"], json={}, expect=503)
    assert "counsel" in r["detail"]


def test_paying_changes_nothing_recruiters_or_agents_see(api, agency, career_on):
    T, cand, A = agency["tenant"], career_on["cand"], career_on["app"]

    def staff_view():
        return (api("GET", f"/tenants/{T}/candidates/{cand}", RECRUITER), api("GET", f"/tenants/{T}/applications/{A}", RECRUITER),
                api("GET", f"/tenants/{T}/requisitions/{agency['req']}/applications", RECRUITER))

    before = staff_view()
    api("POST", "/portal/api/candidate/career/trial", token=career_on["tok"])
    with session_scope() as s:
        s.scalar(select(CareerSubscription).where(CareerSubscription.candidate_id == cand)).status = "active"
    after = staff_view()
    assert str(before) == str(after)
    assert "career" not in str(after).lower() and "subscri" not in str(after).lower()
