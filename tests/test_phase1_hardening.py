"""Regression tests for Phase 1 hardening fixes."""
import json

import pytest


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
