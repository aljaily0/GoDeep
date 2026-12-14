from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from uuid import UUID
from .contracts import TaskRecord, TaskSpec, TaskStatus

_ALLOWED = {
    TaskStatus.PENDING: {TaskStatus.RUNNING, TaskStatus.BLOCKED},
    TaskStatus.RUNNING: {TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.BLOCKED},
    TaskStatus.SUCCEEDED: set(), TaskStatus.FAILED: set(), TaskStatus.BLOCKED: set(),
}

class InMemoryTaskManager:
    # Development-only storage; replace with durable storage before production.
    def __init__(self) -> None:
        self._records: dict[UUID, TaskRecord] = {}
        self._idempotency: dict[str, UUID] = {}
        self._lock = asyncio.Lock()

    async def create(self, spec: TaskSpec) -> TaskRecord:
        async with self._lock:
            if spec.idempotency_key and spec.idempotency_key in self._idempotency:
                return self._records[self._idempotency[spec.idempotency_key]]
            if spec.task_id in self._records:
                raise ValueError(f"task already exists: {spec.task_id}")
            record = TaskRecord(spec=spec)
            self._records[spec.task_id] = record
            if spec.idempotency_key:
                self._idempotency[spec.idempotency_key] = spec.task_id
            return record

    async def get(self, task_id: UUID) -> TaskRecord:
        async with self._lock:
            if task_id not in self._records:
                raise LookupError(f"unknown task: {task_id}")
            return self._records[task_id]

    async def list(self) -> list[TaskRecord]:
        async with self._lock:
            return list(self._records.values())

    async def transition(self, task_id: UUID, status: TaskStatus, *,
                         output_refs: list[str] | None = None,
                         error: str | None = None) -> TaskRecord:
        async with self._lock:
            current = self._records.get(task_id)
            if current is None:
                raise LookupError(f"unknown task: {task_id}")
            if status not in _ALLOWED[current.status]:
                raise ValueError(f"invalid task transition: {current.status} -> {status}")
            updated = current.model_copy(update={
                "status": status, "updated_at": datetime.now(timezone.utc),
                "output_refs": output_refs if output_refs is not None else current.output_refs,
                "error": error,
            })
            self._records[task_id] = updated
            return updated
