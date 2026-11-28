"""add module_id to query_reports

Revision ID: add_query_reports_module_id
Revises: add_module_fields
Create Date: 2026-10-10 00:03:00.000000
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'add_query_reports_module_id'
down_revision = 'add_module_fields'
branch_labels = None
depends_on = None


def upgrade():
    # Batch mode recreates the table on SQLite so the FK can be added
    # without an unsupported ALTER CONSTRAINT (Phase 1, C2).
    with op.batch_alter_table('query_reports') as batch_op:
        batch_op.add_column(sa.Column('module_id', sa.Integer()))
        batch_op.create_foreign_key(
            'fk_query_reports_module_id', 'modules', ['module_id'], ['id']
        )


def downgrade():
    with op.batch_alter_table('query_reports') as batch_op:
        batch_op.drop_constraint('fk_query_reports_module_id', type_='foreignkey')
        batch_op.drop_column('module_id')
