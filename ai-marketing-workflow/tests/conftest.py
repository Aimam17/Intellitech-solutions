import hashlib
import hmac
import io
import json
import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from mktflow import providers
from mktflow.config import get_settings
from mktflow.db import init_db, session_scope
from mktflow.models import Job, JobStatus, utcnow
from mktflow.worker import run_until_idle

# CI also runs the suite against PostgreSQL: set MKTFLOW_TEST_DATABASE_URL.
PG_URL = os.environ.get("MKTFLOW_TEST_DATABASE_URL")
ADMIN, OWNER, MANAGER, MARKETER, VIEWER = ("ops@platform.test", "owner@biz.test", "manager@biz.test", "marketer@biz.test", "viewer@biz.test")
REVIEWER = "compliance@biz.test"
OTHER = "owner@other.test"

CONTACTS = """email,first_name,last_name,title,company,domain,industry,employees,locations,region,note,note_source,signal,signal_detail,signal_source
dana@oak-example.test,Dana,Reyes,Owner,Oak Floors,oak-example.test,flooring,24,3,US,you opened a second showroom,company news page,expansion,second showroom,company news page
jo@works-example.test,Jo,Kim,General Manager,FloorWorks,works-example.test,flooring,60,4,US,,,running_ads,search ads,ad library
sam@carpet-example.test,Sam,Patel,Estimator,Carpet Pro,carpet-example.test,flooring,8,1,US,,,,,
"""


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    db_url = PG_URL or f"sqlite:///{tmp_path}/test.db"
    for k, v in {"DATABASE_URL": db_url, "DOCUMENT_STORE_PATH": str(tmp_path / "docs"), "LLM_PROVIDER": "fake", "MAIL_PROVIDER": "fake",
                 "JOB_BACKOFF_BASE_SECONDS": "0", "FAKE_STATE_DIR": str(tmp_path / "fake"), "PLATFORM_ADMINS": ADMIN,
                 "AUTH_MODE": "dev", "ENVIRONMENT": "development", "RATE_LIMIT_PER_MINUTE": "100000",
                 "MANAGEMENT_TOKEN": "test-management-token-0123456789abcdef"}.items():
        monkeypatch.setenv(f"MKTFLOW_{k}", v)
    get_settings.cache_clear()
    providers.reset_fakes()
    if PG_URL:
        from mktflow.db import Base, get_engine

        engine = get_engine(PG_URL)
        with engine.begin() as c:
            c.exec_driver_sql("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
        Base.metadata.create_all(engine)
    else:
        init_db(db_url)
    yield
    get_settings.cache_clear()


def drain(rounds: int = 40) -> None:
    for _ in range(rounds):
        with session_scope() as s:
            for j in s.scalars(select(Job).where(Job.status.in_([JobStatus.pending, JobStatus.failed]))):
                j.next_run_at = utcnow()
        if run_until_idle() == 0:
            return


def dead_jobs() -> list:
    with session_scope() as s:
        return [(j.type, j.last_error) for j in s.scalars(select(Job).where(Job.status == JobStatus.dead))]


def run(job_type: str, agent: str, tenant_id: str, key: str, **payload) -> None:
    from mktflow import queue as q

    with session_scope() as s:
        q.enqueue(s, tenant_id=tenant_id, type=job_type, bot=agent, idempotency_key=key, payload=payload)
    drain()


def outbox():
    return providers.mail_for("", get_settings()).sent


class Api:
    def __init__(self, app=None):
        from mktflow.api import app as main

        self.c = TestClient(app or main)

    def __call__(self, method, path, who=None, expect=None, **kw):
        headers = kw.pop("headers", {})
        if who:
            headers["X-User-Email"] = who
        r = self.c.request(method, path, headers=headers, **kw)
        if expect is not None:
            assert r.status_code == expect, (r.status_code, r.text)
        elif r.status_code >= 400:
            raise AssertionError(f"{method} {path} -> {r.status_code}: {r.text}")
        return r.json() if r.headers.get("content-type", "").startswith("application/json") else r

    def signed(self, secret: str, path: str, body: dict, expect=None):
        raw = json.dumps(body).encode()
        sig = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        return self("POST", path, content=raw, headers={"X-Signature": f"sha256={sig}", "Content-Type": "application/json"}, expect=expect)


@pytest.fixture
def api():
    return Api()


def make_business(api, config="flooring", owner=OWNER) -> str:
    return api("POST", "/tenants", ADMIN, json={"config": config, "owner_email": owner})["id"]


@pytest.fixture
def biz(api):
    """AI Flooring from its config, with a team, a sender, an approved claim and an event secret."""
    T = make_business(api)
    for email, role in ((MANAGER, "manager"), (MARKETER, "marketer"), (VIEWER, "viewer")):
        api("PUT", f"/tenants/{T}/members", OWNER, json={"email": email, "role": role})
    api("PATCH", f"/tenants/{T}", MANAGER, json={"sender": {"from_name": "Riley", "from_email": "riley@biz.test",
                                                            "postal_address": "100 Example St, Austin, TX 78701"},
                                                 "booking": {"min_notice_hours": 1, "owner": MANAGER}})
    api("POST", f"/tenants/{T}/claims", MANAGER, json={"text": "Create a branded flooring proposal from a room photo and measurements",
                                                       "evidence": "product capability"})
    secret = api("POST", f"/tenants/{T}/ingest-key", OWNER)["secret"]
    return {"tenant": T, "secret": secret}


def import_contacts(api, T, csv=CONTACTS, basis="legitimate_interest_b2b", source="dealer list (authorized export)", who=MARKETER,
                    expect=None, **form):
    out = api("POST", f"/tenants/{T}/contacts/import", who, data={"source": source, "basis": basis, **form},
              files={"file": ("c.csv", io.BytesIO(csv.encode()), "text/csv")}, expect=expect)
    drain()
    return out


def approved_email_campaign(api, T, audience=None, budget="200"):
    """A campaign with two approved emails and an approved sequence, launched with a manager's approval."""
    C = api("POST", f"/tenants/{T}/campaigns", MARKETER, json={"name": "Dealers", "code": "dealers-q1", "kind": "b2b_outreach",
                                                              "channels": ["email"], "offer": "contractor_pro", "budget_cap": budget,
                                                              "audience": audience if audience is not None else {"bands": ["prioritize", "nurture"]}})["id"]
    for topic in ("First touch", "Second touch"):
        api("POST", f"/tenants/{T}/content/draft", MARKETER, json={"kind": "email", "campaign_id": C, "topic": topic})
    drain()
    items = sorted(api("GET", f"/tenants/{T}/content", MARKETER, params={"campaign_id": C}), key=lambda x: x["created_at"])
    for it in items:
        api("POST", f"/tenants/{T}/content/{it['id']}/submit", MARKETER)
        api("POST", f"/tenants/{T}/content/{it['id']}/approve", MANAGER, json={})
    seq = api("POST", f"/tenants/{T}/campaigns/{C}/sequences", MARKETER, json={"name": "Two touch", "steps": [
        {"content_id": items[0]["id"]}, {"content_id": items[1]["id"], "delay_days": 3}]})
    pending = api("POST", f"/tenants/{T}/sequences/{seq['id']}/submit", MARKETER)
    api("POST", f"/tenants/{T}/approvals/{pending['approval_id']}", MANAGER, json={"approve": True})
    drain()
    return C, seq["id"], items
