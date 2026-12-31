"""Database-enforced agency separation (PostgreSQL row-level security). Runs only against PostgreSQL as an ordinary
role (RECRUITOPS_TEST_DATABASE_URL with RECRUITOPS_TEST_DATABASE_ADMIN_URL); superusers skip row security."""

import pytest
from sqlalchemy import select, text

from recruitops.db import bind_tenant, rls_policy, rls_tables, session_scope
from recruitops.models import Candidate
from tests.conftest import ADMIN, OWNER, PG_ADMIN_URL, PG_URL, RECRUITER, apply

pg_only = pytest.mark.skipif(not (PG_URL and PG_ADMIN_URL), reason="needs PostgreSQL as an ordinary role")


def test_every_tenant_table_gets_a_policy():
    names = {n for n, _ in rls_tables()}
    assert {"candidates", "messages", "documents", "jobs", "candidate_briefs", "client_invoices"} <= names
    assert "tenants" not in names and "api_idempotency" not in names
    assert "tenant_id IS NULL" in rls_policy(True) and "tenant_id IS NULL" not in rls_policy(False)


@pg_only
def test_a_bound_transaction_cannot_see_or_write_another_agency(api, agency):
    A = agency["tenant"]
    apply(api, agency)
    B = api("POST", "/tenants", ADMIN, json={"name": "Other Agency", "slug": "other", "plan": "scale", "owner_email": OWNER})["id"]
    api("POST", f"/tenants/{B}/candidates", OWNER, json={"first_name": "Bo", "last_name": "Other", "email": "bo@other.test",
                                                         "source": "referral"})
    with session_scope() as s:
        assert s.scalar(text("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user")) is False
        assert len(list(s.scalars(select(Candidate.id)))) == 2  # unbound platform work sees both agencies
        bind_tenant(s, A)
        assert [c.email for c in s.scalars(select(Candidate))] == ["jordan.rivera@example.com"]
        assert s.scalar(select(Candidate).where(Candidate.email == "bo@other.test")) is None
    with pytest.raises(Exception, match="row-level security"):
        with session_scope() as s:
            bind_tenant(s, A)
            s.add(Candidate(tenant_id=B, first_name="X", last_name="Y", email="x@y.test", source="referral"))
            s.flush()
    with session_scope() as s:  # an update aimed at the other agency touches nothing
        bind_tenant(s, A)
        n = s.execute(text("UPDATE candidates SET headline = 'x' WHERE tenant_id = :b"), {"b": B}).rowcount
        assert n == 0
    # The API still works for both agencies, each bound to its own.
    assert api("GET", f"/tenants/{B}/candidates", OWNER)
    assert api("GET", f"/tenants/{A}/candidates", RECRUITER)
