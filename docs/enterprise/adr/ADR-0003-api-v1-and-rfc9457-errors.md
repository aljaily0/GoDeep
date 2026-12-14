# ADR-0003: `/api/v1` namespace, OpenAPI 3.1, RFC 9457 errors, cursor pagination

- Status: Proposed
- Date: 2026-12-13

## Context
Current API is `/api/companies/{company_id}/...`, errors are `HTTPException` with Arabic prose, pagination is offset-style where present, no idempotency header.

## Decision
- New resources are exposed only under `/api/v1`; legacy routes stay until the frontend migrates (strangler). No breaking changes to legacy routes.
- Errors: `application/problem+json` per RFC 9457 with `type`, `title`, `status`, `detail`, `instance`, plus extensions `code` (stable machine code), `trace_id`, and `errors[]` for validation. Human text is localizable; machine code is not.
- Pagination: `limit` (max 100) + opaque `cursor`; response `{items, next_cursor}`; stable ordering `(created_at, id)`.
- `Idempotency-Key` header on all POSTs that create or trigger work; replay returns the original response.
- OpenAPI 3.1 spec exported and snapshot-tested; breaking changes require a new major (`/api/v2`).
- Tenant addressed by principal membership, not path ID, in v1 (path IDs permit enumeration).

## Consequences
+ Predictable client contract; contract tests possible.
- Two API generations coexist for a period; error handler must map legacy exceptions only on v1 routers.
