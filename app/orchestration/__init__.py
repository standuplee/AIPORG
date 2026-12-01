"""Durable task execution for the issue research engine (spec §13·§14, P0-A).

This package is separate from the 2.0 forward-only ``WorkflowStateMachine``.
It keeps its own tables (``research_*``) and its own declarative metadata so
the 2.0 schema and its baseline tests stay unchanged.
"""

from app.orchestration.cache import cache_key, canonical_json
from app.orchestration.repository import (
    ClaimedTask,
    RunStatus,
    StaleLeaseError,
    TaskRepository,
    TaskStatus,
)
from app.orchestration.worker import RetryableError, TaskResult, WaitForUser, Worker

__all__ = [
    "ClaimedTask",
    "RetryableError",
    "RunStatus",
    "StaleLeaseError",
    "TaskRepository",
    "TaskResult",
    "TaskStatus",
    "WaitForUser",
    "Worker",
    "cache_key",
    "canonical_json",
]
