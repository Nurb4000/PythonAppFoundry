"""P3: locale selection, catalog fallback, and shared-layout accessibility."""
import json
from pathlib import Path

from app.services.i18n import CATALOG_DIR, normalize_locale, text


class TestI18n:
    def test_query_language_is_applied_and_remembered(self, app, client):
        resp = client.get('/__auth/login?lang=es')
        body = resp.get_data(as_text=True)
        assert resp.status_code == 200
        assert '<html lang="es" dir="ltr">' in body
        assert 'Iniciar sesión' in body

        with client.session_transaction() as sess:
            assert sess['locale'] == 'es'
        assert 'Iniciar sesión' in client.get('/__auth/login').get_data(as_text=True)

    def test_accept_language_is_used_without_a_query(self, app):
        browser = app.test_client()
        resp = browser.get(
            '/__auth/login', headers={'Accept-Language': 'es-MX,es;q=0.9,en;q=0.5'}
        )
        assert 'Iniciar sesión' in resp.get_data(as_text=True)

    def test_unknown_locale_falls_back_safely(self, app, client):
        for value in ('../../etc/passwd', 'xx', '<script>'):
            body = client.get('/__auth/login', query_string={'lang': value}).get_data(as_text=True)
            assert '<html lang="en" dir="ltr">' in body
            assert 'Log In' in body

    def test_locale_normalization_never_returns_a_path(self, app_context):
        assert normalize_locale('es-MX') == 'es'
        assert normalize_locale('en_US') == 'en'
        assert normalize_locale('../../etc/passwd') is None
        assert normalize_locale(None) is None

    def test_missing_keys_and_variables_degrade_gracefully(self, app):
        from flask import g

        with app.test_request_context('/__auth/login'):
            g._locale = 'es'
            assert text('Sign in with {provider}', provider='Acme') == (
                'Iniciar sesión con Acme'
            )
            assert text('Not translated {name}', name='X') == 'Not translated X'
            assert text('Broken {name}', other='X') == 'Broken {name}'

    def test_all_catalogs_have_key_parity(self):
        catalogs = {
            path.stem: json.loads(path.read_text(encoding='utf-8'))
            for path in CATALOG_DIR.glob('*.json')
        }
        assert {'en', 'es', 'fr'} <= set(catalogs)
        english_keys = set(catalogs['en'])
        for locale, catalog in catalogs.items():
            assert set(catalog) == english_keys, f'{locale} catalog is out of sync'
            assert all(isinstance(value, str) and value for value in catalog.values())

    def test_french_locale_is_selectable_and_translates_shell_text(self, client):
        body = client.get('/__auth/login?lang=fr').get_data(as_text=True)
        assert '<html lang="fr" dir="ltr">' in body
        assert 'Se connecter' in body


class TestAccessibility:
    def test_login_page_has_skip_link_landmark_and_semantic_form(self, client):
        body = client.get('/__auth/login').get_data(as_text=True)
        assert '<a class="skip-link" href="#main-content">' in body
        assert '<main id="main-content" tabindex="-1">' in body
        assert 'a11y.css' in body
        assert '<label for="login-username">' in body
        assert '<input id="login-username"' in body
        assert 'type="submit"' in body
        assert body.index('skip-link') < body.index('login-username')

    def test_admin_pages_put_skip_link_before_navigation(self, logged_in_client):
        body = logged_in_client.get(
            '/__admin/modules', follow_redirects=True
        ).get_data(as_text=True)
        assert body.index('class="skip-link"') < body.index('id="admin-bar"')
        assert 'aria-label="Main navigation"' in body
        assert '<label class="sr-only" for="admin-search">' in body
        assert 'aria-current="true"' in body
        assert '<main id="main-content" tabindex="-1">' in body

    def test_all_full_page_templates_have_baseline_landmarks(self, app):
        templates = Path(app.root_path) / 'templates'
        missing = []
        for path in templates.rglob('*.html'):
            source = path.read_text(encoding='utf-8')
            if '<!DOCTYPE' not in source:
                continue
            checks = ('lang=', 'id="main-content"', 'a11y.css')
            if any(check not in source for check in checks):
                missing.append(str(path.relative_to(templates)))
        assert missing == [], f'Templates missing a11y baseline: {missing}'
