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
import time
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
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if heartbeat_seconds >= lease_seconds:
            raise ValueError("heartbeat must be shorter than the lease")
        self._repo = repo
        self._handlers = dict(handlers)
        self._worker_id = worker_id
        self._lease_seconds = lease_seconds
        self._heartbeat_seconds = heartbeat_seconds
        self._rng = rng
        self._sleep = sleep

    def run_once(self) -> bool:
        """Process one ready task. Returns False when nothing is ready."""

        task = self._repo.claim(self._worker_id, self._lease_seconds)
        if task is None:
            return False
        label = f"{task.stage}:{task.scope_key}"
        logger.info("▶ %s 시작 (시도 %d/%d)", label, task.attempt, task.max_attempts)
        started = time.monotonic()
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
            logger.info("✔ %s 완료 (%.1f초) — %s", label, time.monotonic() - started, self._progress(task.run_id))
        except StaleLeaseError:
            logger.warning("⚠ %s 다른 worker가 이어받아 이 결과는 버림", label)
        except WaitForUser as exc:
            self._finish(stop, beat)
            self._safe(lambda: self._repo.wait_user(task.id, task.lease_token, str(exc)))
            logger.warning("⏸ %s 사용자 조치 필요: %s", label, exc)
        except RetryableError as exc:
            self._finish(stop, beat)
            delay = backoff_ms(task.attempt, retry_after_s=exc.retry_after_s, rng=self._rng)
            status = self._safe(lambda: self._repo.fail(task.id, task.lease_token, str(exc), retry_delay_ms=delay))
            if status is not None and status.value == "FAILED_RETRYABLE":
                logger.warning("↻ %s 일시 오류, %.0f초 뒤 재시도 (%.1f초 소요): %s",
                               label, delay / 1000, time.monotonic() - started, exc)
            else:
                logger.error("✖ %s 재시도 횟수 소진으로 실패: %s", label, exc)
        except Exception as exc:  # noqa: BLE001 - every other failure is final for this task
            self._finish(stop, beat)
            self._safe(lambda: self._repo.fail(task.id, task.lease_token, f"{type(exc).__name__}: {exc}",
                                               retry_delay_ms=None))
            logger.error("✖ %s 실패 (%.1f초 소요): %s: %s", label, time.monotonic() - started,
                         type(exc).__name__, exc)
        finally:
            self._finish(stop, beat)
        return True

    def _progress(self, run_id: str) -> str:
        status = self._repo.run_status(run_id)
        return f"전체 {status['completed']}/{status['total']} 완료"

    def run_until_idle(self, max_tasks: Optional[int] = None, *, wait_for_retries_s: float = 0.0) -> int:
        """Process ready tasks until none is left. With ``wait_for_retries_s``, a retry scheduled within that many
        seconds is waited for instead of ending with the task still FAILED_RETRYABLE (e.g. after a timeout)."""

        done = 0
        while max_tasks is None or done < max_tasks:
            if self.run_once():
                done += 1
                continue
            wait_ms = self._repo.next_retry_wait_ms() if wait_for_retries_s > 0 else None
            if wait_ms is None:
                break
            if wait_ms > wait_for_retries_s * 1000:
                logger.info("■ 다음 재시도가 %.0f초 뒤라 기다리지 않음 (resume으로 이어서 실행)", wait_ms / 1000)
                break
            logger.info("⏳ 재시도 예약된 작업 대기 %.0f초", wait_ms / 1000)
            self._sleep(wait_ms / 1000 + 0.05)
        logger.info("■ 처리할 작업 없음 (이번 실행 %d건 처리)", done)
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
    def _safe(action: Callable[[], Any]) -> Any:
        try:
            return action()
        except StaleLeaseError:
            logger.warning("⚠ 다른 worker가 이어받아 실패 기록을 남기지 않음")
            return None
