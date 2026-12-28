import io
import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from floorflow import providers
from floorflow.config import get_settings
from floorflow.db import init_db, session_scope
from floorflow.models import Job, JobStatus, utcnow
from floorflow.services import samples
from floorflow.worker import run_until_idle

# CI also runs the suite against PostgreSQL: set FLOORFLOW_TEST_DATABASE_URL.
PG_URL = os.environ.get("FLOORFLOW_TEST_DATABASE_URL")
ADMIN, OWNER, MANAGER, ESTIMATOR, INSTALLER = ("ops@platform.test", "owner@floors.test", "manager@floors.test",
                                               "estimator@floors.test", "crew@floors.test")
OTHER_OWNER = "owner@rival.test"
HOMEOWNER = "pat@example.com"


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    db_url = PG_URL or f"sqlite:///{tmp_path}/test.db"
    for k, v in {"DATABASE_URL": db_url, "DOCUMENT_STORE_PATH": str(tmp_path / "docs"), "LLM_PROVIDER": "fake",
                 "MAIL_PROVIDER": "fake", "JOB_BACKOFF_BASE_SECONDS": "0", "FAKE_STATE_DIR": str(tmp_path / "fake"),
                 "PLATFORM_ADMINS": ADMIN, "AUTH_MODE": "dev", "ENVIRONMENT": "development", "RATE_LIMIT_PER_MINUTE": "100000",
                 "MANAGEMENT_TOKEN": "test-management-token-0123456789abcdef"}.items():
        monkeypatch.setenv(f"FLOORFLOW_{k}", v)
    get_settings.cache_clear()
    providers.reset_fakes()
    if PG_URL:
        from floorflow.db import Base, get_engine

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


class Api:
    def __init__(self, app=None):
        from floorflow.api import app as main

        self.c = TestClient(app or main)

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
            raise AssertionError(f"{method} {path} -> {r.status_code}: {r.text}")
        return r.json() if r.headers.get("content-type", "").startswith("application/json") else r


@pytest.fixture
def api():
    return Api()


def make_company(api, slug="example-floors", owner=OWNER, modules=("measure", "estimate", "crm", "marketplace"), zips=("78701",),
                 types=("lvp", "engineered_hardwood", "porcelain_tile")) -> str:
    T = api("POST", "/tenants", ADMIN, json={"name": slug.replace("-", " ").title(), "slug": slug, "owner_email": owner,
                                             "modules": list(modules), "service_area": {"zips": list(zips)}, "flooring_types": list(types)})["id"]
    return T


@pytest.fixture
def company(api):
    T = make_company(api)
    for email, role in ((MANAGER, "manager"), (ESTIMATOR, "estimator"), (INSTALLER, "installer")):
        api("PUT", f"/tenants/{T}/members", OWNER, json={"email": email, "role": role})
    from floorflow.services.catalog import sample_csv

    api("POST", f"/tenants/{T}/catalog/import", MANAGER, files={"file": ("c.csv", io.BytesIO(sample_csv()), "text/csv")})
    drain()
    products = {p["sku"]: p["id"] for p in api("GET", f"/tenants/{T}/catalog", ESTIMATOR)}
    card = api("POST", f"/tenants/{T}/rate-cards", MANAGER, json={"name": "Standard", "rates": {"transition_each": "25.00"}})["id"]
    return {"tenant": T, "products": products, "card": card}


def seed_showcase():
    from floorflow.admin import main

    main(["seed-showcase"])


def homeowner_token(api, email=HOMEOWNER) -> str:
    link = api("POST", "/homeowner/signin", json={"email": email, "name": "Pat"})["dev_link"]
    return link.split("#t=", 1)[1]


@pytest.fixture
def homeowner(api):
    seed_showcase()
    tok = homeowner_token(api)
    P = api("POST", "/homeowner/projects", token=tok, json={"title": "Living room", "zip": "78701",
                                                           "preferences": {"categories": ["lvp", "engineered_hardwood"]}})["id"]
    cap = api("POST", f"/homeowner/projects/{P}/captures", token=tok,
              files={"file": ("room.jpg", io.BytesIO(samples.room_photo_jpeg()), "image/jpeg")})["id"]
    drain()
    model = api("POST", f"/homeowner/projects/{P}/models", token=tok, json={"rooms": samples.ROOMS})
    return {"token": tok, "project": P, "capture": cap, "model": model}


def contractor_project(api, company, customer_email="customer@example.com"):
    T = company["tenant"]
    P = api("POST", f"/tenants/{T}/projects", ESTIMATOR, json={"title": "Smith kitchen", "customer_name": "Sam Smith",
                                                               "customer_email": customer_email, "zip": "78701"})["id"]
    m = api("POST", f"/tenants/{T}/projects/{P}/models", ESTIMATOR, json={"rooms": samples.ROOMS})
    drain()
    return P, m
