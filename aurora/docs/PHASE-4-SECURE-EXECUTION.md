# Phase 4 — Secure Execution & CI Verification (0.4.0)

## Delivered

- `aurora.execution.DockerSandboxRunner` runs an explicit argv (never a shell string)
  in a digest-pinned container with no network, read-only root filesystem, dropped
  Linux capabilities, `no-new-privileges`, non-root UID, PID/memory/CPU limits and a
  bounded output capture.
- `HumanApprovalGate` requires an external trusted signature verifier and binds the
  approval to the exact artifact SHA-256, protected action, approver and validity
  interval. Missing, expired, mismatched or untrusted approvals are denied.
- `approval_payload` defines canonical JSON bytes for the external approval-signing
  service. `approval_fingerprint` is an audit correlation hash, not a signature.
- `.github/workflows/aurora-control-plane.yml` runs tests, Ruff, pip-audit, Semgrep
  and a local container build on AURORA changes. It has read-only repository
  permissions and does not publish or deploy.
- The deployment policy now explicitly requires human approval for staging and
  production deployment actions.

## Security boundary and limitations

This phase provides a constrained Docker execution adapter, not a claim of a
complete hostile-code sandbox. The Docker daemon, host kernel, registry and
digest-pinned image are trusted dependencies. For untrusted or multi-tenant code,
operate Docker under a dedicated low-privilege worker and add a hardened runtime
such as gVisor or Kata Containers, host-level quotas, workspace lifecycle cleanup,
and external secrets isolation. Do not mount the Docker socket into agent containers.

The approval gate does not create identities, store signing keys or trust a
self-asserted `approved=true` flag. Production use must supply a real signature
verification callback backed by an independently administered trust anchor and
must protect approval issuance and audit retention. No deployment action is
performed by this package.

The CI workflow is a verification pipeline only. It deliberately does not push
images, access production credentials or deploy. Configure protected GitHub
Environments with required reviewers before adding a deployment job.

## Local use

```python
from aurora.execution import DockerSandboxRunner

runner = DockerSandboxRunner(
    "./workspace",
    image="registry.example/aurora-runner@sha256:<64-hex-digest>",
)
result = runner.execute(["python", "-m", "pytest", "-q"])
if result.returncode != 0:
    raise SystemExit(result.stderr)
```

See `tests/test_execution.py` for sandbox flag and approval-gate behavior.
