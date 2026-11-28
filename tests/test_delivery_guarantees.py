"""F8: webhook idempotency, durable email outbox, and faithful DLQ replay."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from app import db
from app.models import DeadLetterEntry, EmailOutbox, Trigger, WebhookDelivery


def _past(hours=0, seconds=0):
    return datetime.now(timezone.utc) - timedelta(hours=hours, seconds=seconds)


@pytest.mark.usefixtures('clean_db')
class TestWebhookIdempotency:
    def test_same_key_replays_original_response_without_refiring(
            self, app, client, monkeypatch):
        from app.services import triggers

        fired = []

        def fake_fire(slug, payload=None, **kwargs):
            fired.append((slug, payload))

        monkeypatch.setattr(triggers, 'fire_webhook', fake_fire)
        monkeypatch.setitem(app.config, 'WEBHOOK_ALLOW_UNAUTHENTICATED', True)

        first = client.post(
            '/__api/webhook/idempotent-hook',
            json={'order': 7},
            headers={'X-Idempotency-Key': 'order-7'},
        )
        second = client.post(
            '/__api/webhook/idempotent-hook',
            json={'order': 7},
            headers={'X-Idempotency-Key': 'order-7'},
        )

        assert first.status_code == 200
        assert second.status_code == 200
        assert second.headers.get('Idempotent-Replay') == 'true'
        assert second.get_json() == first.get_json()
        assert fired == [('idempotent-hook', {'order': 7})]

        with app.app_context():
            row = WebhookDelivery.query.filter_by(
                webhook_slug='idempotent-hook', idempotency_key='order-7',
            ).one()
        assert row.status == 'completed'
        assert row.response_status == 200

    def test_distinct_keys_fire_separately(self, app, client, monkeypatch):
        from app.services import triggers

        fired = []
        monkeypatch.setattr(
            triggers, 'fire_webhook',
            lambda slug, payload=None, **kwargs: fired.append(slug),
        )
        monkeypatch.setitem(app.config, 'WEBHOOK_ALLOW_UNAUTHENTICATED', True)

        for key in ('key-a', 'key-b'):
            assert client.post(
                '/__api/webhook/multi-hook', json={},
                headers={'X-Idempotency-Key': key},
            ).status_code == 200
        assert fired == ['multi-hook', 'multi-hook']

    def test_in_flight_delivery_returns_conflict(self, app, client, app_context,
                                                 monkeypatch):
        monkeypatch.setitem(app.config, 'WEBHOOK_ALLOW_UNAUTHENTICATED', True)
        db.session.add(WebhookDelivery(
            webhook_slug='busy-hook', idempotency_key='busy-key',
            status='processing', created_at=datetime.now(timezone.utc),
        ))
        db.session.commit()

        resp = client.post(
            '/__api/webhook/busy-hook', json={},
            headers={'X-Idempotency-Key': 'busy-key'},
        )
        assert resp.status_code == 409

    def test_stale_in_flight_delivery_is_reclaimed(self, app, client, app_context,
                                                   monkeypatch):
        from app.services import triggers

        monkeypatch.setattr(
            triggers, 'fire_webhook',
            lambda slug, payload=None, **kwargs: None,
        )
        monkeypatch.setitem(app.config, 'WEBHOOK_ALLOW_UNAUTHENTICATED', True)
        db.session.add(WebhookDelivery(
            webhook_slug='stale-hook', idempotency_key='stale-key',
            status='processing', created_at=_past(hours=1),
        ))
        db.session.commit()

        assert client.post(
            '/__api/webhook/stale-hook', json={},
            headers={'X-Idempotency-Key': 'stale-key'},
        ).status_code == 200
        row = WebhookDelivery.query.filter_by(idempotency_key='stale-key').one()
        assert row.status == 'completed'

    def test_idempotency_can_be_disabled(self, app, client, monkeypatch):
        from app.services import triggers

        fired = []
        monkeypatch.setattr(
            triggers, 'fire_webhook',
            lambda slug, payload=None, **kwargs: fired.append(slug),
        )
        monkeypatch.setitem(app.config, 'WEBHOOK_ALLOW_UNAUTHENTICATED', True)
        monkeypatch.setitem(app.config, 'WEBHOOK_IDEMPOTENCY_ENABLED', False)

        for _ in range(2):
            assert client.post(
                '/__api/webhook/no-idem', json={},
                headers={'X-Idempotency-Key': 'same-key'},
            ).status_code == 200
        assert len(fired) == 2

    def test_purge_removes_only_old_completed_rows(self, app, app_context):
        from app.services.delivery import purge_webhook_deliveries

        db.session.add_all([
            WebhookDelivery(
                webhook_slug='h', idempotency_key='old', status='completed',
                created_at=_past(hours=200),
            ),
            WebhookDelivery(
                webhook_slug='h', idempotency_key='recent', status='completed',
                created_at=datetime.now(timezone.utc),
            ),
            WebhookDelivery(
                webhook_slug='h', idempotency_key='stuck', status='processing',
                created_at=_past(hours=200),
            ),
        ])
        db.session.commit()

        assert purge_webhook_deliveries() == 1
        assert [r.idempotency_key for r in WebhookDelivery.query.all()] == [
            'recent', 'stuck',
        ]


@pytest.mark.usefixtures('clean_db')
class TestEmailOutbox:
    def test_send_email_enqueues_instead_of_blocking(self, app, app_context):
        from app.services.script_runner import _send_email

        entry = _send_email('ops@example.com', 'Subject', 'Body', html=True)
        assert entry.id is not None
        assert entry.to_address == 'ops@example.com'
        assert entry.subject == 'Subject'
        assert entry.html is True
        assert entry.status == 'queued'
        assert EmailOutbox.query.count() == 1

    def test_outbox_can_be_disabled(self, app, app_context, monkeypatch):
        from app.services import script_runner

        sent = []
        monkeypatch.setitem(app.config, 'EMAIL_OUTBOX_ENABLED', False)
        monkeypatch.setattr(
            script_runner, '_send_smtp_email',
            lambda to, subject, body, html=False: sent.append(to),
        )
        script_runner._send_email('direct@example.com', 'S', 'B')
        assert sent == ['direct@example.com']
        assert EmailOutbox.query.count() == 0

    def test_flush_marks_successful_deliveries(self, app, app_context, monkeypatch):
        from app.services import script_runner
        from app.services.delivery import enqueue_email, flush_email_outbox

        delivered = []
        monkeypatch.setattr(
            script_runner, '_send_smtp_email',
            lambda to, subject, body, html=False: delivered.append(to),
        )
        enqueue_email('a@example.com', 'A', 'body')
        enqueue_email('b@example.com', 'B', 'body')

        assert flush_email_outbox() == (2, 0)
        assert delivered == ['a@example.com', 'b@example.com']
        assert [row.status for row in EmailOutbox.query.all()] == ['sent', 'sent']

    def test_stale_sending_lease_is_reclaimed(self, app, app_context, monkeypatch):
        from app.services import script_runner
        from app.services.delivery import flush_email_outbox

        delivered = []
        monkeypatch.setattr(
            script_runner, '_send_smtp_email',
            lambda to, subject, body, html=False: delivered.append(to),
        )
        stale = EmailOutbox(
            to_address='stale@example.com', subject='S', body='B',
            status='sending', next_attempt_at=_past(seconds=30),
        )
        fresh = EmailOutbox(
            to_address='fresh@example.com', subject='S', body='B',
            status='sending',
            next_attempt_at=datetime.now(timezone.utc) + timedelta(hours=1),
        )
        db.session.add_all([stale, fresh])
        db.session.commit()

        assert flush_email_outbox() == (1, 0)
        assert delivered == ['stale@example.com']
        db.session.refresh(stale)
        db.session.refresh(fresh)
        assert stale.status == 'sent'
        assert fresh.status == 'sending'

    def test_flush_applies_backoff_and_retry_limit(self, app, app_context, monkeypatch):
        from app.services import script_runner
        from app.services.delivery import enqueue_email, flush_email_outbox

        def fail(*args, **kwargs):
            raise RuntimeError('smtp down')

        monkeypatch.setattr(script_runner, '_send_smtp_email', fail)
        monkeypatch.setitem(app.config, 'EMAIL_OUTBOX_RETRY_LIMIT', 2)
        entry = enqueue_email('fail@example.com', 'F', 'body')

        assert flush_email_outbox() == (0, 1)
        db.session.refresh(entry)
        assert entry.status == 'failed'
        assert entry.attempts == 1
        assert entry.next_attempt_at is not None

        entry.next_attempt_at = _past(seconds=1)
        db.session.commit()
        assert flush_email_outbox() == (0, 1)
        db.session.refresh(entry)
        assert entry.status == 'exhausted'
        assert entry.attempts == 2
        assert flush_email_outbox() == (0, 0)


@pytest.mark.usefixtures('clean_db')
class TestDeadLetterReplay:
    def test_replay_uses_original_payload(
            self, app, app_context, monkeypatch, sample_script):
        from app.services import triggers

        seen = {}

        def fake_execute(script, source_type=None, source_name=None,
                         extra_globals=None):
            seen.update(extra_globals or {})
            return 'ok'

        monkeypatch.setattr(triggers, 'execute_script', fake_execute)
        db.session.add(Trigger(
            module_id=sample_script.module_id,
            name='replay-trigger', script=sample_script,
            event_type='webhook', target_table='replay-hook', enabled=True,
        ))
        db.session.commit()
        entry = DeadLetterEntry(
            trigger_name='replay-trigger', event_type='webhook',
            target='replay-hook', error_message='boom', status='failed',
            payload_json=json.dumps({'order': 42}),
        )
        db.session.add(entry)
        db.session.commit()

        assert triggers.retry_dead_letter(entry.id) is True
        assert seen['webhook_payload'] == {'order': 42}
        db.session.refresh(entry)
        assert entry.status == 'succeeded'
        assert entry.retry_count == 1

    def test_concurrent_retry_is_rejected(self, app, app_context):
        from app.services import triggers

        entry = DeadLetterEntry(
            trigger_name='busy', event_type='webhook', target='h',
            error_message='boom', status='retrying', retry_count=1,
        )
        db.session.add(entry)
        db.session.commit()
        assert triggers.retry_dead_letter(entry.id) is False

    def test_exhausted_entry_is_not_retried(self, app, app_context, monkeypatch):
        from app.services import triggers

        monkeypatch.setitem(app.config, 'DLQ_MAX_RETRIES', 1)
        entry = DeadLetterEntry(
            trigger_name='old', event_type='webhook', target='h',
            error_message='boom', status='failed', retry_count=1,
        )
        db.session.add(entry)
        db.session.commit()
        assert triggers.retry_dead_letter(entry.id) is False

    def test_payload_snapshot_is_bounded(self):
        from app.services.delivery import deserialize_payload, serialize_payload

        raw = serialize_payload({'blob': 'x' * 20000})
        assert raw is not None
        assert len(raw) <= 8000
        assert deserialize_payload(raw) == {}
