"""Deployment hardening: identity and roles, production checks, HTTP limits, job leases, the scheduler,
ClamAV scanning, JSON log redaction and the admin CLI."""

from __future__ import annotations

import json
import logging
import socket
import struct
import threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from intellitech import checks, storage
from intellitech import queue as q
from intellitech.config import get_settings
from intellitech.db import session_scope
from intellitech.models import Approval, AuditEvent, Job, JobStatus, Membership, utcnow

SECRET = "p" * 40


def sso(email: str, secret: str = SECRET) -> dict:
    return {"X-Proxy-Secret": secret, "X-Forwarded-Email": email}


@pytest.fixture
def proxy(monkeypatch):
    monkeypatch.setenv("INTELLITECH_AUTH_MODE", "proxy")
    monkeypatch.setenv("INTELLITECH_PROXY_SECRET", SECRET)
    monkeypatch.setenv("INTELLITECH_PLATFORM_ADMINS", "admin@platform.test")
    get_settings.cache_clear()
    from intellitech.api import app

    with TestClient(app) as c:
        yield c


def _member(tenant_id: str, email: str, role: str) -> None:
    with session_scope() as s:
        s.add(Membership(tenant_id=tenant_id, email=email, role=role, created_by="test"))


def _approval(tenant_id: str, role: str, action: str = "accounting.post") -> str:
    with session_scope() as s:
        a = Approval(tenant_id=tenant_id, action=action, summary="post 3 entries", requested_by="accounting",
                     required_role=role, payload={})
        s.add(a)
        s.flush()
        return a.id


# ---- identity ------------------------------------------------------------------------------------------
def test_proxy_mode_requires_the_proxy_secret(proxy, tenant):
    _member(tenant["id"], "sam@firm.test", "staff")
    url = f"/tenants/{tenant['id']}/approvals"
    assert proxy.get(url).status_code == 401  # no proxy headers at all
    assert proxy.get(url, headers={"X-Forwarded-Email": "sam@firm.test"}).status_code == 401  # spoofed email
    assert proxy.get(url, headers=sso("sam@firm.test", "wrong" * 8)).status_code == 401
    assert proxy.get(url, headers={"X-Proxy-Secret": SECRET}).status_code == 401  # no identity
    assert proxy.get(url, headers=sso("sam@firm.test")).status_code == 200


def test_non_members_cannot_see_a_firm(proxy, tenant):
    r = proxy.get(f"/tenants/{tenant['id']}/clients", headers=sso("stranger@elsewhere.test"))
    assert r.status_code == 404  # same as a missing firm: membership is not revealed


def test_roles_are_enforced_per_route(proxy, tenant):
    t = tenant["id"]
    _member(t, "vic@firm.test", "viewer")
    _member(t, "sam@firm.test", "staff")
    assert proxy.get(f"/tenants/{t}/clients", headers=sso("vic@firm.test")).status_code == 200
    assert proxy.post(f"/tenants/{t}/email/poll", headers=sso("vic@firm.test")).status_code == 403
    assert proxy.post(f"/tenants/{t}/email/poll", headers=sso("sam@firm.test")).status_code == 202
    body = {"name": "New client", "verified": True}
    assert proxy.post(f"/tenants/{t}/clients", json=body, headers=sso("sam@firm.test")).status_code == 403  # accountant+
    assert proxy.get(f"/tenants/{t}/audit", headers=sso("sam@firm.test")).status_code == 403
    assert proxy.post("/tenants", json={"name": "X", "slug": "x-firm"}, headers=sso("sam@firm.test")).status_code == 403
    assert proxy.post("/tenants", json={"name": "X", "slug": "x-firm"}, headers=sso("admin@platform.test")).status_code == 201


def test_approval_needs_the_policy_role_and_records_the_signed_in_user(proxy, tenant):
    t = tenant["id"]
    _member(t, "sam@firm.test", "staff")
    _member(t, "dana@firm.test", "accountant")
    appr = _approval(t, "accountant")
    url = f"/tenants/{t}/approvals/{appr}/decision"
    r = proxy.post(url, json={"approve": True}, headers=sso("sam@firm.test"))
    assert r.status_code == 403 and "accountant" in r.json()["detail"]
    # A name typed into the request body is ignored: the decision belongs to whoever signed in.
    r = proxy.post(url, json={"approve": True, "decided_by": "Somebody Else"}, headers=sso("dana@firm.test"))
    assert r.status_code == 200 and r.json()["decided_by"] == "dana@firm.test"
    with session_scope() as s:
        ev = s.scalar(select(AuditEvent).where(AuditEvent.action == "approval.approved"))
        assert ev.actor == "user:dana@firm.test"


def test_unknown_policy_role_fails_closed(proxy, tenant):
    t = tenant["id"]
    _member(t, "olga@firm.test", "owner")
    appr = _approval(t, "partner-committee")  # a role no membership can hold
    r = proxy.post(f"/tenants/{t}/approvals/{appr}/decision", json={"approve": True}, headers=sso("olga@firm.test"))
    assert r.status_code == 403


def test_owner_manages_members_but_not_their_own_role(proxy, tenant):
    t = tenant["id"]
    _member(t, "olga@firm.test", "owner")
    _member(t, "dana@firm.test", "accountant")
    put = proxy.put(f"/tenants/{t}/members", json={"email": "New.Hire@Firm.test", "role": "staff"}, headers=sso("olga@firm.test"))
    assert put.status_code == 200 and put.json() == {"email": "new.hire@firm.test", "role": "staff"}
    assert proxy.put(f"/tenants/{t}/members", json={"email": "olga@firm.test", "role": "viewer"},
                     headers=sso("olga@firm.test")).status_code == 400
    assert proxy.put(f"/tenants/{t}/members", json={"email": "x@firm.test", "role": "owner"},
                     headers=sso("dana@firm.test")).status_code == 403
    assert proxy.put(f"/tenants/{t}/members", json={"email": "x@firm.test", "role": "god"},
                     headers=sso("olga@firm.test")).status_code == 422
    assert proxy.delete(f"/tenants/{t}/members/new.hire@firm.test", headers=sso("olga@firm.test")).status_code == 204
    me = proxy.get("/me", headers=sso("dana@firm.test")).json()
    assert me["memberships"] == [{"tenant_id": t, "role": "accountant"}]


def test_replay_is_attributed_to_the_signed_in_user(proxy, tenant):
    t = tenant["id"]
    _member(t, "dana@firm.test", "accountant")
    with session_scope() as s:
        job = q.enqueue(s, tenant_id=t, type="email.ingest", bot="email", idempotency_key="dead-one")
        job.status = JobStatus.dead
        jid = job.id
    r = proxy.post(f"/tenants/{t}/jobs/{jid}/replay", headers=sso("dana@firm.test"))
    assert r.status_code == 200
    with session_scope() as s:
        assert s.scalar(select(AuditEvent).where(AuditEvent.action == "job.replayed")).actor == "user:dana@firm.test"


# ---- production configuration -----------------------------------------------------------------------
def _prod(monkeypatch, **env):
    base = {"ENVIRONMENT": "production", "AUTH_MODE": "proxy", "PROXY_SECRET": SECRET,
            "DATABASE_URL": "postgresql+psycopg://u:p@db/x", "MAIL_PROVIDER": "google", "CALENDAR_PROVIDER": "google",
            "LLM_PROVIDER": "claude", "ANTHROPIC_API_KEY": "sk-test", "MALWARE_SCANNER": "clamav",
            "PLATFORM_ADMINS": "admin@platform.test"}
    base.update(env)
    for k, v in base.items():
        monkeypatch.setenv(f"INTELLITECH_{k}", v)
    get_settings.cache_clear()
    return get_settings()


def test_production_settings_pass_when_complete(monkeypatch):
    assert checks.problems(_prod(monkeypatch)) == []


@pytest.mark.parametrize("override, expected", [
    ({"AUTH_MODE": "api_key"}, "AUTH_MODE"),
    ({"PROXY_SECRET": "short"}, "PROXY_SECRET"),
    ({"DATABASE_URL": "sqlite:///x.db"}, "PostgreSQL"),
    ({"MAIL_PROVIDER": "fake"}, "stand-ins"),
    ({"LLM_PROVIDER": "fake"}, "LLM_PROVIDER"),
    ({"ANTHROPIC_API_KEY": ""}, "ANTHROPIC_API_KEY"),
    ({"MALWARE_SCANNER": "basic"}, "MALWARE_SCANNER"),
    ({"PLATFORM_ADMINS": ""}, "PLATFORM_ADMINS"),
    ({"DOCUMENT_STORE": "s3", "S3_BUCKET": ""}, "S3"),
])
def test_production_refuses_unsafe_settings(monkeypatch, override, expected):
    settings = _prod(monkeypatch, **override)
    found = checks.problems(settings)
    assert any(expected in p for p in found), found
    with pytest.raises(checks.UnsafeConfiguration):
        checks.enforce(settings)


def test_shared_key_and_simulation_are_off_in_production(monkeypatch, tenant):
    from intellitech.api import app
    from intellitech.auth import principal_from_request

    settings = _prod(monkeypatch, AUTH_MODE="api_key")

    class Req:
        headers = {"X-API-Key": "anything"}

    with pytest.raises(Exception) as e:
        principal_from_request(Req(), settings)
    assert e.value.status_code == 503

    _prod(monkeypatch)
    from intellitech.api import simulate_inbound

    with session_scope() as s, pytest.raises(Exception) as e:
        simulate_inbound(tenant["id"], None, None, s)
    assert e.value.status_code == 404
    assert app  # imported for side effects only


def test_production_requires_migrations(monkeypatch):
    # The test database was created with create_all, not Alembic: production must refuse to use it.
    with pytest.raises(checks.UnsafeConfiguration, match="intellitech-migrate"):
        checks.require_migrated()


def test_ready_reports_database_state():
    from intellitech.api import app

    with TestClient(app) as c:
        assert c.get("/ready").json() == {"ready": True}


# ---- HTTP limits --------------------------------------------------------------------------------------
def test_security_headers_and_request_id():
    from intellitech.api import app

    with TestClient(app) as c:
        r = c.get("/health", headers={"X-Request-ID": "abc123"})
    assert r.headers["X-Request-ID"] == "abc123"
    assert r.headers["X-Frame-Options"] == "DENY"
    assert r.headers["Cache-Control"] == "no-store"
    assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]


def test_oversized_upload_is_refused_before_reading(monkeypatch, tenant):
    monkeypatch.setenv("INTELLITECH_MAX_UPLOAD_MB", "1")
    get_settings.cache_clear()
    from intellitech.api import app

    with TestClient(app) as c:
        r = c.post(f"/tenants/{tenant['id']}/documents", data={"client_id": tenant["client_id"]},
                   files={"file": ("big.csv", b"a" * (3 * 1024 * 1024), "text/csv")})
    assert r.status_code == 413


def test_rate_limit(monkeypatch, tenant):
    from intellitech import web

    monkeypatch.setenv("INTELLITECH_RATE_LIMIT_PER_MINUTE", "3")
    get_settings.cache_clear()
    monkeypatch.setattr(web, "limiter", web.RateLimiter())
    from intellitech.api import app

    with TestClient(app) as c:
        codes = [c.get(f"/tenants/{tenant['id']}/tasks").status_code for _ in range(5)]
        assert codes[:3] == [200, 200, 200] and codes[3:] == [429, 429]
        assert c.get("/health").status_code == 200  # health checks are never limited


# ---- queue leases -------------------------------------------------------------------------------------
def test_abandoned_job_is_reclaimed_after_its_lease(tenant):
    with session_scope() as s:
        job = q.enqueue(s, tenant_id=tenant["id"], type="email.ingest", bot="email", idempotency_key="lease")
        jid = job.id
    with session_scope() as s:
        claimed = q.claim_next(s, tenant["id"], "worker-a")
        assert claimed.id == jid and claimed.locked_by == "worker-a"
    with session_scope() as s:  # worker-a died; lease not yet expired
        assert q.claim_next(s, tenant["id"], "worker-b") is None
        s.get(Job, jid).locked_until = utcnow() - timedelta(seconds=1)
    with session_scope() as s:
        again = q.claim_next(s, tenant["id"], "worker-b")
        assert again.id == jid and again.locked_by == "worker-b" and again.attempts == 2
        assert s.scalar(select(AuditEvent).where(AuditEvent.action == "job.lease_expired"))


def test_abandoned_job_on_its_last_attempt_is_dead_lettered(tenant):
    with session_scope() as s:
        job = q.enqueue(s, tenant_id=tenant["id"], type="email.ingest", bot="email", idempotency_key="lease-last")
        job.status, job.attempts, job.max_attempts = JobStatus.running, 5, 5
        job.locked_by, job.locked_until = "worker-a", utcnow() - timedelta(seconds=1)
        jid = job.id
    with session_scope() as s:
        assert q.claim_next(s, tenant["id"], "worker-b") is None
        dead = s.get(Job, jid)
        assert dead.status is JobStatus.dead and "stopped responding" in dead.last_error


def test_finished_jobs_release_their_lease(tenant):
    from intellitech.worker import run_until_idle

    with session_scope() as s:
        q.enqueue(s, tenant_id=tenant["id"], type="email.ingest", bot="email", idempotency_key="release")
    run_until_idle(tenant["id"])
    with session_scope() as s:
        job = s.scalar(select(Job).where(Job.idempotency_key == "release"))
        assert job.status is JobStatus.succeeded and job.locked_until is None and job.locked_by is None


# ---- scheduler ----------------------------------------------------------------------------------------
def test_scheduler_due_jobs():
    from intellitech.scheduler import due_jobs

    s = get_settings()
    tz = ZoneInfo("America/New_York")
    tue_0812 = datetime(2026, 12, 15, 8, 12, tzinfo=tz)
    kinds = {j[0]: j[2] for j in due_jobs(tue_0812, None, s)}
    assert kinds["secretary.daily_briefing"] == "daily-briefing:2026-12-15"
    assert "email.ingest" in kinds and "monitoring.daily_report" not in kinds
    # Polling waits for the interval; the briefing is not sent late in the afternoon.
    late = due_jobs(datetime(2026, 12, 15, 14, 0, tzinfo=tz), datetime(2026, 12, 15, 13, 58, tzinfo=tz), s)
    assert late == []
    # Weekends: polling only.
    sat = {j[0] for j in due_jobs(datetime(2026, 12, 19, 8, 30, tzinfo=tz), None, s)}
    assert sat == {"email.ingest"}


def test_scheduler_tick_is_idempotent(tenant):
    from intellitech.scheduler import tick

    s = get_settings()
    tick(s, None)
    tick(s, None)  # a second scheduler, or a restart, in the same poll slot
    with session_scope() as sess:
        polls = list(sess.scalars(select(Job).where(Job.tenant_id == tenant["id"], Job.type == "email.ingest")))
    assert len(polls) == 1


# ---- ClamAV -------------------------------------------------------------------------------------------
class FakeClamd:
    """Speaks enough of clamd's INSTREAM protocol to test the client."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen()
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                cmd = conn.recv(10)
                if cmd.startswith(b"zPING"):
                    conn.sendall(b"PONG\0")
                    continue
                data = b""
                while True:
                    (n,) = struct.unpack(">I", self._exact(conn, 4))
                    if n == 0:
                        break
                    data += self._exact(conn, n)
                reply = b"stream: Win.Test.EICAR_HDB-1 FOUND\0" if storage.EICAR in data else b"stream: OK\0"
                conn.sendall(reply)

    @staticmethod
    def _exact(conn, n):
        buf = b""
        while len(buf) < n:
            buf += conn.recv(n - len(buf))
        return buf


def _use_clamav(monkeypatch, port):
    monkeypatch.setenv("INTELLITECH_MALWARE_SCANNER", "clamav")
    monkeypatch.setenv("INTELLITECH_CLAMAV_HOST", "127.0.0.1")
    monkeypatch.setenv("INTELLITECH_CLAMAV_PORT", str(port))
    get_settings.cache_clear()


def test_clamav_clean_and_infected(monkeypatch):
    clamd = FakeClamd()
    _use_clamav(monkeypatch, clamd.port)
    storage.validate_upload("ok.txt", "text/plain", b"hello " * 30000)  # spans several INSTREAM chunks
    with pytest.raises(storage.IntakeRejected, match="EICAR"):
        storage.validate_upload("bad.txt", "text/plain", storage.EICAR)
    assert checks.clamav_ping(get_settings())


def test_clamav_down_fails_closed(monkeypatch, tenant):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]  # nothing listens here
    _use_clamav(monkeypatch, port)
    with pytest.raises(storage.ScannerUnavailable):
        storage.validate_upload("ok.txt", "text/plain", b"hello")
    from intellitech.api import app

    with TestClient(app) as c:
        r = c.post(f"/tenants/{tenant['id']}/documents", data={"client_id": tenant["client_id"]},
                   files={"file": ("a.csv", b"Date,Amount\n2026-11-01,1.00\n", "text/csv")})
    assert r.status_code == 503


# ---- logs and admin -----------------------------------------------------------------------------------
def test_json_logs_redact_sensitive_values():
    from intellitech.logs import JsonFormatter

    rec = logging.LogRecord("x", logging.INFO, __file__, 1, "client SSN 123-45-6789 acct 123456789012", (), None)
    rec.token = "should-not-appear"
    out = json.loads(JsonFormatter().format(rec))
    assert "123-45-6789" not in out["msg"] and out["msg"].endswith("9012")
    assert out["token"] == "[redacted]"


def test_admin_cli_bootstraps_a_firm(capsys):
    from intellitech.admin import main

    main(["create-tenant", "Rivera CPAs", "rivera-cpas", "--owner", "Dana@Rivera.test"])
    tenant_id = capsys.readouterr().out.strip()
    main(["set-member", tenant_id, "sam@rivera.test", "staff"])
    main(["list-members", tenant_id])
    out = capsys.readouterr().out
    assert "owner       dana@rivera.test" in out and "staff       sam@rivera.test" in out
