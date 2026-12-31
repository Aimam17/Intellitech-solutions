"""opt-in interview text reminders: the candidate's confirmed mobile number (set only with sms_reminders consent)

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-31 18:28:47.766705
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("candidates", sa.Column("sms_phone", sa.String(length=20), nullable=True))
    op.create_index(op.f("ix_candidates_sms_phone"), "candidates", ["sms_phone"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_candidates_sms_phone"), table_name="candidates")
    op.drop_column("candidates", "sms_phone")
