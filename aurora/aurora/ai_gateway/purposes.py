"""Registered purposes: what a caller may use the gateway for, and the output cap that applies."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from .contracts import CAP_STREAMING, CAP_STRUCTURED, CAP_TEXT, CAP_TOOLS


DEFAULT_MAX_TIMEOUT = 300.0        # general per-request inference timeout ceiling (seconds)
ABSOLUTE_MAX_TIMEOUT = 600.0       # hard ceiling no purpose may exceed (approved heavy code generation only)


@dataclass(frozen=True)
class PurposeSpec:
    allowed_capabilities: frozenset[str]
    max_output_tokens: int = 4096
    # A task-scoped purpose always concerns one task: task_id is mandatory and task budgets apply. For other purposes
    # (chosen by the hosting service, never by the end user) task limits do not apply; tenant limits always do.
    task_scoped: bool = False
    # Inference timeout ceiling for this purpose. 300 s is the general maximum; only an approved heavy purpose (local
    # code generation) may declare more, never above ABSOLUTE_MAX_TIMEOUT. A longer timeout is not a substitute for
    # model-quality or hardware evaluation.
    max_timeout_seconds: float = DEFAULT_MAX_TIMEOUT
    # False: a provider timeout is final (no automatic retry); used for heavy purposes where a retry would hold the
    # local model for another full timeout.
    retry_on_timeout: bool = True

    def __post_init__(self) -> None:
        t = self.max_timeout_seconds
        if isinstance(t, bool) or not isinstance(t, (int, float)) or not (0 < t <= ABSOLUTE_MAX_TIMEOUT):
            raise ValueError(f"max_timeout_seconds must be in (0, {ABSOLUTE_MAX_TIMEOUT:g}]")


_TXT = frozenset({CAP_TEXT, CAP_STREAMING})
_ALL = frozenset({CAP_TEXT, CAP_STREAMING, CAP_STRUCTURED, CAP_TOOLS})

DEFAULT_PURPOSES: Mapping[str, PurposeSpec] = {
    "planning": PurposeSpec(_ALL | _TXT, 4096),
    "task_output": PurposeSpec(_ALL, 4096, task_scoped=True),
    "software_codegen": PurposeSpec(_ALL, 8192),
    "summarization": PurposeSpec(_TXT | {CAP_STRUCTURED}, 2048),
    "classification": PurposeSpec(frozenset({CAP_TEXT, CAP_STRUCTURED}), 512),
    "chat": PurposeSpec(_TXT, 2048),
    # External Data Egress Firewall purposes. "public_knowledge" is the ONLY purpose that can ever reach an external
    # provider (kernel rule in routing.EXTERNAL_PURPOSES): one generic public query, text or structured output only.
    "public_knowledge": PurposeSpec(frozenset({CAP_TEXT, CAP_STRUCTURED}), 1024),
    # Local-only: turns a private request into a candidate generic public query (see egress.QueryNormalizer).
    "egress_normalization": PurposeSpec(frozenset({CAP_TEXT, CAP_STRUCTURED}), 256),
}
