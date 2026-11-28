"""Scheduler service with app-state-backed storage for multi-process support.

Global variables ``_scheduler``, ``_app``, and ``_last_run_guard`` are now
proxied through :class:`~app.services.app_state.AppState` so each Gunicorn
worker maintains its own isolated copy.  The module-level names remain for
backwards compatibility with existing imports.
"""
import logging
import os
import threading
import time
from datetime import datetime, timezone, timedelta

from app import db
from app.models import ScheduledTask, Setting
from app.services.script_runner import execute_script
from app.services.async_executor import submit_script

logger = logging.getLogger(__name__)


def _get_state():
    """Get the AppState, falling back to module-level globals for compat."""
    try:
        from flask import current_app
        from app.services.app_state import get_state
        return get_state(current_app._get_current_object())
    except RuntimeError:
        # Outside app context — use module-level fallbacks
        return _ModuleState()


def get_scheduler():
    """Return the live scheduler from AppState.

    The module-level ``_scheduler`` alias is intentionally *not* authoritative:
    it is initialised to ``None`` at import time and is never updated when
    ``init_scheduler()`` stores the real scheduler in AppState. Health checks
    and the dashboard must use this accessor instead (Phase 1, C6).
    """
    return _get_state().scheduler


class _ModuleState:
    """Backwards-compatible module-level state (used outside app context)."""
    scheduler = None
    scheduler_app = None
    last_run_guard = {}


def register_task(task):
    state = _get_state()
    sched = state.scheduler
    if sched is None:
        return

    from apscheduler.triggers.cron import CronTrigger

    parts = task.cron_expression.strip().split()
    if len(parts) != 5:
        return

    try:
        trigger = CronTrigger(
            minute=parts[0],
            hour=parts[1],
            day=parts[2],
            month=parts[3],
            day_of_week=parts[4],
        )

        sched.add_job(
            func=run_task_wrapper,
            trigger=trigger,
            id=f'task_{task.id}',
            args=[task.tenant_id, task.id],
            replace_existing=True,
            name=task.name,
        )
        job = sched.get_job(f'task_{task.id}')
        if job and job.next_run_time:
            task.next_run = job.next_run_time.astimezone(timezone.utc).replace(tzinfo=None)
    except Exception as e:
        logger.error(f'Failed to register task {task.name}: {e}')


def run_task_wrapper(tenant_id, task_id):
    state = _get_state()
    app = state.scheduler_app
    if app is None:
        return
    now = datetime.now(timezone.utc)
    # Tenant IDs are part of the guard key so identical task IDs in other
    # tenants cannot suppress a legitimate run.
    guard_key = f'{tenant_id}:{task_id}'
    last = state.last_run_guard.get(guard_key)
    if last and now - last < timedelta(seconds=60):
        logger.info(f'Dedup guard blocked task {guard_key} — last run {last} now={now}')
        return
    state.last_run_guard[guard_key] = now

    from app.services.tenant import tenant_context
    with app.app_context(), tenant_context(tenant_id):
        task = db.session.get(ScheduledTask, task_id)
        if not task or not task.enabled:
            return
        sched = state.scheduler
        job_count = len(sched.get_jobs()) if sched else 0
        logger.info(f'Running task: {task.name} PID={os.getpid()} thread={threading.get_ident()} jobs={job_count}')
        task.last_run = now
        job = sched.get_job(f'task_{task.id}') if sched else None
        if job and job.next_run_time:
            task.next_run = job.next_run_time.astimezone(timezone.utc).replace(tzinfo=None)
        db.session.commit()
        if task.script:
            submit_script(
                task.script,
                source_type='task',
                source_name=task.name,
                extra_globals={
                    'task_id': task.id,
                    'task_name': task.name,
                },
            )


def _run_script_in_app_context(app, script, name, tenant_id=None):
    from app.services.tenant import tenant_context
    with app.app_context(), tenant_context(tenant_id or 1):
        execute_script(script, source_type='task', source_name=name)


def _check_query_reports():
    """Check and execute scheduled query reports.

    Cron matching is delegated to APScheduler's ``CronTrigger.matches()`` (the
    same engine used for scheduled tasks) so that full cron syntax — named
    days/months, ranges with steps, day-of-week aliases, etc. — is evaluated
    correctly instead of the old hand-rolled matcher.
    """
    from apscheduler.triggers.cron import CronTrigger
    from app.models import QueryReport
    now = datetime.now(timezone.utc)
    queries = db.session.query(QueryReport).filter(
        QueryReport.schedule_cron != '',
        QueryReport.schedule_cron.isnot(None),
    ).all()
    for q in queries:
        try:
            parts = q.schedule_cron.strip().split()
            if len(parts) != 5:
                continue
            trigger = CronTrigger(
                minute=parts[0], hour=parts[1], day=parts[2],
                month=parts[3], day_of_week=parts[4], timezone=timezone.utc,
            )
            minute_start = now.replace(second=0, microsecond=0)
            window_end = minute_start + timedelta(seconds=59)
            next_fire = trigger.get_next_fire_time(minute_start - timedelta(seconds=1), window_end)
            if next_fire is None or next_fire > window_end:
                continue
            if q.last_run and (now - q.last_run).total_seconds() < 60:
                continue
            from app.services.tenant_sql import execute_tenant_sql
            cols, rows = execute_tenant_sql(q.sql)
            if q.email_to and q.email_subject:
                output = [','.join(cols)]
                for row in rows:
                    output.append(','.join(str(v) if v is not None else '' for v in row))
                body = '\n'.join(output)
                try:
                    from app.services.script_runner import _send_email
                    _send_email(to=q.email_to, subject=q.email_subject, body=body)
                except Exception as e:
                    logger.warning(f'Query report email failed for "{q.name}": {e}')
            q.last_run = now
            db.session.commit()
        except Exception as e:
            logger.warning(f'Scheduled query report "{q.name}" failed: {e}')


_SYSTEM_JOBS = (
    '_query_report_check', '_incoming_mail_check', '_backup_maintenance',
    '_delivery_maintenance',
)


def _ensure_system_jobs(sched):
    """Add the always-on system jobs if they are missing (Phase 1, C5)."""
    jobs = {job.id for job in sched.get_jobs()}
    if '_query_report_check' not in jobs:
        sched.add_job(
            func=_check_query_reports_wrapper,
            trigger='interval',
            minutes=1,
            id='_query_report_check',
            replace_existing=True,
            name='Query Report Check',
        )
    if '_incoming_mail_check' not in jobs:
        sched.add_job(
            func=_check_incoming_mail_wrapper,
            trigger='interval',
            minutes=1,
            id='_incoming_mail_check',
            replace_existing=True,
            name='Incoming Mail Check',
        )
    if '_backup_maintenance' not in jobs:
        sched.add_job(
            func=_backup_maintenance_wrapper,
            trigger='interval',
            minutes=1,
            id='_backup_maintenance',
            replace_existing=True,
            name='Backup Maintenance',
        )
    if '_delivery_maintenance' not in jobs:
        sched.add_job(
            func=_delivery_maintenance_wrapper,
            trigger='interval',
            minutes=1,
            id='_delivery_maintenance',
            replace_existing=True,
            name='Delivery Maintenance',
        )


def _scheduler_lock_path(app):
    """Path to the cross-process lock file used for leader election."""
    return os.path.join(app.instance_path, 'scheduler.lock')


def _start_election_monitor(app, state):
    """Try periodically to take over if the current leader worker dies."""
    if getattr(state, '_scheduler_monitor', None) is not None:
        return

    def monitor():
        while True:
            time.sleep(30)
            if state.scheduler is not None:
                return
            with app.app_context():
                _try_become_scheduler(app, state, monitor=False)

    thread = threading.Thread(
        target=monitor, name='paf-scheduler-election', daemon=True
    )
    state._scheduler_monitor = thread
    thread.start()


def _try_become_scheduler(app, state, monitor=True):
    """Take the scheduler lock; non-leaders keep a takeover monitor (C3)."""
    from app.services.process_lock import try_lock

    if state.scheduler is not None:
        return True
    handle = try_lock(_scheduler_lock_path(app))
    if handle is None:
        logger.info(
            'Scheduler is owned by another process; this worker (PID=%s) '
            'will not run scheduled jobs', os.getpid(),
        )
        if monitor:
            _start_election_monitor(app, state)
        return False

    state.scheduler_lock = handle
    try:
        _start_scheduler(app, state)
    except Exception:
        from app.services.process_lock import release_lock
        release_lock(handle)
        state.scheduler_lock = None
        raise
    return True


def _start_scheduler(app, state):
    """Start APScheduler and register all jobs in the elected leader."""
    from apscheduler.schedulers.background import BackgroundScheduler

    state.scheduler = BackgroundScheduler()
    state.scheduler.start()

    from app.services.tenant import iter_tenant_ids, tenant_context

    registered = 0
    with app.app_context():
        for tenant_id in iter_tenant_ids():
            with tenant_context(tenant_id):
                for task in db.session.query(ScheduledTask).filter_by(enabled=True).all():
                    register_task(task)
                    registered += 1
                db.session.commit()
        _ensure_system_jobs(state.scheduler)

    logger.info(
        f'Scheduler started PID={os.getpid()} '
        f'tasks={registered} jobs={len(state.scheduler.get_jobs())}'
    )


def init_scheduler(app):
    """Initialize the scheduler only in the elected leader process (C3)."""
    from app.services.app_state import get_state
    state = get_state(app)
    state.scheduler_app = app

    if state.scheduler is not None:
        logger.info(f'Scheduler already running PID={os.getpid()}')
        return

    try:
        _try_become_scheduler(app, state)
    except ImportError:
        logger.info('APScheduler not installed — scheduler disabled')
    except Exception as e:
        logger.error(f'Scheduler init failed: {e}')


def _check_query_reports_wrapper():
    state = _get_state()
    app = state.scheduler_app
    if app is None:
        return
    from app.services.tenant import iter_tenant_ids, tenant_context
    with app.app_context():
        for tenant_id in iter_tenant_ids():
            with tenant_context(tenant_id):
                _check_query_reports()


def _check_incoming_mail():
    from app.services.incoming_mail import poll_incoming_mail
    try:
        poll_interval = int(Setting.get('imap_poll_interval', '5'))
    except (ValueError, TypeError):
        poll_interval = 5
    now = datetime.now(timezone.utc)
    state = _get_state()
    last = state.last_run_guard.get('_imap')
    if last and (now - last).total_seconds() < poll_interval * 60:
        return
    state.last_run_guard['_imap'] = now
    try:
        poll_incoming_mail()
    except Exception as e:
        logger.warning(f'Incoming mail poll failed: {e}')


def _check_incoming_mail_wrapper():
    state = _get_state()
    app = state.scheduler_app
    if app is None:
        return
    from app.services.tenant import iter_tenant_ids, tenant_context
    with app.app_context():
        for tenant_id in iter_tenant_ids():
            with tenant_context(tenant_id):
                _check_incoming_mail()


def _backup_maintenance():
    """Prune old backups and take scheduled snapshots (Phase 2, F4)."""
    from app.services.backup import backup_due, cleanup_old_backups, create_backup

    state = _get_state()
    now = datetime.now(timezone.utc)

    last_cleanup = state.last_run_guard.get('_backup_cleanup')
    if not last_cleanup or now - last_cleanup >= timedelta(hours=1):
        cleanup_old_backups()
        state.last_run_guard['_backup_cleanup'] = now

    last_backup = state.last_run_guard.get('_backup')
    if backup_due(last_backup, now):
        create_backup(trigger='scheduled')
        state.last_run_guard['_backup'] = now
        logger.info('Scheduled database backup created')


def _backup_maintenance_wrapper():
    state = _get_state()
    app = state.scheduler_app
    if app is None:
        return
    with app.app_context():
        try:
            _backup_maintenance()
        except Exception as exc:
            logger.error(f'Backup maintenance failed: {exc}')


def _delivery_maintenance():
    """Flush the email outbox and prune the webhook ledger (Phase 2, F8)."""
    from app.services.delivery import flush_email_outbox, purge_webhook_deliveries

    state = _get_state()
    now = datetime.now(timezone.utc)
    sent, failed = flush_email_outbox()
    if sent or failed:
        logger.info('Email outbox flush: sent=%s failed=%s', sent, failed)

    last_purge = state.last_run_guard.get('_webhook_delivery_purge')
    if not last_purge or now - last_purge >= timedelta(hours=1):
        removed = purge_webhook_deliveries()
        state.last_run_guard['_webhook_delivery_purge'] = now
        if removed:
            logger.info('Purged %s old webhook deliveries', removed)


def _delivery_maintenance_wrapper():
    state = _get_state()
    app = state.scheduler_app
    if app is None:
        return
    from app.services.tenant import iter_tenant_ids, tenant_context
    with app.app_context():
        for tenant_id in iter_tenant_ids():
            with tenant_context(tenant_id):
                try:
                    _delivery_maintenance()
                except Exception as exc:
                    logger.error(f'Delivery maintenance failed for tenant {tenant_id}: {exc}')


def refresh_tasks():
    """Reload user tasks without dropping the always-on system jobs (C5)."""
    state = _get_state()
    sched = state.scheduler
    if sched is None:
        return
    from app.services.tenant import iter_tenant_ids, tenant_context

    for job in sched.get_jobs():
        if job.id.startswith('task_'):
            sched.remove_job(job.id)
    for tenant_id in iter_tenant_ids():
        with tenant_context(tenant_id):
            for task in db.session.query(ScheduledTask).filter_by(enabled=True).all():
                register_task(task)
            db.session.commit()
    _ensure_system_jobs(sched)


# ── Backwards-compatible module-level proxies ────────────────────────────────
# These are read dynamically from AppState so existing imports like
# ``from app.services.scheduler import _scheduler`` continue to work.

class _SchedulerProxy:
    """Lazy proxy that forwards attribute access to AppState.scheduler."""

    def __bool__(self):
        return get_scheduler() is not None

    def __getattr__(self, name):
        sched = get_scheduler()
        if sched is None:
            if name == 'get_jobs':
                return list
            raise AttributeError('scheduler is not initialized')
        return getattr(sched, name)

    @property
    def scheduler(self):
        return get_scheduler()


# Module-level aliases for backwards compatibility. ``_scheduler`` is a lazy
# proxy so old imports see the live AppState scheduler rather than a stale
# ``None`` (Phase 1, C6). New code should call get_scheduler() directly.
_scheduler = _SchedulerProxy()
_app = None
_last_run_guard = {}
