"""Tables for durable research runs (spec §12, P0-A subset).

Kept on their own metadata (not ``app.models.Base``) so the 2.0 baseline
test that compares the initial revision with ``Base.metadata`` is untouched.
Names carry a ``research_`` prefix because 2.0 already owns ``issues``,
``queries`` and ``reports``. Times are integer epoch milliseconds (UTC) so
SQLite compares them numerically.
"""

from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    Column,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
)

orchestration_metadata = MetaData()

research_runs = Table(
    "research_runs",
    orchestration_metadata,
    Column("id", String(32), primary_key=True),
    Column("config_json", Text, nullable=False),
    Column("status", String(16), nullable=False),
    Column("created_at_ms", BigInteger, nullable=False),
    Column("updated_at_ms", BigInteger, nullable=False),
)

research_tasks = Table(
    "research_tasks",
    orchestration_metadata,
    Column("id", String(32), primary_key=True),
    Column("run_id", String(32), ForeignKey("research_runs.id", ondelete="CASCADE"), nullable=False),
    Column("stage", String(64), nullable=False),
    Column("scope_key", String(512), nullable=False),
    Column("input_hash", String(64), nullable=False),
    Column("payload_json", Text, nullable=False),
    Column("status", String(24), nullable=False),
    Column("attempt", Integer, nullable=False, default=0),
    Column("max_attempts", Integer, nullable=False, default=3),
    Column("lease_token", String(32)),
    Column("lease_owner", String(128)),
    Column("lease_until_ms", BigInteger),
    Column("next_retry_at_ms", BigInteger),
    Column("error", Text),
    Column("result_json", Text),
    Column("created_at_ms", BigInteger, nullable=False),
    Column("updated_at_ms", BigInteger, nullable=False),
    UniqueConstraint("run_id", "stage", "scope_key", "input_hash", name="uq_research_tasks_scope"),
    Index("ix_research_tasks_claim", "status", "next_retry_at_ms"),
    Index("ix_research_tasks_run", "run_id", "status"),
)

research_task_dependencies = Table(
    "research_task_dependencies",
    orchestration_metadata,
    Column("task_id", String(32), ForeignKey("research_tasks.id", ondelete="CASCADE"), primary_key=True),
    Column("depends_on_id", String(32), ForeignKey("research_tasks.id", ondelete="CASCADE"), primary_key=True),
)

research_events = Table(
    "research_events",
    orchestration_metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("run_id", String(32), ForeignKey("research_runs.id", ondelete="CASCADE"), nullable=False),
    Column("task_id", String(32)),
    Column("at_ms", BigInteger, nullable=False),
    Column("level", String(16), nullable=False),
    Column("event_type", String(64), nullable=False),
    Column("payload_json", Text, nullable=False),
    Index("ix_research_events_run", "run_id", "at_ms"),
)

research_llm_results = Table(
    "research_llm_results",
    orchestration_metadata,
    Column("cache_key", String(64), primary_key=True),
    Column("model_id", String(256), nullable=False),
    Column("prompt_version", String(64), nullable=False),
    Column("schema_version", String(64), nullable=False),
    Column("output_json", Text, nullable=False),
    Column("duration_ms", Integer),
    Column("created_at_ms", BigInteger, nullable=False),
)
