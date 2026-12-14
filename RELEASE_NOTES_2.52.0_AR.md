# Release 2.52.0 — AURORA 1.2.0

- Add baseline HTTP security headers and production-only HSTS.
- Enforce an explicit Trusted Hosts allowlist in production.
- Tighten production validation for CORS, JWT algorithms, secret separation and public HTTPS URL.
- Require explicit production CORS origins and API hostnames in HA Compose.
- Add CI workflows for Python/npm dependency audits and secret scanning.
- Add unit tests for security headers and production configuration guards.

See `AURORA_PHASE_12_SECURITY_HARDENING_AR.md` for operator requirements and limitations.
