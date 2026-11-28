# Phase 1 Hardening — Progress Log

Continuation of `docs/PHASE_0_HARDENING.md`. Phase 1 items from the review:
C2, S2, S7/S8, C3/C5, C7/C8, C9/C10, S5/S9/S11, and S12–S18.

Each item is updated in the same commit that lands it. Out-of-scope (Phase 2):
F2–F14 product gaps and P3 i18n/a11y work.

## Status

| ID | Item | Status | Commit |
|---|---|---|---|
| C2 | Real Alembic baseline; `hmac_secret` migration; remove startup `create_all()`; schema-parity test | Done | `fix: own schema with Alembic from empty databases` |
| S2 | Close script sandbox escape; make trust model explicit | Done | `fix(security): validate script AST before execution` |
| S7 | Require token/HMAC on webhooks; global async concurrency cap | Done | `fix(security): authenticate webhooks and cap async queue` |
| S8 | Block SSRF in script `call_api()` | Done | `fix(security): block SSRF in script call_api()` |
| C3 | Gunicorn lifecycle and single scheduler owner | Done | `fix: give Gunicorn one scheduler owner and safe hooks` |
| C5/C6 | System jobs survive `refresh_tasks()`; fix stale scheduler alias | Done | `fix: preserve scheduler system jobs and live status` |
| C7/C8 | Async execution status/timeouts; pool cancellation | Done | `fix: report async failures and preserve live pools` |
| C9/C10 | Atomic rate limits; enforce API keys on `/__api` | Done | `fix: make rate limits atomic and enforce API keys` |
| S5 | Remove active-content uploads; force attachment | Done | `fix(security): block active-content uploads and force attachment` |
| S9 | Escape script-generated HTML/JS; remove `|safe` on form schema | Done | `fix(security): escape script-generated markup` |
| S11 | Sanitize/escape incoming email HTML | Done | `fix(security): sandbox untrusted incoming email HTML` |
| S12–S18 | CSRF, GET state changes, status auth, tracebacks, refine exposure | Done | `fix(security): authenticate status and redact client errors` |

## Verification log

_Updated after each commit with commands and results._

| Date | Command | Result |
|---|---|---|
| 2026-11-28 | `python -m pytest tests/test_file_upload.py -q` (after S5) | 12 passed |
| 2026-11-28 | `python -m pytest tests/test_phase1_hardening.py -q` (after S11) | 1 passed |
| 2026-11-28 | `python -m pytest tests/test_phase1_hardening.py tests/test_script_runner.py -q` (after S9) | 15 passed |
| 2026-11-28 | `python -m pytest -q` (after S9) | 226 passed, 1 skipped |
| 2026-11-28 | `python -m pytest tests/test_phase1_hardening.py tests/test_script_runner.py tests/test_sandbox_guard.py tests/test_webhook_hmac.py -q` (after S2) | 40 passed |
| 2026-11-28 | `python -m pytest tests/test_phase1_hardening.py -q` (after S8) | 14 passed |
| 2026-11-28 | `python -m pytest tests/test_phase1_hardening.py -q` (after C7/C8) | 19 passed |
| 2026-11-28 | `python -m pytest -q` (after C7/C8) | 241 passed, 1 skipped |
| 2026-11-28 | `python -m pytest tests/test_phase1_hardening.py -q` (after C5/C6) | 21 passed |
| 2026-11-28 | `python -m pytest -q` (after C5/C6) | 243 passed, 1 skipped |
| 2026-11-28 | `python -m pytest tests/test_phase1_hardening.py -q` (after C3) | 24 passed |
| 2026-11-28 | `python -m pytest -q` (after C3) | 246 passed, 1 skipped |
| 2026-11-28 | `python -m pytest tests/test_migrations.py -q` (after C2) | 14 passed |
| 2026-11-28 | `python -m pytest -q` (after C2) | 249 passed, 1 skipped |
| 2026-11-28 | `python -m pytest -q` (after C9/C10) | 253 passed, 1 skipped |
| 2026-11-28 | `python -m pytest -q` (after S7) | 257 passed, 1 skipped |
| 2026-11-28 | `python -m pytest -q` (after S12/S13/S14/S17/S18) | 266 passed, 1 skipped |
| 2026-11-28 | `python -m pytest -q` (after S15/S16) | 270 passed, 1 skipped |
| 2026-11-28 | `python -m flake8 app tests --select=F821` | no issues |

## Operational notes

- Gunicorn must run with `preload_app = False`. Each worker imports `run:app`
  and owns its own AppState; no hook calls `create_app()` in the master.
- Scheduler ownership is elected with a non-blocking file lock at
  `<instance>/scheduler.lock`. Only the leader runs APScheduler jobs; other
  workers retry every 30s if the leader dies. This is a single-host lock —
  multi-host deployments should run a dedicated scheduler service instead.
- Prometheus metrics remain per-worker. Aggregate across workers externally.
- Startup schema is owned by Alembic: a fresh database is migrated from the
  real `001_initial` baseline (no more `db.create_all()`), and a legacy
  untracked database is upgraded inline and stamped at head once. Startup
  migrations are serialised with `<instance>/migration.lock`. Set
  `PAF_SKIP_STARTUP_MIGRATIONS=true` when migrations are run externally.
- For an existing untracked SQLite database, run
  `python scripts/repair_legacy_db.py sqlite:///instance/data.db` (it writes a
  `.bak` first) or simply start the app once, which performs the same repair.
- `/__api` endpoints now require an authenticated session or `X-API-Key`.
  `/__api/metrics` is authenticated too; Prometheus must use a read-only API
  key (or a network-restricted scraper) rather than anonymous access. API-key
  rate limits and all `rate_limit_attempts` writes are atomic in one SQL
  statement; the in-memory fallback is process-local and mutex-protected.
- Webhooks with configured triggers now require a valid `token`/Bearer value
  or `X-Webhook-Signature` before any script runs. Set
  `WEBHOOK_ALLOW_UNAUTHENTICATED=true` only as a temporary migration escape
  hatch for legacy senders. Async submissions are capped globally by
  `ASYNC_MAX_CONCURRENT_EXECUTIONS` (default 50, `0` disables); full queues
  return HTTP 503. Rows stuck from a dead worker are recovered after
  `ASYNC_STALE_AFTER_SECONDS` (default 300) so the cap cannot wedge forever.
- All cookie-authenticated POSTs that change state now require a CSRF token
  (chat, OAuth, BPMN, module import/upload/query-run, API-log clear, backup
  creation, module deletion). Requests authenticated with `X-API-Key` are
  exempt because they are not cookie-driven; templates and BPMN `fetch()`
  calls now send the token. Destructive GET routes render a confirmation page
  only — log clearing, backup creation, and module deletion require POST.
  `/__admin/chat/refine/<id>` is POST-only and developer/admin-only.
  CSRF decorators stay outside the auth decorators so `g._api_key_id` is set
  before the CSRF check; API-key requests are therefore exempt from CSRF
  because they carry no ambient cookie credentials.
- `/__api/execution/<id>` is no longer public: admin/developer sessions may
  poll any execution, while API keys must be scoped to that execution's module
  (admin-owned keys are not a global bypass). The response contains coarse
  status fields only; result summaries and error messages stay in the
  admin-only debug view. Async webhook callers that return `status_url` must
  present a session or a module-scoped `X-API-Key` when polling.
- HTTP clients never receive Python tracebacks or raw exception text. Script
  errors are logged server-side with `logger.exception()` and stored in the
  admin-only `ExecutionLog`; clients get a generic message. Sandbox validation
  errors remain explicit because those messages are authored by the platform.


## Deferred to Phase 2

- F2 tenancy decision; F3 bundle/version fidelity; F4 backup integrity/scheduling; F5 audit coverage; F6 OpenAPI accuracy; F8 delivery guarantees; search/observability/i18n/a11y.
