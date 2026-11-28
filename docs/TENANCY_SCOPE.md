# Tenancy scope (Phase 2, F2)

## Decision

PythonAppFoundry now uses **persisted tenants as real data boundaries**. A
tenant is a database row (`tenants`) with explicit active memberships
(`tenant_memberships`). The old routing-label-only behaviour has been removed.

### Architecture

- `Tenant` and `TenantMembership` are platform records; `User` and `Setting` are
  global identity/configuration records. Every other application table carries
  a non-null `tenant_id` foreign key.
- `app/services/tenant.py` sets the active tenant from the authenticated
  principal (session membership or API-key membership). Subdomains and path
  prefixes only *select* an already-authorized tenant; they never grant access.
- A SQLAlchemy `do_orm_execute` listener adds `tenant_id = <active>` to every
  ORM statement for tenant-owned models. A `before_flush` listener stamps new
  rows with the active tenant. Credential/platform lookups must opt out
  explicitly with `unscoped_query()`.
- `tenant_context(tenant_id)` provides an auditable boundary for background
  jobs and migrations; `teardown_request` clears request state.
- API keys are validated globally but bound to the key owner's active
  membership before any application data is read. Rate-limit counters are
  tenant-scoped as well.
- Migration `tenant_isolation` creates the tenant tables, backfills every
  legacy row into tenant 1, converts single-column uniques into composite
  per-tenant uniques, and grants existing users a default membership.

### Admin controls

Global admins create/edit tenants and memberships under `/__admin/tenants`.
Every authenticated user can switch to another tenant they actively belong to
via the tenant selector in the admin bar. The server revalidates membership on
every request; forged session or form values are rejected with `403`.

### Implementation status

The boundary is covered by `tests/test_tenant_routing.py`, including ORM
scoping, raw SQL, admin data access, membership-bound roles, API keys, webhook
resolution, and per-tenant upload storage. Tenant SQL shadows every known table
with a temporary view: tenant-owned tables expose only the active tenant's rows,
and global identity/configuration tables appear empty. Dynamic-table browser,
index, and dashboard counts are tenant-scoped. Background jobs fan out over
active tenants, and public webhooks must resolve to exactly one authorized
tenant. See `docs/PHASE_2_ENHANCEMENTS.md` for the verification log.

Remaining intentional limits: one global user identity is shared across
memberships; platform administration (users, tenants, global settings, OAuth,
backups, migration) requires the global `admin` role; and raw SQL cannot read
global tables or schema-qualified names.
