"""T4–T7: CI, dependency pinning, and deployment configuration guards."""
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent


def _read(relative):
    return (ROOT / relative).read_text(encoding='utf-8')


class TestDependencyPins:
    def test_runtime_requirements_are_exactly_pinned(self):
        lines = [
            line.strip() for line in _read('requirements.txt').splitlines()
            if line.strip() and not line.lstrip().startswith('#')
        ]
        assert lines
        for line in lines:
            assert re.match(r'^[A-Za-z0-9_.-]+==[A-Za-z0-9_.-]+$', line), line

        names = {line.split('==')[0].lower() for line in lines}
        assert {'chardet', 'defusedxml', 'gunicorn', 'requests'} <= names
        assert 'pytest' not in names

    def test_dev_and_security_requirements_are_declared(self):
        dev = _read('requirements-dev.txt')
        assert '-r requirements.txt' in dev
        for tool in ('pytest==', 'pytest-cov==', 'flake8=='):
            assert tool in dev

        security = _read('requirements-security.txt')
        for tool in ('bandit==', 'pip-audit=='):
            assert tool in security


class TestCiWorkflow:
    def test_workflow_has_matrix_coverage_and_guardrails(self):
        workflow = _read('.github/workflows/ci.yml')
        assert 'permissions:' in workflow
        assert 'contents: read' in workflow
        assert 'timeout-minutes:' in workflow
        for version in ('3.11', '3.12', '3.13'):
            assert f"'{version}'" in workflow
        assert 'pip check' in workflow
        assert '--cov-fail-under=' in workflow
        assert 'flake8 app/ tests/' in workflow
        assert 'docker build' in workflow
        assert 'bandit -r app' in workflow
        assert 'pip-audit -r requirements.txt' in workflow

    def test_dockerfile_uses_production_server(self):
        dockerfile = _read('Dockerfile')
        assert 'FROM python:3.11-slim' in dockerfile
        assert 'pip install --no-cache-dir -r requirements.txt' in dockerfile
        assert 'CMD ["gunicorn"' in dockerfile

    def test_compose_sqlite_default_uses_flask_instance_path(self):
        compose = _read('docker-compose.yml')
        assert 'DATABASE_URL=${DATABASE_URL:-sqlite:///data.db}' in compose
        assert 'sqlite:///instance/data.db' not in compose

    def test_compose_plain_http_can_keep_session_cookies(self):
        compose = _read('docker-compose.yml')
        assert 'SESSION_COOKIE_SECURE=${SESSION_COOKIE_SECURE:-false}' in compose
