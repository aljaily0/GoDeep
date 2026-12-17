"""SOC gateway policy (Phase 6): authorization reference + autonomy + human approval, and the
offensive-tool registration lint. Plugs into ``ToolGateway(tool_policy=SocToolPolicy(...))``.

Per SOC tool call (tool registered with an ``action_class``) the gateway verifies BEFORE running:
  1. the call carries ``asset_id`` + ``authorization_ref`` and the authority accepts them for the
     session tenant and the tool's action class (see ``soc_assets``);
  2. ``contain`` additionally needs autonomy >= L2 and a single-use human approval
     (``approval_ref``) bound to (tenant, tool, asset). L0/L1 can only observe/triage.
Every denial carries a stable ``denial`` code in the ``tool.denied`` event; allowed calls attach
the authorization/asset/approval ids to ``tool.result``.
"""
from __future__ import annotations

import hashlib
import re
import threading
from datetime import datetime, timedelta
from typing import Any, Callable
from uuid import uuid4

from .agent_contract import AutonomyLevel
from .contracts import utc_now
from .execution_guard import GuardSession
from .principals import is_agent_principal
from .soc_assets import ACTION_CLASSES, CONTAIN, AssetAuthority, AuthorizationDenied
from .tool_gateway import ToolBlocked, ToolDefinition

CONTAIN_MIN_AUTONOMY = AutonomyLevel.L2
REQUIRED_SOC_ARGS = ("asset_id", "authorization_ref")

# Capabilities / name fragments that mean offensive tooling. Matched on `_`-normalised tokens.
OFFENSIVE_DENYLIST = frozenset({
    "exploit", "exploitation", "exploit_dev", "payload", "shellcode", "reverse_shell",
    "credential_attack", "credential_stuffing", "password_cracking", "password_spraying",
    "brute_force", "bruteforce", "phishing", "social_engineering", "malware", "ransomware",
    "keylogger", "backdoor", "rootkit", "c2", "command_and_control", "persistence",
    "evasion", "av_evasion", "edr_evasion", "defense_evasion", "lateral_movement",
    "privilege_escalation", "data_exfiltration", "exfiltration", "ddos", "dos",
    "port_scan", "network_scan", "vulnerability_scan", "scan_unregistered", "mass_scan",
    "recon_external", "packet_injection", "arp_spoofing", "mitm", "sniffing",
})


class OffensiveToolRejected(ValueError):
    """A tool registration declared (or is named for) an offensive capability."""


def _norm(s: str) -> str:
    return "_" + re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_") + "_"


def lint_tool_definition(d: ToolDefinition) -> None:
    """Reject offensive tooling at registration time (deny-list on name + declared capabilities)."""
    for label, text in [("name", d.name), *[("capability", c) for c in d.capabilities]]:
        n = _norm(text)
        for bad in OFFENSIVE_DENYLIST:
            if _norm(bad) in n:
                raise OffensiveToolRejected(
                    f"offensive {label} rejected: {text!r} matches {bad!r}")


class SocDenied(ToolBlocked):
    code = "soc_denied"

    def __init__(self, denial: str, audit: dict[str, Any]) -> None:
        super().__init__(f"soc: {denial}")
        self.denial = denial
        self.audit = {**audit, "denial": denial}


def approval_digest(tenant_id: str, tool: str, asset_id: str) -> str:
    return "sha256:" + hashlib.sha256(f"{tenant_id}|{tool}|{asset_id}".encode()).hexdigest()


class ContainmentApprovals:
    """Single-use, expiring human approvals for containment (written only by the approval
    workflow after a non-agent approver signs; consumed by the gateway policy)."""

    def __init__(self, clock: Callable[[], datetime] = utc_now,
                 known_agent_ids: "frozenset[str] | set[str]" = frozenset()) -> None:
        self._clock, self._agents = clock, frozenset(known_agent_ids)
        self._grants: dict[str, tuple[str, str, str, datetime, bool]] = {}
        self._lock = threading.Lock()

    def grant(self, tenant_id: str, digest: str, approver: str, ttl_seconds: float,
              approval_id: str | None = None) -> str:
        if not isinstance(approver, str) or not approver.strip() \
                or is_agent_principal(approver, self._agents):
            raise PermissionError("approver must be a non-agent principal")
        aid = approval_id or f"appr-{uuid4().hex}"
        with self._lock:
            self._grants.setdefault(aid, (tenant_id, digest, approver,
                                          self._clock() + timedelta(seconds=ttl_seconds), False))
        return aid

    def consume(self, approval_id: object, tenant_id: str, digest: str) -> bool:
        if not isinstance(approval_id, str):
            return False
        with self._lock:
            g = self._grants.get(approval_id)
            if g is None or g[4] or g[0] != tenant_id or g[1] != digest:
                return False
            try:
                if self._clock() >= g[3]:
                    return False
            except TypeError:
                return False
            self._grants[approval_id] = (*g[:4], True)
            return True


class SocToolPolicy:
    def __init__(self, authority: AssetAuthority, approvals: ContainmentApprovals) -> None:
        self.authority, self.approvals = authority, approvals

    def check_registration(self, d: ToolDefinition) -> None:
        lint_tool_definition(d)
        if d.action_class is None:
            return
        if d.action_class not in ACTION_CLASSES:
            raise ValueError(f"unknown SOC action class: {d.action_class}")
        need = REQUIRED_SOC_ARGS + (("approval_ref",) if d.action_class == CONTAIN else ())
        missing = [a for a in need if a not in d.security_relevant_args]
        if missing:
            raise ValueError(f"SOC tool must declare security_relevant_args: {missing}")

    def check_call(self, session: GuardSession, d: ToolDefinition,
                   args: dict[str, Any]) -> dict[str, Any]:
        ac = d.action_class
        if ac is None:
            return {}
        tenant = session.request.context.tenant_id
        ref, asset = args.get("authorization_ref"), args.get("asset_id")
        audit: dict[str, Any] = {
            "action_class": ac,
            "asset_id": asset if isinstance(asset, str) else None,
            "authorization_ref": ref if isinstance(ref, str) else None}
        try:
            self.authority.verify(tenant, ref, asset, ac)
        except AuthorizationDenied as exc:
            raise SocDenied(exc.reason, audit) from None
        if ac == CONTAIN:
            if session.manifest.autonomy_level.rank < CONTAIN_MIN_AUTONOMY.rank:
                raise SocDenied("autonomy_insufficient", audit)
            appr = args.get("approval_ref")
            if not self.approvals.consume(appr, tenant, approval_digest(tenant, d.name, asset)):
                raise SocDenied("approval_required", audit)
            audit["approval_ref"] = appr
        return audit
