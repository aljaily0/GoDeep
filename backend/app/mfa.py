"""Encrypted RFC 6238 TOTP helpers. MFA secrets are never stored in plaintext."""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import struct
import time
import secrets
from urllib.parse import quote

from cryptography.fernet import Fernet, InvalidToken

from app.config import settings


class MFAConfigurationError(RuntimeError):
    pass


def _fernet() -> Fernet:
    key = settings.mfa_encryption_key.strip()
    if not key:
        raise MFAConfigurationError("MFA_ENCRYPTION_KEY is required before enabling MFA")
    try:
        return Fernet(key.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise MFAConfigurationError("MFA_ENCRYPTION_KEY must be a valid Fernet key") from exc


def generate_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def encrypt_totp_secret(secret: str) -> str:
    return _fernet().encrypt(secret.encode("utf-8")).decode("ascii")


def decrypt_totp_secret(ciphertext: str) -> str:
    try:
        return _fernet().decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeEncodeError) as exc:
        raise MFAConfigurationError("Stored MFA secret cannot be decrypted; verify MFA_ENCRYPTION_KEY") from exc


def provisioning_uri(secret: str, email: str) -> str:
    label = quote(f"AURORA AI Business OS:{email}", safe="")
    issuer = quote("AURORA AI Business OS", safe="")
    return f"otpauth://totp/{label}?secret={secret}&issuer={issuer}&algorithm=SHA1&digits=6&period=30"


def _totp_at(secret: str, timestamp: int) -> str:
    padded = secret + ("=" * ((8 - len(secret) % 8) % 8))
    key = base64.b32decode(padded, casefold=True)
    counter = int(timestamp) // 30
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return f"{binary % 1_000_000:06d}"


def verify_totp(secret: str, code: str, *, now: int | None = None) -> bool:
    normalized = "".join(character for character in code if character.isdigit())
    if len(normalized) != 6:
        return False
    timestamp = int(time.time()) if now is None else int(now)
    try:
        return any(
            hmac.compare_digest(_totp_at(secret, timestamp + offset * 30), normalized)
            for offset in (-1, 0, 1)
        )
    except (ValueError, binascii.Error):
        return False
