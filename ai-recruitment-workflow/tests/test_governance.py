"""Governance: policy table, redaction, evidence guardrails, NYC timing, bias monitoring, deletion, FCRA."""

import io
from datetime import date, timedelta

import pytest
from sqlalchemy import select

from recruitops import compliance, policy
from recruitops.config import get_settings
from recruitops.db import session_scope
from recruitops.integrations.llm import FakeLLM
from recruitops.models import (
    Application,
    Candidate,
    DemographicResponse,
    Document,
    EvidenceReport,
    Job,
    JobStatus,
    StageEvent,
    Suppression,
)
from recruitops.redact import criterion_problem, normalize, quote_in, redact_text
from tests.conftest import LEAD, OWNER, RECRUITER, RESUME, apply, approve_all, drain, portal_token


def _pdf(text: str) -> bytes:
    from pypdf import PdfWriter

    w = PdfWriter()
    w.add_blank_page(width=200, height=200)
    w.add_metadata({"/Title": text})
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


# ------------------------------------------------------------------------------------------ policy
@pytest.mark.parametrize("action", ["candidate.rank", "candidate.infer_protected", "candidate.infer_deception",
                                    "clearance.infer", "sourcing.scrape", "application.auto_reject"])
def test_forbidden_actions_are_never_executable(action):
    d = policy.decide(action, get_settings())
    assert d.mode == policy.Mode.FORBIDDEN and not d.agent_may_execute


@pytest.mark.parametrize("action", ["application.advance", "application.reject", "assessment.score",
                                    "employer.select", "clearance.verify"])
def test_hiring_decisions_are_human_only(action):
    assert policy.decide(action, get_settings()).mode == policy.Mode.HUMAN_ONLY


def test_unknown_actions_fail_closed_and_outreach_needs_a_person():
    s = get_settings()
    assert policy.decide("something.new", s).mode == policy.Mode.APPROVAL
    assert policy.decide("something.new", s).required_role == "lead"
    assert policy.decide("message.first_outreach", s).mode == policy.Mode.APPROVAL
    assert policy.decide("message.transactional", s, engaged=False).mode == policy.Mode.APPROVAL
    assert policy.decide("message.transactional", s, engaged=True).mode == policy.Mode.AUTOMATIC


# ------------------------------------------------------------------------------------------ redaction & guardrails
def test_redaction_removes_identity_and_proxies_for_protected_traits():
    text = redact_text(RESUME + "\nShe/her. Age 52. Date of birth: 03/04/1974. Married, two children.\n", ["Jordan", "Rivera"])
    for gone in ("Jordan", "Rivera", "jordan.rivera@example.com", "201-3344", "Elm Street", "80202", "2015",
                 "She/her", "Age 52", "03/04/1974", "Married"):
        assert gone not in text, gone
    assert "Terraform" in text and "Kubernetes" in text


def test_criteria_screen_for_proxies():
    assert criterion_problem("5+ years of Terraform") is None
    for bad in ("Digital native", "Recent graduate", "Must be under 40", "Native English speaker", "No gaps in employment"):
        assert criterion_problem(bad), bad


def test_fabricated_quotes_are_dropped(monkeypatch):
    llm = FakeLLM()
    criteria = [{"id": "c1", "text": "Terraform", "kind": "required", "category": "skill"},
                {"id": "c2", "text": "Go programming", "kind": "required", "category": "skill"}]
    monkeypatch.setattr(FakeLLM, "_evidence", lambda self, c, d: {"items": [
        {"criterion_id": "c1", "status": "evidence_found", "quotes": ["Built Terraform modules for 40 AWS accounts"]},
        {"criterion_id": "c2", "status": "evidence_found", "quotes": ["Wrote high-throughput services in Go"]},
        {"criterion_id": "c9", "status": "evidence_found", "quotes": ["anything"]},
        {"criterion_id": "c1", "status": "evidence_found", "quotes": [], "rank": 1}], "interview_topics": []})
    result = llm.extract_evidence(criteria, "- Built Terraform modules for 40 AWS accounts using AWS Organizations.")
    by = {i.criterion_id: i for i in result.items}
    assert set(by) == {"c1", "c2"}
    assert by["c1"].status == "evidence_found"
    assert by["c2"].status == "unclear" and by["c2"].quotes == []  # quote not in the document → no evidence
    assert result.dropped_quotes == 1
    assert quote_in("built terraform  modules", normalize("- Built Terraform\n modules for 40"))


def test_outreach_never_mentions_protected_traits(monkeypatch):
    llm = FakeLLM()
    monkeypatch.setattr(FakeLLM, "_outreach", lambda self, ctx: {"subject": "Hi", "body": "As a young woman in tech you'd love it"},
                        raising=False)
    draft = llm.draft_outreach({"first_name": "Sam", "role": "Platform Engineer", "agency": "Summit", "sender_name": "Alex",
                                "skills": "Terraform"})
    assert "woman" not in draft.body.lower() and "young" not in draft.body.lower()


# ------------------------------------------------------------------------------------------ timing & jurisdictions
def test_nyc_ai_review_waits_ten_business_days_after_notice(api, agency):
    T = agency["tenant"]
    api("PUT", f"/tenants/{T}/requisitions/{agency['req']}/criteria", RECRUITER,
        json={"criteria": [{"text": "Terraform", "kind": "required"}]})
    with session_scope() as s:
        from recruitops.models import Requisition

        s.get(Requisition, agency["req"]).jurisdictions = ["NYC"]
    api("POST", f"/tenants/{T}/requisitions/{agency['req']}/approve-criteria", RECRUITER, json={"assessment_ids": []})
    A = apply(api, agency)
    api("POST", f"/tenants/{T}/applications/{A}/move", RECRUITER, json={"stage": "screening"})
    from recruitops.worker import run_until_idle

    for _ in range(5):
        run_until_idle()
        approve_all(api, T)
    with session_scope() as s:
        app = s.get(Application, A)
        assert app.notice_sent_at is not None
        assert app.ai_review_allowed_from >= compliance.business_days_after(date.today(), 10)
        assert s.scalar(select(EvidenceReport)) is None  # not yet
        job = s.scalar(select(Job).where(Job.type == "qualification.extract"))
        assert job.status in (JobStatus.pending, JobStatus.failed) and "notice" in (job.last_error or "").lower()


def test_business_days_skip_weekends():
    assert compliance.business_days_after(date(2026, 12, 18), 1) == date(2026, 12, 21)  # Friday → Monday
    assert compliance.business_days_after(date(2026, 12, 21), 10) == date(2027, 1, 4)


# ------------------------------------------------------------------------------------------ bias monitoring
def test_impact_ratios_and_access(api, agency):
    T = agency["tenant"]
    with session_scope() as s:
        for i in range(40):
            c = Candidate(tenant_id=T, first_name="C", last_name=str(i), email=f"c{i}@example.com", source="applied")
            s.add(c)
            s.flush()
            sex = "female" if i % 2 else "male"
            advanced = (i % 2 == 0) or (i % 8 == 1)  # men advance 20/20, women 5/20
            a = Application(tenant_id=T, requisition_id=agency["req"], candidate_id=c.id,
                            stage="interview" if advanced else "rejected", created_by="t")
            s.add(a)
            s.flush()
            s.add(StageEvent(tenant_id=T, application_id=a.id, from_stage=None, to_stage="screening", actor="t"))
            s.add(StageEvent(tenant_id=T, application_id=a.id, from_stage="screening",
                             to_stage="interview" if advanced else "rejected", actor="t"))
            s.add(DemographicResponse(tenant_id=T, candidate_id=c.id, sex=sex, race_ethnicity="decline"))
    api("GET", f"/tenants/{T}/compliance/bias-report", RECRUITER, expect=403)
    report = api("GET", f"/tenants/{T}/compliance/bias-report", LEAD)
    sex = report["categories"]["sex"]["groups"]
    assert sex["female"]["impact_ratio"] == pytest.approx(0.25, abs=0.01)
    assert compliance.low_impact_ratios(report, 0.8)
    # The daily monitor raises a task for a compliance officer.
    from recruitops import queue as q

    with session_scope() as s:
        q.enqueue(s, tenant_id=T, type="monitoring.daily", bot="monitoring")
    drain()
    assert any(t["kind"] == "bias_review" for t in api("GET", f"/tenants/{T}/tasks", LEAD))


def test_demographics_never_reach_recruiter_views(api, agency):
    T = agency["tenant"]
    A = apply(api, agency)
    with session_scope() as s:
        cid = s.get(Application, A).candidate_id
    tok = portal_token(T, "candidate", cid)
    api("POST", "/portal/api/candidate/self-id", token=tok, json={"sex": "female", "race_ethnicity": "Asian"})
    view = str(api("GET", f"/tenants/{T}/candidates/{cid}", RECRUITER)) + str(api("GET", f"/tenants/{T}/applications/{A}", RECRUITER))
    assert "female" not in view and "Asian" not in view


# ------------------------------------------------------------------------------------------ candidate rights
def test_deletion_request_anonymizes_and_suppresses(api, agency):
    T = agency["tenant"]
    A = apply(api, agency)
    with session_scope() as s:
        cid = s.get(Application, A).candidate_id
    tok = portal_token(T, "candidate", cid)
    export = api("GET", "/portal/api/candidate/export", token=tok)
    assert "jordan.rivera@example.com" in str(export)
    rid = api("POST", "/portal/api/candidate/requests", token=tok, json={"kind": "deletion"})["id"]
    api("POST", f"/tenants/{T}/compliance/data-requests/{rid}/resolve", LEAD,
        json={"status": "completed", "resolution": "Deleted; audit record retained as required."})
    with session_scope() as s:
        c = s.get(Candidate, cid)
        assert c.anonymized_at and c.email != "jordan.rivera@example.com"
        assert s.scalar(select(Document).where(Document.candidate_id == cid)) is None
        assert s.scalar(select(Suppression)) is not None
    api("GET", "/portal/api/candidate/me", token=tok, expect=401)
    api("POST", f"/tenants/{T}/candidates", RECRUITER, expect=409,
        json={"first_name": "J", "last_name": "R", "email": "jordan.rivera@example.com", "source": "referral"})


def test_withdrawing_consent_withdraws_open_applications(api, agency):
    T = agency["tenant"]
    A = apply(api, agency)
    with session_scope() as s:
        cid = s.get(Application, A).candidate_id
    tok = portal_token(T, "candidate", cid)
    api("POST", "/portal/api/candidate/consents", token=tok, json={"purpose": "processing", "granted": False})
    assert api("GET", f"/tenants/{T}/applications/{A}", RECRUITER)["stage"] == "withdrawn"


def test_fcra_authorization_must_be_signed_by_the_candidate(api, agency):
    T = agency["tenant"]
    A = apply(api, agency)
    with session_scope() as s:
        cid = s.get(Application, A).candidate_id
    api("POST", f"/tenants/{T}/candidates/{cid}/consents", RECRUITER, expect=422,
        json={"purpose": "background_check", "granted": True, "note": "said yes on the phone"})
    tok = portal_token(T, "candidate", cid)
    api("POST", "/portal/api/candidate/consents", token=tok, expect=422,
        json={"purpose": "background_check", "granted": True, "signature": "J R"})
    api("POST", "/portal/api/candidate/consents", token=tok,
        json={"purpose": "background_check", "granted": True, "signature": "Jordan Rivera"})
    v = api("POST", f"/tenants/{T}/verifications", RECRUITER,
            json={"candidate_id": cid, "kind": "employment", "claim": {"employer": "MISMATCH Acme"}, "is_consumer_report": True})
    drain()
    api("POST", f"/tenants/{T}/verifications/{v['id']}/adverse-action", LEAD, params={"stage": "final"}, expect=409)
    api("POST", f"/tenants/{T}/verifications/{v['id']}/adverse-action", RECRUITER, params={"stage": "pre_adverse"}, expect=403)
    api("POST", f"/tenants/{T}/verifications/{v['id']}/adverse-action", LEAD, params={"stage": "pre_adverse"}, expect=422)
    files = {"report": ("report.pdf", io.BytesIO(_pdf("Consumer report")), "application/pdf"),
             "summary_of_rights": ("summary-of-rights.pdf", io.BytesIO(_pdf("Summary of rights")), "application/pdf")}
    api("POST", f"/tenants/{T}/verifications/{v['id']}/adverse-action", LEAD, params={"stage": "pre_adverse"}, files=files)
    drain()
    approve_all(api, T)
    api("POST", f"/tenants/{T}/verifications/{v['id']}/adverse-action", LEAD, params={"stage": "final"}, expect=409)
    # The candidate gets both documents through the portal, and the notice points there.
    me = api("GET", "/portal/api/candidate/me", token=tok)
    assert sorted(d["kind"] for d in me["documents_for_you"]) == ["consumer_report", "rights_summary"]
    got = api("GET", f"/portal/api/candidate/documents/{me['documents_for_you'][0]['id']}", token=tok)
    assert got.content.startswith(b"%PDF")
    with session_scope() as s:
        from recruitops.models import Message

        notice = s.scalar(select(Message).where(Message.purpose == "fcra_pre_adverse"))
        assert notice.status == "sent" and "/portal/candidate#t=" in notice.body


def test_clearance_is_only_recorded_by_a_lead(api, agency):
    T = agency["tenant"]
    cid = api("POST", f"/tenants/{T}/candidates", RECRUITER,
              json={"first_name": "A", "last_name": "B", "email": "ab@example.com", "source": "referral",
                    "clearance_stated": "TS/SCI"})["id"]
    body = {"level": "TS/SCI", "verified_on": str(date.today()), "method": "Confirmed by sponsoring FSO"}
    api("POST", f"/tenants/{T}/candidates/{cid}/clearance", RECRUITER, json=body, expect=403)
    api("POST", f"/tenants/{T}/candidates/{cid}/clearance", LEAD, json=body)


def test_retention_sweep_anonymizes_stale_candidates(api, agency):
    T = agency["tenant"]
    from recruitops import queue as q
    from recruitops.models import utcnow

    with session_scope() as s:
        c = Candidate(tenant_id=T, first_name="Old", last_name="Record", email="old@example.com", source="referral",
                      last_activity_at=utcnow() - timedelta(days=get_settings().candidate_retention_days + 5))
        s.add(c)
        s.flush()
        cid = c.id
        q.enqueue(s, tenant_id=T, type="compliance.retention_sweep", bot="compliance")
    drain()
    with session_scope() as s:
        assert s.get(Candidate, cid).anonymized_at is not None
    _ = OWNER
