"""OpenAPI specification generator.

The spec is derived from Flask's live ``url_map`` plus enabled module routes,
so it cannot drift silently as API/admin endpoints are added. Credentials are
described as the application actually enforces them: session cookies and
``X-API-Key`` for ``/__api`` routes, session cookies for admin/developer
routes, and per-trigger token/HMAC for webhooks.
"""
import inspect
import json
import re
from datetime import datetime, timezone

_URL_PARAM = re.compile(r'<(?:(?:[A-Za-z_][\w]*)\.)?([A-Za-z_][\w]*)>')

# Dynamic catch-all rules are represented by the module routes below, not by
# the generic Flask rule that serves them.
_SKIP_ENDPOINTS = {'static', 'dynamic.handle_dynamic'}

_PUBLIC_ENDPOINTS = (
    'auth.login', 'auth.register', 'auth.logout', 'oauth.',
    'admin_health.', 'health.',
)


def _openapi_path(rule):
    """Convert a Flask rule to an OpenAPI templated path."""
    path = _URL_PARAM.sub(r'{\1}', rule.rule)
    if not path.startswith('/'):
        path = '/' + path
    return path


def _security_for_endpoint(endpoint, rule):
    """Return the security requirements actually enforced by a Flask rule."""
    if endpoint == 'api.api_webhook':
        return [{'WebhookToken': []}]
    if endpoint.startswith('api.'):
        return [{'ApiKey': []}, {'Session': []}]
    if (endpoint.startswith('admin.') or endpoint.startswith('bpmn.')
            or endpoint.startswith('chat.')):
        return [{'Session': []}]
    if endpoint.startswith(_PUBLIC_ENDPOINTS):
        return []
    return []


def _components():
    return {
        'schemas': {
            'Error': {
                'type': 'object',
                'properties': {
                    'error': {'type': 'string'},
                    'status_code': {'type': 'integer'},
                },
            },
        },
        'securitySchemes': {
            'ApiKey': {
                'type': 'apiKey',
                'in': 'header',
                'name': 'X-API-Key',
                'description': 'Accepted by /__api endpoints where a session '
                               'is not required; keys may be module-scoped.',
            },
            'Session': {
                'type': 'apiKey',
                'in': 'cookie',
                'name': 'session',
                'description': 'Authenticated browser session. Required for '
                               'admin/developer routes.',
            },
            'WebhookToken': {
                'type': 'apiKey',
                'in': 'header',
                'name': 'Authorization',
                'description': 'Bearer token or HMAC-SHA256 signature in '
                               'X-Webhook-Signature. Required when the target '
                               'trigger is configured with a token/secret.',
            },
        },
    }


def _operation(summary, description, tags, endpoint=None, security=None,
               body_content=None):
    responses = {
        '200': {
            'description': 'Successful response',
            'content': {'application/json': {'schema': {'type': 'object'}}},
        },
        '401': {
            'description': 'Authentication required',
            'content': {'application/json': {'schema': {
                '$ref': '#/components/schemas/Error',
            }}},
        },
        '403': {
            'description': 'Permission denied',
            'content': {'application/json': {'schema': {
                '$ref': '#/components/schemas/Error',
            }}},
        },
    }
    op = {
        'summary': summary,
        'description': description,
        'tags': tags,
        'responses': responses,
    }
    if endpoint:
        op['operationId'] = endpoint.replace('.', '_')
    if security:
        op['security'] = security
    else:
        op['security'] = []
    if body_content:
        op['requestBody'] = {'content': body_content}
    return op


def _body_content_for_endpoint(endpoint):
    if endpoint in ('api.api_import', 'api.api_upload_file'):
        return {
            'multipart/form-data': {
                'schema': {
                    'type': 'object',
                    'properties': {
                        'file': {'type': 'string', 'format': 'binary'},
                    },
                },
            },
        }
    if endpoint in ('api.api_webhook', 'api.api_run_query'):
        return {
            'application/json': {
                'schema': {'type': 'object', 'additionalProperties': True},
            },
            'application/x-www-form-urlencoded': {
                'schema': {'type': 'object', 'additionalProperties': {'type': 'string'}},
            },
        }
    return None


def generate_openapi_spec(app, db_session):
    """Generate an OpenAPI 3.0 spec from live Flask and module routes."""
    from app.models import Module, Route

    paths = {}
    tags = set()
    components = _components()

    for rule in app.url_map.iter_rules():
        if rule.endpoint in _SKIP_ENDPOINTS:
            continue
        methods = sorted(m for m in rule.methods - {'HEAD', 'OPTIONS'} if m)
        if not methods:
            continue
        view = app.view_functions.get(rule.endpoint)
        doc = inspect.getdoc(view) if view else ''
        description = doc or f'Endpoint {rule.endpoint}'
        security = _security_for_endpoint(rule.endpoint, rule)
        endpoint_tags = [rule.endpoint.split('.')[0].replace('_', ' ').title()]
        for method in methods:
            op = _operation(
                summary=f'{method.title()} {_openapi_path(rule)}',
                description=description,
                tags=endpoint_tags,
                endpoint=rule.endpoint,
                security=security,
                body_content=_body_content_for_endpoint(rule.endpoint)
                if method == 'POST' else None,
            )
            paths.setdefault(_openapi_path(rule), {})[method.lower()] = op
        tags.update(endpoint_tags)

    modules = {m.id: m for m in db_session.query(Module).all()}
    for route in db_session.query(Route).all():
        module = modules.get(route.module_id)
        if not module or not module.enabled:
            continue

        path = route.slug or '/'
        if not path.startswith('/'):
            path = '/' + path
        script_desc = (route.script.description or '')[:200] if route.script else ''
        description = script_desc or f'Module {module.name} route {route.slug}'
        security = ([{'Session': []}]
                    if route.auth_required or route.allowed_groups else [])
        module_tag = module.name or 'Modules'
        for method in (m.strip().upper() for m in route.methods.split(',')):
            if not method:
                continue
            properties = {}
            if route.form:
                try:
                    fields = json.loads(route.form.schema_json or '[]')
                except (TypeError, ValueError):
                    fields = []
                if isinstance(fields, dict):
                    fields = fields.get('fields', [])
                if isinstance(fields, list):
                    for field in fields:
                        if isinstance(field, dict) and field.get('name'):
                            properties[field['name']] = {'type': 'string'}
            body_content = None
            if properties and method in ('POST', 'PUT', 'PATCH'):
                body_content = {
                    'application/x-www-form-urlencoded': {
                        'schema': {
                            'type': 'object',
                            'properties': properties,
                        },
                    },
                }
            op = _operation(
                summary=route.title or f'{module.name} - {route.slug}',
                description=description,
                tags=[module_tag],
                endpoint=f'dynamic.{route.id}.{method.lower()}',
                security=security,
                body_content=body_content,
            )
            paths.setdefault(path, {})[method.lower()] = op
            tags.add(module_tag)

    return {
        'openapi': '3.0.3',
        'info': {
            'title': f'{app.config.get("SITE_NAME", "PythonAppFoundry")} API',
            'version': '1.0.0',
            'description': (
                'Generated from the live Flask URL map and enabled module '
                'routes. Use a session cookie or X-API-Key for /__api '
                'endpoints; webhooks use per-trigger token/HMAC credentials.'
            ),
            'contact': {'name': 'Platform Admin'},
        },
        'servers': [{
            'url': app.config.get('SERVER_URL', 'http://localhost:5000'),
            'description': 'Configured server URL',
        }],
        'paths': paths,
        'components': components,
        'tags': [{'name': name} for name in sorted(tags)],
        'generated_at': datetime.now(timezone.utc).isoformat(),
    }


def export_openapi_json(app, db_session):
    """Export OpenAPI spec as JSON string."""
    spec = generate_openapi_spec(app, db_session)
    return json.dumps(spec, indent=2, default=str)
