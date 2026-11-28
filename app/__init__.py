import atexit
import logging
import os
from flask import Flask, request, send_from_directory, abort, render_template
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, current_user
from flask_migrate import Migrate

from app.config import Config

db = SQLAlchemy()
login_manager = LoginManager()
migrate = Migrate()

logger = logging.getLogger(__name__)


def _apply_inline_migrations(inspector):
    """Fallback inline migrations for databases without Alembic tracking.

    These mirror the migrations in migrations/versions/ and are kept for
    backwards compatibility with existing deployments.
    """
    from sqlalchemy import text
    from app.models import Module

    routes_cols = {c['name'] for c in inspector.get_columns('routes')}
    if 'allowed_groups' not in routes_cols:
        db.session.execute(text("ALTER TABLE routes ADD COLUMN allowed_groups TEXT DEFAULT ''"))
        db.session.commit()

    mod_cols = {c['name'] for c in inspector.get_columns('modules')}
    if 'is_system' not in mod_cols:
        db.session.execute(text("ALTER TABLE modules ADD COLUMN is_system BOOLEAN DEFAULT 0"))
        db.session.commit()
    if 'requirements_text' not in mod_cols:
        db.session.execute(text("ALTER TABLE modules ADD COLUMN requirements_text TEXT DEFAULT ''"))
        db.session.commit()

    table_names = set(inspector.get_table_names())
    if 'query_reports' in table_names:
        qr_cols = {c['name'] for c in inspector.get_columns('query_reports')}
        if 'module_id' not in qr_cols:
            db.session.execute(text('ALTER TABLE query_reports ADD COLUMN module_id INTEGER REFERENCES modules(id)'))
            db.session.commit()
            sys_mod = db.session.query(Module).filter_by(slug='system-automation').first()
            if sys_mod:
                db.session.execute(
                    text('UPDATE query_reports SET module_id = :mid WHERE module_id IS NULL'),
                    {'mid': sys_mod.id}
                )
                db.session.commit()

    # 005: per-key rate limits
    if 'api_keys' in table_names:
        key_cols = {c['name'] for c in inspector.get_columns('api_keys')}
        if 'max_requests_per_minute' not in key_cols:
            db.session.execute(text(
                'ALTER TABLE api_keys ADD COLUMN max_requests_per_minute INTEGER DEFAULT 60'
            ))
            db.session.commit()
        if 'max_requests_per_hour' not in key_cols:
            db.session.execute(text(
                'ALTER TABLE api_keys ADD COLUMN max_requests_per_hour INTEGER DEFAULT 1000'
            ))
            db.session.commit()

    if 'triggers' in table_names:
        trigger_cols = {c['name'] for c in inspector.get_columns('triggers')}
        if 'hmac_secret' not in trigger_cols:
            db.session.execute(text('ALTER TABLE triggers ADD COLUMN hmac_secret VARCHAR(64)'))
            db.session.commit()

    # 006 / 007: tables introduced by later revisions
    db.session.execute(text('''
        CREATE TABLE IF NOT EXISTS api_logs (
            id INTEGER PRIMARY KEY,
            created_at DATETIME,
            method VARCHAR(10) NOT NULL,
            path VARCHAR(500) NOT NULL,
            status_code INTEGER NOT NULL,
            duration_ms INTEGER,
            client_ip VARCHAR(100),
            user_agent VARCHAR(500),
            api_key_id INTEGER REFERENCES api_keys(id),
            request_body TEXT,
            response_summary TEXT
        )
    '''))
    db.session.execute(text(
        'CREATE INDEX IF NOT EXISTS ix_api_logs_created_at ON api_logs (created_at)'
    ))
    db.session.execute(text('''
        CREATE TABLE IF NOT EXISTS oauth_providers (
            id INTEGER PRIMARY KEY,
            provider_id VARCHAR(50) NOT NULL UNIQUE,
            display_name VARCHAR(100),
            client_id VARCHAR(200),
            client_secret VARCHAR(500),
            authorize_url VARCHAR(500),
            token_url VARCHAR(500),
            userinfo_url VARCHAR(500),
            scopes VARCHAR(500),
            enabled BOOLEAN,
            created_at DATETIME
        )
    '''))
    db.session.execute(text('''
        CREATE TABLE IF NOT EXISTS oauth_tokens (
            id INTEGER PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id),
            provider_id VARCHAR(50) NOT NULL,
            external_user_id VARCHAR(200) NOT NULL,
            access_token TEXT,
            refresh_token TEXT,
            token_type VARCHAR(50),
            expires_at DATETIME,
            created_at DATETIME,
            CONSTRAINT uq_provider_external_user UNIQUE (provider_id, external_user_id)
        )
    '''))
    db.session.commit()


def _prepare_database(app):
    """Initialise schema through Alembic exactly once before services start.

    New databases are migrated from the baseline; legacy untracked databases
    receive the inline upgrades and are stamped at head so the same migrations
    are never applied twice. A cross-process lock prevents workers from racing
    during startup (Phase 1, C2/C3).
    """
    if os.environ.get('PAF_SKIP_STARTUP_MIGRATIONS', '').lower() in ('1', 'true', 'yes'):
        return

    import time
    from sqlalchemy import inspect as sa_inspect
    from flask_migrate import upgrade as alembic_upgrade, stamp as alembic_stamp
    from app.services.process_lock import try_lock, release_lock

    handle = None
    for _ in range(60):
        handle = try_lock(os.path.join(app.instance_path, 'migration.lock'))
        if handle is not None:
            break
        time.sleep(0.5)
    if handle is None:
        logger.warning('Another process holds the migration lock; skipping startup migration')
        return

    try:
        inspector = sa_inspect(db.engine)
        tables = set(inspector.get_table_names())
        if not tables or 'alembic_version' in tables:
            alembic_upgrade(directory='migrations')
            logger.info('Alembic migrations applied at startup')
        else:
            # Inline upgrades bring legacy databases to the previous head;
            # the tenant migration must then run normally so existing rows are
            # backfilled instead of merely claiming a newer schema version.
            _apply_inline_migrations(inspector)
            alembic_stamp(directory='migrations', revision='f8_delivery_guarantees')
            alembic_upgrade(directory='migrations', revision='head')
            logger.info('Legacy database upgraded to Alembic head')
    except Exception:
        logger.exception('Database migration failed at startup')
        raise
    finally:
        release_lock(handle)


def create_app(config_class=None):
    import time as _time
    app = Flask(__name__)
    app.config.from_object(Config())
    app.config['_start_time'] = _time.time()

    if config_class:
        app.config.from_object(config_class)

    if app.config.get('STRUCTURED_LOGGING'):
        from app.services.structured_logging import setup_structured_logging
        setup_structured_logging(app)

    # Initialize centralized AppState for multi-process support
    from app.services.app_state import init_state
    init_state(app)

    db.init_app(app)
    login_manager.init_app(app)
    migrate.init_app(app, db)

    login_manager.login_view = 'auth.login'

    from app.models import User

    @login_manager.user_loader
    def load_user(user_id):
        return db.session.get(User, int(user_id))

    from app.routes.auth import auth_bp
    from app.routes.admin import admin_bp
    from app.routes.api import api_bp
    from app.routes.dynamic import dynamic_bp
    from app.routes.chat import chat_bp
    from app.routes.bpmn import bpmn_bp
    from app.routes.oauth import oauth_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(oauth_bp)  # OAuth routes under /__auth/oauth
    app.register_blueprint(admin_bp, url_prefix='/__admin')
    app.register_blueprint(api_bp, url_prefix='/__api')
    app.register_blueprint(dynamic_bp)
    app.register_blueprint(chat_bp)
    app.register_blueprint(bpmn_bp)

    @app.before_request
    def select_tenant():
        """Resolve the active tenant and enforce membership for sessions."""
        from app.services.tenant import select_tenant_for_request
        select_tenant_for_request()

    @app.teardown_request
    def clear_tenant(exc=None):
        """Never let one request's tenant leak into the next one."""
        from app.services.tenant import reset_tenant_context
        reset_tenant_context()

    from app.services.i18n import init_i18n
    init_i18n(app)

    from app.services.csrf import generate_csrf_token

    @app.context_processor
    def inject_csrf():
        return dict(csrf_token=generate_csrf_token)

    @app.after_request
    def set_security_headers(response):
        """Stamp defensive response headers on every HTML response."""
        response.headers['X-Frame-Options'] = 'DENY'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
        # Minimal CSP: everything is vendored locally (no CDN), so restrict to
        # same-origin. Inline scripts/styles are used throughout the templates,
        # so 'unsafe-inline' is required there too; the meaningful protection
        # this adds is blocking remote/authorized script & resource injection.
        response.headers['Content-Security-Policy'] = (
            "default-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "script-src 'self' 'unsafe-inline'; "
            "frame-ancestors 'none'"
        )
        return response

    from datetime import timezone as _tz

    @app.template_filter('localtime')
    def _localtime(dt):
        if dt is None:
            return ''
        try:
            if dt.tzinfo is not None:
                return dt.astimezone().replace(tzinfo=None)
            return dt.replace(tzinfo=_tz.utc).astimezone().replace(tzinfo=None)
        except Exception:
            return dt

    upload_dir = os.path.join(app.instance_path, 'uploads')
    backups_dir = os.path.join(app.instance_path, 'backups')
    credentials_dir = app.instance_path  # credential.key is stored here

    # Ensure all required directories exist
    os.makedirs(upload_dir, exist_ok=True)
    os.makedirs(backups_dir, exist_ok=True)
    os.makedirs(credentials_dir, exist_ok=True)

    import logging
    logger = logging.getLogger(__name__)
    logger.info(f'Instance directory: {app.instance_path}')
    logger.info(f'Uploads directory: {upload_dir}')
    logger.info(f'Backups directory: {backups_dir}')

    @app.route('/uploads/<path:filename>')
    def serve_upload(filename):
        from app.models import Upload
        upload = db.session.query(Upload).filter_by(filename=filename).first()
        if not upload:
            abort(404)
        from app.services.file_upload import get_upload_file_path
        file_path = get_upload_file_path(upload)
        # Never render user uploads as active content in the app's origin.
        return send_from_directory(
            os.path.dirname(file_path), os.path.basename(file_path),
            as_attachment=True, download_name=os.path.basename(file_path),
        )

    @app.template_filter('attr')
    def jinja_attr(obj, name):
        return getattr(obj, name, '')

    @app.route('/healthz')
    def health_check():
        from flask import jsonify
        import time as _time
        checks = {'status': 'ok', 'components': {}}
        errors = []

        # Check database connectivity
        try:
            from sqlalchemy import text as _text
            db.session.execute(_text('SELECT 1'))
            checks['components']['database'] = {'status': 'ok'}
        except Exception as e:
            errors.append(f'database: {e}')
            checks['components']['database'] = {'status': 'error', 'message': str(e)}

        # Check scheduler status
        try:
            from app.services.scheduler import get_scheduler
            sched = get_scheduler()
            if sched is not None:
                job_count = len(sched.get_jobs())
                checks['components']['scheduler'] = {
                    'status': 'ok',
                    'jobs': job_count
                }
            else:
                # In multi-worker deployments only the lock-owning leader runs
                # APScheduler. Followers keep a takeover monitor and are healthy.
                from app.services.app_state import get_state
                state = get_state(app)
                if getattr(state, '_scheduler_monitor', None) is not None:
                    checks['components']['scheduler'] = {
                        'status': 'ok',
                        'role': 'follower',
                        'message': 'scheduler owned by another worker',
                    }
                else:
                    checks['components']['scheduler'] = {
                        'status': 'warning', 'message': 'not initialized'
                    }
        except Exception as e:
            errors.append(f'scheduler: {e}')
            checks['components']['scheduler'] = {'status': 'error', 'message': str(e)}

        # Check IMAP if enabled
        try:
            from app.models import Setting
            if Setting.get('imap_enabled', 'false') == 'true':
                checks['components']['imap'] = {'status': 'ok', 'configured': True}
            else:
                checks['components']['imap'] = {'status': 'ok', 'configured': False}
        except Exception:
            checks['components']['imap'] = {'status': 'unknown'}

        # Check async executor
        try:
            from app.services.async_executor import _pool, _max_workers
            if _pool is not None:
                pending = _pool._work_queue.qsize() if hasattr(_pool._work_queue, 'qsize') else 0
                checks['components']['async_executor'] = {
                    'status': 'ok' if pending < _max_workers * 2 else 'degraded',
                    'pending_tasks': pending,
                    'max_workers': _max_workers,
                    'message': 'active'
                }
            else:
                # Pool not yet created (lazy initialization) - this is normal
                checks['components']['async_executor'] = {
                    'status': 'ok',
                    'message': 'idle (will initialize on first webhook/task)'
                }
        except Exception as e:
            checks['components']['async_executor'] = {'status': 'error', 'message': str(e)}

        # Check dead letter queue
        try:
            from app.services.triggers import get_dead_letter_queue
            dlq = get_dead_letter_queue()
            checks['components']['dead_letter_queue'] = {
                'status': 'ok' if len(dlq) == 0 else 'warning',
                'count': len(dlq)
            }
        except Exception as e:
            checks['components']['dead_letter_queue'] = {'status': 'error', 'message': str(e)}

        # Check credential store
        try:
            from app.services.credential_store import _get_key_path
            import os as _os
            key_path = _get_key_path(app)
            if _os.path.exists(key_path):
                checks['components']['credential_store'] = {'status': 'ok'}
            else:
                checks['components']['credential_store'] = {'status': 'error', 'message': 'key file missing'}
        except Exception as e:
            checks['components']['credential_store'] = {'status': 'error', 'message': str(e)}

        # Check filesystem
        try:
            import shutil
            import os as _os
            upload_dir = _os.path.join(app.instance_path, 'uploads')
            backup_dir = _os.path.join(app.instance_path, 'backups')

            disk_usage = shutil.disk_usage('/')
            checks['components']['filesystem'] = {
                'status': 'ok',
                'uploads_writable': _os.access(upload_dir, _os.W_OK),
                'backups_writable': _os.access(backup_dir, _os.W_OK),
                'disk_usage_percent': round(disk_usage.used / disk_usage.total * 100, 1)
            }
        except Exception as e:
            checks['components']['filesystem'] = {'status': 'error', 'message': str(e)}

        checks['uptime_seconds'] = round(_time.time() - app.config.get('_start_time', _time.time()), 1)

        # Determine overall status
        error_components = [k for k, v in checks['components'].items() if v.get('status') == 'error']
        warning_components = [k for k, v in checks['components'].items() if v.get('status') == 'warning']

        if error_components:
            checks['status'] = 'unhealthy'
            checks['errors'] = error_components
            return jsonify(checks), 503
        elif warning_components:
            checks['status'] = 'degraded'
            checks['warnings'] = warning_components

        return jsonify(checks), 200

    @app.after_request
    def inject_admin_bar(response):
        if response.content_type and 'text/html' in response.content_type:
            # Skip API responses and non-HTML content types
            if 'application/json' in response.content_type:
                return response
            import html as _html
            from app.models import Setting
            site_name = str(Setting.get('site_name', ''))
            # Escape user-controlled values before splicing into HTML to prevent
            # stored XSS via a malicious site_name or username. The nav template
            # receives the raw value and relies on Jinja autoescaping.
            safe_site_name = _html.escape(site_name)
            body = response.get_data(as_text=True)

            if safe_site_name:
                if '<title>' in body:
                    body = body.replace('<title>', f'<title>{safe_site_name} — ')
                elif '<head>' in body:
                    body = body.replace('<head>', f'<head><title>{safe_site_name}</title>')

            bar = ''
            if (current_user.is_authenticated
                    and not request.path.startswith('/__api')
                    and not request.path.startswith('/__auth')):
                from app.models import Tenant
                from app.services.tenant import (
                    effective_role, get_current_tenant_id, get_memberships,
                    unscoped_query,
                )

                site_tag = f'{site_name} — ' if site_name else ''
                memberships = get_memberships(current_user.id)
                tenant_names = {
                    row.id: row.name
                    for row in unscoped_query(Tenant).filter(
                        Tenant.id.in_([m.tenant_id for m in memberships])
                    ).all()
                } if memberships else {}
                tenant_options = [
                    {'id': m.tenant_id, 'name': tenant_names.get(m.tenant_id, str(m.tenant_id))}
                    for m in memberships
                ]
                bar = render_template(
                    'admin/_nav.html',
                    site_tag=site_tag,
                    username=current_user.username,
                    role=effective_role(),
                    platform_admin=current_user.role == 'admin',
                    tenant_options=tenant_options,
                    current_tenant_id=get_current_tenant_id(),
                )

            # The skip link must be the first focusable element in every HTML
            # response, including auth pages that do not receive the admin bar.
            skip_link = render_template('admin/_skip_link.html')
            padding = ' style="padding-top:44px"' if bar else ''
            if '<body>' in body:
                body = body.replace('<body>', f'<body{padding}>{skip_link}{bar}', 1)
            elif bar:
                body = (
                    f'<!DOCTYPE html><html><body style="padding-top:44px">'
                    f'{skip_link}{bar}{body}</body></html>'
                )
            else:
                body = f'{skip_link}{body}'

            response.set_data(body)
        return response

    with app.app_context():
        # Schema is owned by Alembic only. Never call db.create_all() here:
        # it hides missing migrations and produces divergent schemas (C2).
        _prepare_database(app)

        from app.services.tenant import init_tenants
        init_tenants(app)

        from app.models import Route
        from app.services.scheduler import init_scheduler
        from app.services.credential_store import init_credential_store
        from app.services.async_executor import _get_pool
        from app.services.metrics import init_metrics
        from app.services.api_logging import init_api_logging
        from app.services.oauth import init_oauth
        init_credential_store(app)
        init_scheduler(app)
        init_metrics(app)
        init_api_logging(app)
        init_oauth(app)
        # Initialize async executor pool if there are scheduled tasks
        try:
            from app.models import ScheduledTask
            task_count = db.session.query(ScheduledTask).filter_by(enabled=True).count()
            if task_count > 0:
                _get_pool()  # Force pool initialization
                logger.info(f'Initialized async executor pool ({task_count} scheduled tasks)')
        except Exception as e:
            logger.warning(f'Failed to initialize async executor: {e}')

        # Clean up duplicate route slugs per tenant — keep only the first.
        seen = set()
        dupes = []
        for r in db.session.query(Route).order_by(Route.id).all():
            key = (r.tenant_id, r.slug)
            if key in seen:
                dupes.append(r)
            else:
                seen.add(key)
        for r in dupes:
            db.session.delete(r)
        if dupes:
            db.session.commit()

        # Backfill DynamicTableRegistry for tables created before the registry existed
        import logging as _logging
        _log = _logging.getLogger(__name__)
        from sqlalchemy import inspect as _sa_inspect
        from app.models import DynamicTableRegistry, Script as _Script
        try:
            _inspector = _sa_inspect(db.session.get_bind())
            _existing_tables = set(_inspector.get_table_names())
            _registry_names = {r.table_name for r in db.session.query(DynamicTableRegistry.table_name).all()}

            # Collect unregistered non-platform tables
            _platform_prefixes = {'users', 'user_groups', 'groups', 'modules', 'routes',
                                  'scripts', 'forms', 'scheduled_tasks', 'triggers',
                                  'settings', 'uploads', 'chat_sessions', 'chat_messages',
                                  'execution_logs', 'module_dependencies', 'module_versions',
                                  'query_reports', 'incoming_emails', 'credentials',
                                  'dynamic_table_registry', 'alembic_version'}
            _unregistered = {t for t in _existing_tables
                             if t not in _registry_names and t not in _platform_prefixes
                             and not t.startswith('sqlite_')}

            if _unregistered:
                # Map scripts to modules, then search for table names in source code
                _scripts_by_module = {}
                for _s in db.session.query(_Script).all():
                    if _s.module_id:
                        _scripts_by_module.setdefault(_s.module_id, []).append(_s.source_code.lower())

                _count = 0
                for _tname in sorted(_unregistered):
                    # Find which module's scripts reference this table name
                    for _mid, _sources in _scripts_by_module.items():
                        _refs = sum(1 for src in _sources if _tname in src)
                        if _refs:
                            db.session.add(DynamicTableRegistry(table_name=_tname, module_id=_mid))
                            _count += 1
                            break
                    else:
                        # Fallback: assign to any module whose scripts reference DynamicModel.get_or_create
                        pass

                if _count:
                    db.session.commit()
                    _log.info(f'Backfilled DynamicTableRegistry: {_count} table(s) registered')
        except Exception as _e:
            _log.warning(f'DynamicTableRegistry backfill failed: {_e}')

        # Auto-create the platform module for the default tenant if missing.
        from app.services.tenant import ensure_system_module
        ensure_system_module()

    # Each process cleans up only the AppState it created. Under Gunicorn
    # preload is disabled, so there is no inherited state to shut down from
    # the master (Phase 1, C3).
    if not app.config.get('_shutdown_registered'):
        from app.services.app_state import shutdown_state
        atexit.register(shutdown_state, app)
        app.config['_shutdown_registered'] = True

    return app
