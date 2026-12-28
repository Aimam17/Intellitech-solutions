"""Tenant isolation, consent scopes, roles, forged jobs, photo metadata, authorized textures, privacy controls."""

import io

from conftest import ADMIN, ESTIMATOR, INSTALLER, MANAGER, OTHER_OWNER, OWNER, contractor_project, drain, homeowner_token, make_company
from PIL import Image
from sqlalchemy import select

from floorflow import policy
from floorflow.config import get_settings
from floorflow.db import session_scope
from floorflow.models import AuditEvent, Capture, Homeowner, Job, JobStatus, Project, utcnow
from floorflow.providers import store_for
from floorflow.services import samples


def test_companies_cannot_see_each_other(api, company):
    T = company["tenant"]
    R = make_company(api, "rival-floors", OTHER_OWNER)
    P, m = contractor_project(api, company)
    api("GET", f"/tenants/{T}/projects/{P}", OTHER_OWNER, expect=404)  # not a member: the company is not revealed
    api("GET", f"/tenants/{R}/projects/{P}", OTHER_OWNER, expect=404)  # not theirs, not shared
    api("GET", f"/tenants/{R}/models/{m['id']}", OTHER_OWNER, expect=404)
    api("GET", f"/tenants/{R}/catalog/{company['products']['LVP-CO-7']}/revisions", OTHER_OWNER, expect=404)
    assert api("GET", f"/tenants/{R}/leads", OTHER_OWNER) == []


def test_roles(api, company):
    T = company["tenant"]
    P, m = contractor_project(api, company)
    api("GET", f"/tenants/{T}/projects/{P}", INSTALLER)  # installers see the job
    api("POST", f"/tenants/{T}/projects", INSTALLER, json={"title": "x"}, expect=403)
    api("POST", f"/tenants/{T}/rate-cards", ESTIMATOR, json={"name": "x", "rates": {}}, expect=403)
    api("PUT", f"/tenants/{T}/members", MANAGER, json={"email": "x@floors.test", "role": "owner"}, expect=403)
    api("GET", f"/tenants/{T}/audit", MANAGER, expect=403)
    api("POST", "/tenants", OWNER, json={"name": "x", "slug": "xxx", "owner_email": "a@b.co"}, expect=403)
    api("DELETE", f"/tenants/{T}/members/{OWNER}", OWNER, expect=409)  # last owner stays


def test_share_scopes_and_revocation(api, company, homeowner):
    T, tok, P = company["tenant"], homeowner["token"], homeowner["project"]
    api("POST", f"/homeowner/projects/{P}/share", token=tok, json={"company_ids": [T], "scopes": ["design"]})
    seen = api("GET", f"/tenants/{T}/projects/{P}", ESTIMATOR)
    assert seen["customer_email"] is None and seen["captures"] == [] and seen.get("address") is None
    api("GET", f"/tenants/{T}/captures/{homeowner['capture']}/image", ESTIMATOR, expect=404)
    api("DELETE", f"/homeowner/projects/{P}/share/{T}", token=tok)
    api("GET", f"/tenants/{T}/projects/{P}", ESTIMATOR, expect=404)
    # a rival that does not serve the ZIP cannot be chosen
    R = make_company(api, "far-floors", OTHER_OWNER, zips=("10001",))
    api("POST", f"/homeowner/projects/{P}/share", token=tok, json={"company_ids": [R]}, expect=422)


def test_homeowners_are_isolated(api, homeowner):
    other = homeowner_token(api, "someone@example.com")
    api("GET", f"/homeowner/projects/{homeowner['project']}", token=other, expect=404)
    api("GET", f"/homeowner/captures/{homeowner['capture']}/image", token=other, expect=404)
    api("GET", "/homeowner/projects", token="forged-token", expect=401)


def test_signin_does_not_reveal_accounts(api):
    a = api("POST", "/homeowner/signin", json={"email": "new@example.com"})
    b = api("POST", "/homeowner/signin", json={"email": "new@example.com"})
    assert a.keys() == b.keys() and a["sent"] is True


def test_photo_metadata_is_stripped(api, homeowner):
    tok, P = homeowner["token"], homeowner["project"]
    im = Image.fromarray(samples.room_photo()[:, :, ::-1])
    exif = Image.Exif()
    exif[0x010F] = "PhoneMaker"
    buf = io.BytesIO()
    im.save(buf, format="JPEG", exif=exif.tobytes())
    cap = api("POST", f"/homeowner/projects/{P}/captures", token=tok, files={"file": ("x.jpg", io.BytesIO(buf.getvalue()), "image/jpeg")})
    with session_scope() as s:
        key = s.get(Capture, cap["id"]).storage_key
    stored = store_for(get_settings()).get(key)
    assert not Image.open(io.BytesIO(stored)).getexif()


def test_forged_job_cannot_reach_another_company(api, company):
    R = make_company(api, "rival-floors", OTHER_OWNER)
    P, m = contractor_project(api, company)
    with session_scope() as s:
        s.add(Job(tenant_id=R, type="model.build", bot="modeling", payload={"project_id": P, "room_model_id": m["id"]},
                  idempotency_key="forged", next_run_at=utcnow()))
    drain()
    with session_scope() as s:
        j = s.scalar(select(Job).where(Job.idempotency_key == "forged"))
        assert j.status == JobStatus.dead


def test_unauthorized_textures_never_render(api, company):
    T, prod = company["tenant"], company["products"]["LVP-CO-7"]
    api("POST", f"/tenants/{T}/catalog/{prod}/texture", MANAGER, data={"authorized": "false", "source": "scraped", "tile_ft": "4"},
        files={"file": ("t.png", io.BytesIO(samples_png((255, 0, 255))), "image/png")})
    from floorflow.agents.space import texture_for
    from floorflow.models import Product

    class Ctx:
        store = store_for(get_settings())

    with session_scope() as s:
        tex = texture_for(Ctx, s.get(Product, prod), {"pattern": "straight"}, 10, 10)
    assert not ((tex[:, :, 0] > 200) & (tex[:, :, 1] < 50) & (tex[:, :, 2] > 200)).mean() > 0.5  # not the magenta upload


def samples_png(bgr):
    import cv2
    import numpy as np

    img = np.zeros((64, 64, 3), np.uint8)
    img[:] = bgr
    return cv2.imencode(".png", img)[1].tobytes()


def test_policy_forbids_and_fails_closed():
    assert policy.decide("price.invent").mode == policy.Mode.FORBIDDEN
    assert policy.decide("quote.final_unverified").mode == policy.Mode.FORBIDDEN
    d = policy.decide("something.new")
    assert d.mode == policy.Mode.APPROVAL and d.required_role == "manager"


def test_upload_validation(api, homeowner):
    tok, P = homeowner["token"], homeowner["project"]
    api("POST", f"/homeowner/projects/{P}/captures", token=tok, files={"file": ("x.exe", io.BytesIO(b"MZ\x90\x00"), "application/octet-stream")},
        expect=422)
    api("POST", f"/homeowner/projects/{P}/captures", token=tok, files={"file": ("x.jpg", io.BytesIO(b"<html>"), "image/jpeg")}, expect=422)


def test_homeowner_export_and_delete(api, company, homeowner):
    T, tok, P = company["tenant"], homeowner["token"], homeowner["project"]
    api("POST", f"/homeowner/projects/{P}/share", token=tok, json={"company_ids": [T], "scopes": ["design", "photos", "contact"]})
    data = api("GET", "/homeowner/me/export", token=tok)
    assert data["homeowner"]["email"] == "pat@example.com" and data["projects"]
    with session_scope() as s:
        key = s.get(Capture, homeowner["capture"]).storage_key
    api("DELETE", "/homeowner/me", token=tok)
    api("GET", "/homeowner/projects", token=tok, expect=401)  # links revoked
    api("GET", f"/tenants/{T}/projects/{P}", ESTIMATOR, expect=404)  # shares revoked
    with session_scope() as s:
        h = s.scalar(select(Homeowner).where(Homeowner.deleted_at.is_not(None)))
        assert h.email != "pat@example.com"
        assert s.get(Project, P).customer_email is None and s.get(Capture, homeowner["capture"]) is None
        assert s.scalar(select(AuditEvent).where(AuditEvent.action == "homeowner.deleted"))
    try:
        store_for(get_settings()).get(key)
        raise AssertionError("photo still stored")
    except (FileNotFoundError, KeyError):
        pass


def test_widget_render_is_stateless_and_quote_needs_consent(api):
    T = make_company(api, "retail-floors", OTHER_OWNER, modules=("white_label",))
    from floorflow.services.catalog import sample_csv

    api("POST", f"/tenants/{T}/catalog/import", OTHER_OWNER, files={"file": ("c.csv", io.BytesIO(sample_csv()), "text/csv")})
    drain()
    w = api("PUT", f"/tenants/{T}/widget", OTHER_OWNER, json={"allowed_origins": ["https://shop.example.com"]})
    key = w["widget_key"]
    page = api("GET", f"/v/{key}")
    assert "frame-ancestors https://shop.example.com" in page.headers["content-security-policy"]
    prod = api("GET", f"/widget/{key}/config")["products"][0]["id"]
    with session_scope() as s:
        before = s.scalar(select(Capture.id))
    out = api("POST", f"/widget/{key}/render", data={"product_id": prod},
              files={"file": ("r.jpg", io.BytesIO(samples.room_photo_jpeg()), "image/jpeg")})
    assert out.content[:2] == b"\xff\xd8"
    with session_scope() as s:
        assert s.scalar(select(Capture.id)) == before  # nothing stored
    form = {"email": "v@example.com", "name": "Vi", "zip": "78701", "product_id": prod}
    api("POST", f"/widget/{key}/request", data={**form, "consent_contact": "false"}, expect=422)
    api("POST", f"/widget/{key}/request", data={**form, "consent_contact": "true"}, expect=201)
    lead = api("GET", f"/tenants/{T}/leads", OTHER_OWNER)[0]
    assert lead["source"] == "widget"
    api("GET", "/v/not-a-key", expect=404)
    api("PUT", f"/tenants/{T}/widget", OTHER_OWNER, json={"allowed_origins": ["http://insecure.example.com"]}, expect=422)


def test_lead_fee_only_with_platform_and_company_opt_in(api, company):
    from floorflow.admin import main as admin

    seed = homeowner_token(api)
    admin(["marketplace-fees", "--enable"])
    P = api("POST", "/homeowner/projects", token=seed, json={"title": "Den", "zip": "78701", "preferences": {"categories": ["lvp"]}})["id"]
    T = company["tenant"]
    api("POST", f"/homeowner/projects/{P}/share", token=seed, json={"company_ids": [T]})
    assert api("GET", f"/tenants/{T}/leads", ESTIMATOR)[0]["fee"] is None  # company has not accepted fees
    api("PATCH", f"/tenants/{T}/profile", OWNER, json={"settings": {"lead_fee_accepted": "35.00"}})
    P2 = api("POST", "/homeowner/projects", token=seed, json={"title": "Den 2", "zip": "78701", "preferences": {"categories": ["lvp"]}})["id"]
    api("POST", f"/homeowner/projects/{P2}/share", token=seed, json={"company_ids": [T]})
    fees = [lead["fee"] for lead in api("GET", f"/tenants/{T}/leads", ESTIMATOR)]
    assert sorted(f for f in fees if f is not None) == ["35.00"]


def test_management_requires_admin_and_token(api):
    from conftest import Api

    from floorflow.management import app

    m = Api(app)
    m("GET", "/manage/tenants", ADMIN, expect=403)
    m("GET", "/manage/tenants", OWNER, headers={"X-Management-Token": "test-management-token-0123456789abcdef"}, expect=403)
    assert isinstance(m("GET", "/manage/tenants", ADMIN, headers={"X-Management-Token": "test-management-token-0123456789abcdef"}), list)
