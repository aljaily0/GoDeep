"""Registered purposes: what a caller may use the gateway for, and the output cap that applies."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from .contracts import CAP_STREAMING, CAP_STRUCTURED, CAP_TEXT, CAP_TOOLS


@dataclass(frozen=True)
class PurposeSpec:
    allowed_capabilities: frozenset[str]
    max_output_tokens: int = 4096
    # A task-scoped purpose always concerns one task: task_id is mandatory and task budgets apply. For other purposes
    # (chosen by the hosting service, never by the end user) task limits do not apply; tenant limits always do.
    task_scoped: bool = False


_TXT = frozenset({CAP_TEXT, CAP_STREAMING})
_ALL = frozenset({CAP_TEXT, CAP_STREAMING, CAP_STRUCTURED, CAP_TOOLS})

DEFAULT_PURPOSES: Mapping[str, PurposeSpec] = {
    "planning": PurposeSpec(_ALL | _TXT, 4096),
    "task_output": PurposeSpec(_ALL, 4096, task_scoped=True),
    "software_codegen": PurposeSpec(_ALL, 8192),
    "summarization": PurposeSpec(_TXT | {CAP_STRUCTURED}, 2048),
    "classification": PurposeSpec(frozenset({CAP_TEXT, CAP_STRUCTURED}), 512),
    "chat": PurposeSpec(_TXT, 2048),
}
