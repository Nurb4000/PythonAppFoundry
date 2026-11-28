"""F5: audit policy covers auth, API keys, denials, API operations, and webhooks."""
import secrets


def _audit_rows(app):
    from app.models import AuditLog

    with app.app_context():
        return [
            (row.action, row.entity_type, row.details)
            for row in AuditLog.query.order_by(AuditLog.id.asc()).all()
        ]


def _csrf_token(client):
    with client.session_transaction() as sess:
        token = sess.get('csrf_token')
        if not token:
            token = secrets.token_hex(32)
            sess['csrf_token'] = token
    return token


def _actions(app):
    return [row[0] for row in _audit_rows(app)]


class TestAuditHelpers:
    def test_redact_mapping_masks_credential_keys(self):
        from app.services.audit import redact_mapping

        result = redact_mapping({
            'smtp_password': 'hunter2',
            'llm_api_key': 'sk-secret',
            'site_name': 'Example',
        })
        assert result['smtp_password'] == '***'
        assert result['llm_api_key'] == '***'
        assert result['site_name'] == 'Example'

    def test_request_context_redacts_query_secrets(self, app):
        from app.services.audit import request_context

        with app.test_request_context('/__api/openapi.json?api_key=secret-token&page=2'):
            context = request_context()
        assert 'page=2' in context
        assert 'secret-token' not in context
        assert 'api_key=%2A%2A%2A' in context


class TestAuthAudit:
    def test_login_success_and_failure_are_audited(self, app, client, admin_user):
        token = _csrf_token(client)

        bad = client.post('/__auth/login', data={
            'username': 'test_admin', 'password': 'wrong', 'csrf_token': token,
        })
        assert bad.status_code == 200

        good = client.post('/__auth/login', data={
            'username': 'test_admin', 'password': 'admin123', 'csrf_token': token,
        })
        assert good.status_code == 302

        actions = _actions(app)
        assert 'login_failure' in actions
        assert 'login_success' in actions

    def test_logout_is_audited(self, app, logged_in_client):
        resp = logged_in_client.get('/__auth/logout')
        assert resp.status_code == 302
        assert 'logout' in _actions(app)


class TestApiAudit:
    def test_api_key_use_and_export_are_audited(
            self, app, client, admin_user, sample_module, app_context):
        from app.services.api_key import create_api_key

        _, token = create_api_key(
            name='Audit key', user_id=admin_user.id, module_id=sample_module.id,
        )
        resp = client.get(
            f'/__api/modules/{sample_module.slug}/export',
            headers={'X-API-Key': token},
        )
        assert resp.status_code == 200

        actions = _actions(app)
        assert 'api_key_used' in actions
        assert 'export' in actions

    def test_api_scope_denial_is_audited(
            self, app, client, sample_module, app_context):
        from app.models import User
        from app.services.api_key import create_api_key

        dev = User(
            username='audit-dev', password_hash='unused', role='developer',
            is_active=True, is_approved=True,
        )
        from app import db
        db.session.add(dev)
        db.session.commit()
        _, token = create_api_key(name='Dev key', user_id=dev.id)

        resp = client.get(
            f'/__api/modules/{sample_module.slug}/export',
            headers={'X-API-Key': token},
        )
        assert resp.status_code == 403
        assert 'permission_denied' in _actions(app)

    def test_admin_role_denial_is_audited(
            self, app, client, clean_db, app_context):
        from app.models import User

        dev = User(
            username='html-dev', password_hash='unused', role='developer',
            is_active=True, is_approved=True,
        )
        from app import db
        db.session.add(dev)
        db.session.commit()
        with client.session_transaction() as sess:
            sess['_user_id'] = str(dev.id)
            sess['_fresh'] = 'true'

        assert client.get('/__admin/settings/').status_code == 403
        assert 'permission_denied' in _actions(app)


class TestWebhookAndConfigAudit:
    def test_webhook_auth_failure_and_success_are_audited(
            self, app, client, monkeypatch, sample_module, app_context):
        from app import db
        from app.models import Trigger

        trigger = Trigger(
            module_id=sample_module.id, name='audit reject hook',
            event_type='webhook', target_table='audit-hook-reject',
            auth_token='expected-token', enabled=True,
        )
        db.session.add(trigger)
        db.session.commit()

        monkeypatch.setitem(app.config, 'WEBHOOK_ALLOW_UNAUTHENTICATED', False)
        assert client.post('/__api/webhook/audit-hook-reject', json={'x': 1}).status_code == 401

        monkeypatch.setitem(app.config, 'WEBHOOK_ALLOW_UNAUTHENTICATED', True)
        assert client.post('/__api/webhook/audit-hook-ok', json={'x': 1}).status_code == 200

        actions = _actions(app)
        assert 'webhook_rejected' in actions
        assert 'webhook_received' in actions

    def test_settings_diff_redacts_secrets(self, app, logged_in_client):
        from app.models import AuditLog

        token = _csrf_token(logged_in_client)
        resp = logged_in_client.post('/__admin/settings/', data={
            'csrf_token': token,
            'site_name': 'Audited Site',
            'llm_api_key': 'SUPER_SECRET_API_KEY',
        }, follow_redirects=True)
        assert resp.status_code == 200

        with app.app_context():
            entry = AuditLog.query.filter_by(
                action='update', entity_type='settings',
            ).first()
        assert entry is not None
        assert 'llm_api_key' in entry.details
        assert "'***'" in entry.details
        assert 'SUPER_SECRET_API_KEY' not in entry.details
