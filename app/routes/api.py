import hashlib
import logging
from functools import wraps
from app.services.admin_utils import get_or_404

from flask import Blueprint, g, request, jsonify, current_app, Response
from flask_login import current_user

from app import db
from app.models import Module, User
from app.services.audit import log_event, log_permission_denied
from app.services.bundle import export_module, import_module
from app.services.csrf import csrf_protect
from app.services.rate_limiter import enforce_general_limit, general_api_limiter
from app.services.sql_builder import validate_read_only

api_bp = Blueprint('api', __name__)
logger = logging.getLogger(__name__)


@api_bp.before_request
def _general_api_limit():
    """Apply the broad per-user/IP ceiling to API routes (F10).

    Webhooks keep their own per-slug limiter and are exempt here to avoid
    counting a single delivery twice.
    """
    if request.path.startswith('/__api/webhook/'):
        return None
    return enforce_general_limit(general_api_limiter, 'api')


def _authenticated_user():
    """Return the current principal from a login session or an API key.

    A valid ``X-API-Key`` (or ``api_key`` query parameter) sets
    ``g._api_key_id`` so API logs can attribute the request (C10).
    """
    if current_user.is_authenticated:
        g.api_principal = current_user
        return current_user

    token = request.headers.get('X-API-Key') or request.args.get('api_key')
    if not token:
        return None

    from app.services.api_key import validate_api_key
    key = validate_api_key(token)
    if key is None:
        return None

    user = db.session.get(User, key.user_id)
    if user is None or not user.is_active:
        return None

    g._api_key_id = key.id
    g.api_key = key
    g.api_key_user = user
    # Cache the principal so downstream decorators/views do not re-run API-key
    # validation (which would consume rate-limit budget twice).
    g.api_principal = user
    if not getattr(g, '_api_key_audited', False):
        g._api_key_audited = True
        log_event(
            'api_key_used', 'api_key', entity_id=key.id,
            details=f'module_scope={key.module_id}',
        )
    return user


def api_key_or_login_required(f):
    """Require either an authenticated session or a valid API key."""
    @wraps(f)
    def wrapper(*a, **kw):
        if _authenticated_user() is None:
            return jsonify({'error': 'Authentication required'}), 401
        return f(*a, **kw)
    return wrapper


def admin_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        user = _authenticated_user()
        if user is None:
            return jsonify({'error': 'Authentication required'}), 401
        from app.services.tenant import effective_role
        if effective_role(user) != 'admin':
            log_permission_denied('admin_role')
            return jsonify({'error': 'Admin required'}), 403
        return f(*a, **kw)
    return wrapper


@api_bp.route('/modules/<slug>/export', methods=['GET'])
@admin_required
def api_export(slug):
    module = db.session.query(Module).filter_by(slug=slug).first()
    if not module:
        return jsonify({'error': 'Module not found'}), 404
    api_key = getattr(g, 'api_key', None)
    if api_key is not None and api_key.module_id and api_key.module_id != module.id:
        log_permission_denied('api_key_module_scope', endpoint='api.api_export')
        return jsonify({'error': 'API key is not scoped to this module'}), 403
    xml_str = export_module(module)
    log_event('export', 'module', entity_id=module.id, entity_name=module.slug)
    from flask import Response
    return Response(
        xml_str,
        mimetype='application/xml',
        headers={'Content-Disposition': f'attachment; filename="{module.slug}.xml"'}
    )


@api_bp.route('/modules/import', methods=['POST'])
@admin_required
@csrf_protect
def api_import():
    if 'file' not in request.files:
        return jsonify({'error': 'No file uploaded'}), 400
    xml_file = request.files['file']
    if not xml_file.filename:
        return jsonify({'error': 'Empty filename'}), 400
    try:
        module = import_module(xml_file.read().decode('utf-8'))
        log_event(
            'import', 'module', entity_id=module.id,
            entity_name=module.slug, details=f'filename={xml_file.filename}',
        )
        return jsonify({
            'message': f'Module "{module.name}" imported',
            'slug': module.slug,
        })
    except Exception:
        logger.exception('Module import via API failed')
        log_event(
            'import_rejected', 'module',
            details=f'filename={xml_file.filename}',
        )
        return jsonify({'error': 'Module import failed'}), 400


@api_bp.route('/modules', methods=['GET'])
@api_key_or_login_required
def api_list_modules():
    query = db.session.query(Module)
    api_key = getattr(g, 'api_key', None)
    if api_key is not None and api_key.module_id:
        query = query.filter_by(id=api_key.module_id)
    modules = query.all()
    return jsonify([{
        'id': m.id,
        'name': m.name,
        'slug': m.slug,
        'version': m.version,
        'author': m.author,
        'enabled': m.enabled,
        'routes': [{'slug': r.slug, 'methods': r.methods} for r in m.routes],
        'scripts': [s.name for s in m.scripts],
        'forms': [f.name for f in m.forms],
    } for m in modules])


@api_bp.route('/upload', methods=['POST'])
@api_key_or_login_required
@csrf_protect
def api_upload_file():
    """Upload a file and return JSON with the upload details."""
    if 'file' not in request.files:
        return jsonify({'error': 'No file provided'}), 400

    file_obj = request.files['file']
    if not file_obj.filename:
        return jsonify({'error': 'No filename provided'}), 400

    try:
        from app.services.file_upload import upload_file
        upload = upload_file(file_obj)
        log_event(
            'upload', 'upload', entity_id=upload.id,
            entity_name=upload.original_name,
            details=f'size={upload.size}; mime={upload.mime_type}',
        )
        return jsonify({
            'id': upload.id,
            'filename': upload.filename,
            'original_name': upload.original_name,
            'mime_type': upload.mime_type,
            'size': upload.size,
            'url': f'/uploads/{upload.filename}',
            'created_at': upload.created_at.isoformat() if upload.created_at else None,
        })
    except Exception:
        logger.exception('File upload via API failed')
        log_event('upload_rejected', 'upload', details=f'filename={file_obj.filename}')
        return jsonify({'error': 'Upload failed'}), 400


@api_bp.route('/uploads', methods=['GET'])
@api_key_or_login_required
def api_list_uploads():
    """List all uploaded files (paginated)."""
    from app.models import Upload

    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 50, type=int)
    per_page = min(per_page, 100)  # Max 100 per page

    uploads = db.session.query(Upload).order_by(Upload.created_at.desc()).paginate(
        page=page, per_page=per_page, error_out=False
    )

    return jsonify({
        'uploads': [{
            'id': u.id,
            'filename': u.filename,
            'original_name': u.original_name,
            'mime_type': u.mime_type,
            'size': u.size,
            'url': f'/uploads/{u.filename}',
            'created_at': u.created_at.isoformat() if u.created_at else None,
        } for u in uploads.items],
        'total': uploads.total,
        'page': uploads.page,
        'pages': uploads.pages,
    })


@api_bp.route('/queries/<int:id>/run', methods=['POST'])
@api_key_or_login_required
@csrf_protect
def api_run_query(id):
    from app.models import QueryReport
    q = get_or_404(QueryReport, id)
    import time as _t
    t0 = _t.time()
    columns = []
    rows = []
    chart_labels = []
    chart_datasets = []
    try:
        sql = validate_read_only(request.form.get('sql', q.sql))
    except ValueError as e:
        log_event('query_run_rejected', 'query_report', entity_id=id)
        # Validation messages are authored by us and safe to show to the caller.
        return jsonify({'error': str(e)}), 400
    try:
        from app.services.tenant_sql import execute_tenant_sql
        columns, rows = execute_tenant_sql(sql)
        if q.chart_type != 'none' and q.label_column and q.data_columns:
            label_idx = None
            for i, c in enumerate(columns):
                if c.lower() == q.label_column.lower():
                    label_idx = i
                    break
            data_col_indices = []
            data_col_names = []
            for dc in q.data_columns.split(','):
                dc = dc.strip()
                for i, c in enumerate(columns):
                    if c.lower() == dc.lower():
                        data_col_indices.append(i)
                        data_col_names.append(c)
                        break
            if label_idx is not None and data_col_indices:
                chart_labels = [str(r[label_idx]) for r in rows]
                colors = ['#2563eb', '#e94560', '#28a745', '#ffc107', '#6f42c1', '#fd7e14', '#20c997', '#dc3545']
                for j, dc_idx in enumerate(data_col_indices):
                    chart_datasets.append({
                        'label': data_col_names[j],
                        'data': [float(r[dc_idx]) if r[dc_idx] is not None else 0 for r in rows],
                        'backgroundColor': colors[j % len(colors)],
                        'borderColor': colors[j % len(colors)],
                        'borderWidth': 1,
                    })
        duration = int((_t.time() - t0) * 1000)
        from datetime import datetime, timezone
        q.last_run = datetime.now(timezone.utc)
        db.session.commit()
        log_event(
            'query_run', 'query_report', entity_id=id, entity_name=q.name,
            details=f'rows={len(rows)}; duration_ms={duration}',
        )
        return jsonify({
            'columns': columns, 'rows': rows,
            'chart_labels': chart_labels, 'chart_datasets': chart_datasets,
            'chart_title': q.chart_title,
            'duration_ms': duration,
        })
    except Exception:
        db.session.rollback()
        logger.exception('Query report %s failed', id)
        duration = int((_t.time() - t0) * 1000)
        log_event(
            'query_run_failed', 'query_report', entity_id=id,
            details=f'duration_ms={duration}',
        )
        return jsonify({'error': 'Query execution failed', 'duration_ms': duration}), 400


@api_bp.route('/webhook/<slug>', methods=['POST'])
def api_webhook(slug):
    """Public webhook endpoint. Fires triggers associated with this slug.

    Accepts JSON or form data in the request body.
    Optional auth: include ?token=XXX or Authorization: Bearer XXX header.
    HMAC auth: include X-Webhook-Signature header with HMAC-SHA256 of raw body.
    Idempotency: include X-Idempotency-Key (or ?idempotency_key=) to replay the
    original response instead of firing triggers twice.
    Rate limited to 30 calls/minute and 600 calls/hour per webhook slug.

    Use ?async=true to run scripts in background threads (returns 202 immediately).
    Without ?async=true (default), scripts run synchronously for backward compatibility.
    """
    from app.services.triggers import fire_webhook, fire_webhook_async
    from app.services.rate_limiter import _webhook_limiter

    # Capture raw body before Flask consumes it (needed for HMAC verification)
    raw_body = request.get_data(cache=True)

    # Extract payload from request
    if request.is_json:
        payload = request.get_json(silent=True) or {}
    else:
        payload = dict(request.form)
        for key, value in request.files.items():
            payload[key] = value.filename

    # Extract auth token from query param or header
    provided_token = request.args.get('token') or request.headers.get('Authorization', '').replace('Bearer ', '')

    # Extract HMAC signature from header
    provided_signature = request.headers.get('X-Webhook-Signature', '')

    # Resolve the owning tenant from the slug and its credentials. Webhook URLs
    # are public, so identical slugs in different tenants must never fan out.
    from app.services.tenant import get_current_tenant_id, set_current_tenant_id
    from app.services.triggers import webhook_target_tenants

    allow_unauthenticated = current_app.config.get(
        'WEBHOOK_ALLOW_UNAUTHENTICATED', False
    )
    accepted, configured, unconfigured = webhook_target_tenants(
        slug, provided_token=provided_token, raw_body=raw_body,
        provided_signature=provided_signature,
    )
    if configured:
        if len(accepted) == 1:
            tenant_id = accepted[0]
        elif allow_unauthenticated and not accepted and len(configured) == 1:
            tenant_id = configured[0]
        else:
            reason = 'ambiguous_webhook_tenant' if len(accepted) > 1 else 'authentication_required'
            status = 409 if reason == 'ambiguous_webhook_tenant' else 401
            log_event('webhook_rejected', 'webhook', entity_name=slug,
                      details=f'reason={reason}')
            return jsonify({'error': 'Webhook tenant could not be authorized'}), status
        authenticated = not allow_unauthenticated or bool(accepted)
    else:
        if len(unconfigured) > 1:
            log_event('webhook_rejected', 'webhook', entity_name=slug,
                      details='reason=ambiguous_webhook_tenant')
            return jsonify({'error': 'Webhook tenant is ambiguous'}), 409
        tenant_id = unconfigured[0] if unconfigured else get_current_tenant_id()
        authenticated = True

    set_current_tenant_id(tenant_id)
    from flask import g
    g.pop('_tenant_membership', None)

    # Rate limiting is tenant-qualified so one tenant cannot exhaust another's
    # webhook budget when both use the same slug.
    client_ip = request.remote_addr or 'unknown'
    limited, rate_msg = _webhook_limiter.is_rate_limited(
        f'webhook:{tenant_id}:{slug}:{client_ip}'
    )
    if limited:
        log_event('webhook_rejected', 'webhook', entity_name=slug,
                  details='reason=rate_limited')
        return jsonify({'error': rate_msg}), 429

    # Idempotency: a sender-supplied key makes a delivery effectively once-only
    # across workers. Replays return the original response without re-firing.
    delivery = None
    idempotency_key = (
        request.headers.get('X-Idempotency-Key')
        or request.args.get('idempotency_key')
    )
    if idempotency_key and current_app.config.get('WEBHOOK_IDEMPOTENCY_ENABLED', True):
        from app.services.delivery import (
            claim_webhook_delivery, complete_webhook_delivery,
        )
        delivery, replayed = claim_webhook_delivery(slug, idempotency_key)
        if replayed:
            key_fingerprint = hashlib.sha256(
                str(idempotency_key).encode('utf-8')
            ).hexdigest()[:12]
            log_event('webhook_replayed', 'webhook', entity_name=slug,
                      details=f'key_sha256={key_fingerprint}')
            replay = Response(
                delivery.response_body or '{}',
                status=delivery.response_status or 200,
                mimetype='application/json',
            )
            replay.headers['Idempotent-Replay'] = 'true'
            return replay
        if delivery is None:
            log_event('webhook_rejected', 'webhook', entity_name=slug,
                      details='reason=duplicate_in_flight')
            return jsonify({'error': 'Duplicate webhook delivery in progress'}), 409

    def _finish(response):
        if delivery is not None:
            complete_webhook_delivery(delivery, response)
        return response

    # Check for async mode
    async_mode = request.args.get('async', 'false').lower() in ('true', '1', 'yes')

    if async_mode:
        from app.services.async_executor import AsyncCapacityExceeded
        try:
            execution_ids = fire_webhook_async(
                slug, payload, provided_token=provided_token,
                raw_body=raw_body, provided_signature=provided_signature,
            )
        except AsyncCapacityExceeded as exc:
            log_event('webhook_rejected', 'webhook', entity_name=slug,
                      details='reason=async_capacity')
            # Leave the ledger claim open so the sender can retry this key.
            return jsonify({'error': str(exc)}), 503
        log_event(
            'webhook_received', 'webhook', entity_name=slug,
            details=f'mode=async; authenticated={authenticated}',
        )
        response = jsonify({
            'status': 'queued',
            'webhook': slug,
            'execution_ids': execution_ids,
            'status_url': f'/__api/execution/{execution_ids[0]}' if execution_ids else None,
        })
        response.status_code = 202
        return _finish(response)
    else:
        fire_webhook(
            slug, payload, provided_token=provided_token,
            raw_body=raw_body, provided_signature=provided_signature,
        )
        log_event(
            'webhook_received', 'webhook', entity_name=slug,
            details=f'mode=sync; authenticated={authenticated}',
        )
        return _finish(jsonify({'status': 'ok', 'webhook': slug}))


def _may_view_execution(execution):
    """Restrict async execution status to privileged sessions or scoped keys.

    ``ScriptExecution`` rows contain script names, module IDs, correlation IDs
    and (in the admin debug view) error details.  They are not public.  Admin
    and developer sessions may inspect any row; API keys must be scoped to the
    same module as the execution (C10/S15).  Webhook callers that want to poll
    an async run must therefore use a module-scoped API key.
    """
    # API keys are scoped by module regardless of the owning user's role; an
    # admin-owned key must not become a global status reader.
    key = getattr(g, 'api_key', None)
    if key is not None:
        return (
            key.module_id is not None
            and key.module_id == execution.module_id
        )
    user = getattr(g, 'api_principal', None)
    if user is None:
        return False
    from app.services.tenant import effective_role
    return effective_role(user) in ('admin', 'developer')


@api_bp.route('/execution/<int:execution_id>')
@api_key_or_login_required
def api_execution_status(execution_id):
    """Poll for async script execution status. Returns Retry-After header for pending jobs."""
    from app.models import ScriptExecution
    from app.services.async_executor import get_status
    from flask import make_response

    execution = db.session.get(ScriptExecution, execution_id)
    if execution is None:
        return jsonify({'error': 'Execution not found'}), 404
    if not _may_view_execution(execution):
        log_permission_denied('execution_scope', endpoint='api.api_execution_status')
        return jsonify({'error': 'Execution access denied'}), 403

    status = get_status(execution_id)
    if not status:
        return jsonify({'error': 'Execution not found'}), 404

    # Details (result_summary/error_message) stay in the admin debug view.
    # Only coarse state is returned over HTTP (S15/S16).
    status.pop('result_summary', None)
    status.pop('error_message', None)
    if status.get('status') == 'error':
        status['error'] = 'Execution failed; details are available to administrators'
    elif status.get('status') == 'timeout':
        status['error'] = 'Execution timed out'

    resp = make_response(jsonify(status))
    if status['status'] in ('queued', 'running'):
        resp.headers['Retry-After'] = '2'
    return resp


# ── OpenAPI Spec ──

@api_bp.route('/openapi.json')
@api_key_or_login_required
def api_openapi():
    """Return the OpenAPI specification as JSON."""
    from app.services.openapi import export_openapi_json
    spec_json = export_openapi_json(current_app._get_current_object(), db.session)
    return Response(spec_json, mimetype='application/json')


@api_bp.route('/swagger')
@api_key_or_login_required
def api_swagger():
    """Serve Swagger UI for the OpenAPI spec."""
    swagger_ui = '''<!DOCTYPE html>
<html>
<head>
    <title>Swagger UI - PythonAppFoundry</title>
    <link rel="stylesheet" href="/static/swagger-ui/swagger-ui.css">
</head>
<body>
    <div id="swagger-ui"></div>
    <script src="/static/swagger-ui/swagger-ui-bundle.js"></script>
    <script>
        SwaggerUIBundle({
            url: "/__api/openapi.json",
            dom_id: '#swagger-ui',
        });
    </script>
</body>
</html>'''
    return swagger_ui


@api_bp.route('/metrics')
@api_key_or_login_required
def api_metrics():
    """Prometheus-compatible metrics endpoint."""
    from app.services.metrics import generate_metrics, set_dead_letter_count
    from flask import Response

    # Update dead letter queue count from DB. Entries use `status`, not a
    # `retried` boolean (Phase 0 review, F1).
    try:
        from app.models import DeadLetterEntry
        from app import db
        from sqlalchemy import or_
        dlq_count = db.session.query(DeadLetterEntry).filter(
            or_(DeadLetterEntry.status != 'succeeded', DeadLetterEntry.status.is_(None))
        ).count()
        set_dead_letter_count(dlq_count)
    except Exception as exc:
        current_app.logger.warning('Unable to refresh dead-letter metric: %s', exc)

    return Response(
        generate_metrics(),
        mimetype='text/plain; charset=utf-8',
    )
