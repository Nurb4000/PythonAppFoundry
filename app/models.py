from datetime import datetime, timezone
import logging

from flask_login import UserMixin
from sqlalchemy import Table, Column, Integer, String, ForeignKey
from sqlalchemy.orm import declarative_base
from sqlalchemy.sql.type_api import TypeEngine

from app import db

logger = logging.getLogger(__name__)

_dynamic_models = {}
_dynamic_base = declarative_base()


def tenant_column():
    """Return a foreign key column owned by the active tenant.

    The default is resolved at flush time so tenant-scoped rows created by
    requests, schedulers, and import jobs are stamped from trusted application
    context rather than from user input.
    """
    from app.services.tenant import get_current_tenant_id

    return db.Column(
        'tenant_id', db.Integer, db.ForeignKey('tenants.id'), nullable=False,
        index=True, default=get_current_tenant_id,
    )


def _get_dynamic_state():
    """Return per-app dynamic model state. In single-app mode returns globals."""
    return _dynamic_models, _dynamic_base


class _ModelQueryProperty:
    def __get__(self, obj, cls):
        return db.session.query(cls)


class DynamicModel:
    @staticmethod
    def get_or_create(name, columns=None, module_id=None, indexes=None):
        """Create or get a dynamic model with optional indexes.

        Args:
            name: Model/table name
            columns: Dictionary of column definitions
            module_id: Optional module ID for ownership tracking
            indexes: List of column names to index (e.g., ['status', 'user_id'])
        """
        from sqlalchemy import inspect as _sa_inspect, text

        table_name = name.lower()
        try:
            engine = db.session.get_bind()
        except Exception:
            engine = db.engine

        # Build the declared column set (excluding auto-added 'id')
        if columns is None:
            columns = {}
        declared_col_names = set(columns.keys())

        # Normalize indexes to a list
        if indexes is None:
            indexes = []
        elif isinstance(indexes, str):
            indexes = [indexes]

        # Check if we can return cached model without schema changes
        if name in _dynamic_models and declared_col_names:
            try:
                inspector = _sa_inspect(engine)
                if table_name in inspector.get_table_names():
                    actual_cols = {c['name'] for c in inspector.get_columns(table_name)}
                    # If all declared columns exist in the table, return cached
                    if (declared_col_names | {'tenant_id'}).issubset(actual_cols):
                        # Check if indexes need updating
                        if indexes:
                            _ensure_indexes(engine, table_name, indexes)
                        return _dynamic_models[name]
            except Exception:
                pass
            try:
                del _dynamic_models[name]
            except KeyError:
                pass
            try:
                if table_name in db.metadata.tables:
                    # SQLAlchemy 2.0+ uses immutable dicts; clear and re-add if needed
                    pass
            except Exception:
                pass

        if columns is None:
            columns = {}

        from app.services.tenant import get_current_tenant_id

        cols = [
            Column('id', Integer, primary_key=True),
            Column(
                'tenant_id', Integer, ForeignKey('tenants.id'), nullable=False,
                index=True, default=get_current_tenant_id,
            ),
        ]
        for col_name, col_type in columns.items():
            if isinstance(col_type, type) and issubclass(col_type, TypeEngine):
                cols.append(Column(col_name, col_type))
            elif isinstance(col_type, TypeEngine):
                cols.append(Column(col_name, type(col_type)))
            else:
                cols.append(Column(col_name, String(200)))

        table = Table(table_name, db.metadata, *cols, extend_existing=True)
        try:
            table.create(engine, checkfirst=True)
        except Exception as e:
            # Surface creation failures loudly instead of silently registering a
            # model for a table that may not exist (which later surfaces as a
            # confusing NoSuchTableError). A held/uncommitted write transaction on
            # the same connection can block CREATE TABLE on SQLite; callers that
            # hold writes should commit/flush before calling get_or_create.
            logger.warning('Failed to create dynamic table %s: %s', table_name, e, exc_info=True)
            raise RuntimeError(f'Failed to create dynamic table "{table_name}": {e}') from e

        # Evolve schema: add any missing columns via ALTER TABLE
        try:
            inspector = _sa_inspect(engine)
            actual_cols = {c['name'] for c in inspector.get_columns(table_name)}
            missing_cols = declared_col_names - actual_cols
            if missing_cols:
                alter_parts = []
                for col_name in sorted(missing_cols):
                    col_type = columns[col_name]
                    # Normalize type for DDL
                    if isinstance(col_type, type) and issubclass(col_type, TypeEngine):
                        col_inst = col_type()
                    elif isinstance(col_type, TypeEngine):
                        col_inst = col_type
                    else:
                        col_inst = String(200)
                    col_sql = str(col_inst.compile(dialect=engine.dialect))
                    alter_parts.append(f'ADD COLUMN "{col_name}" {col_sql}')

                alter_sql = f'ALTER TABLE "{table_name}" ' + ', '.join(alter_parts)
                logger.info(f'Evolving dynamic table {table_name}: {alter_sql}')
                db.session.execute(text(alter_sql))
                db.session.commit()
                # Re-inspect after commit to ensure we see the changes
                inspector = _sa_inspect(engine)
                actual_cols = {c['name'] for c in inspector.get_columns(table_name)}
        except Exception as e:
            logger.warning(f'Failed to evolve dynamic table {table_name}: {e}')
            db.session.rollback()

        # Dynamic tables are not Alembic-owned, so add their tenant boundary
        # here. Existing legacy rows belong to the default tenant.
        try:
            inspector = _sa_inspect(engine)
            actual_cols = {c['name'] for c in inspector.get_columns(table_name)}
            if 'tenant_id' not in actual_cols:
                db.session.execute(text(
                    f'ALTER TABLE "{table_name}" ADD COLUMN tenant_id INTEGER'
                ))
                db.session.execute(text(
                    f'UPDATE "{table_name}" SET tenant_id = 1 WHERE tenant_id IS NULL'
                ))
                db.session.commit()
        except Exception as e:
            logger.warning(f'Failed to add tenant boundary to {table_name}: {e}')
            db.session.rollback()
        _ensure_indexes(engine, table_name, ['tenant_id'])

        model = type(name, (_dynamic_base,), {
            '__table__': table,
            '__tablename__': table_name,
            '__repr__': lambda self: f'<{name} id={getattr(self, "id", None)}>',
            'query': _ModelQueryProperty(),
        })

        _dynamic_models[name] = model

        # Register ownership
        if module_id is not None:
            existing = DynamicTableRegistry.query.filter_by(
                table_name=table_name, module_id=module_id
            ).first()
            if not existing:
                db.session.add(DynamicTableRegistry(
                    table_name=table_name,
                    module_id=module_id,
                ))
                try:
                    db.session.commit()
                except Exception:
                    db.session.rollback()

        # Create indexes if specified
        if indexes:
            _ensure_indexes(engine, table_name, indexes)

        logger.info(f'Created dynamic model: {name} (table: {table_name})')
        return model


def _ensure_indexes(engine, table_name, index_columns):
    """Ensure indexes exist for the specified columns.

    Args:
        engine: Database engine (unused for connection; kept for API parity)
        table_name: Name of the table
        index_columns: List of column names to index
    """
    from sqlalchemy import text, inspect as sa_inspect

    try:
        inspector = sa_inspect(db.session.get_bind())
        existing_indexes = {idx['name'] for idx in inspector.get_indexes(table_name)}

        for col_name in index_columns:
            # Skip if column doesn't exist
            actual_cols = {c['name'] for c in inspector.get_columns(table_name)}
            if col_name not in actual_cols:
                logger.warning(f'Cannot create index on {table_name}.{col_name}: column does not exist')
                continue

            # Generate index name (max 63 chars for PostgreSQL)
            index_name = f"idx_{table_name}_{col_name}"[:63]

            # Skip if index already exists
            if index_name in existing_indexes:
                continue

            # Create index. Execute through db.session (the same connection
            # the caller's transaction is using) rather than opening a new
            # engine.connect(). A separate connection cannot acquire the lock
            # needed to CREATE INDEX while db.session holds an open write
            # transaction on SQLite, which raised "database is locked".
            create_sql = f'CREATE INDEX "{index_name}" ON "{table_name}" ("{col_name}")'
            logger.info(f'Creating index: {create_sql}')
            db.session.execute(text(create_sql))
            db.session.commit()

    except Exception as e:
        logger.warning(f'Failed to create indexes for {table_name}: {e}')
        db.session.rollback()


class Tenant(db.Model):
    """A persistent tenant that owns an isolated slice of platform data."""
    __tablename__ = 'tenants'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    slug = db.Column(db.String(100), nullable=False, unique=True)
    subdomain = db.Column(db.String(100), unique=True, nullable=True)
    path_prefix = db.Column(db.String(100), unique=True, nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    memberships = db.relationship(
        'TenantMembership', backref='tenant', cascade='all, delete-orphan', lazy='dynamic'
    )

    def __repr__(self):
        return f'<Tenant {self.name} ({self.slug})>'


class TenantMembership(db.Model):
    """Associates a global user identity with a tenant and role."""
    __tablename__ = 'tenant_memberships'
    __table_args__ = (
        db.UniqueConstraint('user_id', 'tenant_id', name='uq_membership_user_tenant'),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    tenant_id = db.Column(db.Integer, db.ForeignKey('tenants.id'), nullable=False, index=True)
    role = db.Column(db.String(20), default='user', nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    user = db.relationship('User', backref=db.backref('tenant_memberships', lazy='dynamic'))

    def __repr__(self):
        return f'<TenantMembership user={self.user_id} tenant={self.tenant_id} role={self.role}>'


class User(UserMixin, db.Model):
    __tablename__ = 'users'

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    role = db.Column(db.String(20), default='user')
    is_active = db.Column(db.Boolean, default=True)
    is_approved = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    groups = db.relationship('Group', secondary='user_groups', back_populates='users', lazy='select')

    def __repr__(self):
        return f'<User {self.username}>'


user_groups = db.Table(
    'user_groups',
    db.Column('user_id', db.Integer, db.ForeignKey('users.id'), primary_key=True),
    db.Column('group_id', db.Integer, db.ForeignKey('groups.id'), primary_key=True),
    # SQLAlchemy relationship secondary inserts do not carry ORM objects, so a
    # Python-side default is the reliable way to stamp the association with the
    # active tenant. The before_flush hook cannot see these Core inserts.
    tenant_column(),
)


class Group(db.Model):
    __tablename__ = 'groups'

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = tenant_column()
    name = db.Column(db.String(100), nullable=False)

    __table_args__ = (
        db.UniqueConstraint('tenant_id', 'name', name='uq_group_tenant_name'),
    )
    description = db.Column(db.Text, default='')

    users = db.relationship('User', secondary=user_groups, back_populates='groups')

    def __repr__(self):
        return f'<Group {self.name}>'


class Module(db.Model):
    __tablename__ = 'modules'

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = tenant_column()
    name = db.Column(db.String(200), nullable=False)
    slug = db.Column(db.String(200), nullable=False)

    __table_args__ = (
        db.UniqueConstraint('tenant_id', 'slug', name='uq_module_tenant_slug'),
    )
    description = db.Column(db.Text, default='')
    version = db.Column(db.String(20), default='1.0.0')
    author = db.Column(db.String(100), default='')
    enabled = db.Column(db.Boolean, default=True)
    is_system = db.Column(db.Boolean, default=False)
    bpmn_xml = db.Column(db.Text, default='')
    bpmn_description = db.Column(db.Text, default='')
    requirements_text = db.Column(db.Text, default='')
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc),
                           onupdate=lambda: datetime.now(timezone.utc))

    def __repr__(self):
        return f'<Module {self.name}>'


class ModuleVersion(db.Model):
    __tablename__ = 'module_versions'

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = tenant_column()
    module_id = db.Column(db.Integer, db.ForeignKey('modules.id'), nullable=False, index=True)
    version_number = db.Column(db.String(50), nullable=False)
    snapshot_xml = db.Column(db.Text, nullable=False)
    comment = db.Column(db.String(500), default='')
    created_by_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), index=True)
    is_current = db.Column(db.Boolean, default=False)

    module = db.relationship('Module', backref=db.backref('versions', lazy='dynamic', cascade='all, delete-orphan'))
    created_by = db.relationship('User')

    def __repr__(self):
        return f'<ModuleVersion {self.module_id}:{self.version_number}>'


class ModuleDependency(db.Model):
    __tablename__ = 'module_dependencies'

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = tenant_column()
    source_module_id = db.Column(db.Integer, db.ForeignKey('modules.id'), nullable=False, index=True)
    target_module_id = db.Column(db.Integer, db.ForeignKey('modules.id'), nullable=False, index=True)
    # route_reference, script_reference, form_reference
    dependency_type = db.Column(db.String(50), default='route_reference')
    reference_value = db.Column(db.String(500), default='')  # slug or id being referenced
    detected_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    source_module = db.relationship(
        'Module', foreign_keys=[source_module_id], backref=db.backref('dependencies_from', lazy='dynamic'))
    target_module = db.relationship(
        'Module', foreign_keys=[target_module_id], backref=db.backref('dependencies_to', lazy='dynamic'))

    def __repr__(self):
        return f'<ModuleDependency {self.source_module_id}->{self.target_module_id}>'


class Route(db.Model):
    __tablename__ = 'routes'

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = tenant_column()
    module_id = db.Column(db.Integer, db.ForeignKey('modules.id'), nullable=False)
    slug = db.Column(db.String(500), nullable=False)
    methods = db.Column(db.String(100), default='GET')
    script_id = db.Column(db.Integer, db.ForeignKey('scripts.id'), nullable=True)
    form_id = db.Column(db.Integer, db.ForeignKey('forms.id'), nullable=True)
    auth_required = db.Column(db.Boolean, default=False)
    allowed_groups = db.Column(db.Text, default='')
    title = db.Column(db.String(200), default='')

    module = db.relationship('Module', backref=db.backref('routes', lazy='dynamic'))
    script = db.relationship('Script', foreign_keys=[script_id],
                             post_update=True)
    form = db.relationship('Form', foreign_keys=[form_id],
                           post_update=True)

    def __repr__(self):
        return f'<Route {self.slug} [{self.methods}]>'


class Script(db.Model):
    __tablename__ = 'scripts'

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = tenant_column()
    module_id = db.Column(db.Integer, db.ForeignKey('modules.id'), nullable=False)
    name = db.Column(db.String(200), nullable=False)
    language = db.Column(db.String(20), default='python')
    source_code = db.Column(db.Text, nullable=False)
    description = db.Column(db.Text, default='')
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc),
                           onupdate=lambda: datetime.now(timezone.utc))

    module = db.relationship('Module', backref=db.backref('scripts', lazy='dynamic'))

    def __repr__(self):
        return f'<Script {self.name}>'


class Form(db.Model):
    __tablename__ = 'forms'

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = tenant_column()
    module_id = db.Column(db.Integer, db.ForeignKey('modules.id'), nullable=False)
    name = db.Column(db.String(200), nullable=False)
    schema_json = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    module = db.relationship('Module', backref=db.backref('forms', lazy='dynamic'))

    def __repr__(self):
        return f'<Form {self.name}>'


class Template(db.Model):
    __tablename__ = 'templates'

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = tenant_column()
    module_id = db.Column(db.Integer, db.ForeignKey('modules.id'), nullable=False)
    name = db.Column(db.String(200), nullable=False)
    body = db.Column(db.Text, nullable=False)
    content_type = db.Column(db.String(50), default='html')
    description = db.Column(db.Text, default='')
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc),
                           onupdate=lambda: datetime.now(timezone.utc))

    module = db.relationship('Module', backref=db.backref('templates', lazy='dynamic'))

    def __repr__(self):
        return f'<Template {self.name}>'


class ScheduledTask(db.Model):
    __tablename__ = 'scheduled_tasks'

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = tenant_column()
    module_id = db.Column(db.Integer, db.ForeignKey('modules.id'), nullable=False)
    name = db.Column(db.String(200), nullable=False)
    script_id = db.Column(db.Integer, db.ForeignKey('scripts.id'), nullable=True)
    cron_expression = db.Column(db.String(100), nullable=False)
    enabled = db.Column(db.Boolean, default=True)
    last_run = db.Column(db.DateTime, nullable=True)
    next_run = db.Column(db.DateTime, nullable=True)

    module = db.relationship('Module', backref=db.backref('scheduled_tasks', lazy='dynamic'))
    script = db.relationship('Script')

    def __repr__(self):
        return f'<ScheduledTask {self.name} [{self.cron_expression}]>'


class Trigger(db.Model):
    __tablename__ = 'triggers'

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = tenant_column()
    module_id = db.Column(db.Integer, db.ForeignKey('modules.id'), nullable=False)
    name = db.Column(db.String(200), nullable=False)
    event_type = db.Column(db.String(50), nullable=False)
    target_table = db.Column(db.String(100), nullable=False)
    script_id = db.Column(db.Integer, db.ForeignKey('scripts.id'), nullable=True)
    enabled = db.Column(db.Boolean, default=True)
    auth_token = db.Column(db.String(200), default='')
    # HMAC-SHA256 secret for webhook signature verification.  When set, callers
    # must include an ``X-Webhook-Signature`` header containing the hex-encoded
    # HMAC of the raw request body.
    hmac_secret = db.Column(db.String(64), default='')

    module = db.relationship('Module', backref=db.backref('triggers', lazy='dynamic'))
    script = db.relationship('Script')

    def __repr__(self):
        return f'<Trigger {self.name} on {self.event_type}:{self.target_table}>'


class ChatSession(db.Model):
    __tablename__ = 'chat_sessions'

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = tenant_column()
    user_id = db.Column(db.Integer, ForeignKey('users.id'), nullable=False)
    title = db.Column(db.String(200), default='New Module')
    status = db.Column(db.String(20), default='active')
    latest_xml = db.Column(db.Text, nullable=True)
    module_id = db.Column(db.Integer, ForeignKey('modules.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc),
                           onupdate=lambda: datetime.now(timezone.utc))

    user = db.relationship('User')

    def __repr__(self):
        return f'<ChatSession {self.title}>'


class ChatMessage(db.Model):
    __tablename__ = 'chat_messages'

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = tenant_column()
    session_id = db.Column(db.Integer, ForeignKey('chat_sessions.id'), nullable=False)
    role = db.Column(db.String(20), nullable=False)
    content = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    session = db.relationship('ChatSession', backref=db.backref('messages', lazy='dynamic',
                                                                order_by='ChatMessage.created_at'))


class Upload(db.Model):
    __tablename__ = 'uploads'

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = tenant_column()
    filename = db.Column(db.String(500), nullable=False)
    original_name = db.Column(db.String(500), nullable=False)
    mime_type = db.Column(db.String(100), nullable=False)
    size = db.Column(db.Integer, nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    def __repr__(self):
        return f'<Upload {self.filename}>'


class Setting(db.Model):
    __tablename__ = 'settings'

    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(100), unique=True, nullable=False)
    value = db.Column(db.Text, nullable=False)

    @classmethod
    def get(cls, key, default=''):
        row = db.session.query(cls).filter_by(key=key).first()
        return row.value if row else default

    @classmethod
    def set(cls, key, value):
        row = db.session.query(cls).filter_by(key=key).first()
        if row:
            row.value = value
        else:
            db.session.add(cls(key=key, value=value))
        db.session.commit()


class QueryReport(db.Model):
    __tablename__ = 'query_reports'

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = tenant_column()
    module_id = db.Column(db.Integer, db.ForeignKey('modules.id'), nullable=False)
    name = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, default='')
    sql = db.Column(db.Text, nullable=False)
    chart_type = db.Column(db.String(20), default='none')
    label_column = db.Column(db.String(100), default='')
    data_columns = db.Column(db.String(500), default='')
    chart_title = db.Column(db.String(200), default='')
    schedule_cron = db.Column(db.String(100), default='')
    email_to = db.Column(db.String(500), default='')
    email_subject = db.Column(db.String(200), default='')
    last_run = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc),
                           onupdate=lambda: datetime.now(timezone.utc))

    module = db.relationship('Module', backref=db.backref('query_reports', lazy='dynamic'))

    def __repr__(self):
        return f'<QueryReport {self.name}>'


class ExecutionLog(db.Model):
    __tablename__ = 'execution_logs'

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = tenant_column()
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    source_type = db.Column(db.String(20), nullable=False)
    source_name = db.Column(db.String(200), nullable=False)
    duration_ms = db.Column(db.Integer, default=0)
    status = db.Column(db.String(10), default='success')
    stdout = db.Column(db.Text, default='')
    error_message = db.Column(db.Text, default='')

    def __repr__(self):
        return f'<ExecutionLog {self.source_type}:{self.source_name} {self.status}>'


class ScriptExecution(db.Model):
    __tablename__ = 'script_executions'

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = tenant_column()
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    started_at = db.Column(db.DateTime, nullable=True)
    completed_at = db.Column(db.DateTime, nullable=True)
    status = db.Column(db.String(20), default='queued')
    source_type = db.Column(db.String(20), nullable=False)
    source_name = db.Column(db.String(200), nullable=False)
    script_name = db.Column(db.String(200), nullable=False)
    module_id = db.Column(db.Integer, nullable=True)
    duration_ms = db.Column(db.Integer, default=0)
    result_summary = db.Column(db.Text, default='')
    error_message = db.Column(db.Text, default='')
    correlation_id = db.Column(db.String(100), nullable=True)

    def __repr__(self):
        return f'<ScriptExecution {self.source_type}:{self.source_name} {self.status}>'


class ImportJob(db.Model):
    """Tracks a module import that runs in the background (async_executor).

    Large XML imports can take long enough to risk timing out the HTTP request
    that triggered them. Admin upload imports are queued here and executed on
    the shared thread pool; callers poll this table for completion instead of
    blocking. See async_executor.submit_import().
    """
    __tablename__ = 'import_jobs'

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = tenant_column()
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc),
                           onupdate=lambda: datetime.now(timezone.utc))
    status = db.Column(db.String(20), default='queued')  # queued | completed | failed
    source = db.Column(db.String(50), default='upload')  # upload | clone | marketplace | ...
    module_id = db.Column(db.Integer, nullable=True)
    update_existing = db.Column(db.Boolean, default=False)
    version_comment = db.Column(db.Text, default='')
    created_by_user_id = db.Column(db.Integer, nullable=True)
    result_summary = db.Column(db.Text, default='')

    def __repr__(self):
        return f'<ImportJob #{self.id} {self.status}>'


class DeadLetterEntry(db.Model):
    """Durable store for failed trigger/webhook executions.

    Replaces the previous in-memory list so that failed executions survive a
    restart and are shared across workers/gunicorn instances. The admin UI at
    /__admin/dead-letter can review, retry, and clear these entries.
    """
    __tablename__ = 'dead_letter_entries'

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = tenant_column()
    trigger_name = db.Column(db.String(200), nullable=False)
    event_type = db.Column(db.String(50), nullable=False)
    target = db.Column(db.String(200), default='')
    error_message = db.Column(db.Text, nullable=False)
    module_id = db.Column(db.Integer, nullable=True)
    script_id = db.Column(db.Integer, nullable=True)
    status = db.Column(db.String(20), default='failed')  # failed | retrying | succeeded | exhausted
    retry_count = db.Column(db.Integer, default=0)
    # Original webhook payload / trigger context, so replay is faithful (F8).
    payload_json = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc),
                           onupdate=lambda: datetime.now(timezone.utc))

    def __repr__(self):
        return f'<DeadLetterEntry {self.trigger_name} {self.event_type}>'


class WebhookDelivery(db.Model):
    """Idempotency ledger for inbound webhook deliveries (Phase 2, F8).

    A sender-supplied key is unique per webhook slug. A repeated key replays
    the original response instead of firing the trigger a second time.
    """
    __tablename__ = 'webhook_deliveries'
    __table_args__ = (
        db.UniqueConstraint(
            'tenant_id', 'webhook_slug', 'idempotency_key',
            name='uq_webhook_delivery_key',
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = tenant_column()
    webhook_slug = db.Column(db.String(200), nullable=False, index=True)
    idempotency_key = db.Column(db.String(200), nullable=False)
    status = db.Column(db.String(20), default='processing')  # processing | completed
    response_status = db.Column(db.Integer, nullable=True)
    response_body = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    completed_at = db.Column(db.DateTime, nullable=True)

    def __repr__(self):
        return f'<WebhookDelivery {self.webhook_slug}:{self.idempotency_key}>'


class EmailOutbox(db.Model):
    """Durable outbound email queue (Phase 2, F8).

    Scripts and scheduled reports enqueue here instead of opening an SMTP
    connection during the request. A scheduler job delivers with backoff.
    """
    __tablename__ = 'email_outbox'

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = tenant_column()
    to_address = db.Column(db.String(500), nullable=False)
    subject = db.Column(db.String(300), nullable=False)
    body = db.Column(db.Text, nullable=False)
    html = db.Column(db.Boolean, default=False)
    status = db.Column(db.String(20), default='queued', index=True)
    # queued | sending | sent | failed | exhausted
    attempts = db.Column(db.Integer, default=0)
    last_error = db.Column(db.Text, nullable=True)
    next_attempt_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    sent_at = db.Column(db.DateTime, nullable=True)

    def __repr__(self):
        return f'<EmailOutbox {self.to_address!r} {self.status}>'


class DynamicTableRegistry(db.Model):
    __tablename__ = 'dynamic_table_registry'

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = tenant_column()
    module_id = db.Column(db.Integer, db.ForeignKey('modules.id'), nullable=False, index=True)
    table_name = db.Column(db.String(200), nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    module = db.relationship('Module', backref=db.backref('dynamic_tables', lazy='dynamic'))

    def __repr__(self):
        return f'<DynamicTableRegistry {self.table_name} -> module {self.module_id}>'


class Credential(db.Model):
    __tablename__ = 'credentials'

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = tenant_column()
    module_id = db.Column(db.Integer, db.ForeignKey('modules.id'), nullable=False, index=True)
    name = db.Column(db.String(200), nullable=False)
    credential_type = db.Column(db.String(50), default='api_key')
    value_encrypted = db.Column(db.Text, nullable=False)
    description = db.Column(db.Text, default='')
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc),
                           onupdate=lambda: datetime.now(timezone.utc))

    module = db.relationship('Module', backref=db.backref('credentials', lazy='dynamic'))

    def __repr__(self):
        return f'<Credential {self.name} ({self.credential_type})>'


class IncomingEmail(db.Model):
    __tablename__ = 'incoming_emails'

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = tenant_column()
    message_id = db.Column(db.String(500), default='')
    subject = db.Column(db.String(500), default='')
    from_address = db.Column(db.String(500), nullable=False)
    to_address = db.Column(db.String(500), default='')
    body_text = db.Column(db.Text, default='')
    body_html = db.Column(db.Text, default='')
    attachments = db.Column(db.Text, default='')
    module_slug = db.Column(db.String(200), default='')
    processed = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    processed_at = db.Column(db.DateTime, nullable=True)

    def __repr__(self):
        return f'<IncomingEmail {self.subject!r} from {self.from_address}>'


class AuditLog(db.Model):
    __tablename__ = 'audit_logs'

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = tenant_column()
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), index=True)
    user_id = db.Column(db.Integer, nullable=True)
    user_name = db.Column(db.String(80), default='')
    action = db.Column(db.String(100), nullable=False)
    entity_type = db.Column(db.String(50), nullable=False)
    entity_id = db.Column(db.Integer, nullable=True)
    entity_name = db.Column(db.String(200), default='')
    details = db.Column(db.Text, default='')
    ip_address = db.Column(db.String(100), default='')

    def __repr__(self):
        return f'<AuditLog {self.action} {self.entity_type}:{self.entity_name} by {self.user_name}>'


class RateLimitAttempt(db.Model):
    """DB-backed rate limit attempt tracking for multi-process deployments."""
    __tablename__ = 'rate_limit_attempts'

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = tenant_column()
    # The rate limit key (e.g., "login:192.168.1.1" or "webhook:my-hook:10.0.0.1")
    key = db.Column(db.String(256), nullable=False, index=True)
    # Timestamp of the attempt (stored as float for precision)
    timestamp = db.Column(db.Float, nullable=False)
    # Created at for cleanup purposes
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    __table_args__ = (
        # Composite index for efficient window queries
        db.Index('ix_rate_limit_key_timestamp', 'key', 'timestamp'),
    )

    def __repr__(self):
        return f'<RateLimitAttempt {self.key} at {self.timestamp}>'


class ApiKey(db.Model):
    """API key for programmatic access to the platform.

    Keys are stored as bcrypt hashes; the plaintext is shown once at creation.
    Supports per-key rate limiting, expiration, and revocation.
    """
    __tablename__ = 'api_keys'

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = tenant_column()
    name = db.Column(db.String(200), nullable=False)
    # bcrypt hash of the key token
    key_hash = db.Column(db.String(60), nullable=False, unique=True)
    # Prefix shown in UI (e.g., "paf_sk_abc123...")
    key_prefix = db.Column(db.String(20), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    module_id = db.Column(db.Integer, db.ForeignKey('modules.id'), nullable=True)
    is_active = db.Column(db.Boolean, default=True)
    # Optional expiration
    expires_at = db.Column(db.DateTime, nullable=True)
    # Usage tracking
    last_used_at = db.Column(db.DateTime, nullable=True)
    request_count = db.Column(db.Integer, default=0)
    # Rate limiting: 0 means unlimited
    max_requests_per_minute = db.Column(db.Integer, default=60)
    max_requests_per_hour = db.Column(db.Integer, default=1000)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    user = db.relationship('User', backref=db.backref('api_keys', lazy='dynamic'))
    module = db.relationship('Module', backref=db.backref('api_keys', lazy='dynamic'))

    def __repr__(self):
        return f'<ApiKey {self.name} ({self.key_prefix}...{self.key_hash[:8]})>'


class ApiLog(db.Model):
    """Audit trail for API request/response logging.

    Records every API call with method, path, status code, duration,
    client IP, and associated API key (if used).  Used for monitoring,
    debugging, and compliance auditing.
    """
    __tablename__ = 'api_logs'

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = tenant_column()
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), index=True)
    method = db.Column(db.String(10), nullable=False)
    path = db.Column(db.String(500), nullable=False)
    status_code = db.Column(db.Integer, nullable=False)
    duration_ms = db.Column(db.Integer, default=0)
    client_ip = db.Column(db.String(100), default='')
    user_agent = db.Column(db.String(500), default='')
    api_key_id = db.Column(db.Integer, db.ForeignKey('api_keys.id'), nullable=True)
    request_body = db.Column(db.Text, default='')
    response_summary = db.Column(db.Text, default='')

    api_key = db.relationship('ApiKey')

    def __repr__(self):
        return f'<ApiLog {self.method} {self.path} -> {self.status_code}>'


class OAuthProvider(db.Model):
    """OAuth 2.0 provider configuration (Google, GitHub, etc.).

    Optional: providers are only active when enabled=True.  The platform
    continues to work with local username/password auth when all providers
    are disabled.
    """
    __tablename__ = 'oauth_providers'

    id = db.Column(db.Integer, primary_key=True)
    # Provider identifier: 'google', 'github', etc.
    provider_id = db.Column(db.String(50), nullable=False, unique=True)
    display_name = db.Column(db.String(100), default='')
    client_id = db.Column(db.String(200), default='')
    client_secret = db.Column(db.String(500), default='')
    # OAuth endpoints (auto-populated for known providers)
    authorize_url = db.Column(db.String(500), default='')
    token_url = db.Column(db.String(500), default='')
    userinfo_url = db.Column(db.String(500), default='')
    # Scopes to request (comma-separated)
    scopes = db.Column(db.String(500), default='')
    enabled = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    def __repr__(self):
        return f'<OAuthProvider {self.provider_id} ({"enabled" if self.enabled else "disabled"})>'


class OAuthToken(db.Model):
    """Stored OAuth tokens for a user (access + refresh)."""
    __tablename__ = 'oauth_tokens'

    id = db.Column(db.Integer, primary_key=True)
    tenant_id = tenant_column()
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    provider_id = db.Column(db.String(50), nullable=False)
    # External user identifier from the provider
    external_user_id = db.Column(db.String(200), nullable=False)
    access_token = db.Column(db.Text, default='')
    refresh_token = db.Column(db.Text, default='')
    token_type = db.Column(db.String(50), default='Bearer')
    expires_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

    user = db.relationship('User')

    __table_args__ = (
        db.UniqueConstraint('tenant_id', 'provider_id', 'external_user_id',
                            name='uq_provider_external_user'),
    )

    def __repr__(self):
        return f'<OAuthToken {self.provider_id}:{self.external_user_id}>'
