"""Delivery guarantees for webhooks, email, and dead-letter replay (F8).

All state lives in the database so guarantees hold across Gunicorn workers and
restarts:

- webhook idempotency ledger keyed by ``(slug, X-Idempotency-Key)``;
- durable email outbox with at-least-once delivery and exponential backoff;
- dead-letter payload snapshots so a replay uses the original context.
"""
import json
import logging
from datetime import datetime, timedelta, timezone

from flask import current_app
from sqlalchemy.exc import IntegrityError

from app import db
from app.models import EmailOutbox, WebhookDelivery

logger = logging.getLogger(__name__)


def _now():
    return datetime.now(timezone.utc)


def serialize_payload(payload):
    """Return a bounded JSON snapshot of a webhook payload or trigger context."""
    if not payload:
        return None
    try:
        return json.dumps(payload, default=str)[:8000]
    except (TypeError, ValueError):
        return None


def deserialize_payload(payload_json):
    """Restore a dead-letter payload snapshot, or an empty dict."""
    if not payload_json:
        return {}
    try:
        value = json.loads(payload_json)
        return value if isinstance(value, dict) else {}
    except (TypeError, ValueError):
        return {}


def claim_webhook_delivery(slug, key):
    """Claim an idempotency key.

    Returns ``(delivery, replayed)``:

    * ``(entry, True)`` — key already completed, replay its saved response;
    * ``(entry, False)`` — newly claimed, caller must execute and complete it;
    * ``(None, False)`` — another worker is still processing this key.
    """
    if not key:
        return None, False

    key = str(key)[:200]
    existing = WebhookDelivery.query.filter_by(
        webhook_slug=slug, idempotency_key=key,
    ).first()
    if existing is not None:
        if existing.status == 'completed':
            return existing, True
        timeout = int(current_app.config.get(
            'WEBHOOK_IDEMPOTENCY_TIMEOUT_SECONDS', 300
        ))
        cutoff = _now() - timedelta(seconds=max(timeout, 1))
        # Only the worker that wins this conditional update may reclaim a
        # delivery abandoned by a crashed process.
        reclaimed = WebhookDelivery.query.filter(
            WebhookDelivery.id == existing.id,
            WebhookDelivery.status == 'processing',
            WebhookDelivery.created_at <= cutoff,
        ).update(
            {'created_at': _now(), 'response_status': None, 'response_body': None},
            synchronize_session=False,
        )
        db.session.commit()
        if reclaimed:
            return existing, False
        return None, False

    delivery = WebhookDelivery(
        webhook_slug=slug,
        idempotency_key=key,
        status='processing',
        created_at=_now(),
    )
    db.session.add(delivery)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        # A concurrent worker inserted the same key while we were committing.
        raced = WebhookDelivery.query.filter_by(
            webhook_slug=slug, idempotency_key=key,
        ).first()
        if raced is not None and raced.status == 'completed':
            return raced, True
        return None, False
    return delivery, False


def complete_webhook_delivery(delivery, response):
    """Persist the response so later deliveries with the same key replay it."""
    if delivery is None:
        return
    delivery.status = 'completed'
    delivery.response_status = int(response.status_code)
    delivery.response_body = response.get_data(as_text=True)
    delivery.completed_at = _now()
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception('Could not complete webhook delivery %s', delivery.id)


def purge_webhook_deliveries():
    """Remove completed ledger rows older than the retention window."""
    hours = int(current_app.config.get('WEBHOOK_DELIVERY_RETENTION_HOURS', 168))
    if hours <= 0:
        return 0
    cutoff = _now() - timedelta(hours=hours)
    deleted = WebhookDelivery.query.filter(
        WebhookDelivery.status == 'completed',
        WebhookDelivery.created_at <= cutoff,
    ).delete(synchronize_session=False)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception('Could not purge old webhook deliveries')
        return 0
    return deleted


def enqueue_email(to, subject, body, html=False):
    """Queue an email for durable background delivery."""
    entry = EmailOutbox(
        to_address=str(to),
        subject=str(subject)[:300],
        body=str(body),
        html=bool(html),
        status='queued',
        attempts=0,
        created_at=_now(),
    )
    db.session.add(entry)
    db.session.commit()
    return entry


def flush_email_outbox(limit=50):
    """Deliver due email rows with per-entry claims and exponential backoff.

    Returns ``(sent, failed)`` counts. A row that exhausts its retry limit is
    marked ``exhausted`` rather than retried forever. A worker that dies after
    claiming a row leaves a ``sending`` lease, which becomes claimable again
    after ``EMAIL_OUTBOX_CLAIM_TIMEOUT_SECONDS``.
    """
    from app.services.script_runner import _send_smtp_email

    now = _now()
    retry_limit = int(current_app.config.get('EMAIL_OUTBOX_RETRY_LIMIT', 5))
    timeout = int(current_app.config.get('EMAIL_OUTBOX_CLAIM_TIMEOUT_SECONDS', 300))
    lease_until = now + timedelta(seconds=max(timeout, 1))

    def claimable():
        return db.or_(
            EmailOutbox.status.in_(('queued', 'failed')),
            db.and_(
                EmailOutbox.status == 'sending',
                EmailOutbox.next_attempt_at <= now,
            ),
        )

    candidates = EmailOutbox.query.filter(
        claimable(),
        db.or_(
            EmailOutbox.next_attempt_at.is_(None),
            EmailOutbox.next_attempt_at <= now,
        ),
    ).order_by(EmailOutbox.created_at.asc()).limit(limit).all()

    sent = failed = 0
    for entry in candidates:
        claimed = EmailOutbox.query.filter(
            EmailOutbox.id == entry.id,
            claimable(),
        ).update(
            {'status': 'sending', 'next_attempt_at': lease_until},
            synchronize_session=False,
        )
        if not claimed:
            continue
        db.session.commit()

        try:
            _send_smtp_email(
                entry.to_address, entry.subject, entry.body, entry.html
            )
            entry.status = 'sent'
            entry.next_attempt_at = None
            entry.sent_at = _now()
            entry.last_error = None
            sent += 1
        except Exception as exc:
            entry.attempts = (entry.attempts or 0) + 1
            entry.last_error = str(exc)[:1000]
            if entry.attempts >= retry_limit:
                entry.status = 'exhausted'
                entry.next_attempt_at = None
            else:
                entry.status = 'failed'
                backoff = min(3600, 60 * (2 ** min(entry.attempts, 6)))
                entry.next_attempt_at = _now() + timedelta(seconds=backoff)
            failed += 1
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            logger.exception('Could not update email outbox row %s', entry.id)
    return sent, failed
