"""OIDC single sign-on against a LOCAL test issuer (no real provider): RSA keypair generated here, discovery / JWKS / token
endpoints served through an httpx MockTransport patched into app.oidc.make_http_client.

Runs on in-memory SQLite by default and on the disposable PostgreSQL server when TEST_DATABASE_URL is set.
"""
import base64
import hashlib
import json
import logging
import os
import re
import time
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives import serialization
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.oidc as oidc_mod
from app.api import app, oidc_rate_limiter
from app.config import Settings, settings, validate_production_settings
from app.db import Base, get_db
from app.models import AuthSession, Company, Membership, OidcLoginCode, User
from app.security import hash_password

ISSUER = "https://idp.test.local"
CLIENT_ID = "abos-client"
REDIRECT = "https://api.test.local/api/auth/oidc/callback"
PW = "StrongTestPass123!"


def _b64(n: int) -> str:
    return base64.urlsafe_b64encode(n.to_bytes((n.bit_length() + 7) // 8, "big")).rstrip(b"=").decode()


class FakeIssuer:
    def __init__(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.kid = "kid-1"
        self.pem = self.key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption())
        self.public_pem = self.key.public_key().public_bytes(serialization.Encoding.PEM,
                                                             serialization.PublicFormat.SubjectPublicKeyInfo)
        self.id_token = ""
        self.token_requests: list[dict] = []
        self.discovery_issuer = ISSUER
        self.token_status = 200

    def jwks(self):
        pub = self.key.public_key().public_numbers()
        return {"keys": [{"kty": "RSA", "use": "sig", "alg": "RS256", "kid": self.kid, "n": _b64(pub.n), "e": _b64(pub.e)}]}

    def sign(self, claims: dict, alg="RS256", key=None, kid="kid-1", headers=None) -> str:
        return jwt.encode(claims, key if key is not None else self.pem, algorithm=alg,
                          headers={"kid": kid, **(headers or {})})

    def claims(self, nonce_, **over) -> dict:
        now = int(time.time())
        c = {"iss": ISSUER, "aud": CLIENT_ID, "sub": "sub-123", "email": "alice@corp.test", "email_verified": True,
             "name": "Alice", "nonce": nonce_, "iat": now, "exp": now + 300}
        c.update(over)
        return {k: v for k, v in c.items() if v is not None}

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/.well-known/openid-configuration":
            return httpx.Response(200, json={
                "issuer": self.discovery_issuer, "authorization_endpoint": ISSUER + "/authorize",
                "token_endpoint": ISSUER + "/token", "jwks_uri": ISSUER + "/jwks",
                "id_token_signing_alg_values_supported": ["RS256", "HS256", "none"],
                "token_endpoint_auth_methods_supported": ["client_secret_basic"]})
        if path == "/jwks":
            return httpx.Response(200, json=self.jwks())
        if path == "/token":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            form["_auth"] = request.headers.get("authorization", "")
            self.token_requests.append(form)
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": "idp-access", "token_type": "Bearer", "id_token": self.id_token})
        return httpx.Response(404)


@pytest.fixture
def db_engine(request):
    if os.getenv("TEST_DATABASE_URL"):
        # Migrated scratch database (Alembic head, incl. 0040); clean only the tables these tests touch with DELETE (a
        # full TRUNCATE of every table per test is very slow on a busy disk).
        eng = create_engine(request.getfixturevalue("pg_migrated_url"))
        def clean():
            with eng.begin() as conn:
                for t in ("oidc_login_codes", "oidc_auth_requests", "auth_sessions", "revoked_tokens", "audit_logs",
                          "memberships", "companies", "users"):
                    conn.execute(text(f"DELETE FROM {t}"))
        clean()
        yield eng
        eng.dispose()
    else:
        eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(eng)
        yield eng
        eng.dispose()


@pytest.fixture
def env(db_engine, monkeypatch):
    Session = sessionmaker(bind=db_engine, autoflush=False, expire_on_commit=False)
    idp = FakeIssuer()
    monkeypatch.setattr(oidc_mod, "make_http_client",
                        lambda timeout: httpx.Client(transport=httpx.MockTransport(idp.handler), timeout=timeout))
    for k, v in dict(oidc_issuer=ISSUER, oidc_client_id=CLIENT_ID, oidc_client_secret="s3cret-value", oidc_redirect_uri=REDIRECT,
                     oidc_allowed_email_domains="", oidc_auto_provision=False, oidc_clock_skew_seconds=60,
                     oidc_display_name="Corp SSO", public_base_url="https://app.test.local", environment="test").items():
        monkeypatch.setattr(settings, k, v)
    oidc_mod.provider.reset_cache()
    oidc_rate_limiter._attempts.clear()
    db = Session()
    user = User(email="alice@corp.test", full_name="Alice", password_hash=hash_password(PW))
    other = User(email="bob@corp.test", full_name="Bob", password_hash=hash_password(PW))
    co = Company(name="Acme")
    db.add_all([user, other, co]); db.flush()
    db.add(Membership(user_id=user.id, company_id=co.id, role="manager")); db.commit()
    ids = {"alice": user.id, "bob": other.id, "company": co.id}
    db.close()

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()
    app.dependency_overrides[get_db] = override
    client = TestClient(app, follow_redirects=False, base_url="https://api.test.local")
    yield client, idp, Session, ids
    app.dependency_overrides.pop(get_db, None)
    oidc_mod.provider.reset_cache()


def start(client):
    r = client.get("/api/auth/oidc/login")
    assert r.status_code == 302, r.text
    q = parse_qs(urlparse(r.headers["location"]).query)
    return r, q["state"][0], q["nonce"][0], q


def finish(client, idp, nonce_, state, code="authcode", **over):
    idp.id_token = idp.sign(idp.claims(nonce_, **over))
    return client.get("/api/auth/oidc/callback", params={"code": code, "state": state})


def code_from(resp) -> str:
    loc = resp.headers["location"]
    assert loc.startswith("https://app.test.local/auth/sso#code=")
    return loc.split("#code=", 1)[1]


def users_count(Session):
    with Session() as s:
        return s.query(func.count(User.id)).scalar()


# ---------------------------------------------------------------------------------------------------------------- happy path
def test_config_public_and_no_secrets(env):
    client, *_ = env
    body = client.get("/api/auth/oidc/config").json()
    assert body == {"enabled": True, "display_name": "Corp SSO"}
    assert "s3cret" not in json.dumps(body)


def test_happy_path_existing_user(env, caplog):
    client, idp, Session, ids = env
    caplog.set_level(logging.DEBUG)
    r, state, nonce, q = start(client)
    assert q["code_challenge_method"] == ["S256"] and q["client_id"] == [CLIENT_ID] and q["redirect_uri"] == [REDIRECT]
    assert "HttpOnly" in r.headers["set-cookie"] and "samesite=lax" in r.headers["set-cookie"].lower()
    cb = finish(client, idp, nonce, state)
    assert cb.status_code == 302
    one_time = code_from(cb)
    assert "?" not in cb.headers["location"] and "access_token" not in cb.headers["location"]
    # PKCE verifier matches the challenge; client authenticated with basic auth
    tr = idp.token_requests[0]
    digest = base64.urlsafe_b64encode(hashlib.sha256(tr["code_verifier"].encode()).digest()).rstrip(b"=").decode()
    assert digest == q["code_challenge"][0] and tr["_auth"].startswith("Basic ") and tr["code"] == "authcode"
    ex = client.post("/api/auth/oidc/exchange", json={"code": one_time})
    assert ex.status_code == 200
    token = ex.json()["access_token"]
    me = client.get("/api/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200 and me.json()["email"] == "alice@corp.test"
    with Session() as s:
        u = s.get(User, ids["alice"])
        assert (u.oidc_issuer, u.oidc_subject) == (ISSUER, "sub-123")
        assert s.query(func.count(AuthSession.session_id)).scalar() == 1
    # nothing sensitive in logs
    logs = "\n".join(r.getMessage() + repr(r.__dict__) for r in caplog.records if not r.name.startswith(("httpx", "asyncio", "httpcore")))
    assert token not in logs and one_time not in logs and idp.id_token not in logs and "authcode" not in logs
    # replay of the one-time code
    assert client.post("/api/auth/oidc/exchange", json={"code": one_time}).status_code == 401


def test_case_insensitive_email(env):
    client, idp, *_ = env
    _, state, nonce, _ = start(client)
    assert finish(client, idp, nonce, state, email="Alice@Corp.TEST").status_code == 302


def test_disabled_config(env, monkeypatch):
    client, *_ = env
    monkeypatch.setattr(settings, "oidc_issuer", "")
    assert client.get("/api/auth/oidc/config").json() == {"enabled": False, "display_name": None}
    assert client.get("/api/auth/oidc/login").status_code == 404
    assert client.get("/api/auth/oidc/callback", params={"code": "x", "state": "y"}).status_code == 404
    assert client.post("/api/auth/oidc/exchange", json={"code": "x" * 20}).status_code == 404


# ------------------------------------------------------------------------------------------------------------------ state
def test_missing_and_bad_state(env):
    client, idp, *_ = env
    assert client.get("/api/auth/oidc/callback").status_code == 400
    assert client.get("/api/auth/oidc/callback", params={"code": "c", "state": "nope"}).status_code == 400


def test_state_replay(env):
    client, idp, *_ = env
    _, state, nonce, _ = start(client)
    assert finish(client, idp, nonce, state).status_code == 302
    assert finish(client, idp, nonce, state).status_code == 400


def test_state_expired(env, monkeypatch):
    client, idp, Session, _ = env
    _, state, nonce, _ = start(client)
    from datetime import datetime, timedelta, timezone
    from app.models import OidcAuthRequest
    with Session() as s:
        for row in s.query(OidcAuthRequest).all():
            row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        s.commit()
    assert finish(client, idp, nonce, state).status_code == 400


def test_binding_cookie_required(env):
    client, idp, *_ = env
    _, state, nonce, _ = start(client)
    client.cookies.clear()
    assert finish(client, idp, nonce, state).status_code == 400
    assert idp.token_requests == []


# ------------------------------------------------------------------------------------------------------- token validation
@pytest.mark.parametrize("over", [
    {"nonce": "wrong-nonce"}, {"iss": "https://evil.test"}, {"aud": "other-client"},
    {"exp": int(time.time()) - 3600, "iat": int(time.time()) - 7200}, {"nbf": int(time.time()) + 3600},
    {"email_verified": False}, {"email_verified": None}, {"email": None}, {"sub": None},
    {"aud": [CLIENT_ID, "other"]},
])
def test_bad_claims_rejected(env, over):
    client, idp, Session, _ = env
    _, state, nonce, _ = start(client)
    assert finish(client, idp, nonce, state, **over).status_code == 401
    with Session() as s:
        assert s.query(func.count(OidcLoginCode.code_hash)).scalar() == 0


def test_multi_audience_with_azp_ok(env):
    client, idp, *_ = env
    _, state, nonce, _ = start(client)
    assert finish(client, idp, nonce, state, aud=[CLIENT_ID, "other"], azp=CLIENT_ID).status_code == 302


def test_alg_none_rejected(env):
    client, idp, *_ = env
    _, state, nonce, _ = start(client)
    idp.id_token = jwt.encode(idp.claims(nonce), None, algorithm="none", headers={"kid": "kid-1"})
    assert client.get("/api/auth/oidc/callback", params={"code": "c", "state": state}).status_code == 401


def test_hs256_forged_with_public_key_rejected(env):
    client, idp, *_ = env
    _, state, nonce, _ = start(client)
    # classic algorithm-confusion token: HMAC keyed with the PEM of the public key (built by hand: PyJWT refuses PEM keys)
    import hmac as _h
    seg = lambda o: base64.urlsafe_b64encode(json.dumps(o).encode()).rstrip(b"=").decode()
    head = seg({"alg": "HS256", "typ": "JWT", "kid": "kid-1"}); body = seg(idp.claims(nonce))
    sig = base64.urlsafe_b64encode(_h.new(idp.public_pem, f"{head}.{body}".encode(), hashlib.sha256).digest()).rstrip(b"=").decode()
    idp.id_token = f"{head}.{body}.{sig}"
    assert client.get("/api/auth/oidc/callback", params={"code": "c", "state": state}).status_code == 401


def test_wrong_signing_key_and_unknown_kid(env):
    client, idp, *_ = env
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = other.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    _, state, nonce, _ = start(client)
    idp.id_token = idp.sign(idp.claims(nonce), key=pem)
    assert client.get("/api/auth/oidc/callback", params={"code": "c", "state": state}).status_code == 401
    _, state, nonce, _ = start(client)
    idp.id_token = idp.sign(idp.claims(nonce), kid="unknown-kid")
    assert client.get("/api/auth/oidc/callback", params={"code": "c", "state": state}).status_code == 401


def test_discovery_issuer_mismatch(env):
    client, idp, *_ = env
    idp.discovery_issuer = "https://idp.test.local/"
    assert client.get("/api/auth/oidc/login").status_code == 503


def test_token_endpoint_failure(env):
    client, idp, *_ = env
    idp.token_status = 400
    _, state, nonce, _ = start(client)
    assert finish(client, idp, nonce, state).status_code == 401


# --------------------------------------------------------------------------------------------------------- account mapping
def test_domain_not_allowed(env, monkeypatch):
    client, idp, *_ = env
    monkeypatch.setattr(settings, "oidc_allowed_email_domains", "other.test, example.org")
    _, state, nonce, _ = start(client)
    assert finish(client, idp, nonce, state).status_code == 401
    monkeypatch.setattr(settings, "oidc_allowed_email_domains", "@Corp.Test")
    _, state, nonce, _ = start(client)
    assert finish(client, idp, nonce, state).status_code == 302


def test_unknown_user_no_provision(env):
    client, idp, Session, _ = env
    before = users_count(Session)
    _, state, nonce, _ = start(client)
    assert finish(client, idp, nonce, state, email="stranger@corp.test").status_code == 401
    assert users_count(Session) == before


def test_auto_provision_creates_user_without_membership(env, monkeypatch):
    client, idp, Session, _ = env
    monkeypatch.setattr(settings, "oidc_auto_provision", True)
    _, state, nonce, _ = start(client)
    cb = finish(client, idp, nonce, state, email="newbie@corp.test", sub="new-sub", name="Newbie")
    assert cb.status_code == 302
    with Session() as s:
        u = s.query(User).filter_by(email="newbie@corp.test").one()
        assert u.oidc_subject == "new-sub" and u.is_active
        assert s.query(func.count(Membership.id)).filter(Membership.user_id == u.id).scalar() == 0
        # the generated local password is random: password login is not possible
        assert not _can_password_login(client, "newbie@corp.test")
    tok = client.post("/api/auth/oidc/exchange", json={"code": code_from(cb)}).json()["access_token"]
    assert client.get("/api/me", headers={"Authorization": f"Bearer {tok}"}).json()["companies"] == []


def _can_password_login(client, email):
    return client.post("/api/auth/login", data={"username": email, "password": "guess"}).status_code == 200


def test_subject_mismatch_on_later_login(env):
    client, idp, Session, _ = env
    _, state, nonce, _ = start(client)
    assert finish(client, idp, nonce, state).status_code == 302
    _, state, nonce, _ = start(client)
    assert finish(client, idp, nonce, state, sub="someone-else").status_code == 401
    _, state, nonce, _ = start(client)
    assert finish(client, idp, nonce, state).status_code == 302          # the legitimate subject still works


def test_subject_cannot_be_linked_to_second_user(env):
    client, idp, *_ = env
    _, state, nonce, _ = start(client)
    assert finish(client, idp, nonce, state).status_code == 302
    _, state, nonce, _ = start(client)
    assert finish(client, idp, nonce, state, email="bob@corp.test").status_code == 401


def test_inactive_user_denied(env):
    client, idp, Session, ids = env
    with Session() as s:
        s.get(User, ids["alice"]).is_active = False; s.commit()
    _, state, nonce, _ = start(client)
    assert finish(client, idp, nonce, state).status_code == 401


def test_mfa_user_requires_provider_mfa(env):
    client, idp, Session, ids = env
    with Session() as s:
        u = s.get(User, ids["alice"]); u.mfa_enabled = True; u.mfa_secret_encrypted = "x"; s.commit()
    _, state, nonce, _ = start(client)
    assert finish(client, idp, nonce, state).status_code == 401
    _, state, nonce, _ = start(client)
    assert finish(client, idp, nonce, state, amr=["pwd", "mfa"]).status_code == 302


# --------------------------------------------------------------------------------------------------- one-time code & misc
def test_one_time_code_expiry_and_garbage(env):
    client, idp, Session, _ = env
    _, state, nonce, _ = start(client)
    one_time = code_from(finish(client, idp, nonce, state))
    from datetime import datetime, timedelta, timezone
    with Session() as s:
        for row in s.query(OidcLoginCode).all():
            row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        s.commit()
    assert client.post("/api/auth/oidc/exchange", json={"code": one_time}).status_code == 401
    assert client.post("/api/auth/oidc/exchange", json={"code": "not-a-real-code-value"}).status_code == 401
    assert client.post("/api/auth/oidc/exchange", json={"code": "x"}).status_code == 422


def test_callback_rate_limited(env):
    client, *_ = env
    codes = [client.get("/api/auth/oidc/callback", params={"code": "c", "state": f"s{i}"}).status_code for i in range(12)]
    assert codes[:10] == [400] * 10 and codes[-1] == 429


def test_password_login_unaffected(env):
    client, *_ = env
    assert client.post("/api/auth/login", data={"username": "alice@corp.test", "password": PW}).status_code == 200


# ------------------------------------------------------------------------------------------------ production validation
def _prod(**over):
    base = dict(environment="production", database_url="postgresql+psycopg://u:p@db/x", jwt_secret="j" * 40,
                bootstrap_token="b" * 40, cors_origins="https://app.example.com", trusted_hosts="app.example.com",
                public_base_url="https://app.example.com", audit_hmac_key="a" * 48)
    base.update(over)
    return Settings(_env_file=None, **base)


def test_production_rejects_http_issuer_and_redirect():
    ok = dict(oidc_issuer="https://idp.example.com", oidc_client_id="c", oidc_redirect_uri="https://api.example.com/cb")
    validate_production_settings(_prod(**ok))
    with pytest.raises(RuntimeError, match="OIDC_ISSUER"):
        validate_production_settings(_prod(**{**ok, "oidc_issuer": "http://idp.example.com"}))
    with pytest.raises(RuntimeError, match="OIDC_REDIRECT_URI"):
        validate_production_settings(_prod(**{**ok, "oidc_redirect_uri": "http://api.example.com/cb"}))
    with pytest.raises(RuntimeError, match="together"):
        validate_production_settings(_prod(oidc_issuer="https://idp.example.com"))
    validate_production_settings(_prod())            # unconfigured OIDC is fine
