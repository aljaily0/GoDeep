# Phase 7 - Trust & Deployment (kernel part)

Module: `aurora/trust_deploy.py` (logic, ports, fakes), `aurora/trust_adapters.py`
(Cosign + Vault adapters, integration-tested locally; Kubernetes still a stub). Tests:
`tests/test_trust_deploy.py`, `tests/test_trust_adapters_integration.py`. No existing module was modified, no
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

## Real adapters (`trust_adapters.py`) - locally integration-tested
Opt-in wiring; nothing imports them by default. No new dependency (stdlib `subprocess`/`urllib`).

**`CosignCliVerifier`** (`SignatureVerifier`): `cosign verify-blob --key <pub> --signature <sig>`
with a list of args, no shell, timeout, stdin closed, `COSIGN_PASSWORD`/`VAULT_TOKEN` stripped
from the child env. Exit 0 => True; unknown key id, malformed/oversized signature, missing
binary, timeout, any OSError or non-zero exit => False.
- Tested against **cosign v3.1.7** (`cosign-windows-amd64.exe`, SHA-256
  `be12bfd0f59136ea1c044edbca976a15b448a931239c58e020edc90dd6721695`, matched against the
  release's `cosign_checksums.txt`). Throw-away key pairs from `cosign generate-key-pair`
  in a temp dir; keys never in the repo.
- cosign 3.x needs `--new-bundle-format=false` for a detached `--signature` (default here,
  `legacy_signature_flags=False` for 2.x). Those flags are deprecated upstream; moving to the
  bundle format is future work.
- **Offline / tlog caveat.** Without network there is no Rekor inclusion proof, so a real run
  needs `--insecure-ignore-tlog=true` (`insecure_ignore_tlog=True`, OFF by default and an
  explicit opt-in). Meaning: the signature is cryptographically valid for that public key, but
  there is NO transparency-log evidence it was published; a stolen signing key can mint
  signatures nobody else can detect. A test proves the default (tlog required) denies a bare
  static-key signature.

**`VaultSecretStore`** (`SecretStore`): KV v2 `GET /v1/<mount>/data/<path>`, token auth,
`path#field` selects a key (default `value`), timeouts, no redirects, proxies bypassed, plain
http only for loopback (https required otherwise, optional `ssl_context`), response size cap,
strict path/field validation. Every failure raises `SecretStoreError` with a generic message
(no token/body/value, no exception chain). `principal` is only validated: access control is
the Vault policy of the token (one token per service).
- Tested against **hashicorp/vault 1.19.5** (Vault v1.19.5, pulled as
  `public.ecr.aws/hashicorp/vault:1.19.5`, HashiCorp's ECR Public mirror; Docker Hub blobs
  returned 403 behind the local proxy) in DEV mode (container `aurora-vault-it`, loopback
  port, random root token per run, in-memory, plain HTTP): read existing secret, missing
  secret/field, wrong token (403), server down.

**End-to-end gate**: `DeploymentPipeline` + `AttestationChecker` + `CosignCliVerifier` with
real cosign signatures: valid artifact passes staging/canary/prod; replayed-on-other-digest,
tampered provenance, tampered SBOM digest, other-key signature, unsigned and missing-binary are
all denied and nothing is deployed.

Run (integration tests skip with a clear reason when the env vars are absent):
```
AURORA_IT_COSIGN=<path to cosign>  AURORA_IT_VAULT_ADDR=http://127.0.0.1:<port>
AURORA_IT_VAULT_TOKEN=<dev root token>   # never commit
.venv/Scripts/python -m pytest -q aurora/tests/test_trust_adapters_integration.py \
  -p no:cacheprovider --rootdir aurora -c aurora/pyproject.toml
docker run -d --name aurora-vault-it -p 127.0.0.1:<port>:8200 \
  -e VAULT_DEV_ROOT_TOKEN_ID=<random hex, no 'hvs.' prefix> public.ecr.aws/hashicorp/vault:1.19.5 server -dev -dev-listen-address=0.0.0.0:8200
```

## Still a stub
`KubernetesDeployTarget` (refuses to run; no cluster was available).

## Not done
- Cosign keyless (Fulcio/OIDC identities), Rekor transparency-log verification (tests run with
  the tlog check explicitly disabled), real SLSA attestations from CI, SBOM generation, OPA
  bundle signing in the build pipeline (only the verification side).
- Vault auth methods other than a static token (AppRole/Kubernetes/JWT), production Vault TLS
  and HA/raft, token renewal/lease handling, trust-root custody, key ceremony, key rotation.
- Trust plane as a separate deployable with its own DB role/identity (backend/ha scope).
- Real deploy adapters (Kubernetes); durable (PostgreSQL) evidence/ledger store; PITR drill against a real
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
