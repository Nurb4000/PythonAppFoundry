from flask import Blueprint, request, redirect, url_for, flash, session
from app.services.csrf import csrf_protect
from app.services.admin_utils import platform_admin_required, render_admin
from app.services.audit import log_audit
from app.services.backup import create_backup
import os
import time
from importlib import import_module
from sqlalchemy.engine import make_url

db_migration_bp = Blueprint('db_migration', __name__)


def _is_postgres_url(url):
    """Return True for every SQLAlchemy PostgreSQL URL spelling."""
    try:
        return make_url(url).get_backend_name() == 'postgresql'
    except (TypeError, ValueError):
        return False


@db_migration_bp.route('/')
@platform_admin_required
def migration_page():
    """Show database migration page."""
    from app import db
    current_db_url = db.engine.url.__str__()

    # Get current database info
    backend = db.engine.url.get_backend_name()
    db_info = {
        'url': current_db_url,
        'type': 'SQLite' if backend == 'sqlite' else 'PostgreSQL',
    }

    # Check if migration is pending
    pending_target = session.get('migration_target')

    return render_admin('Database Migration', 'admin/db_migration/index.html',
                        db_info=db_info, pending_target=pending_target)


@db_migration_bp.route('/start', methods=['POST'])
@platform_admin_required
@csrf_protect
def start_migration():
    """Start the database migration process."""
    new_db_url = request.form.get('new_db_url', '').strip()

    if not new_db_url:
        flash('Please provide a database URL.', 'error')
        return redirect(url_for('admin.db_migration.migration_page'))

    # Validate the database URL format
    if not _validate_db_url(new_db_url):
        flash('Invalid database URL format. Expected: postgresql://user:pass@host:port/dbname', 'error')
        return redirect(url_for('admin.db_migration.migration_page'))

    # Check if source and target are the same
    from app import db
    current_db_url = db.engine.url.__str__()
    if current_db_url == new_db_url:
        flash('Source and target databases cannot be the same.', 'error')
        return redirect(url_for('admin.db_migration.migration_page'))

    # Store migration params in session for the execute step
    session['migration_target'] = new_db_url
    session['migration_started_at'] = time.time()

    flash('Migration parameters saved. Click "Execute Migration" to begin.', 'info')
    return redirect(url_for('admin.db_migration.migration_page'))


@db_migration_bp.route('/execute', methods=['POST'])
@platform_admin_required
@csrf_protect
def execute_migration():
    """Execute the database migration."""
    from app import db

    # Get migration params from session
    target_db_url = session.get('migration_target')

    if not target_db_url:
        flash('No migration target configured. Please start a new migration first.', 'error')
        return redirect(url_for('admin.db_migration.migration_page'))

    # Check the installed driver before any backup or destructive step.
    if _is_postgres_url(target_db_url):
        try:
            import_module('psycopg2')
        except ImportError:
            flash('PostgreSQL driver not found; reinstall the pinned runtime dependencies.', 'error')
            return redirect(url_for('admin.db_migration.migration_page'))

    # Create backup before migration
    try:
        backup_path = create_backup()
        log_audit('backup_before_migration', 'database', details=f'Backup created: {os.path.basename(backup_path)}')
        flash(f'Pre-migration backup created: {os.path.basename(backup_path)}', 'info')
    except Exception as e:
        flash(f'Failed to create backup: {e}', 'error')
        return redirect(url_for('admin.db_migration.migration_page'))

    # Execute migration
    try:
        from app.services.db_migration import export_database, import_to_new_database, verify_migration

        # Step 1: Export current database
        flash('Step 1/4: Exporting data from current database...', 'info')
        exported_data = export_database(db.session)

        # Step 2: Import to new database
        flash('Step 2/4: Importing data into new database...', 'info')
        import_results = import_to_new_database(exported_data, target_db_url)

        if import_results['tables_failed'] > 0:
            flash(
                f'Warning: {import_results["tables_failed"]} table(s) failed '
                'to import. Check logs for details.',
                'warning',
            )

        # Step 3: Verify migration
        from sqlalchemy import create_engine
        new_engine = create_engine(target_db_url)
        flash('Step 3/4: Verifying migration...', 'info')
        verification = verify_migration(exported_data, new_engine)

        # Step 4: Report results
        if verification['tables_mismatched'] == 0:
            log_audit('database_migrated', 'database', details=f'Migrated to: {target_db_url}')
            flash(
                f'Success! Migrated {import_results["total_rows"]} rows across '
                f'{import_results["tables_imported"]} tables. Verification passed.',
                'success',
            )
        else:
            error_details = []
            for detail in verification['details']:
                if detail.get('status') == 'mismatch':
                    error_details.append(
                        f'{detail["table"]}: expected {detail["original_count"]}, got {detail["new_count"]}')

            flash(
                'Migration completed with issues. '
                f'{verification["tables_mismatched"]} table(s) have row count '
                'mismatches: ' + "; ".join(error_details),
                'warning',
            )

        # Clean up session data
        session.pop('migration_target', None)
        session.pop('migration_started_at', None)

    except Exception as e:
        flash(f'Migration failed: {e}', 'error')
        import traceback
        traceback.print_exc()

    return redirect(url_for('admin.db_migration.migration_page'))


@db_migration_bp.route('/cancel', methods=['POST'])
@platform_admin_required
@csrf_protect
def cancel_migration():
    """Cancel pending migration."""
    session.pop('migration_target', None)
    session.pop('migration_started_at', None)
    flash('Migration cancelled.', 'info')
    return redirect(url_for('admin.db_migration.migration_page'))


def _validate_db_url(url):
    """Accept normalized SQLite/PostgreSQL URLs supported by SQLAlchemy."""
    try:
        parsed = make_url(url)
        backend = parsed.get_backend_name()
    except (TypeError, ValueError):
        return False
    if backend == 'postgresql':
        return bool(parsed.database)
    if backend == 'sqlite':
        return bool(parsed.database)
    return False
