#!/usr/bin/env python3
"""One-time repair for SQLite databases created before Alembic existed.

Those databases have every model column but no ``alembic_version`` table, so
running ``flask db upgrade`` would try to re-add columns that already exist.
This script applies the inline upgrades and stamps the database at head.

Usage::

    python scripts/repair_legacy_db.py sqlite:///instance/data.db

A ``.bak`` copy is created first for SQLite URLs. For non-SQLite databases,
set ``DATABASE_URL`` and run the app once (it performs the same repair).
"""
import argparse
import os
import shutil
import sys
from pathlib import Path


def sqlite_path(url):
    if not url.startswith('sqlite:///'):
        return None
    raw = url[len('sqlite:///'):]
    return Path(raw if os.path.isabs(raw) else Path.cwd() / raw)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database_url', help='SQLAlchemy URL, e.g. sqlite:///instance/data.db')
    args = parser.parse_args()

    path = sqlite_path(args.database_url)
    if path is not None and path.exists():
        backup = path.with_suffix(path.suffix + '.bak')
        shutil.copy2(path, backup)
        print(f'Backup written to {backup}')

    os.environ['DATABASE_URL'] = args.database_url
    os.environ.setdefault('APP_DEBUG', 'true')
    os.environ.setdefault('SECRET_KEY', os.urandom(32).hex())

    from app import create_app, db
    from sqlalchemy import text

    app = create_app()
    with app.app_context():
        version = db.session.execute(
            text('SELECT version_num FROM alembic_version')
        ).scalar()
        print(f'Database is now stamped at Alembic revision {version}')


if __name__ == '__main__':
    sys.exit(main())
