# AURORA Phase 3 — Trusted Verification & Control Plane (TVCP)

## Purpose and trust boundary

TVCP is an independent verification boundary. Agents may propose or create artifacts, but they do not set verification results, change the deployment policy, provide signing trust anchors, or authorize production deployment. TVCP makes a decision only; deployment credentials and deployment execution remain outside this component.

## Implemented in 0.3.0

- Deterministic SHA-256 digesting for files and directory trees. Volatile caches, VCS metadata, virtual environments, and `node_modules` are excluded.
- Independent command execution for Ruff, Pytest, pip-audit, and Semgrep. Missing commands, non-zero exits, and timeouts are failures.
- Deployment policy validation requiring `default: deny`, all mandatory checks, and signature verification.
- Signature verification is fail-closed and requires an explicitly configured trusted verifier command (`AURORA_SIGNATURE_VERIFY_COMMAND`). The command is invoked without a shell and receives the artifact path as its final argument. This project does not create signing keys or claim that an artifact is signed.
- A JSONL audit log with a SHA-256 hash chain and tamper detection.
- A CLI at `scripts/tvcp_verify.py`; exit code 0 means the gate allowed the candidate, while 1 means verification or promotion was denied.

## Required checks

`static_analysis`, `tests`, `dependency_scan`, `security_scan`, `architecture_policy`, and `artifact_integrity` are mandatory. Every check must explicitly return success. Signature verification must also succeed. No missing evidence is interpreted as success.

## Run

From `aurora/` with development dependencies installed:

```bash
pip install -e '.[dev]'
ruff check .
pytest -q
pip-audit
semgrep scan --config auto .
```

Configure an organization-approved signature verifier command before expecting a positive promotion decision:

```bash
export AURORA_SIGNATURE_VERIFY_COMMAND='your-trusted-verifier --verify'
python scripts/tvcp_verify.py . --audit-log .aurora/tvcp-audit.jsonl
```

The example command is a configuration interface, not a bundled signing implementation. Do not point it at an untrusted script. Use a verifier whose trust roots and configuration are managed outside the agent workspace.

## Limitations and next hardening steps

This phase provides a local verification runner and decision gate. It does not yet provision Cosign keys, manage OPA policy bundles, run container/image scans, isolate untrusted test execution, or deploy artifacts. CI should pin tool versions and execute verification in an isolated runner. Production promotion must remain a separate human/CI-controlled workflow.
