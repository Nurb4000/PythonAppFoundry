"""F2: tenants are persisted boundaries, not routing labels."""
import bcrypt
import pytest

from app import db
from app.models import Group, Module, Tenant, TenantMembership, Trigger, User
from app.services.api_key import create_api_key
from app.services.tenant import (
    create_tenant, get_current_tenant_id, tenant_context, unscoped_query,
)
from app.services.tenant_sql import execute_tenant_sql
from app.services.triggers import webhook_target_tenants


def _user(username, role='admin'):
    return User(
        username=username,
        password_hash=bcrypt.hashpw(b'pw', bcrypt.gensalt()).decode(),
        role=role, is_active=True, is_approved=True,
    )


class TestPersistentTenants:
    def test_create_tenant_persists_owner_membership_and_system_module(self, app_context, clean_db):
        user = _user('tenant-owner')
        db.session.add(user)
        db.session.commit()

        tenant = create_tenant('Acme', 'acme-tenant', owner_id=user.id)

        assert unscoped_query(Tenant).filter_by(id=tenant.id).one().slug == 'acme-tenant'
        membership = unscoped_query(TenantMembership).filter_by(
            user_id=user.id, tenant_id=tenant.id
        ).one()
        assert membership.role == 'admin'
        module = unscoped_query(Module).filter_by(
            tenant_id=tenant.id, slug='system-automation'
        ).one()
        assert module.is_system is True

    def test_orm_queries_are_scoped_and_new_rows_are_stamped(self, app_context, clean_db):
        first = create_tenant('First', 'first-scope')
        second = create_tenant('Second', 'second-scope')

        with tenant_context(first.id):
            db.session.add(Module(
                name='Shared slug', slug='same-slug', version='1.0.0', author='Test'
            ))
            db.session.commit()
            first_module = db.session.query(Module).filter_by(slug='same-slug').one()

        with tenant_context(second.id):
            assert db.session.get(Module, first_module.id) is None
            db.session.add(Module(
                name='Shared slug', slug='same-slug', version='1.0.0', author='Test'
            ))
            db.session.commit()
            second_module = db.session.query(Module).filter_by(slug='same-slug').one()

        assert first_module.tenant_id == first.id
        assert second_module.tenant_id == second.id
        assert second_module.id != first_module.id

    def test_tenant_context_restores_previous_tenant(self, app_context):
        with tenant_context(7):
            assert get_current_tenant_id() == 7
            with tenant_context(9):
                assert get_current_tenant_id() == 9
            assert get_current_tenant_id() == 7

    def test_group_memberships_are_tenant_stamped(self, app_context, clean_db):
        tenant = create_tenant('Group tenant', 'group-tenant')
        user = _user('group-user', role='user')
        db.session.add(user)
        with tenant_context(tenant.id):
            group = Group(name='isolated-group')
            db.session.add(group)
            db.session.flush()
            group_id = group.id
            user.groups.append(group)
            db.session.commit()

        association = db.session.execute(
            db.text('SELECT tenant_id FROM user_groups WHERE group_id = :gid'),
            {'gid': group_id},
        ).scalar()
        assert association == tenant.id


class TestRequestTenantBinding:
    def test_path_prefix_selects_persisted_tenant(self, app, clean_db, app_context):
        tenant = create_tenant('Prefixed', 'prefixed', path_prefix='prefixed')

        for func in app.before_request_funcs.get(None, []):
            if func.__name__ != 'select_tenant':
                continue
            with app.test_request_context('/prefixed/page'):
                func()
                assert get_current_tenant_id() == tenant.id
            with app.test_request_context('/__api/modules'):
                func()
                assert get_current_tenant_id() == 1

    def test_session_cannot_select_a_tenant_without_membership(self, client, app_context, clean_db):
        mine = create_tenant('Mine', 'mine-session')
        other = create_tenant('Other', 'other-session')
        user = _user('session-user')
        db.session.add(user)
        db.session.commit()
        db.session.add(TenantMembership(
            user_id=user.id, tenant_id=mine.id, role='admin', is_active=True
        ))
        db.session.commit()

        with client.session_transaction() as sess:
            sess['_user_id'] = str(user.id)
            sess['tenant_id'] = str(other.id)
        assert client.get('/__admin/modules/').status_code == 403

        with client.session_transaction() as sess:
            sess['tenant_id'] = str(mine.id)
        assert client.get('/__admin/modules/').status_code == 200

    def test_api_key_only_sees_its_own_tenant_data(self, client, app_context, clean_db):
        first = create_tenant('API first', 'api-first')
        second = create_tenant('API second', 'api-second')
        user = _user('api-tenant-user')
        db.session.add(user)
        db.session.commit()
        db.session.add(TenantMembership(
            user_id=user.id, tenant_id=first.id, role='admin', is_active=True
        ))
        db.session.commit()

        with tenant_context(first.id):
            db.session.add(Module(
                name='First module', slug='first-api', version='1.0.0', author='Test'
            ))
            db.session.commit()
        with tenant_context(second.id):
            db.session.add(Module(
                name='Second module', slug='second-api', version='1.0.0', author='Test'
            ))
            db.session.commit()

        with tenant_context(first.id):
            _key, token = create_api_key('First tenant key', user.id)

        response = client.get('/__api/modules', headers={'X-API-Key': token})
        assert response.status_code == 200
        slugs = [m['slug'] for m in response.get_json()]
        assert 'first-api' in slugs
        assert 'second-api' not in slugs

    def test_admin_permissions_follow_the_active_membership(self, client, app_context, clean_db):
        tenant = create_tenant('Role tenant', 'role-tenant')
        user = _user('role-user', role='user')
        db.session.add(user)
        db.session.commit()
        db.session.add(TenantMembership(
            user_id=user.id, tenant_id=tenant.id, role='admin', is_active=True
        ))
        db.session.commit()

        with client.session_transaction() as sess:
            sess['_user_id'] = str(user.id)
            sess['tenant_id'] = str(tenant.id)
        assert client.get('/__admin/modules/').status_code == 200
        # Tenant management remains a platform-level capability.
        assert client.get('/__admin/tenants/').status_code == 403

        db.session.query(TenantMembership).filter_by(
            user_id=user.id, tenant_id=tenant.id
        ).one().role = 'user'
        db.session.commit()
        assert client.get('/__admin/modules/').status_code == 403

    def test_admin_data_browser_cannot_cross_tenants(self, client, app_context, clean_db):
        first = create_tenant('Data first', 'data-first')
        second = create_tenant('Data second', 'data-second')
        user = _user('data-browser')
        db.session.add(user)
        db.session.commit()
        db.session.add(TenantMembership(
            user_id=user.id, tenant_id=first.id, role='admin', is_active=True
        ))
        with tenant_context(first.id):
            first_module = Module(
                name='Alpha only', slug='alpha-only', version='1.0.0', author='Test'
            )
            db.session.add(first_module)
            db.session.commit()
        with tenant_context(second.id):
            second_module = Module(
                name='Beta only', slug='beta-only', version='1.0.0', author='Test'
            )
            db.session.add(second_module)
            db.session.commit()
            second_module_id = second_module.id

        with client.session_transaction() as sess:
            sess['_user_id'] = str(user.id)
            sess['tenant_id'] = str(first.id)
        assert client.get('/__admin/data/').status_code == 200
        response = client.get('/__admin/data/modules/')
        assert response.status_code == 200
        body = response.get_data(as_text=True)
        assert 'Alpha only' in body
        assert 'Beta only' not in body
        assert client.get(f'/__admin/data/modules/{second_module_id}/edit').status_code == 404


class TestRawSqlAndWebhookBoundaries:
    def test_raw_sql_is_scoped_to_the_active_tenant(self, app_context, clean_db):
        first = create_tenant('SQL first', 'sql-first')
        second = create_tenant('SQL second', 'sql-second')
        with tenant_context(first.id):
            db.session.add(Module(
                name='Alpha SQL', slug='alpha-sql', version='1.0.0', author='Test'
            ))
            db.session.commit()
        with tenant_context(second.id):
            db.session.add(Module(
                name='Beta SQL', slug='beta-sql', version='1.0.0', author='Test'
            ))
            db.session.commit()

        with tenant_context(first.id):
            _columns, rows = execute_tenant_sql('SELECT name FROM modules')
            names = [row[0] for row in rows]
            assert 'Alpha SQL' in names
            assert 'Beta SQL' not in names
            with pytest.raises(ValueError):
                execute_tenant_sql('SELECT * FROM main.modules')

        with tenant_context(second.id):
            _columns, rows = execute_tenant_sql('SELECT name FROM modules')
            names = [row[0] for row in rows]
            assert 'Beta SQL' in names
            assert 'Alpha SQL' not in names

    def test_webhook_slugs_resolve_to_one_authorized_tenant(
            self, client, app_context, clean_db):
        first = create_tenant('Hook first', 'hook-first')
        second = create_tenant('Hook second', 'hook-second')
        with tenant_context(first.id):
            module_id = db.session.query(Module).filter_by(
                slug='system-automation'
            ).one().id
            db.session.add(Trigger(
                module_id=module_id, name='first hook', event_type='webhook',
                target_table='shared-hook', auth_token='first-token', enabled=True,
            ))
            db.session.commit()
        with tenant_context(second.id):
            module_id = db.session.query(Module).filter_by(
                slug='system-automation'
            ).one().id
            db.session.add(Trigger(
                module_id=module_id, name='second hook', event_type='webhook',
                target_table='shared-hook', auth_token='second-token', enabled=True,
            ))
            db.session.commit()

        accepted, configured, unconfigured = webhook_target_tenants(
            'shared-hook', provided_token='first-token'
        )
        assert accepted == [first.id]
        assert configured == [first.id, second.id]
        assert unconfigured == []

        assert client.post(
            '/__api/webhook/shared-hook?token=first-token', json={'ok': True}
        ).status_code == 200
        assert client.post(
            '/__api/webhook/shared-hook?token=second-token', json={'ok': True}
        ).status_code == 200
        assert client.post(
            '/__api/webhook/shared-hook?token=wrong-token', json={'ok': True}
        ).status_code == 401
