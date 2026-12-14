from aurora.agents import build_default_agents
from aurora.registry import AgentRegistry

def build_default_registry() -> AgentRegistry:
    registry = AgentRegistry()
    for agent in build_default_agents():
        registry.register(agent)
    return registry
