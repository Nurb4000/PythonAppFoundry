"""F10: general per-user/IP request limits on the privileged HTTP surfaces."""
from app import db
from app.models import AuditLog, RateLimitAttempt


def _keys(app):
    with app.app_context():
        return [row.key for row in RateLimitAttempt.query.all()]


def _audit_actions(app):
    with app.app_context():
        return [row.action for row in AuditLog.query.all()]


class TestGeneralApiLimits:
    def test_api_requests_are_limited_per_user(self, app, logged_in_client, monkeypatch):
        monkeypatch.setitem(app.config, 'API_RATE_LIMIT_PER_MINUTE', 2)
        monkeypatch.setitem(app.config, 'API_RATE_LIMIT_PER_HOUR', 0)

        assert logged_in_client.get('/__api/openapi.json').status_code == 200
        assert logged_in_client.get('/__api/openapi.json').status_code == 200
        resp = logged_in_client.get('/__api/openapi.json')

        assert resp.status_code == 429
        assert int(resp.headers['Retry-After']) >= 1
        assert resp.get_json()['retry_after'] >= 1
        assert any(key.startswith('general:api:user:') for key in _keys(app))

    def test_identity_separates_sessions_from_ips(self, app, client, clean_db, monkeypatch):
        from app.models import User

        with app.app_context():
            user = User(
                username='f10-separate-user', password_hash='unused',
                role='admin', is_active=True, is_approved=True,
            )
            db.session.add(user)
            db.session.commit()
            user_id = user.id

        with client.session_transaction() as sess:
            sess['_user_id'] = str(user_id)
            sess['_fresh'] = 'true'

        monkeypatch.setitem(app.config, 'API_RATE_LIMIT_PER_MINUTE', 1)
        monkeypatch.setitem(app.config, 'API_RATE_LIMIT_PER_HOUR', 0)

        assert client.get('/__api/openapi.json').status_code == 200
        anonymous = app.test_client()
        # Unauthenticated -> 401, not 429: a different principal has its own budget.
        assert anonymous.get(
            '/__api/openapi.json', environ_base={'REMOTE_ADDR': '203.0.113.7'}
        ).status_code == 401

        keys = _keys(app)
        assert any(key.startswith(f'general:api:user:{user_id}') for key in keys)
        assert any(key.startswith('general:api:ip:203.0.113.7') for key in keys)

    def test_rate_limit_exceeded_is_audited(self, app, logged_in_client, monkeypatch):
        monkeypatch.setitem(app.config, 'API_RATE_LIMIT_PER_MINUTE', 1)
        monkeypatch.setitem(app.config, 'API_RATE_LIMIT_PER_HOUR', 0)

        assert logged_in_client.get('/__api/openapi.json').status_code == 200
        assert logged_in_client.get('/__api/openapi.json').status_code == 429
        assert 'rate_limit_exceeded' in _audit_actions(app)

    def test_webhooks_use_only_their_own_limiter(self, app, client, monkeypatch):
        monkeypatch.setitem(app.config, 'API_RATE_LIMIT_PER_MINUTE', 1)
        monkeypatch.setitem(app.config, 'API_RATE_LIMIT_PER_HOUR', 0)
        monkeypatch.setitem(app.config, 'WEBHOOK_ALLOW_UNAUTHENTICATED', True)

        assert client.post('/__api/webhook/f10-hook', json={}).status_code == 200
        assert client.post('/__api/webhook/f10-hook', json={}).status_code == 200
        assert not any(key.startswith('general:api:') for key in _keys(app))


class TestGeneralAdminLimits:
    def test_admin_requests_are_limited_per_user(self, app, logged_in_client, monkeypatch):
        monkeypatch.setitem(app.config, 'ADMIN_RATE_LIMIT_PER_MINUTE', 2)
        monkeypatch.setitem(app.config, 'ADMIN_RATE_LIMIT_PER_HOUR', 0)

        assert logged_in_client.get('/__admin/settings/').status_code == 200
        assert logged_in_client.get('/__admin/settings/').status_code == 200
        resp = logged_in_client.get('/__admin/settings/')

        assert resp.status_code == 429
        assert int(resp.headers['Retry-After']) >= 1
        assert any(key.startswith('general:admin:user:') for key in _keys(app))

    def test_limits_can_be_disabled(self, app, logged_in_client, monkeypatch):
        monkeypatch.setitem(app.config, 'GENERAL_RATE_LIMIT_ENABLED', False)
        monkeypatch.setitem(app.config, 'API_RATE_LIMIT_PER_MINUTE', 1)
        monkeypatch.setitem(app.config, 'API_RATE_LIMIT_PER_HOUR', 0)

        for _ in range(3):
            assert logged_in_client.get('/__api/openapi.json').status_code == 200
        assert not any(key.startswith('general:') for key in _keys(app))

    def test_zero_windows_are_unlimited(self, app, logged_in_client, monkeypatch):
        monkeypatch.setitem(app.config, 'API_RATE_LIMIT_PER_MINUTE', 0)
        monkeypatch.setitem(app.config, 'API_RATE_LIMIT_PER_HOUR', 0)

        for _ in range(3):
            assert logged_in_client.get('/__api/openapi.json').status_code == 200
        assert not any(key.startswith('general:') for key in _keys(app))


class TestRateLimitConfig:
    def test_defaults_are_declared(self, app):
        for key in (
            'GENERAL_RATE_LIMIT_ENABLED',
            'API_RATE_LIMIT_PER_MINUTE',
            'API_RATE_LIMIT_PER_HOUR',
            'ADMIN_RATE_LIMIT_PER_MINUTE',
            'ADMIN_RATE_LIMIT_PER_HOUR',
        ):
            assert key in app.config

    def test_rollback_leaves_no_partial_attempt(self, app, logged_in_client, monkeypatch):
        monkeypatch.setitem(app.config, 'API_RATE_LIMIT_PER_MINUTE', 1)
        monkeypatch.setitem(app.config, 'API_RATE_LIMIT_PER_HOUR', 0)
        assert logged_in_client.get('/__api/openapi.json').status_code == 200
        with app.app_context():
            before = RateLimitAttempt.query.count()
        assert logged_in_client.get('/__api/openapi.json').status_code == 429
        with app.app_context():
            db.session.rollback()
            after = RateLimitAttempt.query.count()
        assert after == before
