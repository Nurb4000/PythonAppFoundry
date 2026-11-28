"""Regression tests for the Phase 0 hardening fixes."""
import pytest

from app import db


class TestDoubleRenderSsti:
    """Admin content must never be compiled twice as a Jinja template."""

    def test_render_admin_rejects_raw_template_source(self, app_context):
        from app.services.admin_utils import render_admin

        with pytest.raises(ValueError, match='template filename'):
            render_admin('Unsafe', '<p>{{ 7*7 }}</p>')

    def test_query_results_stay_literal(self, logged_in_client, sample_module):
        from app.models import QueryReport

        q = QueryReport(
            module_id=sample_module.id,
            name='ssti-regression',
            sql="SELECT '{{ 7*7 }}' AS value",
        )
        db.session.add(q)
        db.session.commit()

        resp = logged_in_client.get(f'/__admin/queries/{q.id}/run')
        assert resp.status_code == 200
        body = resp.get_data(as_text=True)
        assert '{{ 7*7 }}' in body, 'query result value should be rendered literally'
        assert '>49<' not in body, 'query result must not be evaluated as a template'

    def test_audit_page_is_not_double_wrapped(self, logged_in_client):
        body = logged_in_client.get('/__admin/audit').get_data(as_text=True)
        assert body.count('<body') == 1, 'admin/base.html must be rendered exactly once'


class TestApiEndpointsRestored:
    """C1: the API query-run and OpenAPI endpoints must not raise NameError."""

    def test_api_run_query_returns_rows(self, logged_in_client, sample_module):
        from app.models import QueryReport

        q = QueryReport(module_id=sample_module.id, name='api-query', sql='SELECT 1 AS value')
        db.session.add(q)
        db.session.commit()

        resp = logged_in_client.post(f'/__api/queries/{q.id}/run', data={})
        assert resp.status_code == 200
        assert resp.get_json()['rows'] == [[1]]

    def test_api_run_query_rejects_writes(self, logged_in_client, sample_module):
        from app.models import QueryReport

        q = QueryReport(module_id=sample_module.id, name='api-query-write', sql='SELECT 1')
        db.session.add(q)
        db.session.commit()

        resp = logged_in_client.post(
            f'/__api/queries/{q.id}/run', data={'sql': 'DROP TABLE users'}
        )
        assert resp.status_code == 400
        assert 'error' in resp.get_json()

    def test_openapi_json_endpoint(self, logged_in_client):
        resp = logged_in_client.get('/__api/openapi.json')
        assert resp.status_code == 200
        spec = resp.get_json()
        assert spec['openapi'].startswith('3.')
        assert 'paths' in spec

    def test_metrics_dead_letter_count_uses_status(self, client, app_context):
        from unittest.mock import patch
        from app.models import DeadLetterEntry

        db.session.add(DeadLetterEntry(
            trigger_name='phase0-test', event_type='webhook',
            error_message='boom', status='failed',
        ))
        db.session.commit()

        with patch('app.services.metrics.set_dead_letter_count') as set_count:
            resp = client.get('/__api/metrics')

        assert resp.status_code == 200
        set_count.assert_called_once()
        assert set_count.call_args.args[0] >= 1


class TestConfigIsPerApp:
    """T1: environment config must be read at app creation, not import."""

    def test_config_reads_env_on_each_instantiation(self, monkeypatch):
        from app.config import Config

        monkeypatch.setenv('SECRET_KEY', 'a-strong-test-secret-key-12345')
        monkeypatch.setenv('DATABASE_URL', 'sqlite:////tmp/phase0-first.db')
        first = Config()
        monkeypatch.setenv('DATABASE_URL', 'sqlite:////tmp/phase0-second.db')
        second = Config()

        assert first.SQLALCHEMY_DATABASE_URI == 'sqlite:////tmp/phase0-first.db'
        assert second.SQLALCHEMY_DATABASE_URI == 'sqlite:////tmp/phase0-second.db'

    def test_test_app_is_bound_to_its_temp_database(self, app):
        assert app.config['SQLALCHEMY_DATABASE_URI'].startswith('sqlite:///')
        assert 'test.db' in app.config['SQLALCHEMY_DATABASE_URI']


class TestSecureDefaults:
    """S3: weak secrets fail closed; production cookies are secure."""

    def test_weak_secret_rejected_without_debug(self, monkeypatch):
        from app.config import Config

        monkeypatch.delenv('APP_DEBUG', raising=False)
        monkeypatch.setenv('SECRET_KEY', 'change-this-in-production')
        with pytest.raises(RuntimeError, match='SECRET_KEY'):
            Config()

    def test_missing_secret_rejected_without_debug(self, monkeypatch):
        from app.config import Config

        monkeypatch.delenv('APP_DEBUG', raising=False)
        monkeypatch.delenv('SECRET_KEY', raising=False)
        with pytest.raises(RuntimeError, match='SECRET_KEY'):
            Config()

    def test_debug_permits_placeholder_for_local_dev_only(self, monkeypatch):
        from app.config import Config

        monkeypatch.setenv('APP_DEBUG', 'true')
        monkeypatch.setenv('SECRET_KEY', 'change-this-in-production')
        assert Config().SECRET_KEY == 'change-this-in-production'

    def test_secure_cookie_defaults_on_in_production(self, monkeypatch):
        from app.config import Config

        monkeypatch.delenv('APP_DEBUG', raising=False)
        monkeypatch.delenv('SESSION_COOKIE_SECURE', raising=False)
        monkeypatch.setenv('SECRET_KEY', 'a-strong-test-secret-key-12345')
        assert Config().SESSION_COOKIE_SECURE is True


class TestAdminBarEscaping:
    """S4: a malicious username must never become executable HTML."""

    @pytest.mark.parametrize('role', ['admin', 'developer'])
    def test_username_is_escaped(self, client, app_context, clean_db, role):
        import bcrypt
        from app.models import User

        payload = '<img src=x onerror="alert(1)">'
        user = User(
            username=payload,
            password_hash=bcrypt.hashpw(b'pw', bcrypt.gensalt()).decode(),
            role=role,
            is_active=True,
            is_approved=True,
        )
        db.session.add(user)
        db.session.commit()

        with client.session_transaction() as sess:
            sess['_user_id'] = str(user.id)
            sess['_fresh'] = 'true'

        body = client.get('/__admin/modules').get_data(as_text=True)
        assert payload not in body
        assert '&lt;img src=x onerror=' in body
