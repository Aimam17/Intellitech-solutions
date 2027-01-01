import io
import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from recruitops import providers
from recruitops.config import get_settings
from recruitops.db import init_db, session_scope
from recruitops.models import Job, JobStatus, utcnow
from recruitops.resumes import text_pdf
from recruitops.worker import run_until_idle

# CI also runs the suite against PostgreSQL: set RECRUITOPS_TEST_DATABASE_URL.
PG_URL = os.environ.get("RECRUITOPS_TEST_DATABASE_URL")
# Optional: a superuser URL for resetting the schema, so PG_URL can be an ordinary role that row security applies to.
PG_ADMIN_URL = os.environ.get("RECRUITOPS_TEST_DATABASE_ADMIN_URL")
ADMIN, OWNER, RECRUITER, LEAD, COORD = ("admin@platform.test", "owner@agency.test", "recruiter@agency.test",
                                        "lead@agency.test", "coord@agency.test")

RESUME = """Jordan Rivera
jordan.rivera@example.com | (555) 201-3344 | 12 Elm Street, Denver, CO 80202
Senior Cloud Engineer, Acme Logistics (2019 - present)
- Built Terraform modules for 40 AWS accounts using AWS Organizations.
- Run Kubernetes (Amazon EKS) clusters with Argo CD.
Certifications: Certified Kubernetes Administrator (CKA)
Education: B.S. Computer Science, University of Colorado, 2015
"""
DESCRIPTION = ("Senior Platform Engineer. Required: Terraform for infrastructure as code. "
               "Required: Kubernetes in production. Preferred: CKA certification. Required: Python scripting.")


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    db_url = PG_URL or f"sqlite:///{tmp_path}/test.db"
    for k, v in {"DATABASE_URL": db_url, "DOCUMENT_STORE_PATH": str(tmp_path / "docs"), "LLM_PROVIDER": "fake",
                 "MAIL_PROVIDER": "fake", "CALENDAR_PROVIDER": "fake", "SMS_PROVIDER": "fake", "JOB_BACKOFF_BASE_SECONDS": "0",
                 "FAKE_STATE_DIR": str(tmp_path / "fake"), "PLATFORM_ADMINS": ADMIN, "AUTH_MODE": "dev",
                 "ENVIRONMENT": "development", "RATE_LIMIT_PER_MINUTE": "100000"}.items():
        monkeypatch.setenv(f"RECRUITOPS_{k}", v)
    get_settings.cache_clear()
    providers.reset_fakes()
    if PG_URL:
        from sqlalchemy import create_engine
        from sqlalchemy.engine import make_url

        from recruitops.db import Base, apply_rls, get_engine

        # Reset as an admin (pgvector needs one), then build and run as the app role. When the app role is an
        # ordinary role, row-level security applies to every test, as it does in production.
        admin = create_engine(PG_ADMIN_URL or PG_URL)
        app_user = make_url(PG_URL).username
        with admin.begin() as c:
            c.exec_driver_sql("DROP SCHEMA public CASCADE; CREATE SCHEMA public; CREATE EXTENSION IF NOT EXISTS vector")
            if PG_ADMIN_URL:
                c.exec_driver_sql(f'ALTER SCHEMA public OWNER TO "{app_user}"')
        admin.dispose()
        engine = get_engine(PG_URL)
        Base.metadata.create_all(engine)
        with engine.begin() as c:
            apply_rls(c)
    else:
        init_db(db_url)
    yield
    get_settings.cache_clear()


def drain(rounds: int = 30) -> None:
    """Run the queue to completion, making rescheduled jobs due immediately."""
    for _ in range(rounds):
        with session_scope() as s:
            for j in s.scalars(select(Job).where(Job.status.in_([JobStatus.pending, JobStatus.failed]))):
                j.next_run_at = utcnow()
        if run_until_idle() == 0:
            return


class Api:
    def __init__(self):
        from recruitops.api import app

        self.c = TestClient(app)

    def __call__(self, method, path, who=None, token=None, expect=None, **kw):
        headers = kw.pop("headers", {})
        if who:
            headers["X-User-Email"] = who
        if token:
            headers["X-Portal-Token"] = token
        r = self.c.request(method, path, headers=headers, **kw)
        if expect is not None:
            assert r.status_code == expect, (r.status_code, r.text)
        elif r.status_code >= 400:
            raise AssertionError(f"{method} {path} → {r.status_code}: {r.text}")
        return r.json() if r.headers.get("content-type", "").startswith("application/json") else r


@pytest.fixture
def api():
    return Api()


@pytest.fixture
def agency(api):
    """An agency with members, an employer + contact and an open requisition (approved criteria)."""
    T = api("POST", "/tenants", ADMIN, json={"name": "Summit Talent", "slug": "summit", "plan": "scale",
                                             "owner_email": OWNER})["id"]
    api("PUT", f"/tenants/{T}/members", OWNER, json={"email": RECRUITER, "role": "recruiter"})
    api("PUT", f"/tenants/{T}/members", OWNER, json={"email": LEAD, "role": "lead", "compliance_officer": True})
    api("PUT", f"/tenants/{T}/members", OWNER, json={"email": COORD, "role": "coordinator"})
    E = api("POST", f"/tenants/{T}/employers", RECRUITER, json={"name": "Orbital Freight", "status": "active"})["id"]
    approve_agreement(api, T, E)
    contact = api("POST", f"/tenants/{T}/employers/{E}/contacts", RECRUITER,
                  json={"name": "Priya Shah", "email": "priya@orbital.test"})["id"]
    R = api("POST", f"/tenants/{T}/requisitions", RECRUITER,
            json={"employer_id": E, "title": "Senior Platform Engineer", "description": DESCRIPTION,
                  "location": "Denver, CO", "jurisdictions": ["CO"]})["id"]
    drain()
    api("POST", f"/tenants/{T}/requisitions/{R}/approve-criteria", RECRUITER, json={"assessment_ids": []})
    return {"tenant": T, "employer": E, "contact": contact, "req": R}


def apply(api, agency, email="jordan.rivera@example.com", resume=RESUME, **extra):
    data = {"first_name": "Jordan", "last_name": "Rivera", "email": email, "consent_processing": "true", **extra}
    out = api("POST", f"/public/summit/jobs/{agency['req']}/apply", data=data,
              files={"resume": ("resume.pdf", io.BytesIO(text_pdf(resume)), "application/pdf")})
    drain()
    return out["application_id"]


def approve_all(api, tenant, who=LEAD, action=None):
    done = []
    for a in api("GET", f"/tenants/{tenant}/approvals", who):
        if action is None or a["action"] == action:
            api("POST", f"/tenants/{tenant}/approvals/{a['id']}/decision", who, json={"approve": True})
            done.append(a["action"])
    drain()
    return done


def portal_token(tenant, kind, subject_id):
    from recruitops.auth import issue_portal_link

    with session_scope() as s:
        return issue_portal_link(s, tenant, kind, subject_id).split("#t=")[1]


def approve_agreement(api, tenant, employer, fee="18"):
    """Lifecycle step 2: a lead records the negotiated terms, the owner approves them."""
    out = api("POST", f"/tenants/{tenant}/employers/{employer}/agreement", LEAD,
              json={"fee_percent": fee, "guarantee_days": 90, "payment_terms_days": 30, "agreement_ref": "MSA-2026-01"})
    api("POST", f"/tenants/{tenant}/approvals/{out['approval_id']}/decision", OWNER, json={"approve": True})
    drain()
    return out
