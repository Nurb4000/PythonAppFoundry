"""Gunicorn configuration for PythonAppFoundry.

Usage::

    gunicorn run:app -c gunicorn.conf.py

Or with the number of workers auto-detected from CPU count::

    gunicorn run:app -c gunicorn.conf.py --workers 0
"""
import math
import multiprocessing
import os
import signal
import sys

# ── Server socket ────────────────────────────────────────────────────────────
bind = f'0.0.0.0:{os.environ.get("APP_PORT", "5000")}'
backlog = 2048

# ── Worker processes ─────────────────────────────────────────────────────────
# Auto-scale: (2 × CPUs) + 1, capped at 16.  Override with --workers N.
_cpu_count = multiprocessing.cpu_count()
workers = min(max(2, (2 * _cpu_count) + 1), 16)
# gthread honours `threads`; `worker_connections` was ignored by the old
# `sync` worker class and has been removed to avoid a misleading config.
worker_class = 'gthread'
threads = max(2, _cpu_count)
timeout = 120  # Script execution timeout (must exceed script_timeout setting)
graceful_timeout = 30
keepalive = 2

# ── Process naming & logging ─────────────────────────────────────────────────
proc_name = 'PythonAppFoundry'
accesslog = '-'  # Stdout
errorlog = '-'   # Stderr
loglevel = os.environ.get('GUNICORN_LOG_LEVEL', 'info')
access_log_format = (
    '%(h)s %(l)s %(u)s %(t)s "%(r)s" %(s)s %(b)s "%(f)s" "%(a)s" %(D)sm'
)

# ── Worker tmp dir (for preload) ─────────────────────────────────────────────
tmp_upload_dir = '/tmp/paf-gunicorn'

# ── App lifecycle (Phase 1, C3) ──────────────────────────────────────────────
# Do NOT preload: create_app() starts stateful services (scheduler leader
# election, credential store, thread pool, metrics). A preloaded master would
# fork stale DB connections and AppState into every worker. Each worker now
# imports run:app for itself; the scheduler is owned by exactly one elected
# worker via a file lock in the instance directory.
preload_app = False

# ── Max requests per worker (memory leak mitigation) ─────────────────────────
max_requests = 1000
max_requests_jitter = 50  # Stagger restarts


# ── Lifecycle hooks ──────────────────────────────────────────────────────────
# No hook calls create_app(): the served app is the one imported by the worker.
# Per-worker AppState cleanup is registered with atexit inside create_app().
def on_exit(server):
    """Master exit hook — logging only; workers clean up their own state."""
    server.log.info('Master exiting; workers have shut down their AppState')


def post_fork(server, worker):
    """Log worker startup; its app is created by the normal WSGI import."""
    server.log.info(f'Worker {worker.pid} started with its own AppState')


def pre_exec(server):
    """Called before the master process is replaced (e.g., --reload)."""
    global tmp_upload_dir
    os.makedirs(tmp_upload_dir, exist_ok=True)
