"""workflow overview features: agent controls, agreements, preferences and duplicates, offers, follow-ups,
satisfaction, per-use billing, CareerAI, expenses, access reviews and semantic search (pgvector)

Existing employers keep their recorded terms with agreement_status 'none': the owner approves each one
(POST /tenants/{id}/employers/{id}/agreement) before new submissions or placements go out.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-27 14:40:23.051449
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

EMBEDDING_DIM = 1024


def _vector():
    if op.get_bind().dialect.name == "postgresql":
        from pgvector.sqlalchemy import Vector

        return Vector(EMBEDDING_DIM)
    return sa.JSON()


def _json_default(value: str):
    return sa.text(f"'{value}'::json") if op.get_bind().dialect.name == "postgresql" else sa.text(f"'{value}'")


revision: str = '0002'
down_revision: str | None = '0001'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("CREATE EXTENSION IF NOT EXISTS vector")  # pgvector (RDS PostgreSQL 16 supports it)
    op.create_table('access_reviews',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('tenant_id', sa.String(length=32), nullable=False),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('items', sa.JSON(), nullable=False),
    sa.Column('decisions', sa.JSON(), nullable=False),
    sa.Column('started_by', sa.String(length=320), nullable=False),
    sa.Column('due_on', sa.Date(), nullable=False),
    sa.Column('completed_by', sa.String(length=320), nullable=True),
    sa.Column('completed_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_access_reviews_tenant_id'), 'access_reviews', ['tenant_id'], unique=False)
    op.create_table('agent_controls',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('tenant_id', sa.String(length=32), nullable=False),
    sa.Column('agent', sa.String(length=40), nullable=False),
    sa.Column('paused', sa.Boolean(), nullable=False),
    sa.Column('monthly_budget_usd', sa.Numeric(precision=10, scale=2), nullable=True),
    sa.Column('reason', sa.String(length=300), nullable=True),
    sa.Column('updated_by', sa.String(length=320), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('tenant_id', 'agent', name='uq_agent_control')
    )
    op.create_index(op.f('ix_agent_controls_tenant_id'), 'agent_controls', ['tenant_id'], unique=False)
    op.create_table('expenses',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('tenant_id', sa.String(length=32), nullable=False),
    sa.Column('spent_on', sa.Date(), nullable=False),
    sa.Column('category', sa.String(length=30), nullable=False),
    sa.Column('vendor', sa.String(length=200), nullable=False),
    sa.Column('amount', sa.Numeric(precision=12, scale=2), nullable=False),
    sa.Column('recurring', sa.Boolean(), nullable=False),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.Column('recorded_by', sa.String(length=320), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], ),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_expenses_spent_on'), 'expenses', ['spent_on'], unique=False)
    op.create_index(op.f('ix_expenses_tenant_id'), 'expenses', ['tenant_id'], unique=False)
    op.create_table('usage_records',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('tenant_id', sa.String(length=32), nullable=False),
    sa.Column('product', sa.String(length=30), nullable=False),
    sa.Column('ref_type', sa.String(length=30), nullable=False),
    sa.Column('ref_id', sa.String(length=64), nullable=False),
    sa.Column('unit_price', sa.Numeric(precision=10, scale=2), nullable=False),
    sa.Column('period', sa.String(length=7), nullable=False),
    sa.Column('reported_at', sa.DateTime(), nullable=True),
    sa.Column('external_id', sa.String(length=80), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('tenant_id', 'product', 'ref_id', name='uq_usage')
    )
    op.create_index(op.f('ix_usage_records_period'), 'usage_records', ['period'], unique=False)
    op.create_index(op.f('ix_usage_records_tenant_id'), 'usage_records', ['tenant_id'], unique=False)
    op.create_table('candidate_embeddings',
    sa.Column('candidate_id', sa.String(length=32), nullable=False),
    sa.Column('tenant_id', sa.String(length=32), nullable=False),
    sa.Column('model', sa.String(length=60), nullable=False),
    sa.Column('text_hash', sa.String(length=64), nullable=False),
    sa.Column('embedding', _vector(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['candidate_id'], ['candidates.id'], ),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], ),
    sa.PrimaryKeyConstraint('candidate_id')
    )
    op.create_index(op.f('ix_candidate_embeddings_tenant_id'), 'candidate_embeddings', ['tenant_id'], unique=False)
    op.create_table('career_subscriptions',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('tenant_id', sa.String(length=32), nullable=False),
    sa.Column('candidate_id', sa.String(length=32), nullable=False),
    sa.Column('tier', sa.String(length=20), nullable=False),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('stripe_customer_id', sa.String(length=80), nullable=True),
    sa.Column('stripe_subscription_id', sa.String(length=80), nullable=True),
    sa.Column('feedback', sa.JSON(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['candidate_id'], ['candidates.id'], ),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('candidate_id', name='uq_career_candidate')
    )
    op.create_index(op.f('ix_career_subscriptions_tenant_id'), 'career_subscriptions', ['tenant_id'], unique=False)
    op.create_table('follow_ups',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('tenant_id', sa.String(length=32), nullable=False),
    sa.Column('placement_id', sa.String(length=32), nullable=False),
    sa.Column('milestone', sa.String(length=20), nullable=False),
    sa.Column('due_on', sa.Date(), nullable=False),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['placement_id'], ['placements.id'], ),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('placement_id', 'milestone', name='uq_follow_up')
    )
    op.create_index(op.f('ix_follow_ups_placement_id'), 'follow_ups', ['placement_id'], unique=False)
    op.create_index(op.f('ix_follow_ups_tenant_id'), 'follow_ups', ['tenant_id'], unique=False)
    op.create_table('satisfaction_responses',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('tenant_id', sa.String(length=32), nullable=False),
    sa.Column('placement_id', sa.String(length=32), nullable=False),
    sa.Column('respondent', sa.String(length=20), nullable=False),
    sa.Column('milestone', sa.String(length=20), nullable=False),
    sa.Column('score', sa.Integer(), nullable=False),
    sa.Column('still_employed', sa.Boolean(), nullable=True),
    sa.Column('comment', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['placement_id'], ['placements.id'], ),
    sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('placement_id', 'respondent', 'milestone', name='uq_satisfaction')
    )
    op.create_index(op.f('ix_satisfaction_responses_placement_id'), 'satisfaction_responses', ['placement_id'], unique=False)
    op.create_index(op.f('ix_satisfaction_responses_tenant_id'), 'satisfaction_responses', ['tenant_id'], unique=False)
    op.add_column('candidates', sa.Column('preferences', sa.JSON(), nullable=False, server_default=_json_default('{}')))
    op.add_column('candidates', sa.Column('merged_into_id', sa.String(length=32), nullable=True))
    op.add_column('employers', sa.Column('agreement_status', sa.String(length=20), nullable=False, server_default='none'))
    op.add_column('employers', sa.Column('agreement_approved_by', sa.String(length=320), nullable=True))
    op.add_column('employers', sa.Column('agreement_approved_at', sa.DateTime(), nullable=True))
    op.add_column('interviews', sa.Column('reschedule_count', sa.Integer(), nullable=False, server_default='0'))
    op.add_column('leads', sa.Column('priority_score', sa.Integer(), nullable=False, server_default='0'))
    op.add_column('leads', sa.Column('signals', sa.JSON(), nullable=False, server_default=_json_default('{}')))
    op.add_column('memberships', sa.Column('last_seen_at', sa.DateTime(), nullable=True))
    op.add_column('requisitions', sa.Column('source', sa.String(length=30), nullable=False, server_default='recruiter'))
    op.add_column('requisitions', sa.Column('submitted_by_contact_id', sa.String(length=32), nullable=True))
    op.create_foreign_key('fk_requisitions_submitted_by_contact', 'requisitions', 'employer_contacts', ['submitted_by_contact_id'], ['id'])
    op.add_column('submissions', sa.Column('offer', sa.JSON(), nullable=False, server_default=_json_default('{}')))
    op.add_column('submissions', sa.Column('candidate_decision', sa.String(length=20), nullable=True))
    op.add_column('submissions', sa.Column('candidate_decided_at', sa.DateTime(), nullable=True))
    op.add_column('tenants', sa.Column('addons', sa.JSON(), nullable=False, server_default=_json_default('[]')))
    op.add_column('tenants', sa.Column('unit_prices', sa.JSON(), nullable=False, server_default=_json_default('{}')))


def downgrade() -> None:
    op.drop_column('tenants', 'unit_prices')
    op.drop_column('tenants', 'addons')
    op.drop_column('submissions', 'candidate_decided_at')
    op.drop_column('submissions', 'candidate_decision')
    op.drop_column('submissions', 'offer')
    op.drop_constraint('fk_requisitions_submitted_by_contact', 'requisitions', type_='foreignkey')
    op.drop_column('requisitions', 'submitted_by_contact_id')
    op.drop_column('requisitions', 'source')
    op.drop_column('memberships', 'last_seen_at')
    op.drop_column('leads', 'signals')
    op.drop_column('leads', 'priority_score')
    op.drop_column('interviews', 'reschedule_count')
    op.drop_column('employers', 'agreement_approved_at')
    op.drop_column('employers', 'agreement_approved_by')
    op.drop_column('employers', 'agreement_status')
    op.drop_column('candidates', 'merged_into_id')
    op.drop_column('candidates', 'preferences')
    op.drop_index(op.f('ix_satisfaction_responses_tenant_id'), table_name='satisfaction_responses')
    op.drop_index(op.f('ix_satisfaction_responses_placement_id'), table_name='satisfaction_responses')
    op.drop_table('satisfaction_responses')
    op.drop_index(op.f('ix_follow_ups_tenant_id'), table_name='follow_ups')
    op.drop_index(op.f('ix_follow_ups_placement_id'), table_name='follow_ups')
    op.drop_table('follow_ups')
    op.drop_index(op.f('ix_career_subscriptions_tenant_id'), table_name='career_subscriptions')
    op.drop_table('career_subscriptions')
    op.drop_index(op.f('ix_candidate_embeddings_tenant_id'), table_name='candidate_embeddings')
    op.drop_table('candidate_embeddings')
    op.drop_index(op.f('ix_usage_records_tenant_id'), table_name='usage_records')
    op.drop_index(op.f('ix_usage_records_period'), table_name='usage_records')
    op.drop_table('usage_records')
    op.drop_index(op.f('ix_expenses_tenant_id'), table_name='expenses')
    op.drop_index(op.f('ix_expenses_spent_on'), table_name='expenses')
    op.drop_table('expenses')
    op.drop_index(op.f('ix_agent_controls_tenant_id'), table_name='agent_controls')
    op.drop_table('agent_controls')
    op.drop_index(op.f('ix_access_reviews_tenant_id'), table_name='access_reviews')
    op.drop_table('access_reviews')
