import pytest
from cryptography.fernet import Fernet

from app import mfa


def test_rfc6238_totp_vector():
    # RFC 6238 Appendix B: ASCII "12345678901234567890", Base32 encoded.
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    assert mfa._totp_at(secret, 59) == "287082"


def test_totp_verification_accepts_current_time_step():
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    assert mfa.verify_totp(secret, "287082", now=59)
    assert not mfa.verify_totp(secret, "bad", now=59)


def test_mfa_secret_is_encrypted_and_round_trips(monkeypatch):
    key = Fernet.generate_key().decode("ascii")
    monkeypatch.setattr(mfa.settings, "mfa_encryption_key", key)
    secret = mfa.generate_totp_secret()
    encrypted = mfa.encrypt_totp_secret(secret)
    assert secret not in encrypted
    assert mfa.decrypt_totp_secret(encrypted) == secret


def test_mfa_requires_encryption_key(monkeypatch):
    monkeypatch.setattr(mfa.settings, "mfa_encryption_key", "")
    with pytest.raises(mfa.MFAConfigurationError):
        mfa.encrypt_totp_secret("ABCD")
