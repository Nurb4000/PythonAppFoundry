"""Small dependency-free i18n framework (Phase 2, P3).

Translations live in ``app/translations/<locale>.json``. Locales are selected
from ``?lang=`` (persisted in the session), then the session, then the browser's
``Accept-Language`` header, then ``DEFAULT_LOCALE``. Missing keys fall back to
the key itself in English, so an incomplete catalog never breaks a page.
"""
import json
import logging
from functools import lru_cache
from pathlib import Path

from flask import (
    current_app, g, has_app_context, has_request_context, request, session,
)

logger = logging.getLogger(__name__)

CATALOG_DIR = Path(__file__).resolve().parent.parent / 'translations'
DEFAULT_LOCALE = 'en'
RTL_LOCALES = frozenset({'ar', 'fa', 'he', 'ur'})


def _supported():
    if not has_app_context():
        return (DEFAULT_LOCALE,)
    configured = tuple(current_app.config.get('SUPPORTED_LOCALES') or (DEFAULT_LOCALE,))
    default = str(current_app.config.get('DEFAULT_LOCALE') or DEFAULT_LOCALE).lower()
    if default not in configured:
        configured = (default,) + configured
    return configured


def normalize_locale(value, supported=None):
    """Map a untrusted locale tag to a supported base language safely.

    Only the base language (``es-MX`` -> ``es``) is used to locate a catalog,
    so a crafted value can never become a filesystem path.
    """
    supported = tuple(supported or _supported())
    if not isinstance(value, str):
        return None
    base = value.strip().lower().replace('_', '-').split('-', 1)[0]
    if not base or len(base) > 8 or not base.isalpha():
        return None
    return base if base in supported else None


@lru_cache(maxsize=64)
def _load_catalog(locale):
    """Load and cache one vetted catalog. Missing files yield an empty dict."""
    path = CATALOG_DIR / f'{locale}.json'
    if not path.is_file():
        logger.warning('Translation catalog missing: %s', path)
        return {}
    try:
        with path.open(encoding='utf-8') as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        logger.exception('Could not load translation catalog %s', path)
        return {}


def get_locale():
    """Return the locale for this request, or the default outside one."""
    if not has_request_context():
        default = DEFAULT_LOCALE
        if has_app_context():
            default = str(current_app.config.get('DEFAULT_LOCALE') or default).lower()
        return default
    return getattr(g, '_locale', None) or (
        str(current_app.config.get('DEFAULT_LOCALE') or DEFAULT_LOCALE).lower()
    )


def get_text_direction():
    return 'rtl' if get_locale() in RTL_LOCALES else 'ltr'


def text(key, **variables):
    """Translate ``key`` and substitute ``{variables}`` when provided."""
    locale = get_locale()
    message = _load_catalog(locale).get(key)
    if message is None and locale != DEFAULT_LOCALE:
        message = _load_catalog(DEFAULT_LOCALE).get(key)
    if message is None:
        message = key
    if variables:
        try:
            return str(message).format(**variables)
        except (KeyError, IndexError, ValueError):
            return str(message)
    return str(message)


# Short alias for templates (``{{ t('Log In') }}``).
t = text


def select_locale():
    """Before-request hook: select and remember the request locale."""
    supported = _supported()
    requested = request.args.get('lang')
    normalized = normalize_locale(requested, supported)
    if normalized:
        session['locale'] = normalized

    if not normalized:
        stored = session.get('locale')
        normalized = normalize_locale(stored, supported) if stored else None
    if not normalized:
        normalized = request.accept_languages.best_match(supported) or str(
            current_app.config.get('DEFAULT_LOCALE') or DEFAULT_LOCALE
        ).lower()

    g._locale = normalize_locale(normalized, supported) or str(
        current_app.config.get('DEFAULT_LOCALE') or DEFAULT_LOCALE
    ).lower()
    g._text_direction = get_text_direction()


def init_i18n(app):
    """Register i18n request hooks and template globals on ``app``."""
    app.before_request(select_locale)

    @app.context_processor
    def inject_i18n():
        return {
            't': text,
            'get_locale': get_locale,
            'get_text_direction': get_text_direction,
            'supported_locales': _supported,
        }
