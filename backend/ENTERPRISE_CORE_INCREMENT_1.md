# Enterprise Core - Increment 1 (backend)

## What already existed (verified in code)
- Tenancy: `companies` (= organization) and `memberships` (role per user/company); `require_company` / `get_membership` return 404 to non-members on legacy `/api/companies/{id}/...` routes.
- RBAC: `app/iam.py` `authorize()` with deny-by-default role grants and a tenant/resource attribute check (usable as the ABAC hook).
- Identity: JWT + persistent `auth_sessions`, revocation, token versioning, TOTP MFA (migration 0021).
- Audit: `audit_logs` table + `audit()` helper. NOT append-only enforced and NOT hash-chained.
- Tasks: `tasks` table and legacy endpoints (company_id, not organization_id).
- Errors: plain FastAPI `{"detail": ...}`; no correlation IDs; no problem+json.
- Absent: approvals with binding, outbox, idempotency keys, cursor pagination, `/api/v1`.

## What was added
- `app/problem.py`: RFC 9457 `application/problem+json` handlers (HTTP + validation errors) scoped to `/api/v1/*` only (legacy shape unchanged); pure-ASGI correlation-ID middleware (`X-Correlation-ID`, validated or minted, echoed on every response).
- `app/enterprise_core.py`: `TenantContext`/`resolve_tenant` (non-member -> 404, missing permission -> 403 via `iam.authorize`), hash-chained append-only audit (`append_audit_event`, `verify_audit_chain`, ORM update/delete guards), transactional outbox writer (`enqueue_outbox_event`), cursor encode/decode, idempotency helpers.
- `app/enterprise_api.py`: router under `/api/v1/organizations/{organization_id}`: `GET audit-events` (cursor), `GET audit-events/verify`, `POST/GET approvals`, `GET approvals/{id}`, `POST approvals/{id}/grant|reject`.
- `app/models.py`: `EnterpriseAuditEvent`, `EnterpriseApproval`, `OutboxEvent`, `IdempotencyRecord` (all carry `organization_id` -> `companies.id`).
- `app/api.py`: 3 lines (install handlers, include router).
- `alembic/versions/0022_enterprise_core.py` (down_revision `0021_iam_sessions_mfa`), reversible; PostgreSQL trigger blocks UPDATE/DELETE on audit events.
- `tests/test_enterprise_core.py`.

## Design notes
- Organization == existing `companies` row (no duplicate tenant table).
- Permissions reuse existing grants: `audit.read`, `tasks.create` (request), `tasks.approve` (decide), `tasks.read`.
- Approval decision must restate operation/target_type/target_id/artifact_digest/policy_version; any mismatch (or stale policy version) -> 409 and an audit event. Requester deciding -> 403 and an audit event. Granted/rejected are terminal.
- Event types: `aurora.approval.requested.v1`, `.granted.v1`, `.rejected.v1`. Outbox rows are written in the same transaction; no publisher exists yet.

## Known limitations / not done
- No PostgreSQL RLS; isolation is application-level only.
- Legacy task endpoints do not yet emit `aurora.task.created.v1` or `organization_id`-named columns; legacy `audit_logs` not migrated to the chain.
- Hash chain is tamper-evident, not tamper-proof (no external anchoring/signing).
- Idempotency records have no TTL cleanup.
- Approvals list uses offset-based cursor (ids are UUIDs); audit list uses seq-based keyset.
- Tests run on SQLite; row locks (`FOR UPDATE`) and the PG trigger are untested here.
