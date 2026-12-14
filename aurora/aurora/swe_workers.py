"""CodingWorker port and adapters (ADR-0009: integrate, don't build, the coding agent).

A worker is an UNTRUSTED producer: it receives a read-only ``WorkerContext`` (file contents copied
from the snapshot, never a path to the real repository) and returns a ``WorkerOutcome`` holding a
``PatchProposal``. It is only ever invoked through the governed ``swe_repair`` tool.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Protocol, runtime_checkable
from urllib.parse import urlparse

from .swe_patch import diff_paths
from .swe_contract import (
    LocalizationResult, PatchProposal, WorkOrder, WorkerIdentity, WorkerOutcome, WorkerStatus,
    MAX_DIFF_CHARS,
)


@dataclass(frozen=True)
class WorkerContext:
    """What a worker is allowed to see. ``files`` are UNTRUSTED text (repository content may
    itself contain injection attempts); treat as data."""
    order: WorkOrder
    localization: LocalizationResult
    files: Mapping[str, str] = field(default_factory=dict)


@runtime_checkable
class CodingWorker(Protocol):
    identity: WorkerIdentity

    def propose(self, context: WorkerContext) -> WorkerOutcome: ...


def _claimed_paths(diff: str) -> tuple[str, ...]:
    try:
        return diff_paths(diff)
    except ValueError:                 # unparseable: claim nothing; verifiers will deny
        return ()


class PatchReplayWorker:
    """Deterministic reference worker for tests and golden fixtures: returns a fixed diff.
    It is not an agent and invents nothing. ``claimed_base_digest`` / ``claimed_paths`` let tests
    model a lying worker."""

    def __init__(self, diff: str, identity: WorkerIdentity | None = None, *,
                 claimed_base_digest: str | None = None,
                 claimed_paths: tuple[str, ...] | None = None) -> None:
        self.identity = identity or WorkerIdentity(worker_id="patch-replay", version="1",
                                                   model_family=None)
        self._diff = diff
        self._base = claimed_base_digest
        self._paths = claimed_paths

    def propose(self, context: WorkerContext) -> WorkerOutcome:
        p = PatchProposal.build(
            order_id=context.order.order_id, worker=self.identity,
            base_tree_digest=self._base or context.order.base_tree_digest, diff=self._diff,
            touched_paths=self._paths if self._paths is not None else _claimed_paths(self._diff),
            summary="replayed fixed patch")
        return WorkerOutcome(status=WorkerStatus.OK, proposal=p)


class OpenHandsTransport(Protocol):
    """Network seam. No implementation ships in this increment: the caller (backend / ops)
    supplies one that talks to a sandboxed OpenHands deployment."""
    def submit(self, endpoint: str, payload: dict[str, Any], timeout_seconds: float
               ) -> Mapping[str, Any]: ...


ENDPOINT_ENV = "AURORA_OPENHANDS_ENDPOINT"


class OpenHandsWorker:
    """Integration boundary for an OpenHands-class agent. Honest by construction:
      * no endpoint configured          -> NOT_CONFIGURED (nothing is attempted, no output)
      * endpoint but no transport       -> UNAVAILABLE   (this increment ships no HTTP client)
      * transport error / bad response  -> FAILED / UNAVAILABLE, never a synthesised patch
    A response is accepted only as ``{"diff": <str>, "summary": <str optional>}``; the diff is
    wrapped in a ``PatchProposal`` stamped with this worker's declared identity and the ORDER's
    base digest is NOT assumed: the worker must echo ``base_tree_digest`` or the proposal carries
    a digest that the verifiers will refuse."""

    def __init__(self, endpoint: str | None = None, *, transport: OpenHandsTransport | None = None,
                 model_family: str | None = None, version: str = "0",
                 timeout_seconds: float = 600.0, env: Mapping[str, str] | None = None) -> None:
        env = os.environ if env is None else env
        raw = endpoint if endpoint is not None else env.get(ENDPOINT_ENV, "")
        self.endpoint = raw.strip() or None
        if self.endpoint is not None:
            u = urlparse(self.endpoint)
            if u.scheme not in ("http", "https") or not u.netloc:
                raise ValueError("OpenHands endpoint must be an http(s) URL")
        self.identity = WorkerIdentity(worker_id="openhands", version=version,
                                       model_family=model_family)
        self._transport = transport
        self._timeout = timeout_seconds

    @property
    def configured(self) -> bool:
        return self.endpoint is not None

    def propose(self, context: WorkerContext) -> WorkerOutcome:
        if self.endpoint is None:
            return WorkerOutcome(status=WorkerStatus.NOT_CONFIGURED,
                                 message=f"OpenHands endpoint not configured ({ENDPOINT_ENV})")
        if self._transport is None:
            return WorkerOutcome(status=WorkerStatus.UNAVAILABLE,
                                 message="no OpenHands transport is installed in this deployment")
        payload = {
            "order_id": context.order.order_id, "objective": context.order.objective,
            "base_tree_digest": context.order.base_tree_digest,
            "failure_output": context.order.failure_output,
            "suspect_files": list(context.localization.suspect_files),
            "test_files": list(context.localization.test_files),
            "files": dict(context.files),
            "scope": context.order.scope.model_dump(mode="json"),
        }
        try:
            resp = self._transport.submit(self.endpoint, payload, self._timeout)
        except Exception as exc:                        # fail closed, no detail from the peer
            return WorkerOutcome(status=WorkerStatus.UNAVAILABLE,
                                 message=f"transport error: {type(exc).__name__}")
        diff = resp.get("diff") if isinstance(resp, Mapping) else None
        base = resp.get("base_tree_digest") if isinstance(resp, Mapping) else None
        if not isinstance(diff, str) or not diff.strip() or len(diff) > MAX_DIFF_CHARS:
            return WorkerOutcome(status=WorkerStatus.FAILED, message="no usable diff in response")
        if not isinstance(base, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", base):
            return WorkerOutcome(status=WorkerStatus.FAILED,
                                 message="response did not state a valid base_tree_digest")
        summary = resp.get("summary")
        try:
            proposal = PatchProposal.build(
                order_id=context.order.order_id, worker=self.identity, base_tree_digest=base,
                diff=diff, touched_paths=_claimed_paths(diff),
                summary=summary[:2000] if isinstance(summary, str) else "")
        except ValueError:
            return WorkerOutcome(status=WorkerStatus.FAILED, message="response failed validation")
        return WorkerOutcome(status=WorkerStatus.OK, proposal=proposal)


WorkerFactory = Callable[[], CodingWorker]
