"""Regression tests for Phase 1 hardening fixes."""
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
