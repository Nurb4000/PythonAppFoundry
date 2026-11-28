"""Persistent tenant context and row-level isolation.

A tenant is a real database record with real memberships. ORM statements for
tenant-owned models are automatically constrained to the active tenant, and new
rows are stamped from trusted application context. Callers that deliberately
need a cross-tenant lookup (platform administration, login, API-key lookup) must
opt out explicitly with :func:`unscoped_query`.
"""
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps

from flask import abort, g, has_app_context, has_request_context, request, session
from flask_login import current_user
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from app import db

logger = logging.getLogger(__name__)

DEFAULT_TENANT_ID = 1

_current_tenant = ContextVar('paf_current_tenant', default=None)
_current_tenant_id = ContextVar('paf_current_tenant_id', default=None)
_listeners_registered = False


class Tenant:
    """Compatibility wrapper around a persisted tenant row."""

    def __init__(self, id, name, slug, config=None):
        self.id = id
        self.name = name
        self.slug = slug
        self.config = config or {}

    @property
    def subdomain(self):
        return self.config.get('subdomain') or None

    @property
    def path_prefix(self):
        return self.config.get('path_prefix') or None

    def __repr__(self):
        return f'<Tenant {self.name} ({self.slug})>'


def _wrap(tenant_row):
    if tenant_row is None:
        return None
    return Tenant(
        id=tenant_row.id,
        name=tenant_row.name,
        slug=tenant_row.slug,
        config={
            'subdomain': tenant_row.subdomain or '',
            'path_prefix': tenant_row.path_prefix or '',
        },
    )


def _set_g(name, value):
    if has_app_context():
        setattr(g, name, value)


def _is_tenant_owned(mapper):
    """Return True for row-scoped application models.

    ``TenantMembership`` is the identity→tenant grant itself and must stay
    readable across tenants for authorization checks.
    """
    if mapper is None or 'tenant_id' not in mapper.columns:
        return False
    return mapper.class_.__name__ != 'TenantMembership'


def _discard_stale_tenant_objects(tenant_id):
    """Drop cached rows from the previous tenant before switching.

    SQLAlchemy's identity map is consulted before a ``Session.get()`` SQL
    statement is emitted, so expiring alone can raise ``ObjectDeletedError``
    when an old object is touched. Removing stale objects lets normal tenant
    filtering return ``None`` instead.
    """
    if not has_app_context():
        return
    from sqlalchemy import inspect

    session = db.session
    stale = []
    for entry in list(session.identity_map.values()) + list(session.new):
        state = inspect(entry)
        instance = state.obj() if hasattr(state, 'obj') else entry
        mapper = getattr(state, 'mapper', None)
        # Read only the already-loaded value; touching an expired attribute
        # here would trigger a refresh under the wrong tenant context.
        loaded_tenant_id = state.dict.get('tenant_id')
        if (mapper is not None and _is_tenant_owned(mapper)
                and loaded_tenant_id not in (None, tenant_id)):
            stale.append(instance)
    for obj in stale:
        session.expunge(obj)


def get_current_tenant_id():
    """Return the active tenant ID, defaulting to the seeded tenant.

    Requests set this explicitly in ``before_request``; background jobs use
    :func:`tenant_context`. The fallback keeps startup and legacy fixture code
    deterministic without accepting tenant IDs from user input.
    """
    tenant = _current_tenant.get()
    if tenant is not None:
        return tenant.id
    tenant_id = _current_tenant_id.get()
    if tenant_id is not None:
        return tenant_id
    if has_request_context():
        if getattr(g, '_current_tenant_id', None) is not None:
            return g._current_tenant_id
        if session.get('tenant_id'):
            return int(session['tenant_id'])
    return DEFAULT_TENANT_ID


def set_current_tenant(tenant):
    """Set the active tenant from a model row or compatibility wrapper."""
    tenant_id = None if tenant is None else tenant.id
    _discard_stale_tenant_objects(tenant_id)
    _current_tenant.set(tenant)
    _current_tenant_id.set(tenant_id)
    _set_g('_current_tenant', tenant)
    _set_g('_current_tenant_id', tenant_id)


def set_current_tenant_id(tenant_id):
    """Set the active tenant ID without loading a tenant row."""
    # A session may hold objects loaded under the previous tenant. Drop them
    # so identity-map lookups cannot bypass the ORM tenant filter.
    if _current_tenant_id.get() != tenant_id:
        _discard_stale_tenant_objects(tenant_id)
    _current_tenant.set(None)
    _current_tenant_id.set(tenant_id)
    _set_g('_current_tenant', None)
    _set_g('_current_tenant_id', tenant_id)


def reset_tenant_context():
    """Clear the current tenant at the end of a request/app context."""
    _current_tenant.set(None)
    _current_tenant_id.set(None)
    if has_app_context():
        g.pop('_current_tenant', None)
        g.pop('_current_tenant_id', None)
        g.pop('_tenant_membership', None)


@contextmanager
def tenant_context(tenant_id):
    """Run a block with an explicit tenant, restoring the prior context."""
    tenant_id = getattr(tenant_id, 'id', tenant_id)
    previous_tenant = _current_tenant.get()
    previous_token = _current_tenant_id.get()
    previous_g_id = getattr(g, '_current_tenant_id', None) if has_app_context() else None
    previous_g_tenant = getattr(g, '_current_tenant', None) if has_app_context() else None
    set_current_tenant_id(tenant_id)
    try:
        yield tenant_id
    finally:
        _current_tenant.set(previous_tenant)
        _current_tenant_id.set(previous_token)
        if has_app_context():
            g._current_tenant_id = previous_g_id
            g._current_tenant = previous_g_tenant


def get_current_tenant():
    """Return the active tenant as a compatibility wrapper."""
    tenant = _current_tenant.get()
    if tenant is not None:
        return tenant
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        return None
    from app.models import Tenant as TenantModel

    return _wrap(unscoped_query(TenantModel).filter_by(id=tenant_id).first())


def iter_tenant_ids():
    """Return IDs of all active tenants for fan-out background jobs."""
    from app.models import Tenant as TenantModel

    rows = unscoped_query(TenantModel.id).filter_by(is_active=True).order_by(
        TenantModel.id
    ).all()
    return [row[0] for row in rows]


def unscoped_query(*entities):
    """Build a query that deliberately bypasses tenant row filtering."""
    return db.session.query(*entities).execution_options(include_all_tenants=True)


@event.listens_for(Session, 'do_orm_execute')
def _scope_tenant_rows(execute_state):
    """Constrain ORM reads/writes to the active tenant unless opted out."""
    if not execute_state.is_orm_statement or execute_state.is_insert:
        return
    if execute_state.execution_options.get('include_all_tenants'):
        return
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        return
    for mapper in execute_state.all_mappers:
        if _is_tenant_owned(mapper):
            execute_state.statement = execute_state.statement.where(
                mapper.columns.tenant_id == tenant_id
            )


@event.listens_for(Session, 'before_flush')
def _stamp_tenant_rows(session, flush_context, instances):
    """Stamp new tenant-owned rows with the active tenant."""
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        return
    for obj in session.new:
        if 'tenant_id' in getattr(type(obj), '__table__', {}).columns:
            if obj.tenant_id is None:
                obj.tenant_id = tenant_id


def init_listeners():
    """Register model hooks once. Called after models are imported."""
    global _listeners_registered
    if _listeners_registered:
        return
    from app.models import TenantMembership, User

    @event.listens_for(User, 'after_insert')
    def _create_membership(mapper, connection, target):
        """Give every new identity a membership in its creating tenant."""
        tenant_id = get_current_tenant_id()
        exists = connection.execute(
            select(TenantMembership.id).where(
                TenantMembership.user_id == target.id,
                TenantMembership.tenant_id == tenant_id,
            )
        ).first()
        if exists is None:
            connection.execute(
                TenantMembership.__table__.insert().values(
                    user_id=target.id,
                    tenant_id=tenant_id,
                    role=target.role or 'user',
                    is_active=True,
                )
            )

    _listeners_registered = True


def init_tenants(app):
    """Seed the persistent default tenant and backfill legacy memberships."""
    from app.models import Tenant as TenantModel, TenantMembership, User
    from app.services.app_state import get_state

    with app.app_context():
        init_listeners()
        tenant = unscoped_query(TenantModel).filter_by(id=DEFAULT_TENANT_ID).first()
        if tenant is None:
            tenant = TenantModel(
                id=DEFAULT_TENANT_ID,
                name='Default',
                slug='default',
                subdomain=None,
                path_prefix=None,
                is_active=True,
            )
            db.session.add(tenant)
            db.session.commit()

        for user in unscoped_query(User).all():
            exists = unscoped_query(TenantMembership).filter_by(
                user_id=user.id, tenant_id=DEFAULT_TENANT_ID
            ).first()
            if exists is None:
                db.session.add(TenantMembership(
                    user_id=user.id,
                    tenant_id=DEFAULT_TENANT_ID,
                    role=user.role or 'user',
                    is_active=True,
                ))
        db.session.commit()

        state = get_state(app)
        state.tenants = {
            row.slug: _wrap(row)
            for row in unscoped_query(TenantModel).filter_by(is_active=True).all()
        }
        state.default_tenant = state.tenants.get('default')


def get_tenant_by_subdomain(subdomain):
    """Look up an active tenant by subdomain."""
    from app.models import Tenant as TenantModel

    if not subdomain:
        return None
    row = unscoped_query(TenantModel).filter_by(
        subdomain=subdomain, is_active=True
    ).first()
    return _wrap(row)


def get_tenant_by_path_prefix(prefix):
    """Look up an active tenant by path prefix."""
    from app.models import Tenant as TenantModel

    if not prefix:
        return None
    row = unscoped_query(TenantModel).filter_by(
        path_prefix=prefix, is_active=True
    ).first()
    return _wrap(row)


def get_membership(user_id, tenant_id=None):
    """Return an active membership, or ``None``."""
    from app.models import TenantMembership

    tenant_id = get_current_tenant_id() if tenant_id is None else tenant_id
    return unscoped_query(TenantMembership).filter_by(
        user_id=user_id, tenant_id=tenant_id, is_active=True
    ).first()


def get_memberships(user_id):
    """Return all active memberships for a user."""
    from app.models import TenantMembership

    return unscoped_query(TenantMembership).filter_by(
        user_id=user_id, is_active=True
    ).order_by(TenantMembership.id).all()


def current_membership():
    """Return the active tenant membership for the logged-in principal."""
    membership = getattr(g, '_tenant_membership', None)
    if membership is not None:
        return membership
    if not current_user.is_authenticated:
        return None
    membership = get_membership(current_user.id)
    if has_app_context():
        g._tenant_membership = membership
    return membership


def effective_role(user=None):
    """Return the active tenant role, never a stale global role.

    ``user`` may be an explicit principal (API keys) when Flask-Login's
    ``current_user`` is anonymous.
    """
    from flask_login import current_user as _current_user

    explicit = user is not None
    user = user if explicit else _current_user
    membership = getattr(g, '_tenant_membership', None)
    if membership is not None and (
        explicit or getattr(user, 'is_authenticated', False)
    ) and getattr(membership, 'user_id', None) == getattr(user, 'id', None):
        return membership.role
    if explicit or getattr(user, 'is_authenticated', False):
        membership = get_membership(user.id)
        if membership is not None:
            return membership.role
    return getattr(user, 'role', None)


def tenant_role_required(*roles):
    """Require an active membership with one of ``roles`` in this tenant."""
    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            membership = current_membership()
            if membership is None or membership.role not in roles:
                abort(403)
            return f(*args, **kwargs)
        return wrapper
    return decorator


def _candidate_from_request():
    host = request.host.split(':')[0]
    subdomain = host.split('.')[0] if '.' in host else ''
    if subdomain and subdomain not in ('www', 'app', 'api'):
        tenant = get_tenant_by_subdomain(subdomain)
        if tenant is not None:
            return tenant

    prefix = request.path.split('/')[1] if request.path.count('/') > 1 else ''
    excluded = {'__admin', '__api', '__auth', '__oauth', 'static', 'uploads', 'healthz'}
    if prefix and prefix not in excluded:
        return get_tenant_by_path_prefix(prefix)
    return None


def select_tenant_for_request():
    """Resolve the active tenant and enforce membership for sessions."""
    candidate = _candidate_from_request()

    if current_user.is_authenticated:
        requested_id = session.get('tenant_id')
        if requested_id is not None:
            membership = get_membership(current_user.id, int(requested_id))
            if membership is None:
                abort(403)
        elif candidate is not None:
            membership = get_membership(current_user.id, candidate.id)
            if membership is None:
                abort(403)
        else:
            memberships = get_memberships(current_user.id)
            membership = memberships[0] if memberships else None
            if membership is None:
                abort(403)
        set_current_tenant_id(membership.tenant_id)
        if has_app_context():
            g._tenant_membership = membership
        return

    # Unauthenticated public routes may select a tenant by host/path. Admin and
    # API authentication perform their own membership checks once a principal
    # is known.
    set_current_tenant_id(candidate.id if candidate is not None else DEFAULT_TENANT_ID)


def bind_principal(user, tenant_id):
    """Bind a non-session principal (API key) to an authorized membership.

    Returns the membership, or ``None`` when the identity is not a member of
    the requested tenant. Callers must translate ``None`` into an auth failure.
    """
    if user is None or tenant_id is None:
        return None
    membership = get_membership(user.id, int(tenant_id))
    if membership is None:
        return None
    set_current_tenant_id(membership.tenant_id)
    if has_app_context():
        g._tenant_membership = membership
    return membership


def set_session_tenant(user, tenant_id=None):
    """Bind a freshly authenticated session to an authorized tenant."""
    candidate = _candidate_from_request()
    if tenant_id is None:
        tenant_id = candidate.id if candidate is not None else session.get('tenant_id')
    membership = None
    if tenant_id is not None:
        membership = get_membership(user.id, int(tenant_id))
        if membership is None:
            abort(403)
    else:
        memberships = get_memberships(user.id)
        membership = memberships[0] if memberships else None
        if membership is None:
            abort(403)
    session['tenant_id'] = membership.tenant_id
    set_current_tenant_id(membership.tenant_id)
    if has_app_context():
        g._tenant_membership = membership
    return membership


def create_tenant(name, slug, subdomain=None, path_prefix=None, owner_id=None):
    """Create a tenant and its default system module atomically."""
    from app.models import Module, Tenant as TenantModel, TenantMembership

    tenant = TenantModel(
        name=name, slug=slug, subdomain=subdomain or None,
        path_prefix=path_prefix or None, is_active=True,
    )
    db.session.add(tenant)
    db.session.flush()
    if owner_id is not None:
        db.session.add(TenantMembership(
            user_id=owner_id, tenant_id=tenant.id, role='admin', is_active=True
        ))
    with tenant_context(tenant.id):
        system_module = Module(
            name='System Automation',
            slug='system-automation',
            description='Built-in system module for platform-wide automations.',
            version='1.0.0',
            author='System',
            is_system=True,
        )
        db.session.add(system_module)
        db.session.commit()
    return tenant


def ensure_system_module():
    """Create the system module for the active tenant if it is missing."""
    from app.models import Module

    tenant_id = get_current_tenant_id()
    module = unscoped_query(Module).filter_by(
        tenant_id=tenant_id, slug='system-automation'
    ).first()
    if module is None:
        db.session.add(Module(
            name='System Automation',
            slug='system-automation',
            description=(
                'Built-in system module for platform-wide automations, '
                'reports, and utilities. Cannot be deleted.'
            ),
            version='1.0.0',
            author='System',
            is_system=True,
            tenant_id=tenant_id,
        ))
        db.session.commit()
    return module
