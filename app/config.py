import os
import logging
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy.engine import make_url

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / '.env')


# Placeholder values shipped in example files. These must never be used as a
# real session-signing key (Phase 0 review, S3).
_WEAK_SECRET_KEYS = {
    'change-this-in-production',
    'change-me-in-production',
    'change-this-to-a-random-secure-string',
}


def debug_enabled():
    """Whether APP_DEBUG opts the process into local-development behaviour."""
    return os.environ.get('APP_DEBUG', '').strip().lower() in ('1', 'true', 'yes')


def _resolve_secret_key():
    """Return a usable SECRET_KEY, failing closed unless APP_DEBUG is set.

    A predictable session-signing key lets an attacker forge a cookie with
    ``role=admin``. Logs alone are not enough: deployments must fail to start
    with a missing or known-placeholder key. Local development can opt into
    the old lenient behaviour with ``APP_DEBUG=true``.
    """
    raw = os.environ.get('SECRET_KEY', '').strip()
    if raw and raw.lower() not in _WEAK_SECRET_KEYS:
        return raw

    if debug_enabled():
        logger.warning(
            'SECURITY: SECRET_KEY is missing or a placeholder, but APP_DEBUG=true '
            'allows it for local development only. Never deploy this configuration.'
        )
        return raw or 'change-this-in-production'

    raise RuntimeError(
        'SECRET_KEY is missing or a known placeholder. Generate a strong key '
        'with: python -c "import secrets; print(secrets.token_urlsafe(48))" '
        'and set it in .env (or the container environment) before starting '
        'the application. For local development only, APP_DEBUG=true bypasses '
        'this check.'
    )


class Config:
    """Application configuration.

    Environment-derived values are read when the class is *instantiated*,
    i.e. once per ``create_app()`` call, rather than at module import time.
    Importing ``app`` before setting ``DATABASE_URL`` previously froze the app
    to the repository's ``data.db`` and made test runs depend on import order
    (Phase 0 review, T1).
    """

    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = 'Lax'

    def __init__(self):
        self.SECRET_KEY = _resolve_secret_key()
        raw_db_url = os.environ.get(
            'DATABASE_URL',
            f'sqlite:///{BASE_DIR / "data.db"}'
        )
        try:
            parsed_db_url = make_url(raw_db_url)
            # SQLAlchemy 2.x no longer registers the legacy ``postgres``
            # dialect. Normalize it to the driver we actually package.
            if parsed_db_url.get_backend_name() == 'postgres':
                parsed_db_url = parsed_db_url.set(
                    drivername='postgresql+psycopg2'
                )
            self.SQLALCHEMY_DATABASE_URI = parsed_db_url.render_as_string(
                hide_password=False
            )
        except (TypeError, ValueError):
            self.SQLALCHEMY_DATABASE_URI = raw_db_url
        # Secure cookies by default in production. Plain-HTTP local development
        # opts out via APP_DEBUG=true (or an explicit SESSION_COOKIE_SECURE=false).
        self.SESSION_COOKIE_SECURE = os.environ.get(
            'SESSION_COOKIE_SECURE', 'false' if debug_enabled() else 'true'
        ).lower() == 'true'
        # Max upload size: 16 MB by default. Set MAX_CONTENT_LENGTH env var to
        # override (bytes).
        self.MAX_CONTENT_LENGTH = int(os.environ.get('MAX_CONTENT_LENGTH', '16777216'))
        # Opt-in JSON logging. Disabled by default so local/test output stays
        # human-readable; set STRUCTURED_LOGGING=true in deployments that
        # ship logs to a JSON-aware collector (Phase 2, F7).
        self.STRUCTURED_LOGGING = os.environ.get(
            'STRUCTURED_LOGGING', 'false'
        ).strip().lower() in ('1', 'true', 'yes')
        # Backups are checksummed and carry their Alembic revision. Retention
        # removes old backups; scheduled creation is opt-in (0 disables it).
        self.BACKUP_RETENTION_COUNT = int(
            os.environ.get('BACKUP_RETENTION_COUNT', '10')
        )
        self.BACKUP_AUTO_INTERVAL_MINUTES = int(
            os.environ.get('BACKUP_AUTO_INTERVAL_MINUTES', '0')
        )
        # General request limits for the privileged /__api and /__admin
        # surfaces (Phase 2, F10). These complement, not replace, the stricter
        # per-key and auth/webhook limits. Set 0 to disable a window.
        self.GENERAL_RATE_LIMIT_ENABLED = os.environ.get(
            'GENERAL_RATE_LIMIT_ENABLED', 'true'
        ).strip().lower() in ('1', 'true', 'yes')
        self.API_RATE_LIMIT_PER_MINUTE = int(
            os.environ.get('API_RATE_LIMIT_PER_MINUTE', '300')
        )
        self.API_RATE_LIMIT_PER_HOUR = int(
            os.environ.get('API_RATE_LIMIT_PER_HOUR', '3000')
        )
        self.ADMIN_RATE_LIMIT_PER_MINUTE = int(
            os.environ.get('ADMIN_RATE_LIMIT_PER_MINUTE', '600')
        )
        self.ADMIN_RATE_LIMIT_PER_HOUR = int(
            os.environ.get('ADMIN_RATE_LIMIT_PER_HOUR', '6000')
        )
        # Delivery guarantees (Phase 2, F8). Webhook callers can send
        # X-Idempotency-Key to get exactly-once processing semantics; stale
        # in-flight rows are reclaimed after the timeout. Email is queued
        # durably and flushed by a scheduler job with exponential backoff.
        self.WEBHOOK_IDEMPOTENCY_ENABLED = os.environ.get(
            'WEBHOOK_IDEMPOTENCY_ENABLED', 'true'
        ).strip().lower() in ('1', 'true', 'yes')
        self.WEBHOOK_IDEMPOTENCY_TIMEOUT_SECONDS = int(
            os.environ.get('WEBHOOK_IDEMPOTENCY_TIMEOUT_SECONDS', '300')
        )
        self.WEBHOOK_DELIVERY_RETENTION_HOURS = int(
            os.environ.get('WEBHOOK_DELIVERY_RETENTION_HOURS', '168')
        )
        self.EMAIL_OUTBOX_ENABLED = os.environ.get(
            'EMAIL_OUTBOX_ENABLED', 'true'
        ).strip().lower() in ('1', 'true', 'yes')
        self.EMAIL_OUTBOX_RETRY_LIMIT = int(
            os.environ.get('EMAIL_OUTBOX_RETRY_LIMIT', '5')
        )
        self.EMAIL_OUTBOX_CLAIM_TIMEOUT_SECONDS = int(
            os.environ.get('EMAIL_OUTBOX_CLAIM_TIMEOUT_SECONDS', '300')
        )
        self.DLQ_MAX_RETRIES = int(os.environ.get('DLQ_MAX_RETRIES', '5'))
        self.DLQ_RETRY_CLAIM_TIMEOUT_SECONDS = int(
            os.environ.get('DLQ_RETRY_CLAIM_TIMEOUT_SECONDS', '300')
        )
        # i18n (Phase 2, P3). Catalogs are JSON files under app/translations;
        # an unknown or missing key falls back to the key itself.
        self.DEFAULT_LOCALE = os.environ.get('DEFAULT_LOCALE', 'en').strip().lower()
        self.SUPPORTED_LOCALES = [
            item.strip().lower()
            for item in os.environ.get('SUPPORTED_LOCALES', 'en,es,fr').split(',')
            if item.strip()
        ]
        self.LLAMA_CPP_URL = os.environ.get('LLAMA_CPP_URL', 'http://localhost:8080')
        self.LLAMA_CPP_MODEL = os.environ.get('LLAMA_CPP_MODEL', '')
        self.AI_MAX_TOKENS = int(os.environ.get('AI_MAX_TOKENS', '4096'))
        self.AI_TEMPERATURE = float(os.environ.get('AI_TEMPERATURE', '0.7'))
        # Outbound HTTP from scripts (Phase 1, S8). Private/loopback/link-local
        # destinations are blocked by default; API_ALLOWED_HOSTS can further
        # restrict destinations to an explicit comma-separated host allowlist.
        self.API_ALLOWED_HOSTS = os.environ.get('API_ALLOWED_HOSTS', '')
        self.API_ALLOW_PRIVATE_NETWORKS = os.environ.get(
            'API_ALLOW_PRIVATE_NETWORKS', 'false'
        ).lower() == 'true'
        self.API_ALLOW_INSECURE_SSL = os.environ.get(
            'API_ALLOW_INSECURE_SSL', 'false'
        ).lower() == 'true'
        self.API_MAX_RESPONSE_BYTES = int(
            os.environ.get('API_MAX_RESPONSE_BYTES', str(5 * 1024 * 1024))
        )
        # Webhooks must present a configured token or valid HMAC signature by
        # default. The opt-out exists only to migrate legacy integrations and
        # should be removed once senders are updated (Phase 1, S7).
        self.WEBHOOK_ALLOW_UNAUTHENTICATED = os.environ.get(
            'WEBHOOK_ALLOW_UNAUTHENTICATED', 'false'
        ).lower() == 'true'
        # Global cap on queued/running async executions across all workers.
        # 0 disables the cap; stale rows older than ASYNC_STALE_AFTER_SECONDS
        # are recovered so a dead worker cannot wedge the queue forever.
        self.ASYNC_MAX_CONCURRENT_EXECUTIONS = int(
            os.environ.get('ASYNC_MAX_CONCURRENT_EXECUTIONS', '50')
        )
        self.ASYNC_STALE_AFTER_SECONDS = int(
            os.environ.get('ASYNC_STALE_AFTER_SECONDS', '300')
        )
