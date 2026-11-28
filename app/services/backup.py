"""Database backup and restore utilities with integrity guarantees.

Backups are consistent SQLite snapshots (taken through the sqlite3 backup API
rather than a raw file copy) and are accompanied by a JSON manifest containing
a SHA-256 digest and the source Alembic revision. Restore refuses files whose
manifest is missing/stale, whose checksum changed, whose SQLite pages are
corrupt, or whose revision differs from the live database.
"""
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
from contextlib import closing
from datetime import datetime, timezone, timedelta

from flask import current_app, send_file

logger = logging.getLogger(__name__)

MANIFEST_SCHEMA_VERSION = 1
_BACKUP_NAME = re.compile(r'^database_[0-9]{8}_[0-9]{6}_[0-9]{6}\.db$')


class BackupVerificationError(ValueError):
    """Raised when a backup fails its integrity or compatibility checks."""


def _backup_dir(backup_dir=None):
    return backup_dir or os.path.join(current_app.instance_path, 'backups')


def _db_path():
    """Resolve the configured SQLite database path."""
    db_uri = current_app.config.get('SQLALCHEMY_DATABASE_URI', '')
    if db_uri.startswith('sqlite:///'):
        db_path = db_uri[10:]
    elif db_uri.startswith('sqlite://'):
        db_path = db_uri[9:]
    else:
        raise ValueError(f'Unsupported database URI: {db_uri}')

    if not os.path.isabs(db_path):
        db_path = os.path.join(current_app.root_path, '..', db_path)
    return os.path.normpath(db_path)


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _alembic_revision(db_path):
    """Return the schema revision recorded in a SQLite database, if any."""
    if not os.path.exists(db_path):
        return None
    with closing(sqlite3.connect(db_path)) as conn:
        tables = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if 'alembic_version' not in tables:
            return None
        row = conn.execute('SELECT version_num FROM alembic_version').fetchone()
    return row[0] if row else None


def _manifest_path(backup_path):
    return backup_path + '.json'


def _write_manifest(backup_path, revision, trigger):
    stat = os.stat(backup_path)
    manifest = {
        'schema_version': MANIFEST_SCHEMA_VERSION,
        'filename': os.path.basename(backup_path),
        'created_at': datetime.now(timezone.utc).isoformat(),
        'size': stat.st_size,
        'sha256': _sha256(backup_path),
        'alembic_revision': revision,
        'source_db': os.path.basename(_db_path()),
        'trigger': trigger,
    }
    manifest_path = _manifest_path(backup_path)
    temp_path = manifest_path + '.tmp'
    with open(temp_path, 'w', encoding='utf-8') as handle:
        json.dump(manifest, handle, sort_keys=True, indent=2)
    os.chmod(temp_path, 0o600)
    os.replace(temp_path, manifest_path)
    return manifest


def _load_manifest(backup_path):
    manifest_path = _manifest_path(backup_path)
    if not os.path.exists(manifest_path):
        raise BackupVerificationError(
            'Backup has no integrity manifest; refusing to use it'
        )
    try:
        with open(manifest_path, encoding='utf-8') as handle:
            manifest = json.load(handle)
    except (OSError, ValueError) as exc:
        raise BackupVerificationError(f'Unreadable backup manifest: {exc}')

    if manifest.get('schema_version') != MANIFEST_SCHEMA_VERSION:
        raise BackupVerificationError('Unsupported backup manifest version')
    if manifest.get('filename') != os.path.basename(backup_path):
        raise BackupVerificationError('Backup manifest filename mismatch')
    if not isinstance(manifest.get('sha256'), str):
        raise BackupVerificationError('Backup manifest has no checksum')
    return manifest


def create_backup(backup_dir=None, trigger='manual'):
    """Create a verified SQLite snapshot and return its path."""
    backup_dir = _backup_dir(backup_dir)
    os.makedirs(backup_dir, exist_ok=True)

    db_path = _db_path()
    if not os.path.exists(db_path):
        raise FileNotFoundError(f'Database file not found: {db_path}')

    timestamp = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')
    backup_path = os.path.join(backup_dir, f'database_{timestamp}.db')
    temp_path = backup_path + '.tmp'

    try:
        with closing(sqlite3.connect(db_path)) as source, \
                closing(sqlite3.connect(temp_path)) as destination:
            source.backup(destination)
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, backup_path)
        _write_manifest(backup_path, _alembic_revision(db_path), trigger)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)

    logger.info('Created %s database backup: %s', trigger, backup_path)
    return backup_path


def _resolve_backup_path(filename, backup_dir=None):
    """Resolve a known backup filename, rejecting traversal and stray files."""
    if not isinstance(filename, str) or not _BACKUP_NAME.match(filename):
        raise BackupVerificationError('Invalid backup filename')
    backup_dir = _backup_dir(backup_dir)
    path = os.path.realpath(os.path.join(backup_dir, filename))
    if os.path.dirname(path) != os.path.realpath(backup_dir):
        raise BackupVerificationError('Backup path escapes the backup directory')
    if not os.path.isfile(path):
        raise FileNotFoundError(f'Backup file not found: {filename}')
    return path


def verify_backup(backup_path, backup_dir=None):
    """Verify checksum, SQLite integrity, and schema revision.

    Returns the verified manifest. Raises :class:`BackupVerificationError` on
    any failure so callers cannot accidentally restore an unreliable backup.
    """
    path = _resolve_backup_path(os.path.basename(backup_path), backup_dir)
    manifest = _load_manifest(path)

    actual_size = os.stat(path).st_size
    if manifest.get('size') != actual_size:
        raise BackupVerificationError('Backup size does not match its manifest')
    if _sha256(path) != manifest['sha256']:
        raise BackupVerificationError('Backup checksum mismatch')

    with closing(sqlite3.connect(f'file:{path}?mode=ro', uri=True)) as conn:
        result = conn.execute('PRAGMA integrity_check').fetchone()
    if not result or result[0] != 'ok':
        raise BackupVerificationError('Backup failed SQLite integrity check')

    current_revision = _alembic_revision(_db_path())
    backup_revision = manifest.get('alembic_revision')
    if current_revision and backup_revision and current_revision != backup_revision:
        raise BackupVerificationError(
            f'Backup schema {backup_revision} does not match '
            f'current schema {current_revision}'
        )
    return manifest


def list_backups(backup_dir=None):
    """List backups with manifest metadata and verification status."""
    backup_dir = _backup_dir(backup_dir)
    if not os.path.exists(backup_dir):
        return []

    backups = []
    for filename in sorted(os.listdir(backup_dir)):
        if not _BACKUP_NAME.match(filename):
            continue
        filepath = os.path.join(backup_dir, filename)
        if not os.path.isfile(filepath):
            continue
        stat = os.stat(filepath)
        created_at = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
        entry = {
            'filename': filename,
            'path': filepath,
            'size': stat.st_size,
            'created_at': created_at,
            'alembic_revision': None,
            'verified': False,
        }
        try:
            manifest = verify_backup(filepath, backup_dir)
        except (BackupVerificationError, FileNotFoundError):
            pass
        else:
            entry['verified'] = True
            entry['alembic_revision'] = manifest.get('alembic_revision')
            try:
                entry['created_at'] = datetime.fromisoformat(
                    manifest['created_at']
                )
            except (KeyError, ValueError):
                pass
        backups.append(entry)

    return sorted(backups, key=lambda item: item['created_at'], reverse=True)


def restore_backup(backup_path, backup_dir=None):
    """Restore a verified backup into the live SQLite database."""
    manifest = verify_backup(backup_path, backup_dir)

    from app import db
    db.session.remove()
    db.engine.dispose()

    db_path = _db_path()
    if os.path.exists(db_path):
        emergency = create_backup(backup_dir, trigger='emergency')
        logger.info('Created emergency backup before restore: %s', emergency)

    # Stale WAL/SHM files can otherwise be replayed over the restored image.
    for suffix in ('-wal', '-shm', '-journal'):
        sidecar = db_path + suffix
        if os.path.exists(sidecar):
            os.remove(sidecar)

    temp_path = db_path + '.restore_tmp'
    shutil.copy2(backup_path, temp_path)
    os.chmod(temp_path, 0o600)
    os.replace(temp_path, db_path)
    db.engine.dispose()

    logger.info(
        'Restored database from %s (revision=%s)',
        os.path.basename(backup_path), manifest.get('alembic_revision'),
    )
    return manifest


def download_backup(backup_path, backup_dir=None):
    """Send a verified backup file for download."""
    path = _resolve_backup_path(os.path.basename(backup_path), backup_dir)
    verify_backup(path, backup_dir)
    return send_file(
        path,
        as_attachment=True,
        download_name=os.path.basename(path),
        mimetype='application/octet-stream',
    )


def delete_backup(backup_path, backup_dir=None):
    """Delete a backup and its manifest."""
    path = _resolve_backup_path(os.path.basename(backup_path), backup_dir)
    os.remove(path)
    manifest_path = _manifest_path(path)
    if os.path.exists(manifest_path):
        os.remove(manifest_path)
    logger.info('Deleted backup: %s', os.path.basename(path))


def cleanup_old_backups(backup_dir=None, keep=None):
    """Retain the newest ``keep`` verified backups; return deleted filenames."""
    backup_dir = _backup_dir(backup_dir)
    if keep is None:
        keep = current_app.config.get('BACKUP_RETENTION_COUNT', 10)
    keep = max(1, int(keep))

    backups = [
        item for item in list_backups(backup_dir)
        if item['verified'] and item.get('alembic_revision')
    ]
    deleted = []
    for item in backups[keep:]:
        try:
            delete_backup(item['path'], backup_dir)
        except (BackupVerificationError, FileNotFoundError, OSError) as exc:
            logger.warning('Could not prune backup %s: %s', item['filename'], exc)
            continue
        deleted.append(item['filename'])
    if deleted:
        logger.info('Pruned %s old backup(s)', len(deleted))
    return deleted


def backup_due(last_backup_at, now=None):
    """Whether an automatic backup should be taken (F4 scheduler support)."""
    interval = current_app.config.get('BACKUP_AUTO_INTERVAL_MINUTES', 0)
    if interval <= 0:
        return False
    now = now or datetime.now(timezone.utc)
    if last_backup_at is None:
        return True
    return now - last_backup_at >= timedelta(minutes=interval)
