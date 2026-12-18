"""Generic OpenID Connect relying party (authorization code flow + PKCE S256).

Works with any compliant provider (Entra ID, Google, Keycloak, Okta, ...) purely through configuration. This module is
protocol logic only (discovery, JWKS, token exchange, ID-token validation); the HTTP routes live in app/oidc_api.py.

Security properties: the issuer in the discovery document must equal the configured issuer exactly; only asymmetric
signature algorithms are accepted (never `none`, never HS*), and only those the provider advertises; `iss`, `aud` (+ `azp`
when several audiences), `exp`, `iat`, `nbf` (with a bounded skew) and `nonce` are checked; discovery/JWKS responses are
cached with a bounded TTL. Errors carry a short machine reason for the audit trail, never tokens or codes.
"""
from __future__ import annotations

import base64
import hashlib
import secrets
import threading
import time
from typing import Any, Callable
from urllib.parse import urlencode

import httpx
import jwt
from jwt import InvalidTokenError

from app.config import Settings, settings

ASYMMETRIC_ALGS = frozenset({"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"})
_JWKS_MIN_REFRESH_SECONDS = 30.0


class OidcError(Exception):
    """A failed OIDC step. `reason` is a short, secret-free code for logs and audit."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def make_http_client(timeout: float) -> httpx.Client:
    """Seam for tests (monkeypatched with a mock transport). Redirects are never followed."""
    return httpx.Client(timeout=timeout, follow_redirects=False)


def new_pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)           # 64 chars, within RFC 7636's 43..128
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class OidcProvider:
    def __init__(self, config: Settings = settings, clock: Callable[[], float] = time.monotonic):
        self.config = config
        self._clock = clock
        self._lock = threading.Lock()
        self._discovery: tuple[float, dict] | None = None
        self._jwks: tuple[float, dict] | None = None
        self._jwks_fetched_at = -1e9

    # ---- config helpers -------------------------------------------------------------------------------------
    @property
    def issuer(self) -> str:
        return self.config.oidc_issuer.strip()

    @property
    def client_id(self) -> str:
        return self.config.oidc_client_id.strip()

    @property
    def ttl(self) -> float:
        return float(min(max(int(self.config.oidc_cache_ttl_seconds), 60), 86400))

    def enabled(self) -> bool:
        return bool(self.issuer and self.client_id and self.config.oidc_redirect_uri.strip())

    def allowed_domains(self) -> set[str]:
        return {d.strip().lower().lstrip("@") for d in self.config.oidc_allowed_email_domains.split(",") if d.strip()}

    def email_domain_allowed(self, email: str) -> bool:
        domains = self.allowed_domains()
        return not domains or email.rsplit("@", 1)[-1].lower() in domains

    def reset_cache(self) -> None:
        with self._lock:
            self._discovery = None
            self._jwks = None
            self._jwks_fetched_at = -1e9

    # ---- HTTP ------------------------------------------------------------------------------------------------
    def _get_json(self, url: str, reason: str) -> dict:
        try:
            with make_http_client(float(self.config.oidc_http_timeout_seconds)) as client:
                resp = client.get(url, headers={"Accept": "application/json"})
            if resp.status_code != 200:
                raise OidcError(reason)
            data = resp.json()
        except OidcError:
            raise
        except (httpx.HTTPError, ValueError):
            raise OidcError(reason) from None
        if not isinstance(data, dict):
            raise OidcError(reason)
        return data

    def _strict(self) -> bool:
        return self.config.environment.lower() in {"production", "prod"}

    def _check_endpoint(self, url: Any) -> str:
        if not isinstance(url, str) or not url:
            raise OidcError("discovery_incomplete")
        low = url.lower()
        if not low.startswith("https://") and not (not self._strict() and low.startswith("http://")):
            raise OidcError("discovery_insecure_endpoint")
        return url

    def discovery(self) -> dict:
        now = self._clock()
        with self._lock:
            if self._discovery and now - self._discovery[0] < self.ttl:
                return self._discovery[1]
        url = self.issuer.rstrip("/") + "/.well-known/openid-configuration"
        doc = self._get_json(url, "discovery_failed")
        if doc.get("issuer") != self.issuer:                       # exact match, per OIDC Discovery 4.3
            raise OidcError("discovery_issuer_mismatch")
        for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            self._check_endpoint(doc.get(key))
        with self._lock:
            self._discovery = (now, doc)
        return doc

    def jwks(self, force: bool = False) -> dict:
        now = self._clock()
        with self._lock:
            cached = self._jwks
            if cached and now - cached[0] < self.ttl and not force:
                return cached[1]
            if force and cached and now - self._jwks_fetched_at < _JWKS_MIN_REFRESH_SECONDS:
                return cached[1]                                   # bounded refresh rate (unknown-kid flood)
        doc = self._get_json(self.discovery()["jwks_uri"], "jwks_failed")
        if not isinstance(doc.get("keys"), list):
            raise OidcError("jwks_invalid")
        with self._lock:
            self._jwks = (now, doc)
            self._jwks_fetched_at = now
        return doc

    # ---- authorization request --------------------------------------------------------------------------------
    def authorization_url(self, state: str, nonce: str, code_challenge: str) -> str:
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.config.oidc_redirect_uri.strip(),
            "scope": self.config.oidc_scopes.strip() or "openid email profile",
            "state": state,
            "nonce": nonce,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        endpoint = self.discovery()["authorization_endpoint"]
        return endpoint + ("&" if "?" in endpoint else "?") + urlencode(params)

    # ---- token exchange ---------------------------------------------------------------------------------------
    def exchange_code(self, code: str, code_verifier: str) -> str:
        """Return the raw ID token. Client authentication: client_secret_basic (default) or client_secret_post when only
        that is advertised; no secret = public client (PKCE only)."""
        doc = self.discovery()
        data = {"grant_type": "authorization_code", "code": code, "redirect_uri": self.config.oidc_redirect_uri.strip(),
                "code_verifier": code_verifier}
        auth = None
        secret = self.config.oidc_client_secret
        if secret:
            methods = doc.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
            if "client_secret_basic" in methods:
                auth = httpx.BasicAuth(_form_quote(self.client_id), _form_quote(secret))
            elif "client_secret_post" in methods:
                data.update(client_id=self.client_id, client_secret=secret)
            else:
                raise OidcError("token_auth_method_unsupported")
        else:
            data["client_id"] = self.client_id
        try:
            with make_http_client(float(self.config.oidc_http_timeout_seconds)) as client:
                resp = client.post(doc["token_endpoint"], data=data, auth=auth, headers={"Accept": "application/json"})
            if resp.status_code != 200:
                raise OidcError("token_exchange_failed")
            body = resp.json()
        except OidcError:
            raise
        except (httpx.HTTPError, ValueError):
            raise OidcError("token_exchange_failed") from None
        id_token = body.get("id_token") if isinstance(body, dict) else None
        if not isinstance(id_token, str) or not id_token:
            raise OidcError("token_exchange_no_id_token")
        return id_token

    # ---- ID token validation ----------------------------------------------------------------------------------
    def _allowed_algs(self) -> set[str]:
        advertised = self.discovery().get("id_token_signing_alg_values_supported") or ["RS256"]
        return {a for a in advertised if isinstance(a, str)} & ASYMMETRIC_ALGS

    def _find_key(self, kid: str | None, alg: str):
        def pick(doc: dict):
            keys = [k for k in doc["keys"] if isinstance(k, dict) and k.get("use", "sig") == "sig"]
            if kid is not None:
                keys = [k for k in keys if k.get("kid") == kid]
            elif len(keys) != 1:
                return None
            return keys[0] if len(keys) >= 1 else None
        jwk = pick(self.jwks())
        if jwk is None:
            jwk = pick(self.jwks(force=True))                       # key rotation
        if jwk is None:
            raise OidcError("unknown_kid")
        try:
            return jwt.PyJWK.from_dict(jwk, algorithm=alg).key
        except Exception:
            raise OidcError("bad_jwk") from None

    def validate_id_token(self, id_token: str, expected_nonce: str) -> dict:
        try:
            header = jwt.get_unverified_header(id_token)
        except InvalidTokenError:
            raise OidcError("malformed_token") from None
        alg = header.get("alg")
        if not isinstance(alg, str) or alg not in self._allowed_algs():
            raise OidcError("alg_not_allowed")
        kid = header.get("kid")
        key = self._find_key(kid if isinstance(kid, str) else None, alg)
        skew = int(self.config.oidc_clock_skew_seconds)
        try:
            claims = jwt.decode(
                id_token, key, algorithms=[alg], audience=self.client_id, issuer=self.issuer, leeway=skew,
                options={"require": ["exp", "iat", "iss", "aud", "sub"], "verify_signature": True},
            )
        except jwt.ExpiredSignatureError:
            raise OidcError("expired") from None
        except jwt.InvalidAudienceError:
            raise OidcError("bad_audience") from None
        except jwt.InvalidIssuerError:
            raise OidcError("bad_issuer") from None
        except jwt.InvalidSignatureError:
            raise OidcError("bad_signature") from None
        except InvalidTokenError:
            raise OidcError("invalid_token") from None
        aud = claims.get("aud")
        if isinstance(aud, list) and len(aud) > 1 and claims.get("azp") != self.client_id:
            raise OidcError("bad_azp")
        if claims.get("azp") not in (None, self.client_id):
            raise OidcError("bad_azp")
        if not isinstance(claims.get("sub"), str) or not claims["sub"] or len(claims["sub"]) > 255:
            raise OidcError("bad_sub")
        got = claims.get("nonce")
        if not isinstance(got, str) or not secrets.compare_digest(got.encode(), expected_nonce.encode()):
            raise OidcError("bad_nonce")
        return claims


def _form_quote(value: str) -> str:
    from urllib.parse import quote_plus                              # RFC 6749 2.3.1: form-urlencode before Basic
    return quote_plus(value)


def verified_email(claims: dict) -> str:
    """The lower-cased e-mail of a claims set whose provider asserted it is verified; OidcError otherwise."""
    email = claims.get("email")
    verified = claims.get("email_verified")
    if isinstance(verified, str):                                   # some providers send "true" as a string
        verified = verified.lower() == "true"
    if not isinstance(email, str) or "@" not in email or len(email) > 320:
        raise OidcError("no_email")
    if verified is not True:
        raise OidcError("email_not_verified")
    return email.strip().lower()


def has_mfa(claims: dict) -> bool:
    amr = claims.get("amr")
    return isinstance(amr, list) and any(isinstance(v, str) and v.lower() in {"mfa", "otp", "hwk"} for v in amr)


provider = OidcProvider()
