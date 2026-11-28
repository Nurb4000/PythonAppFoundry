"""Tenant-safe execution of user-authored read-only SQL.

The ORM listener only protects ORM statements.  Saved query reports, the visual
builder, and ad-hoc SQL are raw SQL, so they need an explicit boundary.  Every
known table is shadowed by a temporary view: tenant-owned tables expose only the
active tenant's rows, while global identity/configuration tables appear empty.
Unqualified table names therefore cannot reach base tables.  Only read-only
statements are accepted.
"""
import logging
import re
from contextvars import ContextVar

from sqlalchemy import text

from app import db
from app.services.sql_builder import validate_read_only
from app.services.tenant import get_current_tenant_id

logger = logging.getLogger(__name__)

_SCHEMA_QUALIFIED_RE = re.compile(
    r'\b(?:main|temp|pg_temp|public|information_schema|pg_catalog|sqlite_\w*)\s*\.',
    re.IGNORECASE,
)
_active_scope = ContextVar('paf_tenant_sql_scope', default=None)


def _quote(identifier):
    return '"' + str(identifier).replace('"', '""') + '"'


def _known_tables():
    return list(db.metadata.tables.values())


def _base_schema(connection):
    if connection.dialect.name == 'sqlite':
        return 'main'
    schema = connection.exec_driver_sql('SELECT current_schema()').scalar()
    return schema or 'public'


def _temp_schema(connection):
    return 'temp' if connection.dialect.name == 'sqlite' else 'pg_temp'


def execute_tenant_sql(sql, params=None, tenant_id=None):
    """Run one read-only SQL statement and return ``(columns, rows)``.

    All rows from tenant-owned tables are constrained to ``tenant_id`` even
    when the submitted SQL omits a tenant predicate.  Global identity and
    configuration tables appear empty.  Schema-qualified table names are
    rejected so callers cannot bypass the temporary views.
    """
    cleaned = validate_read_only(sql)
    if _SCHEMA_QUALIFIED_RE.search(cleaned):
        raise ValueError('Schema-qualified table names are not allowed.')
    tenant_id = get_current_tenant_id() if tenant_id is None else int(tenant_id)

    active = _active_scope.get()
    if active is not None:
        if active[0] != tenant_id:
            raise RuntimeError('Nested SQL execution cannot switch tenants.')
        connection = db.session.connection()
        result = connection.execute(text(cleaned), params or {})
        columns = list(result.keys())
        return columns, [list(row) for row in result.fetchall()]

    connection = db.session.connection()
    temp_schema = _temp_schema(connection)
    base_schema = _base_schema(connection)
    created = []
    try:
        for table in _known_tables():
            name = _quote(table.name)
            connection.exec_driver_sql(f'DROP VIEW IF EXISTS {temp_schema}.{name}')
            if 'tenant_id' in table.c:
                predicate = f'WHERE tenant_id = {int(tenant_id)}'
            else:
                predicate = 'WHERE 1 = 0'
            connection.exec_driver_sql(
                f'CREATE TEMP VIEW {name} AS '
                f'SELECT * FROM {_quote(base_schema)}.{name} {predicate}'
            )
            created.append(table.name)
        token = _active_scope.set((tenant_id, tuple(created)))
        try:
            result = connection.execute(text(cleaned), params or {})
            columns = list(result.keys())
            rows = [list(row) for row in result.fetchall()]
        finally:
            _active_scope.reset(token)
        return columns, rows
    finally:
        for name in created:
            connection.exec_driver_sql(
                f'DROP VIEW IF EXISTS {temp_schema}.{_quote(name)}'
            )
