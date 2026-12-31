"""SaaS packages: self-serve agency sign-up, onboarding profile, free trial, test-data mode, scheduled downgrades,
and stored responses for Idempotency-Key retries

Agencies stored under the earlier plan names keep working: 'professional' is read as Growth and 'enterprise' as
Scale (recruitops/plans.py ALIASES).

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-30 20:30:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _json_default(value: str):
    return sa.text(f"'{value}'::json") if op.get_bind().dialect.name == "postgresql" else sa.text(f"'{value}'")


def upgrade() -> None:
    with op.batch_alter_table("tenants") as b:
        b.add_column(sa.Column("signup", sa.JSON(), nullable=False, server_default=_json_default("{}")))
        b.add_column(sa.Column("profile", sa.JSON(), nullable=False, server_default=_json_default("{}")))
        b.add_column(sa.Column("onboarded_at", sa.DateTime(), nullable=True))
        b.add_column(sa.Column("trial_ends_at", sa.DateTime(), nullable=True))
        b.add_column(sa.Column("sandbox", sa.Boolean(), nullable=False, server_default=sa.false()))
        b.add_column(sa.Column("pending_plan", sa.String(length=30), nullable=True))
        b.add_column(sa.Column("pending_plan_at", sa.DateTime(), nullable=True))
    op.create_table(
        "api_idempotency",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("scope", sa.String(length=64), nullable=False),
        sa.Column("route", sa.String(length=120), nullable=False),
        sa.Column("key", sa.String(length=200), nullable=False),
        sa.Column("digest", sa.String(length=64), nullable=False),
        sa.Column("status_code", sa.Integer(), nullable=False),
        sa.Column("response", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("scope", "route", "key", name="uq_api_idempotency"),
    )


def downgrade() -> None:
    op.drop_table("api_idempotency")
    with op.batch_alter_table("tenants") as b:
        for name in ("pending_plan_at", "pending_plan", "sandbox", "trial_ends_at", "onboarded_at", "profile", "signup"):
            b.drop_column(name)
