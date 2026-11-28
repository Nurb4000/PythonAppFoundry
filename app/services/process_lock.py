"""Cross-process advisory locks for single-host lifecycle ownership.

Used for scheduler leader election so that, with multiple Gunicorn workers,
only one process runs the APScheduler jobs. The lock file lives in Flask's
instance directory and is released automatically by the OS if its owner dies.
On platforms without ``fcntl`` the lock is a no-op (single-process fallback).
"""
import os


def try_lock(path):
    """Acquire a non-blocking exclusive lock; return an open handle or None.

    Keep the returned handle alive for as long as the lock is held. Call
    :func:`release_lock` (or simply close the handle) to give it up.
    """
    try:
        import fcntl
    except ImportError:  # pragma: no cover - non-POSIX fallback
        return open(os.devnull, 'a+')

    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    handle = open(path, 'a+')
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def release_lock(handle):
    """Release a lock acquired by :func:`try_lock`."""
    if handle is None:
        return
    try:
        import fcntl
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except (ImportError, OSError):
        pass
    finally:
        handle.close()
