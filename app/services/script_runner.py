from app.models import Setting, ExecutionLog
from app import db
from app.services.template_renderer import render_db_template, render_script_template
from app.models import DynamicModel
from sqlalchemy import Integer, String, DateTime, Text, Boolean, Float, Column
from datetime import datetime, timezone
from flask_login import current_user
from flask import request, redirect, url_for, flash, get_flashed_messages, jsonify as flask_jsonify
import logging
import re
import json
import signal
import sys
import threading
import time
import traceback
import smtplib
import urllib.request
from email.mime.text import MIMEText
from io import StringIO

from markupsafe import escape

from sqlalchemy import event as _sql_event

logger = logging.getLogger(__name__)


# ── Script trust model (Phase 1, S2) ─────────────────────────────────────────
# Scripts are *untrusted*: they are authored in the admin UI, imported from
# bundles, and executed by public routes and webhooks. They get a restricted
# builtins dict, a restricted import hook, and an AST check that rejects
# reflection (dunder traversal, type/eval/exec, frame walking). Work that needs
# real Python privileges belongs outside this runner, not behind a weaker
# "sandbox" flag.
BLOCKED_MODULES = {
    'os', 'subprocess', 'sys', 'importlib', 'pkg_resources',
    'ctypes', 'socket', 'http', 'urllib', 'requests',
    'shutil', 'tempfile', 'pickle', 'marshal', 'codecs',
    'threading', 'multiprocessing', 'signal',
    # Ways to recover the real builtins or execute arbitrary code:
    'builtins', 'inspect', 'gc', 'code', 'codeop', 'runpy',
    'traceback', 'pdb', 'bdb', 'site', 'pty', 'commands',
}
_FORBIDDEN_CALLS = {
    'eval', 'exec', 'compile', 'getattr', 'setattr', 'delattr', 'vars', 'dir',
    'type', 'object', 'breakpoint', 'help', 'open', 'memoryview',
}


def _validate_script_source(source, name='script'):
    """Reject reflection and dangerous imports before compiling a script."""
    import ast

    try:
        tree = ast.parse(source, f'<script:{name}>')
    except SyntaxError:
        return  # compile() below reports syntax errors as usual

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr.startswith('_'):
            raise PermissionError(
                f'Private/dunder attribute "{node.attr}" is not permitted in scripts'
            )
        if isinstance(node, ast.Name) and node.id.startswith('__'):
            raise PermissionError(
                f'Dunder name "{node.id}" is not permitted in scripts'
            )
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in _FORBIDDEN_CALLS:
                raise PermissionError(
                    f'Call to "{node.func.id}" is not permitted in scripts'
                )
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names]
            if isinstance(node, ast.ImportFrom) and node.module:
                names.append(node.module)
            for module in names:
                root = module.split('.')[0]
                if root in BLOCKED_MODULES or root.startswith('_'):
                    raise ImportError(
                        f'Module "{module}" is blocked for security reasons'
                    )


# Thread-local flag used to gate the sensitive-table read guard so it only
# activates while a sandboxed script is actually executing (never for normal
# admin/request code that legitimately reads settings).
_local = threading.local()

# Platform tables that scripts should not read directly via raw SQL.
# Scripts should use the sanctioned helpers (get_setting, get_credential, etc.)
# or DynamicModel for user-created tables.  The cursor-level guard raises
# PermissionError if a script query targets any of these tables by name.
_SENSITIVE_TABLES = (
    'settings',
    'credentials',
    'users',
    'groups',
    'user_groups',
    'modules',
    'module_versions',
    'module_dependencies',
    'routes',
    'scripts',
    'forms',
    'templates',
    'scheduled_tasks',
    'triggers',
    'chat_sessions',
    'chat_messages',
    'uploads',
    'query_reports',
    'execution_logs',
    'script_executions',
    'import_jobs',
    'dead_letter_entries',
    'dynamic_table_registry',
    'incoming_emails',
    'audit_logs',
    'rate_limit_attempts',
    'api_keys',
)
_guard_installed = False


def _is_script_executing():
    return getattr(_local, 'executing', False)


def _install_sensitive_read_guard():
    """Block scripts from reading the settings/credentials tables directly.

    ``get_setting()`` already redacts sensitive keys, but a script with raw
    ``db.session.query(Setting)`` access could bypass that. This cursor-level
    guard raises if a script query targets those platform tables by name.
    """
    global _guard_installed
    if _guard_installed:
        return

    def _before_cursor_execute(conn, cursor, statement, params, context, executemany):
        if not _is_script_executing():
            return
        stmt = statement.upper()
        for tbl in _SENSITIVE_TABLES:
            # Word-boundary match so dynamic tables like "user_settings" are
            # not caught, only the standalone platform tables. Compare against
            # the upper-cased SQL, so upper-case the table name too.
            if re.search(r'\b' + tbl.upper() + r'\b', stmt):
                raise PermissionError(
                    f'Scripts are not permitted to read the "{tbl}" table. '
                    'Use the sanctioned helpers where allowed.'
                )

    _sql_event.listen(_get_engine(), 'before_cursor_execute', _before_cursor_execute)
    _guard_installed = True


def _get_engine():
    """Return the bound SQLAlchemy engine (requires an app context)."""
    return db.engine


def _send_smtp_email(to, subject, body, html=False):
    """Low-level transport: send one message immediately over SMTP."""
    host = Setting.get('smtp_host', 'localhost')
    port = int(Setting.get('smtp_port', '587'))
    user = Setting.get('smtp_user', '')
    password = Setting.get('smtp_password', '')
    from_addr = Setting.get('smtp_from', 'noreply@example.com')
    use_tls = Setting.get('smtp_tls', 'true') == 'true'

    msg = MIMEText(body, 'html' if html else 'plain')
    msg['Subject'] = subject
    msg['From'] = from_addr
    msg['To'] = to if isinstance(to, str) else ','.join(to)

    try:
        server = smtplib.SMTP(host, port, timeout=10)
        if use_tls:
            server.starttls()
        if user and password:
            server.login(user, password)
        server.sendmail(from_addr, [to] if isinstance(to, str) else to, msg.as_string())
        server.quit()
    except Exception as e:
        raise RuntimeError(f'Email send failed: {e}')


def _send_email(to, subject, body, html=False):
    """Script-facing helper: enqueue durably, or send inline if disabled (F8)."""
    from flask import current_app

    if current_app.config.get('EMAIL_OUTBOX_ENABLED', True):
        from app.services.delivery import enqueue_email
        return enqueue_email(to, subject, body, html)
    return _send_smtp_email(to, subject, body, html)


class ScriptTimeout(Exception):
    pass


def _make_get_credential(module_id):
    def get_credential(name):
        from app.models import Credential
        from app.services.credential_store import decrypt_value
        c = Credential.query.filter_by(module_id=module_id, name=name).first()
        if c is None:
            raise NameError(f'Credential "{name}" not found for this module')
        return decrypt_value(c.value_encrypted)
    get_credential.__name__ = 'get_credential'
    return get_credential


class _ModuleDynamicModel:
    """Module-scoped DynamicModel wrapper that auto-registers table ownership."""

    def __init__(self, module_id):
        self._module_id = module_id

    def get_or_create(self, name, columns=None):
        return DynamicModel.get_or_create(name, columns, module_id=self._module_id)


SENSITIVE_SETTINGS = {
    'smtp_password', 'llm_api_key', 'imap_password',
    'secret_key', 'database_url',
}


def _get_setting_safe(key, default=''):
    """Get a setting value, blocking access to sensitive keys."""
    if key in SENSITIVE_SETTINGS:
        return default or ''
    return Setting.get(key, default)


def _api_config():
    """Read outbound-HTTP policy with a safe fallback outside app context."""
    try:
        from flask import current_app
        config = current_app.config
    except RuntimeError:
        import os
        config = {
            'API_ALLOWED_HOSTS': os.environ.get('API_ALLOWED_HOSTS', ''),
            'API_ALLOW_PRIVATE_NETWORKS': (
                os.environ.get('API_ALLOW_PRIVATE_NETWORKS', 'false').lower() == 'true'
            ),
            'API_ALLOW_INSECURE_SSL': (
                os.environ.get('API_ALLOW_INSECURE_SSL', 'false').lower() == 'true'
            ),
            'API_MAX_RESPONSE_BYTES': int(
                os.environ.get('API_MAX_RESPONSE_BYTES', str(5 * 1024 * 1024))
            ),
        }
    return config


def _validate_api_url(url):
    """Block SSRF destinations: non-HTTP schemes, credentials and private IPs.

    DNS is resolved here and every resolved address is checked, so a hostname
    pointing at 127.0.0.1 or the cloud metadata service cannot be used to reach
    internal services (Phase 1, S8).
    """
    import ipaddress
    import socket
    from urllib.parse import urlparse

    parsed = urlparse(url)
    if parsed.scheme not in ('http', 'https'):
        raise ValueError(f'URL scheme "{parsed.scheme}" is not allowed')
    if parsed.username or parsed.password:
        raise ValueError('Credentials in URLs are not allowed')
    host = parsed.hostname
    if not host:
        raise ValueError('URL must include a hostname')

    config = _api_config()
    allowed_hosts = [
        h.strip().lower() for h in str(config.get('API_ALLOWED_HOSTS', '')).split(',')
        if h.strip()
    ]
    if allowed_hosts:
        host_lower = host.lower()
        if not any(host_lower == a or host_lower.endswith('.' + a)
                   for a in allowed_hosts):
            raise ValueError(f'Host "{host}" is not in API_ALLOWED_HOSTS')

    port = parsed.port or (443 if parsed.scheme == 'https' else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f'Could not resolve host "{host}": {exc}')

    allow_private = bool(config.get('API_ALLOW_PRIVATE_NETWORKS', False))
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if (address.is_loopback or address.is_private or address.is_link_local
                or address.is_reserved or address.is_multicast
                or address.is_unspecified):
            if not allow_private:
                raise ValueError(
                    f'Destination "{host}" resolves to internal address '
                    f'{address}; set API_ALLOW_PRIVATE_NETWORKS=true to allow'
                )
    return parsed


class _ValidatingRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-validate every redirect target against the SSRF policy."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_api_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _call_api(method='GET', url=None, headers=None, json=None, data=None,
              timeout=30, retries=3, backoff=2, verify_ssl=True):
    """Centralized HTTP client with retry and error handling.

    Args:
        method: HTTP method (GET, POST, PUT, PATCH, DELETE)
        url: Full URL to call
        headers: dict of HTTP headers
        json: dict to send as JSON body
        data: str or bytes to send as raw body
        timeout: request timeout in seconds (default 30)
        retries: number of retries on failure (default 3)
        backoff: exponential backoff multiplier in seconds (default 2)
        verify_ssl: Certificate verification is mandatory unless the deployment
            explicitly sets API_ALLOW_INSECURE_SSL=true.

    Returns:
        dict with keys: status_code, headers (dict), body (parsed JSON or raw text), elapsed_ms
    """
    import urllib.error
    import json as _json
    import time as _time
    import ssl as _ssl

    if url is None:
        raise ValueError('url is required')

    config = _api_config()
    if not verify_ssl and not config.get('API_ALLOW_INSECURE_SSL', False):
        raise ValueError('SSL verification cannot be disabled for script API calls')
    # Validate before any request (and before retries) so SSRF attempts fail
    # immediately rather than sleeping through a retry loop.
    _validate_api_url(url)
    max_bytes = int(config.get('API_MAX_RESPONSE_BYTES', 5 * 1024 * 1024))

    t0 = _time.time()

    body_bytes = None
    if json is not None:
        body_bytes = _json.dumps(json).encode('utf-8')
        if headers is None:
            headers = {}
        if 'Content-Type' not in headers:
            headers['Content-Type'] = 'application/json'
    elif data is not None:
        if isinstance(data, str):
            body_bytes = data.encode('utf-8')
        else:
            body_bytes = data

    # Verify certificates by default; unverified TLS is an explicit,
    # deployment-wide opt-in. Redirects go through the same validation.
    if verify_ssl:
        ssl_ctx = _ssl.create_default_context()
    else:
        ssl_ctx = _ssl._create_unverified_context()
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ssl_ctx),
        _ValidatingRedirectHandler(),
    )

    last_error = None
    for attempt in range(1 + retries):
        try:
            req = urllib.request.Request(url, data=body_bytes, method=method.upper())
            if headers:
                for k, v in headers.items():
                    req.add_header(k, v)

            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    raise ValueError(
                        f'API response exceeds {max_bytes} byte limit'
                    )
                content_type = resp.headers.get('Content-Type', '')
                if 'application/json' in content_type:
                    body = _json.loads(raw.decode('utf-8'))
                else:
                    body = raw.decode('utf-8', errors='replace')

                elapsed = int((_time.time() - t0) * 1000)
                return {
                    'status_code': resp.status,
                    'headers': dict(resp.headers),
                    'body': body,
                    'elapsed_ms': elapsed,
                }

        except urllib.error.HTTPError as e:
            last_error = e
            if attempt < retries and e.code >= 500:
                _time.sleep(backoff * (2 ** attempt))
                continue
            elapsed = int((_time.time() - t0) * 1000)
            try:
                err_body = e.read().decode('utf-8', errors='replace')
            except Exception:
                err_body = str(e)
            return {
                'status_code': e.code,
                'headers': dict(e.headers),
                'body': err_body,
                'elapsed_ms': elapsed,
                'error': str(e),
            }

        except Exception as e:
            last_error = e
            logger.warning('call_api() request failed (attempt %s)', attempt + 1,
                           exc_info=True)
            if attempt < retries:
                _time.sleep(backoff * (2 ** attempt))
                continue
            elapsed = int((_time.time() - t0) * 1000)
            return {
                'status_code': 0,
                'headers': {},
                'body': '',
                'elapsed_ms': elapsed,
                'error': 'Request failed',
            }

    elapsed = int((_time.time() - t0) * 1000)
    logger.warning('call_api() exhausted retries', exc_info=last_error)
    return {
        'status_code': 0,
        'headers': {},
        'body': '',
        'elapsed_ms': elapsed,
        'error': 'Request failed',
    }


def execute_script(script, route=None, extra_globals=None, source_type='route', source_name=None):
    if source_name is None:
        source_name = script.name

    # Guard must be installed while an app context is active (execute_script is
    # always called from within one). Idempotent via _guard_installed.
    try:
        _install_sensitive_read_guard()
    except Exception:
        pass

    t0 = time.time()

    timeout = int(Setting.get('script_timeout', '30'))

    old_alarm = None
    if timeout > 0 and threading.current_thread() is threading.main_thread():
        old_alarm = signal.signal(signal.SIGALRM, lambda s, f: (_ for _ in ()).throw(ScriptTimeout()))
        signal.alarm(timeout)

    log_entry = ExecutionLog(
        source_type=source_type,
        source_name=source_name,
    )

    # Custom __import__ that blocks dangerous modules (same allowlist as AST check)
    import builtins as _builtins
    _original_import = _builtins.__import__

    def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name.split('.')[0] in BLOCKED_MODULES:
            raise ImportError(f'Module "{name}" is blocked for security reasons')
        return _original_import(name, globals, locals, fromlist, level)

    safe_builtins = {
        'True': True,
        'False': False,
        'None': None,
        'int': int,
        'float': float,
        'str': str,
        'bool': bool,
        'list': list,
        'dict': dict,
        'tuple': tuple,
        'set': set,
        'len': len,
        'range': range,
        'enumerate': enumerate,
        'zip': zip,
        'map': map,
        'filter': filter,
        'sorted': sorted,
        'reversed': reversed,
        'min': min,
        'max': max,
        'sum': sum,
        'any': any,
        'all': all,
        'abs': abs,
        'round': round,
        'isinstance': isinstance,
        # Reflection helpers (getattr/setattr/hasattr/dir/type/eval/exec and
        # dunder attribute access) are rejected by _validate_script_source.
        'print': print,
        'ValueError': ValueError,
        'TypeError': TypeError,
        'KeyError': KeyError,
        'IndexError': IndexError,
        'AttributeError': AttributeError,
        'Exception': Exception,
        '__import__': _safe_import,
    }

    safe_globals = {
        '__builtins__': safe_builtins,
        'request': request,
        'session': db.session,
        'db': db,
        'current_user': current_user,
        'module_id': script.module_id,
        'redirect': redirect,
        'url_for': url_for,
        'flash': flash,
        'get_flashed_messages': get_flashed_messages,
        'render': render_script_template,
        'jsonify': flask_jsonify,
        'send_email': _send_email,
        'render_chart': render_chart,
        'DynamicModel': _ModuleDynamicModel(script.module_id),
        'Integer': Integer,
        'String': String,
        'DateTime': DateTime,
        'Text': Text,
        'Boolean': Boolean,
        'Float': Float,
        'Column': Column,
        'datetime': datetime,
        'timezone': timezone,
        'get_credential': _make_get_credential(script.module_id),
        'call_api': _call_api,
        'get_setting': _get_setting_safe,
        'render_db_template': render_db_template,
    }

    if extra_globals:
        safe_globals.update(extra_globals)
    # Callers may inject helpers, but must never be able to replace the
    # restricted builtins (Phase 1, S2).
    safe_globals['__builtins__'] = safe_builtins

    if route:
        safe_globals['route'] = route
        if route.form:
            _inject_form_helpers(safe_globals, route.form)

    # Capture stdout
    old_stdout = sys.stdout
    sys.stdout = StringIO()

    try:
        source = script.source_code

        # Try direct execution first (supports _result = x pattern).
        # Validate both the original and wrapped source: the AST check rejects
        # dunder traversal / reflection before any code is compiled (S2).
        _validate_script_source(source, script.name)
        try:
            compiled = compile(source, f'<script:{script.name}>', 'exec')
        except SyntaxError as syn:
            if 'return' in str(syn) and 'outside function' in str(syn):
                source = _wrap_in_function(source)
                _validate_script_source(source, script.name)
                compiled = compile(source, f'<script:{script.name}>', 'exec')
            else:
                raise

        _local.executing = True
        try:
            exec(compiled, safe_globals)
        finally:
            _local.executing = False

        # If we wrapped in a function, call it and use its return value
        if '_script' in safe_globals:
            result = safe_globals['_script']()
            if result is not None:
                _duration_ms = int((time.time() - t0) * 1000)
                log_entry.duration_ms = _duration_ms
                log_entry.status = 'success'
                output = sys.stdout.getvalue()
                log_entry.stdout = output[:4000]
                _save_log(log_entry)
                return result

        output = sys.stdout.getvalue()
        result = safe_globals.get('_result', output if output.strip() else None)

        if result is not None:
            _duration_ms = int((time.time() - t0) * 1000)
            log_entry.duration_ms = _duration_ms
            log_entry.status = 'success'
            log_entry.stdout = str(result)[:4000]
            _save_log(log_entry)
            return result

        if output.strip():
            _duration_ms = int((time.time() - t0) * 1000)
            log_entry.duration_ms = _duration_ms
            log_entry.status = 'success'
            log_entry.stdout = output[:4000]
            _save_log(log_entry)
            return output

        _duration_ms = int((time.time() - t0) * 1000)
        log_entry.duration_ms = _duration_ms
        log_entry.status = 'success'
        _save_log(log_entry)
        return ''

    except ScriptTimeout:
        _duration_ms = timeout * 1000
        log_entry.duration_ms = _duration_ms
        log_entry.status = 'error'
        log_entry.error_message = f'Script execution timed out after {timeout}s'
        _save_log(log_entry)
        return f'<pre style="color:#c00;">Script timed out after {timeout}s</pre>', 500

    except (PermissionError, ImportError) as e:
        # These messages are authored by the sandbox validator, not derived
        # from exception details, so they are safe for the script author.
        tb = traceback.format_exc()
        _duration_ms = int((time.time() - t0) * 1000)
        log_entry.duration_ms = _duration_ms
        log_entry.status = 'error'
        log_entry.error_message = f'{e}\n\n{tb}'[:4000]
        _save_log(log_entry)
        return f'<pre style="color:#c00;">{escape(str(e))}</pre>', 500
    except Exception as e:
        # Keep the full traceback in the admin-only ExecutionLog view, but
        # never send it to an HTTP client (S16).
        tb = traceback.format_exc()
        logger.exception('Script %s failed', script.name)
        _duration_ms = int((time.time() - t0) * 1000)
        log_entry.duration_ms = _duration_ms
        log_entry.status = 'error'
        log_entry.error_message = f'{e}\n\n{tb}'[:4000]
        _save_log(log_entry)
        return (
            f'<pre style="color:#c00;">Script error in {escape(script.name)}; '
            'contact an administrator</pre>', 500,
        )
    finally:
        if old_alarm is not None:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old_alarm)
        sys.stdout = old_stdout


def _save_log(entry):
    try:
        db.session.add(entry)
        db.session.commit()
    except Exception as e:
        try:
            db.session.rollback()
        except Exception as rb_e:
            logger.debug(f'Execution log rollback failed: {rb_e}')
        logger.warning(f'Execution log save failed: {e}')


def _wrap_in_function(source):
    import textwrap
    body = textwrap.indent(source, '    ')
    return f'def _script():\n{body}\n    return _result\n'


def _inject_form_helpers(globals_dict, form):
    try:
        fields = json.loads(form.schema_json)
    except (json.JSONDecodeError, TypeError):
        fields = []

    if not isinstance(fields, list):
        fields = []

    globals_dict['form_fields'] = fields

    def render_form(action='', method='POST', submit_label='Submit', fields=None, **kwargs):
        """Render a form from schema data, escaping every untrusted value.

        Field names, labels, placeholders, options and submitted values may all
        come from imported bundles or request data, so they are escaped before
        interpolation and field/method types are restricted to safe literals
        (Phase 1, S9).
        """
        if fields is None:
            fields = globals_dict.get('form_fields', [])

        def e(value): return str(escape('' if value is None else value))
        has_file = any(f.get('type') == 'file' for f in fields)
        enctype = ' enctype="multipart/form-data"' if has_file else ''
        method = method.upper() if method.upper() in ('GET', 'POST') else 'POST'
        html = ['<form action="%s" method="%s"%s>' % (e(action), method, enctype)]
        input_types = {'text', 'email', 'number', 'password', 'date', 'search', 'url'}
        for f in fields:
            fname = e(f.get('name', ''))
            flabel = e(f.get('label', f.get('name', '')))
            ftype = f.get('type', 'text')
            required = 'required' if f.get('required', False) else ''
            placeholder = e(f.get('placeholder', ''))
            value = e(request.form.get(f.get('name', ''), ''))

            html.append('<div style="margin-bottom:12px;">')
            html.append(
                '<label for="%s" style="display:block;font-weight:600;margin-bottom:4px;">%s</label>' %
                (fname, flabel))

            if ftype == 'textarea':
                html.append(
                    '<textarea id="%s" name="%s" %s placeholder="%s" '
                    'style="width:100%%;padding:8px;border:1px solid #ccc;'
                    'border-radius:4px;min-height:100px;">%s</textarea>' %
                    (fname, fname, required, placeholder, value)
                )
            elif ftype == 'select':
                opts = f.get('options', '')
                html.append(
                    '<select id="%s" name="%s" %s '
                    'style="width:100%%;padding:8px;border:1px solid #ccc;'
                    'border-radius:4px;">' % (fname, fname, required)
                )
                for opt in str(opts).split(','):
                    opt = opt.strip()
                    escaped_opt = e(opt)
                    sel = ' selected' if opt == request.form.get(f.get('name', ''), '') else ''
                    html.append('<option value="%s"%s>%s</option>' % (escaped_opt, sel, escaped_opt))
                html.append('</select>')
            elif ftype == 'checkbox':
                checked = ' checked' if value else ''
                html.append('<input type="checkbox" id="%s" name="%s" %s %s style="margin-top:4px;">' %
                            (fname, fname, required, checked))
            elif ftype == 'file':
                html.append(
                    '<input type="file" id="%s" name="%s" %s '
                    'style="width:100%%;padding:6px;border:1px solid #ccc;'
                    'border-radius:4px;">' % (fname, fname, required)
                )
            else:
                safe_type = ftype if ftype in input_types else 'text'
                html.append(
                    '<input type="%s" id="%s" name="%s" value="%s" %s '
                    'placeholder="%s" style="width:100%%;padding:8px;'
                    'border:1px solid #ccc;border-radius:4px;">' %
                    (safe_type, fname, fname, value, required, placeholder)
                )

            html.append('</div>')

        html.append(
            '<button type="submit" style="padding:10px 24px;'
            'background:#2563eb;color:#fff;border:none;border-radius:4px;'
            'cursor:pointer;">%s</button>' % e(submit_label)
        )
        html.append('</form>')
        return '\n'.join(html)

    globals_dict['render_form'] = render_form


def render_chart(chart_type, labels, datasets, title='', canvas_id=None):
    import json
    import secrets
    cid = canvas_id or 'chart_' + secrets.token_hex(4)
    data = {
        'type': chart_type,
        'data': {'labels': labels, 'datasets': datasets},
        'options': {
            'responsive': True,
            'plugins': {
                'title': {'display': bool(title), 'text': title} if title else {}
            }
        }
    }
    # Escape the JSON for an inline <script> context: a label containing
    # </script> must not be able to break out (Phase 1, S9).
    config = (json.dumps(data)
              .replace('<', '\\u003c').replace('>', '\\u003e')
              .replace('&', '\\u0026')
              .replace('\u2028', '\\u2028').replace('\u2029', '\\u2029'))
    html_cid = str(escape(cid))
    js_cid = json.dumps(cid).replace('<', '\\u003c').replace('>', '\\u003e')
    html = '''<div style="max-width:600px;margin:1rem 0;">
  <canvas id="%s"></canvas>
</div>
<script>
(function() {
  if (typeof Chart === "undefined") {
    var s = document.createElement("script");
    s.src = "/static/chart.umd.min.js";
    s.onload = function() { new Chart(document.getElementById(%s), %s); };
    document.head.appendChild(s);
  } else {
    new Chart(document.getElementById(%s), %s);
  }
})();
</script>''' % (html_cid, js_cid, config, js_cid, config)
    return html
