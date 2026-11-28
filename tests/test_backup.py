"""F4: backup manifests, integrity checks, restore preflight, and retention."""
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest


def _manifest_for(path):
    with open(path + '.json', encoding='utf-8') as handle:
        return json.load(handle)


class TestBackupIntegrity:
    def test_create_backup_writes_verified_manifest(self, app_context, tmp_path):
        from app.services.backup import create_backup, verify_backup

        path = create_backup(str(tmp_path))
        manifest = _manifest_for(path)

        assert os.path.basename(path).startswith('database_')
        assert manifest['trigger'] == 'manual'
        assert manifest['size'] == os.path.getsize(path)
        assert verify_backup(path, str(tmp_path))['sha256'] == manifest['sha256']

    def test_corrupt_backup_is_rejected_before_restore(self, app_context, tmp_path):
        from app.services.backup import (
            BackupVerificationError, create_backup, restore_backup, verify_backup,
        )

        path = create_backup(str(tmp_path))
        with open(path, 'r+b') as handle:
            handle.seek(64)
            handle.write(b'CORRUPTED!')

        with pytest.raises(BackupVerificationError):
            verify_backup(path, str(tmp_path))
        with pytest.raises(BackupVerificationError):
            restore_backup(path, str(tmp_path))

    def test_missing_or_mismatched_manifest_fails_closed(
            self, app_context, tmp_path):
        from app.services.backup import (
            BackupVerificationError, create_backup, verify_backup,
        )

        path = create_backup(str(tmp_path))
        os.remove(path + '.json')
        with pytest.raises(BackupVerificationError, match='manifest'):
            verify_backup(path, str(tmp_path))

        path = create_backup(str(tmp_path))
        manifest = _manifest_for(path)
        manifest['alembic_revision'] = 'old_revision'
        with open(path + '.json', 'w', encoding='utf-8') as handle:
            json.dump(manifest, handle)
        with pytest.raises(BackupVerificationError, match='schema'):
            verify_backup(path, str(tmp_path))

    def test_restore_replaces_database_and_keeps_emergency_backup(
            self, monkeypatch, tmp_path):
        from app import create_app
        from app.services.backup import create_backup, list_backups, restore_backup

        db_file = tmp_path / 'restore.db'
        monkeypatch.setenv('DATABASE_URL', f'sqlite:///{db_file}')
        monkeypatch.setenv('SECRET_KEY', 'restore-test-secret')
        monkeypatch.setenv('APP_DEBUG', 'true')
        monkeypatch.setenv('SESSION_COOKIE_SECURE', 'false')
        isolated = create_app()
        backup_dir = tmp_path / 'backups'

        with isolated.app_context():
            with sqlite3.connect(db_file) as conn:
                conn.execute('CREATE TABLE marker (id INTEGER PRIMARY KEY, value TEXT)')
                conn.execute("INSERT INTO marker (value) VALUES ('kept')")
            path = create_backup(str(backup_dir))
            with sqlite3.connect(db_file) as conn:
                conn.execute("UPDATE marker SET value = 'lost'")

            restore_backup(path, str(backup_dir))

            with sqlite3.connect(db_file) as conn:
                value = conn.execute('SELECT value FROM marker').fetchone()[0]
            assert value == 'kept'
            triggers = [
                _manifest_for(item['path'])['trigger']
                for item in list_backups(str(backup_dir))
            ]
            assert 'emergency' in triggers

    def test_retention_prunes_old_verified_backups(
            self, app, app_context, tmp_path):
        from app.services.backup import cleanup_old_backups, create_backup, list_backups

        monkeypatch_count = app.config['BACKUP_RETENTION_COUNT']
        app.config['BACKUP_RETENTION_COUNT'] = 2
        try:
            for _ in range(3):
                create_backup(str(tmp_path))
            deleted = cleanup_old_backups(str(tmp_path), keep=2)
        finally:
            app.config['BACKUP_RETENTION_COUNT'] = monkeypatch_count

        assert len(deleted) == 1
        assert len(list_backups(str(tmp_path))) == 2


class TestBackupScheduling:
    def test_scheduler_registers_backup_maintenance_job(self, app_context):
        from app.services.scheduler import _ensure_system_jobs

        class FakeScheduler:
            def __init__(self):
                self.ids = []

            def get_jobs(self):
                return []

            def add_job(self, **kwargs):
                self.ids.append(kwargs['id'])

        sched = FakeScheduler()
        _ensure_system_jobs(sched)
        assert '_backup_maintenance' in sched.ids

    def test_backup_maintenance_takes_scheduled_backup_when_due(
            self, app, app_context, monkeypatch, tmp_path):
        from app.services.app_state import get_state
        from app.services.backup import list_backups
        from app.services.scheduler import _backup_maintenance

        monkeypatch.setattr(app, 'instance_path', str(tmp_path))
        monkeypatch.setitem(app.config, 'BACKUP_AUTO_INTERVAL_MINUTES', 1)
        state = get_state(app)
        state.last_run_guard['_backup'] = datetime.now(timezone.utc) - timedelta(minutes=2)
        state.last_run_guard['_backup_cleanup'] = datetime.now(timezone.utc)

        _backup_maintenance()

        backups = list_backups(str(tmp_path / 'backups'))
        assert len(backups) == 1
        assert _manifest_for(backups[0]['path'])['trigger'] == 'scheduled'


class TestBackupAdmin:
    def test_admin_can_create_and_list_verified_backups(
            self, app, logged_in_client, monkeypatch, tmp_path):
        monkeypatch.setattr(app, 'instance_path', str(tmp_path))
        resp = logged_in_client.get('/__admin/backup/list')
        assert resp.status_code == 200

        with logged_in_client.session_transaction() as sess:
            token = sess.get('csrf_token')
            if not token:
                import secrets
                token = secrets.token_hex(32)
                sess['csrf_token'] = token
        resp = logged_in_client.post(
            '/__admin/backup/create',
            data={'csrf_token': token},
            follow_redirects=True,
        )
        assert resp.status_code == 200
        body = resp.get_data(as_text=True)
        assert 'Verified' in body
        assert 'Restore' in body
