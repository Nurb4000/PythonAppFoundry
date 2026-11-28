from flask import Blueprint, redirect, url_for, flash
import os

from app.services.backup import BackupVerificationError
from app.services.csrf import csrf_protect
from app.services.admin_utils import platform_admin_required, render_admin
from app.services.audit import log_audit

backup_bp = Blueprint('backup', __name__)


@backup_bp.route('/')
@platform_admin_required
def backup_database():
    """Render a confirmation page; creating a backup requires a POST (S14)."""
    return render_admin('Create Backup', 'admin/backup/create_confirm.html')


@backup_bp.route('/create', methods=['POST'])
@platform_admin_required
@csrf_protect
def create_backup_route():
    """Create a checksummed database backup."""
    from app.services.backup import create_backup

    try:
        backup_path = create_backup()
    except Exception as exc:
        flash(f'Backup failed: {exc}', 'error')
        return redirect(url_for('admin.dashboard.dashboard'))

    filename = os.path.basename(backup_path)
    log_audit('create', 'backup', details=filename)
    flash(f'Backup created: {filename}')
    return redirect(url_for('admin.backup.list_backups'))


@backup_bp.route('/list')
@platform_admin_required
def list_backups():
    """List available backups with verification status."""
    from app.services.backup import list_backups as _list_backups

    backups = _list_backups()
    return render_admin('Backups', 'admin/backup/list.html', backups=backups)


@backup_bp.route('/<path:path>/download')
@platform_admin_required
def download_backup(path):
    """Download a verified backup file."""
    from app.services.backup import download_backup as _download

    try:
        return _download(path)
    except (BackupVerificationError, FileNotFoundError) as exc:
        flash(f'Backup unavailable: {exc}', 'error')
    return redirect(url_for('admin.backup.list_backups'))


@backup_bp.route('/<path:path>/delete', methods=['POST'])
@platform_admin_required
@csrf_protect
def delete_backup(path):
    """Delete a backup file and its manifest."""
    from app.services.backup import delete_backup as _delete

    try:
        _delete(path)
    except (BackupVerificationError, FileNotFoundError, OSError) as exc:
        flash(f'Backup not deleted: {exc}', 'error')
    else:
        log_audit('delete', 'backup', details=path)
        flash(f'Backup {path} deleted')
    return redirect(url_for('admin.backup.list_backups'))


@backup_bp.route('/restore/<path:path>', methods=['POST'])
@platform_admin_required
@csrf_protect
def restore_backup(path):
    """Restore only after checksum, SQLite, and schema preflight checks."""
    from app.services.backup import restore_backup as _restore

    try:
        manifest = _restore(path)
    except (BackupVerificationError, FileNotFoundError, OSError) as exc:
        log_audit('restore_rejected', 'backup', details=f'{path}: {exc}')
        flash(f'Restore failed: {exc}', 'error')
    else:
        log_audit(
            'restore', 'backup',
            details=f'{path} (revision={manifest.get("alembic_revision")})',
        )
        flash(
            f'Database restored from {path}. Restart the application to '
            'apply migrations if needed.'
        )
    return redirect(url_for('admin.backup.list_backups'))
