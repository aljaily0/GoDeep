from __future__ import annotations

from typing import TYPE_CHECKING

from .agent import Agent

if TYPE_CHECKING:  # avoid import cycles; only used for typing
    from .agent_contract import AgentManifest
    from .platform_registry import ManifestRegistry


class AgentRegistry:
    def __init__(self, manifests: "ManifestRegistry | None" = None) -> None:
        self._agents: dict[str, Agent] = {}
        # Optional governance: when set, get_executable() enforces lifecycle (ACTIVE only).
        self.manifests = manifests

    def register(self, agent: Agent) -> None:
        agent_id = getattr(agent, "agent_id", "").strip()
        if not agent_id:
            raise ValueError("agent_id must be a non-empty stable identifier")
        if agent_id in self._agents:
            raise ValueError(f"agent already registered: {agent_id}")
        self._agents[agent_id] = agent

    def get(self, agent_id: str) -> Agent:
        try:
            return self._agents[agent_id]
        except KeyError as exc:
            raise LookupError(f"unknown agent: {agent_id}") from exc

    def get_executable(self, agent_id: str) -> "tuple[Agent, AgentManifest]":
        """Governed lookup: the runtime agent plus its ACTIVE manifest (matching the agent's
        version). Raises RegistryError/LookupError if no manifest registry is attached, the
        manifest is unknown, or the agent is not ACTIVE. Never falls back to ungoverned."""
        from .platform_registry import NotExecutableError
        agent = self.get(agent_id)
        if self.manifests is None:
            raise NotExecutableError("no manifest registry attached; agent is not governed")
        return agent, self.manifests.get_executable(agent_id, agent.version)

    def list_agents(self) -> tuple[str, ...]:
        return tuple(sorted(self._agents))
