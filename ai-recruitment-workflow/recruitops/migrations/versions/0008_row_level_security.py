"""row-level security: every table with a tenant_id hides and refuses other agencies' rows once a transaction is
bound to an agency (SELECT set_config('app.tenant_id', ...)); unbound platform work is unchanged

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-31 19:30:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# (table, tenant_id nullable) at the time of this migration. New tables with a tenant_id add their own policy in
# their migration (recruitops.db.apply_rls).
TABLES = [
    ("access_reviews", False),
    ("agent_controls", False),
    ("assessments", False),
    ("audit_events", False),
    ("billing_events", True),
    ("career_trial_claims", False),
    ("cash_balances", False),
    ("data_licenses", False),
    ("employers", False),
    ("expenses", False),
    ("lcats", False),
    ("llm_usage", False),
    ("memberships", False),
    ("portal_tokens", False),
    ("suppliers", False),
    ("suppressions", False),
    ("usage_records", False),
    ("candidates", False),
    ("employer_contacts", False),
    ("inquiries", False),
    ("leads", False),
    ("candidate_embeddings", False),
    ("candidate_facts", False),
    ("career_subscriptions", False),
    ("consents", False),
    ("data_requests", False),
    ("demographic_responses", False),
    ("documents", False),
    ("jobs", False),
    ("messages", False),
    ("requisitions", False),
    ("staffing_plan_entries", False),
    ("applications", False),
    ("approvals", False),
    ("client_grants", False),
    ("engagements", False),
    ("assessment_assignments", False),
    ("candidate_briefs", False),
    ("client_invoices", False),
    ("evidence_reports", False),
    ("interviews", False),
    ("notice_records", False),
    ("placements", False),
    ("stage_events", False),
    ("submissions", False),
    ("supplier_bills", False),
    ("tasks", False),
    ("timesheets", False),
    ("verifications", False),
    ("adverse_action_notices", False),
    ("follow_ups", False),
    ("satisfaction_responses", False),
]


def _policy(nullable: bool) -> str:
    unbound = "coalesce(current_setting('app.tenant_id', true), '') = ''"
    expr = f"({unbound} OR tenant_id = current_setting('app.tenant_id', true)"
    return expr + (" OR tenant_id IS NULL)" if nullable else ")")


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    for name, nullable in TABLES:
        p = _policy(nullable)
        op.execute(sa.text(f'ALTER TABLE "{name}" ENABLE ROW LEVEL SECURITY'))
        op.execute(sa.text(f'ALTER TABLE "{name}" FORCE ROW LEVEL SECURITY'))
        op.execute(sa.text(f'DROP POLICY IF EXISTS tenant_isolation ON "{name}"'))
        op.execute(sa.text(f'CREATE POLICY tenant_isolation ON "{name}" USING {p} WITH CHECK {p}'))


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    for name, _ in TABLES:
        op.execute(sa.text(f'DROP POLICY IF EXISTS tenant_isolation ON "{name}"'))
        op.execute(sa.text(f'ALTER TABLE "{name}" NO FORCE ROW LEVEL SECURITY'))
        op.execute(sa.text(f'ALTER TABLE "{name}" DISABLE ROW LEVEL SECURITY'))
