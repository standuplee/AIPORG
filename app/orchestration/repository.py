"""The only writer of the ``research_*`` tables (AGENTS.md rule 3).

Every state change is one short transaction. On SQLite each transaction
starts with ``BEGIN IMMEDIATE`` so a claim (select + conditional update)
cannot interleave with another worker's claim. No LLM or network call ever
runs while a transaction is open: the worker calls the handler between
``claim`` and ``complete``.

Fencing: ``claim`` issues a fresh ``lease_token``. ``heartbeat``,
``complete``, ``fail`` and ``wait_user`` only act while that token is still
current, so a worker whose lease expired cannot overwrite the result of the
worker that reclaimed the task (spec §13, test T03).
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from typing import Any, Optional

from sqlalchemy import Connection, Engine, and_, create_engine, event, exists, func, or_, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.orchestration.cache import cache_key, canonical_json
from app.orchestration.models import (
    research_events,
    research_llm_results,
    research_runs,
    research_task_dependencies,
    research_tasks,
)


class TaskStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED_RETRYABLE = "FAILED_RETRYABLE"
    FAILED_FINAL = "FAILED_FINAL"
    WAITING_USER = "WAITING_USER"
    PAUSED = "PAUSED"


class RunStatus(str, Enum):
    ACTIVE = "ACTIVE"
    PAUSED = "PAUSED"


class StaleLeaseError(RuntimeError):
    """The caller's lease token is no longer the task's current lease."""


@dataclass(frozen=True)
class ClaimedTask:
    id: str
    run_id: str
    stage: str
    scope_key: str
    input_hash: str
    payload: dict[str, Any]
    attempt: int
    max_attempts: int
    lease_token: str


Clock = Callable[[], int]


def _system_clock_ms() -> int:
    return int(time.time() * 1000)


def create_orchestration_engine(database_url: str, *, busy_timeout_ms: int = 5000) -> Engine:
    """Engine whose SQLite transactions begin with ``BEGIN IMMEDIATE``.

    Follows the SQLAlchemy pysqlite recipe: disable the driver's implicit
    BEGIN and emit our own. WAL, foreign keys and busy_timeout are set per
    connection (spec §12).
    """

    if not database_url.startswith("sqlite"):
        return create_engine(database_url)
    engine = create_engine(database_url, connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def _configure(dbapi_connection, connection_record) -> None:  # pragma: no cover - driver hook
        del connection_record
        dbapi_connection.isolation_level = None
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        if ":memory:" not in database_url:
            cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()

    @event.listens_for(engine, "begin")
    def _begin_immediate(connection) -> None:  # pragma: no cover - driver hook
        connection.exec_driver_sql("BEGIN IMMEDIATE")

    return engine


class TaskRepository:
    def __init__(self, engine: Engine, *, clock: Clock = _system_clock_ms) -> None:
        self._engine = engine
        self._clock = clock

    @property
    def engine(self) -> Engine:
        """Shared with the other research repositories so their writes can join a task's transaction."""
        return self._engine

    # ------------------------------------------------------------------ runs
    def create_run(self, config: dict[str, Any]) -> str:
        run_id = uuid.uuid4().hex
        now = self._clock()
        with self._tx() as conn:
            conn.execute(research_runs.insert().values(
                id=run_id, config_json=canonical_json(config), status=RunStatus.ACTIVE.value,
                created_at_ms=now, updated_at_ms=now,
            ))
            self._event(conn, run_id, None, "info", "run_created", {})
        return run_id

    def pause_run(self, run_id: str) -> None:
        """Graceful pause: no new claims; running calls finish and save."""
        self._set_run_status(run_id, RunStatus.PAUSED, "run_paused")

    def resume_run(self, run_id: str) -> None:
        self._set_run_status(run_id, RunStatus.ACTIVE, "run_resumed")

    def run_status(self, run_id: str) -> dict[str, Any]:
        """Run status derived from its tasks (spec §13)."""
        with self._engine.connect() as conn:
            run = conn.execute(select(research_runs.c.status).where(research_runs.c.id == run_id)).one()
            rows = conn.execute(
                select(research_tasks.c.status, func.count())
                .where(research_tasks.c.run_id == run_id)
                .group_by(research_tasks.c.status)
            ).all()
        counts = {status: count for status, count in rows}
        total = sum(counts.values())
        return {
            "run_status": run.status,
            "total": total,
            "completed": counts.get(TaskStatus.COMPLETED.value, 0),
            "counts": counts,
        }

    # ----------------------------------------------------------------- tasks
    def enqueue(
        self,
        run_id: str,
        stage: str,
        scope_key: str,
        payload: dict[str, Any],
        *,
        depends_on: Iterable[str] = (),
        max_attempts: int = 3,
    ) -> str:
        """Add a task once; the same (run, stage, scope, input) returns the existing id."""

        with self._tx() as conn:
            return self.enqueue_on(conn, run_id, stage, scope_key, payload,
                                   depends_on=depends_on, max_attempts=max_attempts)

    def enqueue_on(
        self,
        conn: Connection,
        run_id: str,
        stage: str,
        scope_key: str,
        payload: dict[str, Any],
        *,
        depends_on: Iterable[str] = (),
        max_attempts: int = 3,
    ) -> str:
        """``enqueue`` inside a caller's transaction (e.g. a ``complete`` writes callback),
        so follow-up tasks appear atomically with the result that planned them."""

        input_hash = cache_key(payload=payload)
        existing = conn.execute(select(research_tasks.c.id).where(
            research_tasks.c.run_id == run_id,
            research_tasks.c.stage == stage,
            research_tasks.c.scope_key == scope_key,
            research_tasks.c.input_hash == input_hash,
        )).scalar_one_or_none()
        if existing is not None:
            return existing
        now = self._clock()
        task_id = uuid.uuid4().hex
        conn.execute(research_tasks.insert().values(
            id=task_id, run_id=run_id, stage=stage, scope_key=scope_key,
            input_hash=input_hash, payload_json=canonical_json(payload),
            status=TaskStatus.PENDING.value, attempt=0, max_attempts=max_attempts,
            created_at_ms=now, updated_at_ms=now,
        ))
        for parent in depends_on:
            conn.execute(research_task_dependencies.insert().values(task_id=task_id, depends_on_id=parent))
        self._event(conn, run_id, task_id, "info", "task_enqueued", {"stage": stage, "scope_key": scope_key})
        return task_id

    def stage_results(self, run_id: str, stage: str) -> dict[str, Any]:
        """Results of the COMPLETED tasks of one stage, keyed by scope_key."""

        with self._engine.connect() as conn:
            rows = conn.execute(select(research_tasks.c.scope_key, research_tasks.c.result_json).where(
                research_tasks.c.run_id == run_id, research_tasks.c.stage == stage,
                research_tasks.c.status == TaskStatus.COMPLETED.value,
            )).all()
        return {scope: json.loads(result) for scope, result in rows if result is not None}

    def run_config(self, run_id: str) -> dict[str, Any]:
        with self._engine.connect() as conn:
            raw = conn.execute(select(research_runs.c.config_json).where(research_runs.c.id == run_id)).scalar_one()
        return json.loads(raw)

    def set_run_group(self, run_id: str, group: Optional[str]) -> None:
        """Name (or clear) the report issue this run is reported under; recorded as an event."""

        with self._tx() as conn:
            raw = conn.execute(select(research_runs.c.config_json).where(research_runs.c.id == run_id)).scalar_one()
            config = json.loads(raw)
            group = (group or "").strip() or None
            if config.get("group") == group:
                return
            previous = config.pop("group", None)
            if group:
                config["group"] = group
            conn.execute(update(research_runs).where(research_runs.c.id == run_id).values(
                config_json=canonical_json(config), updated_at_ms=self._clock()))
            self._event(conn, run_id, None, "info", "run_group_set", {"group": group, "previous": previous})

    def tasks(self, run_id: str) -> list[dict[str, Any]]:
        """Task overview for status screens (no payload or result bodies)."""

        cols = [research_tasks.c[name] for name in
                ("id", "stage", "scope_key", "status", "attempt", "max_attempts", "error", "updated_at_ms")]
        with self._engine.connect() as conn:
            rows = conn.execute(select(*cols).where(research_tasks.c.run_id == run_id)
                                .order_by(research_tasks.c.created_at_ms, research_tasks.c.id)).mappings().all()
        return [dict(r) for r in rows]

    def next_retry_wait_ms(self) -> Optional[int]:
        """How long until the earliest scheduled retry of an active run is due (0 if already due), or None.

        A worker that finds nothing ready uses this to wait for a retry instead of exiting with work left."""

        t = research_tasks
        with self._engine.connect() as conn:
            due = conn.execute(select(func.min(t.c.next_retry_at_ms)).where(
                t.c.status == TaskStatus.FAILED_RETRYABLE.value, t.c.next_retry_at_ms.is_not(None),
                t.c.attempt < t.c.max_attempts,
                t.c.run_id.in_(select(research_runs.c.id).where(research_runs.c.status == RunStatus.ACTIVE.value)),
            )).scalar()
        return None if due is None else max(0, due - self._clock())

    def claim(self, worker_id: str, lease_seconds: int) -> Optional[ClaimedTask]:
        """Atomically lease one ready task, or return None.

        Ready = PENDING, or FAILED_RETRYABLE past its retry time, or RUNNING
        with an expired lease (recovery after a crash); all dependencies
        COMPLETED; run not paused. A task out of attempts is finalized
        instead of being handed out again.
        """

        while True:
            now = self._clock()
            t = research_tasks
            parent = research_tasks.alias("parent")
            blocked = exists().where(
                research_task_dependencies.c.task_id == t.c.id,
                research_task_dependencies.c.depends_on_id == parent.c.id,
                parent.c.status != TaskStatus.COMPLETED.value,
            )
            ready = and_(
                or_(
                    t.c.status == TaskStatus.PENDING.value,
                    and_(t.c.status == TaskStatus.FAILED_RETRYABLE.value,
                         or_(t.c.next_retry_at_ms.is_(None), t.c.next_retry_at_ms <= now)),
                    and_(t.c.status == TaskStatus.RUNNING.value, t.c.lease_until_ms < now),
                ),
                ~blocked,
                t.c.run_id.in_(select(research_runs.c.id).where(research_runs.c.status == RunStatus.ACTIVE.value)),
            )
            with self._tx() as conn:
                row = conn.execute(
                    select(t).where(ready).order_by(t.c.created_at_ms, t.c.id).limit(1)
                ).mappings().first()
                if row is None:
                    return None
                if row["attempt"] >= row["max_attempts"]:
                    reason = row["error"] or "lease expired after the last attempt"
                    conn.execute(update(t).where(t.c.id == row["id"]).values(
                        status=TaskStatus.FAILED_FINAL.value, lease_token=None, lease_owner=None,
                        lease_until_ms=None, error=reason, updated_at_ms=now,
                    ))
                    self._event(conn, row["run_id"], row["id"], "error", "task_failed_final", {"error": reason})
                    continue
                token = uuid.uuid4().hex
                recovered = row["status"] == TaskStatus.RUNNING.value
                conn.execute(update(t).where(t.c.id == row["id"]).values(
                    status=TaskStatus.RUNNING.value, lease_token=token, lease_owner=worker_id,
                    lease_until_ms=now + lease_seconds * 1000, attempt=row["attempt"] + 1,
                    updated_at_ms=now,
                ))
                self._event(conn, row["run_id"], row["id"], "info",
                            "task_lease_recovered" if recovered else "task_claimed",
                            {"worker": worker_id, "attempt": row["attempt"] + 1})
                return ClaimedTask(
                    id=row["id"], run_id=row["run_id"], stage=row["stage"], scope_key=row["scope_key"],
                    input_hash=row["input_hash"], payload=json.loads(row["payload_json"]),
                    attempt=row["attempt"] + 1, max_attempts=row["max_attempts"], lease_token=token,
                )

    def heartbeat(self, task_id: str, lease_token: str, lease_seconds: int) -> bool:
        now = self._clock()
        with self._tx() as conn:
            result = conn.execute(update(research_tasks).where(
                research_tasks.c.id == task_id,
                research_tasks.c.lease_token == lease_token,
                research_tasks.c.status == TaskStatus.RUNNING.value,
            ).values(lease_until_ms=now + lease_seconds * 1000, updated_at_ms=now))
            return result.rowcount == 1

    def complete(
        self,
        task_id: str,
        lease_token: str,
        output: Any,
        writes: Optional[Callable[[Connection], None]] = None,
    ) -> None:
        """Store the result and mark COMPLETED in one transaction.

        ``writes`` lets a stage upsert its domain rows inside the same
        transaction, so "result saved" and "task done" never disagree (T02).
        """

        now = self._clock()
        with self._tx() as conn:
            row = self._current(conn, task_id, lease_token)
            if writes is not None:
                writes(conn)
            conn.execute(update(research_tasks).where(research_tasks.c.id == task_id).values(
                status=TaskStatus.COMPLETED.value, result_json=canonical_json(output),
                lease_token=None, lease_owner=None, lease_until_ms=None, error=None, updated_at_ms=now,
            ))
            self._event(conn, row["run_id"], task_id, "info", "task_completed", {})

    def fail(self, task_id: str, lease_token: str, error: str, *, retry_delay_ms: Optional[int]) -> TaskStatus:
        """Record a failure. ``retry_delay_ms`` None means not retryable."""

        now = self._clock()
        with self._tx() as conn:
            row = self._current(conn, task_id, lease_token)
            retry = retry_delay_ms is not None and row["attempt"] < row["max_attempts"]
            status = TaskStatus.FAILED_RETRYABLE if retry else TaskStatus.FAILED_FINAL
            conn.execute(update(research_tasks).where(research_tasks.c.id == task_id).values(
                status=status.value, error=error[:4000],
                next_retry_at_ms=(now + retry_delay_ms) if retry else None,
                lease_token=None, lease_owner=None, lease_until_ms=None, updated_at_ms=now,
            ))
            self._event(conn, row["run_id"], task_id, "warning" if retry else "error",
                        "task_retry_scheduled" if retry else "task_failed_final", {"error": error[:500]})
            return status

    def wait_user(self, task_id: str, lease_token: str, reason: str) -> None:
        """Park a task that needs the user (login, capture, approval)."""

        now = self._clock()
        with self._tx() as conn:
            row = self._current(conn, task_id, lease_token)
            conn.execute(update(research_tasks).where(research_tasks.c.id == task_id).values(
                status=TaskStatus.WAITING_USER.value, error=reason[:4000],
                lease_token=None, lease_owner=None, lease_until_ms=None, updated_at_ms=now,
            ))
            self._event(conn, row["run_id"], task_id, "warning", "task_waiting_user", {"reason": reason[:500]})

    def requeue(self, run_id: str, statuses: Iterable[TaskStatus], *, reset_attempts: bool = True,
                stages: Optional[Iterable[str]] = None) -> int:
        """Selective retry: put FAILED_FINAL / WAITING_USER tasks back to PENDING.

        With ``stages`` (and COMPLETED among the statuses) it reruns finished stages, e.g. the reaction stage
        after new imports; their old results stay until the rerun completes and replaces them.
        """

        values = [s.value for s in statuses]
        now = self._clock()
        changes: dict[str, Any] = {"status": TaskStatus.PENDING.value, "next_retry_at_ms": None, "updated_at_ms": now}
        if reset_attempts:
            changes["attempt"] = 0
        with self._tx() as conn:
            where = [research_tasks.c.run_id == run_id, research_tasks.c.status.in_(values)]
            if stages is not None:
                stages = list(stages)
                where.append(research_tasks.c.stage.in_(stages))
            result = conn.execute(update(research_tasks).where(*where).values(**changes))
            self._event(conn, run_id, None, "info", "tasks_requeued",
                        {"from": values, "stages": stages, "count": result.rowcount})
            return result.rowcount

    def get_task(self, task_id: str) -> dict[str, Any]:
        with self._engine.connect() as conn:
            row = conn.execute(select(research_tasks).where(research_tasks.c.id == task_id)).mappings().one()
        out = dict(row)
        out["payload"] = json.loads(out.pop("payload_json"))
        out["result"] = json.loads(out["result_json"]) if out.get("result_json") else None
        return out

    def events(self, run_id: str) -> list[dict[str, Any]]:
        with self._engine.connect() as conn:
            rows = conn.execute(select(research_events).where(research_events.c.run_id == run_id)
                                .order_by(research_events.c.id)).mappings().all()
        return [dict(r) for r in rows]

    # ----------------------------------------------------------------- cache
    def cache_get(self, key: str) -> Optional[Any]:
        with self._engine.connect() as conn:
            row = conn.execute(select(research_llm_results.c.output_json)
                               .where(research_llm_results.c.cache_key == key)).scalar_one_or_none()
        return None if row is None else json.loads(row)

    def cache_put(self, key: str, *, model_id: str, prompt_version: str, schema_version: str,
                  output: Any, duration_ms: Optional[int] = None) -> None:
        """Store an already-validated LLM output (spec §14: only validated results)."""

        stmt = sqlite_insert(research_llm_results).values(
            cache_key=key, model_id=model_id, prompt_version=prompt_version, schema_version=schema_version,
            output_json=canonical_json(output), duration_ms=duration_ms, created_at_ms=self._clock(),
        ).on_conflict_do_nothing(index_elements=["cache_key"])
        with self._tx() as conn:
            conn.execute(stmt)

    # --------------------------------------------------------------- helpers
    @contextmanager
    def _tx(self) -> Iterator[Connection]:
        with self._engine.begin() as conn:
            yield conn

    def _current(self, conn: Connection, task_id: str, lease_token: str):
        row = conn.execute(select(research_tasks).where(research_tasks.c.id == task_id)).mappings().one()
        if row["status"] != TaskStatus.RUNNING.value or row["lease_token"] != lease_token:
            raise StaleLeaseError(f"task {task_id} is no longer leased by this token")
        return row

    def _set_run_status(self, run_id: str, status: RunStatus, event_type: str) -> None:
        now = self._clock()
        with self._tx() as conn:
            conn.execute(update(research_runs).where(research_runs.c.id == run_id)
                         .values(status=status.value, updated_at_ms=now))
            self._event(conn, run_id, None, "info", event_type, {})

    def _event(self, conn: Connection, run_id: str, task_id: Optional[str], level: str,
               event_type: str, payload: dict[str, Any]) -> None:
        conn.execute(research_events.insert().values(
            run_id=run_id, task_id=task_id, at_ms=self._clock(), level=level,
            event_type=event_type, payload_json=canonical_json(payload),
        ))
