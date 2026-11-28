"""F6: OpenAPI spec reflects live routes and the auth actually enforced."""


class TestOpenApiSpec:
    def test_spec_covers_live_and_dynamic_routes(self, app_context,
                                                 sample_module):
        from app import db
        from app.models import Form, Route
        from app.services.openapi import generate_openapi_spec

        form = Form(module_id=sample_module.id, name='openapi-form',
                    schema_json='[{"name": "email"}]')
        db.session.add(form)
        db.session.flush()
        db.session.add(Route(
            module_id=sample_module.id, slug='/openapi-dynamic',
            methods='GET,POST', title='Dynamic route', auth_required=True,
            form_id=form.id,
        ))
        db.session.commit()

        spec = generate_openapi_spec(app_context, db.session)
        paths = spec['paths']

        assert spec['openapi'] == '3.0.3'
        assert '/__api/modules' in paths
        assert '/__api/webhook/{slug}' in paths
        assert any(p.startswith('/__admin/modules') for p in paths)
        assert '/openapi-dynamic' in paths
        assert not any('/__admin/__api' in p for p in paths)
        assert paths['/__api/modules']['get']['security'] == [
            {'ApiKey': []}, {'Session': []},
        ]
        assert paths['/__api/webhook/{slug}']['post']['security'] == [
            {'WebhookToken': []},
        ]
        assert paths['/openapi-dynamic']['get']['security'] == [
            {'Session': []},
        ]
        body = paths['/openapi-dynamic']['post']['requestBody']
        assert 'email' in body['content'][
            'application/x-www-form-urlencoded']['schema']['properties']

    def test_disabled_modules_are_excluded(self, app_context, sample_module):
        from app import db
        from app.models import Route
        from app.services.openapi import generate_openapi_spec

        db.session.add(Route(
            module_id=sample_module.id, slug='/disabled-openapi-route',
            methods='GET', auth_required=False,
        ))
        sample_module.enabled = False
        db.session.commit()

        spec = generate_openapi_spec(app_context, db.session)
        assert '/disabled-openapi-route' not in spec['paths']

    def test_auth_schemes_match_runtime(self, app_context, sample_module):
        from app import db
        from app.services.openapi import generate_openapi_spec

        schemes = generate_openapi_spec(app_context, db.session)[
            'components']['securitySchemes']
        assert schemes['ApiKey']['name'] == 'X-API-Key'
        assert schemes['Session']['in'] == 'cookie'
        assert 'X-Webhook-Signature' in schemes['WebhookToken']['description']

    def test_openapi_endpoint_requires_auth(self, client):
        assert client.get('/__api/openapi.json').status_code == 401

    def test_openapi_endpoint_returns_valid_json(self, logged_in_client):
        resp = logged_in_client.get('/__api/openapi.json')
        assert resp.status_code == 200
        data = resp.get_json()
        assert data['openapi'] == '3.0.3'
        assert '/__api/openapi.json' in data['paths']
        assert logged_in_client.get('/__api/swagger').status_code == 200
