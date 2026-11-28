"""Security and operational audit trail.

Phase 2 (F5) coverage matrix — action / entity_type:

- auth.login_success, auth.login_failure, auth.logout, auth.register,
  auth.setup, auth.login_rejected / auth: authentication lifecycle.
- api_key_used / api_key: successful API-key authentication (never the token).
- permission_denied / access: role or scope denials in admin and API surfaces.
- export, import, upload, query_run / module|upload|query_report: privileged
  API operations.
- webhook_received, webhook_rejected / webhook: inbound webhook auth outcomes.
- backup create/delete/restore/restore_rejected / backup: backup lifecycle.

Details always omit credentials, payload bodies, SQL text, and secrets.
"""
import logging
from urllib.parse import urlencode

from flask import request
from flask_login import current_user

logger = logging.getLogger(__name__)

_SENSITIVE_QUERY_KEYS = {
    'api_key', 'token', 'signature', 'password', 'secret', 'code',
    'auth_token', 'hmac_secret',
}
_SENSITIVE_DETAIL_KEYS = {
    'password', 'token', 'api_key', 'secret', 'hmac_secret', 'authorization',
}


def _safe_query():
    """Return query parameters with credential-bearing values redacted."""
    try:
        pairs = [
            (key, '***' if key.lower() in _SENSITIVE_QUERY_KEYS else value)
            for key, value in request.args.items()
        ]
    except RuntimeError:
        return ''
    return (' ?' + urlencode(pairs)) if pairs else ''


def request_context():
    """Compact, secret-free HTTP context for an audit entry."""
    try:
        return f'{request.method} {request.path}{_safe_query()}'
    except RuntimeError:
        return ''


def redact_mapping(values):
    """Return a copy of ``values`` with sensitive keys masked."""
    if not isinstance(values, dict):
        return str(values)
    return {
        key: (
            '***'
            if any(word in str(key).lower() for word in _SENSITIVE_DETAIL_KEYS)
            else value
        )
        for key, value in values.items()
    }


def log_audit(action, entity_type, entity_id=None, entity_name='', details=''):
    try:
        from app import db
        from app.models import AuditLog

        user_id = None
        user_name = ''
        try:
            if current_user and current_user.is_authenticated:
                user_id = current_user.id
                user_name = current_user.username
        except Exception:
            pass

        ip = ''
        try:
            ip = request.remote_addr or ''
            forwarded = request.headers.get('X-Forwarded-For', '')
            if forwarded:
                ip = forwarded.split(',')[0].strip()
        except Exception:
            pass

        entry = AuditLog(
            user_id=user_id,
            user_name=user_name,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            entity_name=str(entity_name)[:200] if entity_name else '',
            details=str(details)[:2000] if details else '',
            ip_address=ip,
        )
        db.session.add(entry)
        db.session.commit()
    except Exception as e:
        logger.warning(f'Audit log failed: {e}')
        try:
            db.session.rollback()
        except Exception:
            pass


def log_event(action, entity_type, details='', **kwargs):
    """Log an event with request context automatically appended."""
    context = request_context()
    suffix = f' [{context}]' if context else ''
    log_audit(
        action, entity_type, details=f'{details}{suffix}' if details else context,
        **kwargs,
    )


def log_permission_denied(reason='role', endpoint=None):
    """Record a rejected authorization check without leaking request secrets."""
    log_event(
        'permission_denied', 'access',
        details=f'reason={reason}; endpoint={endpoint or request_endpoint()}',
    )


def request_endpoint():
    try:
        return request.endpoint or request.path
    except RuntimeError:
        return 'unknown'
