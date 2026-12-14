from abc import ABC, abstractmethod
from typing import Any
from pydantic import BaseModel, ConfigDict
from .contracts import AgentResult, TaskSpec

class AgentContext(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")
    correlation_id: str
    permitted_actions: frozenset[str] = frozenset()
    # Set only by a governed Orchestrator: the GuardSession (budgets, tools, events).
    session: Any = None

class Agent(ABC):
    agent_id: str
    version: str = "0.1.0"

    @abstractmethod
    async def execute(self, task: TaskSpec, context: AgentContext) -> AgentResult:
        raise NotImplementedError
