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
