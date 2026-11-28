"""Admin routes for tenants and memberships (Phase 2, F2).

Tenants are platform-level records. Only a global administrator may create,
edit, or grant memberships; every authenticated user may switch between tenants
they are an active member of.
"""
from flask import Blueprint, abort, redirect, request, url_for
from flask_login import login_required

from app import db
from app.models import Tenant, TenantMembership, User
from app.services.admin_utils import platform_admin_required, render_admin
from app.services.audit import log_audit
from app.services.csrf import csrf_protect
from app.services.tenant import (
    create_tenant, get_memberships, set_session_tenant, unscoped_query,
)

tenants_bp = Blueprint('tenants', __name__)


def _get_tenant(id):
    tenant = unscoped_query(Tenant).filter_by(id=id).first()
    if tenant is None:
        abort(404)
    return tenant


@tenants_bp.route('/')
@platform_admin_required
def list_tenants():
    tenants = unscoped_query(Tenant).order_by(Tenant.id).all()
    member_counts = {
        row.tenant_id: row.count
        for row in unscoped_query(
            TenantMembership.tenant_id, db.func.count(TenantMembership.id)
        ).group_by(TenantMembership.tenant_id).all()
    }
    return render_admin(
        'Tenants', 'admin/tenants/list.html',
        tenants=tenants, member_counts=member_counts,
    )


@tenants_bp.route('/new', methods=['GET', 'POST'])
@platform_admin_required
@csrf_protect
def new_tenant():
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        slug = request.form.get('slug', '').strip()
        subdomain = request.form.get('subdomain', '').strip() or None
        path_prefix = request.form.get('path_prefix', '').strip() or None
        owner_id = request.form.get('owner_id', type=int)
        if not name or not slug:
            return render_admin(
                'New Tenant', 'admin/tenants/new.html',
                error='Name and slug are required.',
                users=unscoped_query(User).order_by(User.username).all(),
            )
        if unscoped_query(Tenant).filter_by(slug=slug).first() is not None:
            return render_admin(
                'New Tenant', 'admin/tenants/new.html',
                error='A tenant with that slug already exists.',
                users=unscoped_query(User).order_by(User.username).all(),
            )
        tenant = create_tenant(
            name, slug, subdomain=subdomain, path_prefix=path_prefix,
            owner_id=owner_id,
        )
        log_audit('create', 'tenant', tenant.id, tenant.slug)
        return redirect(url_for('admin.tenants.list_tenants'))
    return render_admin(
        'New Tenant', 'admin/tenants/new.html', error=None,
        users=unscoped_query(User).order_by(User.username).all(),
    )


@tenants_bp.route('/<int:id>/edit', methods=['GET', 'POST'])
@platform_admin_required
@csrf_protect
def edit_tenant(id):
    tenant = _get_tenant(id)
    if request.method == 'POST':
        tenant.name = request.form.get('name', '').strip()
        tenant.slug = request.form.get('slug', '').strip()
        tenant.subdomain = request.form.get('subdomain', '').strip() or None
        tenant.path_prefix = request.form.get('path_prefix', '').strip() or None
        tenant.is_active = 'is_active' in request.form
        db.session.commit()
        log_audit('edit', 'tenant', tenant.id, tenant.slug)
        return redirect(url_for('admin.tenants.list_tenants'))
    return render_admin('Edit Tenant', 'admin/tenants/edit.html', tenant=tenant)


@tenants_bp.route('/<int:id>/members', methods=['GET', 'POST'])
@platform_admin_required
@csrf_protect
def tenant_members(id):
    tenant = _get_tenant(id)
    if request.method == 'POST':
        user_id = request.form.get('user_id', type=int)
        role = request.form.get('role', 'user')
        if user_id and role in ('admin', 'developer', 'user'):
            existing = unscoped_query(TenantMembership).filter_by(
                user_id=user_id, tenant_id=tenant.id
            ).first()
            if existing is None:
                db.session.add(TenantMembership(
                    user_id=user_id, tenant_id=tenant.id,
                    role=role, is_active=True,
                ))
            else:
                existing.role = role
                existing.is_active = True
            db.session.commit()
            log_audit('grant', 'tenant_membership', tenant.id, tenant.slug,
                      details=f'user={user_id}; role={role}')
        return redirect(url_for('admin.tenants.tenant_members', id=tenant.id))

    memberships = unscoped_query(TenantMembership).filter_by(
        tenant_id=tenant.id
    ).order_by(TenantMembership.id).all()
    user_ids = [m.user_id for m in memberships]
    users = {
        u.id: u.username
        for u in unscoped_query(User).filter(User.id.in_(user_ids)).all()
    } if user_ids else {}
    return render_admin(
        'Tenant Members', 'admin/tenants/members.html',
        tenant=tenant, memberships=memberships, users=users,
        available_users=unscoped_query(User).order_by(User.username).all(),
    )


@tenants_bp.route('/<int:id>/members/<int:user_id>/remove', methods=['POST'])
@platform_admin_required
@csrf_protect
def remove_member(id, user_id):
    tenant = _get_tenant(id)
    membership = unscoped_query(TenantMembership).filter_by(
        tenant_id=tenant.id, user_id=user_id
    ).first()
    if membership is not None:
        db.session.delete(membership)
        db.session.commit()
        log_audit('revoke', 'tenant_membership', tenant.id, tenant.slug,
                  details=f'user={user_id}')
    return redirect(url_for('admin.tenants.tenant_members', id=tenant.id))


@tenants_bp.route('/switch', methods=['POST'])
@login_required
@csrf_protect
def switch_tenant():
    """Switch the session to another tenant the user is a member of."""
    from flask_login import current_user

    tenant_id = request.form.get('tenant_id', type=int)
    allowed = {m.tenant_id for m in get_memberships(current_user.id)}
    if tenant_id not in allowed:
        log_audit('deny', 'tenant_switch', tenant_id,
                  details=f'user={current_user.id}')
        abort(403)
    set_session_tenant(current_user, tenant_id)
    return redirect(request.form.get('next') or url_for('dynamic.handle_dynamic', slug=''))
