# Legacy members - Increments 10d (per-organization suspension) and 10e (invitations)

Branch `feature/aurora-enterprise`. Implements BC-2 (Q2) and BC-1 (Q1) of `LEGACY_MEMBERS_DESIGN_INCREMENT_10.md`.
Migrations: `0038_membership_status`, `0039_membership_invitations` (chain from `0037_audit_key_boundaries`).

## 10d - per-organization suspension

* `memberships.status` (`active` | `suspended`, NOT NULL, server default `active`; existing rows backfilled `active`).
* `PATCH /api/companies/{id}/members/{user_id}/status` (permission `members.suspend`, owner only; body unchanged
  `{is_active: bool}`) now flips `memberships.status` of THIS company only. `users.is_active`, `token_version`, sessions and the
  user's other companies are untouched (no global logout). Owner target -> 403, self -> 403, unknown/other-tenant user -> one
  404 `العضو غير موجود في هذه الشركة` (the global `users` lookup, an enumeration oracle, is gone). Response:
  `{user_id, is_active, status, message}`.
* **Enforcement (fail closed, below the routes):** `resolve_tenant` (`app/enterprise_core.py`, used by `/api/v1/...` and every
  migrated legacy route through `build_company_permission`) and `get_membership` (`app/api.py`, used by the not-yet-migrated
  legacy routes, `iam/permissions`, transfer) deny any membership whose status is not exactly `active` with 403
  (`ليست لديك الصلاحية المطلوبة` on legacy paths, `membership_suspended` problem code on `/api/v1`). The denial is chained as
  `authz.deny` (reason `membership_suspended`). Takes effect on the next request (role/status are read live per request).
* Audit: legacy `audit_logs` `member.status_changed` (+ previous/new status) and chained `member.suspended` /
  `member.reactivated` (details: previous_status, status, target_role). No-op changes write nothing.
* `GET /members` adds `status`; `is_active` now means "account active and not suspended in this company".
  `GET /api/me` adds `status` per company (a suspended company stays listed so the UI can explain it).
* Ownership transfer to a suspended member is refused (same 404 text as an inactive target). Owners can still change the role of
  or remove a suspended member. Task assignment to / notifications for a suspended member are not changed (they grant no access).
* Behaviour change vs 10a-10c (intended, BC-2): the status route no longer disables the account globally; tests updated
  (`test_legacy_members_rls_increment10.py`, `test_authz_integration.py`).

## 10e - invitations

Routes (`app/api.py`):
| Route | Permission | Notes |
|---|---|---|
| `POST /api/companies/{id}/invitations` | `members.manage` (+ `members.manage_admin` for role `admin`) | body `{email, role, expires_in_hours=168 (1..720)}`; `owner` is rejected by validation (422): ownership only via transfer. 201 returns the raw `token` ONCE. 409 if the e-mail is already a member or has a live pending invitation (an expired pending one is marked `expired` and replaced). |
| `GET /api/companies/{id}/invitations` | `members.read` | pending invitations (`status` shows `expired` once past expiry); never returns token or hash. |
| `DELETE /api/companies/{id}/invitations/{invitation_id}` | `members.manage` (+ `manage_admin` for admin invitations) | marks `revoked`; non-pending -> 409. |
| `POST /api/invitations/accept` | authenticated user only | body `{token}` (in the body, not the URL, to keep it out of access logs). |

* Token: `secrets.token_urlsafe(32)`; only its SHA-256 is stored (`token_hash`, unique), same convention as password-reset tokens.
  There is no mailer, so the token is handed to the inviter once in the create response to pass on out-of-band.
* Accept: unknown token OR token issued to a different e-mail than the authenticated user -> identical 404 (no oracle);
  expired/revoked/already used -> 410; already a member -> 409. Single use is enforced by the company lock +
  `FOR UPDATE` re-read of the invitation and the `status='pending'` check inside the transaction. The membership gets the invited
  role (never owner). Audit: `member.invited`, `member.invitation_revoked`, `member.invitation_accepted` (legacy + chain).
* Invitations also make the shared-identity attack (X1) impossible via this path: the inviter never chooses or knows a password,
  and an existing user must accept explicitly (X2).

### RLS design for the invitee
`membership_invitations` has `ENABLE + FORCE ROW LEVEL SECURITY` and the same `tenant_isolation` policy as 0035
(`org unset OR company_id = app.current_org_id`), and is in `RLS_PROTECTED_TABLES` (startup check). All admin routes run
org-scoped through `build_company_permission`. Accept runs before the user is a member, so there is no tenant to resolve: the
row is looked up by the unique 256-bit token hash with the org UNSET (allowed by the loose policy, exactly like login-adjacent
reads of `memberships`); the e-mail must match the authenticated user; only then `set_rls_org(invitation.company_id)` is applied
and the company lock, the invitation update and the membership insert run under the invitation's org (the WITH CHECK passes for
that org only). The lookup cannot be used to enumerate: it needs the secret hash preimage. **Limit:** when the strict policy
(unset = no rows, V6-07) is introduced, this lookup needs a dedicated mechanism (e.g. a permissive policy branch on a
transaction-local `app.invitation_token_hash` setting or a SECURITY DEFINER lookup function).

## Decisions / open questions (please confirm)
1. **Old direct-add route kept.** `POST /api/companies/{id}/members` is unchanged (still creates users with an admin-chosen
   password / attaches existing users without consent: threats X1/X2 stay open on that route). Reason: removing it breaks
   existing clients/UI and there is no sign-up path for new users yet. Recommended next step: deprecate it (410 or feature flag
   `MEMBERS_DIRECT_ADD_ENABLED=false` in production) once a UI exists for invitations.
2. **Unknown e-mail:** acceptance requires an existing authenticated user; there is no unauthenticated "create account at
   acceptance" flow (no self-service sign-up exists). Inviting an e-mail without an account is allowed, but it can only be
   accepted after the account exists.
3. Suspended member response is 403 (not 404); the company remains visible in `/api/me` with `status: suspended` (Q3).
4. Token handed to the inviter in the response (no e-mail delivery); to be replaced by a mailer.
5. Not done: frontend (permissions mirror, invitation UI), rate limiting of `/api/invitations/accept` (256-bit token), cleanup job
   for old invitations, filtering suspended admins out of overdue-notification recipients.
