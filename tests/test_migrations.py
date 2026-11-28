"""Tests for Alembic migration framework."""
import os


class TestMigrationFramework:
    """Test that migrations directory and files exist."""

    def test_migrations_directory_exists(self):
        """Migrations directory should exist."""
        assert os.path.isdir('migrations')

    def test_versions_directory_exists(self):
        """Migrations/versions directory should exist."""
        assert os.path.isdir('migrations/versions')

    def test_env_py_exists(self):
        """Alembic env.py should exist."""
        assert os.path.isfile('migrations/env.py')

    def test_alembic_ini_exists(self):
        """Alembic configuration file should exist."""
        assert os.path.isfile('migrations/alembic.ini')

    def test_initial_migration_exists(self):
        """Initial migration file should exist."""
        assert os.path.isfile('migrations/versions/001_initial.py')

    def test_allowed_groups_migration_exists(self):
        """Migration for allowed_groups column should exist."""
        assert os.path.isfile('migrations/versions/002_add_allowed_groups.py')

    def test_module_fields_migration_exists(self):
        """Migration for module fields should exist."""
        assert os.path.isfile('migrations/versions/003_add_module_fields.py')

    def test_query_reports_migration_exists(self):
        """Migration for query_reports.module_id should exist."""
        assert os.path.isfile('migrations/versions/004_add_query_reports_module_id.py')

    def test_migration_chain_is_valid(self, app_context):
        """Migration revisions should form a valid chain."""
        import importlib.util
        import os

        versions_dir = 'migrations/versions'
        migration_files = sorted([
            f for f in os.listdir(versions_dir)
            if f.endswith('.py') and not f.startswith('__')
        ])
        assert len(migration_files) >= 4

        # Load each migration module and check revision chain
        modules = []
        for f in migration_files:
            spec = importlib.util.spec_from_file_location(f.replace('.py', ''), os.path.join(versions_dir, f))
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            modules.append(mod)

        # Check revision chain
        assert modules[0].down_revision is None
        assert modules[1].down_revision == 'initial'
        assert modules[2].down_revision == 'add_allowed_groups'
        assert modules[3].down_revision == 'add_module_fields'

    def test_migration_upgrade_downgrade(self, app_context):
        """Each migration should have upgrade and downgrade functions."""
        import importlib.util
        import os

        versions_dir = 'migrations/versions'
        for f in os.listdir(versions_dir):
            if not f.endswith('.py') or f.startswith('__'):
                continue
            spec = importlib.util.spec_from_file_location(f.replace('.py', ''), os.path.join(versions_dir, f))
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            assert callable(getattr(mod, 'upgrade', None)), f'{f} missing upgrade()'
            assert callable(getattr(mod, 'downgrade', None)), f'{f} missing downgrade()'

    def test_inline_migration_fallback(self, app_context):
        """Inline migration fallback should work for legacy databases."""
        from app import _apply_inline_migrations, db as _db
        from sqlalchemy import inspect as sa_inspect

        inspector = sa_inspect(_db.engine)
        # Should not raise
        _apply_inline_migrations(inspector)

    def test_hmac_secret_migration_exists(self):
        assert os.path.isfile('migrations/versions/008_add_trigger_hmac.py')

    def test_fresh_upgrade_matches_model_metadata(self, tmp_path):
        """Empty DB -> flask db upgrade must produce every model column."""
        from flask import Flask
        from flask_migrate import Migrate, upgrade
        from sqlalchemy import inspect as sa_inspect
        from app import db as _db
        import app.models as _models  # noqa: F401  (register metadata)

        app = Flask(__name__)
        app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{tmp_path / "fresh.db"}'
        _db.init_app(app)
        Migrate(app, _db)

        with app.app_context():
            upgrade(directory='migrations')
            inspector = sa_inspect(_db.engine)
            actual_tables = set(inspector.get_table_names())
            assert 'alembic_version' in actual_tables

            for name, table in _db.metadata.tables.items():
                assert name in actual_tables, f'missing table {name}'
                actual_cols = {c['name'] for c in inspector.get_columns(name)}
                expected_cols = {c.name for c in table.columns}
                assert expected_cols <= actual_cols, (
                    f'{name} missing {expected_cols - actual_cols}'
                )

    def test_legacy_database_is_stamped_at_head(self, tmp_path, monkeypatch):
        """Untracked legacy DBs get inline upgrades and a head stamp once."""
        from flask import Flask
        from flask_migrate import Migrate, upgrade
        from sqlalchemy import text
        from app import create_app, db as _db
        import app.models as _models  # noqa: F401

        db_file = tmp_path / 'legacy.db'
        bare = Flask(__name__)
        bare.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{db_file}'
        _db.init_app(bare)
        Migrate(bare, _db)
        # Build a genuine pre-tenancy schema, then remove its version stamp so
        # startup sees an untracked legacy database. Creating tables from current
        # metadata would already include the tenant columns the migration adds.
        with bare.app_context():
            upgrade(directory='migrations', revision='f8_delivery_guarantees')
            _db.session.execute(text('DROP TABLE alembic_version'))
            _db.session.commit()

        monkeypatch.setenv('DATABASE_URL', f'sqlite:///{db_file}')
        app = create_app()
        with app.app_context():
            version = _db.session.execute(
                text('SELECT version_num FROM alembic_version')
            ).scalar()
            from alembic.script import ScriptDirectory
            config = app.extensions['migrate'].migrate.get_config()
            assert version in ScriptDirectory.from_config(config).get_heads()
