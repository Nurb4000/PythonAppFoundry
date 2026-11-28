"""add webhook idempotency ledger and email outbox

Revision ID: f8_delivery_guarantees
Revises: add_trigger_hmac
Create Date: 2026-11-28 00:00:00.000000
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'f8_delivery_guarantees'
down_revision = 'add_trigger_hmac'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'webhook_deliveries',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('webhook_slug', sa.String(length=200), nullable=False),
        sa.Column('idempotency_key', sa.String(length=200), nullable=False),
        sa.Column('status', sa.String(length=20), nullable=True),
        sa.Column('response_status', sa.Integer(), nullable=True),
        sa.Column('response_body', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('completed_at', sa.DateTime(), nullable=True),
        sa.UniqueConstraint(
            'webhook_slug', 'idempotency_key', name='uq_webhook_delivery_key'
        ),
    )
    op.create_index(
        'ix_webhook_deliveries_webhook_slug', 'webhook_deliveries', ['webhook_slug']
    )
    op.create_table(
        'email_outbox',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('to_address', sa.String(length=500), nullable=False),
        sa.Column('subject', sa.String(length=300), nullable=False),
        sa.Column('body', sa.Text(), nullable=False),
        sa.Column('html', sa.Boolean(), nullable=True),
        sa.Column('status', sa.String(length=20), nullable=True),
        sa.Column('attempts', sa.Integer(), nullable=True),
        sa.Column('last_error', sa.Text(), nullable=True),
        sa.Column('next_attempt_at', sa.DateTime(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('sent_at', sa.DateTime(), nullable=True),
    )
    op.create_index('ix_email_outbox_status', 'email_outbox', ['status'])
    op.add_column(
        'dead_letter_entries',
        sa.Column('payload_json', sa.Text(), nullable=True),
    )


def downgrade():
    op.drop_column('dead_letter_entries', 'payload_json')
    op.drop_index('ix_email_outbox_status', table_name='email_outbox')
    op.drop_table('email_outbox')
    op.drop_index('ix_webhook_deliveries_webhook_slug', table_name='webhook_deliveries')
    op.drop_table('webhook_deliveries')
