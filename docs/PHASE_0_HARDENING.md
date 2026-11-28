# Phase 0 Hardening — Progress Log

This is a living checklist for the Phase 0 items from `PythonAppFoundry-review.md`.
Each row is updated in the same commit that lands the fix, so work can be resumed
across sessions. Remaining phases are intentionally out of scope.

## Status

| ID | Item | Status | Commit |
|---|---|---|---|
| S1 | Eliminate double-render Jinja SSTI in admin views | Done | `fix(critical): eliminate double-render SSTI in admin views` |
| C1 | Restore `/__api/queries/<id>/run` and `/__api/openapi.json` (undefined names) | Done | `fix(api): restore broken endpoints (C1/F1)` |
| F1 | Fix broken dead-letter count in `/__api/metrics` | Done | `fix(api): restore broken endpoints (C1/F1)` |
| T1 | Read config per app instance; isolate tests from repo `data.db` | Done | `fix(config): read env per app and isolate pytest` |
| S3 | Fail closed on weak `SECRET_KEY`; remove debug/dev-server defaults | Done | `fix(security): fail closed on weak secrets and insecure defaults` |
| S4 | Escape username in injected admin bar | Done | `fix(security): escape username in injected admin bar` |
| S6 | Require authentication for group-restricted dynamic routes | Done | `fix(security): require auth for group-restricted routes` |

## Verification log

_Updated after each commit with the commands that were run and their results._

| Date | Command | Result |
|---|---|---|
| 2026-11-28 | `python -m pytest tests/test_phase0_hardening.py -q` | 3 passed |
| 2026-11-28 | `python -m pytest tests/test_phase0_hardening.py -q` (after C1/F1) | 7 passed |
| 2026-11-28 | `python -m flake8 app/routes/api.py app/services/openapi.py --select=F821` | exit 0 (no undefined names) |
| 2026-11-28 | `python -m pytest -q` (after T1) | **210 passed, 1 skipped** (was 36–42 failed) |
| 2026-11-28 | `python -m pytest -q` (after S3) | **214 passed, 1 skipped** |
| 2026-11-28 | `env -u SECRET_KEY -u APP_DEBUG python -c "import run"` | RuntimeError with key-generation instructions — fail-closed verified |
| 2026-11-28 | `python -m pytest tests/test_phase0_hardening.py -q` (after S4) | 15 passed |
| 2026-11-28 | `python -m pytest tests/test_phase0_hardening.py -q` (after S6) | 19 passed |

## Follow-ups explicitly deferred to Phase 1+

- C2: Alembic baseline, `triggers.hmac_secret` migration, inline fallback, schema parity test.
- C3: Gunicorn lifecycle and single scheduler owner across workers.
- C5–C10: Scheduler system jobs, async status/cancellation, atomic rate limits, API-key enforcement.
- S2: Script isolation out-of-process; S5/S7–S11: upload/email/script HTML sanitization, webhook auth, SSRF, remaining CSRF.
- F2–F14: True tenancy, bundle fidelity, backups, audit coverage, i18n/a11y, UI wiring.
