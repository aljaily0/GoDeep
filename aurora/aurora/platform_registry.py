"""Manifest registry with lifecycle enforcement and autonomy-grant control.

Additive: ``registry.AgentRegistry`` (runtime Agent objects) is unchanged. This registry
governs *manifests* and decides which agents are executable.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from .agent_contract import (
    DEFAULT_MAX_AUTONOMY, AgentManifest, AgentState, AutonomyLevel, VersionHistoryEntry,
    check_transition,
)
from .contracts import utc_now
from .ports import (
    AutonomyGrant, GrantStore, InMemoryGrantStore, InMemoryManifestStore, ManifestRecord,
    ManifestStore,
)
from .principals import is_agent_principal, normalize_principal


class RegistryError(Exception):
    """Base class for registry refusals."""


class NotExecutableError(RegistryError):
    pass


class SeparationOfDutiesError(RegistryError):
    pass


class AutonomyGrantError(RegistryError):
    pass


_Entry = ManifestRecord   # backward-compatible alias (record type now lives in ports)


def _digest(m: AgentManifest) -> str:
    return hashlib.sha256(m.model_dump_json().encode()).hexdigest()


class ManifestRegistry:
    def __init__(self, store: ManifestStore | None = None, grants: GrantStore | None = None,
                 clock: Callable[[], datetime] = utc_now) -> None:
        """``store``/``grants`` default to in-memory; pass DB-backed ports to persist.
        ``clock`` (aware UTC datetimes) is used for grant expiry."""
        self._store: ManifestStore = store if store is not None else InMemoryManifestStore()
        self._grant_store: GrantStore = grants if grants is not None else InMemoryGrantStore()
        self._clock = clock

    @property
    def _entries(self):
        """In-memory store's dict (internal/test access only; not part of the port)."""
        return self._store.entries   # type: ignore[attr-defined]

    def _is_agent(self, actor: object, *extra_ids: str) -> bool:
        ids = {k[0] for k in self._store.keys()} | set(extra_ids)
        return is_agent_principal(actor, ids)

    # --- registration -------------------------------------------------
    def register(self, manifest: AgentManifest | dict[str, Any], registered_by: str) -> AgentManifest:
        manifest = AgentManifest.model_validate(manifest)  # re-validates dicts / models
        if not registered_by or self._is_agent(registered_by, manifest.id):
            raise SeparationOfDutiesError("agents cannot register manifests")
        if self._store.get(manifest.id, manifest.version) is not None:
            raise RegistryError(f"manifest already registered: {manifest.id}@{manifest.version}")
        history = list(manifest.version_history)
        history.append(VersionHistoryEntry(version=manifest.version, changed_by=registered_by,
                                           summary="registered"))
        manifest = manifest.model_copy(update={"version_history": history}, deep=True)
        self._store.put(manifest.id, manifest.version, ManifestRecord(
            manifest, AgentState.REGISTERED, registered_by,
            history=[(AgentState.REGISTERED, registered_by)]))
        return manifest.model_copy(deep=True)

    def _entry(self, agent_id: str, version: str) -> ManifestRecord:
        entry = self._store.get(agent_id, version)
        if entry is None:
            raise LookupError(f"unknown agent manifest: {agent_id}@{version}")
        return entry

    def _save(self, entry: ManifestRecord) -> None:
        self._store.put(entry.manifest.id, entry.manifest.version, entry)

    def get(self, agent_id: str, version: str) -> AgentManifest:
        return self._entry(agent_id, version).manifest.model_copy(deep=True)

    def state(self, agent_id: str, version: str) -> AgentState:
        return self._entry(agent_id, version).state

    def list_manifests(self) -> tuple[tuple[str, str], ...]:
        return tuple(sorted(self._store.keys()))

    # --- autonomy grants ---------------------------------------------
    def grant_autonomy(self, agent_id: str, version: str, level: AutonomyLevel,
                       granted_by: str, *, ttl_seconds: float | None = None,
                       expires_at: datetime | None = None) -> AutonomyGrant:
        """Grant autonomy above the default cap. Optional expiry (``ttl_seconds`` or an aware
        ``expires_at``, not both); after expiry or revocation the agent is not executable."""
        entry = self._entry(agent_id, version)
        if not granted_by or self._is_agent(granted_by, agent_id):
            raise AutonomyGrantError("an agent cannot grant autonomy (to itself or others)")
        if normalize_principal(granted_by) == normalize_principal(entry.registered_by):
            raise AutonomyGrantError("grant must come from a principal other than the registrant")
        now = self._clock()
        if ttl_seconds is not None and expires_at is not None:
            raise AutonomyGrantError("give ttl_seconds or expires_at, not both")
        if ttl_seconds is not None:
            if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, (int, float)) \
                    or not (0 < ttl_seconds < float("inf")):
                raise AutonomyGrantError("ttl_seconds must be a positive finite number")
            expires_at = now + timedelta(seconds=ttl_seconds)
        if expires_at is not None and (expires_at.tzinfo is None or expires_at <= now):
            raise AutonomyGrantError("expires_at must be timezone-aware and in the future")
        grant = AutonomyGrant(agent_id, version, AutonomyLevel(level), granted_by,
                              granted_at=now, expires_at=expires_at)
        self._grant_store.put(grant)
        return grant

    def revoke_autonomy(self, agent_id: str, version: str, actor: str,
                        reason: str = "") -> AutonomyGrant:
        """Revoke a grant immediately. Agents cannot revoke (or do anything else here). An
        ACTIVE agent whose autonomy depends on the grant stops being executable at once."""
        self._entry(agent_id, version)
        if not actor or self._is_agent(actor, agent_id):
            raise AutonomyGrantError("an agent cannot revoke autonomy grants")
        grant = self._grant_store.get(agent_id, version)
        if grant is None:
            raise LookupError(f"no autonomy grant for {agent_id}@{version}")
        revoked = dataclasses.replace(grant, revoked_at=self._clock(), revoked_by=actor,
                                      revoke_reason=reason)
        self._grant_store.put(revoked)
        return revoked

    def get_grant(self, agent_id: str, version: str) -> AutonomyGrant | None:
        return self._grant_store.get(agent_id, version)

    def request_autonomy_change(self, agent_id: str, version: str, level: AutonomyLevel,
                                actor: str) -> AgentManifest:
        """Change a manifest's autonomy level. Agents can never do this; raising above the
        default cap additionally needs a grant (checked at activation)."""
        entry = self._entry(agent_id, version)
        if not actor or self._is_agent(actor, agent_id):
            raise AutonomyGrantError("an agent cannot change its own autonomy level")
        if entry.state in (AgentState.ACTIVE, AgentState.DEPRECATED):
            raise RegistryError("autonomy can only change before activation (suspend first)")
        level = AutonomyLevel(level)  # validates; raises ValueError on junk
        data = entry.manifest.model_dump()
        data["autonomy_level"] = level
        entry.manifest = AgentManifest.model_validate(data)
        # Any change after validation voids earlier review: back to REGISTERED, approval unbound.
        entry.state = AgentState.REGISTERED
        entry.approved_digest = None
        entry.history.append((AgentState.REGISTERED, actor))
        self._save(entry)
        return entry.manifest.model_copy(deep=True)

    def _require_autonomy_ok(self, entry: _Entry) -> None:
        """max_autonomy_level is a hard ceiling: autonomy and any grant must stay within it;
        above the default cap (L2) a grant covering the level is also required."""
        m = entry.manifest
        if m.autonomy_level.rank > m.max_autonomy_level.rank:
            raise AutonomyGrantError("autonomy exceeds manifest max_autonomy_level")
        if m.autonomy_level.rank > DEFAULT_MAX_AUTONOMY.rank:
            grant = self._grant_store.get(m.id, m.version)
            if grant is not None and not grant.is_active(self._clock()):
                raise AutonomyGrantError("autonomy grant is revoked or expired")
            if grant is None or grant.level.rank < m.autonomy_level.rank:
                raise AutonomyGrantError(
                    f"autonomy {m.autonomy_level.value} requires an explicit grant "
                    f"from a different principal")
            if grant.level.rank > m.max_autonomy_level.rank:
                raise AutonomyGrantError("grant exceeds manifest max_autonomy_level")

    @staticmethod
    def _require_approved_content(entry: _Entry) -> None:
        if entry.approved_digest != _digest(entry.manifest):
            raise NotExecutableError("manifest changed after approval; re-approval required")

    # --- lifecycle ----------------------------------------------------
    def _move(self, agent_id: str, version: str, target: AgentState, actor: str) -> AgentState:
        entry = self._entry(agent_id, version)
        if not actor or self._is_agent(actor, agent_id):
            raise SeparationOfDutiesError("agents cannot change lifecycle state")
        check_transition(entry.state, target)
        entry.state = target
        entry.history.append((target, actor))
        self._save(entry)
        return target

    def validate(self, agent_id: str, version: str, actor: str) -> AgentState:
        entry = self._entry(agent_id, version)
        m = entry.manifest
        if m.autonomy_level.rank > m.max_autonomy_level.rank:
            raise AutonomyGrantError("autonomy exceeds manifest max_autonomy_level")
        return self._move(agent_id, version, AgentState.VALIDATED, actor)

    def approve(self, agent_id: str, version: str, actor: str) -> AgentState:
        entry = self._entry(agent_id, version)
        if normalize_principal(actor) == normalize_principal(entry.registered_by):
            raise SeparationOfDutiesError("approver must differ from the registrant")
        self._require_autonomy_ok(entry)
        state = self._move(agent_id, version, AgentState.APPROVED, actor)
        entry = self._entry(agent_id, version)   # re-read: a copying store returns fresh records
        entry.approved_digest = _digest(entry.manifest)   # approval is bound to this content
        self._save(entry)
        return state

    def activate(self, agent_id: str, version: str, actor: str) -> AgentState:
        entry = self._entry(agent_id, version)
        check_transition(entry.state, AgentState.ACTIVE)
        self._require_autonomy_ok(entry)
        if entry.state == AgentState.APPROVED:
            self._require_approved_content(entry)
        return self._move(agent_id, version, AgentState.ACTIVE, actor)

    def suspend(self, agent_id: str, version: str, actor: str) -> AgentState:
        return self._move(agent_id, version, AgentState.SUSPENDED, actor)

    def deprecate(self, agent_id: str, version: str, actor: str) -> AgentState:
        return self._move(agent_id, version, AgentState.DEPRECATED, actor)

    def transition(self, agent_id: str, version: str, target: AgentState, actor: str) -> AgentState:
        """Generic entry point; routes through the guarded methods."""
        return {AgentState.VALIDATED: self.validate, AgentState.APPROVED: self.approve,
                AgentState.ACTIVE: self.activate, AgentState.SUSPENDED: self.suspend,
                AgentState.DEPRECATED: self.deprecate}.get(
            target, lambda *_: check_transition(self.state(agent_id, version), target))(
            agent_id, version, actor)

    def get_executable(self, agent_id: str, version: str) -> AgentManifest:
        entry = self._entry(agent_id, version)
        if entry.state != AgentState.ACTIVE:
            raise NotExecutableError(
                f"agent {agent_id}@{version} is {entry.state.value}, not ACTIVE")
        self._require_autonomy_ok(entry)
        self._require_approved_content(entry)
        return entry.manifest.model_copy(deep=True)


# --- catalog loading (backward compatible) -----------------------------
def load_catalog_manifests(path: str | Path) -> list[AgentManifest]:
    """Load agent_catalog.json into validated ``AgentManifest`` objects.

    Behaviour (verified by tests): each entry is validated strictly by ``AgentManifest``
    (``extra="forbid"``), so an entry with unknown fields, an invalid id/version, or a missing
    ``id``/``version`` RAISES (pydantic ``ValidationError`` / ``KeyError``) rather than being
    skipped. Only ``name`` and ``domain`` are defaulted when absent (legacy entries carrying
    just ``id`` + ``version`` therefore load). Duplicate ``(id, version)`` pairs raise
    ``ValueError``. The catalog is the source of truth for agent versions: runtime agents must
    report the same version (see ``agents.StructuredAgent.version``). Nothing is registered
    or activated by loading."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    out: list[AgentManifest] = []
    for e in data["agents"]:
        e = dict(e)
        e.setdefault("name", e["id"].replace("_", " ").title())
        e.setdefault("domain", "engineering")
        out.append(AgentManifest.model_validate(e))
    seen: set[tuple[str, str]] = set()
    for m in out:
        if (m.id, m.version) in seen:
            raise ValueError(f"duplicate catalog entry: {m.id}@{m.version}")
        seen.add((m.id, m.version))
    return out
