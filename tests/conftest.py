"""Pytest configuration and shared fixtures for PythonAppFoundry."""
from app import create_app, db as _db
import os
import sys
import pytest

# Ensure project root is on path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))


@pytest.fixture(scope='session')
def app_dir(tmp_path_factory):
    """Create a temporary instance directory for the test app."""
    return tmp_path_factory.mktemp('instance')


@pytest.fixture(scope='session')
def app(app_dir):
    """Create a Flask app configured for testing with a temporary SQLite DB."""
    db_file = str(app_dir / 'test.db')
    os.environ['DATABASE_URL'] = f'sqlite:///{db_file}'
    os.environ['SECRET_KEY'] = 'test-secret-key-42'
    # Tests run over the plain-HTTP Flask test client; opt out of the secure
    # cookie default that production uses (Phase 0 review, S3).
    os.environ['APP_DEBUG'] = 'true'
    os.environ['SESSION_COOKIE_SECURE'] = 'false'

    app = create_app()
    app.config['TESTING'] = True
    app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024

    with app.app_context():
        _db.create_all()

    yield app

    with app.app_context():
        _db.session.remove()


@pytest.fixture
def client(app):
    """Flask test client with clean DB session per test."""
    return app.test_client()


@pytest.fixture
def app_context(app):
    """Push application context for tests that need DB access."""
    with app.app_context():
        yield app


@pytest.fixture(autouse=True)
def _clear_rate_limit_attempts(app):
    """Keep rate-limit windows deterministic across tests (Phase 2, F10)."""
    with app.app_context():
        from app.models import RateLimitAttempt
        _db.session.query(RateLimitAttempt).delete()
        _db.session.commit()


@pytest.fixture(autouse=True)
def _reset_tenant_state(app):
    """Prevent tenant and session state from leaking between tests."""
    yield
    from app.services.tenant import reset_tenant_context
    reset_tenant_context()
    with app.app_context():
        _db.session.remove()


@pytest.fixture
def clean_db(app):
    """Drop and recreate all tables before the test."""
    with app.app_context():
        from app.models import (
            User, Module, Route, Script, Form, Template,
            ScheduledTask, Trigger, Group, Upload, Setting,
            QueryReport, ExecutionLog, ScriptExecution, ImportJob,
            DeadLetterEntry, DynamicTableRegistry, Credential,
            IncomingEmail, AuditLog, ModuleVersion, ModuleDependency,
            WebhookDelivery, EmailOutbox,
        )
        _db.session.query(ImportJob).delete()
        _db.session.query(ScriptExecution).delete()
        _db.session.query(ExecutionLog).delete()
        _db.session.query(AuditLog).delete()
        _db.session.query(IncomingEmail).delete()
        _db.session.query(Credential).delete()
        _db.session.query(DynamicTableRegistry).delete()
        _db.session.query(DeadLetterEntry).delete()
        _db.session.query(WebhookDelivery).delete()
        _db.session.query(EmailOutbox).delete()
        _db.session.query(QueryReport).delete()
        _db.session.query(Setting).delete()
        _db.session.query(Upload).delete()
        _db.session.query(Trigger).delete()
        _db.session.query(ScheduledTask).delete()
        _db.session.query(Template).delete()
        _db.session.query(Form).delete()
        _db.session.query(Script).delete()
        _db.session.query(Route).delete()
        _db.session.query(ModuleVersion).delete()
        _db.session.query(ModuleDependency).delete()
        _db.session.query(Module).delete()
        _db.session.query(Group).delete()
        _db.session.query(User).delete()
        # Association/global identity rows are not ORM-cleaned by deleting the
        # parent objects, and would otherwise leak between tests.
        _db.session.execute(_db.text('DELETE FROM user_groups'))
        _db.session.execute(_db.text('DELETE FROM tenant_memberships'))
        _db.session.execute(_db.text('DELETE FROM api_keys'))
        _db.session.execute(_db.text('DELETE FROM api_logs'))
        _db.session.execute(_db.text('DELETE FROM oauth_tokens'))
        _db.session.execute(_db.text('DELETE FROM rate_limit_attempts'))
        _db.session.commit()


@pytest.fixture
def admin_user(clean_db, app_context):
    """Create an admin user for authentication tests."""
    import bcrypt
    from app.models import User
    u = User(
        username='test_admin',
        password_hash=bcrypt.hashpw(b'admin123', bcrypt.gensalt()).decode(),
        role='admin',
        is_active=True,
        is_approved=True,
    )
    _db.session.add(u)
    _db.session.commit()
    return u


@pytest.fixture
def logged_in_client(client, admin_user):
    """Test client with admin session."""
    with client.session_transaction() as sess:
        sess['_user_id'] = str(admin_user.id)
        sess['_fresh'] = 'true'
    return client


@pytest.fixture
def sample_module(clean_db, app_context):
    """Create a sample module for import/export tests."""
    from app.models import Module
    m = Module(
        name='Test Module',
        slug='test-module',
        description='A test module',
        version='1.0.0',
        author='Test',
        enabled=True,
    )
    _db.session.add(m)
    _db.session.commit()
    return m


@pytest.fixture
def sample_script(app_context, sample_module):
    """Create a sample script attached to sample_module."""
    from app.models import Script
    s = Script(
        module_id=sample_module.id,
        name='test_script',
        language='python',
        source_code='_result = "hello world"',
        description='Test script',
    )
    _db.session.add(s)
    _db.session.commit()
    return s
