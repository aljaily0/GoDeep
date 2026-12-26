# Supply-chain evidence (Phase 7, section 11)

Executed 2026-12-25 on a local Docker Desktop host (linux/amd64). Signing used **throw-away test
keys** and a **temporary loopback registry** that was removed afterwards. Nothing was published and
no transparency log was used, so no persistent signature exists for these images.

**Outcome:** SBOM, scan, sign/verify and negative cases executed for all three images.
**The vulnerability gate FAILS** (fixable CRITICAL findings in frontend and engineering-worker), and
the repository does not enforce image signatures at deploy time.

## Tooling

- `scripts/supply-chain/supply_chain_check.sh <output-dir-outside-repo> [image ...]`,
  `STAGES="sbom scan sign"`. Exit 1 = integrity/verification failure, 2 = fixable CRITICAL CVEs.
  Stages were run one at a time with `MEM=1g`.
- `scripts/supply-chain/repo_gate_probe.py <cosign> <keys-dir> <digest>`: drives the repository gate.
- syft v1.18.1, trivy 0.58.1, cosign v2.4.1, registry:2; scanner tool refs are digest-pinned in the
  script (`registry:2` is referenced by tag).

## Images and SBOM (SPDX-2.3 and syft JSON)

| Image | Digest | syft packages |
|---|---|---|
| aurora-p7-backend:latest | `sha256:aeb48eecbd38b6bcdafbe6c9a097a1c1570658c5479e284e39acc7fda1b3bb13` | 177 (116 deb, 54 python, 6 dotnet, 1 binary) |
| aurora-p7-frontend:latest | `sha256:51a5fb5bfa938ec455b2c11696d8ee82a2d8b2039725c1eff712d7bfb73d8ddb` | 352 (333 npm, 18 apk, 1 binary) |
| aurora/engineering-worker:p7-dev | `sha256:9884ef0a153275c2adaaf71c581998ca9c0934a2a610f6dca660f5e296c43ac9` | 185 (122 deb, 54 python, 6 dotnet, 2 go-module, 1 binary) |

## Vulnerabilities (trivy; counts are package/CVE findings, DB downloaded on the run date)

| Image (base OS) | CRITICAL (with fix) | HIGH (with fix) | MEDIUM | LOW | UNKNOWN |
|---|---|---|---|---|---|
| backend (Debian 12.15) | 2 (0) | 94 (3) | 209 | 132 | 22 |
| frontend (Alpine 3.23.4) | 5 (5) | 68 (67) | 62 | 50 | 0 |
| engineering-worker (Debian 12.15) | 3 (1) | 134 (32) | 271 | 170 | 22 |

### CRITICAL

| Image | Package (installed) | ID | Fixed in |
|---|---|---|---|
| backend, worker | libsqlite3-0 3.40.1-2+deb12u2 | CVE-2025-7458 | none (affected) |
| backend, worker | zlib1g 1:1.2.13.dfsg-1+deb12u1 | CVE-2023-45853 | none (will_not_fix) |
| worker (`usr/local/bin/docker`) | Go stdlib 1.22.11 | CVE-2025-68121 | 1.24.13 / 1.25.7 |
| frontend (app) | next 14.2.35 | CVE-2026-75604, GHSA-2xp9-vwfh-vxw4 | 15.5.24 / 16.3.3 |
| frontend (app) | next 14.2.35 | GHSA-2464-fhr4-w9xw | 15.5.28 / 16.4.1 |
| frontend (bundled npm CLI) | cross-spawn 7.0.3 | CVE-2026-137199 | 7.1.0 |
| frontend (bundled npm CLI) | tar 6.2.1 | CVE-2026-59873 | 7.5.19 |

### Top HIGH groups

- backend/worker: MIT krb5 libraries (17 CVEs on each of 4 packages, no fix);
  libsqlite3-0 (7, no fix); `cryptography` 46.0.7 (3, fixed by 50.0.0).
- worker: Go stdlib 1.22.11 in the Docker CLI binary (most of its fixable HIGHs); libcurl, git (no fix).
- frontend: tar 6.2.1 (12, npm CLI), next 14.2.35 (app), openssl/busybox/musl (fixes in Alpine).

Frontend by location (CRITICAL/HIGH): app 3/11, bundled npm CLI 2/37, OS packages 0/20.

Remediation candidates (not applied, not verified): remove the npm CLI from the frontend runtime
stage; rebuild on a newer Alpine base; upgrade `next` (major version) and `cryptography`; use a
newer Docker CLI in the worker.

## Signing and verification (all three images)

| Check | Expected | Result (exit code) |
|---|---|---|
| Local image ID = pushed digest = sha256 of manifest served by registry | equal | PASS x3 |
| `aurora-p7-backend-1` runs the signed digest | equal | PASS (frontend and worker containers: not checked) |
| `cosign sign` by digest, `verify` with right key | accept | PASS x3 (0) |
| SPDX SBOM attestation, `verify-attestation` | accept | PASS x3 (0) |
| Wrong public key | reject | PASS x3 (12, invalid signature) |
| Wrong key on SBOM attestation | reject | PASS x3 (1) |
| Modified image (added label), by digest | reject | PASS x3 (10, no signatures found) |
| Modified image pushed over the signed tag | reject | PASS x3 (10) |
| Genuine signature copied onto the modified digest | reject | PASS x3 (12, invalid or missing digest in claim) |
| Unsigned image in a separate repository | reject | PASS x3 (10) |
| Genuine digest still verifies afterwards | accept | PASS x3 (0) |

`--insecure-ignore-tlog=true` / `--tlog-upload=false` were used: there is no transparency-log
evidence, so this proves key-based integrity only.

## Repository deploy gate (`repo_gate_probe.py`, real cosign v2.4.1, no network)

For each of the three digests, `DeploymentPipeline` + `CosignCliVerifier` allowed a correctly signed
attestation (with and without the legacy bundle flag) and denied, without calling the deploy target
(exit 0, no unexpected case): unsigned, wrong key, forged signature, different digest, missing cosign
binary, and the default "tlog required" mode. Deploy target was in-memory; only `staging` was probed.

## Defects and gaps (reported, not fixed)

1. **Gate not wired:** no production caller of `DeploymentPipeline` or `CosignCliVerifier` found in
   `backend/`, `aurora/` or `scripts/`. Deploy targets are in-memory or a refusing Kubernetes stub.
2. **No enforcement at start:** compose files build or run images by tag without verifying any
   signature, so an unsigned or substituted image would start.
3. The gate verifies a signed attestation blob naming a digest; it does not verify the registry image
   signature or that the artifact with that digest exists.
4. Diagnostics: a missing cosign binary and missing tlog evidence are both reported as
   "tampered, wrong or revoked key".
5. No SBOM generation, image scan or signing step found in `.github/workflows/`.
6. `trust_adapters.py` refers to `docs/TRUST_DEPLOY_PHASE7.md`, which does not exist.

## Not executed

Keyless/Fulcio signing, Rekor, KMS or Vault-held keys, admission enforcement in a cluster, canary and
prod stages of the gate, signing of the other `aurora-p7-*` service images, secret or licence scans.

## Operational note

`timeout` around `docker run` does not stop the container. The script names every tool container and
removes it on failure. `docker info` hangs on this host; do not use it in automation here. The script
stops but does not delete the registry container or the `aurora-p7-registry-trivycache` volume:
`docker rm -v aurora-p7-registry && docker volume rm aurora-p7-registry-trivycache`.

## Addendum: frontend remediation (owner-approved Next.js upgrade, 2026-12-25)

| Frontend image | CRITICAL | HIGH | Notes |
|---|---|---|---|
| Next 14.2.35 (scan above) | 5 | 68 | 3 critical in `next`, 2 in the npm bundled with the base image |
| Next 15.5.29 | 2 | 59 | 0 `next` findings; the remaining critical were `cross-spawn` and `tar` inside the bundled npm |
| Next 15.5.29 + npm/corepack removed from the runtime stage (final) | **0** | **22** | 20 Alpine base packages (busybox, libcrypto3/libssl3, musl, ssl_client, zlib) + 2 `postcss` 8.4.31 (pinned exactly by Next) |

- Changes: `frontend/package.json` and `package-lock.json` (`next` 15.5.29, React 18 kept: Next 15 supports React 18).
  `frontend/Dockerfile` removes npm and corepack from the runtime image and fails closed when no `@next/swc-*`
  platform package was installed. Without that check, npm silently skips a failed optional download and `next build`
  then fetches the compiler over the network.
- Verification:
  - isolated copy: `tsc --noEmit` OK, vitest 271/271, `next build` 20/20 pages;
  - container: healthy, runs as non-root, pages return 200, `next` 15.5.29, npm absent.
- Scanner: trivy 0.58.1, same DB snapshot. Remaining items need a base-image digest bump (Alpine) or a Next release
  that unpins `postcss`. Neither was applied: both are separate changes.
