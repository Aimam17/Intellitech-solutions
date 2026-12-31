"""Features from the workflow overview: nine agents and controls, lifecycle steps 1-12, commercial products,
admin/finance, compliance portal, command center and telemetry."""

from datetime import date, timedelta

import httpx
import pytest
from sqlalchemy import select
from starlette.websockets import WebSocketDisconnect

from recruitops import providers, workforce
from recruitops import queue as q
from recruitops.agents.base import REGISTRY
from recruitops.config import get_settings
from recruitops.db import session_scope
from recruitops.integrations.alerts import Alerts
from recruitops.models import (
    Application,
    CandidateEmbedding,
    FollowUp,
    Interview,
    Job,
    JobStatus,
    Message,
    Placement,
    Submission,
    Task,
    UsageRecord,
    utcnow,
)
from tests.conftest import ADMIN, COORD, LEAD, OWNER, RECRUITER, apply, approve_all, drain, portal_token


def to_interview(api, agency, **kw):
    T = agency["tenant"]
    A = apply(api, agency, **kw)
    for stage in ("screening", "interview"):
        api("POST", f"/tenants/{T}/applications/{A}/move", RECRUITER, json={"stage": stage})
        drain()
        approve_all(api, T)
    with session_scope() as s:
        cand = s.get(Application, A).candidate_id
    return A, cand, portal_token(T, "candidate", cand)


def to_offer(api, agency):
    T = agency["tenant"]
    A, cand, tok = to_interview(api, agency)
    sub = api("POST", f"/tenants/{T}/applications/{A}/submission", RECRUITER,
              json={"summary": "Terraform at scale and production EKS; CKA certified."})
    drain()
    approve_all(api, T)
    api("POST", f"/portal/api/candidate/submissions/{sub['submission_id']}", token=tok, json={"approve": True})
    approve_all(api, T, action="submission.send")
    emp = portal_token(T, "employer_contact", agency["contact"])
    sid = sub["submission_id"]
    api("POST", f"/portal/api/employer/submissions/{sid}/decision", token=emp, json={"decision": "interview", "note": "panel"})
    drain()
    return A, cand, tok, emp, sid


# ============================================================================================ nine agents
def test_every_job_belongs_to_one_of_the_workforce_agents(api, agency):
    assert len(workforce.AGENTS) == 15
    assert {spec.agent for spec in REGISTRY.values()} <= set(workforce.AGENTS)
    original = {"orchestrator", "discovery", "sourcing", "qualification", "assessment", "verification", "communication",
                "interview", "monitoring"}
    assert original <= {spec.agent for spec in REGISTRY.values()}  # the original nine all have work
    with session_scope() as s:  # callers' legacy names are routed to the owning agent
        assert q.enqueue(s, tenant_id=agency["tenant"], type="placement.invoice", bot="billing").bot == "orchestrator"
    rows = api("GET", f"/tenants/{agency['tenant']}/agents", RECRUITER)
    assert [r["agent"] for r in rows] == list(workforce.AGENTS)


def test_pausing_an_agent_holds_its_jobs_and_needs_the_owner(api, agency):
    T = agency["tenant"]
    api("PUT", f"/tenants/{T}/agents/communication", LEAD, json={"paused": True, "reason": "x"}, expect=403)
    api("PUT", f"/tenants/{T}/agents/communication", OWNER, json={"paused": True}, expect=422)  # a reason is required
    api("PUT", f"/tenants/{T}/agents/communication", OWNER, json={"paused": True, "reason": "mail provider outage"})
    apply(api, agency)
    with session_scope() as s:
        waiting = list(s.scalars(select(Job).where(Job.bot == "communication", Job.status == JobStatus.pending)))
    assert waiting  # queued, not lost
    state = {a["agent"]: a for a in api("GET", f"/tenants/{T}/agents", VIEWER_OF(api, T))}
    assert state["communication"]["state"] == "paused"
    api("PUT", f"/tenants/{T}/agents/communication", OWNER, json={"paused": False})
    drain()
    with session_scope() as s:
        assert s.scalar(select(Job).where(Job.id == waiting[0].id)).status == JobStatus.succeeded


def VIEWER_OF(api, T):
    api("PUT", f"/tenants/{T}/members", OWNER, json={"email": "viewer@agency.test", "role": "viewer"})
    return "viewer@agency.test"


def test_an_agent_monthly_cap_pauses_its_model_work(api, agency):
    T = agency["tenant"]
    api("PUT", f"/tenants/{T}/agents/qualification", OWNER, json={"monthly_budget_usd": "0"})
    A = apply(api, agency)
    api("POST", f"/tenants/{T}/applications/{A}/move", RECRUITER, json={"stage": "screening"})
    drain()
    approve_all(api, T)
    with session_scope() as s:
        job = s.scalar(select(Job).where(Job.type == "qualification.extract"))
        assert job.status == JobStatus.pending and "cap" in (job.last_error or "")


def test_dead_letter_alerts_teams_without_personal_data(api, agency, monkeypatch):
    with session_scope() as s:
        q.enqueue(s, tenant_id=agency["tenant"], type="no.such.job", bot="orchestrator",
                  payload={"email": "jordan.rivera@example.com"})
    drain()
    assert Alerts.sent and "dead-lettered" in Alerts.sent[-1]["title"]
    assert "@" not in Alerts.sent[-1]["text"]


# ============================================================================================ lifecycle
def test_agreement_terms_need_owner_approval_and_gate_submissions(api, agency):
    T = agency["tenant"]
    E2 = api("POST", f"/tenants/{T}/employers", RECRUITER, json={"name": "Nimbus Labs"})["id"]
    api("PATCH", f"/tenants/{T}/employers/{E2}", LEAD, json={"fee_percent": 25}, expect=422)
    api("POST", f"/tenants/{T}/employers/{E2}/agreement", LEAD,
        json={"fee_percent": "25", "guarantee_days": 90, "payment_terms_days": 30, "agreement_ref": "X"}, expect=422)
    out = api("POST", f"/tenants/{T}/employers/{E2}/agreement", LEAD,
              json={"fee_percent": "16", "guarantee_days": 60, "payment_terms_days": 15, "agreement_ref": "MSA-9"})
    api("POST", f"/tenants/{T}/approvals/{out['approval_id']}/decision", LEAD, json={"approve": True}, expect=403)
    emp = next(e for e in api("GET", f"/tenants/{T}/employers", RECRUITER) if e["id"] == E2)
    assert emp["agreement_status"] == "proposed" and emp["fee_percent"] != "16.00"
    api("POST", f"/tenants/{T}/approvals/{out['approval_id']}/decision", OWNER, json={"approve": True})
    drain()
    emp = next(e for e in api("GET", f"/tenants/{T}/employers", RECRUITER) if e["id"] == E2)
    assert emp["agreement_status"] == "approved" and float(emp["fee_percent"]) == 16 and emp["agreement_approved_by"] == OWNER


def test_prospects_are_prioritized_from_documented_signals(api, agency):
    from recruitops.integrations.jobboards import FakeJobBoards, Posting

    T = agency["tenant"]
    FakeJobBoards.boards = {
        ("greenhouse", "big"): [Posting("greenhouse_board", str(i), f"Senior DevOps Engineer {i}", None, "Remote")
                                for i in range(5)],
        ("lever", "small"): [Posting("lever", "a", "Software Engineer", None, "Austin, TX")],
    }
    api("PATCH", f"/tenants/{T}/settings", OWNER, json={"watchlist": [
        {"company": "BigCo", "ats": "greenhouse", "token": "big"}, {"company": "SmallCo", "ats": "lever", "token": "small"}]})
    api("POST", f"/tenants/{T}/discovery/scan", RECRUITER)
    drain()
    leads = api("GET", f"/tenants/{T}/leads", RECRUITER)
    assert leads[0]["company"] == "BigCo" and leads[0]["priority_score"] > leads[-1]["priority_score"]
    assert leads[0]["signals"]["open_roles_count"] == 5 and leads[0]["signals"]["seniority"] == 15
    assert set(api("GET", f"/tenants/{T}/discovery/signals", RECRUITER)) == {
        "open_roles", "seniority", "recency", "location_fit", "govcon", "relationship"}


def test_possible_duplicates_are_flagged_and_merged_by_a_person(api, agency):
    T = agency["tenant"]
    a = api("POST", f"/tenants/{T}/candidates", RECRUITER, json={"first_name": "Sam", "last_name": "Lee", "email": "sam@a.test",
                                                                   "phone": "(555) 010-2000", "source": "referral"})
    b = api("POST", f"/tenants/{T}/candidates", RECRUITER, json={"first_name": "Samuel", "last_name": "Lee", "email": "slee@b.test",
                                                                   "phone": "555-010-2000", "source": "referral"})
    assert b["possible_duplicates"] == 1
    assert [d["id"] for d in api("GET", f"/tenants/{T}/candidates/{b['id']}/duplicates", RECRUITER)] == [a["id"]]
    api("POST", f"/tenants/{T}/applications", RECRUITER, json={"requisition_id": agency["req"], "candidate_id": b["id"]})
    api("POST", f"/tenants/{T}/candidates/{a['id']}/merge", RECRUITER, json={"duplicate_id": b["id"], "note": "same phone"}, expect=403)
    out = api("POST", f"/tenants/{T}/candidates/{a['id']}/merge", LEAD, json={"duplicate_id": b["id"], "note": "same person, confirmed"})
    assert out["moved"]["applications"] == 1
    with session_scope() as s:
        assert s.scalar(select(Application).where(Application.requisition_id == agency["req"])).candidate_id == a["id"]
    api("POST", f"/tenants/{T}/candidates/{a['id']}/merge", LEAD, json={"duplicate_id": b["id"], "note": "again!"}, expect=409)


def test_preferences_are_captured_and_shown_next_to_sourcing_matches(api, agency):
    T = agency["tenant"]
    A = apply(api, agency)
    with session_scope() as s:
        cand = s.get(Application, A).candidate_id
    tok = portal_token(T, "candidate", cand)
    api("PUT", "/portal/api/candidate/preferences", token=tok, json={"work_modes": ["anywhere"]}, expect=422)
    api("PUT", "/portal/api/candidate/preferences", token=tok, json={"work_modes": ["remote"], "min_base_salary": 200000})
    with session_scope() as s:
        from recruitops.models import Candidate

        s.get(Candidate, cand).skills_text = "Terraform, Kubernetes, Python"
    job = api("POST", f"/tenants/{T}/requisitions/{agency['req']}/source", RECRUITER)
    drain()
    with session_scope() as s:
        result = s.get(Job, job["job_id"]).result
    me = next(c for c in result["candidates"] if c["candidate_id"] == cand)
    assert any("prefers remote" in n for n in me["preference_notes"])


def test_semantic_search_relates_skills_to_criteria_without_ranking(api, agency, monkeypatch):
    monkeypatch.setenv("RECRUITOPS_EMBEDDING_PROVIDER", "fake")
    monkeypatch.setenv("RECRUITOPS_SEMANTIC_MIN_SIMILARITY", "0.2")
    get_settings.cache_clear()
    T = agency["tenant"]
    c = api("POST", f"/tenants/{T}/candidates", RECRUITER, json={
        "first_name": "Ana", "last_name": "Diaz", "email": "ana@x.test", "source": "referral",
        "headline": "Platform engineer", "skills_text": "Kubernetes in production, infrastructure as code with Terraform"})
    drain()
    with session_scope() as s:
        row = s.get(CandidateEmbedding, c["id"])
        assert row is not None and len(row.embedding) == 1024
    job = api("POST", f"/tenants/{T}/requisitions/{agency['req']}/source", RECRUITER)
    drain()
    with session_scope() as s:
        found = {x["candidate_id"]: x for x in s.get(Job, job["job_id"]).result["candidates"]}
    assert found[c["id"]]["related_criteria"]  # recall from meaning, listed in neutral order (no score field)
    assert "score" not in found[c["id"]] and "similarity" not in found[c["id"]]


def test_candidate_can_reschedule_within_a_limit(api, agency):
    T = agency["tenant"]
    _, cand, tok = to_interview(api, agency)
    me = api("GET", "/portal/api/candidate/me", token=tok)
    itv = next(i for a in me["applications"] for i in a["interviews"] if i["slots"])
    api("POST", f"/portal/api/candidate/interviews/{itv['id']}/book", token=tok, json={"slot": itv["slots"][0]})
    drain()
    with session_scope() as s:
        event = s.get(Interview, itv["id"]).calendar_event_id
    assert event
    api("POST", f"/portal/api/candidate/interviews/{itv['id']}/reschedule", token=tok)
    drain()
    cal = providers.calendar_for(T, get_settings())
    cal._load()
    assert event not in cal.events
    with session_scope() as s:
        i = s.get(Interview, itv["id"])
        assert i.status == "proposed" and i.reschedule_count == 1 and i.proposed_slots
    api("POST", f"/portal/api/candidate/interviews/{itv['id']}/reschedule", token=tok)
    drain()
    out = api("POST", f"/portal/api/candidate/interviews/{itv['id']}/reschedule", token=tok)
    assert out == {"handed_to_coordinator": True}


def test_offer_terms_and_candidate_acceptance_before_placement(api, agency):
    T = agency["tenant"]
    A, cand, tok, emp, sid = to_offer(api, agency)
    api("POST", f"/portal/api/employer/submissions/{sid}/decision", token=emp, json={"decision": "offer", "note": "yes"}, expect=422)
    api("POST", f"/portal/api/employer/submissions/{sid}/decision", token=emp,
        json={"decision": "offer", "note": "Panel approved", "base_salary": 180000, "start_date": "2027-03-01"})
    drain()
    with session_scope() as s:
        assert s.scalar(select(Message).where(Message.purpose == "offer_received")).status == "sent"
    body = {"base_salary": 180000, "start_date": "2027-03-01", "employer_decision_note": "Offer accepted"}
    api("POST", f"/tenants/{T}/applications/{A}/placement", RECRUITER, json=body, expect=409)
    api("POST", f"/portal/api/candidate/offers/{sid}", token=tok, json={"accept": True})
    api("POST", f"/portal/api/candidate/offers/{sid}", token=tok, json={"accept": False}, expect=409)
    api("POST", f"/tenants/{T}/applications/{A}/placement", RECRUITER, json={**body, "fee_percent": "30"}, expect=422)
    pl = api("POST", f"/tenants/{T}/applications/{A}/placement", RECRUITER, json=body)
    assert pl["fee_amount"] == "32400.00"  # the approved 18% agreement


def test_retention_check_ins_and_satisfaction(api, agency):
    T = agency["tenant"]
    A, cand, tok, emp, sid = to_offer(api, agency)
    api("POST", f"/portal/api/employer/submissions/{sid}/decision", token=emp,
        json={"decision": "offer", "note": "okay", "base_salary": 150000, "start_date": (date.today() - timedelta(days=31)).isoformat()})
    api("POST", f"/portal/api/candidate/offers/{sid}", token=tok, json={"accept": True})
    pl = api("POST", f"/tenants/{T}/applications/{A}/placement", RECRUITER,
             json={"base_salary": 150000, "start_date": (date.today() - timedelta(days=31)).isoformat(),
                   "employer_decision_note": "Offer accepted"})
    with session_scope() as s:
        q.enqueue(s, tenant_id=T, type="followup.sweep", bot="communication", idempotency_key="sweep-1")
    drain()
    with session_scope() as s:
        assert [f.milestone for f in s.scalars(select(FollowUp))] == ["day30"]
        assert s.scalar(select(Message).where(Message.purpose == "retention_checkin")).status == "sent"
    me = api("GET", "/portal/api/candidate/me", token=tok)
    assert me["feedback_due"][0]["milestone"] == "day30"
    api("POST", "/portal/api/candidate/feedback", token=tok, json={"placement_id": pl["placement_id"], "score": 5})
    api("POST", "/portal/api/candidate/feedback", token=tok, json={"placement_id": pl["placement_id"], "score": 4}, expect=409)
    api("POST", "/portal/api/employer/feedback", token=emp,
        json={"placement_id": pl["placement_id"], "score": 2, "still_employed": False, "comment": "left"})
    with session_scope() as s:
        assert s.scalar(select(Task).where(Task.kind == "retention_risk"))
    stats = api("GET", f"/tenants/{T}/analytics", OWNER)
    assert stats["satisfaction"]["candidate"]["average"] == 5.0 and stats["satisfaction"]["employer"]["responses"] == 1
    with session_scope() as s:  # the sweep never repeats a milestone
        q.enqueue(s, tenant_id=T, type="followup.sweep", bot="communication", idempotency_key="sweep-2")
    drain()
    with session_scope() as s:
        assert len(list(s.scalars(select(FollowUp)))) == 1


def test_unanswered_outreach_gets_one_reviewed_follow_up(api, agency):
    T = agency["tenant"]
    c = api("POST", f"/tenants/{T}/candidates", RECRUITER, json={"first_name": "Kim", "last_name": "Park", "email": "kim@x.test",
                                                                   "source": "referral"})
    api("POST", f"/tenants/{T}/applications", RECRUITER, json={"requisition_id": agency["req"], "candidate_id": c["id"]})
    with session_scope() as s:
        a = s.scalar(select(Application).where(Application.candidate_id == c["id"]))
        a.stage = "contacted"
        s.add(Message(tenant_id=T, candidate_id=c["id"], direction="out", purpose="first_outreach", to_address="kim@x.test",
                      subject="hi", body="hi", status="sent", drafted_by="agent:communication",
                      sent_at=utcnow() - timedelta(days=6)))
        q.enqueue(s, tenant_id=T, type="communication.follow_up_sweep", bot="communication", idempotency_key="f1")
    drain()
    pending = [a for a in api("GET", f"/tenants/{T}/approvals", RECRUITER) if a["action"] == "message.follow_up"]
    assert len(pending) == 1 and "Following up" in pending[0]["message"]["body"]


def test_employer_submits_a_job_as_a_draft(api, agency):
    T = agency["tenant"]
    emp = portal_token(T, "employer_contact", agency["contact"])
    out = api("POST", "/portal/api/employer/requisitions", token=emp,
              json={"title": "Staff SRE", "description": "Required: Kubernetes in production. Required: Terraform. " * 2})
    drain()
    req = api("GET", f"/tenants/{T}/requisitions/{out['id']}", RECRUITER)
    assert req["status"] == "draft" and req["source"] == "employer_portal" and req["criteria"]
    assert api("GET", "/portal/api/employer/requisitions", token=emp)[0]["id"] == out["id"]


# ============================================================================================ commercial
def test_per_use_products_are_metered_once_and_billed_monthly(api, agency):
    T = agency["tenant"]  # professional plan (SaaS)
    api("PUT", f"/platform/tenants/{T}/commercial", OWNER, json={"unit_prices": {"talentverify": "60"}}, expect=403)
    api("PUT", f"/platform/tenants/{T}/commercial", ADMIN, json={"unit_prices": {"talentverify": "10"}}, expect=422)
    api("PUT", f"/platform/tenants/{T}/commercial", ADMIN, json={"unit_prices": {"talentverify": "60"}})
    A = apply(api, agency)
    with session_scope() as s:
        cand = s.get(Application, A).candidate_id
    api("POST", f"/tenants/{T}/candidates/{cand}/consents", RECRUITER,
        json={"purpose": "verification", "granted": True, "note": "agreed on a call 2026-12-20"})
    api("POST", f"/tenants/{T}/verifications", RECRUITER,
        json={"candidate_id": cand, "kind": "certification", "claim": {"name": "CKA"}})
    drain()
    with session_scope() as s:
        rows = list(s.scalars(select(UsageRecord)))
        assert [(r.product, str(r.unit_price)) for r in rows] == [("talentverify", "60.00")]
        period = rows[0].period
        from recruitops.models import Tenant

        s.get(Tenant, T).stripe_customer_id = "cus_test"
        q.enqueue(s, tenant_id=T, type="billing.report_usage", bot="orchestrator", payload={"period": period},
                  idempotency_key="u1")
    drain()
    billed = providers.billing_for(get_settings()).items
    assert list(billed.values())[0]["amount"] == "60.00"
    assert api("GET", f"/tenants/{T}/usage", OWNER, params={"period": period})["reported"] is True


def test_govtalent_addon_unlocks_government_contracting(api):
    T = api("POST", "/tenants", ADMIN, json={"name": "Small", "slug": "small", "plan": "starter", "owner_email": OWNER})["id"]
    api("POST", f"/tenants/{T}/lcats", OWNER, json={"contract": "C", "code": "SE2", "title": "Engineer II"}, expect=402)
    api("PUT", f"/platform/tenants/{T}/commercial", ADMIN, json={"addons": ["govtalent"]})
    api("POST", f"/tenants/{T}/lcats", OWNER, json={"contract": "C", "code": "SE2", "title": "Engineer II"})


def test_careerai_is_off_by_default_and_kept_apart_from_recruiting(api, agency, monkeypatch):
    T = agency["tenant"]
    A = apply(api, agency)
    with session_scope() as s:
        cand = s.get(Application, A).candidate_id
    tok = portal_token(T, "candidate", cand)
    assert api("GET", "/portal/api/candidate/career", token=tok)["enabled"] is False
    api("POST", "/portal/api/candidate/career/checkout", token=tok, json={"tier": "basic"}, expect=404)
    monkeypatch.setenv("RECRUITOPS_CAREERAI_ENABLED", "true")
    get_settings.cache_clear()
    api("PATCH", f"/tenants/{T}/settings", OWNER, json={"careerai_enabled": True})
    api("POST", "/portal/api/candidate/career/resume-feedback", token=tok, expect=402)
    api("POST", "/portal/api/candidate/career/checkout", token=tok, json={"tier": "plus"})
    with session_scope() as s:
        from recruitops.models import CareerSubscription

        sub = s.scalar(select(CareerSubscription))
        sub.status = "active"  # as the Stripe webhook does
    api("POST", "/portal/api/candidate/career/resume-feedback", token=tok)
    drain()
    career = api("GET", "/portal/api/candidate/career", token=tok)
    assert career["subscription"]["feedback"][0]["suggestions"]
    staff_view = str(api("GET", f"/tenants/{T}/candidates/{cand}", RECRUITER)) + str(api("GET", f"/tenants/{T}/applications/{A}", RECRUITER))
    assert "career" not in staff_view.lower() and "suggestion" not in staff_view.lower()
    with session_scope() as s:
        assert s.get(Application, A).ai_involved is False  # advice to a subscriber never touches an application


# ============================================================================================ finance & compliance
def test_expenses_and_finance_report_with_planning_figures(api, agency):
    T = agency["tenant"]
    api("POST", f"/tenants/{T}/expenses", RECRUITER, json={"spent_on": "2026-12-01", "category": "cloud", "vendor": "AWS",
                                                           "amount": "410.25"}, expect=403)
    api("POST", f"/tenants/{T}/expenses", LEAD, json={"spent_on": "2026-12-01", "category": "rocketry", "vendor": "X",
                                                      "amount": "1"}, expect=422)
    api("POST", f"/tenants/{T}/expenses", LEAD, json={"spent_on": "2026-12-01", "category": "cloud", "vendor": "AWS",
                                                      "amount": "410.25", "recurring": True})
    rep = api("GET", f"/tenants/{T}/finance/report", LEAD, params={"year": 2026})
    dec = next(m for m in rep["months"] if m["month"] == "2026-12")
    assert dec["by_category"]["cloud"] == "410.25"
    assert rep["planning"]["scenarios"]["base"]["revenue"] == 720000 and "not validated" in rep["planning"]["note"]
    assert api("GET", "/platform/finance", ADMIN)["saas"]["clients_by_plan"] == {"scale": 1}


def test_access_review_needs_a_decision_for_everyone(api, agency):
    T = agency["tenant"]
    api("POST", f"/tenants/{T}/compliance/access-reviews", RECRUITER, expect=403)
    r = api("POST", f"/tenants/{T}/compliance/access-reviews", LEAD)  # lead is a compliance officer
    emails = [i["email"] for i in r["items"]]
    api("POST", f"/tenants/{T}/compliance/access-reviews/{r['id']}/complete", LEAD,
        json={"decisions": [{"email": e, "decision": "keep"} for e in emails[:-1]]}, expect=422)
    decisions = [{"email": e, "decision": "revoke" if e == COORD else "keep"} for e in emails]
    api("POST", f"/tenants/{T}/compliance/access-reviews/{r['id']}/complete", LEAD,
        json={"decisions": [{**d, "decision": "revoke"} if d["email"] == LEAD else d for d in decisions]}, expect=403)
    out = api("POST", f"/tenants/{T}/compliance/access-reviews/{r['id']}/complete", LEAD, json={"decisions": decisions})
    assert out["revoked"] == 1
    assert COORD not in [m["email"] for m in api("GET", f"/tenants/{T}/members", OWNER)]
    assert api("GET", f"/tenants/{T}/compliance/overview", LEAD)["access_review"]["last"]["status"] == "completed"


def test_daily_report_escalates_stale_approvals_and_access_reviews(api, agency):
    T = agency["tenant"]
    apply(api, agency, email="new.person@example.com")
    with session_scope() as s:
        from recruitops.models import Approval

        for a in s.scalars(select(Approval)):
            a.created_at = utcnow() - timedelta(hours=30)
        q.enqueue(s, tenant_id=T, type="monitoring.daily", bot="monitoring", idempotency_key="d1")
    drain()
    with session_scope() as s:
        result = s.scalar(select(Job).where(Job.type == "monitoring.daily")).result
        kinds = {t.kind for t in s.scalars(select(Task))}
    assert result["access_review_due"] is True and "access_review" in kinds
    if result["stale_approvals"]:
        assert any("daily check" in a["title"] for a in Alerts.sent)


# ============================================================================================ command center & telemetry
def test_command_center_snapshot_and_websocket(api, agency):
    T = agency["tenant"]
    snap = api("GET", f"/tenants/{T}/command-center", RECRUITER)
    assert len(snap["agents"]) == 15 and {"from": "orchestrator", "to": "discovery"} in snap["edges"]
    assert "@" not in str(snap["activity"])
    with api.c.websocket_connect(f"/tenants/{T}/ws/command-center", headers={"X-User-Email": RECRUITER}) as ws:
        assert len(ws.receive_json()["agents"]) == 15
    with pytest.raises(WebSocketDisconnect):  # not a member: the socket is closed
        with api.c.websocket_connect(f"/tenants/{T}/ws/command-center", headers={"X-User-Email": "stranger@x.test"}) as ws:
            ws.receive_json()


def test_metrics_endpoint_is_token_protected(api, agency, monkeypatch):
    api("GET", "/metrics", expect=404)
    monkeypatch.setenv("RECRUITOPS_METRICS_TOKEN", "t" * 32)
    get_settings.cache_clear()
    api("GET", "/metrics", headers={"Authorization": "Bearer wrong"}, expect=401)
    apply(api, agency)
    body = api("GET", "/metrics", headers={"Authorization": "Bearer " + "t" * 32}).text
    assert "recruitops_jobs_total" in body and "recruitops_approvals_pending" in body and "example.com" not in body


# ============================================================================================ ATS adapters
def test_lever_and_bullhorn_submissions():
    from recruitops.integrations.ats import BullhornATS, LeverATS, SubmissionPackage

    pkg = SubmissionPackage("Jordan", "Rivera", "j@x.test", None, "Platform engineer", "cv.txt", b"cv", "summary", "123")
    seen = []

    def lever(req: httpx.Request):
        seen.append(req)
        return httpx.Response(200, json={"data": {"id": "opp-1"}})

    out = LeverATS(api_key="k", perform_as="u1", client=httpx.Client(transport=httpx.MockTransport(lever))).submit(pkg, "key")
    assert out == {"opportunity_id": "opp-1"}
    assert seen[0].url.path == "/v1/opportunities" and seen[0].url.params["perform_as"] == "u1"
    assert b'name="resumeFile"' in seen[0].content and b"agency" in seen[0].content

    calls = []

    def bullhorn(req: httpx.Request):
        calls.append((req.method, req.url.path))
        if req.url.path.endswith("/oauth/token"):
            return httpx.Response(200, json={"access_token": "a", "refresh_token": "r2"})
        if req.url.path.endswith("/login"):
            return httpx.Response(200, json={"BhRestToken": "bh", "restUrl": "https://rest9.example/rest-services/c1/"})
        assert req.headers["BhRestToken"] == "bh"
        return httpx.Response(200, json={"changedEntityId": 77})

    bh = BullhornATS(client_id="c", client_secret="s", refresh_token="r", token_url="https://auth.example/oauth/token",
                     login_url="https://rest.example/rest-services/login",
                     client=httpx.Client(transport=httpx.MockTransport(bullhorn)))
    assert bh.submit(pkg, "key") == {"candidate_id": 77, "submission_id": 77}
    assert ("PUT", "/rest-services/c1/entity/JobSubmission") in calls and bh.refresh_token == "r2"


def test_status_updates_keep_the_candidate_informed(api, agency):
    to_offer(api, agency)
    with session_scope() as s:
        texts = [m.body for m in s.scalars(select(Message).where(Message.purpose == "status_update",
                                                                 Message.candidate_id.is_not(None)))]
    assert any("presented your application" in t for t in texts)
    assert any("would like to interview you" in t for t in texts)
    with session_scope() as s:
        assert s.scalar(select(Submission)).status == "employer_interview"
        assert not list(s.scalars(select(Placement)))


def test_launch_gates_report_what_is_missing(api, agency):
    T = agency["tenant"]
    api("GET", f"/tenants/{T}/launch-readiness", LEAD, expect=403)
    report = api("GET", f"/tenants/{T}/launch-readiness", OWNER)
    gates = {g["gate"]: g for g in report["gates"]}
    assert report["ready"] is False and not gates["pilot_employers"]["ok"] and "1 employer" in gates["pilot_employers"]["detail"]
    assert gates["human_approvals"]["ok"] and gates["tenant_isolation"]["ok"]
    api("PUT", f"/tenants/{T}/launch/counsel-review", OWNER, json={"topic": "astrology", "reviewed_on": "2026-12-01",
                                                                    "reviewer": "x y z"}, expect=422)
    for topic in ("employment_discrimination", "ada", "fcra", "nyc_ll144", "privacy", "agency_licensing"):
        api("PUT", f"/tenants/{T}/launch/counsel-review", OWNER,
            json={"topic": topic, "reviewed_on": "2026-12-01", "reviewer": "A. Counsel, Example LLP"})
    gates = {g["gate"]: g for g in api("GET", f"/tenants/{T}/launch-readiness", OWNER)["gates"]}
    assert gates["counsel_review"]["ok"]
    from recruitops import admin

    assert admin.main(["launch-check", "--agency", "summit"]) == 1
