import base64
import hashlib
import hmac
import io
import json
import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from ebookflow import providers
from ebookflow.config import get_settings
from ebookflow.db import init_db, session_scope
from ebookflow.models import Job, JobStatus, utcnow
from ebookflow.worker import run_until_idle

PG_URL = os.environ.get("EBOOKFLOW_TEST_DATABASE_URL")
ADMIN, OWNER, PRODUCER, EDITOR, PUBLISHER = ("admin@platform.test", "owner@studio.test", "producer@studio.test",
                                             "editor@studio.test", "publisher@studio.test")
WEBHOOK_SECRET = "test-webhook-secret"


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    db_url = PG_URL or f"sqlite:///{tmp_path}/test.db"
    for k, v in {"DATABASE_URL": db_url, "DOCUMENT_STORE_PATH": str(tmp_path / "assets"), "PLATFORM_ADMINS": ADMIN,
                 "AUTH_MODE": "dev", "ENVIRONMENT": "development", "JOB_BACKOFF_BASE_SECONDS": "0",
                 "VIDEO_WIDTH": "320", "VIDEO_HEIGHT": "180", "SHOPIFY_WEBHOOK_SECRET": WEBHOOK_SECRET,
                 "RATE_LIMIT_PER_MINUTE": "100000"}.items():
        monkeypatch.setenv(f"EBOOKFLOW_{k}", v)
    get_settings.cache_clear()
    providers.reset_fakes()
    if PG_URL:
        from ebookflow.db import Base, get_engine

        engine = get_engine(PG_URL)
        with engine.begin() as c:
            c.exec_driver_sql("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
        Base.metadata.create_all(engine)
    else:
        init_db(db_url)
    yield
    get_settings.cache_clear()


def drain(rounds: int = 60) -> None:
    for _ in range(rounds):
        with session_scope() as s:
            for j in s.scalars(select(Job).where(Job.status.in_([JobStatus.pending, JobStatus.failed]))):
                j.next_run_at = utcnow()
        if run_until_idle() == 0:
            return


class Api:
    def __init__(self):
        from ebookflow.api import app

        self.c = TestClient(app)

    def __call__(self, method, path, who=None, expect=None, **kw):
        headers = kw.pop("headers", {})
        if who:
            headers["X-User-Email"] = who
        r = self.c.request(method, path, headers=headers, **kw)
        if expect is not None:
            assert r.status_code == expect, (r.status_code, r.text[:500])
        elif r.status_code >= 400:
            raise AssertionError(f"{method} {path} → {r.status_code}: {r.text[:500]}")
        return r.json() if r.headers.get("content-type", "").startswith("application/json") else r


@pytest.fixture
def api():
    return Api()


@pytest.fixture
def studio(api):
    T = api("POST", "/tenants", ADMIN, json={"name": "Moonbeam", "slug": "moonbeam", "owner_email": OWNER})["id"]
    for email, role in ((PRODUCER, "producer"), (EDITOR, "editor"), (PUBLISHER, "publisher")):
        api("PUT", f"/tenants/{T}/members", OWNER, json={"email": email, "role": role})
    franchise = next(f for f in api("GET", f"/tenants/{T}/franchises", EDITOR) if f["name"].startswith("Milo"))
    ch = api("POST", f"/tenants/{T}/characters", PRODUCER, json={"franchise_id": franchise["id"], "name": "Milo"})
    drain()
    api("POST", f"/tenants/{T}/characters/{ch['id']}/approve", EDITOR)
    api("POST", f"/tenants/{T}/franchises/{franchise['id']}/trademark-check", PUBLISHER,
        json={"cleared": True, "note": "test clearance search on record"})
    return {"tenant": T, "franchise": franchise["id"], "character": ch["id"]}


def new_story(api, studio, title="Moonlight Picnic", budget=50, factors=None):
    T = studio["tenant"]
    idea = api("POST", f"/tenants/{T}/ideas", PRODUCER, json={"title": title, "topic": "bedtime animals",
               "franchise_id": studio["franchise"], "factors": factors or {"demand": 90, "competition": 75, "growth": 85,
                                                                           "profitability": 80, "seasonality": 70, "brand": 95}})
    sid = api("POST", f"/tenants/{T}/ideas/{idea['id']}/decision", EDITOR,
              json={"approve": True, "character_ids": [studio["character"]], "category": "bedtime animals",
                    "budget_usd": budget})["story_id"]
    drain()
    return sid


def to_qa(api, studio, title="Moonlight Picnic"):
    T = studio["tenant"]
    sid = new_story(api, studio, title)
    api("PATCH", f"/tenants/{T}/stories/{sid}", EDITOR, json={"human_contribution": "Editors revised and approved every page."})
    api("POST", f"/tenants/{T}/stories/{sid}/manuscript/approve", EDITOR, json={})
    drain()
    return sid


def sign_off(api, T, sid):
    from ebookflow.api import FINAL_CHECKLIST

    for kind in ("book", "video"):
        api("POST", f"/tenants/{T}/stories/{sid}/final-approval", EDITOR,
            json={"kind": kind, "checklist": {k: True for k in FINAL_CHECKLIST[kind]}})
    drain()


def approve_all(api, T, who=PUBLISHER, action=None):
    done = []
    for a in api("GET", f"/tenants/{T}/approvals", who):
        if action is None or a["action"] == action:
            api("POST", f"/tenants/{T}/approvals/{a['id']}/decision", who, json={"approve": True})
            done.append(a["action"])
    drain()
    return done


def webhook(api, topic, body, webhook_id="wh-1", secret=WEBHOOK_SECRET, slug="moonbeam", expect=200):
    raw = json.dumps(body).encode()
    sig = base64.b64encode(hmac.new(secret.encode(), raw, hashlib.sha256).digest()).decode()
    return api("POST", f"/webhooks/shopify/{slug}", content=raw, expect=expect,
               headers={"X-Shopify-Hmac-Sha256": sig, "X-Shopify-Topic": topic, "X-Shopify-Webhook-Id": webhook_id,
                        "Content-Type": "application/json"})


def order_body(skus_prices, order_id=9001, email="parent@example.com"):
    return {"id": order_id, "admin_graphql_api_id": f"gid://shopify/Order/{order_id}", "name": f"#{order_id}",
            "email": email, "currency": "USD", "financial_status": "paid",
            "subtotal_price": str(sum(float(p) for _, p, _ in skus_prices)), "total_discounts": "0.00",
            "shipping_address": {"name": "A Parent", "address1": "1 Main St", "city": "Austin", "province_code": "TX",
                                 "zip": "78701", "country_code": "US"},
            "line_items": [{"id": i + 1, "sku": sku, "quantity": 1, "price": price, "requires_shipping": ship}
                           for i, (sku, price, ship) in enumerate(skus_prices)]}


def csv_file(name, text):
    return {"file": (name, io.BytesIO(text.encode()), "text/csv")}
