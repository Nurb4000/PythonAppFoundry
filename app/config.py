import os
import logging
from pathlib import Path

from dotenv import load_dotenv

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / '.env')


def _validate_config():
    """Warn about insecure default configuration values."""
    secret_key = os.environ.get('SECRET_KEY', '')
    if not secret_key or secret_key == 'change-this-in-production':
        logger.warning(
            'SECURITY: SECRET_KEY is using the default value. '
            'Set a strong random SECRET_KEY in your .env file for production.'
        )

    db_url = os.environ.get('DATABASE_URL', '')
    if not db_url:
        logger.info('Using default SQLite database at data.db')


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
        _validate_config()

        self.SECRET_KEY = os.environ.get('SECRET_KEY', 'change-this-in-production')
        self.SQLALCHEMY_DATABASE_URI = os.environ.get(
            'DATABASE_URL',
            f'sqlite:///{BASE_DIR / "data.db"}'
        )
        # Secure flag: cookies only sent over HTTPS. Off by default so the app
        # is usable over plain HTTP in local dev; set SESSION_COOKIE_SECURE=true
        # in production (or behind a TLS-terminating proxy) to enforce
        # HTTPS-only session cookies.
        self.SESSION_COOKIE_SECURE = os.environ.get(
            'SESSION_COOKIE_SECURE', 'false'
        ).lower() == 'true'
        # Max upload size: 16 MB by default. Set MAX_CONTENT_LENGTH env var to
        # override (bytes).
        self.MAX_CONTENT_LENGTH = int(os.environ.get('MAX_CONTENT_LENGTH', '16777216'))
        self.LLAMA_CPP_URL = os.environ.get('LLAMA_CPP_URL', 'http://localhost:8080')
        self.LLAMA_CPP_MODEL = os.environ.get('LLAMA_CPP_MODEL', '')
        self.AI_MAX_TOKENS = int(os.environ.get('AI_MAX_TOKENS', '4096'))
        self.AI_TEMPERATURE = float(os.environ.get('AI_TEMPERATURE', '0.7'))
