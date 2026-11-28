"""Async script execution via ThreadPoolExecutor.

Provides background script execution for webhooks and scheduled tasks,
with status tracking via the ScriptExecution model.  The thread pool is now
managed through :class:`~app.services.app_state.AppState` so each Gunicorn
worker gets its own isolated pool.
"""
import faulthandler
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from flask import current_app
from app import db
from app.models import ScriptExecution, Setting
from app.services.script_runner import execute_script

logger = logging.getLogger(__name__)


def _get_script_timeout_seconds():
    """Return the configured script timeout in seconds (>= 0; 0 = unlimited)."""
    try:
        val = int(Setting.get('script_timeout', '30'))
    except (ValueError, TypeError):
        val = 30
    return val if val > 0 else 0


def _get_pool():
    """Get or create the thread pool via AppState.

    A changed worker setting never tears down a live pool: cancelling queued
    futures would silently drop executions (Phase 1, C8). The new size applies
    after the next process restart.
    """
    try:
        from app.services.app_state import get_state
        state = get_state(current_app._get_current_object())
        return state.get_or_create_pool()
    except RuntimeError:
        # Outside app context — fall back to module-level pool
        global _pool, _max_workers
        from concurrent.futures import ThreadPoolExecutor
        desired = int(Setting.get('async_workers', '4'))
        if _pool is None:
            _max_workers = desired
            _pool = ThreadPoolExecutor(max_workers=_max_workers, thread_name_prefix='paf-async')
        elif desired != _max_workers:
            logger.warning(
                'async_workers changed to %s but the live pool keeps %s workers '
                'until restart (queued executions are not cancelled)',
                desired, _max_workers,
            )
        return _pool


# Module-level fallback (used only outside app context)
_pool = None
_max_workers = 4


class AsyncCapacityExceeded(RuntimeError):
    """Raised when the global async execution cap is reached."""


def _reserve_execution(app, source_type, source_name, script, correlation_id):
    """Atomically reserve one queued execution slot.

    The count and insert happen in one SQL statement so all Gunicorn workers
    share the same cap (Phase 1, S7). Rows left behind by dead workers are
    recovered first so a crashed process cannot wedge the queue.
    """
    from sqlalchemy import text
    from app.services.tenant import get_current_tenant_id

    cap = int(app.config.get('ASYNC_MAX_CONCURRENT_EXECUTIONS', 50))
    stale_after = int(app.config.get('ASYNC_STALE_AFTER_SECONDS', 300))
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    tenant_id = get_current_tenant_id()

    if stale_after > 0:
        # Capacity and stale recovery are platform-wide by design: every worker
        # competes for one shared queue. This raw statement deliberately has no
        # tenant predicate and only touches stale rows from dead workers.
        db.session.execute(
            text("UPDATE script_executions SET status = 'error', "
                 "error_message = 'Recovered stale execution after worker restart' "
                 "WHERE status IN ('queued', 'running') "
                 "AND COALESCE(started_at, created_at) < :cutoff"),
            {'cutoff': now - timedelta(seconds=stale_after)},
        )

    if cap <= 0:
        execution = ScriptExecution(
            source_type=source_type,
            source_name=source_name or script.name,
            script_name=script.name,
            module_id=script.module_id,
            correlation_id=correlation_id,
            status='queued',
        )
        db.session.add(execution)
        db.session.commit()
        return execution.id

    bind = db.session.bind
    if bind is not None and bind.dialect.name == 'postgresql':
        db.session.execute(text('SELECT pg_advisory_xact_lock(104729)'))

    result = db.session.execute(
        text("INSERT INTO script_executions "
             "(source_type, source_name, script_name, module_id, "
             "correlation_id, status, created_at, tenant_id) "
             "SELECT :source_type, :source_name, :script_name, :module_id, "
             ":correlation_id, 'queued', :created_at, :tenant_id "
             "WHERE (SELECT COUNT(*) FROM script_executions "
             "WHERE status IN ('queued', 'running')) < :cap"),
        {
            'source_type': source_type,
            'source_name': (source_name or script.name)[:200],
            'script_name': script.name[:200],
            'module_id': script.module_id,
            'correlation_id': correlation_id[:100] if correlation_id else None,
            'created_at': now,
            'cap': cap,
            'tenant_id': tenant_id,
        },
    )
    if not result.rowcount:
        db.session.rollback()
        raise AsyncCapacityExceeded(
            f'Async execution queue full ({cap} concurrent jobs); try again later'
        )
    exec_id = result.lastrowid
    db.session.commit()
    return exec_id


def submit_script(script, source_type='webhook', source_name=None,
                  extra_globals=None, correlation_id=None):
    """Submit a script for background execution.

    Returns the ScriptExecution.id for status polling.
    """
    # Capture the app object at submit time so background threads can use it
    from app.services.tenant import get_current_tenant_id

    app = current_app._get_current_object()
    tenant_id = get_current_tenant_id()
    exec_id = _reserve_execution(
        app, source_type, source_name or script.name, script, correlation_id
    )
    pool = _get_pool()
    pool.submit(_run_script, app, exec_id, script, extra_globals or {}, tenant_id)

    logger.info(f'Queued async execution {exec_id}: {source_type}:{source_name or script.name}')
    return exec_id


def _run_script(app, execution_id, script, extra_globals, tenant_id=None):
    """Background thread: execute script and update status."""
    from app.services.tenant import tenant_context

    with app.app_context(), tenant_context(tenant_id):
        execution = db.session.get(ScriptExecution, execution_id)
        if not execution:
            return

        # Async scripts run on a worker thread, where SIGALRM timeouts do not
        # fire. CPython cannot kill a thread, so the watchdog records the
        # timeout in the execution status and dumps a traceback: operators can
        # see the hang instead of a permanently "running" job (Phase 1, C8).
        timeout = _get_script_timeout_seconds()
        watchdog_done = threading.Event()
        timed_out = threading.Event()
        watchdog_thread = None
        if timeout:
            def _watchdog():
                time.sleep(timeout)
                if watchdog_done.is_set():
                    return
                timed_out.set()
                logger.warning(
                    'Async execution %s exceeded %ss timeout; dumping traceback '
                    '(restart or scale async_workers to recover the worker pool)',
                    execution_id, timeout,
                )
                faulthandler.dump_traceback()
                try:
                    # Separate thread => separate scoped session.
                    with app.app_context(), tenant_context(tenant_id):
                        row = db.session.get(ScriptExecution, execution_id)
                        if row is not None and row.status == 'running':
                            row.status = 'error'
                            row.error_message = (
                                f'Async execution timed out after {timeout}s'
                            )
                            db.session.commit()
                except Exception:
                    db.session.rollback()
                    logger.exception(
                        'Failed to record async timeout for execution %s', execution_id
                    )

            watchdog_thread = threading.Thread(
                target=_watchdog, name=f'paf-watchdog-{execution_id}', daemon=True
            )
            watchdog_thread.start()

        execution.status = 'running'
        execution.started_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.session.commit()

        timeout_message = f'Async execution timed out after {timeout}s'
        try:
            result = execute_script(script, extra_globals=extra_globals)
            if timed_out.is_set():
                execution.status = 'error'
                execution.error_message = timeout_message
            elif (isinstance(result, tuple) and len(result) >= 2
                  and isinstance(result[1], int) and result[1] >= 400):
                # execute_script() returns (html, 500) for script failures;
                # reporting those as success hid webhook/DLQ failures (C7).
                logger.error(
                    'Async execution %s returned error status %s: %s',
                    execution_id, result[1], result[0],
                )
                execution.status = 'error'
                execution.error_message = str(result[0])[:4000]
            else:
                execution.status = 'success'
                if isinstance(result, tuple):
                    execution.result_summary = str(result[0])[:4000]
                else:
                    execution.result_summary = str(result)[:4000] if result else ''
        except Exception as e:
            db.session.rollback()
            # Detail is for the admin debug view; clients only see a generic
            # status through /__api/execution/<id> (S16).
            logger.exception('Async execution %s failed', execution_id)
            execution.status = 'error'
            execution.error_message = str(e)[:4000]
        finally:
            watchdog_done.set()
            if watchdog_thread is not None:
                watchdog_thread.join(timeout=1)
            execution.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
            if execution.started_at:
                execution.duration_ms = int(
                    (execution.completed_at - execution.started_at).total_seconds() * 1000
                )
            db.session.commit()
            final_status = execution.status
            db.session.remove()

        logger.info(f'Async execution {execution_id} completed: {final_status}')


def submit_import(xml_str, update_existing=False, module_id=None, version_comment='',
                  source='upload', created_by_user_id=None):
    """Queue a module import to run on the background thread pool.

    Large XML imports can take long enough to risk timing out the HTTP request
    that triggered them. This offloads the work so the caller can redirect to a
    status page and poll for completion instead of blocking. Returns the
    ImportJob.id.
    """
    from app.models import ImportJob
    job = ImportJob(
        source=source,
        status='queued',
        # update_existing only makes sense when we have a concrete module to
        # update; normalise so a bare new-import stays a new-import.
        update_existing=bool(update_existing and module_id is not None),
        version_comment=(version_comment or ''),
        created_by_user_id=created_by_user_id,
        result_summary='Queued for import.',
    )
    if module_id is not None:
        job.module_id = module_id
    db.session.add(job)
    db.session.commit()

    job_id = job.id
    # Capture the app and tenant so the background thread can push its own context.
    from app.services.tenant import get_current_tenant_id

    app = current_app._get_current_object()
    tenant_id = get_current_tenant_id()
    _get_pool().submit(_run_import, app, job_id, xml_str, update_existing,
                       module_id, version_comment, source, tenant_id)
    logger.info(f'Queued async import {job_id} (source={source})')
    return job_id


def _run_import(app, job_id, xml_str, update_existing, module_id, version_comment,
                source, tenant_id=None):
    """Background worker: run a queued module import and record the result."""
    from app.models import ImportJob
    from app.services.bundle import import_module
    from app.services.tenant import tenant_context
    with app.app_context(), tenant_context(tenant_id):
        job = db.session.get(ImportJob, job_id)
        if job is None:
            return
        try:
            m = import_module(xml_str, update_existing=update_existing, module_id=module_id)
            job.status = 'completed'
            job.module_id = m.id
            summary = f'Imported "{m.name}" (module #{m.id})'
            # Replicate the admin "create a version snapshot on update" behaviour,
            # but call create_version directly (current_user is unavailable in a
            # worker thread).
            if update_existing and module_id and version_comment:
                try:
                    from app.services.versioning import create_version
                    create_version(module_id, comment=version_comment, user_id=job.created_by_user_id)
                    summary += '; version snapshot created'
                except Exception as ve:
                    summary += f'; version skip: {ve}'
            job.result_summary = summary
        except Exception as e:
            job.status = 'failed'
            logger.exception('Async import job %s failed', job.id)
            job.result_summary = str(e)[:4000]
        finally:
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()


def get_import_job(job_id):
    """Return an ImportJob ORM object (or None)."""
    from app.models import ImportJob
    return db.session.get(ImportJob, job_id)


def get_status(execution_id):
    """Get execution status as a dict."""
    db.session.expire_all()
    execution = db.session.get(ScriptExecution, execution_id)
    if not execution:
        return None
    return {
        'id': execution.id,
        'status': execution.status,
        'source_type': execution.source_type,
        'source_name': execution.source_name,
        'script_name': execution.script_name,
        'module_id': execution.module_id,
        'correlation_id': execution.correlation_id,
        'queued_at': execution.created_at.isoformat() if execution.created_at else None,
        'started_at': execution.started_at.isoformat() if execution.started_at else None,
        'completed_at': execution.completed_at.isoformat() if execution.completed_at else None,
        'duration_ms': execution.duration_ms,
        'result_summary': execution.result_summary or None,
        'error_message': execution.error_message or None,
    }
