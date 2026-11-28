"""persistent tenants and row-level isolation

Revision ID: tenant_isolation
Revises: f8_delivery_guarantees
Create Date: 2026-11-28 18:00:00.000000
"""
from alembic import op
import sqlalchemy as sa

from app import db
import app.models  # noqa: F401  (register current metadata for batch rebuilds)


revision = 'tenant_isolation'
down_revision = 'f8_delivery_guarantees'
branch_labels = None
depends_on = None


TENANT_TABLES = (
    'api_keys',
    'api_logs',
    'audit_logs',
    'chat_messages',
    'chat_sessions',
    'credentials',
    'dead_letter_entries',
    'dynamic_table_registry',
    'email_outbox',
    'execution_logs',
    'forms',
    'groups',
    'import_jobs',
    'incoming_emails',
    'module_dependencies',
    'module_versions',
    'modules',
    'oauth_tokens',
    'query_reports',
    'rate_limit_attempts',
    'routes',
    'scheduled_tasks',
    'script_executions',
    'scripts',
    'templates',
    'triggers',
    'uploads',
    'user_groups',
    'webhook_deliveries',
)

_COMPOSITE_UNIQUE = {
    'groups': ('uq_group_tenant_name', ['name']),
    'modules': ('uq_module_tenant_slug', ['slug']),
    'webhook_deliveries': (
        'uq_webhook_delivery_key', ['webhook_slug', 'idempotency_key']
    ),
    'oauth_tokens': ('uq_provider_external_user', ['provider_id', 'external_user_id']),
}


def _seed_default_tenant():
    """Insert the stable default tenant used to backfill legacy rows."""
    op.execute(sa.text("""
        INSERT INTO tenants (id, name, slug, subdomain, path_prefix, is_active)
        VALUES (1, 'Default', 'default', NULL, NULL, 1)
    """))
    bind = op.get_bind()
    if bind.dialect.name == 'postgresql':
        op.execute(sa.text(
            "SELECT setval(pg_get_serial_sequence('tenants', 'id'), 1, true)"
        ))


def upgrade():
    op.create_table(
        'tenants',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('name', sa.String(length=200), nullable=False),
        sa.Column('slug', sa.String(length=100), nullable=False),
        sa.Column('subdomain', sa.String(length=100), nullable=True),
        sa.Column('path_prefix', sa.String(length=100), nullable=True),
        sa.Column('is_active', sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.UniqueConstraint('slug', name='uq_tenants_slug'),
        sa.UniqueConstraint('subdomain', name='uq_tenants_subdomain'),
        sa.UniqueConstraint('path_prefix', name='uq_tenants_path_prefix'),
    )
    op.create_table(
        'tenant_memberships',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('tenant_id', sa.Integer(), sa.ForeignKey('tenants.id'), nullable=False),
        sa.Column('role', sa.String(length=20), nullable=False, server_default='user'),
        sa.Column('is_active', sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.UniqueConstraint('user_id', 'tenant_id', name='uq_membership_user_tenant'),
    )
    op.create_index('ix_tenant_memberships_user_id', 'tenant_memberships', ['user_id'])
    op.create_index('ix_tenant_memberships_tenant_id', 'tenant_memberships', ['tenant_id'])
    _seed_default_tenant()

    for table in TENANT_TABLES:
        op.add_column(table, sa.Column('tenant_id', sa.Integer(), nullable=True))
        op.execute(sa.text(f'UPDATE {table} SET tenant_id = 1'))

    # Batch with copy_from recreates SQLite tables so the new NOT NULL column,
    # foreign key, indexes, and per-tenant unique constraints are all present.
    # It also removes legacy single-column unique constraints.
    for table in TENANT_TABLES:
        with op.batch_alter_table(
            table, copy_from=db.metadata.tables[table], recreate='always'
        ):
            pass
        op.create_index(
            f'ix_{table}_tenant_id', table, ['tenant_id'], if_not_exists=True
        )

    # Existing users need an explicit membership so they can keep logging in.
    op.execute(sa.text("""
        INSERT INTO tenant_memberships (user_id, tenant_id, role, is_active)
        SELECT id, 1, COALESCE(role, 'user'), 1 FROM users
        WHERE NOT EXISTS (
            SELECT 1 FROM tenant_memberships m
            WHERE m.user_id = users.id AND m.tenant_id = 1
        )
    """))


def downgrade():
    for table in reversed(TENANT_TABLES):
        with op.batch_alter_table(table) as batch_op:
            batch_op.drop_index(f'ix_{table}_tenant_id')
            name = _COMPOSITE_UNIQUE.get(table)
            if name:
                batch_op.drop_constraint(name[0], type_='unique')
            batch_op.drop_column('tenant_id')

    for table, (name, columns) in _COMPOSITE_UNIQUE.items():
        with op.batch_alter_table(table) as batch_op:
            batch_op.create_unique_constraint(f'uq_legacy_{table}', columns)

    op.drop_index('ix_tenant_memberships_tenant_id', table_name='tenant_memberships')
    op.drop_index('ix_tenant_memberships_user_id', table_name='tenant_memberships')
    op.drop_table('tenant_memberships')
    op.drop_table('tenants')
