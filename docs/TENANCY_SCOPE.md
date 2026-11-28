# Tenancy scope (Phase 2, F2)

## Decision

PythonAppFoundry is **single-tenant**. The existing “multi-tenant support” is
retained only as a **tenant routing label**: `app/services/tenant.py` recognizes
a subdomain or path prefix and exposes a `Tenant` object on `flask.g`.

It does **not** provide tenant isolation:

- there is no persisted `Tenant` model and no `tenant_id` column on any table;
- no query is scoped by tenant, so every caller sees every module, script,
  route, credential, execution log, and dynamic row;
- authentication and authorization are global — a user or API key is not bound
  to a tenant;
- credentials, uploads, backups, and scheduler state are shared;
- `tenant_required` (now `tenant_route_required`) only checks that a routing
  label exists. It is not an access-control boundary.

Do not deploy this feature for multiple untrusted organizations on the
assumption that their data is separated. It is not.

## Why this decision

True isolation requires a tenant model and migration/backfill, a `tenant_id` on
every application table, tenant-scoped queries and relationships, per-tenant
auth/API keys/credentials, upload and backup segregation, scheduler ownership,
and tests proving cross-tenant access is impossible. That is a substantial
redesign of every data path, not a configuration flag. Honest relabeling avoids
a dangerous security claim while preserving the routing hook for a future
implementation.

## What would be required for real tenancy

1. Persisted tenants with stable IDs and a default/public tenant.
2. `tenant_id` foreign keys on users, modules, scripts, forms, templates,
   routes, tasks, triggers, query reports, credentials, API keys, execution
   logs, audit logs, dynamic tables, and uploads.
3. A request-scoped tenant set during authentication (not inferred from an
   untrusted subdomain alone) and enforced in every read/write path.
4. Per-tenant credential encryption boundaries and object-storage prefixes.
5. Cross-tenant regression tests for every model and endpoint, including
   exports, bundles, backups, scheduler tasks, and webhooks.

Until those items exist, treat all data in an installation as belonging to one
trust domain.
