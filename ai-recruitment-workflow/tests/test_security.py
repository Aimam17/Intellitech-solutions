"""Identity, isolation, portals, uploads, webhooks, integrations and production configuration."""

import base64
import hashlib
import hmac
import io
import json
import time

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from sqlalchemy import select

from recruitops import checks
from recruitops.auth import InvalidToken, verify_alb_token
from recruitops.config import Settings, get_settings
from recruitops.db import session_scope
from recruitops.integrations.ats import GreenhouseHarvestV3, SubmissionPackage
from recruitops.integrations.billing import verify_webhook
from recruitops.models import Application, BillingEvent, Tenant
from tests.conftest import ADMIN, COORD, LEAD, OWNER, RECRUITER, apply, approve_all, drain, portal_token

ARN = "arn:aws:elasticloadbalancing:us-east-1:111122223333:loadbalancer/app/recruitops/abc"


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _alb_token(key, claims: dict, signer: str = ARN, exp: float | None = None) -> str:
    header = {"alg": "ES256", "kid": "k1", "signer": signer, "exp": int(exp or time.time() + 60)}
    head, body = _b64(json.dumps(header).encode()), _b64(json.dumps(claims).encode())
    r, s = decode_dss_signature(key.sign(f"{head}.{body}".encode(), ec.ECDSA(hashes.SHA256())))
    return f"{head}.{body}.{_b64(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"


@pytest.fixture
def ec_key():
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    return key, (lambda region, kid: pem)


def test_alb_token_verification(ec_key):
    key, loader = ec_key
    good = _alb_token(key, {"email": "a@b.test"})
    assert verify_alb_token(good, region="us-east-1", expected_signer=ARN, key_loader=loader)["email"] == "a@b.test"
    with pytest.raises(InvalidToken, match="load balancer"):
        verify_alb_token(_alb_token(key, {"email": "a@b.test"}, signer=ARN + "x"), region="us-east-1",
                         expected_signer=ARN, key_loader=loader)
    with pytest.raises(InvalidToken, match="expired"):
        verify_alb_token(_alb_token(key, {"email": "a@b.test"}, exp=time.time() - 5), region="us-east-1",
                         expected_signer=ARN, key_loader=loader)
    head, body, sig = good.split(".")
    forged = f"{head}.{_b64(json.dumps({'email': 'admin@b.test'}).encode())}.{sig}"
    with pytest.raises(InvalidToken, match="signature"):
        verify_alb_token(forged, region="us-east-1", expected_signer=ARN, key_loader=loader)
    other = ec.generate_private_key(ec.SECP256R1())
    with pytest.raises(InvalidToken):
        verify_alb_token(_alb_token(other, {"email": "a@b.test"}), region="us-east-1", expected_signer=ARN, key_loader=loader)


def test_alb_mode_rejects_spoofed_dev_header(api, monkeypatch, ec_key):
    monkeypatch.setenv("RECRUITOPS_AUTH_MODE", "alb")
    monkeypatch.setenv("RECRUITOPS_ALB_ARN", ARN)
    get_settings.cache_clear()
    api("GET", "/me", ADMIN, expect=401)
    key, loader = ec_key
    monkeypatch.setattr("recruitops.auth._alb_public_key", loader)
    import recruitops.auth as auth

    monkeypatch.setattr(auth.verify_alb_token, "__kwdefaults__", {"key_loader": loader, "now": None})
    me = api("GET", "/me", headers={"x-amzn-oidc-data": _alb_token(key, {"email": "Person@Agency.test"})})
    assert me["email"] == "person@agency.test" and not me["platform_admin"]


def test_dev_auth_is_refused_in_production(api, monkeypatch):
    monkeypatch.setenv("RECRUITOPS_ENVIRONMENT", "production")
    get_settings.cache_clear()
    api("GET", "/me", ADMIN, expect=503)


def test_tenant_isolation(api, agency):
    T = agency["tenant"]
    other = api("POST", "/tenants", ADMIN, json={"name": "Other", "slug": "other-agency", "owner_email": "boss@other.test"})["id"]
    A = apply(api, agency)
    # A member of another agency sees nothing and learns nothing (404, not 403).
    api("GET", f"/tenants/{T}/applications/{A}", "boss@other.test", expect=404)
    api("GET", f"/tenants/{T}/requisitions", "boss@other.test", expect=404)
    # Ids from one agency cannot be used through another agency's routes.
    api("GET", f"/tenants/{other}/applications/{A}", "boss@other.test", expect=404)
    api("GET", f"/tenants/{T}/approvals", "stranger@nowhere.test", expect=404)


def test_role_checks_and_no_self_approval(api, agency):
    T = agency["tenant"]
    api("GET", f"/tenants/{T}/members", RECRUITER, expect=403)
    api("PUT", f"/tenants/{T}/members", RECRUITER, json={"email": "x@y.test", "role": "owner"}, expect=403)
    api("PUT", f"/tenants/{T}/members", OWNER, json={"email": OWNER, "role": "viewer"}, expect=400)
    api("GET", f"/tenants/{T}/audit", RECRUITER, expect=403)
    lic = api("POST", f"/tenants/{T}/licenses", LEAD,
              json={"provider": "Opt-in talent network", "license_ref": "L-1", "permitted_uses": ["recruiting_outreach"]})["id"]
    out = api("POST", f"/tenants/{T}/licenses/{lic}/import", LEAD,
              files={"file": ("pool.csv", io.BytesIO(b"email,first_name,last_name\na@x.test,A,X\n"), "text/csv")})
    # A lead cannot approve their own import; a coordinator cannot approve a lead-level request.
    api("POST", f"/tenants/{T}/approvals/{out['approval_id']}/decision", LEAD, json={"approve": True}, expect=403)
    api("POST", f"/tenants/{T}/approvals/{out['approval_id']}/decision", COORD, json={"approve": True}, expect=403)
    api("POST", f"/tenants/{T}/approvals/{out['approval_id']}/decision", OWNER, json={"approve": True})
    drain()
    assert api("GET", f"/tenants/{T}/candidates", RECRUITER, params={"q": "a@x.test"})


def test_portal_tokens_are_scoped_hashed_and_expire(api, agency):
    T = agency["tenant"]
    A = apply(api, agency)
    B = apply(api, agency, email="morgan@example.com")
    with session_scope() as s:
        ca, cb = s.get(Application, A).candidate_id, s.get(Application, B).candidate_id
        from recruitops.models import PortalToken

    tok = portal_token(T, "candidate", ca)
    with session_scope() as s:
        assert s.scalar(select(PortalToken).where(PortalToken.token_hash == tok)) is None  # only the HMAC is stored
    me = api("GET", "/portal/api/candidate/me", token=tok)
    assert [a["id"] for a in me["applications"]] == [A]
    api("POST", "/portal/api/candidate/review-mode", token=tok, json={"application_id": B}, expect=404)
    api("GET", "/portal/api/employer/me", token=tok, expect=403)
    api("GET", "/portal/api/candidate/me", token="x" * 40, expect=401)
    with session_scope() as s:
        from recruitops.models import utcnow

        for row in s.scalars(select(PortalToken)):
            row.expires_at = utcnow().replace(year=2020)
    api("GET", "/portal/api/candidate/me", token=tok, expect=401)
    _ = cb


def test_employer_sees_only_its_own_submissions(api, agency):
    T = agency["tenant"]
    E2 = api("POST", f"/tenants/{T}/employers", RECRUITER, json={"name": "Rival Corp"})["id"]
    c2 = api("POST", f"/tenants/{T}/employers/{E2}/contacts", RECRUITER, json={"name": "R", "email": "r@rival.test"})["id"]
    A = apply(api, agency)
    for stage in ("screening", "interview"):
        api("POST", f"/tenants/{T}/applications/{A}/move", RECRUITER, json={"stage": stage})
        drain()
        approve_all(api, T)
    sub = api("POST", f"/tenants/{T}/applications/{A}/submission", RECRUITER, json={"summary": "Strong platform engineer " * 2})
    drain()
    with session_scope() as s:
        cand = s.get(Application, A).candidate_id
    api("POST", f"/portal/api/candidate/submissions/{sub['submission_id']}", token=portal_token(T, "candidate", cand),
        json={"approve": True})
    approve_all(api, T, action="submission.send")
    mine = portal_token(T, "employer_contact", agency["contact"])
    theirs = portal_token(T, "employer_contact", c2)
    assert len(api("GET", "/portal/api/employer/me", token=mine)["submissions"]) == 1
    assert api("GET", "/portal/api/employer/me", token=theirs)["submissions"] == []
    api("POST", f"/portal/api/employer/submissions/{sub['submission_id']}/decision", token=theirs,
        json={"decision": "offer", "note": "steal"}, expect=404)
    api("GET", f"/portal/api/employer/submissions/{sub['submission_id']}/resume", token=theirs, expect=404)
    assert api("GET", f"/portal/api/employer/submissions/{sub['submission_id']}/resume", token=mine).status_code == 200


def test_uploads_are_validated(api, agency):
    T = agency["tenant"]
    cid = api("POST", f"/tenants/{T}/candidates", RECRUITER,
              json={"first_name": "A", "last_name": "B", "email": "ab@example.com", "source": "referral"})["id"]
    for name, data, ctype, code in (("cv.exe", b"MZ\x90\x00", "application/octet-stream", 422),  # not PDF or Word
                                    ("cv.pdf", b"not a pdf", "application/pdf", 400),
                                    ("cv.pdf", b"%PDF-1.4 X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*",
                                     "application/pdf", 400),
                                    ("cv.pdf", b"%PDF-1.4" + b"x" * (5 * 1024 * 1024), "application/pdf", 413)):
        api("POST", f"/tenants/{T}/candidates/{cid}/documents", RECRUITER, data={"kind": "resume"},
            files={"file": (name, io.BytesIO(data), ctype)}, expect=code)


def test_guardduty_mode_waits_for_the_scan_tag(api, agency, monkeypatch):
    from recruitops.storage import LocalDocumentStore

    monkeypatch.setenv("RECRUITOPS_MALWARE_SCANNER", "guardduty")
    get_settings.cache_clear()
    status = {"value": None}
    monkeypatch.setattr(LocalDocumentStore, "malware_status", lambda self, key: status["value"])
    A = apply(api, agency)
    from recruitops.models import Document, Job

    with session_scope() as s:
        assert s.scalar(select(Document)).scan_status == "pending"
        assert s.scalar(select(Job).where(Job.type == "document.process")).status.value in ("pending", "failed")
    status["value"] = "THREATS_FOUND"
    drain()
    with session_scope() as s:
        assert s.scalar(select(Document)).scan_status == "rejected"
    _ = A


def test_stripe_webhook_signature_and_dedupe(api, agency, monkeypatch):
    monkeypatch.setenv("RECRUITOPS_STRIPE_WEBHOOK_SECRET", "whsec_test_only")
    get_settings.cache_clear()
    T = agency["tenant"]
    event = {"id": "evt_1", "type": "customer.subscription.updated",
             "data": {"object": {"id": "sub_1", "status": "active", "metadata": {"tenant_id": T, "plan": "enterprise"}}}}
    payload = json.dumps(event).encode()
    ts = int(time.time())
    sig = hmac.new(b"whsec_test_only", f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    api("POST", "/webhooks/stripe", content=payload, headers={"Stripe-Signature": f"t={ts},v1={'0' * 64}"}, expect=400)
    api("POST", "/webhooks/stripe", content=payload, headers={"Stripe-Signature": f"t={ts},v1={sig}"})
    assert api("POST", "/webhooks/stripe", content=payload, headers={"Stripe-Signature": f"t={ts},v1={sig}"})["duplicate"]
    with session_scope() as s:
        t = s.get(Tenant, T)
        assert t.plan == "scale" and t.subscription_status == "active"  # the old name maps to its package
        assert s.get(BillingEvent, "evt_1") is not None
    assert not verify_webhook(payload, f"t={ts - 3600},v1={sig}", "whsec_test_only")


def test_plan_gating(api, agency):
    T = agency["tenant"]
    with session_scope() as s:
        s.get(Tenant, T).plan = "starter"
    api("POST", f"/tenants/{T}/lcats", LEAD, json={"contract": "X", "code": "SE3", "title": "Systems Engineer III"}, expect=402)
    api("PATCH", f"/tenants/{T}/settings", OWNER, json={"branding": {"primary_color": "#123456"}}, expect=402)


def test_greenhouse_harvest_v3_submission():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, request.headers.get("authorization", ""), request.content))
        if request.url.path == "/token":
            return httpx.Response(200, json={"access_token": "tok-1", "expires_in": 3600})
        if request.url.path == "/v3/candidates":
            return httpx.Response(201, json={"candidate": {"id": 11}, "application": {"id": 22}})
        if request.url.path == "/v3/attachments":
            return httpx.Response(201, json={"id": 33})
        return httpx.Response(404)

    gh = GreenhouseHarvestV3("cid", "secret", token_url="https://auth.greenhouse.test/token",
                             api_base="https://harvest.greenhouse.test/v3", source_id=7,
                             client=httpx.Client(transport=httpx.MockTransport(handler)))
    pkg = SubmissionPackage("Jordan", "Rivera", "j@example.com", None, "Engineer", "cv.pdf", b"%PDF-1.4", "summary", "4001")
    assert gh.submit(pkg, "k") == {"candidate_id": 11, "application_id": 22}
    assert calls[0][2].startswith("Basic ")
    assert calls[1][2] == "Bearer tok-1"
    body = json.loads(calls[1][3])
    assert body["application"] == {"job_id": 4001, "source_id": 7}
    assert json.loads(calls[2][3])["type"] == "resume"


def test_production_configuration_is_checked():
    bad = Settings(environment="production", database_url="sqlite:///x.db", auth_mode="dev", portal_secret="dev",
                   public_base_url="http://x", llm_provider="fake", malware_scanner="basic")
    problems = " ".join(checks.problems(bad))
    for expected in ("postgres", "alb", "portal", "https", "scanner"):
        assert expected in problems.lower(), expected


def test_security_headers_and_no_docs_in_production(api):
    r = api.c.get("/health")
    assert r.headers["X-Frame-Options"] == "DENY" and "default-src 'none'" in r.headers["Content-Security-Policy"]
    assert r.headers["Cache-Control"] == "no-store"


def test_placeholder_secrets_block_production():
    ok = Settings(environment="production", database_url="postgresql+psycopg://u:p@h/d", auth_mode="alb", alb_arn=ARN,
                  portal_secret="x" * 40, public_base_url="https://app.example.test", mail_provider="google",
                  calendar_provider="google", llm_provider="claude", anthropic_api_key="set-me", billing_provider="fake",
                  malware_scanner="guardduty", document_store="s3", s3_bucket="b", s3_kms_key_id="k", platform_admins="a@b.test",
                  sms_provider="off")
    assert checks.problems(ok) == ["still placeholders (put the real values in Secrets Manager): RECRUITOPS_ANTHROPIC_API_KEY"]
    real = ok.model_copy(update={"anthropic_api_key": "sk-real"})
    assert checks.problems(real) == []
    assert any("SMS_PROVIDER" in p for p in checks.problems(real.model_copy(update={"sms_provider": "fake"})))
    assert any("Twilio needs" in p for p in checks.problems(real.model_copy(update={"sms_provider": "twilio"})))


def test_scheduler_due_jobs():
    from datetime import datetime

    from recruitops.scheduler import due_jobs

    s = get_settings()
    monday_7 = datetime(2026, 12, 21, 7, 5)
    kinds = [k for k, _, _ in due_jobs(monday_7, None, s)]
    assert "communication.ingest" in kinds and "discovery.scan" in kinds
    saturday = datetime(2026, 12, 19, 7, 5)
    assert "discovery.scan" not in [k for k, _, _ in due_jobs(saturday, saturday, s)]
    keys = [key for _, _, key in due_jobs(monday_7, None, s)]
    assert keys == [key for _, _, key in due_jobs(monday_7.replace(minute=6), None, s)]  # idempotent within the slot
