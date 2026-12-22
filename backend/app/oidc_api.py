"""REST routes for OIDC single sign-on (see docs/01-architecture/platform-architecture/OIDC_SSO.md).

GET  /api/auth/oidc/config    public, non-secret: {enabled, display_name}
GET  /api/auth/oidc/login     302 to the provider (state + nonce + PKCE S256)
GET  /api/auth/oidc/callback  validates state/code/ID token, links an EXISTING active user, redirects the browser to the
                              frontend with a one-time code in the URL FRAGMENT (never the token, never the query string)
POST /api/auth/oidc/exchange  {code} -> same body as POST /api/auth/login (the session is created here)

State storage: a database row (hash of the state, hash of a random browser-binding cookie, nonce, PKCE verifier), single use
via an atomic UPDATE, 10-minute lifetime. A DB row (not a signed cookie) is what makes "single use" real across replicas
and replays; the binding cookie (HttpOnly, SameSite=Lax, Secure when https) ties the callback to the browser that started
the flow, which defeats login CSRF / session fixation with an attacker-supplied code.
"""
from __future__ import annotations

import hmac
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Callable

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth_rate_limit import LoginRateLimiter
from app.config import settings
from app.models import OidcAuthRequest, OidcLoginCode, User
from app.oidc import OidcError, has_mfa, new_pkce_pair, provider, sha256_hex, verified_email
from app.security import hash_password

log = logging.getLogger("ai_business_os.oidc")

STATE_TTL = timedelta(minutes=10)
CODE_TTL = timedelta(seconds=60)
BINDING_COOKIE = "abos_oidc_bind"
COOKIE_PATH = "/api/auth/oidc"
_GENERIC_FAIL = "تعذر تسجيل الدخول عبر الدخول الموحد"
_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


class ExchangeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(min_length=10, max_length=256)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def create_oidc_router(get_db: Callable, issue_session: Callable, audit_user_event: Callable,
                       rate_limiter: LoginRateLimiter) -> APIRouter:
    router = APIRouter(prefix="/api/auth/oidc", tags=["auth-oidc"])

    def _ip(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    def _throttle(request: Request) -> list[str]:
        keys = ["oidc-ip:" + _ip(request)]
        wait = rate_limiter.retry_after(keys)
        if wait:
            raise HTTPException(429, "محاولات كثيرة. حاول مرة أخرى لاحقًا.", headers={"Retry-After": str(wait)})
        return keys

    def _require_enabled():
        if not provider.enabled():
            raise HTTPException(404, "الدخول الموحد غير مفعّل")

    def _fail(keys: list[str], request: Request, reason: str, status: int = 401, user: User | None = None,
              db: Session | None = None):
        rate_limiter.record_failure(keys)
        log.warning("OIDC login denied", extra={"reason": reason, "client_ip": _ip(request)})
        if user is not None and db is not None:
            try:
                db.rollback()
                audit_user_event(db, user.id, "auth.oidc.denied", {"method": "oidc", "reason": reason})
                db.commit()
            except Exception:
                db.rollback()
                log.exception("OIDC denial audit failed")
        raise HTTPException(status, _GENERIC_FAIL)

    def _cookie_secure() -> bool:
        return settings.oidc_redirect_uri.strip().lower().startswith("https://")

    @router.get("/config")
    def oidc_config():
        enabled = provider.enabled()
        return {"enabled": enabled, "display_name": (settings.oidc_display_name.strip()[:60] or None) if enabled else None}

    @router.get("/login")
    def oidc_login(request: Request, db: Session = Depends(get_db)):
        _require_enabled()
        _throttle(request)
        try:
            state, nonce, binding = (secrets.token_urlsafe(32) for _ in range(3))
            verifier, challenge = new_pkce_pair()
            url = provider.authorization_url(state, nonce, challenge)
        except OidcError as exc:
            log.error("OIDC login unavailable", extra={"reason": exc.reason})
            raise HTTPException(503, "خدمة الدخول الموحد غير متاحة حاليًا") from None
        now = datetime.now(timezone.utc)
        db.query(OidcAuthRequest).filter(OidcAuthRequest.expires_at < now - timedelta(hours=1)).delete(synchronize_session=False)
        db.query(OidcLoginCode).filter(OidcLoginCode.expires_at < now - timedelta(hours=1)).delete(synchronize_session=False)
        db.add(OidcAuthRequest(state_hash=sha256_hex(state), binding_hash=sha256_hex(binding), nonce=nonce,
                               code_verifier=verifier, expires_at=now + STATE_TTL))
        db.commit()
        resp = RedirectResponse(url, status_code=302, headers=_NO_STORE)
        resp.set_cookie(BINDING_COOKIE, binding, max_age=int(STATE_TTL.total_seconds()), path=COOKIE_PATH, httponly=True,
                        samesite="lax", secure=_cookie_secure())
        return resp

    @router.get("/callback")
    def oidc_callback(request: Request, code: str = "", state: str = "", error: str = "", db: Session = Depends(get_db)):
        _require_enabled()
        keys = _throttle(request)
        if error or not code or not state or len(code) > 2048 or len(state) > 256:
            _fail(keys, request, "provider_error" if error else "missing_params", 400)
        row = db.get(OidcAuthRequest, sha256_hex(state))
        if row is None:
            _fail(keys, request, "unknown_state", 400)
        now = datetime.now(timezone.utc)
        # atomic single-use claim: only the first caller flips used_at
        claimed = db.execute(update(OidcAuthRequest).where(
            OidcAuthRequest.state_hash == row.state_hash, OidcAuthRequest.used_at.is_(None)).values(used_at=now))
        db.commit()
        if claimed.rowcount != 1:
            _fail(keys, request, "state_replayed", 400)
        binding = request.cookies.get(BINDING_COOKIE, "")
        if _aware(row.expires_at) <= now:
            _fail(keys, request, "state_expired", 400)
        if not binding or not hmac.compare_digest(sha256_hex(binding), row.binding_hash):
            _fail(keys, request, "binding_mismatch", 400)
        try:
            id_token = provider.exchange_code(code, row.code_verifier)
            claims = provider.validate_id_token(id_token, row.nonce)
            email = verified_email(claims)
            if not provider.email_domain_allowed(email):
                raise OidcError("domain_not_allowed")
        except OidcError as exc:
            _fail(keys, request, exc.reason)
        subject, issuer = claims["sub"], provider.issuer

        user = db.query(User).filter(func.lower(User.email) == email).first()
        if user is None:
            if not settings.oidc_auto_provision:
                _fail(keys, request, "unknown_user")
            # No membership is ever created here: SSO grants identity, not privilege.
            user = User(email=email, full_name=str(claims.get("name") or email)[:160],
                        password_hash=hash_password(secrets.token_urlsafe(48)), oidc_issuer=issuer, oidc_subject=subject)
            db.add(user)
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                _fail(keys, request, "provision_conflict")
            audit_user_event(db, user.id, "auth.oidc.provisioned", {"method": "oidc"})
            db.commit()
        else:
            if not user.is_active:
                _fail(keys, request, "inactive_user", user=user, db=db)
            if user.oidc_subject is not None:
                if user.oidc_issuer != issuer or not hmac.compare_digest(user.oidc_subject, subject):
                    _fail(keys, request, "subject_mismatch", user=user, db=db)
            else:
                taken = db.query(User.id).filter(User.oidc_issuer == issuer, User.oidc_subject == subject).first()
                if taken is not None:
                    _fail(keys, request, "subject_already_linked", user=user, db=db)
                user.oidc_issuer, user.oidc_subject = issuer, subject
                try:
                    audit_user_event(db, user.id, "auth.oidc.linked", {"method": "oidc"})
                    db.commit()
                except IntegrityError:
                    db.rollback()
                    _fail(keys, request, "link_conflict")
        if user.mfa_enabled and not has_mfa(claims):
            # Local TOTP cannot be asked for inside the redirect flow: SSO satisfies MFA only when the provider asserts it.
            _fail(keys, request, "mfa_required", user=user, db=db)

        raw = secrets.token_urlsafe(32)
        db.add(OidcLoginCode(code_hash=sha256_hex(raw), user_id=user.id, expires_at=datetime.now(timezone.utc) + CODE_TTL))
        db.commit()
        rate_limiter.clear(keys)
        target = settings.public_base_url.rstrip("/") + "/auth/sso#code=" + raw
        resp = RedirectResponse(target, status_code=302, headers={**_NO_STORE, "Referrer-Policy": "no-referrer"})
        resp.delete_cookie(BINDING_COOKIE, path=COOKIE_PATH)
        return resp

    @router.post("/exchange")
    def oidc_exchange(body: ExchangeIn, request: Request, db: Session = Depends(get_db)):
        _require_enabled()
        keys = _throttle(request)
        row = db.get(OidcLoginCode, sha256_hex(body.code))
        if row is None:
            _fail(keys, request, "unknown_code")
        now = datetime.now(timezone.utc)
        claimed = db.execute(update(OidcLoginCode).where(
            OidcLoginCode.code_hash == row.code_hash, OidcLoginCode.used_at.is_(None)).values(used_at=now))
        db.commit()
        if claimed.rowcount != 1:
            _fail(keys, request, "code_replayed")
        if _aware(row.expires_at) <= now:
            _fail(keys, request, "code_expired")
        user = db.get(User, row.user_id)
        if user is None or not user.is_active:
            _fail(keys, request, "inactive_user")
        result = issue_session(db, request, user)
        audit_user_event(db, user.id, "auth.session.login", {"method": "oidc"})
        db.commit()
        rate_limiter.clear(keys)
        return result

    return router
