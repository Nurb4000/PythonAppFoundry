"""DB-backed rate limiter with graceful in-memory fallback.

Replaces the previous pure in-memory implementation so that rate limits are
enforced consistently across multiple Gunicorn workers / Docker replicas.
When the database is temporarily unavailable the limiter falls back to
in-memory tracking (same behaviour as before) and logs a warning.
"""
import logging
import threading
import time
from collections import defaultdict

from sqlalchemy import text

logger = logging.getLogger(__name__)

# Guards the in-memory fallback dicts within a process. Cross-process safety
# is provided by the database's write lock in atomic_check_and_record().
_fallback_lock = threading.RLock()


def _serialize_key(session, key):
    """Take a transaction-scoped advisory lock on PostgreSQL if supported.

    SQLite serialises writers itself; other backends are best-effort.
    """
    try:
        if session.bind.dialect.name == 'postgresql':
            session.execute(
                text('SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))'),
                {'key': key},
            )
    except Exception as exc:  # pragma: no cover - backend-specific
        logger.debug('Could not take rate-limit advisory lock: %s', exc)


def atomic_check_and_record(key, windows, commit=True):
    """Atomically check all windows and record one attempt if allowed.

    ``windows`` is a sequence of ``(seconds, max_attempts)`` pairs. A zero
    ``max_attempts`` means unlimited. The count-and-insert happens in a single
    SQL statement so concurrent workers cannot all observe a free slot and
    then insert (Phase 1, C9). Counters are scoped to the active tenant so one
    organization cannot exhaust another organization's budget (F2).

    Returns ``(limited, remaining_seconds)``. Raises on database errors so
    callers can decide whether to fail closed or use a fallback.
    """
    from app import db as _db
    from app.services.tenant import get_current_tenant_id

    now = time.time()
    tenant_id = get_current_tenant_id()
    session = _db.session
    try:
        _serialize_key(session, key)

        windows = [(int(seconds), int(maximum)) for seconds, maximum in windows
                   if seconds and maximum]
        if windows:
            keep_for = max(seconds for seconds, _ in windows)
            session.execute(
                text('DELETE FROM rate_limit_attempts '
                     'WHERE key = :key AND tenant_id = :tenant_id '
                     'AND timestamp <= :cutoff'),
                {'key': key, 'tenant_id': tenant_id, 'cutoff': now - keep_for},
            )

        clauses = []
        params = {'key': key, 'now': now, 'tenant_id': tenant_id}
        for index, (seconds, maximum) in enumerate(windows):
            clauses.append(
                f'(SELECT COUNT(*) FROM rate_limit_attempts '
                f'WHERE key = :key AND tenant_id = :tenant_id '
                f'AND timestamp > :cutoff_{index}) < :max_{index}'
            )
            params[f'cutoff_{index}'] = now - seconds
            params[f'max_{index}'] = maximum
        where_clause = ' AND '.join(clauses) if clauses else '1=1'

        result = session.execute(
            text(f'INSERT INTO rate_limit_attempts (key, timestamp, tenant_id) '
                 f'SELECT :key, :now, :tenant_id WHERE {where_clause}'),
            params,
        )
        if result.rowcount:
            if commit:
                session.commit()
            return False, 0

        # Find the window that rejected the request for a useful retry hint.
        remaining = 0.0
        for seconds, maximum in windows:
            count = session.execute(
                text('SELECT COUNT(*) FROM rate_limit_attempts '
                     'WHERE key = :key AND tenant_id = :tenant_id '
                     'AND timestamp > :cutoff'),
                {'key': key, 'tenant_id': tenant_id, 'cutoff': now - seconds},
            ).scalar()
            if count >= maximum:
                oldest = session.execute(
                    text('SELECT MIN(timestamp) FROM rate_limit_attempts '
                         'WHERE key = :key AND tenant_id = :tenant_id '
                         'AND timestamp > :cutoff'),
                    {'key': key, 'tenant_id': tenant_id, 'cutoff': now - seconds},
                ).scalar()
                remaining = max(remaining, seconds - (now - oldest) if oldest else seconds)
        if commit:
            session.commit()
        return True, max(0, remaining)
    except Exception:
        session.rollback()
        raise


class SimpleRateLimiter:
    """Rate limiter for auth endpoints with DB persistence.

    Parameters
    ----------
    max_attempts : int
        Maximum number of attempts allowed within the window.
    window_seconds : int
        Time window in seconds.
    """

    def __init__(self, max_attempts=5, window_seconds=300):
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        # In-memory fallback (used when DB is unavailable)
        self._fallback = defaultdict(list)

    def _check_db(self, key):
        """Check rate limit against the database (atomic check-and-insert)."""
        from app import db as _db

        try:
            limited, remaining = atomic_check_and_record(
                key, [(self.window_seconds, self.max_attempts)]
            )
            return limited, remaining
        except Exception as e:
            logger.warning(f'DB rate limiter fallback for "{key}": {e}')
            try:
                _db.session.rollback()
            except Exception:
                pass
            # Fall through to in-memory fallback
            return None, None

    def is_rate_limited(self, key):
        """Check if the given key is rate limited.

        Returns
        -------
        tuple[bool, float | int]
            (is_limited, remaining_seconds_or_0)
        """
        now = time.time()

        # Try DB first
        limited, remaining = self._check_db(key)
        if limited is not None:
            return limited, remaining

        # In-memory fallback (locked: concurrent threads shared this dict)
        with _fallback_lock:
            self._fallback[key] = [
                t for t in self._fallback[key] if now - t < self.window_seconds
            ]

            if len(self._fallback[key]) >= self.max_attempts:
                return True, self.window_seconds - (now - self._fallback[key][0])

            self._fallback[key].append(now)
        return False, 0

    def reset(self, key):
        """Reset rate limit for a key."""
        # Reset in-memory fallback
        with _fallback_lock:
            self._fallback[key] = []

        # Reset in DB
        try:
            from app import db as _db
            from sqlalchemy import text
            from app.services.tenant import get_current_tenant_id
            _db.session.execute(
                text('DELETE FROM rate_limit_attempts '
                     'WHERE key = :key AND tenant_id = :tenant_id'),
                {'key': key, 'tenant_id': get_current_tenant_id()},
            )
            _db.session.commit()
        except Exception as e:
            logger.debug(f'DB rate limiter reset for "{key}": {e}')


class WebhookRateLimiter:
    """Rate limiter for webhook endpoints with DB persistence.

    Enforces both per-minute and per-hour limits.

    Parameters
    ----------
    max_per_minute : int
        Maximum calls allowed per minute.
    max_per_hour : int
        Maximum calls allowed per hour.
    """

    def __init__(self, max_per_minute=30, max_per_hour=600):
        self.max_per_minute = max_per_minute
        self.max_per_hour = max_per_hour
        # In-memory fallback
        self._fallback_recent = defaultdict(list)
        self._fallback_hourly = defaultdict(list)

    def _check_db(self, key):
        """Check webhook rate limit against the database (atomic)."""
        from app import db as _db

        try:
            limited, _ = atomic_check_and_record(key, [
                (60, self.max_per_minute),
                (3600, self.max_per_hour),
            ])
            if limited:
                now = time.time()
                from app.services.tenant import get_current_tenant_id
                minute_count = _db.session.execute(
                    text('SELECT COUNT(*) FROM rate_limit_attempts '
                         'WHERE key = :key AND tenant_id = :tenant_id '
                         'AND timestamp > :cutoff'),
                    {
                        'key': key,
                        'tenant_id': get_current_tenant_id(),
                        'cutoff': now - 60,
                    },
                ).scalar()
                if minute_count >= self.max_per_minute:
                    return True, 'Too many webhook calls per minute. Try again later.'
                return True, 'Too many webhook calls per hour. Try again later.'
            return False, ''
        except Exception as e:
            logger.warning(f'DB webhook rate limiter fallback for "{key}": {e}')
            try:
                _db.session.rollback()
            except Exception:
                pass
            return None, None

    def is_rate_limited(self, key):
        """Check if the given webhook key is rate limited.

        Returns
        -------
        tuple[bool, str]
            (is_limited, message_or_empty_string)
        """
        now = time.time()

        # Try DB first
        limited, msg = self._check_db(key)
        if limited is not None:
            return limited, msg

        # In-memory fallback (locked: concurrent threads shared these dicts)
        with _fallback_lock:
            self._fallback_recent[key] = [
                t for t in self._fallback_recent[key] if now - t < 60
            ]
            self._fallback_hourly[key] = [
                t for t in self._fallback_hourly[key] if now - t < 3600
            ]

            if len(self._fallback_recent[key]) >= self.max_per_minute:
                return True, 'Too many webhook calls per minute. Try again later.'
            if len(self._fallback_hourly[key]) >= self.max_per_hour:
                return True, 'Too many webhook calls per hour. Try again later.'

            self._fallback_recent[key].append(now)
            self._fallback_hourly[key].append(now)
        return False, ''


class GeneralRateLimiter:
    """Broad per-principal request limits for privileged HTTP surfaces (F10).

    Authentication endpoints already have their own limits and every API key
    carries per-key windows. This limiter closes the remaining gap: a general
    ceiling for ``/__api`` and ``/__admin`` requests, keyed by authenticated
    user when available and by client IP otherwise. Enforcement uses the same
    atomic DB check as the other limiters, so Gunicorn workers and replicas
    share one budget.
    """

    def __init__(self, scope, minute_config_key, hour_config_key):
        self.scope = scope
        self.minute_config_key = minute_config_key
        self.hour_config_key = hour_config_key

    def _identity(self):
        from flask import request
        from flask_login import current_user

        try:
            if current_user.is_authenticated:
                return f'user:{current_user.id}'
        except Exception:
            pass
        return f'ip:{request.remote_addr or "unknown"}'

    def evaluate(self):
        """Return ``(limited, retry_after, identity)`` or ``None`` if disabled.

        A database failure fails open (with a warning) for these general
        ceilings; the security-critical auth, webhook, and per-key limits
        remain independently enforced.
        """
        from flask import current_app

        if not current_app.config.get('GENERAL_RATE_LIMIT_ENABLED', True):
            return None

        identity = self._identity()
        key = f'general:{self.scope}:{identity}'
        windows = [
            (60, int(current_app.config.get(self.minute_config_key, 0) or 0)),
            (3600, int(current_app.config.get(self.hour_config_key, 0) or 0)),
        ]
        if not any(maximum > 0 for _, maximum in windows):
            return None
        try:
            limited, remaining = atomic_check_and_record(key, windows)
        except Exception as exc:
            logger.warning('General rate-limit check failed for %s: %s', key, exc)
            db_session = current_app.extensions.get('sqlalchemy')
            if db_session is not None:
                try:
                    db_session.session.rollback()
                except Exception:
                    pass
            return None
        return limited, max(1, int(remaining or 0) + 1), identity


def enforce_general_limit(limiter, audit_scope):
    """Blueprint ``before_request`` helper; return a 429 response when limited."""
    result = limiter.evaluate()
    if not result or not result[0]:
        return None

    _, retry_after, identity = result
    from flask import jsonify

    from app.services.audit import log_event
    log_event(
        'rate_limit_exceeded', 'access',
        details=f'scope={audit_scope}; identity={identity}; retry_after={retry_after}',
    )
    response = jsonify({'error': 'Too many requests', 'retry_after': retry_after})
    response.status_code = 429
    response.headers['Retry-After'] = str(retry_after)
    return response


# Module-level singleton instances (backwards-compatible imports)
_rate_limiter = SimpleRateLimiter(max_attempts=5, window_seconds=300)
_webhook_limiter = WebhookRateLimiter(max_per_minute=30, max_per_hour=600)
general_api_limiter = GeneralRateLimiter(
    'api', 'API_RATE_LIMIT_PER_MINUTE', 'API_RATE_LIMIT_PER_HOUR'
)
general_admin_limiter = GeneralRateLimiter(
    'admin', 'ADMIN_RATE_LIMIT_PER_MINUTE', 'ADMIN_RATE_LIMIT_PER_HOUR'
)
