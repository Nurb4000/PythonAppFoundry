# Phase 2 Enhancements — Progress Log

Continuation of `docs/PHASE_1_HARDENING.md`. Phase 2 items from the review:
F3 bundle/version fidelity, F4 backup guarantees, F5 audit coverage,
F6 OpenAPI accuracy, F7 structured logging, F8 delivery guarantees,
F10 rate-limit scope, F11–F14 UI/wiring cleanup, T4–T7 CI/test quality,
F2 tenancy decision, and P3 i18n/a11y.

Each item is updated in the same commit that lands it. Security fixes stay in
Phase 1; Phase 2 is product/operational quality unless a fidelity gap is
security-relevant (notably F3 group restrictions).

## Status

| ID | Item | Status | Commit |
|---|---|---|---|
| F3 | Bundle schema v2: preserve group restrictions, flags, BPMN, and version fidelity | Done | `feat: preserve module fidelity across bundle and version round-trips` |
| F4 | Backup manifest/checksums, restore preflight, scheduling/retention | Done | `feat: add verified backups with restore preflight and retention` |
| F5 | Audit policy matrix and missing audit events | Done | `feat: broaden audit coverage with secret-safe event details` |
| F6 | OpenAPI generated from live routes and aligned auth | Done | `feat: generate OpenAPI from live routes with honest auth` |
| F7 | Wire structured logging or remove the claim | Done | `feat: wire opt-in structured logging` |
| F8 | Webhook idempotency, email outbox, and DLQ replay fidelity | Done | `feat: add durable webhook and email delivery guarantees` |
| F10 | General per-IP/per-key rate limits | Done | `feat: add general rate limits for API and admin surfaces` |
| F11/F14 | Audit layout and file-based admin templates | Done (pre-existing) | `fix(critical): eliminate double-render SSTI in admin views` |
| F12/F13 | URL smoke test and unified nav | Done | `feat: validate template routes and unify admin navigation` |
| T4–T7 | Ruff/lint baseline, dependency pinning, CI matrix, coverage floor | Done | `feat: pin dependencies and add CI quality gates` |
| F2 | Persistent tenants with row-level data isolation | Done | `feat: add persistent tenant isolation foundation` + follow-up hardening commits |
| P3 | i18n framework and shared-layout a11y baseline | Done | `feat: add i18n framework and accessibility baseline` |

## Verification log

_Updated after each commit with commands and results._

| Date | Command | Result |
|---|---|---|
| 2026-11-28 | Baseline `python -m pytest -q` (start of Phase 2) | 270 passed, 1 skipped |
| 2026-11-28 | `python -m pytest tests/test_bundle.py tests/test_versioning.py -q` (after F3) | 20 passed |
| 2026-11-28 | `python -m pytest -q` (after F3) | 277 passed, 1 skipped |
| 2026-11-28 | `python -m flake8 app tests --select=F821` | no issues |
| 2026-11-28 | `python -m pytest tests/test_openapi.py -q` (after F6) | 5 passed |
| 2026-11-28 | `python -m pytest -q` (after F6) | 282 passed, 1 skipped |
| 2026-11-28 | `python -m flake8 app tests --select=F821` (after F6) | no issues |
| 2026-11-28 | `python -m pytest tests/test_structured_logging.py -q` (after F7) | 4 passed |
| 2026-11-28 | `python -m pytest -q` (after F7) | 286 passed, 1 skipped |
| 2026-11-28 | `python -m flake8 app tests --select=F821` (after F7) | no issues |
| 2026-11-28 | `python -m pytest tests/test_url_smoke.py -q` (after F12/F13) | 2 passed |
| 2026-11-28 | `python -m pytest -q` (after F12/F13) | 288 passed, 1 skipped |
| 2026-11-28 | `python -m flake8 app tests --select=F821` (after F12/F13) | no issues |
| 2026-11-28 | `python -m pytest tests/test_backup.py -q` (after F4) | 8 passed |
| 2026-11-28 | `python -m pytest -q` (after F4) | 296 passed, 1 skipped |
| 2026-11-28 | `python -m flake8 app tests --select=F821` (after F4) | no issues |
| 2026-11-28 | `python -m flake8 app/services/backup.py app/routes/admin_backup.py app/services/scheduler.py app/config.py tests/test_backup.py --select=F821,F841` | no issues |
| 2026-11-28 | `python -m pytest tests/test_audit_coverage.py -q` (after F5) | 9 passed |
| 2026-11-28 | `python -m pytest -q` (after F5) | 305 passed, 1 skipped |
| 2026-11-28 | `python -m flake8 app tests --select=F821` (after F5) | no issues |
| 2026-11-28 | `python -m pytest tests/test_ci_config.py -q` (after T4–T7) | 4 passed |
| 2026-11-28 | `python -c "import yaml; yaml.safe_load(open('.github/workflows/ci.yml'))"` | CI YAML OK |
| 2026-11-28 | `python -m pytest -q` (after T4–T7) | 309 passed, 1 skipped |
| 2026-11-28 | `python -m flake8 app tests --select=F821` (after T4–T7) | no issues |
| 2026-11-28 | `python -m flake8 app/ tests/ --select=F821,F822,F823,F811,F812,F813,F814,F631,F632,F633,F701,F702,F704,F706,F707,F721,F722 --count` | 0 |
| 2026-11-28 | `python -m pytest tests/test_rate_limits.py -q` (after F10) | 9 passed |
| 2026-11-28 | `python -m pytest -q` (after F10) | 318 passed, 1 skipped |
| 2026-11-28 | `python -m flake8 app tests --select=F821` (after F10) | no issues |
| 2026-11-28 | `python -m pytest tests/test_delivery_guarantees.py -q` (after F8) | 14 passed |
| 2026-11-28 | `python -m pytest tests/test_migrations.py -q` (after F8) | 14 passed |
| 2026-11-28 | `python -m pytest -q` (after F8) | 332 passed, 1 skipped |
| 2026-11-28 | `python -m flake8 app tests --select=F821` (after F8) | no issues |
| 2026-11-28 | `python -m flake8 app/ tests/ --select=F821,F822,F823,F811,F812,F813,F814,F631,F632,F633,F701,F702,F704,F706,F707,F721,F722 --count` (after F8) | 0 |
| 2026-11-28 | `python -m pytest tests/test_tenant_routing.py -q` (after F2) | 3 passed |
| 2026-11-28 | `python -m pytest -q` (after F2) | 335 passed, 1 skipped |
| 2026-11-28 | `python -m flake8 app tests --select=F821` (after F2) | no issues |
| 2026-11-28 | `python -m pytest tests/test_i18n_a11y.py tests/test_url_smoke.py -q` (after P3) | 10 passed |
| 2026-11-28 | `python -m pytest -q` (after P3) | 343 passed, 1 skipped |
| 2026-11-28 | `python -m flake8 app tests --select=F821` (after P3) | no issues |
| 2026-11-28 | `python -m flake8 app/ tests/ --select=F821,F822,F823,F811,F812,F813,F814,F631,F632,F633,F701,F702,F704,F706,F707,F721,F722 --count` (after P3) | 0 |
| 2026-11-28 | `python -m pytest tests/test_delivery_guarantees.py -q` (F8 follow-up) | 15 passed |
| 2026-11-28 | `python -m pytest -q` (F8 follow-up) | 344 passed, 1 skipped |
| 2026-11-28 | `python -m pytest -q` (after style cleanup `a261b34`) | 345 passed, 0 skipped |
| 2026-11-28 | `python -m flake8 app tests --count` (after style cleanup) | 0 |
| 2026-11-28 | Docker/Python 3.11 `compileall -q app tests run.py` | OK |
| 2026-11-28 | `docker build -t pythonappfoundry:verify-final .` | image built |
| 2026-11-28 | Container `pip check` + runtime import audit | No broken requirements; 78/78 app modules imported |
| 2026-11-28 | Docker runtime smoke (fresh SQLite, migrations, setup/login/admin/API, healthcheck) | `healthy`; revision `f8_delivery_guarantees`; 33 tables; auth checks passed |
| 2026-11-28 | `python -m pytest -q` (final) | 347 passed, 0 skipped, 5 third-party warnings |
| 2026-11-28 | `python -m flake8 app tests --count` (final) | 0 |
| 2026-11-28 | `python -m flake8 app tests --select=F821` and CI correctness selection (final) | 0 |
| 2026-11-28 | `python -m coverage run --source=app -m pytest -q` (final) | app coverage 52%; CI floor 45% |
| 2026-11-28 | `python -m pytest -q` (F2 isolation foundation) | 351 passed, 5 third-party warnings |
| 2026-11-28 | `python -m flake8 app tests --count` (F2 isolation foundation) | 0 |
| 2026-11-28 | `python -m pytest -q` (F2 raw SQL/webhook/scheduler pass) | 355 passed, 5 third-party warnings |
| 2026-11-28 | `python -m flake8 app tests --count` (F2 raw SQL/webhook/scheduler pass) | 0 |
| 2026-11-28 | `python -m pytest -q tests/test_tenant_routing.py tests/test_phase1_hardening.py` (upload/health follow-up) | 61 passed |
| 2026-11-28 | `python -m pytest -q` (final tenancy/i18n/packaging hardening) | 363 passed |
| 2026-11-28 | `python -m flake8 app tests --count` and CI correctness selections (final hardening) | 0 |
| 2026-11-28 | Docker/Python 3.11 `compileall -q app tests run.py` (final hardening) | OK |
| 2026-11-28 | `python -m coverage run --source=app -m pytest -q` (final hardening) | app coverage 55%; CI floor 45% |
| 2026-11-28 | Rebuilt image + fresh-container runtime smoke after `tenant_isolation` | revision `tenant_isolation`; 35 tables; setup/login/admin/API/anonymous-401/healthcheck all passed; Docker `healthy` |

## Operational notes

- Bundle schema is versioned. A v2 bundle records module flags/BPMN data,
  route group restrictions, task/trigger enabled state, and script
  descriptions. v1 bundles without `schema_version` remain importable with
  legacy defaults.
- Group restrictions in bundles are exported as group names where possible.
  Orphaned IDs are exported as `id:<n>` and unresolved names as `name:<name>`
  so import fails closed instead of granting unintended access.
- The OpenAPI document is generated from `app.url_map` plus enabled module
  routes. `/__api` operations accept a session cookie or `X-API-Key`, admin
  and developer routes require a session, and webhooks document their
  per-trigger token/HMAC credential. The empty `admin_openapi` blueprint was
  removed, so `/__admin/__api` no longer appears as a phantom prefix.
- Set `STRUCTURED_LOGGING=true` to emit JSON logs to stdout and
  `<instance>/logs/platform.log`. It is off by default so local/test output
  stays readable. `log_execution()` and `log_webhook()` add structured context
  without overwriting reserved `LogRecord` fields.
- A smoke test scans every template's `url_for()` targets against the live URL
  map. The unused `admin/modules_list.html` was removed because it referenced
  four endpoints that no longer exist. The role-aware admin bar now comes from
  `admin/_nav.html` with `url_for()` links, adds Backups/API Keys/API Logs/OAuth
  and a search box for admins, and relies on Jinja escaping for the username
  and site name.
- Backups are consistent SQLite snapshots with a JSON manifest (SHA-256, size,
  Alembic revision, trigger). Restore rejects unverified, corrupted, or
  revision-mismatched backups, disposes live connections, creates an emergency
  backup, clears stale WAL/SHM files, and restores atomically. `BACKUP_RETENTION_COUNT`
  controls pruning. `BACKUP_AUTO_INTERVAL_MINUTES` (default `0`, disabled)
  enables scheduled snapshots via the scheduler's `_backup_maintenance` job;
  retention runs hourly regardless.
- The audit policy matrix now covers auth lifecycle, API-key use, role/scope
  denials, API export/import/upload/query runs, webhook auth outcomes, and
  backup lifecycle. `log_event()` appends redacted request context, and settings
  diffs record changed keys with secret values masked. Payload bodies, SQL
  text, tokens, and passwords are never written to the audit log.
- Runtime dependencies are exactly pinned in `requirements.txt`. Test/lint
  tooling lives in `requirements-dev.txt` and security scanners in
  `requirements-security.txt`, so production installs stay minimal and
  reproducible. CI runs a Python 3.11/3.12/3.13 matrix with `pip check`, a 45%
  coverage floor, blocking correctness lint rules, a Docker build, and
  report-only Bandit/pip-audit scans. The full flake8 baseline is clean at 120
  columns via `.flake8`, and all correctness selections return zero findings.
  Deprecated `Query.get`/`get_or_404`, `get_engine`, `utcnow`, and the legacy
  Alembic separator were removed; Python 3.11 compatibility is checked with a
  real `compileall` run because the local suite runs on 3.13.
- General DB-backed ceilings now apply to `/__api` and `/__admin`, keyed by
  authenticated user or client IP. Defaults are 300/min and 3000/hour for API,
  600/min and 6000/hour for admin; `0` disables a window and
  `GENERAL_RATE_LIMIT_ENABLED=false` disables both surfaces. Webhook deliveries
  are exempt because they already have a per-slug limiter, and API keys retain
  their own stricter per-key limits. Exceeded limits return JSON 429 with
  `Retry-After` and an audited event. A DB outage fails open for these general
  ceilings only; auth, webhook, and per-key limits remain independently
  enforced. Test fixtures clear the shared rate-limit table between tests.
- Webhook callers can send `X-Idempotency-Key` (or `?idempotency_key=`) for
  effectively once-only delivery. A repeated completed key replays the saved
  response with `Idempotent-Replay: true`; a concurrent in-flight key gets 409;
  a stale claim is reclaimed after `WEBHOOK_IDEMPOTENCY_TIMEOUT_SECONDS`
  (default 300). `WEBHOOK_DELIVERY_RETENTION_HOURS` (default 168, `0` disables)
  controls pruning, and `WEBHOOK_IDEMPOTENCY_ENABLED=false` restores the old
  always-fire behavior. Only a response fingerprint is audited, never the raw
  key. Email from scripts now enters a durable `email_outbox` table instead of
  blocking the request on SMTP; `_delivery_maintenance` flushes due rows every
  minute with exponential backoff up to `EMAIL_OUTBOX_RETRY_LIMIT` (default 5),
  then marks them `exhausted`. Claims use a lease so a worker that dies after
  claiming a row is retried after `EMAIL_OUTBOX_CLAIM_TIMEOUT_SECONDS`
  (default 300). The SMTP settings test still sends immediately.
  `EMAIL_OUTBOX_ENABLED=false` restores inline sends. Dead-letter rows now
  store a bounded JSON payload snapshot, so replay uses the original trigger
  context instead of empty globals; claims are atomic and stale `retrying`
  claims are reclaimed after `DLQ_RETRY_CLAIM_TIMEOUT_SECONDS` (default 300),
  with `DLQ_MAX_RETRIES` (default 5) preventing endless retries.
- F2 replaces the honest routing-label scaffold with real data isolation.
  Persisted tenants/memberships, a tenant-owned column on every application
  table, automatic ORM scoping/stamping, explicit `unscoped_query()` for
  platform lookups, tenant-bound API keys, tenant-scoped rate counters, tenant
  CRUD/switching admin pages, and the `tenant_isolation` migration backfill are
  all active. The data browser hides global tables and scopes all reads/writes;
  admin decorators derive permissions from the active membership while tenant
  management stays platform-admin-only. Dynamic tables carry `tenant_id`; only
  registered tables can be dropped, indexed, or counted. Raw SQL (saved
  reports, ad-hoc builder SQL, and scheduled report SQL) runs through temporary
  views: tenant-owned tables expose only the active tenant and global
  identity/configuration tables appear empty. Scheduler jobs and maintenance
  fan out over active tenants; public webhooks must resolve to exactly one
  authorized tenant; uploads are stored under `uploads/<tenant-id>/`. Global
  identity/settings/backup/OAuth/migration administration is platform-admin-only.
  `docs/TENANCY_SCOPE.md` records the architecture and intentional limits.
- P3 adds a dependency-free i18n framework: JSON catalogs in
  `app/translations`, `?lang=` plus session and `Accept-Language` selection,
  and key-text fallback. `DEFAULT_LOCALE`/`SUPPORTED_LOCALES` configure it;
  locales are normalized before any file access. The admin bar, auth screens,
  and shared shells are translated (English/Spanish/French), while DB-authored
  module templates remain in their authored language. Catalog key parity and
  fallback are covered by tests. All full-page templates now carry `lang`/`dir`,
  a skip link before navigation, a `<main>` landmark, and `static/a11y.css`
  (focus rings, contrast, labels, status roles, reduced motion). See
  `docs/I18N_A11Y.md` for the exact scope and limits.
- Docker deployment was validated from a rebuilt image, not just a build. That
  surfaced and fixed four real deployment defects: an f-string split that only
  Python 3.12+ parsed, a missing `requests` runtime pin, a `chardet` version
  that `requests` rejected, and Compose defaults that used a doubled
  `instance/` SQLite path and Secure cookies over plain HTTP. A subsequent
  tenancy re-validation rebuilt the image and started it on an empty SQLite
  database, applied Alembic through `tenant_isolation`, created 35 tables,
  completed setup/login, served admin and API pages, denied anonymous API
  access, reported `/healthz` `ok` from both scheduler leaders and followers,
  and reached Docker's `healthy` state. The health check no longer marks a
  scheduler-follower worker as degraded; followers keep a takeover monitor and
  the elected leader owns APScheduler.
