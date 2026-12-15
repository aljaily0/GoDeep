#!/usr/bin/env python3
"""Print the PostgreSQL SCRAM-SHA-256 verifier of the password held in the environment variable named by argv[1].

Used by provision-roles.sh so that the provisioning SQL never contains a password: ALTER ROLE ... PASSWORD with a
pre-computed verifier stores exactly what the server would have computed itself (V6-18). Only the salted verifier can
appear in pg_stat_activity / server logs; it does not allow logging in. Standard library only. The password is read
from the environment, never from argv, and is never printed.
"""
import base64
import hashlib
import hmac
import os
import sys

ITERATIONS = 4096          # PostgreSQL's default scram_iterations


def verifier(password: str, salt: bytes | None = None, iterations: int = ITERATIONS) -> str:
    if not password or not password.isascii():
        raise ValueError("password must be non-empty ASCII (use URL-safe hex)")
    salt = salt if salt is not None else os.urandom(16)
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
    stored_key = hashlib.sha256(client_key).digest()
    server_key = hmac.new(salted, b"Server Key", hashlib.sha256).digest()
    b64 = lambda b: base64.b64encode(b).decode()                        # noqa: E731
    return f"SCRAM-SHA-256${iterations}:{b64(salt)}${b64(stored_key)}:{b64(server_key)}"


if __name__ == "__main__":
    if len(sys.argv) != 2 or not sys.argv[1].isidentifier():
        sys.exit("usage: scram_verifier.py ENV_VAR_NAME")
    value = os.environ.get(sys.argv[1], "")
    try:
        print(verifier(value))
    except ValueError as exc:
        sys.exit(f"{sys.argv[1]}: {exc}")
