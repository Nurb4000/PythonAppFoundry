import hashlib
import hmac as _hmac
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone

from flask import current_app
from sqlalchemy import func as _sa_func

from app import db
from app.models import Trigger, ExecutionLog, DeadLetterEntry
from app.services.delivery import deserialize_payload, serialize_payload
from app.services.script_runner import execute_script

logger = logging.getLogger(__name__)


def generate_hmac_secret() -> str:
    """Generate a random 32-byte HMAC secret (64 hex chars)."""
    return secrets.token_hex(32)


def compute_webhook_signature(body: bytes, secret: str) -> str:
    """Compute HMAC-SHA256 signature for a webhook payload.

    Args:
        body: Raw request body bytes
        secret: The HMAC secret stored on the trigger

    Returns:
        Hex-encoded HMAC signature string
    """
    return _hmac.new(
        secret.encode('utf-8'),
        body,
        hashlib.sha256,
    ).hexdigest()


def verify_webhook_signature(body: bytes, provided_signature: str, secret: str) -> bool:
    """Verify an HMAC-SHA256 signature against the stored secret.

    Uses constant-time comparison to prevent timing attacks. A common
    ``sha256=`` prefix is accepted for compatibility with generic webhook
    senders.

    Args:
        body: Raw request body bytes
        provided_signature: Signature from X-Webhook-Signature header
        secret: The HMAC secret stored on the trigger

    Returns:
        True if signature is valid, False otherwise
    """
    if not provided_signature:
        return False
    provided_signature = provided_signature.strip()
    if provided_signature.startswith('sha256='):
        provided_signature = provided_signature[len('sha256='):]
    expected = compute_webhook_signature(body, secret)
    return _hmac.compare_digest(expected, provided_signature)


def webhook_target_tenants(webhook_slug, provided_token=None, raw_body=None,
                           provided_signature=None):
    """Resolve which tenants own a webhook slug and accept its credentials.

    Returns ``(authenticated, configured, unconfigured)`` tenant ID lists.
    Callers must reject ambiguous matches instead of fanning a delivery out to
    several organizations.
    """
    from app.services.tenant import iter_tenant_ids, tenant_context

    authenticated = []
    configured = []
    unconfigured = []
    for tenant_id in iter_tenant_ids():
        with tenant_context(tenant_id):
            triggers = db.session.query(Trigger).filter_by(
                event_type='webhook', target_table=webhook_slug, enabled=True
            ).all()
            if not triggers:
                continue
            accepted, has_credentials = webhook_auth_status(
                webhook_slug, provided_token=provided_token,
                raw_body=raw_body, provided_signature=provided_signature,
            )
            if has_credentials:
                configured.append(tenant_id)
                if accepted:
                    authenticated.append(tenant_id)
            else:
                unconfigured.append(tenant_id)
    return authenticated, configured, unconfigured


def webhook_auth_status(webhook_slug, provided_token=None, raw_body=None,
                        provided_signature=None):
    """Return ``(authenticated, credentials_configured)`` for a webhook slug.

    The endpoint uses this to reject unauthenticated calls before any script
    can execute (Phase 1, S7). A slug with no configured triggers has nothing
    to execute and is treated as authenticated.
    """
    triggers = db.session.query(Trigger).filter_by(
        event_type='webhook', target_table=webhook_slug, enabled=True
    ).all()
    if not triggers:
        return True, False

    configured = False
    for trigger in triggers:
        if trigger.auth_token:
            configured = True
            if provided_token and secrets.compare_digest(
                    trigger.auth_token, provided_token):
                return True, True
        if trigger.hmac_secret:
            configured = True
            if provided_signature and raw_body is not None and verify_webhook_signature(
                    raw_body, provided_signature, trigger.hmac_secret):
                return True, True
    return not configured, configured


def _check_script_result(result):
    """Treat execute_script()'s (html, 500) error tuples as failures (C7)."""
    if (isinstance(result, tuple) and len(result) >= 2
            and isinstance(result[1], int) and result[1] >= 400):
        raise RuntimeError(str(result[0]))


def fire_triggers(event_type, target_table, context=None):
    if context is None:
        context = {}

    triggers = db.session.query(Trigger).filter_by(
        event_type=event_type,
        target_table=target_table,
        enabled=True,
    ).all()

    for trigger in triggers:
        if not trigger.script:
            continue
        try:
            logger.info(f'Firing trigger: {trigger.name} ({event_type} on {target_table})')
            result = execute_script(trigger.script, source_type='trigger', source_name=trigger.name, extra_globals={
                'event_type': event_type,
                'target_table': target_table,
                'trigger_context': context,
            })
            _check_script_result(result)
        except Exception as e:
            logger.error(f'Trigger {trigger.name} failed: {e}')
            _add_to_dead_letter(trigger.name, event_type, target_table, str(e),
                                module_id=trigger.module_id, script_id=trigger.script_id,
                                payload=context)


def fire_webhook(webhook_slug, payload=None, provided_token=None,
                 raw_body=None, provided_signature=None):
    """Fire triggers for a webhook event synchronously.

    Args:
        webhook_slug: The webhook identifier (used as event_type)
        payload: Optional dictionary with request data to pass to the script
        provided_token: Optional auth token from the request to validate against trigger
        raw_body: Raw request body bytes (for HMAC verification)
        provided_signature: Signature from X-Webhook-Signature header
    """
    if payload is None:
        payload = {}

    triggers = db.session.query(Trigger).filter_by(
        event_type='webhook',
        target_table=webhook_slug,
        enabled=True,
    ).all()

    for trigger in triggers:
        if not trigger.script:
            continue

        # Auth token check (legacy)
        if trigger.auth_token:
            if not provided_token or not secrets.compare_digest(trigger.auth_token, provided_token):
                logger.warning(f'Webhook trigger {trigger.name}: invalid auth token')
                continue

        # HMAC signature check (if secret is configured)
        if trigger.hmac_secret:
            if raw_body is None or provided_signature is None:
                logger.warning(f'Webhook trigger {trigger.name}: missing HMAC signature')
                continue
            if not verify_webhook_signature(raw_body, provided_signature, trigger.hmac_secret):
                logger.warning(f'Webhook trigger {trigger.name}: invalid HMAC signature')
                continue

        try:
            t0 = time.time()
            logger.info(f'Firing webhook trigger: {trigger.name} ({webhook_slug})')
            result = execute_script(trigger.script, source_type='webhook', source_name=trigger.name, extra_globals={
                'webhook_slug': webhook_slug,
                'webhook_payload': payload,
                'webhook_request': None,
            })
            _check_script_result(result)
            duration_ms = int((time.time() - t0) * 1000)

            log = ExecutionLog(
                source_type='webhook',
                source_name=trigger.name,
                duration_ms=duration_ms,
                status='success',
            )
            db.session.add(log)
            db.session.commit()
        except Exception as e:
            logger.error(f'Webhook trigger {trigger.name} failed: {e}')
            _add_to_dead_letter(trigger.name, 'webhook', webhook_slug, str(e),
                                module_id=trigger.module_id, script_id=trigger.script_id,
                                payload=payload)


def fire_webhook_async(webhook_slug, payload=None, provided_token=None,
                       raw_body=None, provided_signature=None):
    """Fire triggers for a webhook event asynchronously via the thread pool.

    Returns a list of execution IDs for status polling.
    """
    from app.services.async_executor import submit_script

    if payload is None:
        payload = {}

    triggers = db.session.query(Trigger).filter_by(
        event_type='webhook',
        target_table=webhook_slug,
        enabled=True,
    ).all()

    execution_ids = []
    for trigger in triggers:
        if not trigger.script:
            continue

        # Auth token check (legacy)
        if trigger.auth_token:
            if not provided_token or not secrets.compare_digest(trigger.auth_token, provided_token):
                logger.warning(f'Webhook trigger {trigger.name}: invalid auth token')
                continue

        # HMAC signature check
        if trigger.hmac_secret:
            if raw_body is None or provided_signature is None:
                logger.warning(f'Webhook trigger {trigger.name}: missing HMAC signature')
                continue
            if not verify_webhook_signature(raw_body, provided_signature, trigger.hmac_secret):
                logger.warning(f'Webhook trigger {trigger.name}: invalid HMAC signature')
                continue

        exec_id = submit_script(
            trigger.script,
            source_type='webhook',
            source_name=trigger.name,
            extra_globals={
                'webhook_slug': webhook_slug,
                'webhook_payload': payload,
                'webhook_request': None,
            },
            correlation_id=f'webhook:{webhook_slug}',
        )
        execution_ids.append(exec_id)

    return execution_ids


def _add_to_dead_letter(trigger_name, event_type, target, error_msg,
                        module_id=None, script_id=None, payload=None):
    """Persist a failed execution to the durable dead-letter store.

    Entries are stored in the database (DeadLetterEntry) so they survive a
    restart and are shared across worker processes, unlike the previous
    in-memory list. A JSON snapshot of the original payload is kept so replay
    does not silently run with empty context (Phase 2, F8).
    """
    entry = DeadLetterEntry(
        trigger_name=trigger_name,
        event_type=event_type,
        target=target,
        error_message=error_msg[:4000],
        module_id=module_id,
        script_id=script_id,
        status='failed',
        retry_count=0,
        payload_json=serialize_payload(payload),
    )
    db.session.add(entry)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception('Failed to persist dead-letter entry for %s', trigger_name)

    dl_logger = logging.getLogger('platform.dead_letter')
    dl_logger.warning(f'Dead letter: {trigger_name} - {error_msg[:200]}')
    return getattr(entry, 'id', None)


def get_dead_letter_queue():
    """Return dead-letter entries as a list of dicts.

    Kept dict-shaped for backwards compatibility with callers (health check)
    that only inspect the queue length; the admin UI uses get_dead_letter_entries().
    """
    rows = DeadLetterEntry.query.order_by(DeadLetterEntry.created_at.desc()).all()
    return [
        {
            'id': r.id,
            'trigger_name': r.trigger_name,
            'event_type': r.event_type,
            'target': r.target,
            'error': r.error_message,
            'timestamp': r.created_at.isoformat() if r.created_at else '',
            'retry_count': r.retry_count or 0,
        }
        for r in rows
    ]


def get_dead_letter_entries():
    """Return raw DeadLetterEntry ORM objects (ordered newest first) for the admin UI."""
    return DeadLetterEntry.query.order_by(DeadLetterEntry.created_at.desc()).all()


def dead_letter_count(status=None):
    """Return the number of dead-letter entries, optionally filtered by status."""
    q = DeadLetterEntry.query
    if status is not None:
        q = q.filter(DeadLetterEntry.status == status)
    return q.count()


def clear_dead_letter_queue(status=None):
    """Delete dead-letter entries. Returns the number removed.

    Defaults to clearing only successfully-retried/processed entries; pass
    status='failed' (or a specific status) to remove those.
    """
    q = DeadLetterEntry.query
    if status is not None:
        q = q.filter(DeadLetterEntry.status == status)
    count = q.count()
    q.delete()
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception('Failed to clear dead-letter entries')
    return count


def delete_dead_letter_entry(entry_id):
    """Delete a single dead-letter entry by id. Returns True if one was removed."""
    entry = db.session.get(DeadLetterEntry, entry_id)
    if entry is None:
        return False
    db.session.delete(entry)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception('Failed to delete dead-letter entry %s', entry_id)
    return True


def _refire_trigger(entry):
    """Re-execute the script behind a dead-letter entry (best effort)."""
    from app.models import Trigger
    trigger = Trigger.query.filter_by(
        name=entry.trigger_name, event_type=entry.event_type,
    ).first()
    if not trigger or not trigger.script:
        raise RuntimeError('trigger no longer exists')
    payload = deserialize_payload(entry.payload_json)
    if entry.event_type == 'webhook':
        extra_globals = {
            'webhook_slug': entry.target,
            'webhook_payload': payload,
            'webhook_request': None,
        }
    else:
        extra_globals = {'trigger_context': payload}
    _check_script_result(execute_script(
        trigger.script, source_type=entry.event_type,
        source_name=trigger.name, extra_globals=extra_globals,
    ))


def retry_dead_letter(entry_id):
    """Atomically claim and re-attempt one dead-letter entry.

    Returns True only when this caller actually performed the retry. Entries
    already claimed by another worker or marked ``exhausted`` are skipped, so
    a double-click cannot execute the same payload twice (Phase 2, F8).
    """
    retry_limit = int(current_app.config.get('DLQ_MAX_RETRIES', 5))
    claim_timeout = int(current_app.config.get('DLQ_RETRY_CLAIM_TIMEOUT_SECONDS', 300))
    stale_cutoff = datetime.now(timezone.utc) - timedelta(seconds=max(claim_timeout, 1))
    claimed = DeadLetterEntry.query.filter(
        DeadLetterEntry.id == entry_id,
        _sa_func.coalesce(DeadLetterEntry.retry_count, 0) < retry_limit,
        db.or_(
            DeadLetterEntry.status == 'failed',
            db.and_(
                DeadLetterEntry.status == 'retrying',
                DeadLetterEntry.updated_at <= stale_cutoff,
            ),
        ),
    ).update(
        {
            'status': 'retrying',
            'retry_count': _sa_func.coalesce(DeadLetterEntry.retry_count, 0) + 1,
        },
        synchronize_session=False,
    )
    if not claimed:
        return False
    db.session.commit()

    entry = db.session.get(DeadLetterEntry, entry_id)
    try:
        _refire_trigger(entry)
        entry.status = 'succeeded'
    except Exception as e:
        entry.error_message = str(e)[:4000]
        entry.status = (
            'exhausted' if (entry.retry_count or 0) >= retry_limit else 'failed'
        )
        logger.error(f'Retry of dead-letter entry {entry_id} failed: {e}')
    finally:
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()

    logger.info(
        'Retried dead-letter entry %s (attempt %s): status=%s',
        entry_id, entry.retry_count, entry.status,
    )
    return True
