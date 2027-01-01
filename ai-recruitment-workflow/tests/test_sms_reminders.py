"""Opt-in interview text reminders: consent in the portal, one reminder a day ahead, STOP, and the Twilio adapter."""

import base64
import hashlib
import hmac
from datetime import timedelta

import httpx
import pytest

from recruitops import compliance
from recruitops import queue as q
from recruitops.config import get_settings
from recruitops.db import session_scope
from recruitops.integrations.sms import FakeSMS, SMSError, TwilioSMS, normalize_us_phone, verify_twilio_signature
from recruitops.models import Application, Candidate, Interview, utcnow
from tests.conftest import apply, drain, portal_token


@pytest.fixture
def booked(api, agency):
    """A candidate with an interview starting in 24 hours, and their portal token."""
    app = apply(api, agency)
    with session_scope() as s:
        a = s.get(Application, app)
        itv = Interview(tenant_id=a.tenant_id, application_id=a.id, kind="employer", status="scheduled",
                        start_at=utcnow() + timedelta(hours=24), duration_minutes=45)
        s.add(itv)
        s.flush()
        out = {"tenant": a.tenant_id, "candidate": a.candidate_id, "interview": itv.id}
    out["token"] = portal_token(out["tenant"], "candidate", out["candidate"])
    return out


def sweep(tenant: str, key: str = "sweep-1") -> None:
    with session_scope() as s:
        q.enqueue(s, tenant_id=tenant, type="interview.sms_reminder_sweep", bot="interview", idempotency_key=key)
    drain()


def test_phone_numbers_are_normalized():
    assert normalize_us_phone("(303) 555-0142") == "+13035550142"
    assert normalize_us_phone("1-303-555-0142") == "+13035550142"
    assert normalize_us_phone("555-0142") is None
    assert normalize_us_phone("011 44 20 7946 0000") is None


def test_reminders_need_the_candidates_own_opt_in(api, booked):
    tok = booked["token"]
    view = api("GET", "/portal/api/candidate/text-reminders", token=tok)
    assert view["offered"] and not view["on"] and "Reply STOP" in view["consent_text"]
    sweep(booked["tenant"])
    assert FakeSMS.sent == []  # nothing without consent
    assert api.c.put("/portal/api/candidate/text-reminders", json={"phone": "303 555 0142", "agree": False},
                     headers={"X-Portal-Token": tok}).status_code == 422
    assert api.c.put("/portal/api/candidate/text-reminders", json={"phone": "555 0142 99", "agree": True},
                     headers={"X-Portal-Token": tok}).status_code == 422
    on = api("PUT", "/portal/api/candidate/text-reminders", token=tok, json={"phone": "303 555 0142", "agree": True})
    assert on == {"on": True, "phone": "•••-•••-0142"}
    with session_scope() as s:
        assert compliance.has_consent(s, booked["candidate"], "sms_reminders")


def test_one_reminder_without_employer_details(api, booked):
    tok = booked["token"]
    api("PUT", "/portal/api/candidate/text-reminders", token=tok, json={"phone": "303 555 0142", "agree": True})
    sweep(booked["tenant"], "sweep-1")
    sweep(booked["tenant"], "sweep-2")  # the next hour's sweep sees the same interview: no second text
    assert len(FakeSMS.sent) == 1
    msg = FakeSMS.sent[0]
    assert msg["to"] == "+13035550142"
    assert msg["body"].startswith("Summit Talent: reminder of your interview") and "Reply STOP" in msg["body"]
    assert "Orbital" not in msg["body"] and "Platform Engineer" not in msg["body"] and "Priya" not in msg["body"]


def test_a_rescheduled_interview_gets_a_new_reminder(api, booked):
    api("PUT", "/portal/api/candidate/text-reminders", token=booked["token"], json={"phone": "3035550142", "agree": True})
    sweep(booked["tenant"], "sweep-1")
    with session_scope() as s:
        s.get(Interview, booked["interview"]).start_at = utcnow() + timedelta(hours=24, minutes=30)
    sweep(booked["tenant"], "sweep-2")
    assert len(FakeSMS.sent) == 2


def test_stop_reply_and_portal_turn_reminders_off(api, booked):
    tok = booked["token"]
    api("PUT", "/portal/api/candidate/text-reminders", token=tok, json={"phone": "303 555 0142", "agree": True})
    r = api.c.post("/webhooks/sms/twilio", data={"From": "+13035550142", "Body": " stop "})
    assert r.status_code == 200 and "<Response/>" in r.text
    with session_scope() as s:
        c = s.get(Candidate, booked["candidate"])
        assert c.sms_phone is None and not compliance.has_consent(s, c.id, "sms_reminders")
    sweep(booked["tenant"])
    assert FakeSMS.sent == []
    api("PUT", "/portal/api/candidate/text-reminders", token=tok, json={"phone": "303 555 0142", "agree": True})
    assert api("DELETE", "/portal/api/candidate/text-reminders", token=tok) == {"on": False}
    assert not api("GET", "/portal/api/candidate/text-reminders", token=tok)["on"]


def test_off_hides_the_opt_in(api, booked, monkeypatch):
    monkeypatch.setenv("RECRUITOPS_SMS_PROVIDER", "off")
    get_settings.cache_clear()
    assert api("GET", "/portal/api/candidate/text-reminders", token=booked["token"])["offered"] is False
    assert api.c.put("/portal/api/candidate/text-reminders", json={"phone": "3035550142", "agree": True},
                     headers={"X-Portal-Token": booked["token"]}).status_code == 404


def test_twilio_replies_must_be_signed(api, booked, monkeypatch):
    for k, v in {"SMS_PROVIDER": "twilio", "TWILIO_ACCOUNT_SID": "AC-test", "TWILIO_AUTH_TOKEN": "test-token-not-real",
                 "TWILIO_FROM_NUMBER": "+13035550100", "PUBLIC_BASE_URL": "https://recruit.example.com"}.items():
        monkeypatch.setenv(f"RECRUITOPS_{k}", v)
    get_settings.cache_clear()
    form = {"From": "+13035550142", "Body": "STOP"}
    assert api.c.post("/webhooks/sms/twilio", data=form).status_code == 403
    url = "https://recruit.example.com/webhooks/sms/twilio"
    payload = url + "".join(k + form[k] for k in sorted(form))
    sig = base64.b64encode(hmac.new(b"test-token-not-real", payload.encode(), hashlib.sha1).digest()).decode()
    assert verify_twilio_signature(url, form, sig, "test-token-not-real")
    assert api.c.post("/webhooks/sms/twilio", data=form, headers={"X-Twilio-Signature": sig}).status_code == 200


def test_twilio_adapter_sends_and_reports_refusals():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"], seen["body"] = str(request.url), request.content.decode()
        return httpx.Response(201, json={"sid": "SM123"})

    sms = TwilioSMS("AC-test", "tok", "+13035550100", client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert sms.send("+13035550142", "hello") == "SM123"
    assert seen["url"].endswith("/Accounts/AC-test/Messages.json") and "To=%2B13035550142" in seen["body"]
    bad = TwilioSMS("AC-test", "tok", "+1", client=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(400))))
    with pytest.raises(SMSError, match="HTTP 400"):
        bad.send("+13035550142", "hello")
