# Legacy routes migration - Increment 10 DESIGN: members / ownership / status

Status: **DESIGN ONLY. Nothing in this document is implemented.** Branch `feature/aurora-enterprise`. All `file:line` values are for the current working tree (the inventory rows are +1 line off for some handlers because of the decorator line; handler `def` lines are quoted here).
Inputs: `LEGACY_ROUTES_INVENTORY.md`, `LEGACY_ROUTES_MIGRATION_INCREMENT_7.md`/`_8.md`/`_9.md` ("Remaining batches" item 1/2: "security-critical; global effects of `change_member_status`, token-version bumps; `add_member` discloses e-mail membership - design first"), `app/api.py`, `app/enterprise_core.py`, `app/iam.py`, `app/models.py`, alembic 0024/0034.

## Decisions (user, 2026-12-16)
* **Q1** `add_member` moves to an invitation system (BC-1). Implemented LATER in increment 10e, not now.
* **Q2** Member status becomes per-organization suspension (BC-2). Implemented LATER in 10d, not now.
* **Q4** Exactly one owner per company, enforced by the database (BC-4). Implemented LATER in 10c, not now.
* **Scope now:** 10a (mechanical migration) + 10b (RLS on `memberships`, loose policy) only; see `LEGACY_ROUTES_MIGRATION_INCREMENT_10.md`.
* **Still OPEN (no decision yet):** Q3, Q5, Q6, Q7, Q8 (strict RLS later; loose policy used in 10b), Q9, Q10, Q11 (frontend permission mirror), Q12.

Convention: **[BC-n]** = intentional behavioural change that needs the user's explicit approval (section 3.4). Anything not marked BC keeps legacy behaviour (same status codes, Arabic `detail` strings, response shapes, role sets).

---------------------------------------------------------------------------------------------------

## 0. Executive summary (key risks)

1. **Global account disable by a tenant owner (cross-tenant DoS / privilege abuse).** `PATCH .../members/{user_id}/status` (`api.py:1700`) flips `users.is_active` and bumps `users.token_version` for the user in *every* company. An owner of company A can disable (and log out everywhere) any user that is a non-owner member of A, including the owner/admin of company B, once that user has been added to A (see risk 2). The same call can re-enable a user that B's owner had disabled for security reasons. The audit row lands only in A.
2. **`add_member` attaches *existing global users* to any tenant without consent and lets the adding admin pre-know a password.** (`api.py:1632-1643`). For an unknown e-mail a user is created with the admin-chosen password; for a known e-mail the supplied password/name are silently ignored and the existing identity is attached. Consequence chain: admin of A creates `x@corp` with a password A's admin knows; later B's admin legitimately adds `x@corp` (the user already exists, so it is just attached); A's admin can now log in as `x` and reach B (**cross-tenant takeover via shared identity**). Also: no consent for membership, e-mail existence side-channel via `hash_password` timing (only executed for new users), `IntegrityError` -> HTTP 500 on concurrent add.
3. **Ownership can be duplicated or destroyed by races; nothing in the DB enforces "exactly one owner".** `transfer_company_ownership` reads the actor membership *before* it takes the company lock (`api.py:1664` vs `1667`) and re-checks the stale in-memory role (`1683`): two concurrent transfers by the same owner can both succeed -> **two owners** (and owners are immune to every other route, so they cannot be removed). Conversely `change_role` (1650), `remove_member` (2542) and `change_member_status` (1700) read the target without any lock/re-check, so a concurrent transfer to the same target can end with **zero owners** or a globally disabled new owner (lost update).
4. **User-id existence oracle** for any owner: `transfer` answers 404 for "missing or inactive" vs 400 "must be a member" (`1675-1680`); `change_member_status` answers 404 "user not found" vs 404 "not in this company" (`1707-1712`): enumerates global user ids / active state across tenants.
5. **Audit gaps.** All five handlers write only the plain, non-chained, deletable `audit_logs` table (`audit()` at `api.py:340`); `member.role_changed` has no previous role, `member.removed` has no role/details, `member.added` does not say whether the user was created or attached, global side effects (`is_active`, `token_version`) are not recorded in the *other* orgs the user belongs to. Allow/deny chain events (`authz.*`) exist only after migration and do not carry the target.
6. **RLS on `memberships` is feasible now under the existing "org unset = unrestricted" policy and does not break any reader** (section 4), but a *strict* policy cannot be switched on before `/api/me`, `audit_user_security_event`, the overdue sweep, bootstrap/`create_company` get explicit contexts. `users`, `auth_sessions`, `revoked_tokens` cannot get a *tenant* policy (no tenant column; read before the org is known). `notifications` can (has `company_id`) but belongs to batch 2.
7. Incidental (out of scope, noted): `GET /api/auth/sessions` reads `row.last_seen_at` (`api.py:973`) but the model/migration column is `last_authenticated_at` (`models.py:31`, `0021_iam_sessions_mfa.py:30`) -> `AttributeError` (500) whenever the caller has a session. Fixed separately in commit c49a11b (reads `last_authenticated_at`, response key unchanged, regression test in `tests/test_authz_integration.py`).

**Proposed model (one line):** migrate the 5 member routes onto `build_company_permission` with `members.read` / `members.manage` (+ `members.manage_admin` for admin-touching actions) and two **new owner-only** permissions `members.suspend` and `company.transfer_ownership`; make status a **per-organization membership state** instead of a global user flag; enforce one-owner with a partial unique index plus row locks; write member events to the tenant hash chain (every affected org); put `memberships` under the existing 0024-style RLS policy (unset = unrestricted); leave `users`/`auth_sessions`/`revoked_tokens` without tenant RLS.

---------------------------------------------------------------------------------------------------

## 1. Exact route inventory (family + everything else that writes `memberships` or bumps `token_version`)

### 1.1 Routes in scope (5 of the 33 remaining + the 98th/last-in-file `DELETE`)
The remaining-33 list in the inventory that belong to this family: rows 60, 61, 62, 63, 64, 98. (Inventory count "97 routes" numbers rows up to 98 because of its own numbering; the 6 below are the whole members/ownership/status family. There is **no** invitation route, no list-invitations route, no leave-company route, and no `/api/v1` membership/IAM-management route - `app/enterprise_api.py` has no member endpoints; `/api/v1` only *reads* membership through `resolve_tenant`.)

| # | Method + path | Handler (file:line) | Current gate | Tables read / written | Side effects |
|---|---|---|---|---|---|
| M1 | `POST /api/companies/{company_id}/members` | `add_member` `api.py:1632` (decorator 1631) | `current_user` + `require_company(owner,admin)` (1633); `role=admin` only if actor is owner (1636) | R: `users`, `memberships`; W: `users` (INSERT if e-mail unknown, with admin-chosen password, `hash_password` 1641), `memberships` (INSERT), `audit_logs` (`member.added`, details `{role}` only) | Creates a **global** identity if new. If e-mail already exists: password/full_name ignored, existing identity attached (no consent, no notification). 409 only when already a member of *this* company (1639). Response echoes `user_id`, `email`. |
| M2 | `GET /api/companies/{company_id}/members` | `list_members` `api.py:1645` | `require_company(owner,admin,manager)` (1646) | R: `memberships`, `users` (JOIN) | Returns `user_id, email, full_name, role, is_active`; `is_active` is the **global** flag. |
| M3 | `PATCH /api/companies/{company_id}/members/{user_id}` (role) | `change_role` `api.py:1650` | `require_company(owner,admin)`; self-change 403 (1652); target owner 403 (1655); admin touching admin (target or new role) owner-only (1658) | R/W: `memberships`; W: `audit_logs` (`member.role_changed`, `{role}` only) | Takes effect immediately: role is re-read from `memberships` on every request (`get_membership` 297 / `resolve_tenant` enterprise_core.py:78), so no token bump is needed or done. |
| M4 | `POST /api/companies/{company_id}/ownership/transfer` | `transfer_company_ownership` `api.py:1663` (decorator 1662) | `require_company(owner)` (1664); company-name confirmation (1669); target must be active user and a member | R/W: `companies` (`FOR UPDATE`, 1667), `users` (`FOR UPDATE` target, 1674), `memberships` (`FOR UPDATE` target only, 1677), W: `audit_logs` (`company.ownership_transferred`) | Previous owner -> `admin`, target -> `owner`. **Bumps `token_version` of both users (1687-1688) = logs both out of ALL companies**; `auth_sessions` rows are NOT marked revoked (unlike password reset 912 / MFA disable 1047). |
| M5 | `PATCH /api/companies/{company_id}/members/{user_id}/status` | `change_member_status` `api.py:1700` | `require_company(owner)` (1703); self 403 (1704); target owner 403 (1713) | R: `users` (`db.get`, no lock), `memberships`; W: `users.is_active` + `users.token_version` (1715-1717), `audit_logs` (`member.status_changed`) | **GLOBAL**: affects the user in every company; `current_user` rejects inactive users (api.py:291) and stale `tv` (293). Sessions rows not revoked. Audit only in this company. |
| M6 | `DELETE /api/companies/{company_id}/members/{user_id}` | `remove_member` `api.py:2542` (decorator 2541) | `require_company(owner,admin)` (2543); target owner 403 (2545); self 403 (2546); admin removing admin owner-only (2547) | R/W: `memberships` (DELETE), `audit_logs` (`member.removed`, no details) | No token bump (not needed: authz reads membership live). Leaves `tasks.assigned_to`, notifications, approvals referencing the user untouched. |

### 1.2 Other code that writes `memberships` (not part of the 5-route family, listed for completeness)
| Writer | file:line | Gate | Notes |
|---|---|---|---|
| `POST /api/setup/bootstrap` | `api.py:765`, insert 775 | bootstrap token; only when no company and no user exist (771) | One-time first owner. |
| `POST /api/companies` (`create_company`) | `api.py:2537`, insert 2538 | any authenticated user, **no limit**, no permission | Caller becomes `owner` of a new company. Batch 3 ("`POST /api/companies` limits"). Needed here because the one-owner index and strict RLS must allow it. |
| Alembic 0010 | `0010_ownership_transfer_audit.py` | - | No schema; confirms ownership = `memberships.role`. |

### 1.3 Other code that bumps `users.token_version` or revokes sessions
| Site | file:line | Scope |
|---|---|---|
| `confirm_password_reset` | `api.py:893`, bump 909, revokes `auth_sessions` 914, audit to every org via `audit_user_security_event` 920 | user-global (correct: credential changed) |
| `disable_mfa` | `api.py` bump 1045, sessions 1047, audit 1051 | user-global (correct) |
| `transfer_company_ownership` | 1687-1688 | **tenant-triggered, user-global** (M4) |
| `change_member_status` | 1717 | **tenant-triggered, user-global** (M5) |
| `logout` / `revoke_auth_session` | 923 / 980 | single token/session (insert `revoked_tokens`, set `auth_sessions.revoked_at`), audit to every org of the user |

`audit_user_security_event` (`api.py:346`) reads `memberships` by `user_id` only (no company) and writes one `audit_logs` row into every org of the user - this is the only existing "fan-out to all orgs" primitive and it is relevant to section 5.

### 1.4 How authentication consumes these tables (answers "login path / current_user")
* `POST /api/auth/login` (`api.py:788`): reads `users` by e-mail, `is_active`, MFA; writes `revoked_tokens` purge (818), `auth_sessions` insert (822). **It never reads `memberships`.** The JWT carries `sub`, `jti`, `sid`, `tv` (`security.py:15-19`).
* `current_user` (`api.py:267-296`): `revoked_tokens` -> `auth_sessions` -> `users` (`is_active`, `token_version`). **It does not read `memberships`** and runs before any org is known.
* Org is resolved per request afterwards: `get_membership` (`api.py:297`) or `resolve_tenant` (`enterprise_core.py:78`), keyed by (path `company_id`, `user.id`).
* User-scoped (not company-scoped) membership readers: `GET /api/me` (`api.py:943`, all orgs of the caller) and `audit_user_security_event` (`api.py:348`).
* Overdue-notification sweep (`api.py:53-98`): reads `tasks`, `memberships` (by `task.company_id`, line 68) and `notifications` with an **unset** org (own `SessionLocal()`); started by `start_lightweight_scheduler` only when `settings.environment != "production"` (`api.py:112`).

---------------------------------------------------------------------------------------------------

## 2. Threat analysis per route

Legend: E = escalation, X = cross-tenant, U = enumeration, R = race, A = audit gap.

### M1 add_member (`api.py:1632-1643`)
* **X1 shared-identity takeover (high).** Identity is global (`users.email` unique, `models.py:12`). Admin of A can create `victim@x` with a known password (1641); when any other tenant later adds that e-mail it is attached as the existing user (1637-1640) and A's admin can log in as that user inside the other tenant. There is no e-mail verification, no forced reset, no "created by tenant" marker, and `password_hash` of an *existing* user is not touched but the *creator* knew it. Also usable for account pre-hijack: any real person's e-mail can be registered with an attacker-known password (no self-service sign-up exists, but password-reset links would let the real person recover).
* **X2 forced membership (high).** An existing user (e.g. the owner of company B) can be attached to A as any non-owner role with no consent. Effects: (a) A's managers/admins now see that person's e-mail, name and **global** `is_active` via `list_members`; (b) A's owner gets the power of M5 over that person (risk 1); (c) the person sees a phantom company in `/api/me` (943).
* **E1 admin -> admin**: correctly blocked (1636): only owner may grant `admin`. Owner can never be granted (`MemberIn.role` literal excludes `owner`, `api.py:203-207`). Admin can create `manager` (finance.read, crm.delete, etc.) - same as legacy `members.manage`, accepted.
* **U1 enumeration.** 409 vs 200 reveals membership only to the company's own admin, who can already list members - not a leak. Real side channels: (i) `hash_password` is executed only when the e-mail is new (1641) -> response-time difference reveals "e-mail exists in some tenant"; (ii) the 200 body echoes `user_id` (a global sequential id) which feeds the oracles in M4/M5; (iii) the response message says "hand over the credentials" although for an existing user no credential was set (misleading, can lead admins to believe a password was set).
* **R1.** Check-then-insert (1638-1642) with `uq_membership` (`models.py:44`) and `users.email` unique: concurrent calls -> `IntegrityError` -> 500, not 409. Two admins adding the same new e-mail at once: one gets a 500.
* **A1.** `member.added` has no `created_user` flag, no actor role, no hash chain.

### M2 list_members (`api.py:1645`)
* Manager can read all member e-mails and the **global** `is_active` (reveals "this person is disabled somewhere else"). Accepted under `members.read`; recommended: expose per-org status only (BC-2).
* Single-layer isolation (app filter `Membership.company_id == company_id`, 1647); no RLS on `memberships`/`users`. A forgotten filter would dump other tenants' members.

### M3 change_role (`api.py:1650-1659`)
* E: guarded: self-change 403, owner target 403, admin-involving actions owner-only. Escalation paths checked: admin cannot make an admin, cannot demote an admin, cannot touch the owner; admin can promote viewer -> manager (legit `members.manage`). Manager/operator/viewer have no access. **No escalation found in the sequential path.**
* **R2 lost update vs. transfer (high).** `m.role` is read (1653) and overwritten (1659) with no lock/re-check. If a transfer to the same target commits in between, the new owner is silently overwritten with e.g. `manager` -> company with zero owners (previous owner is already `admin`; nobody can call transfer; nobody holds `members.manage_admin`/`company.manage`). Same for admin A vs admin B racing on one target (last writer wins; harmless), and for owner promoting a user to admin while another admin demotes it.
* A: no previous role in the audit row; no chain event.
* Role change does not touch sessions; correct, since role is read live.

### M4 transfer ownership (`api.py:1663-1696`)
* E: only the owner may call; confirmation by company name (1669, a typo guard, **not** an authentication step: a stolen bearer token of the owner transfers the company; no password/MFA re-confirmation) - recommend step-up (decision Q9). Target need not have MFA.
* **R3 double ownership (high).** `current_membership` is loaded by `require_company` (1664) *before* `Company ... FOR UPDATE` (1667). A second concurrent transfer by the same owner waits for the lock, then continues with the **stale `current_membership.role == "owner"`** (check at 1683 is on the cached object; SQLAlchemy does not refresh already-loaded rows on a later query unless `populate_existing`). Result with targets B and C: B=owner, C=owner, previous owner=admin. Owners are immune to M3/M5/M6 (1655/1713/2545), so no route can ever demote either; only a further transfer between them can. DB has no constraint (`memberships` has only `uq_membership(user_id,company_id)`).
* R4 transfer vs M3/M5/M6 on the target: see R2/R5/R6; transfer locks the target user and membership (1674,1677) but the others never take those locks, so they do not serialize against it.
* **R-lock-order.** transfer locks company -> user -> membership. If M5/M3 are given locks they must use the same order (company, then user rows ascending, then memberships) to avoid deadlocks; `append_audit_event` also locks the company row (`enterprise_core.py:204`, FOR NO KEY UPDATE) - already compatible when company is locked first.
* **U2 oracle (1675-1680):** 404 "missing or inactive" vs 400 "must be a member" lets the owner probe arbitrary global user ids for existence + active state.
* **X3 global logout:** both users lose every session in every tenant (1687-1688). Not needed for authz (role is live); it is an intentional hard re-auth but side effect is cross-tenant and the `auth_sessions` rows stay "active" in the session list (inconsistent with 912/1047).
* A: only `audit_logs`; the new owner's other orgs and the old owner's other orgs are not told that their user was logged out everywhere.
* Edge: target may be a user globally disabled between the read (1675) and commit (M5 does not lock) - minor.

### M5 change_member_status (`api.py:1700-1722`)
* **X4 global account disable/enable by any owner (critical).** Condition for abuse: target is a non-owner member of the caller's company. Via M1 (X2) that is attainable for any known e-mail. Effects: user cannot log in anywhere (login rejects inactive, 810), existing tokens die (293), user is a ghost in other tenants; can be undone/forced by A's owner at will. It also lets A's owner **reactivate** an account another tenant's owner disabled (e.g. leaver, compromised account) - security control bypass.
* **R5 owner disabled by race (high).** `target`/`membership` read without locks (1706-1709); if a transfer promotes the target to owner in between, the owner is disabled globally (1715) -> company has an inactive sole owner and transfer is impossible (target must be active; actor must be an active owner).
* **U3 oracle:** 404 "user not found" (1707) vs 404 "not a member" (1712).
* Ownerless-by-design check: owner of *another* company can be disabled; there is no check that target is the owner **elsewhere** (1713 checks only this company).
* No-op change (same value) returns 200 without audit (1714): acceptable but not recorded.
* A: details record `token_version` value only; no previous value; no row in any other tenant.

### M6 remove_member (`api.py:2542-2548`)
* E: owner and self protected; admin->admin blocked. No escalation found. Note the order: owner check (2545) before self check (2546) - harmless.
* **R6 vs transfer**: deleting the membership of a user concurrently promoted to owner -> zero owners (same mechanism as R2); delete of an already deleted row -> 404 on retry, fine.
* Orphans: `tasks.assigned_to`, `notifications.user_id`, approvals created by the user are not cleaned/reassigned (functional gap, out of scope but should be listed in tests: removed user's tasks remain visible but unassigned-to-nobody).
* Side effect on other logic: `review_task` allows self-approval only when `member_count == 1` (`api.py:1263`); removal of all other members makes an owner the "only member" - consistent with legacy, noted.
* A: `member.removed` without role/target e-mail.

### Cross-cutting
* **Last-owner invariants in code today:** owner cannot be role-changed (1655), disabled (1713) or removed (2545); `MemberIn/RolePatch` cannot set `owner`; `create_company`/`bootstrap` create exactly one owner; transfer sets exactly one new owner. So the invariant "exactly one owner" holds **sequentially** but (a) not under races (R2, R3, R5, R6) and (b) not in the DB. (c) A sole owner that is globally disabled via X4 (they are owner of A but a plain member of B) leaves A ownerless-in-effect with no recovery path.
* Self-protection: self role change 403, self disable 403, self removal 403 -> members cannot leave a company (no leave route; product decision Q10).
* No invitation flow exists (no tokens, no e-mail, no accept step) - there is nothing to migrate, and the absence is itself the X1/X2 root cause.

---------------------------------------------------------------------------------------------------

## 3. Proposed permission model

### 3.1 Mechanism (unchanged pattern from increments 7-9)
`_company_permission = build_company_permission(...)` already exists (`api.py:~250`); add
`members_read`, `members_manage`, `members_suspend`, `ownership_transfer` dependencies. Handlers take `ctx: TenantContext` (`user, db = ctx.user, ctx.db`); membership -> 404 `الشركة غير موجودة`, denial -> 403 `ليست لديك الصلاحية المطلوبة`, `authz.allow/deny` chained event on every denial and every non-GET, RLS org context via `set_rls_org`. For the *conditional* admin checks use a new `ctx.require_audited(permission, detail)` helper (small addition to `app/enterprise_core.py`): `TenantContext.require` (enterprise_core.py:43) raises `ProblemError` without writing a deny event; the conditional checks must still produce a chained `authz.deny` and keep the legacy Arabic detail.

### 3.2 Route -> permission
| Route | Permission(s) | Existing? | Same set as legacy? |
|---|---|---|---|
| M2 GET members | `members.read` | yes (owner, admin, manager) | yes |
| M1 POST members | `members.manage`; and `members.manage_admin` when `role == admin` | both exist (`iam.py:9-10`; `manage_admin` owner only, currently unused) | yes (admin gate moves from `actor.role != owner` to a permission; identical outcome) |
| M3 PATCH role | `members.manage`; `members.manage_admin` if target current role == admin OR new role == admin; deny if target is owner or self | exist | yes |
| M6 DELETE member | `members.manage`; `members.manage_admin` if target role == admin; deny owner/self | exist | yes |
| M5 PATCH status | **`members.suspend`** (NEW, owner only) | new | yes (legacy gate owner-only). Dedicated permission rather than `company.manage`/`members.manage_admin` so that a later grant of those to other roles cannot widen status control. |
| M4 POST ownership/transfer | **`company.transfer_ownership`** (NEW, owner only) | new | yes (legacy owner-only). Not `company.manage` for the same reason. |

New permissions appear in `/api/companies/{id}/iam/permissions` (as in 8/9) and must be mirrored in `frontend/app/enterprise/_lib/permissions.ts` (frontend is not edited by backend increments; flag to the user).

### 3.3 Role matrix (target state; every cell equals legacy unless marked)
| Route | owner | admin | manager | operator | viewer |
|---|---|---|---|---|---|
| GET members | allow | allow | allow | 403 | 403 |
| POST members (role != admin) | allow | allow | 403 | 403 | 403 |
| POST members (role = admin) | allow | 403 | 403 | 403 | 403 |
| PATCH role (target non-admin, new role non-admin) | allow | allow | 403 | 403 | 403 |
| PATCH role (target admin or new role admin) | allow | 403 | 403 | 403 | 403 |
| PATCH role (target owner / self) | 403 | 403 | 403 | 403 | 403 |
| DELETE member (non-admin target) | allow | allow | 403 | 403 | 403 |
| DELETE member (admin target) | allow | 403 | 403 | 403 | 403 |
| DELETE member (owner target / self) | 403 | 403 | 403 | 403 | 403 |
| PATCH status | allow (non-owner, non-self target) | 403 | 403 | 403 | 403 |
| POST ownership/transfer | allow | 403 | 403 | 403 | 403 |
Non-members: 404 on all.

### 3.4 Every unsafe legacy behaviour and proposed tightening (**all are BEHAVIOURAL CHANGES requiring approval**)
* **[BC-1] add_member consent / shared-identity fix (X1, X2, U1).** Proposed (recommended option A): `POST .../members` with an *existing* e-mail does **not** attach silently; it creates a *pending invitation* (new table `membership_invitations`, token hash, expiry, role, inviter) that the user must accept (`POST /api/invitations/{token}/accept`, authenticated as that user). For an *unknown* e-mail an invitation also is created (user is created at acceptance with a password chosen by the user; the admin no longer sets or knows any password). Response identical (202 + invitation id) whether or not the e-mail exists; constant-time path (dummy hash or no hash at all, since no password is hashed at invite time). `MemberIn.password` / `full_name` become optional/ignored (kept in the schema for compatibility, deprecated). Minimum alternative (option B, smaller): keep the route, but (i) for existing users never attach unless the user has previously accepted (not possible without a flow) -> instead return the same success body and do nothing + send a notification; this is worse UX. Option C (smallest, partial): keep current flow but mark admin-created users `must_reset_password=True` (new column; login rejects until reset) - fixes X1 only, not X2. See Q1.
* **[BC-2] Status becomes per-organization (X4, R5).** New `memberships.status` (`active|suspended`, default `active`, migration + backfill `active`). `PATCH .../status` toggles the **membership**; `resolve_tenant`/`get_membership` treat a suspended membership as 403 `ليست لديك الصلاحية المطلوبة` (or 404; Q3) for that org only; the user's other organizations, sessions and `users.is_active` are untouched, **no token-version bump and no cross-tenant effect**. Response keeps `{user_id, is_active, message}` (`is_active` = membership active). `list_members` returns the per-org `is_active`. The global `users.is_active` is then changed only by a future platform-level operator/route (not tenant owners). Interim alternative (smaller, option B): keep the global flag but refuse (409) when the target has any other membership, i.e. an owner may only globally disable users that belong exclusively to their company. See Q2.
* **[BC-3] Unified 404 for target lookup (U2, U3).** Look up the membership first (company-scoped) and return the same 404/Arabic text for "no such user", "inactive user" and "not a member" in M4 and M5. Transfer to an inactive *member* keeps a distinct message only if the target is visible in this org (member), i.e. 404 `المستخدم المستهدف غير موجود أو غير نشط` for non-members, and the existing 400 text is dropped for non-members (changes status 400 -> 404 for "not a member").
* **[BC-4] One owner enforced in the DB (R3).** Partial unique index `uq_memberships_one_owner ON memberships(company_id) WHERE role='owner'` (PostgreSQL and SQLite both support partial indexes) after a pre-flight that fails the migration loudly if any company has != 1 owner (report list; no auto-fix). Handlers translate `IntegrityError` to 409. Also fix the stale-read in transfer (take company lock first, then re-read the actor/target memberships with `populate_existing`, then check role).
* **[BC-5] Row locks + re-check in M3/M5/M6 (R2, R5, R6).** Lock order: company (FOR NO KEY UPDATE/UPDATE) -> membership target `FOR UPDATE`; re-check `role != owner` after the lock. Externally visible only in races (403 instead of lost update).
* **[BC-6] M1 race handling (R1).** `IntegrityError` -> 409 (savepoint around the insert). Not a security tightening; response changes 500 -> 409.
* **[BC-7] Ownership transfer step-up (optional).** Require re-entry of the owner's password (and TOTP if `mfa_enabled`) in the body (`OwnershipTransferIn` gains optional `current_password`, mandatory in production). Also require the target to have `mfa_enabled` if the company enforces it (future). See Q9.
* **[BC-8] Token/session handling on transfer.** Keep the token-version bump for the two parties (hard re-auth after a sensitive change) but (a) also mark their `auth_sessions` revoked (consistency with 912/1047) and (b) write the event to every org of both users. Alternative: drop the bump (authz is live) - Q5. 
* **[BC-9] Audit.** Member events additionally appended to the hash-chained `enterprise_audit_events` (actions `member.added|member.invited|member.role_changed|member.removed|member.suspended|member.reactivated|company.ownership_transferred`, details = target id, role from/to, `created_user`, actor role) in addition to legacy `audit_logs` rows (kept, enriched with previous role). One extra chain append per request (same cost class as increments 7-9).
* **[BC-10] `list_members` exposes per-org status, not the global flag**, and (decision Q6) not the e-mail to `manager` (today allowed; stays unless the user wants it removed).
* Pre-auth ordering difference, as in 7-9: membership/permission failures are raised before body validation (422 -> 404/403 for non-members).

Not changed: owner protections (no demote/remove/disable of owner), self-protection, "only owner grants/touches admin", paths, success shapes, Arabic strings.

---------------------------------------------------------------------------------------------------

## 4. RLS plan for `memberships` (and the other identity tables)

### 4.1 Current policy semantics (0024/0034)
`tenant_isolation` USING/WITH CHECK `(NULLIF(current_setting('app.current_org_id', true),'') IS NULL OR company_id = ...::integer)`, ENABLE + FORCE. **Org unset = unrestricted**; org set = only that org. `set_rls_org` (`enterprise_core.py:60`) is transaction-local and re-applied by the `after_begin` listener (`enterprise_core.py:70`). Startup check `RLS_PROTECTED_TABLES` (`enterprise_core.py:731`).

### 4.2 Every reader/writer of `memberships` (repo-wide grep: `app/`, `worker*.py`, `distributed_worker.py`, `scripts/`, `ha/`, `observability/`, `metrics.py`, `backup_*.py`, `integrity_jobs.py`, `outbox_relay.py`, alembic)
Only `app/api.py`, `app/enterprise_core.py`, `app/tasks_api.py` reference the model; `worker.py`, `distributed_worker.py`, `software_worker.py`, `metrics.py`, `integrity_jobs.py`, `outbox_relay.py`, `scripts/`, `observability/` do not touch it. `ha/dr-drill` and backups only count/copy tables generically (evidence snapshots list `memberships`) with an unset org.

| Reader/writer | file:line | Org known before the read? | Behaviour under current policy (unset = unrestricted) | Under a FUTURE strict policy (unset = no rows) |
|---|---|---|---|---|
| `get_membership` / `require_company` | api.py:297-306 | Path `company_id` yes, but `set_rls_org` is not called yet in legacy routes | unaffected | breaks unless `set_rls_org(company_id)` is called **before** the lookup. Safe to do: the policy only narrows, the query already filters by (company, user), so no cross-tenant disclosure. |
| `resolve_tenant` | enterprise_core.py:78 (then `set_rls_org` at 81) | yes (path/`organization_id`) | unaffected | same: reorder to set org first |
| tasks/CRM/etc. assignee checks | api.py:1219, 1223, 1242, 1263, 1803; tasks_api.py:64 | yes (already set by tenant dep) | org set, own-company rows: unaffected | unaffected |
| **M1-M6 handlers** | 1632-1722, 2542 | yes after `members_*` dep | org = company: own rows only; cross-org lookups for the *same user* (needed for section 5) return nothing | cross-org part needs system context |
| `GET /api/me` | api.py:943 (JOIN `companies`) | **no: user-scoped, all orgs** | unaffected (org unset) | returns empty -> must use a user-scoped policy branch or system context |
| `audit_user_security_event` | api.py:348 (used by reset, logout, revoke, MFA) | **no: user-scoped, all orgs** | unaffected | returns empty -> audit rows silently not written (silent audit loss!) |
| Overdue sweep | api.py:68 (own `SessionLocal`, unset org; non-production only, api.py:112) | **no, cross-tenant by design** | unaffected | returns no recipients -> notifications to owners/admins silently stop; needs `app.rls_system` |
| `bootstrap` insert | api.py:775 | org does not exist yet | unaffected | INSERT rejected by WITH CHECK unless org set to the new company id (`set_rls_org(company.id)` after flush) or system ctx |
| `create_company` insert | api.py:2538 | same | unaffected | same |
| FK cascades (`users`/`companies` delete) | DB | - | bypass RLS | bypass RLS |
| DR drill / backups / migrations | `ha/dr-drill`, `backup_database.py` | unset | unaffected | break without system ctx |
| Login, `current_user` | api.py:788, 267 | - | do not read `memberships` | unaffected |

### 4.3 Other identity tables
* `users`: **cannot** get tenant RLS - no tenant column (global identity, `email` unique), read by login/`current_user`/reset before any org exists, and joined by every member listing. Mitigation by design instead of policy: never expose `users` by raw id lookup outside a membership join (BC-3), and member listings always JOIN through `memberships`. A longer-term option is a per-tenant `member_profiles` projection; out of scope.
* `auth_sessions`, `revoked_tokens`: keyed by `user_id`, read by `current_user` before the org is known (api.py:277-289) and purged at login (818). A **user-scoped** policy (`user_id = app.current_user_id`) is conceptually possible but requires setting the user from the verified JWT before the first read and a system context for the login purge/worker; low benefit now. Recommendation: no RLS in this increment; document as "user-scoped, not tenant data".
* `notifications`: has `company_id`; can use the 0033/0034 policy as is (readers: notification routes 84/85 = batch 2, sweep = unset org, `create_task`/automation inserts under org-set). Not included here (batch 2).
* `audit_logs`: batch 2.

### 4.4 Recommended safe option
1. **Increment 10b: `memberships` gets the same 0024-style policy (unset = unrestricted), ENABLE + FORCE**, added to `RLS_PROTECTED_TABLES`. Verified safe above: every reader that runs with an org set reads only that org; every reader that needs other orgs runs with an unset org and keeps working. What it buys: the 6 member handlers (and every migrated tenant route that reads `memberships`) are DB-enforced to their own org when called through the engine.
   *Caveat to test:* the handlers must not need other orgs' membership rows while the org is set (section 5 handles this with a separate unscoped step); `after_begin` re-applies the org after `commit()` inside the same request, so post-commit reads stay scoped.
2. **Do NOT switch to a strict policy in this increment.** Prerequisite work (V6-07 staged plan, increment-9 "Remaining batches" item 5): `app.rls_system`/`app.current_user_id` contexts, reorder of `resolve_tenant`, explicit contexts for the sweep, `/api/me`, `audit_user_security_event`, bootstrap/create_company, DR drill, backup, migrations. Under strict, without them: `/api/me` empty, user-security audit rows lost silently, owner/admin overdue notifications stop, bootstrap/create_company 500.
3. Optional strengthening that works under the loose policy: a second **permissive** policy `memberships_self` (`user_id = NULLIF(current_setting('app.current_user_id',true),'')::int`) so that user-scoped readers can be moved to an explicit context ahead of the strict switch.

---------------------------------------------------------------------------------------------------

## 5. Global-effect operations

* **Principle:** a tenant must only be able to change tenant-scoped state. Only the *identity* (credential change, MFA reset, platform disable) is global, and those flows (reset, MFA disable) already fan out audit via `audit_user_security_event`.
* **Status (M5):** per-org `memberships.status` (BC-2). Authorisation reads the membership live, so **no token-version bump, no session revocation, no cross-org write**. If the owner wants the user out *now* in that org, suspension is effective on the next request. `current_user` keeps rejecting globally inactive users (unchanged) for platform-level disable.
  If BC-2 is rejected (option B): the global flag is only changeable when every membership of the target is in the caller's company (cross-org check performed in a system/unscoped step, section 5.3), also revoke the target's `auth_sessions` rows, and record the event in every affected org (here: only this one, by construction).
* **Ownership transfer (M4):** token bump is **not required for security** (role live). Keep as hard re-auth only if the user wants (Q5). If kept: it is user-global by nature; (a) bump both, (b) mark sessions revoked, (c) append a `auth.sessions.invalidated` event (details: reason `ownership_transfer`, company id) to the chain of **every** org of both users, not only this company.
* **5.3 Cross-org reads/writes need an unscoped step.** With org-scoped RLS on `memberships` (4.4.1) and on `enterprise_audit_events` (0024), a handler scoped to org A cannot read the target's memberships in org B nor append to B's chain (WITH CHECK rejects it). Design: `app/members_service.py` (new) with `affected_orgs(user_id)` executed on a separate `SessionLocal()` with **no org set** (system step; documented limit of the loose policy, replaced by `app.rls_system` later), and `append_member_event_all_orgs(db, org_ids, ...)`: for `org in sorted(org_ids)`: `set_rls_org(db, org)`; `append_audit_event(...)` (locks that company row, ascending order to avoid deadlock; the chain head lock in `enterprise_core.py:204`), finally restore the request org. Single transaction, so partial writes roll back together.
* **Audit fan-out:** event for the acting org carries full details (actor, target, role from/to, status from/to, `created_user`, whether global effects occurred); events for other affected orgs carry only `{user_id, action, reason, origin_org_id}` (no PII, no actor identity of another tenant, to avoid cross-tenant disclosure).

---------------------------------------------------------------------------------------------------

## 6. Test plan (style of increments 8/9: `tests/test_legacy_members_rls_increment10.py`, fixtures `sw`/`sw_role` as in `test_legacy_finance_crm_rls_increment9.py`)

Global rule on quantities: no quantity fields are involved; the equivalent coverage is member counts 1, 2, >2 and mixed roles for owner counting / `review_task` self-approval (`api.py:1263`).

a. **Authorised flows / shapes:** each of the 6 routes with legacy status codes, bodies, Arabic details (add new user, add existing user -> new behaviour per BC-1, list, role change, remove, status toggle idempotent, transfer happy path); `list_members` shape; legacy `audit_logs` rows still written (+ previous role).
b. **Role matrix:** 6 routes x 5 roles (and the conditional variants in 3.3: admin vs admin target, admin granting admin, owner target, self) - 403 exactly where legacy denied, never 403 where it allowed; every denial chained as `authz.deny` (count == denied calls); nothing mutated by denied calls (snapshot of members/roles/users flags/token versions identical). IAM test: `members.suspend` and `company.transfer_ownership` owner-only, `members.manage_admin` owner-only, appear in `/iam/permissions`.
c. **Escalation tests:** admin promotes viewer -> admin (403), admin demotes admin (403), admin removes admin (403), admin acts on owner (403), manager/operator/viewer on all routes (403), owner role cannot be set via M1/M3 (422).
d. **Last-owner / one-owner invariants:** after every operation sequence the company has exactly one owner and that owner is active; cannot demote/remove/suspend the owner; transfer to self/non-member/inactive; transfer back and forth; with DB index (BC-4): direct SQL insert of a second owner is rejected (IntegrityError); migration pre-flight fails loudly on a seeded company with 0 or 2 owners. Member count 1, 2, >2 (sole-owner self-approval rule still works).
e. **Cross-tenant:** non-member -> 404 on all 6 routes with legacy body, no `authz` event in the probed org; B's `user_id` used in A's routes -> uniform 404 (BC-3 oracle test: identical status/body for nonexistent id, inactive id, other-tenant id); membership suspended in A leaves B access, sessions and tokens of the same user untouched (BC-2); status change in A never changes `users.is_active`/`token_version` (BC-2); events for global effects appear in every affected org's chain and verify (`verify_chain`) with no PII of other tenants.
f. **Identity tests (BC-1):** add of an existing e-mail does not disclose existence (identical response and no password-hash timing branch: assert `hash_password` not called on the invite path); admin who created an identity cannot log in as it after another tenant attaches it; invitation expiry/replay/accept-by-wrong-user.
g. **Concurrency (PostgreSQL, threads/two connections with `pg_advisory`-free real locks):** (i) two simultaneous transfers by the same owner to B and C -> exactly one succeeds, the other 409/403, exactly one owner (this fails on legacy code; use as regression proof); (ii) transfer vs role change / remove / suspend on the same target -> final state has one active owner, no lost update; (iii) two admins adding the same new e-mail -> one 2xx, one 409 (no 500); (iv) two owners (seeded via SQL before the index exists in a test of the pre-flight) demoting each other via transfer -> exactly one owner afterwards; (v) lock-order: concurrent transfers in opposite directions between two companies' users and M5 on the same users -> no deadlock (timeouts asserted).
h. **PostgreSQL NOSUPERUSER NOBYPASSRLS role (as increment 9 (d)):** startup check passes incl. `memberships`; full seeded flows for two tenants; with the app filter "forgotten", a session scoped to A sees 0 rows of B in `memberships`, cross-tenant UPDATE/DELETE affect 0 rows, cross-tenant INSERT rejected; unscoped session unrestricted (documented limit); `/api/me`, `audit_user_security_event` (reset/logout/MFA), the overdue sweep, bootstrap and `create_company` still work under the role (explicit regression for 4.2); migration policies present/forced, same predicate as 0024; downgrade round trip; the partial unique index present.
i. **Existing tests to re-run (targeted, SQLite): `tests/test_authz_integration.py` (members, status, token invalidation: lines 77-169, 292), `tests/test_iam_policy.py`, `tests/test_review_4_6_backend.py` (ownership transfer), `tests/test_enterprise_core.py`, `tests/test_migration_chain.py` (PostgreSQL).** Update the ones that assert old behaviour changed by an approved BC (status global flag, existing-user add).

---------------------------------------------------------------------------------------------------

## 7. Open questions for the user (decisions only you can make)

1. **add_member / identity (BC-1):** adopt invitations with user-chosen passwords (option A, new table + accept route), the "must reset password" stopgap (C), or keep as is? Should an existing user ever be attached without their acceptance?
2. **Status scope (BC-2):** per-organization suspension (recommended, needs `memberships.status` migration) or keep the global flag with a "only if the user belongs to no other company" guard (B)? Who may change the *global* flag afterwards (nobody in-app, a future platform operator)?
3. Suspended member response: 403 or 404 for that org? Should a suspended member still see the company in `/api/me`?
4. **One owner (BC-4):** is "exactly one owner per company" the intended product rule (the code assumes it) so a partial unique index is allowed, and the migration may refuse to run if a company has != 1 owner (report-only, no auto-fix)? Or should co-owners be supported (then demotion rules need redesign)?
5. **Token bump on transfer (BC-8):** keep the hard logout of both users in all companies (and revoke their session rows), or drop it because authorisation is live? 
6. `members.read` for `manager`: keep e-mail + full_name visible to managers, or reduce to name/role (BC-10)?
7. Audit: confirm dual-write (legacy `audit_logs` + chained `enterprise_audit_events` events, plus metadata-only events in the other affected orgs' chains).
8. RLS: confirm `memberships` joins the loose policy now and the strict switch is a later, separate increment (needs the `app.rls_system` contexts for the sweep, `/api/me`, user-security audit, bootstrap/create_company, DR drill/backup).
9. Ownership transfer: require password (and TOTP) re-entry (BC-7) in production? Require MFA on the new owner?
10. Should there be a "leave company" route (self-removal is forbidden today, 2546) and an "owner deletes/ closes company" path? (Not in scope; affects last-owner invariants.)
11. Frontend/permissions mirror (`frontend/app/enterprise/_lib/permissions.ts`) for the two new permissions - do you want backend-only, or frontend edits in the same increment?
12. Out of scope finding: fix `last_seen_at` -> `last_authenticated_at` in `GET /api/auth/sessions` (`api.py:973`) - **resolved: fixed in commit c49a11b.**

---------------------------------------------------------------------------------------------------

## 8. Effort estimate and proposed split

| Increment | Content | Effort (focused work, incl. tests + doc) |
|---|---|---|
| **10a - mechanical migration + audit** | 5 permission dependencies (+`members.suspend`, `company.transfer_ownership`), `ctx.require_audited`, handlers on `TenantContext` with **legacy behaviour kept** (no BC except the standard 7-9 ones), chained member events, role-matrix/cross-tenant tests | 1.5-2 days |
| **10b - memberships RLS (loose)** | migration `0035` (policy + FORCE), `RLS_PROTECTED_TABLES`, PG NOBYPASSRLS tests incl. regression of `/api/me`, security-audit fan-out, sweep, bootstrap/create_company | 1 day |
| **10c - race/ownership hardening** (BC-3, BC-4, BC-5, BC-6, BC-8) | locks + re-check, partial unique index with pre-flight, `IntegrityError` -> 409, unified 404, session revocation consistency, concurrency tests on PostgreSQL | 1.5-2 days |
| **10d - global-effect redesign** (BC-2, 5.3) | `memberships.status` migration, `resolve_tenant` suspended handling, cross-org audit helper, tests | 1.5 days |
| **10e - identity/invitation flow** (BC-1, optional BC-7) | `membership_invitations` table + accept route + tests, timing/enumeration tests, frontend impact | 2-3 days (highest uncertainty; depends on Q1/Q9, needs UI) |
Total about 8-10 working days; 10a and 10b can ship first without any behaviour change visible to API users beyond the usual chain events, and they remove the single-layer isolation weakness; 10c fixes real races at low risk; 10d/10e need approval of the BCs and are the only parts that change API behaviour materially.
Recommended order: 10a -> 10b -> 10c -> 10d -> 10e. Strict RLS (unset = no rows) stays in the later V6-07 plan.
