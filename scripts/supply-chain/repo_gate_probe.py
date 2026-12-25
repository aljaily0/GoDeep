"""Probe the repository deploy gate (aurora.trust_deploy + trust_adapters) with a REAL cosign binary.

Runs inside a Linux container: ``repo_gate_probe.py <cosign-binary> <keys-dir> <image-digest>``.
``keys-dir`` holds trusted/cosign.{key,pub} and other/cosign.pub (throw-away test keys);
COSIGN_PASSWORD comes from the environment. Exit 0 = every case behaved fail closed.
"""
import base64
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from aurora.trust_adapters import CosignCliVerifier
from aurora.trust_deploy import (ArtifactAttestation, AttestationChecker, AttestationPolicy,
                                 DeploymentPipeline, DeployRequest, InMemoryDeployTarget,
                                 Provenance, Sbom, attestation_payload, sha256_digest)

binary, keys, digest = sys.argv[1], Path(sys.argv[2]), sys.argv[3]
other_digest = "sha256:" + "0" * 64


def sign_blob(payload: bytes) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        blob, sig = Path(tmp, "payload"), Path(tmp, "sig")
        blob.write_bytes(payload)
        subprocess.run([binary, "sign-blob", "--key", str(keys / "trusted/cosign.key"),
                        "--tlog-upload=false", "--yes", "--output-signature", str(sig), str(blob)],
                       check=True, capture_output=True, timeout=60)
        return sig.read_text().strip()


content = b'{"probe": "sbom"}'
prov = Provenance("probe-builder", "refs/heads/probe", "0" * 40, digest)
sbom = Sbom(digest, content, sha256_digest(content))
signature = sign_blob(attestation_payload(digest, prov, sbom))
good = ArtifactAttestation(digest, "k", signature, prov, sbom)
forged = ArtifactAttestation(digest, "k", base64.b64encode(b"not-a-signature").decode(), prov, sbom)
policy = AttestationPolicy(frozenset({"probe-builder"}), frozenset({"refs/heads/probe"}))

unexpected = []


def case(name, attestation, expected_digest, want_allowed, *, pub="trusted", cosign=binary, **options):
    options.setdefault("insecure_ignore_tlog", True)
    verifier = CosignCliVerifier(cosign, {"k": keys / pub / "cosign.pub"}, **options)
    target = InMemoryDeployTarget()
    result = DeploymentPipeline(verifier=AttestationChecker(verifier, policy), target=target,
                                verifier_timeout_seconds=60).deploy(
        DeployRequest("staging", expected_digest, attestation, "alice", "bob"))
    ok = result.allowed is want_allowed and bool(target.calls) is want_allowed
    if not ok:
        unexpected.append(name)
    print(f"{name}: allowed={result.allowed} deployed={bool(target.calls)} "
          f"{'as-expected' if ok else 'UNEXPECTED'} {'; '.join(result.reasons)}")


case("signed", good, digest, True)
case("unsigned", None, digest, False)
case("wrong-key", good, digest, False, pub="other")
case("forged-signature", forged, digest, False)
case("different-digest", good, other_digest, False)
case("missing-cosign-binary", good, digest, False, cosign="/nonexistent/cosign")
case("tlog-required-default", good, digest, False, insecure_ignore_tlog=False)
case("signed-without-legacy-flag", good, digest, True, legacy_signature_flags=False)
print("unexpected:", unexpected)
sys.exit(1 if unexpected else 0)
