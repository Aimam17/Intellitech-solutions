"""Phase 5 of the SaaS build plan: sales inbox with edit-conflict protection, versioned briefs, client access."""

from datetime import timedelta

from recruitops.db import session_scope
from recruitops.models import Application, CandidateBrief, ClientGrant, Tenant, utcnow
from tests.conftest import LEAD, OWNER, RECRUITER, apply, drain, portal_token
from tests.test_intake import INQ, _slug


def _inquiry(api, agency):
    r = api.c.post(f"/api/v1/agencies/{_slug(agency)}/inquiries", json=INQ, headers={"Idempotency-Key": "inbox-key-0001"})
    return r.json()["receipt_id"]


def test_inbox_edits_need_the_current_version(api, agency):
    T = agency["tenant"]
    iid = _inquiry(api, agency)
    got = api.c.get(f"/tenants/{T}/inquiries/{iid}", headers={"X-User-Email": RECRUITER})
    assert got.headers["ETag"] == '"1"'
    body = {"owner": RECRUITER, "stage": "contacted", "value": "18000", "follow_up_at": (utcnow() - timedelta(hours=1)).isoformat()}
    api("PATCH", f"/tenants/{T}/inquiries/{iid}", RECRUITER, json=body, expect=428)  # no If-Match
    out = api("PATCH", f"/tenants/{T}/inquiries/{iid}", RECRUITER, json=body, headers={"If-Match": '"1"'})
    assert out["version"] == 2 and out["value_usd"] == "18000.00"
    stale = api("PATCH", f"/tenants/{T}/inquiries/{iid}", LEAD, json={"stage": "lost"}, headers={"If-Match": '"1"'}, expect=412)
    assert stale["detail"]["current_version"] == 2  # the second editor learns it changed; nothing was overwritten
    api("PATCH", f"/tenants/{T}/inquiries/{iid}", RECRUITER, json={"owner": "stranger@else.test"}, headers={"If-Match": '"2"'}, expect=422)
    box = api("GET", f"/tenants/{T}/inbox", RECRUITER)
    assert [i["id"] for i in box["overdue"]] == [iid] and box["pipeline_value"] == "18000.00"
    conv = api("POST", f"/tenants/{T}/inquiries/{iid}/convert", RECRUITER, headers={"If-Match": '"2"'})
    assert conv["version"] == 3 and conv["employer_id"]


def _brief_ready(api, agency):
    T = agency["tenant"]
    A = apply(api, agency)
    drain()
    with session_scope() as s:
        cand = s.get(Application, A).candidate_id
    api("POST", f"/tenants/{T}/applications/{A}/briefs", RECRUITER)
    drain()
    b = api("GET", f"/tenants/{T}/applications/{A}/briefs", RECRUITER)[-1]
    return T, A, cand, b


def test_brief_versions_candidate_confirmation_and_approval(api, agency):
    T, A, cand, b = _brief_ready(api, agency)
    assert b["version"] == 1 and b["status"] == "draft" and b["created_by"] == "agent:brief"
    api("POST", f"/tenants/{T}/briefs/{b['id']}/approve", LEAD, expect=409)  # the candidate confirms first
    tok = portal_token(T, "candidate", cand)
    api("POST", f"/portal/api/candidate/briefs/{b['id']}/review", token=tok, json={"confirm": True}, expect=409)  # not sent yet
    api("POST", f"/tenants/{T}/briefs/{b['id']}/send-to-candidate", RECRUITER)
    seen = api("GET", "/portal/api/candidate/briefs", token=tok)
    assert [x["version"] for x in seen] == [1] and "created_by" not in seen[0]
    api("POST", f"/portal/api/candidate/briefs/{b['id']}/review", token=tok, json={}, expect=422)
    api("POST", f"/portal/api/candidate/briefs/{b['id']}/review", token=tok, json={"confirm": True})
    out = api("POST", f"/tenants/{T}/briefs/{b['id']}/approve", LEAD)
    assert out["status"] == "approved"
    # An edit after approval makes version 2; version 1 stays approved and unchanged until 2 is approved.
    v2 = api("PATCH", f"/tenants/{T}/briefs/{b['id']}", RECRUITER, json={"headline": "Platform engineer, 7 years AWS"},
             headers={"If-Match": '"1"'})
    assert v2["version"] == 2 and v2["status"] == "draft"
    with session_scope() as s:
        assert s.get(CandidateBrief, b["id"]).status == "approved"
    api("POST", f"/tenants/{T}/briefs/{v2['id']}/send-to-candidate", RECRUITER)
    api("POST", f"/portal/api/candidate/briefs/{v2['id']}/review", token=tok, json={"confirm": True})
    api("POST", f"/tenants/{T}/briefs/{v2['id']}/approve", RECRUITER, expect=403)  # leads approve
    with session_scope() as s:
        s.get(CandidateBrief, v2["id"]).created_by = LEAD
    api("POST", f"/tenants/{T}/briefs/{v2['id']}/approve", LEAD, expect=403)  # not the person who wrote it
    api("POST", f"/tenants/{T}/briefs/{v2['id']}/approve", OWNER)
    with session_scope() as s:
        assert s.get(CandidateBrief, b["id"]).status == "superseded"


def test_client_access_is_per_search_and_ends(api, agency):
    T, A, cand, b = _brief_ready(api, agency)
    tok = portal_token(T, "candidate", cand)
    api("POST", f"/tenants/{T}/briefs/{b['id']}/send-to-candidate", RECRUITER)
    api("POST", f"/portal/api/candidate/briefs/{b['id']}/review", token=tok, json={"confirm": True})
    api("POST", f"/tenants/{T}/briefs/{b['id']}/approve", LEAD)
    emp = portal_token(T, "employer_contact", agency["contact"])
    assert api("GET", "/portal/api/employer/briefs", token=emp) == []
    g = api("POST", f"/tenants/{T}/requisitions/{agency['req']}/grants", LEAD, json={"contact_id": agency["contact"], "days": 7})
    assert api("GET", f"/portal/api/employer/briefs/{b['id']}", token=emp)["version"] == 1
    with session_scope() as s:
        s.get(ClientGrant, g["id"]).expires_at = utcnow() - timedelta(seconds=1)
    api("GET", f"/portal/api/employer/briefs/{b['id']}", token=emp, expect=404)


def test_client_assistant_is_a_scale_agent(api, agency):
    with session_scope() as s:
        s.get(Tenant, agency["tenant"]).plan = "growth"
    emp = portal_token(agency["tenant"], "employer_contact", agency["contact"])
    api("POST", "/portal/api/employer/assistant", token=emp, json={"requisition_id": agency["req"], "question": "Kubernetes?"},
        expect=404)
    with session_scope() as s:
        s.get(Tenant, agency["tenant"]).plan = "starter"
    T, A = agency["tenant"], apply(api, agency, email="starter.case@example.com")
    api("POST", f"/tenants/{T}/applications/{A}/briefs", RECRUITER, expect=402)  # briefs start at Growth
