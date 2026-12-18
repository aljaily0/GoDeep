# OIDC single sign-on (generic)

Works with any OpenID Connect provider through configuration only: authorization code flow, PKCE (S256, always), discovery,
JWKS. Disabled unless `OIDC_ISSUER`, `OIDC_CLIENT_ID` and `OIDC_REDIRECT_URI` are all set.

## Endpoints

| Route | Purpose |
|---|---|
| `GET /api/auth/oidc/config` | `{enabled, display_name}` (no secrets). The sign-in page shows the SSO button only when `enabled` is true. |
| `GET /api/auth/oidc/login` | 302 to the provider (`state`, `nonce`, `code_challenge`). |
| `GET /api/auth/oidc/callback` | The provider's redirect URI. Validates everything, then 302 to `PUBLIC_BASE_URL/auth/sso#code=<one-time code>`. |
| `POST /api/auth/oidc/exchange` | `{code}` -> same response as `POST /api/auth/login` (`access_token`, ...). Creates the session. |

Register `OIDC_REDIRECT_URI` (the **backend** URL of the callback) at the provider. The frontend route `/auth/sso` finishes
the login and writes the same `sessionStorage` keys as the password login.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `OIDC_ISSUER` | empty | Issuer URL, exactly as the provider's discovery document states it. |
| `OIDC_CLIENT_ID` | empty | Client id. |
| `OIDC_CLIENT_SECRET` | empty | Confidential client secret (`client_secret_basic`, or `client_secret_post` if only that is advertised). Empty = public client (PKCE only). |
| `OIDC_REDIRECT_URI` | empty | Backend callback, e.g. `https://api.example.com/api/auth/oidc/callback`. |
| `OIDC_SCOPES` | `openid email profile` | |
| `OIDC_ALLOWED_EMAIL_DOMAINS` | empty | Comma-separated allow-list; empty = any verified e-mail of an existing user. |
| `OIDC_AUTO_PROVISION` | `false` | Create a user for an unknown verified e-mail. Never creates a company membership. |
| `OIDC_CLOCK_SKEW_SECONDS` | `60` | Leeway for `exp`/`iat`/`nbf` (0..300). |
| `OIDC_HTTP_TIMEOUT_SECONDS` | `5` | Discovery / JWKS / token endpoint timeout (0..30). |
| `OIDC_CACHE_TTL_SECONDS` | `3600` | Discovery + JWKS cache, clamped to 60..86400. Unknown `kid` forces one refresh (at most every 30 s). |
| `OIDC_DISPLAY_NAME` | empty | Optional label on the button. |

Startup validation (`validate_production_settings`) fails closed: partial configuration, non-http(s) URLs, and in production a
non-HTTPS issuer or redirect URI. Discovery endpoints (`authorization_endpoint`, `token_endpoint`, `jwks_uri`) must also be
HTTPS in production.

### Provider examples (no secrets)

| Provider | `OIDC_ISSUER` | Notes |
|---|---|---|
| Microsoft Entra ID | `https://login.microsoftonline.com/<tenant-id>/v2.0` | Use the v2.0 endpoint. Entra does not emit `email_verified` by default, so logins are refused (fail closed) until you add a claim mapping that supplies `email_verified=true` for your trusted tenant; this has not been tried against a real tenant. |
| Google | `https://accounts.google.com` | Sends `email` + `email_verified`. Use `OIDC_ALLOWED_EMAIL_DOMAINS` (or the `hd` restriction at Google) for workspace-only access. |
| Keycloak | `https://<host>/realms/<realm>` | Client "confidential", standard flow on, PKCE method S256. Map the `email_verified` attribute. |
| Okta | `https://<org>.okta.com` (or `/oauth2/default`) | Application type Web, PKCE required. |

## Security decisions

- **State storage: database row + browser-binding cookie.** The row (`oidc_auth_requests`) holds SHA-256 of `state`, SHA-256
  of a random binding cookie, the `nonce` and the PKCE verifier, with a 10-minute life. It is claimed with an atomic
  `UPDATE ... WHERE used_at IS NULL`, so it is single-use even across replicas and concurrent replays (a signed cookie
  cannot be made single-use). The binding cookie (`HttpOnly`, `SameSite=Lax`, `Secure` on https, path `/api/auth/oidc`)
  proves the callback comes from the browser that started the flow (blocks login CSRF with an attacker's code).
- **Token hand-off: one-time code in the URL fragment + POST exchange.** The access token never appears in a URL. The
  fragment is not sent to any server, proxy or access log and the redirect carries `Referrer-Policy: no-referrer`. The code
  is random, 60 seconds, single use (only its SHA-256 is stored, `oidc_login_codes`), and is swapped for the session by
  `POST /api/auth/oidc/exchange`. The frontend removes it from the address bar immediately.
- **ID token validation:** signature via the provider's JWKS; only asymmetric algorithms (`RS*`, `PS*`, `ES*`, `EdDSA`) that
  the provider advertises (`none` and `HS*` are never accepted, which also defeats HMAC-with-public-key confusion);
  `iss` exact; `aud` contains the client id, and with several audiences `azp` must equal it; `exp`, `iat`, `nbf` with skew;
  `nonce` equal to the stored one; `sub` required; `email` present and `email_verified` true; optional domain allow-list.
  The discovery `issuer` must equal the configured issuer exactly.
- **Account mapping.** Link to an existing **active** user by verified e-mail, case-insensitively. First SSO login stores
  `(issuer, sub)` on the user (`users.oidc_issuer`, `users.oidc_subject`, unique together); later logins require the same
  pair, so a re-assigned e-mail at the provider cannot take over the account. A `sub` already linked to another user is
  refused. Unknown e-mail: refused, unless `OIDC_AUTO_PROVISION=true`, which creates the user with a random unusable local
  password and **no membership** (SSO grants identity, not privilege; an owner must still add them to a company).
  Residual risk: the first link trusts the provider's `email_verified`; only configure providers/tenants you trust, and use
  `OIDC_ALLOWED_EMAIL_DOMAINS`.
- **MFA.** A user with local TOTP enabled is let in only when the ID token's `amr` contains `mfa`, `otp` or `hwk` (the provider
  performed MFA); otherwise the login is refused (`mfa_required`). Local TOTP cannot be asked for inside a redirect flow, and
  silently skipping it would downgrade accounts that opted into MFA.
- **Sessions** are identical to password login (`AuthSession`, same JWT, same revocation, logout and kill-switch behaviour).
  Audit: `auth.session.login` `{method: "oidc"}`, `auth.oidc.linked`, `auth.oidc.provisioned`, `auth.oidc.denied`
  `{reason}` for known users; unknown-identity failures are logged (reason code only) because no tenant stream exists.
- **Failures** return a generic 400/401 (`تعذر تسجيل الدخول عبر الدخول الموحد`); the reason is only in logs/audit. Tokens and
  codes are never logged. Callback, login and exchange are rate-limited per client IP (10 failures/minute, process-local like
  the password limiter). Note: an HTTP access log of the callback URL contains the provider's one-time authorization `code`
  query parameter (inherent to the flow, single-use and bound to PKCE); do not log query strings at the proxy if avoidable.
- Redirects from provider endpoints are never followed; every call has a timeout.

## Database

Migration `0040_oidc_sso`: `users.oidc_issuer`, `users.oidc_subject` (+ unique index `uq_users_oidc_identity`), tables
`oidc_auth_requests` and `oidc_login_codes`. `users` is global and both tables hold pre-authentication data that belongs to
no organization, so no tenant RLS policy applies (same as `password_reset_tokens`). Expired rows are purged opportunistically
on login.

## Tested vs not tested

Tested (`tests/test_oidc_sso.py`, SQLite and PostgreSQL) against a **local test issuer** (RSA key pair generated in-process,
discovery/JWKS/token endpoints on an httpx mock transport): happy path, PKCE and client authentication, disabled config,
missing/unknown/replayed/expired state, missing binding cookie, wrong nonce/iss/aud/azp, expired/not-yet-valid token, `alg=none`,
HS256 forged with the public key, wrong signing key, unknown `kid`, discovery issuer mismatch, token endpoint failure,
`email_verified` false/missing, domain allow-list, unknown user, auto-provision (no membership), `sub` mismatch and linking
conflicts, inactive user, MFA rule, one-time code replay/expiry, rate limit, no tokens/codes in logs or redirect URLs,
production validation.

**Not tested:** any real provider (Entra, Google, Keycloak, Okta), real network/TLS to a provider, key rotation timing
against a live JWKS, front-channel/back-channel logout, a browser end-to-end run of the redirect flow.
