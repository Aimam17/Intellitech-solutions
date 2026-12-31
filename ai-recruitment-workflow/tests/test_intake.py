"""Phase 2 of the SaaS build plan: intake and onboarding forms, résumé upload, replace, remove and builder."""

import io

from sqlalchemy import select

from recruitops import providers
from recruitops.config import get_settings
from recruitops.db import session_scope
from recruitops.models import Candidate, Document, Employer, EmployerContact, Inquiry, Requisition, Task, Tenant
from recruitops.resumes import text_pdf
from tests.conftest import LEAD, OWNER, RECRUITER, drain

INQ = {"full_name": "Priya Shah", "email": "priya@orbital.test", "phone": "(212) 555-0199",
       "message": "We need two platform engineers on contract from March."}
BUILDER = {"full_name": "Sam Lee", "email": "sam.lee@example.com", "location": "Miami, FL",
           "summary": "Platform engineer with five years of AWS.",
           "roles": [{"title": "Platform Engineer", "company": "Harbor Analytics", "start": "2021",
                      "details": "Built Terraform modules for 12 AWS accounts.\nRan EKS clusters with Argo CD."}],
           "education": [{"school": "FIU", "credential": "B.S. Computer Science", "year": "2019"}],
           "certifications": ["CKA"]}


def _slug(agency):
    with session_scope() as s:
        return s.get(Tenant, agency["tenant"]).slug


def _post(api, path, key, **kw):
    return api.c.post(path, headers={"Idempotency-Key": key}, **kw)


def test_employer_inquiry_one_record_one_notification(api, agency):
    slug = _slug(agency)
    path = f"/api/v1/agencies/{slug}/inquiries"
    assert api.c.post(path, json=INQ).status_code == 400  # a create needs an Idempotency-Key
    for field, bad in (("full_name", "x" * 121), ("email", "nope"), ("phone", "123"), ("message", "x" * 4001), ("phone", "")):
        r = _post(api, path, f"bad-{field}-{len(bad)}", json={**INQ, field: bad})
        assert r.status_code == 422 and field in r.text, field
    first = _post(api, path, "inquiry-key-001", json=INQ)
    assert first.status_code == 201 and "X-Request-ID" in first.headers
    again = _post(api, path, "inquiry-key-001", json=INQ)
    assert again.json() == first.json()
    assert _post(api, path, "inquiry-key-001", json={**INQ, "message": "Different"}).status_code == 409
    drain()
    T = agency["tenant"]
    with session_scope() as s:
        assert len(list(s.scalars(select(Inquiry).where(Inquiry.tenant_id == T)))) == 1
        assert len(list(s.scalars(select(Task).where(Task.tenant_id == T, Task.kind == "inquiry")))) == 1
    sent = [m for m in providers.mail_for(T, get_settings()).sent if m["subject"] == "New employer inquiry"]
    assert sent and all("Priya" not in m["body"] and "orbital" not in m["body"] for m in sent)  # no details in mail
    rows = api("GET", f"/tenants/{T}/inquiries", RECRUITER)
    assert rows[0]["full_name"] == "Priya Shah" and rows[0]["stage"] == "new"
    assert api.c.post("/api/v1/agencies/no-such-agency/inquiries", json=INQ,
                      headers={"Idempotency-Key": "inquiry-key-404"}).status_code == 404


def test_candidate_signup_without_resume_or_job(api, agency):
    slug, T = _slug(agency), agency["tenant"]
    path = f"/api/v1/agencies/{slug}/candidates"
    form = {"full_name": "Alex Morgan Diaz", "email": "Alex.Diaz@example.com", "consent_processing": "true"}
    assert _post(api, path, "cand-key-no-consent", data={**form, "consent_processing": "false"}).status_code == 422
    assert _post(api, path, "cand-key-bad-li", data={**form, "linkedin_url": "http://evil.test/x"}).status_code == 422
    first = _post(api, path, "cand-key-0001", data=form)
    assert first.status_code == 201
    assert _post(api, path, "cand-key-0001", data=form).json() == first.json()
    drain()
    with session_scope() as s:
        c = s.scalar(select(Candidate).where(Candidate.tenant_id == T, Candidate.email == "alex.diaz@example.com"))
        assert (c.first_name, c.last_name, c.source) == ("Alex Morgan", "Diaz", "signup")
        assert not list(s.scalars(select(Document).where(Document.candidate_id == c.id)))
    welcome = [m for m in providers.mail_for(T, get_settings()).sent if m["to"] == "alex.diaz@example.com"]
    assert len(welcome) == 1 and "#t=" in welcome[0]["body"]


def test_candidate_signup_resume_rules(api, agency, monkeypatch):
    slug, T = _slug(agency), agency["tenant"]
    path = f"/api/v1/agencies/{slug}/candidates"
    form = {"full_name": "Robin Park", "email": "robin.park@example.com", "consent_processing": "true"}
    big = ("cv.pdf", io.BytesIO(b"%PDF-1.4" + b"x" * (5 * 1024 * 1024)), "application/pdf")
    assert _post(api, path, "cand-big", data=form, files={"resume": big}).status_code == 413
    txt = ("cv.txt", io.BytesIO(b"plain text"), "text/plain")
    assert _post(api, path, "cand-txt", data=form, files={"resume": txt}).status_code == 422
    with session_scope() as s:  # a refused file creates nothing
        assert s.scalar(select(Candidate).where(Candidate.email == "robin.park@example.com")) is None
    # A scanner outage keeps sign-up working, without the file.
    from recruitops import storage

    def down(data):
        raise storage.ScannerUnavailable("clamd down")

    monkeypatch.setattr(storage, "scan_for_malware", down)
    pdf = ("cv.pdf", io.BytesIO(text_pdf("Robin Park\nPlatform engineer")), "application/pdf")
    assert _post(api, path, "cand-scan-down", data=form, files={"resume": pdf}).status_code == 201
    with session_scope() as s:
        c = s.scalar(select(Candidate).where(Candidate.tenant_id == T, Candidate.email == "robin.park@example.com"))
        assert c is not None and not list(s.scalars(select(Document).where(Document.candidate_id == c.id)))


def _candidate_token(api, agency, email="jordan.rivera@example.com"):
    from tests.conftest import apply, portal_token

    apply(api, agency, email=email)
    drain()
    with session_scope() as s:
        cid = s.scalar(select(Candidate.id).where(Candidate.email == email))
    return cid, portal_token(agency["tenant"], "candidate", cid)


def test_candidate_profile_and_resume_replace_remove_and_builder(api, agency):
    cid, tok = _candidate_token(api, agency)
    prof = api("PUT", "/portal/api/candidate/profile", token=tok,
               json={"city": "Denver", "region": "CO", "roles": ["Platform Engineer"], "work_modes": ["remote"],
                     "skills": ["Terraform", "EKS"], "available_from": "2027-02-01", "relocate": False,
                     "linkedin_url": "https://www.linkedin.com/in/jordan-rivera"})
    assert prof["preferences"]["available_from"] == "2027-02-01" and prof["profile"]["skills"] == "Terraform, EKS"
    api("PUT", "/portal/api/candidate/profile", token=tok, json={"roles": ["x"], "work_modes": ["moon"]}, expect=422)
    assert api("GET", "/portal/api/candidate/resume", token=tok)["resume"]["filename"] == "resume.pdf"
    # An invalid replacement is refused and the résumé on file stays.
    api("POST", "/portal/api/candidate/resume", token=tok, files={"resume": ("cv.exe", io.BytesIO(b"MZ"), "application/octet-stream")}, expect=422)
    assert api("GET", "/portal/api/candidate/resume", token=tok)["resume"]["filename"] == "resume.pdf"
    out = api("POST", "/portal/api/candidate/resume", token=tok,
              files={"resume": ("new-cv.pdf", io.BytesIO(text_pdf("Jordan Rivera\nNew role at Acme")), "application/pdf")})
    assert out["replaced"] is True
    with session_scope() as s:
        docs = list(s.scalars(select(Document).where(Document.candidate_id == cid, Document.kind == "resume")))
        assert [d.filename for d in docs] == ["new-cv.pdf"]
    assert api("DELETE", "/portal/api/candidate/resume", token=tok) == {"removed": 1}
    assert api("GET", "/portal/api/candidate/resume", token=tok)["resume"] is None
    preview = api("POST", "/portal/api/candidate/resume/builder/preview", token=tok, json=BUILDER)
    assert preview.headers["content-type"] == "application/pdf" and preview.content.startswith(b"%PDF-")
    assert api("GET", "/portal/api/candidate/resume", token=tok)["resume"] is None  # preview stores nothing
    api("POST", "/portal/api/candidate/resume/builder/save", token=tok, json={**BUILDER, "roles": []}, expect=422)
    api("POST", "/portal/api/candidate/resume/builder/save", token=tok, json=BUILDER)
    drain()
    from recruitops.storage import extract_text

    with session_scope() as s:
        d = s.scalar(select(Document).where(Document.candidate_id == cid, Document.kind == "resume"))
        data = providers.store_for(get_settings()).get(d.storage_key)
    assert "Built Terraform modules for 12 AWS accounts." in extract_text(".pdf", data)


def test_client_onboarding_contacts_and_terms_need_the_owner(api, agency):
    T, E = agency["tenant"], agency["employer"]
    body = {"billing_contact_name": "Ana Ruiz", "billing_email": "ap@orbital.test", "engagement_types": ["direct_hire", "contract"],
            "hiring_contacts": [{"name": "Lee Park", "email": "lee@orbital.test", "title": "Eng Manager", "can_decide": True}],
            "terms": {"fee_percent": "18", "guarantee_days": 90, "payment_terms_days": 30, "agreement_ref": "MSA-2"},
            "contract_payment_terms_days": 15, "po_number": "PO-7781"}
    api("PUT", f"/tenants/{T}/employers/{E}/onboarding", RECRUITER, json=body, expect=403)  # leads and owners
    out = api("PUT", f"/tenants/{T}/employers/{E}/onboarding", LEAD, json=body)
    assert out["contacts_added"] == 1 and out["terms_approval_id"]
    with session_scope() as s:
        e = s.get(Employer, E)
        assert e.billing_email == "ap@orbital.test" and e.profile["po_number"] == "PO-7781" and e.onboarded_at
        assert s.scalar(select(EmployerContact).where(EmployerContact.email == "lee@orbital.test")).can_decide
    pending = [a for a in api("GET", f"/tenants/{T}/approvals", OWNER) if a["id"] == out["terms_approval_id"]]
    assert pending and pending[0]["required_role"] == "owner"


def test_role_requests_from_staff_and_the_employer_portal(api, agency):
    from tests.conftest import portal_token

    T, E = agency["tenant"], agency["employer"]
    role = {"employer_id": E, "title": "Platform Engineer (contract)", "business_outcome": "Move 30 services to EKS by June.",
            "essential_skills": ["Terraform", "Kubernetes"], "teachable_skills": ["Argo CD"], "location": "Miami, FL",
            "work_mode": "hybrid", "engagement_type": "contract", "start_date": "2027-03-01",
            "interview_steps": ["Recruiter call", "Technical panel"]}
    api("POST", f"/tenants/{T}/role-requests", RECRUITER, json=role, expect=422)  # contract needs a bill rate
    out = api("POST", f"/tenants/{T}/role-requests", RECRUITER, json={**role, "bill_rate": "120"})
    drain()
    with session_scope() as s:
        r = s.get(Requisition, out["requisition_id"])
        assert (r.engagement_type, r.bill_rate_cents, r.status) == ("contract", 12000, "draft")
        assert r.role_details["teachable_skills"] == ["Argo CD"] and "Required: Terraform." in r.description
        assert r.criteria  # the qualification agent drafted criteria for a person to approve
        contact = s.scalar(select(EmployerContact.id).where(EmployerContact.employer_id == E))
    tok = portal_token(T, "employer_contact", contact)
    direct = {k: v for k, v in role.items() if k not in ("employer_id",)} | {"engagement_type": "direct_hire",
                                                                            "salary_min": "150000", "salary_max": "180000"}
    got = api("POST", "/portal/api/employer/role-requests", token=tok, json=direct)
    with session_scope() as s:
        assert s.get(Requisition, got["requisition_id"]).source == "employer_portal"
