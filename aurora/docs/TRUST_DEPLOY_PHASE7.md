# Phase 7 - Trust & Deployment (kernel part)

Module: `aurora/trust_deploy.py` (logic, ports, fakes), `aurora/trust_adapters.py`
(UNTESTED stubs). Tests: `tests/test_trust_deploy.py`. No existing module was modified, no
dependency added, no JSON schema changed (plain dataclasses, not contract models).

## Done (real logic, tested in-process)
- **Attestation verification** (`AttestationChecker`): signature, SLSA-style provenance
  (trusted builder id, allowed source ref, subject digest binding), SBOM presence, SBOM
  subject binding and content-digest check. Missing attestation, empty signature, wrong
  digest, revoked key, malformed digest are all denials.
- **Fail closed** (`FailClosedVerifier`): verifier exception, timeout, or a non-outcome
  return value denies. Verification runs on every stage and cannot be skipped by break-glass.
- **Deploy gate** (`DeploymentPipeline`): staging -> canary -> prod order bound to the exact
  digest; unsigned/tampered/unverified denied at each stage; separation of duties (approver
  must differ from author, normalised via `normalize_principal`; agents cannot author/approve);
  optional signed policy bundle must verify.
- **Break-glass**: replaces only the approver and stage-order requirements. Grant must have a
  substantive reason, be timezone-aware, within `break_glass_max_seconds` (default 1 h),
  currently valid, cover the stage, be granted by a non-agent who is not the author, and is
  single-use per (grant, stage) via the `DecisionLedgerStore`. Use and denial are both written
  to the evidence chain.
- **Rollback**: to the previous release of a stage, after re-verifying that release's stored
  attestation (denied if revoked key or verifier down); records `rollback_completed`.
- **ReleaseController integration** (`release_via_controller`): the existing controller keeps
  canary health evaluation, approval, rollback and audit; its deploy/promote callbacks go
  through the gate so canary and prod each re-verify. Break-glass is deliberately not
  supported on this path (use `deploy` directly).
- **Secrets port**: `SecretStore` protocol, `InMemorySecretStore` (deny-by-default ACL,
  access log without values), `SecretValue` redacts in repr/str/JSON evidence.
- **DR restore evidence**: `RestoreDrillEvidence` + `verify_restore_evidence` (required
  fields, restore target != source, RPO/RTO bounds, timeline, matching checksums, reviewer !=
  performer) and `RestoreEvidenceRecorder` which records accepted and rejected drills in the
  hash-chained `TrustEvidenceLog` and consumes accepted drill ids in the decision ledger
  (no double recording).

## Fake / test-grade (be clear about what it is)
- `HmacTestSigner` is a **symmetric HMAC-SHA256** stand-in. aurora has no asymmetric-crypto
  dependency, so this is not Cosign/sigstore, has no public verifiability, and anyone holding
  the key can forge. It proves the gate logic, not production signing.
- `InMemoryDeployTarget`, `InMemorySecretStore`, `TrustEvidenceLog` (in-memory, process-local;
  not durable, though it can be mirrored into the file-based `AuditLog` by the caller).

## UNTESTED stubs (not wired, refuse to run)
`CosignCliVerifier`, `VaultSecretStore`, `KubernetesDeployTarget` in `trust_adapters.py`.

## Not done
- Real Cosign keyless/key verification, Rekor transparency log, real SLSA attestations from CI,
  SBOM generation, OPA bundle signing in the build pipeline (only the verification side).
- Vault integration, trust-root custody, key ceremony, key rotation procedure.
- Trust plane as a separate deployable with its own DB role/identity (backend/ha scope).
- Real deploy adapters; durable (PostgreSQL) evidence/ledger store; PITR drill against a real
  database; rollback drill against real infrastructure.
- Break-glass via the ReleaseController path; per-tenant scoping of gate state.
- Phase 8 items are untouched.

## Tests
```
.venv/Scripts/python -m pytest -q aurora/tests/test_trust_deploy.py aurora/tests/test_release.py \
  -p no:cacheprovider --rootdir aurora -c aurora/pyproject.toml
```
Result: 50 passed (test_trust_deploy.py plus the unchanged test_release.py). Covers tampered,
unsigned, verifier down/timeout/garbage, SoD, break-glass audit/expiry/single-use, rollback
drill, policy bundle, controller path, secrets redaction, evidence chaining and tampering.
