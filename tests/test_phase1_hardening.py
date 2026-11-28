"""Regression tests for Phase 1 hardening fixes."""
import json

import pytest

from app import db


class TestIncomingEmailHtml:
    """S11: untrusted email HTML must not execute in the admin origin."""

    def test_html_body_is_sandboxed(self, logged_in_client, app_context):
        from app import db
        from app.models import IncomingEmail

        payload = '<img src=x onerror="window.__paf_xss=1">'
        email = IncomingEmail(
            message_id='<phase1@example.invalid>',
            subject='Phase 1 email',
            from_address='attacker@example.invalid',
            body_html=payload,
        )
        db.session.add(email)
        db.session.commit()

        body = logged_in_client.get(
            f'/__admin/incoming-emails/{email.id}'
        ).get_data(as_text=True)
        assert 'sandbox=""' in body
        assert 'srcdoc=' in body
        # The raw attribute must be HTML-escaped; the payload must not appear
        # as executable markup in the admin page itself.
        assert payload not in body
        assert 'onerror="window.__paf_xss=1"' not in body


class TestScriptOutputEscaping:
    """S9: schema/request data must not become executable markup."""

    def test_render_form_escapes_all_interpolated_values(self, app):
        from app.services.script_runner import _inject_form_helpers

        field_name = 'x" onfocus="alert(1)'
        payload = '<script>alert(1)</script>'

        class Form:
            schema_json = json.dumps([{
                'name': field_name,
                'label': '<img src=x onerror="alert(1)">',
                'type': 'text',
                'placeholder': '"><svg onload=alert(1)>',
                'options': 'a,<script>alert(2)</script>',
            }])

        globals_dict = {}
        with app.test_request_context('/', method='POST', data={field_name: payload}):
            _inject_form_helpers(globals_dict, Form())
            rendered = globals_dict['render_form']()

        assert payload not in rendered
        assert '<img src=x onerror=' not in rendered
        assert '<svg onload=' not in rendered
        assert 'alert(2)' not in rendered
        assert '&lt;script&gt;' in rendered

    def test_render_chart_escapes_script_breakout(self):
        from app.services.script_runner import render_chart

        rendered = render_chart(
            'bar', ['</script><script>alert(1)</script>'], [],
            title='"><script>alert(2)</script>',
            canvas_id='x");alert(3);//',
        )
        assert '</script><script>alert(1)' not in rendered
        assert '\\u003c/script\\u003e' in rendered
        # The quote in canvas_id must stay escaped inside the JS string.
        assert 'getElementById("x");alert(3)' not in rendered
        assert '\\");alert(3);//' in rendered

    def test_form_editor_schema_is_escaped(self, logged_in_client, app_context,
                                           sample_module):
        from app import db
        from app.models import Form

        payload = '</textarea><script>window.__paf_xss=1</script>'
        form = Form(module_id=sample_module.id, name='Phase 1 form',
                    schema_json=payload)
        db.session.add(form)
        db.session.commit()

        body = logged_in_client.get(
            f'/__admin/forms/edit/{form.id}'
        ).get_data(as_text=True)
        assert payload not in body
        assert '&lt;/textarea&gt;' in body


class TestScriptSandboxHardening:
    """S2: reflection-based sandbox escapes are rejected before exec()."""

    def _run_source(self, app_context, sample_script, source, extra_globals=None):
        from app import db
        from app.models import Script
        from app.services.script_runner import execute_script

        script = Script(
            module_id=sample_script.module_id, name='phase1-sandbox-test',
            language='python', source_code=source,
        )
        db.session.add(script)
        db.session.commit()
        return execute_script(
            script, source_type='script', source_name=script.name,
            extra_globals=extra_globals,
        )

    def test_dunder_traversal_is_blocked(self, app_context, sample_script):
        result = self._run_source(
            app_context, sample_script,
            '_result = ().__class__.__base__.__subclasses__()',
        )
        assert 'not permitted' in str(result)

    def test_type_and_eval_are_blocked(self, app_context, sample_script):
        for source in ('_result = type(1)', "_result = eval('1+1')"):
            result = self._run_source(app_context, sample_script, source)
            assert 'not permitted' in str(result)

    def test_builtins_import_is_blocked(self, app_context, sample_script):
        result = self._run_source(
            app_context, sample_script,
            "_result = __import__('builtins').open('/etc/passwd').read()",
        )
        assert 'not permitted' in str(result) or 'blocked' in str(result)

    def test_extra_globals_cannot_replace_builtins(self, app_context, sample_script):
        result = self._run_source(
            app_context, sample_script, "_result = eval('1+1')",
            extra_globals={'__builtins__': {'eval': eval}},
        )
        assert 'not permitted' in str(result)

    def test_normal_script_still_runs(self, app_context, sample_script):
        result = self._run_source(
            app_context, sample_script, '_result = 6 * 7',
        )
        assert '42' in str(result)


class TestScriptApiSsrf:
    """S8: script call_api() must not reach internal services."""

    @staticmethod
    def _fake_dns(monkeypatch):
        import socket

        def getaddrinfo(host, port, *args, **kwargs):
            addresses = {
                'public.example.com': '93.184.216.34',
                '127.0.0.1': '127.0.0.1',
                'localhost': '127.0.0.1',
                'metadata.google.internal': '169.254.169.254',
            }
            address = addresses.get(host, '8.8.8.8')
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (address, port))]

        monkeypatch.setattr(socket, 'getaddrinfo', getaddrinfo)

    def test_private_and_metadata_addresses_blocked(self, app, app_context, monkeypatch):
        from app.services.script_runner import _validate_api_url

        self._fake_dns(monkeypatch)
        for url in ('http://127.0.0.1/latest/meta-data',
                    'http://localhost/admin',
                    'http://metadata.google.internal/computeMetadata/v1/'):
            with pytest.raises(ValueError, match='internal address'):
                _validate_api_url(url)

    def test_scheme_and_credentials_blocked(self, app_context):
        from app.services.script_runner import _validate_api_url

        for url in ('file:///etc/passwd', 'ftp://example.com/x',
                    'https://user:pass@public.example.com/'):
            with pytest.raises(ValueError):
                _validate_api_url(url)

    def test_host_allowlist(self, app, app_context, monkeypatch):
        from app.services.script_runner import _validate_api_url

        self._fake_dns(monkeypatch)
        app.config['API_ALLOWED_HOSTS'] = 'public.example.com'
        _validate_api_url('https://public.example.com/data')
        with pytest.raises(ValueError, match='API_ALLOWED_HOSTS'):
            _validate_api_url('https://evil.example.com/data')
        app.config['API_ALLOWED_HOSTS'] = ''

    def test_redirect_target_is_validated(self, app, app_context, monkeypatch):
        from urllib.request import Request
        from app.services.script_runner import _ValidatingRedirectHandler

        self._fake_dns(monkeypatch)
        handler = _ValidatingRedirectHandler()
        request = Request('https://public.example.com/')
        with pytest.raises(ValueError, match='internal address'):
            handler.redirect_request(
                request, None, 302, 'Found', {}, 'http://127.0.0.1/admin'
            )

    def test_insecure_ssl_requires_opt_in(self, app, app_context, monkeypatch):
        from app.services.script_runner import _call_api

        self._fake_dns(monkeypatch)
        app.config['API_ALLOW_INSECURE_SSL'] = False
        with pytest.raises(ValueError, match='SSL verification'):
            _call_api(url='https://public.example.com/', verify_ssl=False)


class TestAsyncExecutionStatus:
    """C7/C8: failures and timeouts are reported, live pools are not cancelled."""

    def _run(self, app, app_context, sample_script, fake_execute, timeout=None):
        from app import db
        from app.models import ScriptExecution
        from app.services import async_executor

        execution = ScriptExecution(
            source_type='script', source_name='phase1', script_name='phase1',
            module_id=sample_script.module_id, status='queued',
        )
        db.session.add(execution)
        db.session.commit()
        exec_id = execution.id

        monkeypatch_target = async_executor.execute_script
        original_execute = monkeypatch_target
        async_executor.execute_script = fake_execute
        original_timeout = async_executor._get_script_timeout_seconds
        if timeout is not None:
            async_executor._get_script_timeout_seconds = lambda: timeout
        try:
            async_executor._run_script(app, exec_id, sample_script, {})
        finally:
            async_executor.execute_script = original_execute
            async_executor._get_script_timeout_seconds = original_timeout
        db.session.expire_all()
        return db.session.get(ScriptExecution, exec_id)

    def test_error_tuple_is_recorded_as_error(self, app, app_context, sample_script):
        row = self._run(
            app, app_context, sample_script,
            lambda script, extra_globals=None: ('<pre>boom</pre>', 500),
        )
        assert row.status == 'error'
        assert 'boom' in row.error_message
        assert not row.result_summary

    def test_success_tuple_is_recorded_as_success(self, app, app_context, sample_script):
        row = self._run(
            app, app_context, sample_script,
            lambda script, extra_globals=None: ('done', 200),
        )
        assert row.status == 'success'
        assert row.result_summary == 'done'

    def test_watchdog_marks_hung_execution_as_error(self, app, app_context,
                                                    sample_script):
        import time

        def slow_script(script, extra_globals=None):
            time.sleep(0.15)
            return 'late result'

        row = self._run(
            app, app_context, sample_script, slow_script, timeout=0.05,
        )
        assert row.status == 'error'
        assert 'timed out' in row.error_message

    def test_pool_is_not_recreated_when_worker_count_changes(self, app, app_context):
        from app.models import Setting
        from app.services.app_state import get_state

        Setting.set('async_workers', '99')
        state = get_state(app)
        first = state.get_or_create_pool()
        second = state.get_or_create_pool(desired_workers=8)
        assert first is second  # same live pool; no cancellation
        Setting.set('async_workers', '4')

    def test_trigger_failure_goes_to_dead_letter(self, app, app_context, sample_script):
        from app import db
        from app.models import DeadLetterEntry, Trigger
        from app.services import triggers

        trigger = Trigger(
            name='phase1-failing-trigger', module_id=sample_script.module_id,
            script_id=sample_script.id, event_type='insert',
            target_table='items', enabled=True,
        )
        db.session.add(trigger)
        db.session.commit()
        original = triggers.execute_script
        triggers.execute_script = lambda *a, **kw: ('<pre>boom</pre>', 500)
        try:
            with pytest.raises(RuntimeError, match='boom'):
                triggers._check_script_result(
                    triggers.execute_script(trigger.script)
                )
            triggers.fire_triggers('insert', 'items')
        finally:
            triggers.execute_script = original
        entry = DeadLetterEntry.query.filter_by(trigger_name=trigger.name).first()
        assert entry is not None
        assert 'boom' in entry.error_message


class TestSchedulerLifecycle:
    """C5/C6: system jobs survive refreshes; health checks see the live scheduler."""

    def test_system_jobs_survive_refresh(self, app, app_context):
        from app.services.scheduler import get_scheduler, refresh_tasks

        sched = get_scheduler()
        if sched is None:
            pytest.skip('APScheduler is not installed')
        job_ids = {job.id for job in sched.get_jobs()}
        assert '_query_report_check' in job_ids
        assert '_incoming_mail_check' in job_ids

        refresh_tasks()

        job_ids = {job.id for job in sched.get_jobs()}
        assert '_query_report_check' in job_ids
        assert '_incoming_mail_check' in job_ids

    def test_healthz_reports_live_scheduler(self, app, app_context, client):
        from app.services.scheduler import get_scheduler

        sched = get_scheduler()
        if sched is None:
            pytest.skip('APScheduler is not installed')
        resp = client.get('/healthz')
        assert resp.status_code == 200
        component = resp.get_json()['components']['scheduler']
        assert component['status'] == 'ok'
        assert component['jobs'] == len(sched.get_jobs())

    def test_healthz_treats_scheduler_follower_as_healthy(
        self, app, app_context, client, clean_db, monkeypatch
    ):
        from app.services.app_state import get_state

        state = get_state(app)
        monkeypatch.setattr(state, '_scheduler_monitor', object(), raising=False)
        monkeypatch.setattr('app.services.scheduler.get_scheduler', lambda: None)

        resp = client.get('/healthz')
        body = resp.get_json()
        assert resp.status_code == 200
        assert body['status'] == 'ok'
        assert body['components']['scheduler'] == {
            'status': 'ok',
            'role': 'follower',
            'message': 'scheduler owned by another worker',
        }


class TestSchedulerLeaderElection:
    """C3: only one Gunicorn worker owns the scheduler."""

    def test_process_lock_is_exclusive(self, tmp_path):
        from app.services.process_lock import try_lock, release_lock

        path = str(tmp_path / 'scheduler.lock')
        first = try_lock(path)
        assert first is not None
        assert try_lock(path) is None
        release_lock(first)
        second = try_lock(path)
        assert second is not None
        release_lock(second)

    def test_only_leader_starts_scheduler(self, tmp_path, monkeypatch):
        from types import SimpleNamespace
        from app.services import scheduler as sched_module
        from app.services.app_state import AppState
        from app.services.process_lock import release_lock

        app = SimpleNamespace(instance_path=str(tmp_path))
        started = []
        monkeypatch.setattr(
            sched_module, '_start_scheduler',
            lambda a, state: started.append(state),
        )
        leader = AppState()
        follower = AppState()
        assert sched_module._try_become_scheduler(app, leader, monitor=False) is True
        assert sched_module._try_become_scheduler(app, follower, monitor=False) is False
        assert started == [leader]

        release_lock(leader.scheduler_lock)
        leader.scheduler_lock = None
        assert sched_module._try_become_scheduler(app, follower, monitor=False) is True
        assert started == [leader, follower]
        release_lock(follower.scheduler_lock)

    def test_gunicorn_does_not_preload_app(self):
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        namespace = {}
        exec((root / 'gunicorn.conf.py').read_text(), namespace)
        assert namespace['preload_app'] is False


class TestAtomicRateLimits:
    """C9: count-and-insert must be one atomic database operation."""

    def test_concurrent_requests_cannot_share_one_slot(self, app):
        import threading
        import time
        import uuid
        from concurrent.futures import ThreadPoolExecutor

        from app import db
        from app.services.rate_limiter import atomic_check_and_record

        key = f'c9-atomic-{uuid.uuid4().hex}'

        def worker():
            with app.app_context():
                barrier.wait()
                for _ in range(10):
                    try:
                        return atomic_check_and_record(key, [(300, 1)])[0]
                    except Exception:
                        # SQLite can return SQLITE_BUSY under a write race;
                        # retrying is safe because a failed INSERT adds no row.
                        time.sleep(0.01)
                raise AssertionError('rate limiter never succeeded')

        barrier = threading.Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [future.result() for future in [pool.submit(worker) for _ in range(2)]]

        assert sorted(results) == [False, True]
        with app.app_context():
            from app.models import RateLimitAttempt
            assert db.session.query(RateLimitAttempt).filter_by(key=key).count() == 1


class TestApiKeyEnforcement:
    """C10: /__api must accept API keys and attribute requests in API logs."""

    def test_api_key_header_grants_access_and_is_logged(self, client, admin_user,
                                                        app_context):
        from app import db
        from app.models import ApiLog
        from app.services.api_key import create_api_key

        key, token = create_api_key('Phase 1 key', admin_user.id)
        response = client.get('/__api/modules', headers={'X-API-Key': token})
        assert response.status_code == 200

        log = db.session.query(ApiLog).filter_by(path='/__api/modules').first()
        assert log is not None
        assert log.api_key_id == key.id

    def test_missing_or_invalid_api_key_is_rejected(self, client):
        assert client.get('/__api/modules').status_code == 401
        assert client.get(
            '/__api/modules', headers={'X-API-Key': 'paf_sk_bad_token'}
        ).status_code == 401

    def test_execution_status_requires_authentication(self, client):
        assert client.get('/__api/execution/1').status_code == 401


class TestWebhookAuthentication:
    """S7: configured webhooks must present a token or valid HMAC signature."""

    @staticmethod
    def _create_trigger(app_context, slug, auth_token='', hmac_secret=''):
        from app import db
        from app.models import Module, Script, Trigger

        module = Module(name='Webhook module', slug=f'wh-{slug}', version='1.0.0',
                        author='Test')
        db.session.add(module)
        db.session.commit()
        script = Script(module_id=module.id, name='handler', language='python',
                        source_code='_result = "fired"')
        db.session.add(script)
        db.session.commit()
        trigger = Trigger(module_id=module.id, name=f'trigger-{slug}',
                          event_type='webhook', target_table=slug,
                          script_id=script.id, auth_token=auth_token,
                          hmac_secret=hmac_secret)
        db.session.add(trigger)
        db.session.commit()
        return trigger

    def test_unauthenticated_webhook_is_rejected(self, client, clean_db, app_context):
        self._create_trigger(app_context, 'auth-token-hook', auth_token='s3cret')
        response = client.post('/__api/webhook/auth-token-hook', json={'x': 1})
        assert response.status_code == 401

    def test_valid_token_and_hmac_are_accepted(self, client, clean_db, app_context):
        import json as _json
        from app.services.triggers import compute_webhook_signature

        self._create_trigger(app_context, 'token-hook', auth_token='s3cret')
        self._create_trigger(app_context, 'hmac-hook', hmac_secret='a' * 64)

        assert client.post(
            '/__api/webhook/token-hook?token=s3cret', json={'x': 1}
        ).status_code == 200

        body = _json.dumps({'x': 1}).encode('utf-8')
        signature = compute_webhook_signature(body, 'a' * 64)
        assert client.post(
            '/__api/webhook/hmac-hook', data=body, content_type='application/json',
            headers={'X-Webhook-Signature': f'sha256={signature}'},
        ).status_code == 200

    def test_legacy_opt_in_allows_unauthenticated_webhook(self, client, clean_db,
                                                          app, app_context,
                                                          monkeypatch):
        self._create_trigger(app_context, 'legacy-hook', auth_token='s3cret')
        monkeypatch.setitem(app.config, 'WEBHOOK_ALLOW_UNAUTHENTICATED', True)
        assert client.post('/__api/webhook/legacy-hook', json={}).status_code == 200


class TestAsyncConcurrencyCap:
    """S7: async executions share one DB-backed concurrency cap."""

    def test_second_submission_is_rejected_at_cap(self, app, app_context,
                                                  sample_module, monkeypatch):
        from types import SimpleNamespace

        from app import db
        from app.models import Script, ScriptExecution
        from app.services import async_executor

        script = Script(module_id=sample_module.id, name='cap-test',
                        language='python', source_code='_result = 1')
        db.session.add(script)
        db.session.commit()
        db.session.query(ScriptExecution).delete()
        db.session.commit()

        monkeypatch.setitem(app.config, 'ASYNC_MAX_CONCURRENT_EXECUTIONS', 1)
        monkeypatch.setattr(
            async_executor, '_get_pool',
            lambda: SimpleNamespace(submit=lambda *args, **kwargs: None),
        )

        with app.test_request_context('/'):
            first = async_executor.submit_script(script, 'test')
            with pytest.raises(async_executor.AsyncCapacityExceeded):
                async_executor.submit_script(script, 'test')

        assert first is not None
        assert db.session.query(ScriptExecution).count() == 1


class TestCsrfAndStateChanges:
    """S12/S13/S14/S17/S18: no cookie-authenticated state change without CSRF."""

    TOKEN = 'phase1-csrf-token'

    @classmethod
    def _allow(cls, client):
        with client.session_transaction() as sess:
            sess['csrf_token'] = cls.TOKEN
        return {'csrf_token': cls.TOKEN}

    def test_chat_post_requires_csrf(self, logged_in_client, app_context,
                                     admin_user, monkeypatch):
        from app.models import ChatSession
        from app.routes import chat as chat_routes

        monkeypatch.setattr(
            chat_routes, 'chat_completion',
            lambda history: {'reply': 'ok', 'xml': None},
        )
        chat_session = ChatSession(user_id=admin_user.id, title='csrf-test')
        db.session.add(chat_session)
        db.session.commit()

        resp = logged_in_client.post(
            f'/__admin/chat/{chat_session.id}/send', data={'message': 'hello'}
        )
        assert resp.status_code == 403

        data = self._allow(logged_in_client)
        data['message'] = 'hello'
        resp = logged_in_client.post(
            f'/__admin/chat/{chat_session.id}/send', data=data
        )
        assert resp.status_code in (200, 302)

    def test_chat_new_session_is_post_only(self, logged_in_client, app_context):
        from app.models import ChatSession

        # GET no longer reaches the state-changing view (the dynamic catch-all
        # returns 404 rather than 405).
        before = db.session.query(ChatSession).count()
        assert logged_in_client.get('/__admin/chat/new').status_code in (404, 405)
        assert db.session.query(ChatSession).count() == before

        data = self._allow(logged_in_client)
        resp = logged_in_client.post('/__admin/chat/new', data=data)
        assert resp.status_code == 302

    def test_refine_requires_developer_and_post(self, app, client):
        import bcrypt
        from app.models import Module, User

        # No outer app_context fixture here: each request must get its own
        # app context so Flask-Login never reuses a cached principal (S18).
        with app.app_context():
            module = Module(name='Refine module', slug='phase1-refine-module',
                            version='1.0.0', author='Test')
            db.session.add(module)
            db.session.commit()
            admin = User(
                username='phase1-refine-admin',
                password_hash=bcrypt.hashpw(b'pw', bcrypt.gensalt()).decode(),
                role='admin', is_active=True, is_approved=True,
            )
            viewer = User(
                username='phase1-refine-viewer',
                password_hash=bcrypt.hashpw(b'pw', bcrypt.gensalt()).decode(),
                role='viewer', is_active=True, is_approved=True,
            )
            db.session.add_all([admin, viewer])
            db.session.commit()
            module_id, admin_id, viewer_id = module.id, admin.id, viewer.id

        url = f'/__admin/chat/refine/{module_id}'
        with client.session_transaction() as sess:
            sess['_user_id'] = str(admin_id)
            sess['csrf_token'] = self.TOKEN
        assert client.get(url).status_code in (404, 405)
        assert client.post(url, data={}).status_code == 403

        with client.session_transaction() as sess:
            sess['_user_id'] = str(viewer_id)
            sess['csrf_token'] = self.TOKEN
        assert client.post(url, data={'csrf_token': self.TOKEN}).status_code == 403

        with client.session_transaction() as sess:
            sess['_user_id'] = str(admin_id)
            sess['csrf_token'] = self.TOKEN
        assert client.post(url, data={'csrf_token': self.TOKEN}).status_code == 302

    def test_module_delete_get_only_confirms(self, logged_in_client, app_context,
                                             sample_module):
        from app.models import Module

        url = f'/__admin/modules/delete/{sample_module.id}'
        resp = logged_in_client.get(url)
        assert resp.status_code == 200
        assert 'Delete Module' in resp.get_data(as_text=True)
        assert db.session.get(Module, sample_module.id) is not None

        assert logged_in_client.post(url, data={}).status_code == 403
        resp = logged_in_client.post(url, data=self._allow(logged_in_client))
        assert resp.status_code == 302
        assert db.session.get(Module, sample_module.id) is None

    def test_api_log_clear_get_only_confirms(self, logged_in_client, app_context):
        from app.models import ApiLog

        db.session.query(ApiLog).delete()
        db.session.add(ApiLog(method='GET', path='/x', status_code=200))
        db.session.commit()
        url = '/__admin/api-logs/clear'
        resp = logged_in_client.get(url)
        assert resp.status_code == 200
        assert db.session.query(ApiLog).count() == 1

        assert logged_in_client.post(url, data={}).status_code == 403
        assert logged_in_client.post(
            url, data=self._allow(logged_in_client)
        ).status_code == 302
        assert db.session.query(ApiLog).count() == 0

    def test_backup_creation_get_only_confirms(self, logged_in_client, monkeypatch):
        from app.services import backup as backup_service

        created = []
        monkeypatch.setattr(
            backup_service, 'create_backup',
            lambda: (created.append(True) or '/tmp/phase1-backup.db'),
        )
        resp = logged_in_client.get('/__admin/backup/')
        assert resp.status_code == 200
        assert created == []

        assert logged_in_client.post('/__admin/backup/create', data={}).status_code == 403
        resp = logged_in_client.post(
            '/__admin/backup/create', data=self._allow(logged_in_client)
        )
        assert resp.status_code == 302
        assert created == [True]

    def test_api_query_run_requires_csrf_unless_api_key(self, app, client):
        import bcrypt
        from app.models import Module, QueryReport, User
        from app.services.api_key import create_api_key

        with app.app_context():
            admin = User(
                username='phase1-api-admin',
                password_hash=bcrypt.hashpw(b'pw', bcrypt.gensalt()).decode(),
                role='admin', is_active=True, is_approved=True,
            )
            module = Module(name='Query module', slug='phase1-query-module',
                            version='1.0.0', author='Test')
            db.session.add_all([admin, module])
            db.session.commit()
            q = QueryReport(module_id=module.id, name='csrf-query', sql='SELECT 1')
            db.session.add(q)
            db.session.commit()
            admin_id, qid = admin.id, q.id
            _key, token = create_api_key('csrf-exempt key', admin_id)

        url = f'/__api/queries/{qid}/run'
        with client.session_transaction() as sess:
            sess['_user_id'] = str(admin_id)
        assert client.post(url, data={}).status_code == 403

        with client.session_transaction() as sess:
            sess['csrf_token'] = self.TOKEN
        assert client.post(url, data={'csrf_token': self.TOKEN}).status_code == 200

        # API keys are a non-cookie credential: no session means no CSRF token.
        api_client = app.test_client()
        resp = api_client.post(
            url, data={'sql': 'SELECT 2'}, headers={'X-API-Key': token}
        )
        assert resp.status_code == 200

    def test_bpmn_posts_require_csrf(self, logged_in_client, monkeypatch):
        from app.routes import bpmn as bpmn_routes

        monkeypatch.setattr(bpmn_routes, '_call_llm', lambda messages: '<module/>')
        payload = {'bpmn_xml': '<definitions/>', 'description': 'test'}
        assert logged_in_client.post('/__admin/bpmn/convert', json=payload).status_code == 403

        self._allow(logged_in_client)
        resp = logged_in_client.post(
            '/__admin/bpmn/convert', json=payload,
            headers={'X-CSRF-Token': self.TOKEN},
        )
        assert resp.status_code == 200

    def test_oauth_secret_change_requires_csrf_and_password(self, logged_in_client,
                                                            app_context, admin_user):
        from app.models import OAuthProvider

        db.session.add(OAuthProvider(provider_id='phase1-test', display_name='Test'))
        db.session.commit()
        url = '/__admin/oauth/phase1-test/configure'

        assert logged_in_client.post(
            url, data={'client_secret': 'new-secret'}
        ).status_code == 403

        data = self._allow(logged_in_client)
        data.update({'client_id': 'id', 'client_secret': 'new-secret'})
        resp = logged_in_client.post(url, data=data)
        assert resp.status_code == 302  # re-auth required, secret unchanged

        data['current_password'] = 'admin123'
        assert logged_in_client.post(url, data=data).status_code == 302
        provider = db.session.query(OAuthProvider).filter_by(provider_id='phase1-test').one()
        assert provider.client_secret == 'new-secret'


class TestExecutionAccessAndErrorRedaction:
    """S15/S16: status is authorized and raw errors never reach clients."""

    TOKEN = 'phase1-csrf-token'

    @staticmethod
    def _seed(app):
        import bcrypt
        from app.models import Module, ScriptExecution, User
        from app.services.api_key import create_api_key

        def user(name, role):
            return User(
                username=name,
                password_hash=bcrypt.hashpw(b'pw', bcrypt.gensalt()).decode(),
                role=role, is_active=True, is_approved=True,
            )

        with app.app_context():
            admin = user('phase1-status-admin', 'admin')
            dev = user('phase1-status-dev', 'developer')
            viewer = user('phase1-status-viewer', 'viewer')
            module = Module(name='Status module', slug='phase1-status-module',
                            version='1.0.0', author='Test')
            other_module = Module(name='Other module', slug='phase1-status-other',
                                  version='1.0.0', author='Test')
            db.session.add_all([admin, dev, viewer, module, other_module])
            db.session.commit()
            execution = ScriptExecution(
                source_type='webhook', source_name='status-test',
                script_name='status_script', module_id=module.id,
                status='error', error_message='secret /etc/passwd stack trace',
                result_summary='secret result',
            )
            db.session.add(execution)
            db.session.commit()
            _scoped, scoped_token = create_api_key('scoped', admin.id, module.id)
            _wrong, wrong_token = create_api_key('wrong scope', admin.id, other_module.id)
            _unscoped, unscoped_token = create_api_key('unscoped', admin.id)
            return {
                'execution_id': execution.id,
                'admin_id': admin.id,
                'dev_id': dev.id,
                'viewer_id': viewer.id,
                'scoped_token': scoped_token,
                'wrong_token': wrong_token,
                'unscoped_token': unscoped_token,
            }

    def test_status_endpoint_authorization_and_redaction(self, app, client, clean_db):
        seeded = self._seed(app)
        url = f"/__api/execution/{seeded['execution_id']}"

        assert client.get(url).status_code == 401

        with client.session_transaction() as sess:
            sess['_user_id'] = str(seeded['viewer_id'])
        assert client.get(url).status_code == 403

        with client.session_transaction() as sess:
            sess['_user_id'] = str(seeded['dev_id'])
        resp = client.get(url)
        assert resp.status_code == 200
        body = resp.get_json()
        assert body['status'] == 'error'
        assert 'error' in body
        assert 'error_message' not in body
        assert 'result_summary' not in body
        assert 'secret' not in resp.get_data(as_text=True)

        with client.session_transaction() as sess:
            sess['_user_id'] = str(seeded['admin_id'])
        assert client.get(url).status_code == 200

        api_client = app.test_client()
        assert api_client.get(
            url, headers={'X-API-Key': seeded['scoped_token']}
        ).status_code == 200
        assert api_client.get(
            url, headers={'X-API-Key': seeded['wrong_token']}
        ).status_code == 403
        assert api_client.get(
            url, headers={'X-API-Key': seeded['unscoped_token']}
        ).status_code == 403

    def test_script_traceback_is_not_returned(self, app_context, sample_script):
        from app.services import script_runner

        sample_script.source_code = "raise ValueError('secret /etc/passwd')"
        db.session.commit()

        result = script_runner.execute_script(sample_script)
        assert isinstance(result, tuple) and result[1] == 500
        body = result[0]
        assert 'secret' not in body
        assert '/etc/passwd' not in body
        assert 'Traceback' not in body

        log = db.session.query(script_runner.ExecutionLog).filter_by(
            source_name=sample_script.name,
        ).first()
        assert log is not None
        assert 'secret /etc/passwd' in log.error_message

    def test_api_import_errors_are_redacted(self, logged_in_client, monkeypatch):
        import io
        from app.routes import api as api_routes

        def boom(*args, **kwargs):
            raise RuntimeError('secret /etc/passwd')

        monkeypatch.setattr(api_routes, 'import_module', boom)
        with logged_in_client.session_transaction() as sess:
            sess['csrf_token'] = self.TOKEN
        resp = logged_in_client.post(
            '/__api/modules/import',
            data={'file': (io.BytesIO(b'<module/>'), 'module.xml'),
                  'csrf_token': self.TOKEN},
        )
        assert resp.status_code == 400
        assert 'secret' not in resp.get_data(as_text=True)
        assert resp.get_json()['error'] == 'Module import failed'

    def test_bpmn_import_errors_are_redacted(self, logged_in_client, monkeypatch):
        from app.routes import bpmn as bpmn_routes

        def boom(*args, **kwargs):
            raise RuntimeError('secret /etc/passwd')

        monkeypatch.setattr(bpmn_routes, 'import_module', boom)
        with logged_in_client.session_transaction() as sess:
            sess['csrf_token'] = self.TOKEN
        resp = logged_in_client.post(
            '/__admin/bpmn/import',
            json={'xml': '<module/>'},
            headers={'X-CSRF-Token': self.TOKEN},
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body['success'] is False
        assert 'secret' not in resp.get_data(as_text=True)
        assert body['error'] == 'Import failed; see server logs'
