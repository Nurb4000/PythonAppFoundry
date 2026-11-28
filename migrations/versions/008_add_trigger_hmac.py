"""add hmac_secret to triggers

Revision ID: add_trigger_hmac
Revises: add_oauth_tables
Create Date: 2026-11-28 00:00:00.000000
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'add_trigger_hmac'
down_revision = 'add_oauth_tables'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('triggers', sa.Column('hmac_secret', sa.String(length=64), nullable=True))


def downgrade():
    op.drop_column('triggers', 'hmac_secret')
