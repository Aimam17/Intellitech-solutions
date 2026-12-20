"""Identity, roles, isolation, policy, production configuration and the web layer."""

import base64
import json
import time

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from ebookflow import checks, policy
from ebookflow.auth import InvalidToken, verify_alb_token
from ebookflow.config import Settings, get_settings
from ebookflow.integrations.commerce import verify_shopify_webhook
from tests.conftest import ADMIN, EDITOR, OWNER, PRODUCER, PUBLISHER, new_story

ARN = "arn:aws:elasticloadbalancing:us-east-1:111122223333:loadbalancer/app/ebookflow/abc"


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _token(key, claims, signer=ARN, exp=None):
    head = _b64(json.dumps({"alg": "ES256", "kid": "k", "signer": signer, "exp": int(exp or time.time() + 60)}).encode())
    body = _b64(json.dumps(claims).encode())
    r, s = decode_dss_signature(key.sign(f"{head}.{body}".encode(), ec.ECDSA(hashes.SHA256())))
    return f"{head}.{body}.{_b64(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"


def test_alb_token_verification():
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    loader = lambda region, kid: pem  # noqa: E731
    assert verify_alb_token(_token(key, {"email": "a@b.test"}), region="us-east-1", expected_signer=ARN, key_loader=loader)
    for bad in (_token(key, {"email": "a"}, signer=ARN + "x"), _token(key, {"email": "a"}, exp=time.time() - 5),
                _token(ec.generate_private_key(ec.SECP256R1()), {"email": "a"})):
        with pytest.raises(InvalidToken):
            verify_alb_token(bad, region="us-east-1", expected_signer=ARN, key_loader=loader)


def test_dev_sign_in_refused_in_production(api, monkeypatch):
    monkeypatch.setenv("EBOOKFLOW_ENVIRONMENT", "production")
    get_settings.cache_clear()
    api("GET", "/me", ADMIN, expect=503)


def test_production_configuration_is_checked():
    problems = " ".join(checks.problems(Settings(environment="production", database_url="sqlite:///x.db")))
    for expected in ("PostgreSQL", "'alb'", "DOWNLOAD_SECRET", "https", "LLM_PROVIDER", "IMAGE_PROVIDER", "SHOPIFY_PROVIDER", "S3"):
        assert expected in problems, expected
    good = Settings(environment="production", database_url="postgresql+psycopg://u:p@h/d", auth_mode="alb", alb_arn=ARN,
                    download_secret="x" * 40, public_base_url="https://shop.example", llm_provider="claude",
                    anthropic_api_key="set-me", image_provider="openai", openai_api_key="k", tts_provider="elevenlabs",
                    elevenlabs_api_key="k", elevenlabs_voice_id="v", shopify_provider="shopify", shopify_shop="a.myshopify.com",
                    shopify_client_id="c", shopify_client_secret="s", shopify_webhook_secret="w", mail_provider="ses",
                    document_store="s3", s3_bucket="b", s3_kms_key_id="k", malware_scanner="guardduty", platform_admins="a@b.test")
    assert checks.problems(good) == ["still placeholders (put the real values in Secrets Manager): EBOOKFLOW_ANTHROPIC_API_KEY"]


def test_policy_table():
    s = get_settings()
    for action in ("content.third_party_ip", "children.collect_personal_data", "ads.target_children",
                   "publish.without_disclosure", "marketplace.scrape", "kdp.unofficial_automation"):
        assert policy.decide(action, s).mode == policy.Mode.FORBIDDEN
    for action in ("manuscript.approve", "story.final_approve", "kdp.submit", "idea.approve"):
        assert policy.decide(action, s).mode == policy.Mode.HUMAN_ONLY
    assert policy.decide("brand.new.thing", s).mode == policy.Mode.APPROVAL
    assert policy.decide("brand.new.thing", s).required_role == "owner"
    assert policy.decide("refund.issue", s, amount_usd=1).mode == policy.Mode.APPROVAL


def test_tenant_isolation_and_roles(api, studio):
    T = studio["tenant"]
    other = api("POST", "/tenants", ADMIN, json={"name": "Other", "slug": "other-studio", "owner_email": "boss@other.test"})["id"]
    sid = new_story(api, studio)
    api("GET", f"/tenants/{T}/stories/{sid}", "boss@other.test", expect=404)
    api("GET", f"/tenants/{other}/stories/{sid}", "boss@other.test", expect=404)
    api("GET", f"/tenants/{T}/approvals", "stranger@nowhere.test", expect=404)
    api("GET", f"/tenants/{T}/members", PUBLISHER, expect=403)
    api("PUT", f"/tenants/{T}/members", OWNER, json={"email": OWNER, "role": "viewer"}, expect=400)
    api("GET", f"/tenants/{T}/audit", PRODUCER, expect=403)
    api("POST", f"/tenants/{T}/franchises/{studio['franchise']}/trademark-check", EDITOR,
        json={"cleared": True, "note": "editors cannot clear trademarks"}, expect=403)


def test_no_self_approval(api, studio):
    T = studio["tenant"]
    api("PUT", f"/tenants/{T}/members", OWNER, json={"email": "pub2@studio.test", "role": "publisher"})
    sup = api("POST", f"/tenants/{T}/suppliers", PUBLISHER, json={"name": "S", "kind": "offset", "lead_time_days": 7})
    assert sup["id"]
    products = []  # a price change needs a product; use the approval path directly
    from ebookflow.db import session_scope
    from ebookflow.models import Product

    with session_scope() as s:
        p = Product(tenant_id=T, sku="EB-X", format="ebook", title="X", price=4.99)
        s.add(p)
        s.flush()
        products.append(p.id)
    r = api("POST", f"/tenants/{T}/products/{products[0]}/price", PUBLISHER, json={"price": 5.99, "reason": "seasonal change"})
    api("POST", f"/tenants/{T}/approvals/{r['approval_id']}/decision", PUBLISHER, json={"approve": True}, expect=403)
    api("POST", f"/tenants/{T}/approvals/{r['approval_id']}/decision", "pub2@studio.test", json={"approve": True})


def test_content_rules_at_the_api(api, studio):
    T = studio["tenant"]
    api("POST", f"/tenants/{T}/characters", PRODUCER, json={"franchise_id": studio["franchise"], "name": "Pikachu"}, expect=422)
    api("POST", f"/tenants/{T}/franchises", PRODUCER, json={"name": "Hogwarts Friends"}, expect=422)
    idea = api("POST", f"/tenants/{T}/ideas", PRODUCER, json={"title": "Sonic Races", "topic": "racing"})
    assert idea["status"] == "blocked" and "sonic" in idea["checks"]["rights"]


def test_webhook_signature_function():
    body = b'{"id":1}'
    import hashlib
    import hmac as _hmac

    good = base64.b64encode(_hmac.new(b"s", body, hashlib.sha256).digest()).decode()
    assert verify_shopify_webhook(body, good, "s")
    assert not verify_shopify_webhook(body, good, "other") and not verify_shopify_webhook(body, "", "s")


def test_uploads_are_checked(api, studio):
    T = studio["tenant"]
    api("POST", f"/tenants/{T}/trends/imports", PRODUCER, data={"source": "social", "authorization": "our exports"},
        files={"file": ("x.exe", b"MZ\x90\x00", "application/octet-stream")}, expect=400)
    eicar = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"
    api("POST", f"/tenants/{T}/trends/imports", PRODUCER, data={"source": "social", "authorization": "our exports"},
        files={"file": ("x.csv", eicar, "text/csv")}, expect=400)
    api("POST", f"/tenants/{T}/assets/licensed", PRODUCER, data={"kind": "music", "license_ref": "lic-123",
        "commercial_use": "true"}, files={"file": ("song.png", b"\x89PNG\r\n\x1a\n0000", "image/png")}, expect=400)


def test_security_headers(api):
    r = api.c.get("/health")
    assert r.headers["X-Frame-Options"] == "DENY" and "default-src 'none'" in r.headers["Content-Security-Policy"]


def test_scheduler_jobs():
    from datetime import datetime

    from ebookflow.scheduler import due_jobs

    s = get_settings()
    monday_7 = datetime(2026, 12, 21, 7, 5)
    kinds = [k for k, _, _ in due_jobs(monday_7, s)]
    assert "trend.score" in kinds and "report.weekly" not in kinds
    assert "report.weekly" in [k for k, _, _ in due_jobs(datetime(2026, 12, 21, 8, 10), s)]
    # keys carry the period, so a job due in overlapping windows is still enqueued once
    assert len({key for _, _, key in due_jobs(monday_7, s) + due_jobs(datetime(2026, 12, 21, 7, 50), s)}) == len(
        {k for k, _, _ in due_jobs(monday_7, s) + due_jobs(datetime(2026, 12, 21, 7, 50), s)})
    assert "trend.score" not in [k for k, _, _ in due_jobs(datetime(2026, 12, 22, 7, 5), s)]
    assert [k for k, _, _ in due_jobs(datetime(2026, 12, 22, 6, 1), s)] == ["sales.reconcile"]
