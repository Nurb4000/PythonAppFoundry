"""Regression tests for Phase 1 hardening fixes."""
import json
import secrets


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
