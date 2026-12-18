"""Cosign / Vault adapter tests.

Unit tests (no external program) always run. Integration tests need REAL tools and skip
cleanly otherwise:

  AURORA_IT_COSIGN       path of a cosign binary (v3.x tested: 3.1.7)
  AURORA_IT_VAULT_ADDR   e.g. http://127.0.0.1:18200 of a Vault DEV server (KV v2 at secret/)
  AURORA_IT_VAULT_TOKEN  its root token (never printed or stored by these tests)

Keys are generated per run in a temp dir with COSIGN_PASSWORD set only for the child process.
"""
from __future__ import annotations

import base64
import json
import os
import socket
import subprocess
import threading
import urllib.request
from dataclasses import replace
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from aurora import trust_adapters
from aurora.trust_adapters import (
    AdapterNotWiredError, CosignCliVerifier, KubernetesDeployTarget, VaultSecretStore,
)
from aurora.trust_deploy import (
    ArtifactAttestation, AttestationChecker, AttestationPolicy, DeployRequest,
    DeploymentPipeline, InMemoryDeployTarget, Provenance, Sbom, SecretStore, SecretStoreError,
    SecretValue, SignatureVerifier, attestation_payload, sha256_digest,
)

COSIGN = os.environ.get("AURORA_IT_COSIGN")
VAULT_ADDR = os.environ.get("AURORA_IT_VAULT_ADDR")
VAULT_TOKEN = os.environ.get("AURORA_IT_VAULT_TOKEN")

needs_cosign = pytest.mark.skipif(
    not (COSIGN and Path(COSIGN).is_file()),
    reason="AURORA_IT_COSIGN not set to an existing cosign binary; real Cosign tests skipped")
needs_vault = pytest.mark.skipif(
    not (VAULT_ADDR and VAULT_TOKEN),
    reason="AURORA_IT_VAULT_ADDR / AURORA_IT_VAULT_TOKEN not set; real Vault tests skipped")

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
POLICY = AttestationPolicy(frozenset({"builder:ci"}), frozenset({"refs/heads/main"}))
SBOM_BYTES = b'{"components":[]}'


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ============================ unit tests (no externals) ====================================
def test_kubernetes_target_is_still_a_refusing_stub():
    with pytest.raises(AdapterNotWiredError):
        KubernetesDeployTarget()


def test_cosign_build_args_list_no_shell_defaults():
    v = CosignCliVerifier("C:/x/cosign.exe", {"k": "k.pub"})
    args = v.build_args("k.pub", "s.sig", "p.bin")
    assert args == ["C:/x/cosign.exe", "verify-blob", "--key", "k.pub", "--signature", "s.sig",
                    "--new-bundle-format=false", "p.bin"]
    assert not any("insecure" in a for a in args)  # tlog check is NOT disabled by default


def test_cosign_build_args_offline_and_v2_modes():
    v = CosignCliVerifier("cosign", {"k": "k.pub"}, insecure_ignore_tlog=True,
                          legacy_signature_flags=False)
    assert v.build_args("k.pub", "s", "p") == [
        "cosign", "verify-blob", "--key", "k.pub", "--signature", "s",
        "--insecure-ignore-tlog=true", "p"]


def test_cosign_satisfies_port_and_rejects_bad_config():
    assert isinstance(CosignCliVerifier("cosign", {}), SignatureVerifier)
    with pytest.raises(ValueError):
        CosignCliVerifier("cosign", {}, timeout_seconds=0)


def test_cosign_error_mapping_with_fake_subprocess(monkeypatch):
    calls = []
    outcome = {"rc": 0}

    def fake_run(args, **kw):
        calls.append((args, kw))
        if isinstance(outcome["rc"], BaseException):
            raise outcome["rc"]
        return subprocess.CompletedProcess(args, outcome["rc"])

    monkeypatch.setattr(trust_adapters.subprocess, "run", fake_run)
    monkeypatch.setenv("COSIGN_PASSWORD", "must-not-leak")
    v = CosignCliVerifier("cosign", {"k": "k.pub"}, timeout_seconds=3)
    sig = base64.b64encode(b"sig").decode()
    assert v.verify("k", b"data", sig) is True
    args, kw = calls[-1]
    assert isinstance(args, list) and kw["shell"] is False and kw["timeout"] == 3
    assert "COSIGN_PASSWORD" not in kw["env"]
    for bad in (1, 2, 127):
        outcome["rc"] = bad
        assert v.verify("k", b"data", sig) is False
    for exc in (subprocess.TimeoutExpired("cosign", 3), FileNotFoundError(), PermissionError(),
                RuntimeError("boom")):
        outcome["rc"] = exc
        assert v.verify("k", b"data", sig) is False


@pytest.mark.parametrize("sig", ["", "   ", "not base64 !!", "A" * 9000, None, 123, b"x"])
def test_cosign_rejects_malformed_signature_without_running(monkeypatch, sig):
    def boom(*a, **k):
        raise AssertionError("cosign must not run for a malformed signature")
    monkeypatch.setattr(trust_adapters.subprocess, "run", boom)
    assert CosignCliVerifier("cosign", {"k": "k.pub"}).verify("k", b"d", sig) is False


def test_cosign_unknown_key_and_missing_binary_fail_closed(tmp_path):
    sig = base64.b64encode(b"sig").decode()
    assert CosignCliVerifier("cosign", {"k": "k.pub"}).verify("other", b"d", sig) is False
    missing = tmp_path / "no-such-cosign.exe"
    assert CosignCliVerifier(missing, {"k": "k.pub"}).verify("k", b"d", sig) is False


# --- Vault unit tests against a local stdlib HTTP stub ----------------------------------
class _Stub(BaseHTTPRequestHandler):
    mode = "ok"
    seen: list = []

    def log_message(self, *a):  # silence
        pass

    def do_GET(self):
        type(self).seen.append((self.path, self.headers.get("X-Vault-Token")))
        m = type(self).mode
        if m == "redirect":
            self.send_response(307)
            self.send_header("Location", "http://127.0.0.1:1/steal")
            self.end_headers()
            return
        code, body = {
            "ok": (200, {"data": {"data": {"value": "s3cr3t-val", "user": "bob", "n": 5}}}),
            "forbidden": (403, {"errors": ["permission denied"]}),
            "missing": (404, {"errors": []}),
            "error": (500, {"errors": ["boom"]}),
            "badjson": (200, "not-json"),
            "noshape": (200, {"data": {}}),
        }[m]
        raw = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest.fixture()
def stub():
    srv = HTTPServer(("127.0.0.1", 0), _Stub)
    _Stub.mode, _Stub.seen = "ok", []
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()
    srv.server_close()


def test_vault_unit_happy_path_and_request_shape(stub):
    s = VaultSecretStore(stub, "tok-123")
    assert isinstance(s, SecretStore)
    v = s.get("app/db", principal="svc:api")
    assert isinstance(v, SecretValue) and v.reveal() == "s3cr3t-val" and "s3cr3t" not in repr(v)
    assert s.get("app/db#user", principal="svc:api").reveal() == "bob"
    assert _Stub.seen[0] == ("/v1/secret/data/app/db", "tok-123")


@pytest.mark.parametrize("mode", ["forbidden", "missing", "error", "badjson", "noshape",
                                  "redirect"])
def test_vault_unit_every_failure_is_secretstoreerror_without_leaks(stub, mode):
    _Stub.mode = mode
    s = VaultSecretStore(stub, "tok-XYZ")
    with pytest.raises(SecretStoreError) as ei:
        s.get("app/db", principal="svc:api")
    text = repr(ei.value) + str(ei.value)
    assert "tok-XYZ" not in text and "s3cr3t" not in text
    assert ei.value.__cause__ is None


def test_vault_unit_redirect_not_followed_and_non_string_field_denied(stub):
    _Stub.mode = "redirect"
    with pytest.raises(SecretStoreError):
        VaultSecretStore(stub, "t").get("a/b", principal="svc:x")
    assert len(_Stub.seen) == 1  # no second request to the redirect target
    _Stub.mode = "ok"
    with pytest.raises(SecretStoreError):
        VaultSecretStore(stub, "t").get("a/b#n", principal="svc:x")  # int, not str


@pytest.mark.parametrize("path", ["", "../etc", "a/../b", "/abs", "a b", "a?x=1", "a#", "a#b c"])
def test_vault_unit_rejects_unsafe_paths_without_network(path):
    s = VaultSecretStore("http://127.0.0.1:1", "t")  # nothing listens; must fail before I/O
    with pytest.raises(SecretStoreError):
        s.get(path, principal="svc:x")


def test_vault_unit_constructor_validation_and_repr(monkeypatch):
    monkeypatch.delenv("VAULT_TOKEN", raising=False)
    for bad in ("ftp://h", "http://vault.example.com:8200", "http://u:p@127.0.0.1:1",
                "https://h/?x=1", "nohost", "http://"):
        with pytest.raises(ValueError):
            VaultSecretStore(bad, "t")
    with pytest.raises(ValueError):
        VaultSecretStore("http://127.0.0.1:1")  # no token anywhere
    VaultSecretStore("https://vault.example.com:8200", "t")  # https any host is allowed
    monkeypatch.setenv("VAULT_TOKEN", "from-env")
    assert "from-env" not in repr(VaultSecretStore("http://127.0.0.1:1"))
    assert "tok-secret" not in repr(VaultSecretStore("http://127.0.0.1:1", "tok-secret"))


def test_vault_unit_server_down_and_timeout_fail_closed():
    port = _free_port()
    with pytest.raises(SecretStoreError):
        VaultSecretStore(f"http://127.0.0.1:{port}", "t", timeout_seconds=1).get(
            "a/b", principal="svc:x")


# ============================ integration: REAL cosign =====================================
@pytest.fixture(scope="module")
def keys(tmp_path_factory):
    d = tmp_path_factory.mktemp("cosign-keys")
    env = {**os.environ, "COSIGN_PASSWORD": "it-" + os.urandom(8).hex()}
    for name in ("a", "b"):
        sub = d / name
        sub.mkdir()
        subprocess.run([COSIGN, "generate-key-pair"], cwd=sub, env=env, check=True,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=120)
    return {"dir": d, "env": env}


def _sign(keys, name: str, payload: bytes) -> str:
    d = keys["dir"] / name
    f = d / "payload.bin"
    f.write_bytes(payload)
    sig = d / "payload.sig"
    sig.unlink(missing_ok=True)
    subprocess.run([COSIGN, "sign-blob", "--key", "cosign.key", "--new-bundle-format=false",
                    "--use-signing-config=false", "--tlog-upload=false", "--yes",
                    "--output-signature", "payload.sig", "payload.bin"],
                   cwd=d, env=keys["env"], check=True, stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
    return sig.read_text().strip()


def _verifier(keys, **kw):
    kw.setdefault("insecure_ignore_tlog", True)  # offline: no Rekor (documented caveat)
    return CosignCliVerifier(COSIGN, {"a": keys["dir"] / "a" / "cosign.pub",
                                      "b": keys["dir"] / "b" / "cosign.pub"}, **kw)


@needs_cosign
def test_cosign_valid_signature_accepted(keys):
    sig = _sign(keys, "a", b"release-1")
    assert _verifier(keys).verify("a", b"release-1", sig) is True


@needs_cosign
def test_cosign_tampered_payload_rejected(keys):
    sig = _sign(keys, "a", b"release-1")
    assert _verifier(keys).verify("a", b"release-1 ", sig) is False
    assert _verifier(keys).verify("a", b"release-2", sig) is False


@needs_cosign
def test_cosign_wrong_key_rejected(keys):
    sig = _sign(keys, "a", b"release-1")
    assert _verifier(keys).verify("b", b"release-1", sig) is False


@needs_cosign
def test_cosign_garbage_or_missing_signature_rejected(keys):
    v = _verifier(keys)
    good = _sign(keys, "a", b"release-1")
    forged = base64.b64encode(b"\x00" * 70).decode()
    for sig in ("", "garbage!!", forged, good[:-6] + "AAAAAA"):
        assert v.verify("a", b"release-1", sig) is False
    assert v.verify("nope", b"release-1", good) is False


@needs_cosign
def test_cosign_without_offline_flag_denies_bare_signature(keys):
    """Default (tlog required): a static-key signature with no Rekor entry is NOT accepted."""
    sig = _sign(keys, "a", b"release-1")
    v = _verifier(keys, insecure_ignore_tlog=False, timeout_seconds=30)
    assert v.verify("a", b"release-1", sig) is False


@needs_cosign
def test_cosign_missing_binary_fail_closed(keys, tmp_path):
    sig = _sign(keys, "a", b"release-1")
    v = CosignCliVerifier(tmp_path / "gone.exe", {"a": keys["dir"] / "a" / "cosign.pub"},
                          insecure_ignore_tlog=True)
    assert v.verify("a", b"release-1", sig) is False


@needs_cosign
def test_cosign_timeout_fail_closed(keys):
    sig = _sign(keys, "a", b"release-1")
    assert _verifier(keys, timeout_seconds=0.001).verify("a", b"release-1", sig) is False


# --- end-to-end staged deploy gate with real cosign -------------------------------------
def _cosign_attestation(keys, digest, name="a", prov=None, sbom=None):
    prov = prov or Provenance("builder:ci", "refs/heads/main", "c0ffee", digest)
    sbom = sbom or Sbom(digest, SBOM_BYTES, sha256_digest(SBOM_BYTES))
    sig = _sign(keys, name, attestation_payload(digest, prov, sbom))
    return ArtifactAttestation(digest, name, sig, prov, sbom)


def _gate(keys):
    target = InMemoryDeployTarget()
    pipe = DeploymentPipeline(
        verifier=AttestationChecker(_verifier(keys), POLICY), target=target,
        clock=lambda: NOW, verifier_timeout_seconds=60.0)
    return pipe, target


def _req(stage, digest, att):
    return DeployRequest(stage, digest, att, author="user:alice", approver="user:bob")


@needs_cosign
def test_e2e_gate_promotes_cosign_signed_artifact_through_all_stages(keys):
    d = "sha256:" + "a" * 64
    att = _cosign_attestation(keys, d)
    pipe, target = _gate(keys)
    for stage in ("staging", "canary", "prod"):
        assert pipe.deploy(_req(stage, d, att)).allowed, stage
    assert target.current == {"staging": d, "canary": d, "prod": d}


@needs_cosign
def test_e2e_gate_blocks_tampered_artifact_at_every_stage(keys):
    d = "sha256:" + "a" * 64
    att = _cosign_attestation(keys, d)
    pipe, target = _gate(keys)
    other = "sha256:" + "b" * 64
    # attestation signed for digest d replayed on another digest
    assert not pipe.deploy(_req("staging", other, att)).allowed
    # provenance tampered after signing (signature no longer covers the payload)
    tampered = replace(att, provenance=replace(att.provenance, source_ref="refs/heads/evil"))
    assert not pipe.deploy(_req("staging", d, tampered)).allowed
    # SBOM digest tampered
    bad_sbom = replace(att, sbom=replace(att.sbom, digest="sha256:" + "0" * 64))
    assert not pipe.deploy(_req("staging", d, bad_sbom)).allowed
    # signature from a different (untrusted-for-this-key-id) key
    other_sig = _cosign_attestation(keys, d, name="b")
    assert not pipe.deploy(_req("staging", d, replace(other_sig, key_id="a"))).allowed
    # unsigned
    assert not pipe.deploy(_req("staging", d, replace(att, signature=""))).allowed
    assert target.current == {}


@needs_cosign
def test_e2e_gate_denies_when_cosign_binary_missing(keys, tmp_path):
    d = "sha256:" + "a" * 64
    att = _cosign_attestation(keys, d)
    v = CosignCliVerifier(tmp_path / "gone.exe", {"a": keys["dir"] / "a" / "cosign.pub"},
                          insecure_ignore_tlog=True)
    target = InMemoryDeployTarget()
    pipe = DeploymentPipeline(verifier=AttestationChecker(v, POLICY), target=target,
                              clock=lambda: NOW)
    assert not pipe.deploy(_req("staging", d, att)).allowed
    assert target.current == {}


# ============================ integration: REAL Vault (dev) ================================
def _vault_put(path: str, data: dict) -> None:
    req = urllib.request.Request(
        f"{VAULT_ADDR}/v1/secret/data/{path}", method="PUT",
        data=json.dumps({"data": data}).encode(),
        headers={"X-Vault-Token": VAULT_TOKEN, "Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=10) as r:
        assert r.status in (200, 204)


@pytest.fixture(scope="module")
def seeded():
    tag = os.urandom(4).hex()
    value = "it-secret-" + os.urandom(6).hex()
    _vault_put(f"aurora-it/{tag}/db", {"value": value, "user": "svc"})
    return {"path": f"aurora-it/{tag}/db", "value": value, "tag": tag}


@needs_vault
def test_vault_reads_existing_secret(seeded):
    s = VaultSecretStore(VAULT_ADDR, VAULT_TOKEN)
    got = s.get(seeded["path"], principal="svc:api")
    assert got.reveal() == seeded["value"]
    assert seeded["value"] not in repr(got) + str(got)
    assert s.get(seeded["path"] + "#user", principal="svc:api").reveal() == "svc"


@needs_vault
def test_vault_missing_secret_denied(seeded):
    s = VaultSecretStore(VAULT_ADDR, VAULT_TOKEN)
    with pytest.raises(SecretStoreError):
        s.get(f"aurora-it/{seeded['tag']}/does-not-exist", principal="svc:api")
    with pytest.raises(SecretStoreError):
        s.get(seeded["path"] + "#nofield", principal="svc:api")


@needs_vault
def test_vault_wrong_token_403_fail_closed(seeded):
    s = VaultSecretStore(VAULT_ADDR, "hvs.definitely-not-a-valid-token")
    with pytest.raises(SecretStoreError) as ei:
        s.get(seeded["path"], principal="svc:api")
    assert "definitely-not" not in str(ei.value) and seeded["value"] not in str(ei.value)


@needs_vault
def test_vault_down_fail_closed(seeded):
    s = VaultSecretStore(f"http://127.0.0.1:{_free_port()}", VAULT_TOKEN, timeout_seconds=2)
    with pytest.raises(SecretStoreError):
        s.get(seeded["path"], principal="svc:api")
