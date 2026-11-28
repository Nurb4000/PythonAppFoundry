"""F12: every static template url_for() target resolves to a registered route."""
import re
from pathlib import Path

_URL_FOR = re.compile(r"""url_for\(\s*['"]([^'"]+)['"]""")


class TestUrlSmoke:
    def test_template_endpoints_resolve(self, app):
        templates = Path(app.root_path) / 'templates'
        missing = {}
        for path in templates.rglob('*.html'):
            for endpoint in _URL_FOR.findall(path.read_text(encoding='utf-8')):
                if endpoint not in app.view_functions:
                    missing.setdefault(str(path.relative_to(templates)), set()).add(endpoint)
        assert not missing, f'Unknown url_for endpoints: {missing}'

    def test_admin_nav_links_resolve(self, logged_in_client):
        resp = logged_in_client.get('/__admin/modules', follow_redirects=True)
        assert resp.status_code == 200
        body = resp.get_data(as_text=True)
        assert 'id="admin-bar"' in body
        assert 'name="q"' in body
