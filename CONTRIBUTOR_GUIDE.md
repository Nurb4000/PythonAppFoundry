# Contributor Guide — PythonAppFoundry

This guide is for developers maintaining or extending the platform code itself. It covers code structure, key patterns, data flow, and common gotchas — the sort of detail you need when fixing bugs or adding features.

## File Inventory

### Entry & Config

| File | Lines | What It Does |
|---|---|---|
| `run.py` | 10 | Imports `create_app()`, reads `APP_PORT`/`APP_DEBUG` from env, calls `app.run()`. |
| `app/__init__.py` | 174 | Flask factory: creates app, inits extensions (db, login, migrate), registers 6 blueprints, defines template filters (`localtime`, `attr`), registers after-request admin bar injector, runs startup logic (create_all, scheduler init, route slug dedup). |
| `app/config.py` | 22 | `Config` class loaded from `.env` via python-dotenv. Only env-based settings live here — AI/SMTP settings are in the `Setting` DB table. |

### Routes

| File | Lines | Blueprint | Prefix | What It Does |
|---|---|---|---|---|
| `app/routes/admin.py` | ~2430 | `admin_bp` | `/__admin` | Full admin CRUD — dashboard, modules, routes, scripts, forms, tasks, triggers, users, groups, data browser, uploads, settings. Also defines `ADMIN_TEMPLATE`, `LIST_TEMPLATE`, `AttrProxy`, `render_admin()`, `list_view()`. |
| `app/routes/admin_scripts.py` | ~120 | `scripts` | `/__admin/scripts` | Script CRUD (list, new, edit) + debug execution + `POST /ask-ai` endpoint for AI-powered script debugging. |
| `app/routes/dynamic.py` | ~55 | `dynamic_bp` | (none) | Catch-all `/<path:slug>` — looks up slug in `Route` table, checks perms, executes script, fires after_route triggers. |
| `app/routes/auth.py` | ~110 | `auth_bp` | `/__auth` | Setup wizard, login/logout, registration, profile page. |
| `app/routes/api.py` | ~155 | `api_bp` | `/__api` | REST: module list/export/import, file upload, webhook receiver. |
| `app/routes/chat.py` | ~145 | `chat_bp` | `/__admin/chat` | AI Designer chat sessions (new, list, send message, import XML, refine). |
| `app/routes/bpmn.py` | ~120 | `bpmn_bp` | `/__admin/bpmn` | BPMN visual designer (load XML, convert diagram to module via LLM, import). |
| `app/routes/admin_audit.py` | ~40 | `audit_bp` | `/__admin/audit` | Audit log list view with filtering by entity_type, user, and action. |
| `app/routes/admin_templates.py` | ~60 | `templates_bp` | `/__admin/templates` | Template CRUD (list, new, edit) + AJAX preview endpoint for rendering Jinja2 with sample context. |

### Services

| File | Lines | What It Does |
|---|---|---|
| `app/services/script_runner.py` | ~250 | The sandbox — compiles and `exec`s user scripts with safe builtins, blocked imports (`os`, `subprocess`, `sys`, `socket`, etc.), injected globals, stdout capture, timeout via SIGALRM (main thread) or threading (tasks). The `_send_email()` helper lives here. |
| `app/services/scheduler.py` | ~200 | APScheduler `BackgroundScheduler` — registers `ScheduledTask` rows as cron jobs, wraps execution in threads with timeout, logs to `ExecutionLog`. Also handles query report checks and IMAP polling. |
| `app/services/triggers.py` | ~100 | Queries enabled `Trigger` rows by event_type + target_table and fires scripts synchronously. Webhook triggers include retry logic (3 attempts) and dead letter queue for failures. |
| `app/services/ai_assistant.py` | ~260 | LLM integration — reads provider settings from `Setting` model, builds system prompt from `AI_GUIDE.md`, dispatches to llama.cpp or OpenAI, extracts XML from response. Also provides `debug_script_error()` for AI-powered script debugging with a sandbox-aware system prompt. |
| `app/services/bundle.py` | ~400 | Module XML serialization/deserialization. `export_module()` walks model relationships and builds XML (including credentials, settings, requirements). `import_module()` parses XML, creates/updates module and all children, creates placeholder credentials, sets default settings, bumps version, detects dependencies, installs requirements. |
| `app/services/dependencies.py` | ~110 | Scans scripts for `url_for('other_slug.')`, `redirect('/other_slug/')`, and cross-module `script_id=` references. Uses proper regex capture groups to avoid catastrophic backtracking. |
| `app/services/file_upload.py` | ~80 | Secure upload — random filename via `secrets.token_hex(12)`, stores in `instance/uploads/`, creates `Upload` record. |
| `app/services/versioning.py` | ~200 | Module version snapshots — exports module to XML, stores as `ModuleVersion` with auto-incremented patch version. `create_version()` / `restore_version()` for snapshot management. `structured_diff_versions()` parses both XML snapshots and compares element-by-element (scripts, routes, forms, templates, tasks, triggers, query reports, credentials) producing categorized added/removed/modified lists with line-by-line diffs. `validate_restore_dependencies()` scans snapshot XML for cross-module references before rollback. |
| `app/services/credential_store.py` | ~45 | Fernet encryption for API keys/secrets. Key file created atomically with `O_CREAT|O_EXCL|0o600`. Module-scoped access via `get_credential()`. |
| `app/services/csrf.py` | ~35 | CSRF token generation/validation. Supports form, header (`X-CSRF-Token`), and JSON token extraction. |
| `app/services/rate_limiter.py` | ~45 | In-memory rate limiting for auth endpoints (5 attempts/5 min) and webhooks (30/min, 600/hr per slug). |
| `app/services/validation.py` | ~80 | Input validation utilities: `validate_slug()`, `validate_route_slug()`, `validate_cron_expression()`, `validate_email()`, `validate_username()`. |
| `app/services/admin_utils.py` | ~160 | Shared admin patterns: decorators (`admin_required`, `developer_or_admin_required`), `AttrProxy`, `render_admin()`, `list_view()` (dispatches to CSV/JSON/XLSX/PDF exporters), `_export_csv()`. |
| `app/services/exporters.py` | ~180 | Multi-format export utilities: `_export_json()`, `_export_xlsx()`, `_export_pdf()`. Each takes `(name_plural, columns, rows, has_module)` and returns a Flask `Response`. Uses `openpyxl` for XLSX and `reportlab` for PDF. |
| `app/services/backup.py` | ~90 | Database backup/restore — copies SQLite DB to `instance/backups/`, supports listing, downloading, restoring (with emergency backup), and deletion. |
| `app/services/marketplace.py` | ~60 | Module marketplace — list/publish/remove modules from `marketplace/` directory as JSON entries. |
| `app/services/openapi.py` | ~100 | OpenAPI 3.0 spec generation from route table. Exports JSON spec and provides Swagger UI endpoint. |
| `app/services/structured_logging.py` | ~80 | JSON-formatted structured logging with context (script, module, user). Includes execution and webhook loggers. |
| `app/services/tenant.py` | ~70 | Multi-tenant support — tenant selection via subdomain or path prefix, `tenant_required` decorator, in-memory tenant store. |
| `app/services/audit.py` | ~30 | Audit logging helper — `log_audit()` captures current user, IP, timestamp and writes `AuditLog` entries. Used across all admin CRUD routes. |
| `app/services/template_renderer.py` | ~25 | Sandboxed Jinja2 renderer — `render_db_template(body, **ctx)` uses `ImmutableSandboxedEnvironment` with autoescape and StrictUndefined. Blocks unsafe attribute access and mutating operations on passed objects. |
| `app/services/async_executor.py` | ~100 | Background script execution via `ThreadPoolExecutor`. `submit_script()` queues scripts, tracks status via `ScriptExecution` model. `get_status()` returns execution result for polling. |
| `app/services/db_migration.py` | ~260 | Database migration service — exports data from current DB, imports to new DB (SQLite ↔ PostgreSQL), verifies row counts. Requires `psycopg2-binary` for PostgreSQL targets. Used by `/__admin/db-migration`. |
| `app/services/search.py` | ~180 | Global search service — searches across modules, routes, scripts, forms, users, groups, tasks, triggers, and settings. Used by `/__admin/search`. |
| `app/routes/admin_index.py` | ~100 | Index management admin routes — list, add, and drop indexes on dynamic tables. Used by `/__admin/indexes`. |
| `app/routes/admin_health.py` | ~150 | Health check admin routes — detailed system monitoring at `/__admin/health`. |

### Vendored Assets

The platform vendors certain JavaScript/CSS assets to enable air-gapped deployments and reduce external dependencies:

| Asset | Location | Purpose |
|---|---|---|
| **Chart.js** | `app/static/chart.umd.min.js` | Chart rendering for query reports and script-generated charts |
| **Swagger UI** | `app/static/swagger-ui/` | OpenAPI documentation at `/__api/swagger` |
| **CodeMirror** | `app/static/codemirror.css`, `python-highlight.js` | Script editor syntax highlighting |

**Why vendoring matters:**
- ✓ No internet required for core functionality
- ✓ Works in air-gapped/secured environments
- ✓ Consistent behavior regardless of CDN availability
- ✓ Self-contained deployment

**Updating vendored assets:**
1. Download latest version from official source
2. Replace file in `app/static/`
3. Verify functionality with existing modules
4. Commit changes with clear message about version update

### Models

| File | Lines | What It Contains |
|---|---|---|
| `app/models.py` | 400 | 18 model classes + `DynamicModel` factory, `user_groups` association table. Includes `AuditLog`, `Template`, `ScriptExecution`. |

## Key Code Patterns

### No Template Files — All Inline Strings

There is no `app/templates/` directory. All HTML is rendered via `render_template_string()` (Flask's version of `string.Template` with Jinja2). Three patterns:

1. **`ADMIN_TEMPLATE`** (admin.py line ~13) — The base admin layout: sidebar, top bar, content area. Used via `render_admin()`.
2. **`LIST_TEMPLATE`** (admin.py line ~41) — Generic list view: sortable columns, module filter, multi-format export (CSV/JSON/XLSX/PDF), edit links.
3. **Inline strings** passed directly to `render_admin()` in each route. Example from `admin.py`:
   ```python
   return render_admin('Settings', '''
   <form method="POST">
     <label>Site Name <input name="site_name" value="{{ site_name }}"></label>
     ...
   </form>
   ''', site_name=site_name, ...)
   ```

**Gotcha:** Because templates are Python strings, `{{` / `}}` in CSS or JS inside admin routes must be escaped or avoided. The admin bar injector (`app/__init__.py`) uses `str.replace` on the HTML body — if you change the admin bar structure, make sure the injector still matches.

### `AttrProxy` and `list_view`

`AttrProxy` (admin.py line ~142) wraps ORM model instances for the generic `LIST_TEMPLATE`. It:
- Handles `_module_name` virtual attribute (looks up the related `Module.name`)
- Handles `cron_expression` — appends human-readable description
- Converts `datetime` objects to server-local time (strips tzinfo after `astimezone()`)
- Converts everything else to `str`

`list_view()` (`app/services/admin_utils.py`) is a generic function that:
1. Queries the model (with optional module filter)
2. Sorts by the requested column
3. Dispatches to the appropriate exporter based on `?format=` (csv, json, xlsx, pdf) or renders `LIST_TEMPLATE`
4. Wraps each row in `AttrProxy`

**Gotcha:** The `_export_csv()` function reads raw model attributes via `getattr()`, not through `AttrProxy`. So exports show raw UTC datetimes and raw cron expressions. The JSON/XLSX/PDF exporters in `app/services/exporters.py` use `_serialize_value()` to convert datetimes to ISO strings.

### `render_admin(title, content_template, **kwargs)` / `render_admin_html(title, html)`

`render_admin()` renders a **template filename** (must end in `.html`) with the supplied kwargs and wraps the result in `admin/base.html` via `render_admin_html()`. Passing pre-rendered HTML to `render_admin()` raises `ValueError`: compiling already-rendered content a second time through Flask's global Jinja environment was an SSTI/RCE vector (see `docs/PHASE_0_HARDENING.md`, S1). Use `render_admin_html()` when a route genuinely has a pre-rendered HTML string.

### `DynamicModel` Factory

`DynamicModel.get_or_create(name, columns)` generates SQLAlchemy model classes at runtime:

```python
MyTable = DynamicModel.get_or_create('my_table', [
    {'name': 'title', 'type': 'string'},
    {'name': 'count', 'type': 'integer'},
])
```

Internally it:
1. Checks if the table already exists in `db.metadata.tables`
2. If not, constructs a `Table` object with the given columns plus an auto-increment `id` PK
3. Creates the table in the database via `table.create(db.engine, checkfirst=True)`
4. Generates a dynamic model class with a `query` property

**Gotcha:** `DynamicModel` is rebuilt on every call — the table is only created once (SQLite's `IF NOT EXISTS` behavior). But columns added to an existing table's schema after its initial creation are ignored. To add columns later, you'd need raw `ALTER TABLE` SQL.

**Gotcha:** Dynamic tables are not automatically dropped when a module is deleted. The admin UI shows a checkbox "Drop associated database tables?" which does `table.drop(db.engine, checkfirst=True)`.

### Schema Evolution for Dynamic Tables

When a module is updated (via XML import) and its scripts declare new columns for an existing dynamic table, `DynamicModel.get_or_create()` automatically issues `ALTER TABLE ADD COLUMN` for any missing columns. This happens on the next request that calls `get_or_create` with the new schema — no manual migration needed.

**How it works:**
1. Module XML is imported (scripts updated in DB)
2. User visits the route → script executes → calls `get_or_create()` with new columns
3. `get_or_create()` introspects the actual table columns via SQLAlchemy inspector
4. For each declared column not present in the DB, issues `ALTER TABLE "table_name" ADD COLUMN "col_name" TYPE`
5. Commits the change

**What it does NOT handle (by design):**
- Column type changes (e.g., `String(100)` → `String(200)`) — SQLite can't alter types easily, PostgreSQL requires `ALTER COLUMN ... TYPE`
- Column removals — never drops columns automatically (data loss risk)
- Renames — treat as drop + add

**Migration workflow for dev → prod:**
1. Dev: update module script to add columns → test locally
2. Export module XML from dev
3. Import XML into prod
4. Next request to that route triggers schema evolution automatically
5. No downtime, no data loss, no manual SQL needed

For complex schema changes (type modifications, renames), use the admin Data Browser's raw SQL editor or write a migration script.

### Database Migration Service

The `db_migration.py` service enables admins to migrate data between SQLite and PostgreSQL databases directly from the admin UI at `/__admin/db-migration`.

**Key components:**
- `DatabaseExporter` — Uses SQLAlchemy's `inspect()` to list all tables, then exports data row-by-row via `session.execute(text('SELECT * FROM table'))`
- `DatabaseImporter` — Creates a new engine with `create_engine(db_url)`, recreates schema with PostgreSQL-compatible types, and inserts data using parameterized queries
- `MigrationVerifier` — Compares row counts between source and target databases to ensure integrity

**Requirements:**
- For PostgreSQL targets: `psycopg2-binary` must be installed (optional dependency in `requirements.txt`)
- The service checks for psycopg2 availability before starting migration and shows a clear error if missing

**Security:**
- Admin-only access via `@admin_required` decorator
- CSRF protection on all POST endpoints
- Pre-migration backup automatically created
- Source and target cannot be the same database
- All migrations logged to audit trail

**Usage in routes:**
```python
from app.services.db_migration import export_database, import_to_new_database, verify_migration

# Export
exported = export_database(db.session)

# Import to new database
results = import_to_new_database(exported, 'postgresql://user:pass@host/db')

# Verify
from sqlalchemy import create_engine
engine = create_engine('postgresql://user:pass@host/db')
verification = verify_migration(exported, engine)
```

### Global Search Service

The `search.py` service provides instant lookup across all platform entities. Admins can search by name, slug, or description using the UI at `/__admin/search`.

**Key components:**
- `search_all(query, limit=50)` — Main entry point, searches all entity types and returns structured results
- Individual search functions for each entity type (modules, routes, scripts, forms, users, groups, tasks, triggers, settings)
- Uses SQLAlchemy's `ilike()` for case-insensitive partial matching

**Searchable entities:**
- Modules (name, slug, description)
- Routes (slug, title)
- Scripts (name, description)
- Forms (name)
- Users (username)
- Groups (name)
- Scheduled Tasks (name)
- Triggers (name)
- Settings (key)

**Usage in routes:**
```python
from app.services.search import search_all

# Search across all entities
results = search_all('user', limit=50)

# Results structure:
# {
#     'modules': [{'id': 1, 'type': 'module', 'name': '...', ...}],
#     'users': [{'id': 1, 'type': 'user', 'name': 'admin', ...}],
#     ...
# }
```

**Performance considerations:**
- Each entity type is searched independently with try/except to isolate failures
- Results are limited per entity type (default 50) and overall (50 total in API)
- No full-text search index — uses SQL `ILIKE` which works well for small-medium datasets
- For large deployments (>10k entities), consider adding database-level full-text search

### Dynamic Table Indexing

Dynamic tables created via `DynamicModel.get_or_create()` can have indexes for improved query performance. Indexes are managed through the admin UI at `/__admin/indexes` or specified programmatically.

**Creating indexed dynamic tables:**

```python
# In a module script
MyTable = DynamicModel.get_or_create('my_table', {
    'status': String(50),
    'user_id': Integer,
    'created_at': DateTime,
}, indexes=['status', 'user_id'])
```

This creates:
- `idx_my_table_status` on the `status` column
- `idx_my_table_user_id` on the `user_id` column

**Index management via admin UI:**

The Index Management page (`/__admin/indexes`) provides:
- List all dynamic tables with their current indexes
- View row counts per table
- Add new indexes to existing tables
- Drop unused indexes
- Best practices guidance

**Performance impact:**
- **Read queries:** 10-100x faster for filtered queries on indexed columns
- **Write operations:** 5-15% slower per index (INSERT/UPDATE/DELETE)
- **Storage:** ~10-30% overhead per index

**When to index:**
- ✓ Columns frequently used in WHERE clauses
- ✓ Columns used in JOIN conditions
- ✓ Columns used in ORDER BY with high cardinality
- ✗ Boolean columns with only 2 values
- ✗ Columns with <5 distinct values
- ✗ Columns rarely queried

## admin.py Navigation

At ~2430 lines, `admin.py` is the largest file. It's organized as a flat list of route functions, grouped by entity. Key landmarks:

| Line ~ | Content |
|---|---|
| 1-10 | Imports |
| 13-78 | `ADMIN_TEMPLATE` and `LIST_TEMPLATE` strings |
| 81-100 | `admin_required` / `developer_or_admin_required` decorators |
| 103-112 | `create_auto_version()` helper |
| 116-161 | `_describe_cron()`, `AttrProxy`, `render_admin()`, `list_view()`, `_export_csv()` |
| 195-~395 | Module CRUD (list, new, edit, clone, delete, scan deps, view deps, import XML) |
| ~400-~475 | Module versions (list, create, restore, diff) |
| ~480-~560 | Route CRUD |
| ~565-~710 | Script CRUD (list, new, edit, debug) |
| ~715-~870 | Form CRUD (list, new, edit with live preview) |
| ~1048-~1110 | Scheduled Task CRUD |
| ~1115-~1175 | Trigger CRUD |
| ~1180-~1260 | User CRUD |
| ~1265-~1310 | Group CRUD |
| ~1315-~1650 | Data browser (table list, row CRUD, drop table) |
| ~1655-~1820 | File uploads |
| ~1865-~2100 | Settings (registration, LLM, SMTP, test email, script timeout, log retention) |
| ~2100-~2370 | Dashboard (system info, scheduler status, execution logs, module summary) |

### Admin Sub-Blueprints

Several admin features have been extracted into separate blueprints for modularity:

| File | Blueprint | Prefix | Purpose |
|---|---|---|---|
| `app/routes/admin_db_migration.py` | `db_migration_bp` | `/__admin/db-migration` | Database migration between SQLite and PostgreSQL |
| `app/routes/admin_backup.py` | `backup_bp` | `/__admin/backup` | Database backup/restore |
| `app/routes/admin_audit.py` | `audit_bp` | `/__admin/audit` | Audit log viewer |
| `app/routes/admin_dashboard.py` | `dashboard_bp` | `/__admin/dashboard` | System dashboard and health checks |
| `app/routes/admin_data.py` | `data_bp` | `/__admin/data` | Dynamic table browser |
| `app/routes/admin_forms.py` | `forms_bp` | `/__admin/forms` | Form CRUD |
| `app/routes/admin_groups.py` | `groups_bp` | `/__admin/groups` | User group management |
| `app/routes/admin_import_preview.py` | `import_preview_bp` | `/__admin/import-preview` | XML import preview |
| `app/routes/admin_incoming_email.py` | `incoming_email_bp` | `/__admin/incoming-emails` | IMAP email viewer |
| `app/routes/admin_marketplace.py` | `marketplace_bp` | `/__admin/marketplace` | Module marketplace |
| `app/routes/admin_modules.py` | `modules_bp` | `/__admin/modules` | Module CRUD |
| `app/routes/admin_openapi.py` | `openapi_bp` | `/__admin/__api` | OpenAPI spec viewer |
| `app/routes/admin_packages.py` | `packages_bp` | `/__admin/packages` | Python package manager |
| `app/routes/admin_queries.py` | `queries_bp` | `/__admin/queries` | Query report editor |
| `app/routes/admin_routes.py` | `routes_bp` | `/__admin/routes` | Route CRUD |
| `app/routes/admin_scripts.py` | `scripts_bp` | `/__admin/scripts` | Script CRUD |
| `app/routes/admin_settings.py` | `settings_bp` | `/__admin/settings` | Platform settings |
| `app/routes/admin_tasks.py` | `tasks_bp` | `/__admin/tasks` | Scheduled task CRUD |
| `app/routes/admin_templates.py` | `templates_bp` | `/__admin/templates` | Database template editor |
| `app/routes/admin_test_script.py` | `test_script_bp` | `/__admin/scripts/test` | Inline script testing |
| `app/routes/admin_triggers.py` | `triggers_bp` | `/__admin/triggers` | Trigger CRUD |
| `app/routes/admin_uploads.py` | `uploads_bp` | `/__admin/uploads` | File upload management |
| `app/routes/admin_users.py` | `users_bp` | `/__admin/users` | User CRUD |
| `app/routes/admin_versions.py` | `versions_bp` | `/__admin/modules/<id>/versions` | Module version history |
| `app/routes/admin_credentials.py` | `credentials_bp` | `/__admin/credentials` | Encrypted credential store |
| `app/routes/admin_dead_letter.py` | `dead_letter_bp` | `/__admin/dead-letter` | Webhook dead letter queue |
| `app/routes/admin_search.py` | `search_bp` | `/__admin/search` | Global search across all entities |
| `app/routes/admin_index.py` | `index_bp` | `/__admin/indexes` | Dynamic table index management |

All sub-blueprints are registered in `app/routes/admin_blueprints.py`.

**Gotcha:** The `edit_settings()` route at ~1920 does both display (GET) and save (POST). The SMTP settings are mixed into the same form as LLM settings, site name, registration settings, etc. All are saved in one POST handler. The test email button uses `formaction` to submit to a different endpoint while staying inside the same `<form>` element.

## Request Flow

```
Browser → HTTP request
  │
  ├─ /__auth/*       → auth.py
  ├─ /__admin/*      → admin.py / chat.py / bpmn.py / admin_db_migration.py / admin_search.py
  ├─ /__api/*        → api.py
  ├─ /uploads/*      → app/__init__.py serve_upload()
  └─ /* (catch-all)  → dynamic.py
                        │
                        ├─ Route lookup in DB
                        ├─ Module enabled check
                        ├─ HTTP method check
                        ├─ Auth check (if route.auth_required)
                        ├─ Group access check (if route.allowed_groups)
                        ├─ execute_script(route.script, route=route)
                        │   ├─ Inject safe globals
                        │   ├─ Compile & exec user script
                        │   ├─ Capture stdout
                        │   └─ Log to ExecutionLog
                        ├─ fire_triggers('after_route', module_slug, context)
                        └─ Return _result or captured output
```

## Service Call Graph

```
admin.py ──> refresh_tasks() ──> scheduler.py
          ─> _send_email()    ──> script_runner.py
          ─> execute_script() ──> script_runner.py

dynamic.py ──> execute_script() ──> script_runner.py
          ──> fire_triggers()  ──> triggers.py ──> execute_script()

api.py ──> fire_webhook() ──> triggers.py ──> execute_script()
      ──> bundle.export_module() / import_module()
      ──> file_upload.upload_file()

scheduler.py ──> execute_script() ──> script_runner.py
            ──> register_task() ──> APScheduler

chat.py ──> ai_assistant.chat_completion()

bpmn.py ──> ai_assistant.chat_completion()
        ──> bundle.import_module()

admin_* routes ──> audit.log_audit()
template_renderer.py ──> ImmutableSandboxedEnvironment
script_runner.py ──> render_db_template (injected into scripts)
async_executor.py ──> ThreadPoolExecutor ──> ScriptExecution model
triggers.py ──> async_executor.submit_script (webhooks)
scheduler.py ──> async_executor.submit_script (tasks)
```

## Common Gotchas & Bug Patterns

### 1. Flask Debug Reloader Double-Init

With `APP_DEBUG=true`, Flask's reloader spawns TWO processes (a file watcher parent + the actual app child). Both call `create_app()`, so `init_scheduler()` would run twice, creating two `BackgroundScheduler` instances both firing the same jobs. The guard `if _scheduler is not None: return` at the top of `init_scheduler()` prevents this — the module-level `_scheduler` global survives across the fork.

### 2. `refresh_tasks()` Must Be Called After Task CRUD

The `ScheduledTask` model stores task definitions in the DB, but APScheduler runs from in-memory job objects. After creating, editing, or deleting a task, you must call `refresh_tasks()` (scheduler.py:113) which removes all APS jobs and re-registers from the DB. Missing this call is the #1 cause of "scheduled task never runs" bugs.

### 3. Timezone Assumptions

- All datetimes in the database are stored as **naive UTC** (no tzinfo, but semantically UTC)
- `datetime.now(timezone.utc)` produces an aware datetime, but SQLite drops the tzinfo on read
- The `localtime` Jinja filter (`app/__init__.py:47`) handles both cases: if aware, calls `astimezone()`; if naive, assumes UTC and converts
- `BackgroundScheduler()` uses the **system local timezone** (not UTC) — cron expressions are evaluated in server local time
- The `AttrProxy.__getattr__` datetime formatting mirrors the `localtime` filter logic

### 4. `_send_email` Is In `script_runner.py`, Not A Service

The `_send_email()` function is defined in `script_runner.py` (not in its own service file) because it's injected into the script sandbox as `send_email`. It's also called directly from `admin.py` for the test email feature. The function reads SMTP settings from the `Setting` model on every call (not cached).

### 5. Template Rendering vs. String Building

The admin panel uses Jinja2 `render_template_string()` for all HTML. If you need to add dynamic HTML to admin pages, either:
- Pass it as a template variable and use `{{ variable }}` in the template string
- Or build the HTML as a Python string and insert it with `|safe` filter

**No raw HTML interpolation in template strings** — Jinja2 auto-escapes `{{ }}` output.

### 6. Script Auto-Wrapping

In `script_runner.py`, if a script uses `return` at the top level, Python's `compile()` raises `SyntaxError('return outside function')`. The runner detects this error, wraps the source in `def _script(): return (...)`, compiles again, and calls `_script()`. This means:
- The `_result` variable convention is a fallback — `return` works directly in most cases
- If both `return` and `_result` are used, `return` wins

### 7. APScheduler Job IDs

Job IDs are `'task_' + str(task.id)`. The `replace_existing=True` flag means re-registering a task with the same ID replaces the old job. This is critical for `refresh_tasks()` to work correctly.

### 8. Thread Safety

`run_task_wrapper()` in `scheduler.py` runs in APScheduler's background thread. It creates a new Flask app context via `with app.app_context():` for DB access. However, the actual script execution happens in yet another daemon thread (`threading.Thread(target=_run_script_in_app_context, ...)`). The `_app` module-level global must be set before any thread uses it.

## Database Schema Notes

- **16 platform tables** are created by `db.create_all()` on startup
- **Dynamic tables** are created by `DynamicModel.get_or_create()` — they're regular SQLAlchemy tables but not registered in `db.metadata` until first access
- **Migration strategy:**
  - **Platform tables:** New columns use raw `ALTER TABLE` SQL in `create_app()`. See the `routes.allowed_groups` migration at `app/__init__.py:150-155` as the pattern:
    ```python
    inspector = sa_inspect(db.engine)
    cols = {c['name'] for c in inspector.get_columns('routes')}
    if 'allowed_groups' not in cols:
        db.session.execute(text('ALTER TABLE routes ADD COLUMN ...'))
    ```
  - **Dynamic tables:** Schema evolution is automatic. When `get_or_create()` is called with new columns for an existing table, it issues `ALTER TABLE ADD COLUMN` for missing columns. No manual migration needed — just update the module script and import.
- **No Alembic migrations are set up** despite `flask-migrate` being installed. The `migrations/` directory exists but has no version scripts.

### Health Check System

The platform provides two health check endpoints:

**`GET /healthz`** — Lightweight external health check (no auth required)
- Returns JSON with component statuses
- HTTP 200 = healthy, 503 = unhealthy
- Suitable for load balancers and monitoring tools

**`GET /__admin/health`** — Detailed admin dashboard (admin-only)
- Visual display of all system components
- Shows uptime, Python/Flask versions
- Color-coded status indicators
- Links to related admin pages (e.g., dead letter queue)

**Components monitored:**
| Component | What It Checks |
|-----------|----------------|
| Database | Connection active |
| Scheduler | Running, number of jobs |
| Async Executor | Thread pool status, pending tasks |
| Dead Letter Queue | Number of failed webhook executions |
| Credential Store | Fernet key file exists |
| Filesystem | Upload/backup directories writable, disk usage |
| IMAP | Configuration status |
| Script Executions | Queued/running/error counts |

**Example `/healthz` response:**
```json
{
  "status": "healthy",
  "components": {
    "database": {"status": "ok"},
    "scheduler": {"status": "ok", "jobs": 5},
    "async_executor": {"status": "ok", "pending_tasks": 2, "max_workers": 4},
    "dead_letter_queue": {"status": "ok", "count": 0}
  },
  "uptime_seconds": 3600
}
```

## External Dependencies

The platform minimizes external dependencies for air-gapped deployments:

**Vendored (in `app/static/`):**
- Chart.js — Chart rendering
- Swagger UI — OpenAPI documentation
- CodeMirror + Python highlight — Script editor

**CDN-loaded (requires internet):**
- None currently — all assets are vendored

**Why this matters:**
- Deployments in secured/air-gapped environments work without internet
- No risk of CDN outages affecting functionality
- Consistent behavior across all deployments
- Easier to track and update dependencies (version pinned in repo)

## Adding a DB Setting

To add a new platform-wide setting (like a new toggle or text config):

1. In `admin.py` `edit_settings()`, add the input to both the save block (reading `request.form`) and the display block (reading `Setting.get(...)`)
2. Add the HTML input in the settings template string
3. Pass the value in the `render_admin()` kwargs

The `Setting` model's `get()` and `set()` methods handle persistence automatically — no model changes needed.

## Adding a New Entity Type

If you need a new first-class entity (like `ScheduledTask` or `Trigger`):

1. Add the model class to `app/models.py` with appropriate FKs and relationships
2. Add CRUD routes to `app/routes/admin.py` — use `list_view()` for the list page, create inline templates for new/edit forms
3. Add to `bundle.py` if it should be importable/exportable as part of a module
4. Add to `ADMIN_TEMPLATE` sidebar links if it needs a top-level nav entry

## Security Boundaries

| Layer | Protection | Location |
|---|---|---|
| Route auth | `@admin_required`, `@developer_or_admin_required`, `@login_required` | admin.py, auth.py, api.py |
| Dynamic route auth | `Route.auth_required` flag + `Route.allowed_groups` | dynamic.py |
| Script sandbox | Safe builtins whitelist, no `os`/`subprocess`/`eval`/`open` | script_runner.py |
| Script timeout | SIGALRM (30s default, configurable) | script_runner.py |
| File upload | Random filename, stored outside web root | file_upload.py |
| Password storage | bcrypt hashing | auth.py / models.py |
| Webhook triggers | Public endpoint but script scope is limited | api.py / triggers.py |
