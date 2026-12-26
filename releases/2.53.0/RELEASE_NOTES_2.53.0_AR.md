# Release 2.53.0 — AURORA 1.3.0

- Add encrypted TOTP MFA enrollment, activation, login verification and password-protected disable.
- Add persistent authentication session registry and per-session revocation.
- Add tenant-aware RBAC/ABAC policy primitives with deny-by-default behavior and effective-permission endpoint.
- Record MFA and session security events in tenant audit logs.
- Add Alembic migration `0021_iam_sessions_mfa`.
- Preserve legacy OAuth2 password form and pre-existing JWT compatibility during token lifetime.

See `AURORA_PHASE_13_IAM_AR.md` for setup instructions and scope limitations.
