from datetime import datetime, timedelta, timezone
import jwt
import secrets
from pwdlib import PasswordHash
from app.config import settings

_hasher = PasswordHash.recommended()

def hash_password(password: str) -> str:
    return _hasher.hash(password)

def verify_password(password: str, encoded: str) -> bool:
    return _hasher.verify(password, encoded)

def make_token(user_id: int, token_version: int = 0) -> str:
    now = datetime.now(timezone.utc)
    session_id = secrets.token_urlsafe(24)
    return jwt.encode({"sub": str(user_id), "jti": session_id, "sid": session_id,
        "tv": int(token_version), "iat": now,
        "exp": now + timedelta(minutes=settings.access_token_minutes)},
        settings.jwt_secret, algorithm=settings.jwt_algorithm)
