"""Recruiting workflow end to end and the gates in the pipeline."""

from sqlalchemy import select

from recruitops.db import session_scope
from recruitops.integrations.ats import FakeGreenhouse
from recruitops.models import Application, EvidenceReport, Message, NoticeRecord, StageEvent
from tests.conftest import COORD, LEAD, RECRUITER, apply, approve_all, drain, portal_token


def test_demo_runs_end_to_end(tmp_path, monkeypatch):
    from recruitops import demo

    assert demo.main() == 0


def test_intake_drafts_criteria_but_a_person_must_approve(api, agency):
    T = agency["tenant"]
    r = api("GET", f"/tenants/{T}/requisitions/{agency['req']}", RECRUITER)
    texts = [c["text"] for c in r["criteria"]]
    assert "Terraform for infrastructure as code" in texts
    assert r["criteria_approved_by"] == RECRUITER
    # Editing criteria resets the approval and closes AI review until someone approves again.
    api("PUT", f"/tenants/{T}/requisitions/{agency['req']}/criteria", RECRUITER,
        json={"criteria": [{"text": "Terraform", "kind": "required"}]})
    assert api("GET", f"/tenants/{T}/requisitions/{agency['req']}", RECRUITER)["criteria_approved_by"] is None


def test_criteria_that_are_not_job_related_are_refused(api, agency):
    T = agency["tenant"]
    for bad in ("Recent graduate (graduated within 3 years)", "Native English speaker", "Under 35", "Must be a culture fit"):
        api("PUT", f"/tenants/{T}/requisitions/{agency['req']}/criteria", RECRUITER, expect=422,
            json={"criteria": [{"text": bad, "kind": "required"}]})


def test_screening_sends_notice_then_extracts_verbatim_evidence(api, agency, monkeypatch):
    from recruitops.integrations.llm import FakeLLM

    seen = []
    original = FakeLLM._evidence
    monkeypatch.setattr(FakeLLM, "_evidence", lambda self, criteria, document: seen.append(document) or original(self, criteria, document))
    T = agency["tenant"]
    A = apply(api, agency)
    api("POST", f"/tenants/{T}/applications/{A}/move", RECRUITER, json={"stage": "screening"})
    drain()
    approve_all(api, T)
    with session_scope() as s:
        assert s.scalar(select(NoticeRecord).where(NoticeRecord.kind == "ai_use")) is not None
        report = s.scalar(select(EvidenceReport))
        assert s.get(Application, A).ai_involved
    assert len(seen) == 1
    sent = seen[0]
    # Redaction ran before the model saw anything: contact details, address, ZIP, name and graduation year are gone.
    for pii in ("jordan.rivera@example.com", "201-3344", "Elm Street", "80202", "Jordan", "2015"):
        assert pii not in sent, pii
    found = [i for i in report.items if i["status"] == "evidence_found"]
    assert found
    flat = " ".join(sent.split()).lower()
    for item in found:
        for q in item["quotes"]:
            assert " ".join(q.split()).lower() in flat  # every quote exists verbatim in what the model was given
    # Python is required but absent: reported as not found, never invented.
    assert "not_found_in_documents" in {i["status"] for i in report.items}


def test_human_only_review_never_reaches_the_model(api, agency):
    T = agency["tenant"]
    A = apply(api, agency, human_only_review="true")
    api("POST", f"/tenants/{T}/applications/{A}/move", RECRUITER, json={"stage": "screening"})
    drain()
    approve_all(api, T)
    with session_scope() as s:
        assert s.scalar(select(EvidenceReport)) is None
        assert not s.get(Application, A).ai_involved


def test_pipeline_gates(api, agency):
    T = agency["tenant"]
    A = apply(api, agency)
    # Cannot skip straight to submitted or placed.
    api("POST", f"/tenants/{T}/applications/{A}/move", RECRUITER, json={"stage": "submitted"}, expect=409)
    api("POST", f"/tenants/{T}/applications/{A}/move", RECRUITER, json={"stage": "placed"}, expect=409)
    # Rejection needs a documented reason from the list.
    api("POST", f"/tenants/{T}/applications/{A}/move", RECRUITER, json={"stage": "rejected"}, expect=409)
    api("POST", f"/tenants/{T}/applications/{A}/move", RECRUITER, json={"stage": "rejected", "reason": "vibes"}, expect=409)
    # Coordinators cannot move candidates; recruiters can.
    api("POST", f"/tenants/{T}/applications/{A}/move", COORD, json={"stage": "screening"}, expect=403)
    api("POST", f"/tenants/{T}/applications/{A}/move", RECRUITER,
        json={"stage": "rejected", "reason": "missing_required_qualification", "note": "No Kubernetes production work."})
    with session_scope() as s:
        assert [e.to_stage for e in s.scalars(select(StageEvent).where(StageEvent.application_id == A)
                                              .order_by(StageEvent.created_at))] == ["interested", "rejected"]


def test_colorado_adverse_outcome_after_ai_review_queues_an_explanation(api, agency):
    T = agency["tenant"]
    A = apply(api, agency)
    api("POST", f"/tenants/{T}/applications/{A}/move", RECRUITER, json={"stage": "screening"})
    drain()
    approve_all(api, T)
    api("POST", f"/tenants/{T}/applications/{A}/move", RECRUITER,
        json={"stage": "rejected", "reason": "missing_required_qualification", "note": "No Python."})
    drain()
    tasks = api("GET", f"/tenants/{T}/tasks", LEAD)
    assert any(t["kind"] == "adverse_explanation" for t in tasks)
    pending = api("GET", f"/tenants/{T}/approvals", LEAD)
    expl = [a for a in pending if a["action"] == "notice.adverse_explanation"]
    assert expl and "person to review" in expl[0]["message"]["body"]
    # The task cannot be closed until the explanation has actually gone out.
    task = next(t for t in tasks if t["kind"] == "adverse_explanation")
    api("POST", f"/tenants/{T}/tasks/{task['id']}/close", LEAD, expect=409)
    approve_all(api, T, action="notice.adverse_explanation")
    api("POST", f"/tenants/{T}/tasks/{task['id']}/close", LEAD)


def test_submission_needs_candidate_approval_and_a_second_person(api, agency):
    T = agency["tenant"]
    A = apply(api, agency)
    for stage in ("screening", "interview"):
        api("POST", f"/tenants/{T}/applications/{A}/move", RECRUITER, json={"stage": stage})
        drain()
        approve_all(api, T)
    sub = api("POST", f"/tenants/{T}/applications/{A}/submission", RECRUITER,
              json={"summary": "Terraform at scale and production EKS; CKA certified."})
    drain()
    approve_all(api, T)
    assert not [a for a in api("GET", f"/tenants/{T}/approvals", LEAD) if a["action"] == "submission.send"]
    with session_scope() as s:
        cand = s.get(Application, A).candidate_id
    tok = portal_token(T, "candidate", cand)
    api("POST", f"/portal/api/candidate/submissions/{sub['submission_id']}", token=tok, json={"approve": True})
    pending = [a for a in api("GET", f"/tenants/{T}/approvals", LEAD) if a["action"] == "submission.send"]
    assert len(pending) == 1
    assert api("GET", f"/tenants/{T}/applications/{A}", RECRUITER)["stage"] == "interview"
    approve_all(api, T, action="submission.send")
    assert api("GET", f"/tenants/{T}/applications/{A}", RECRUITER)["stage"] == "submitted"
    assert FakeGreenhouse.submitted == []  # this employer uses the portal, not Greenhouse


def test_candidate_declining_submission_stops_it(api, agency):
    T = agency["tenant"]
    A = apply(api, agency)
    for stage in ("screening", "interview"):
        api("POST", f"/tenants/{T}/applications/{A}/move", RECRUITER, json={"stage": stage})
        drain()
        approve_all(api, T)
    sub = api("POST", f"/tenants/{T}/applications/{A}/submission", RECRUITER, json={"summary": "x" * 30})
    drain()
    with session_scope() as s:
        cand = s.get(Application, A).candidate_id
    tok = portal_token(T, "candidate", cand)
    api("POST", f"/portal/api/candidate/submissions/{sub['submission_id']}", token=tok, json={"approve": False})
    assert not [a for a in api("GET", f"/tenants/{T}/approvals", LEAD) if a["action"] == "submission.send"]


def test_unsubscribe_reply_suppresses_and_blocks_future_outreach(api, agency):
    from recruitops import providers
    from recruitops.config import get_settings

    T = agency["tenant"]
    c = api("POST", f"/tenants/{T}/candidates", RECRUITER,
            json={"first_name": "Sam", "last_name": "Lee", "email": "sam@example.com", "source": "referral",
                  "skills_text": "Terraform Kubernetes"})["id"]
    A = api("POST", f"/tenants/{T}/applications", RECRUITER, json={"requisition_id": agency["req"], "candidate_id": c})["id"]
    api("POST", f"/tenants/{T}/applications/{A}/outreach", RECRUITER)
    drain()
    approve_all(api, T)  # first outreach always needs a person
    with session_scope() as s:
        assert s.scalar(select(Message).where(Message.purpose == "first_outreach")).status == "sent"
    providers.mail_for(T, get_settings()).deliver("sam@example.com", "Re: role", "Please unsubscribe me")
    from recruitops import queue as q

    with session_scope() as s:
        q.enqueue(s, tenant_id=T, type="communication.ingest", bot="communication")
    drain()
    api("POST", f"/tenants/{T}/candidates", RECRUITER, expect=409,
        json={"first_name": "Sam", "last_name": "Lee", "email": "sam@example.com", "source": "referral"})
