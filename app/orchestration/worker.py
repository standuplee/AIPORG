"""Single worker loop (spec §13).

claim (short tx) → handler runs with no tx open, a heartbeat thread keeps
the lease alive → complete/fail (short tx, lease-checked). External calls
are at-least-once: after a crash an un-committed task runs again, a
committed one never does.
"""

from __future__ import annotations

import logging
import random
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Optional

from sqlalchemy import Connection

from app.orchestration.repository import ClaimedTask, StaleLeaseError, TaskRepository

logger = logging.getLogger(__name__)


class RetryableError(Exception):
    """Transient failure (timeout, 429, 5xx). ``retry_after_s`` honours Retry-After."""

    def __init__(self, message: str, *, retry_after_s: Optional[float] = None) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class WaitForUser(Exception):
    """The task needs the user (login, capture, manual import)."""


@dataclass
class TaskResult:
    output: Any
    writes: Optional[Callable[[Connection], None]] = None


Handler = Callable[[ClaimedTask], TaskResult]


def backoff_ms(attempt: int, *, base_s: float = 2.0, cap_s: float = 300.0,
               retry_after_s: Optional[float] = None, rng: Callable[[], float] = random.random) -> int:
    """Exponential backoff with jitter; never shorter than Retry-After."""

    delay = min(cap_s, base_s * (2 ** max(0, attempt - 1)))
    delay = delay / 2 + rng() * delay / 2
    if retry_after_s is not None:
        delay = max(delay, retry_after_s)
    return int(delay * 1000)


class Worker:
    def __init__(
        self,
        repo: TaskRepository,
        handlers: Mapping[str, Handler],
        *,
        worker_id: str,
        lease_seconds: int = 120,
        heartbeat_seconds: float = 30.0,
        rng: Callable[[], float] = random.random,
    ) -> None:
        if heartbeat_seconds >= lease_seconds:
            raise ValueError("heartbeat must be shorter than the lease")
        self._repo = repo
        self._handlers = dict(handlers)
        self._worker_id = worker_id
        self._lease_seconds = lease_seconds
        self._heartbeat_seconds = heartbeat_seconds
        self._rng = rng

    def run_once(self) -> bool:
        """Process one ready task. Returns False when nothing is ready."""

        task = self._repo.claim(self._worker_id, self._lease_seconds)
        if task is None:
            return False
        handler = self._handlers.get(task.stage)
        stop = threading.Event()
        beat = threading.Thread(target=self._heartbeat, args=(task, stop), daemon=True)
        beat.start()
        try:
            if handler is None:
                raise LookupError(f"no handler for stage {task.stage!r}")
            result = handler(task)
            stop.set()
            beat.join()
            self._repo.complete(task.id, task.lease_token, result.output, result.writes)
        except StaleLeaseError:
            logger.warning("lease lost for task %s; result discarded", task.id)
        except WaitForUser as exc:
            self._finish(stop, beat)
            self._safe(lambda: self._repo.wait_user(task.id, task.lease_token, str(exc)))
        except RetryableError as exc:
            self._finish(stop, beat)
            delay = backoff_ms(task.attempt, retry_after_s=exc.retry_after_s, rng=self._rng)
            self._safe(lambda: self._repo.fail(task.id, task.lease_token, str(exc), retry_delay_ms=delay))
        except Exception as exc:  # noqa: BLE001 - every other failure is final for this task
            self._finish(stop, beat)
            self._safe(lambda: self._repo.fail(task.id, task.lease_token, f"{type(exc).__name__}: {exc}",
                                               retry_delay_ms=None))
        finally:
            self._finish(stop, beat)
        return True

    def run_until_idle(self, max_tasks: Optional[int] = None) -> int:
        done = 0
        while max_tasks is None or done < max_tasks:
            if not self.run_once():
                break
            done += 1
        return done

    def _heartbeat(self, task: ClaimedTask, stop: threading.Event) -> None:
        while not stop.wait(self._heartbeat_seconds):
            if not self._repo.heartbeat(task.id, task.lease_token, self._lease_seconds):
                return

    @staticmethod
    def _finish(stop: threading.Event, beat: threading.Thread) -> None:
        stop.set()
        if beat.is_alive():
            beat.join()

    @staticmethod
    def _safe(action: Callable[[], Any]) -> None:
        try:
            action()
        except StaleLeaseError:
            logger.warning("lease lost before the failure could be recorded")
