from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect

from app.orchestration.models import orchestration_metadata
from app.orchestration.repository import TaskRepository, TaskStatus, create_orchestration_engine
from app.orchestration.worker import TaskResult, Worker


def _config(url: str) -> Config:
    config = Config("alembic_v2.ini")
    config.set_main_option("sqlalchemy.url", url)
    return config


def test_migration_creates_and_drops_research_tables(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'orch.db'}"
    command.upgrade(_config(url), "head")
    tables = set(inspect(create_engine(url)).get_table_names())
    assert set(orchestration_metadata.tables) <= tables

    command.downgrade(_config(url), "20261019_000003")
    tables = set(inspect(create_engine(url)).get_table_names())
    assert not set(orchestration_metadata.tables) & tables
    assert "documents" in tables  # 2.0 tables untouched


def test_worker_runs_against_migrated_schema(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'orch.db'}"
    command.upgrade(_config(url), "head")
    repo = TaskRepository(create_orchestration_engine(url))
    run_id = repo.create_run({"region": "충청남도", "start": "2026-10-01", "end_exclusive": "2026-11-01"})
    task_id = repo.enqueue(run_id, "plan", "run", {"issues": ["소나무재선충병"]})

    assert Worker(repo, {"plan": lambda t: TaskResult({"ok": True})}, worker_id="w").run_until_idle() == 1
    assert repo.get_task(task_id)["status"] == TaskStatus.COMPLETED.value
    assert [e["event_type"] for e in repo.events(run_id)][-1] == "task_completed"
