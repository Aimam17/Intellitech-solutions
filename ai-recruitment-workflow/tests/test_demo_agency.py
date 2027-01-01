"""The demo agency: invented data through the real API and worker, never contacting anyone."""

import pytest
from sqlalchemy import func, select

from recruitops import demo_agency, providers
from recruitops.config import get_settings
from recruitops.db import session_scope
from recruitops.integrations.mail import FakeMailProvider
from recruitops.models import Application, CandidateBrief, ClientInvoice, Inquiry, Tenant
from recruitops.saas import refresh_sandbox


@pytest.fixture
def seeded():
    return demo_agency.seed("Demo Talent Partners", "demo", "owner@demo.example.com")


def test_seed_builds_the_whole_story(seeded):
    assert seeded["clients"] == 3 and seeded["roles"] == 5 and seeded["candidates"] == 20
    with session_scope() as s:
        T = seeded["tenant_id"]
        t = s.get(Tenant, T)
        assert t.plan == "scale" and t.sandbox and t.settings["demo"] is True
        assert s.scalar(select(func.count()).select_from(Application).where(Application.tenant_id == T)) == 20
        assert s.scalar(select(func.count()).select_from(Inquiry).where(Inquiry.tenant_id == T)) == 3
        assert s.scalar(select(func.count()).select_from(CandidateBrief).where(CandidateBrief.tenant_id == T)) == 1
        assert s.scalar(select(func.count()).select_from(ClientInvoice).where(ClientInvoice.tenant_id == T)) == 1


def test_seed_refuses_a_taken_slug(seeded):
    with pytest.raises(ValueError, match="already exists"):
        demo_agency.seed("Again", "demo", "owner@demo.example.com")


def test_a_demo_agency_never_gets_real_mail_or_live_data(seeded, monkeypatch):
    T = seeded["tenant_id"]
    monkeypatch.setenv("RECRUITOPS_MAIL_PROVIDER", "google")
    get_settings.cache_clear()
    assert isinstance(providers.mail_for(T, get_settings()), FakeMailProvider)
    with session_scope() as s:
        t = s.get(Tenant, T)
        refresh_sandbox(t)  # paid and onboarded agencies leave test-data mode; a demo never does
        assert t.sandbox


def test_a_demo_agency_refuses_real_addresses(seeded, api):
    r = api.c.post("/api/v1/agencies/demo/candidates", headers={"Idempotency-Key": "demo-real-1"},
                 data={"full_name": "Real Person", "email": "someone@gmail.com", "consent_processing": "true"})
    assert r.status_code == 403
