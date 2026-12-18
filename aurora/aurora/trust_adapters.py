"""Cosign / Vault adapters (integration-tested locally) and a Kubernetes stub (NOT working).

Status (details and exact versions: docs/TRUST_DEPLOY_PHASE7.md):

  CosignCliVerifier  -> SignatureVerifier : ``cosign verify-blob --key <pub> --signature <sig>``.
                        REAL: exercised against cosign v3.1.7 with throw-away key pairs. Only
                        public-key (static key) verification; NO keyless/Fulcio. Rekor/tlog
                        proof is NOT checked unless you wire it (offline mode, see class doc).
  VaultSecretStore   -> SecretStore       : Vault KV v2 read over HTTP(S), stdlib only, token
                        auth only. REAL: exercised against hashicorp/vault in DEV mode
                        (plain HTTP on loopback, in-memory). Production TLS/HA/auth methods
                        are NOT tested.
  KubernetesDeployTarget -> DeployTarget  : STILL A REFUSING STUB. No cluster was available;
                        it raises on construction and nothing may claim deploy support.

Nothing in aurora imports this module by default; it is opt-in wiring. Both real adapters
are fail-closed: any error, timeout, missing binary or unexpected response is a denial.
No secret value, token or key material is ever put into an exception message or log.
"""
from __future__ import annotations

import base64
import binascii
import ipaddress
import json
import os
import re
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Mapping, Sequence

from .principals import normalize_principal
from .trust_deploy import SecretStoreError, SecretValue


class AdapterNotWiredError(RuntimeError):
    pass


# --- Cosign -------------------------------------------------------------------------------
_MAX_SIGNATURE_CHARS = 8192
_SECRET_ENV = ("COSIGN_PASSWORD", "COSIGN_PRIVATE_KEY", "VAULT_TOKEN")


class CosignCliVerifier:
    """SignatureVerifier backed by the ``cosign`` CLI (public-key ``verify-blob``).

    ``keys`` maps ``key_id`` -> path of a PEM public key (``cosign.pub``). ``verify`` returns
    True only when cosign exits 0; an unknown key id, malformed signature, missing/unrunnable
    binary, timeout, any OSError or a non-zero exit is False (fail closed). The signature is
    the base64 string cosign prints for ``sign-blob``.

    ``insecure_ignore_tlog``: with static keys and no network, cosign cannot obtain a Rekor
    inclusion proof, so offline use needs ``--insecure-ignore-tlog=true``. That means there is
    NO transparency-log evidence that the signature was published: a leaked signing key can
    mint signatures that nobody else can detect. It defaults to False (cosign then requires
    tlog evidence and will deny a bare signature) and must be switched on explicitly.

    ``legacy_signature_flags`` (default True) adds ``--new-bundle-format=false`` which cosign
    3.x needs to verify a detached ``--signature`` file; set False for cosign 2.x.
    """

    def __init__(self, binary: str | os.PathLike[str], keys: Mapping[str, str | os.PathLike[str]],
                 *, timeout_seconds: float = 20.0, insecure_ignore_tlog: bool = False,
                 legacy_signature_flags: bool = True) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self._binary = str(binary)
        self._keys = {k: str(v) for k, v in keys.items()}
        self._timeout = float(timeout_seconds)
        self._ignore_tlog = bool(insecure_ignore_tlog)
        self._legacy = bool(legacy_signature_flags)

    def build_args(self, key_path: str, signature_path: str, payload_path: str) -> list[str]:
        args = [self._binary, "verify-blob", "--key", key_path, "--signature", signature_path]
        if self._legacy:
            args.append("--new-bundle-format=false")
        if self._ignore_tlog:
            args.append("--insecure-ignore-tlog=true")
        args.append(payload_path)
        return args

    @staticmethod
    def _clean_env() -> dict[str, str]:
        return {k: v for k, v in os.environ.items() if k not in _SECRET_ENV}

    def verify(self, key_id: str, payload: bytes, signature: str) -> bool:
        try:
            key_path = self._keys.get(key_id)
            if key_path is None or not isinstance(payload, (bytes, bytearray)):
                return False
            if not isinstance(signature, str) or not signature.strip() \
                    or len(signature) > _MAX_SIGNATURE_CHARS:
                return False
            sig = signature.strip()
            try:
                base64.b64decode(sig, validate=True)
            except (binascii.Error, ValueError):
                return False
            with tempfile.TemporaryDirectory(prefix="aurora-cosign-") as tmp:
                payload_path = Path(tmp, "payload.bin")
                sig_path = Path(tmp, "payload.sig")
                payload_path.write_bytes(bytes(payload))
                sig_path.write_text(sig, encoding="ascii")
                proc = subprocess.run(
                    self.build_args(key_path, str(sig_path), str(payload_path)),
                    shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, timeout=self._timeout, check=False,
                    env=self._clean_env())
            return proc.returncode == 0
        except Exception:  # missing binary, timeout, OSError, anything: deny
            return False


# --- Vault --------------------------------------------------------------------------------
_PATH_OK = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./-]*$")
_FIELD_OK = re.compile(r"^[A-Za-z0-9_.-]+$")
_MAX_RESPONSE_BYTES = 1_048_576
_DENIED = "secret access denied or not found"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # never forward the token to another host
        return None


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class VaultSecretStore:
    """SecretStore reading Vault KV v2 (``GET /v1/<mount>/data/<path>``), stdlib only.

    Auth: a Vault token passed to the constructor (or taken from the ``VAULT_TOKEN`` env var
    when ``token`` is None). The ``principal`` argument is only validated; per-principal
    access control is Vault's own policy attached to the token (use one token per service).
    ``path`` may end in ``#field`` to pick a key of the secret; default field is ``value``.

    Plain ``http://`` is accepted only for loopback hosts (dev); anything else must be
    ``https://`` (optionally with a custom ``ssl_context``). Redirects are never followed and
    system proxies are bypassed. Every failure (network, timeout, non-200, bad JSON, missing
    field) raises ``SecretStoreError`` with a generic message - never the token, body or value.
    """

    def __init__(self, url: str, token: str | None = None, *, mount: str = "secret",
                 timeout_seconds: float = 5.0, namespace: str | None = None,
                 ssl_context=None) -> None:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError("Vault URL must be http(s) with a host")
        if parsed.scheme == "http" and not _is_loopback(parsed.hostname):
            raise ValueError("plain http is only allowed for loopback Vault; use https")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("Vault URL must not carry credentials, query or fragment")
        tok = token if token is not None else os.environ.get("VAULT_TOKEN")
        if not tok:
            raise ValueError("a Vault token is required")
        if not _PATH_OK.match(mount) or timeout_seconds <= 0:
            raise ValueError("invalid mount or timeout")
        self._base = f"{parsed.scheme}://{parsed.netloc}"
        self._token = tok
        self._mount = mount.strip("/")
        self._timeout = float(timeout_seconds)
        self._namespace = namespace
        handlers: list = [urllib.request.ProxyHandler({}), _NoRedirect()]
        if parsed.scheme == "https" and ssl_context is not None:
            handlers.append(urllib.request.HTTPSHandler(context=ssl_context))
        self._opener = urllib.request.build_opener(*handlers)

    def __repr__(self) -> str:
        return f"VaultSecretStore(url={self._base!r}, mount={self._mount!r}, token=***)"

    def request_url(self, path: str) -> str:
        return f"{self._base}/v1/{self._mount}/data/{urllib.parse.quote(path, safe='/')}"

    def get(self, path: str, *, principal: str) -> SecretValue:
        try:
            if not isinstance(principal, str) or not normalize_principal(principal):
                raise SecretStoreError(_DENIED)
            secret_path, _, field = path.partition("#")
            field = field or "value"
            if not _PATH_OK.match(secret_path) or ".." in secret_path.split("/") \
                    or not _FIELD_OK.match(field):
                raise SecretStoreError(_DENIED)
            headers = {"X-Vault-Token": self._token, "Accept": "application/json"}
            if self._namespace:
                headers["X-Vault-Namespace"] = self._namespace
            req = urllib.request.Request(self.request_url(secret_path), headers=headers,
                                         method="GET")
            with self._opener.open(req, timeout=self._timeout) as resp:
                if resp.status != 200:
                    raise SecretStoreError(_DENIED)
                raw = resp.read(_MAX_RESPONSE_BYTES + 1)
            if len(raw) > _MAX_RESPONSE_BYTES:
                raise SecretStoreError(_DENIED)
            value = json.loads(raw)["data"]["data"][field]
            if not isinstance(value, str):
                raise SecretStoreError(_DENIED)
            return SecretValue(value)
        except SecretStoreError:
            raise
        except Exception:
            # urllib/HTTP errors can embed URLs or bodies; drop the chain entirely.
            raise SecretStoreError(_DENIED) from None


# --- Kubernetes (stub) --------------------------------------------------------------------
class KubernetesDeployTarget:
    """STILL A STUB: no cluster was available, so nothing here is tested. Refuses to run."""

    def __init__(self, *args, **kwargs) -> None:
        raise AdapterNotWiredError("KubernetesDeployTarget is an untested, unwired stub")
