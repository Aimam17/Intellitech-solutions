import pytest
from sqlalchemy import select

from intellitech import providers
from intellitech.config import get_settings
from intellitech.db import init_db, session_scope
from intellitech.models import Client, Job, JobStatus, Tenant, utcnow
from intellitech.worker import run_until_idle


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("INTELLITECH_DATABASE_URL", f"sqlite:///{tmp_path}/test.db")
    monkeypatch.setenv("INTELLITECH_DOCUMENT_STORE_PATH", str(tmp_path / "docs"))
    monkeypatch.setenv("INTELLITECH_LLM_PROVIDER", "fake")
    monkeypatch.setenv("INTELLITECH_MAIL_PROVIDER", "fake")
    monkeypatch.setenv("INTELLITECH_CALENDAR_PROVIDER", "fake")
    monkeypatch.setenv("INTELLITECH_RETRY_BASE_SECONDS", "0")
    monkeypatch.setenv("INTELLITECH_FAKE_STATE_DIR", str(tmp_path / "fake"))
    get_settings.cache_clear()
    providers.reset_fakes()
    init_db(f"sqlite:///{tmp_path}/test.db")
    yield
    get_settings.cache_clear()


@pytest.fixture
def tenant():
    with session_scope() as s:
        t = Tenant(name="Test CPAs", slug="test-cpas")
        s.add(t)
        s.flush()
        c = Client(tenant_id=t.id, name="Maria Gomez", email_addresses=["maria@gomezdesign.com"], verified=True,
                   assigned_accountant="Dana Rivera, CPA")
        s.add(c)
        s.flush()
        return {"id": t.id, "client_id": c.id}


@pytest.fixture
def mail(tenant):
    return providers.mail_for(tenant["id"], get_settings())


def drain(tenant_id: str, rounds: int = 30) -> None:
    """Run the queue to completion, making rescheduled jobs due immediately."""
    for _ in range(rounds):
        with session_scope() as s:
            for j in s.scalars(select(Job).where(Job.tenant_id == tenant_id,
                                                 Job.status.in_([JobStatus.pending, JobStatus.failed]))):
                j.next_run_at = utcnow()
        if run_until_idle(tenant_id) == 0:
            return
