# ADR-0002: Tenant isolation = application layer + PostgreSQL RLS

- Status: Proposed
- Date: 2026-12-13

## Context
Current isolation is only application-level: each query filters `company_id` by hand (30 explicit filters in `api.py`; `get_membership` returns 404 for non-members). One missed filter leaks data. No RLS exists.

## Decision
1. Resolve tenant from the authenticated principal's membership; expose a `TenantContext` dependency.
2. Every tenant-owned table carries `tenant_id` (legacy `company_id` is the tenant key until renamed via view/alias).
3. Per-transaction `SET LOCAL app.tenant_id = <id>`; RLS policies `USING (tenant_id = current_setting('app.tenant_id')::bigint)` with `FORCE ROW LEVEL SECURITY`.
4. Application connects as a non-owner role without `BYPASSRLS`; migrations use a separate owner role; background workers set tenant context explicitly per job.
5. Platform-wide tables (e.g. global audit anchor) are explicit exceptions with their own role.
6. Tests run as the app role and assert that an unfiltered `SELECT` returns zero foreign rows.

## Consequences
+ Defense in depth; missed filters become empty results rather than leaks.
- Connection-pool hygiene: `SET LOCAL` only, never session-level `SET`.
- Cross-tenant admin features need a deliberate, audited bypass path.
- Performance: composite indexes starting with `tenant_id` (partially present: see `test_tenant_query_indexes.py`).

## Alternatives rejected
Schema-per-tenant (migration fan-out cost at scale); DB-per-tenant (reserved as an option for regulated tenants later).
