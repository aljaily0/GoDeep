# /api/v1 contracts (Phase 6, increment 4)

Scope: the `/api/v1` surface only. The legacy `/api/companies/{company_id}/...` routes are unchanged and remain **legacy**
(see `LEGACY_ROUTES_INVENTORY.md`). Enforced by `backend/tests/test_api_v1_contracts.py`.

## Contracts

| Contract | Rule | Where |
|---|---|---|
| Authorization | every `/api/v1/organizations/...` route is behind `require_permission(<perm>)`; the five `/api/v1/platform/*` routes check `is_platform_operator` inline (403 `platform_operator_required`, denial recorded) | `enterprise_core.build_tenant_dependencies`, `ai_governance_api`, `outbox_admin_api` |
| Errors | `application/problem+json` with `type`, `title`, `status`, `code`, `correlation_id` for 400/401/403/404/422/428 | `app/problem.py` |
| Idempotency-Key | one check: missing -> 428 `idempotency_key_required`; malformed (`^[A-Za-z0-9._:-]{8,200}$`) -> 400 `idempotency_key_invalid`. Storage/replay stays in `enterprise_core` (`idempotency_lookup/store/reserve`) | `app/api_contracts.py` (`validate_idempotency_key`) |
| Pagination | opaque URL-safe base64 cursor, `{"items": [...], "next_cursor": str \| null}`; a bad cursor is 400 `invalid_cursor` | `enterprise_core.encode_cursor/decode_cursor` (integer keyset), `api_contracts.encode_time_cursor/decode_time_cursor` ((timestamp, uuid) keyset, outbox dead letters) |

Resource-creating POSTs that require the header: tasks, approvals, agent-executions, engineering requests / execution-requests /
executions, outbox requeue (plus the optional header on task approve/reject/cancel/reopen).

## Changes made in this increment (backward compatible)

- The five copies of the Idempotency-Key check (plus `tasks_api`) now call `api_contracts.validate_idempotency_key`; status codes,
  problem codes and messages are byte-identical.
- The outbox cursor encoder/decoder moved into `api_contracts` (same wire format).
- `GET .../ai-egress-audit`: `cursor` is now an opaque string like every other list. The legacy raw integer (`?cursor=123`) is still
  accepted. `next_cursor` is emitted opaque; the frontend (`AuditTab`, `usePagedList<string>`) already treats it as an opaque string.
  Only difference: an out-of-range integer is now 400 `invalid_cursor` instead of 422.

## Documented gaps (allowlisted in the contract test, not changed)

- GAP `approvals` list: the opaque cursor hides an OFFSET (`encode_cursor(after + limit)`), so pages can shift if rows are inserted
  between requests. A (created_at, id) keyset would fix it; deferred because it changes cursor semantics for live clients.
- GAP `POST .../engineering/repositories` has no Idempotency-Key; the unique repository name returns 409 on a replay.
- `GET .../tasks/{id}/events` and `GET .../ai-usage` take `limit` without a cursor (seq-polling timeline; aggregated summary).
- State-transition POSTs (start, complete, approve, reject, cancel, ... ) have no key: the state machine and row locks make a replay
  a 409/no-op.

## Center capability manifest

`backend/app/center_manifest.py` is a static, typed list of the centers that exist (route prefixes, permissions, event types from
`event_contracts`, status). The test checks each prefix, permission and event type is real and that no `/api/v1` route is unowned.

| Center | Status | Notes |
|---|---|---|
| Software Engineering | real | `/engineering/*` |
| AI Governance | real | `/ai-*`, `/knowledge/*`, `/platform/ai-providers` |
| Command Center | partial | tasks, approvals, audit, agent executions, kill switch, outbox admin |
| PLM | partial | legacy product routes only, no `/api/v1` |
| SOC, Evolution, TVCP | absent as centers | kernel libraries in `aurora/` with no `/api/v1` surface |
| Mobile, Complex Systems | absent | nothing implemented |

Absent centers are deliberately not in the manifest.
