# Additive counts and filters

All changes are additive: calls without the new parameters return exactly what they returned before.
Every query is scoped to the caller's organization on the RLS-scoped session.

## Legacy dashboard
`GET /api/companies/{company_id}/dashboard` (permission `tasks.read`, unchanged)
- New fields next to `tasks_pending/approved/rejected`: `tasks_in_progress`, `tasks_completed`.

## Approvals (`/api/v1/organizations/{organization_id}`)
- `GET /approvals?status=pending|granted|rejected` (permission `tasks.read`): optional filter; any other value
  returns 422 (`validation_error`). Pagination (`limit`, `cursor`) applies to the filtered set.
  Note: "consumed" and "expired" are not stored statuses (they derive from `consumed_at` / `expires_at`).
- `GET /approvals/summary` (permission `tasks.read`) -> `{"counts": {"pending": n, "granted": n, "rejected": n}, "total": n}`.
  The three known statuses are always present (zero-filled). Declared before `/approvals/{approval_id}`.

## Audit events
`GET /audit-events` (permission `audit.read`); ordering (`seq` desc) and cursor pagination unchanged. New optional filters, ANDed:
- `action`: exact match; a trailing `*` makes it a prefix match (`approval.*`). `%` and `_` are literal.
- `actor_user_id`: integer >= 1.
- `target_type`: exact match.
- `since`, `until`: ISO 8601, both inclusive, compared with `occurred_at`; naive values are read as UTC.
  `since > until` returns 422 (`invalid_time_range`); unparsable values return 422 (`validation_error`).
`GET /audit-events/verify` is unchanged (always verifies the whole chain).
