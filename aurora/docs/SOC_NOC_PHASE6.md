# Phase 6 core: Cyber Defense SOC + NOC (defensive only)

Scope: the kernel-level core in `aurora/`. No backend import (ADR-0008). No offensive capability.

## Design

| Module | Role |
|---|---|
| `soc_assets.py` | `Asset`, signed `AssetAuthorization` (HMAC-SHA256, injected key >= 16 bytes; scope = asset ids + action classes `observe/triage/contain`; validity window; issuer; purpose), `AssetRegistryStore` port + in-memory adapter, `AssetAuthority` (register/issue/revoke by non-agent principals; `verify` fails closed). |
| `soc_policy.py` | `SocToolPolicy` (plugs into `ToolGateway(tool_policy=...)`), `ContainmentApprovals` (single-use, expiring, bound to tenant+tool+asset), offensive-tool lint (`lint_tool_definition`, `OFFENSIVE_DENYLIST`). |
| `soc_incident.py` | `Alert` -> `Incident` (dedup by tenant + correlation key, default `asset:rule`; severity only escalates; state machine open/triaged/contained/resolved/closed; timeline). |
| `soc_playbook.py` | Durable workflow `soc_playbook_v1` on `workflow.py`: observe -> triage -> propose -> human approval signal (durable timer) -> contain -> verify. All tool calls go through `ExecutionGuard.run` + `ToolGateway.call`. |
| `tool_gateway.py` (additive) | `ToolDefinition.action_class` / `capabilities` (omitted from the hash when default, so existing pins are unchanged); optional `tool_policy` with `check_registration` and `check_call`. |

## Guarantees (tested)

- A tool with an `action_class` runs only if the call carries `asset_id` + `authorization_ref` and the authority accepts them for the session tenant. Denied with stable `denial` codes in the `tool.denied` event: `authorization_missing`, `asset_missing`, `authorization_unknown`, `signature_invalid`, `tenant_mismatch`, `authorization_revoked`, `authorization_not_yet_valid`, `authorization_expired`, `asset_not_in_scope`, `asset_unknown`, `action_not_in_scope`, `autonomy_insufficient`, `approval_required`.
- Allowed calls record `authorization_ref`, `asset_id`, `action_class` (and `approval_ref`) on `tool.result` / `tool.failed`.
- `contain` needs autonomy >= L2 AND a single-use, unexpired human approval bound to (tenant, tool, asset). L0/L1 cannot contain even with an approval. Approvers must be non-agent principals; the playbook additionally rejects requester self-approval and approvals not bound to the proposal digest.
- Registration lint: names/declared capabilities matching the offensive deny-list (exploitation, credential attacks, brute force, phishing, malware, persistence, evasion, lateral movement, privilege escalation, exfiltration, DoS, port/network/vulnerability scanning, scanning unregistered targets, ...) are rejected at `register_tool`. SOC tools must declare `asset_id`, `authorization_ref` (and `approval_ref` for contain) as security-relevant args.
- Cross-tenant: an authorization or asset of another tenant is never accepted.

## Legal / ethical guardrails

Actions only on registered assets under a signed, time-boxed, revocable authorization with a stated purpose; humans issue/revoke authorizations and approve containment; agents cannot. Deny-list lint is a defence-in-depth check on declared metadata, NOT proof a tool is benign: tool code review and the process boundary remain required.

## Known limits / not done

- Real detection sources, SIEM connectors, NOC metrics/SLO integration, chaos drills.
- PostgreSQL persistence (stores, incident store, approvals are in-memory), backend API/UI.
- Approval is consumed when the gateway policy passes, before the budget check; a budget failure after that burns the approval (fail closed).
- The lint is keyword-based on name and declared capabilities (may false-positive, e.g. "persistence").
- Alert ingestion does not itself check asset registration (it is observation); any action still needs authorization.
- Time-bound HMAC key rotation and KMS are not implemented (key is injected).

## Tests

From `aurora/`:

```
..\.venv\Scripts\python -m pytest -q -p no:cacheprovider tests/test_soc_gateway.py tests/test_soc_playbook.py
..\.venv\Scripts\python -m pytest -q -p no:cacheprovider
```

Results (this machine, 2026-12-17):

* New SOC tests (`test_soc_gateway.py`, `test_soc_playbook.py`): 33 passed.
* Lead re-run of SOC + gateway/workflow/ledger regressions (`test_soc_gateway.py test_soc_playbook.py test_agent_platform.py test_workflow_task.py test_agent_platform_inc4_ledger_taint.py` plus the two tests below): 109 passed, 0 failed.
* Full aurora suite (implementer run, heavily loaded machine, 34 min): 537 passed, 11 skipped, 2 failed - `test_agent_platform_inc3.py::test_pytest_works_from_repo_root` and `test_swe_center.py::test_test_edit_allowed_only_when_scope_permits`; both pass when re-run on their own (load/timing related, not caused by this change).
