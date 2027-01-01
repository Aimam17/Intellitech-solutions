"""Candidate plan: 30-day trial, reminders, card-on-file renewal and cancellation; one trial per email per agency

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-31 18:30:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _json_default(value: str):
    return sa.text(f"'{value}'::json") if op.get_bind().dialect.name == "postgresql" else sa.text(f"'{value}'")


def upgrade() -> None:
    with op.batch_alter_table("career_subscriptions") as b:
        b.add_column(sa.Column("trial_started_at", sa.DateTime(), nullable=True))
        b.add_column(sa.Column("trial_ends_at", sa.DateTime(), nullable=True))
        b.add_column(sa.Column("reminders", sa.JSON(), nullable=False, server_default=_json_default("[]")))
        b.add_column(sa.Column("current_period_end", sa.DateTime(), nullable=True))
        b.add_column(sa.Column("cancel_at_period_end", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_table(
        "career_trial_claims",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("tenant_id", sa.String(length=32), nullable=False),
        sa.Column("email_hash", sa.String(length=64), nullable=False),
        sa.Column("claimed_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "email_hash", name="uq_career_trial_claim"),
    )
    op.create_index(op.f("ix_career_trial_claims_tenant_id"), "career_trial_claims", ["tenant_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_career_trial_claims_tenant_id"), table_name="career_trial_claims")
    op.drop_table("career_trial_claims")
    with op.batch_alter_table("career_subscriptions") as b:
        for name in ("cancel_at_period_end", "current_period_end", "reminders", "trial_ends_at", "trial_started_at"):
            b.drop_column(name)
