"""F2: tenant routing labels are explicitly not a data-isolation boundary."""
import pytest
from werkzeug.exceptions import NotFound

from app import db
from app.services.app_state import get_state
from app.services.tenant import (
    Tenant, get_current_tenant, get_tenant_by_path_prefix, set_current_tenant,
    tenant_required, tenant_route_required,
)


def _run_select_tenant(app, path, host):
    with app.test_request_context(path, base_url=f'http://{host}/'):
        for func in app.before_request_funcs.get(None, []):
            if func.__name__ == 'select_tenant':
                func()
        tenant = get_current_tenant()
        return None if tenant is None else tenant.slug


class TestTenantRoutingScope:
    def test_subdomain_and_path_select_only_a_label(self, app):
        state = get_state(app)
        state.tenants['acme'] = Tenant(
            id=2, name='Acme', slug='acme',
            config={'subdomain': 'acme', 'path_prefix': 'acme'},
        )
        try:
            assert _run_select_tenant(app, '/__admin/modules', 'acme.example.test') == 'acme'
            assert _run_select_tenant(app, '/acme/page', 'example.test') == 'acme'
            assert _run_select_tenant(app, '/__api/health', 'example.test') == 'default'
        finally:
            state.tenants.pop('acme', None)

    def test_no_tenant_columns_or_scoped_queries(self, app, sample_module):
        tenant_columns = [
            f'{table.name}.{column.name}'
            for table in db.metadata.tables.values()
            for column in table.columns
            if column.name == 'tenant_id'
        ]
        assert tenant_columns == []

        from app.models import Module
        state = get_state(app)
        state.tenants['acme'] = Tenant(
            id=2, name='Acme', slug='acme', config={'path_prefix': 'acme'},
        )
        state.tenants['globex'] = Tenant(
            id=3, name='Globex', slug='globex', config={'path_prefix': 'globex'},
        )
        try:
            with app.test_request_context('/acme/page'):
                set_current_tenant(get_tenant_by_path_prefix('acme'))
                assert db.session.get(Module, sample_module.id) is not None
            with app.test_request_context('/globex/page'):
                set_current_tenant(get_tenant_by_path_prefix('globex'))
                # Same global row is visible: routing is not isolation.
                assert db.session.get(Module, sample_module.id) is not None
        finally:
            state.tenants.pop('acme', None)
            state.tenants.pop('globex', None)

    def test_route_decorator_checks_context_not_isolation(self, app):
        @tenant_route_required
        def view():
            return 'ok'

        assert tenant_required is tenant_route_required
        with app.test_request_context('/'):
            set_current_tenant(Tenant(1, 'Default', 'default'))
            assert view() == 'ok'
            set_current_tenant(None)
            with pytest.raises(NotFound):
                view()
