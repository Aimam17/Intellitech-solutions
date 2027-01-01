"""Intake and onboarding forms: employer inquiries, role request details on requisitions, client onboarding profile

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-31 17:30:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _json_default(value: str):
    return sa.text(f"'{value}'::json") if op.get_bind().dialect.name == "postgresql" else sa.text(f"'{value}'")


def upgrade() -> None:
    op.create_table(
        "inquiries",
        sa.Column("id", sa.String(length=32), nullable=False),
        sa.Column("tenant_id", sa.String(length=32), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("full_name", sa.String(length=120), nullable=False),
        sa.Column("email", sa.String(length=254), nullable=False),
        sa.Column("phone", sa.String(length=40), nullable=True),
        sa.Column("company", sa.String(length=200), nullable=True),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("source", sa.String(length=40), nullable=False),
        sa.Column("stage", sa.String(length=30), nullable=False),
        sa.Column("owner", sa.String(length=254), nullable=True),
        sa.Column("follow_up_at", sa.DateTime(), nullable=True),
        sa.Column("value_cents", sa.Integer(), nullable=True),
        sa.Column("employer_id", sa.String(length=32), nullable=True),
        sa.Column("notes", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["employer_id"], ["employers.id"]),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_inquiries_tenant_id"), "inquiries", ["tenant_id"], unique=False)
    with op.batch_alter_table("requisitions") as b:
        b.add_column(sa.Column("role_details", sa.JSON(), nullable=False, server_default=_json_default("{}")))
        b.add_column(sa.Column("engagement_type", sa.String(length=20), nullable=False, server_default="direct_hire"))
        b.add_column(sa.Column("bill_rate_cents", sa.Integer(), nullable=True))
    with op.batch_alter_table("employers") as b:
        b.add_column(sa.Column("profile", sa.JSON(), nullable=False, server_default=_json_default("{}")))
        b.add_column(sa.Column("onboarded_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("employers") as b:
        b.drop_column("onboarded_at")
        b.drop_column("profile")
    with op.batch_alter_table("requisitions") as b:
        b.drop_column("bill_rate_cents")
        b.drop_column("engagement_type")
        b.drop_column("role_details")
    op.drop_index(op.f("ix_inquiries_tenant_id"), table_name="inquiries")
    op.drop_table("inquiries")
