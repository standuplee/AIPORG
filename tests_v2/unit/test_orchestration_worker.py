"""Spec §18 T01·T02·T03·T05 plus dependency, retry, pause and wait-user rules."""

from collections import Counter
from pathlib import Path

import pytest

from app.orchestration.models import orchestration_metadata
from app.orchestration.repository import (
    StaleLeaseError,
    TaskRepository,
    TaskStatus,
    create_orchestration_engine,
)
from app.orchestration.worker import RetryableError, TaskResult, WaitForUser, Worker, backoff_ms


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_790_000_000_000

    def __call__(self) -> int:
        return self.now

    def advance(self, ms: int) -> None:
        self.now += ms


def _setup(tmp_path: Path):
    engine = create_orchestration_engine(f"sqlite:///{tmp_path / 'orch.db'}")
    orchestration_metadata.create_all(engine)
    clock = FakeClock()
    return TaskRepository(engine, clock=clock), clock


def _enqueue_docs(repo, clock, run_id, n):
    ids = []
    for i in range(n):
        ids.append(repo.enqueue(run_id, "fetch", f"doc{i}", {"i": i}))
        clock.advance(1)  # deterministic claim order
    return ids


def _counting_handler(calls: Counter):
    def handler(task):
        calls[task.scope_key] += 1
        return TaskResult({"doc": task.scope_key})
    return handler


def test_t01_restart_after_kill_finishes_only_the_rest(tmp_path: Path) -> None:
    repo, clock = _setup(tmp_path)
    run_id = repo.create_run({"issue": "재선충"})
    _enqueue_docs(repo, clock, run_id, 10)
    calls: Counter = Counter()

    assert Worker(repo, {"fetch": _counting_handler(calls)}, worker_id="a").run_until_idle(max_tasks=6) == 6
    crashed = repo.claim("a", lease_seconds=120)  # 7th task leased, then the process is killed
    assert crashed is not None and crashed.scope_key == "doc6"

    clock.advance(121_000)  # lease expires
    assert Worker(repo, {"fetch": _counting_handler(calls)}, worker_id="b").run_until_idle() == 4

    status = repo.run_status(run_id)
    assert status["completed"] == status["total"] == 10
    assert all(calls[f"doc{i}"] == 1 for i in range(10))  # nothing committed ran twice


def test_t02_kill_before_commit_reruns_kill_after_commit_does_not(tmp_path: Path) -> None:
    repo, clock = _setup(tmp_path)
    run_id = repo.create_run({})
    before, after = _enqueue_docs(repo, clock, run_id, 2)
    calls: Counter = Counter()
    handler = _counting_handler(calls)

    task = repo.claim("a", 120)           # doc0: handler ran, killed before commit
    handler(task)
    task = repo.claim("a", 120)           # doc1: committed, killed right after
    repo.complete(task.id, task.lease_token, handler(task).output)

    clock.advance(121_000)
    Worker(repo, {"fetch": handler}, worker_id="b").run_until_idle()

    assert calls == Counter({"doc0": 2, "doc1": 1})  # external calls are at-least-once
    for task_id in (before, after):
        row = repo.get_task(task_id)
        assert row["status"] == TaskStatus.COMPLETED.value
        assert row["result"] == {"doc": row["scope_key"]}


def test_t03_stale_worker_cannot_overwrite_after_lease_expiry(tmp_path: Path) -> None:
    repo, clock = _setup(tmp_path)
    run_id = repo.create_run({})
    task_id = repo.enqueue(run_id, "analyze", "doc0", {})

    old = repo.claim("a", 120)
    clock.advance(121_000)
    new = repo.claim("b", 120)
    assert new is not None and new.id == task_id and new.lease_token != old.lease_token
    repo.complete(new.id, new.lease_token, {"by": "b"})

    with pytest.raises(StaleLeaseError):
        repo.complete(old.id, old.lease_token, {"by": "a"})
    assert repo.heartbeat(old.id, old.lease_token, 120) is False
    assert repo.get_task(task_id)["result"] == {"by": "b"}


def test_t05_same_task_is_enqueued_once(tmp_path: Path) -> None:
    repo, _ = _setup(tmp_path)
    run_id = repo.create_run({})
    first = repo.enqueue(run_id, "fetch", "doc0", {"url": "https://a", "page": 1})
    again = repo.enqueue(run_id, "fetch", "doc0", {"page": 1, "url": "https://a"})
    assert first == again
    assert repo.run_status(run_id)["total"] == 1


def test_dependent_waits_for_parent(tmp_path: Path) -> None:
    repo, clock = _setup(tmp_path)
    run_id = repo.create_run({})
    parent = repo.enqueue(run_id, "collect", "q1", {})
    clock.advance(1)
    child = repo.enqueue(run_id, "clean", "q1", {}, depends_on=[parent])

    task = repo.claim("a", 120)
    assert task.id == parent
    assert repo.claim("a", 120) is None  # child blocked while parent runs
    repo.complete(task.id, task.lease_token, {})
    assert repo.claim("a", 120).id == child


def test_retryable_error_backs_off_then_finalizes(tmp_path: Path) -> None:
    repo, clock = _setup(tmp_path)
    run_id = repo.create_run({})
    task_id = repo.enqueue(run_id, "llm", "doc0", {}, max_attempts=2)

    def flaky(task):
        raise RetryableError("429", retry_after_s=10)

    worker = Worker(repo, {"llm": flaky}, worker_id="a", rng=lambda: 0.0)
    assert worker.run_once() is True
    row = repo.get_task(task_id)
    assert row["status"] == TaskStatus.FAILED_RETRYABLE.value
    assert row["next_retry_at_ms"] >= clock.now + 10_000

    assert worker.run_once() is False  # not before Retry-After
    clock.advance(10_001)
    assert worker.run_once() is True
    assert repo.get_task(task_id)["status"] == TaskStatus.FAILED_FINAL.value


def test_unexpected_error_is_final_and_selectively_retryable(tmp_path: Path) -> None:
    repo, _ = _setup(tmp_path)
    run_id = repo.create_run({})
    task_id = repo.enqueue(run_id, "llm", "doc0", {})
    Worker(repo, {"llm": lambda t: (_ for _ in ()).throw(ValueError("bad json"))}, worker_id="a").run_once()
    assert repo.get_task(task_id)["status"] == TaskStatus.FAILED_FINAL.value

    assert repo.requeue(run_id, [TaskStatus.FAILED_FINAL]) == 1
    Worker(repo, {"llm": lambda t: TaskResult({"ok": True})}, worker_id="a").run_once()
    assert repo.get_task(task_id)["status"] == TaskStatus.COMPLETED.value


def test_pause_stops_new_claims_and_resume_continues(tmp_path: Path) -> None:
    repo, _ = _setup(tmp_path)
    run_id = repo.create_run({})
    repo.enqueue(run_id, "fetch", "doc0", {})
    worker = Worker(repo, {"fetch": lambda t: TaskResult({})}, worker_id="a")

    repo.pause_run(run_id)
    assert worker.run_once() is False
    repo.resume_run(run_id)
    assert worker.run_once() is True


def test_wait_for_user_is_not_counted_as_done(tmp_path: Path) -> None:  # spec T09 basis
    repo, _ = _setup(tmp_path)
    run_id = repo.create_run({})
    task_id = repo.enqueue(run_id, "instagram", "capture", {})

    def needs_login(task):
        raise WaitForUser("인스타그램 캡처 필요")

    Worker(repo, {"instagram": needs_login}, worker_id="a").run_once()
    row = repo.get_task(task_id)
    assert row["status"] == TaskStatus.WAITING_USER.value
    assert repo.run_status(run_id)["completed"] == 0


def test_writes_roll_back_with_the_completion(tmp_path: Path) -> None:
    repo, _ = _setup(tmp_path)
    run_id = repo.create_run({})
    task_id = repo.enqueue(run_id, "fetch", "doc0", {})
    task = repo.claim("a", 120)

    def broken_write(conn):
        raise RuntimeError("disk full")

    with pytest.raises(RuntimeError):
        repo.complete(task.id, task.lease_token, {"x": 1}, writes=broken_write)
    row = repo.get_task(task_id)
    assert row["status"] == TaskStatus.RUNNING.value and row["result"] is None


def test_llm_cache_round_trip_keeps_first_value(tmp_path: Path) -> None:
    repo, _ = _setup(tmp_path)
    repo.cache_put("k" * 64, model_id="qwen3:8b", prompt_version="v1", schema_version="s1", output={"a": 1})
    repo.cache_put("k" * 64, model_id="qwen3:8b", prompt_version="v1", schema_version="s1", output={"a": 2})
    assert repo.cache_get("k" * 64) == {"a": 1}
    assert repo.cache_get("x" * 64) is None


def test_backoff_grows_and_respects_retry_after() -> None:
    assert backoff_ms(1, rng=lambda: 0.0) == 1000
    assert backoff_ms(3, rng=lambda: 0.0) == 4000
    assert backoff_ms(20, rng=lambda: 1.0) == 300_000
    assert backoff_ms(1, retry_after_s=30, rng=lambda: 0.0) == 30_000


def test_worker_logs_start_completion_and_failure(tmp_path: Path, caplog) -> None:
    import logging

    repo, _ = _setup(tmp_path)
    run_id = repo.create_run({})
    repo.enqueue(run_id, "fetch", "ok", {})
    repo.enqueue(run_id, "boom", "bad", {})

    def boom(task):
        raise ValueError("깨짐")

    # alembic's fileConfig (run by migration tests earlier in the session) disables existing loggers
    logging.getLogger("app.orchestration.worker").disabled = False
    with caplog.at_level(logging.INFO, logger="app.orchestration.worker"):
        Worker(repo, {"fetch": lambda t: TaskResult({}), "boom": boom}, worker_id="a").run_until_idle()
    text = caplog.text
    assert "▶ fetch:ok 시작 (시도 1/3)" in text
    assert "✔ fetch:ok 완료" in text
    assert "✖ boom:bad 실패" in text and "ValueError: 깨짐" in text


def test_worker_waits_for_a_scheduled_retry_instead_of_exiting(tmp_path: Path) -> None:
    """A timeout schedules a retry seconds later; a CLI run used to exit at once and leave it FAILED_RETRYABLE."""

    def flaky(fails: int, retry_after: float):
        seen = Counter()

        def handler(task):
            seen[task.scope_key] += 1
            if seen[task.scope_key] <= fails:
                raise RetryableError("ReadTimeout", retry_after_s=retry_after)
            return TaskResult({"ok": True})
        return handler

    repo, clock = _setup(tmp_path)
    slept = []

    def sleep(seconds):
        slept.append(seconds)
        clock.advance(int(seconds * 1000))

    run_id = repo.create_run({})
    task_id = repo.enqueue(run_id, "fetch", "doc0", {})
    worker = Worker(repo, {"fetch": flaky(1, 10)}, worker_id="a", rng=lambda: 0.0, sleep=sleep)
    assert worker.run_until_idle(wait_for_retries_s=60) == 2  # failed attempt + retry
    assert repo.get_task(task_id)["status"] == TaskStatus.COMPLETED.value
    assert len(slept) == 1 and 10 <= slept[0] < 11 and repo.next_retry_wait_ms() is None

    # without waiting (the default) or when the retry is further away than the wait, it stops as before
    for wait, retry_after in ((0.0, 10), (5.0, 10)):
        (tmp_path / f"w{wait}").mkdir()
        repo2, clock2 = _setup(tmp_path / f"w{wait}")
        run2 = repo2.create_run({})
        t2 = repo2.enqueue(run2, "fetch", "doc0", {})
        Worker(repo2, {"fetch": flaky(1, retry_after)}, worker_id="a", rng=lambda: 0.0,
               sleep=lambda s: pytest.fail("slept")).run_until_idle(wait_for_retries_s=wait)
        assert repo2.get_task(t2)["status"] == TaskStatus.FAILED_RETRYABLE.value
        assert repo2.next_retry_wait_ms() == 10_000


def test_next_retry_wait_ignores_paused_runs_and_spent_attempts(tmp_path: Path) -> None:
    repo, clock = _setup(tmp_path)
    run_id = repo.create_run({})
    repo.enqueue(run_id, "fetch", "doc0", {})
    task = repo.claim("a", 120)
    repo.fail(task.id, task.lease_token, "429", retry_delay_ms=5_000)
    assert repo.next_retry_wait_ms() == 5_000
    clock.advance(7_000)
    assert repo.next_retry_wait_ms() == 0  # already due
    repo.pause_run(run_id)
    assert repo.next_retry_wait_ms() is None
