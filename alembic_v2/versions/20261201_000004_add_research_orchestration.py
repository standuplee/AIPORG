"""Add durable research run/task tables (implementation spec §12·§13, P0-A).

Revision ID: 20261201_000004
Revises: 20261019_000003
Create Date: 2026-12-01 00:00:04

Tables use their own metadata (app/orchestration/models.py) and a
``research_`` prefix so 2.0 tables and models are unchanged. Times are epoch
milliseconds (UTC).
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261201_000004"
down_revision: Union[str, Sequence[str], None] = "20261019_000003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "research_runs",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("config_json", sa.Text, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("created_at_ms", sa.BigInteger, nullable=False),
        sa.Column("updated_at_ms", sa.BigInteger, nullable=False),
    )
    op.create_table(
        "research_tasks",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("run_id", sa.String(32), sa.ForeignKey("research_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("stage", sa.String(64), nullable=False),
        sa.Column("scope_key", sa.String(512), nullable=False),
        sa.Column("input_hash", sa.String(64), nullable=False),
        sa.Column("payload_json", sa.Text, nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("attempt", sa.Integer, nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer, nullable=False, server_default="3"),
        sa.Column("lease_token", sa.String(32)),
        sa.Column("lease_owner", sa.String(128)),
        sa.Column("lease_until_ms", sa.BigInteger),
        sa.Column("next_retry_at_ms", sa.BigInteger),
        sa.Column("error", sa.Text),
        sa.Column("result_json", sa.Text),
        sa.Column("created_at_ms", sa.BigInteger, nullable=False),
        sa.Column("updated_at_ms", sa.BigInteger, nullable=False),
        sa.UniqueConstraint("run_id", "stage", "scope_key", "input_hash", name="uq_research_tasks_scope"),
    )
    op.create_index("ix_research_tasks_claim", "research_tasks", ["status", "next_retry_at_ms"])
    op.create_index("ix_research_tasks_run", "research_tasks", ["run_id", "status"])
    op.create_table(
        "research_task_dependencies",
        sa.Column("task_id", sa.String(32), sa.ForeignKey("research_tasks.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("depends_on_id", sa.String(32), sa.ForeignKey("research_tasks.id", ondelete="CASCADE"),
                  primary_key=True),
    )
    op.create_table(
        "research_events",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("run_id", sa.String(32), sa.ForeignKey("research_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("task_id", sa.String(32)),
        sa.Column("at_ms", sa.BigInteger, nullable=False),
        sa.Column("level", sa.String(16), nullable=False),
        sa.Column("event_type", sa.String(64), nullable=False),
        sa.Column("payload_json", sa.Text, nullable=False),
    )
    op.create_index("ix_research_events_run", "research_events", ["run_id", "at_ms"])
    op.create_table(
        "research_llm_results",
        sa.Column("cache_key", sa.String(64), primary_key=True),
        sa.Column("model_id", sa.String(256), nullable=False),
        sa.Column("prompt_version", sa.String(64), nullable=False),
        sa.Column("schema_version", sa.String(64), nullable=False),
        sa.Column("output_json", sa.Text, nullable=False),
        sa.Column("duration_ms", sa.Integer),
        sa.Column("created_at_ms", sa.BigInteger, nullable=False),
    )


def downgrade() -> None:
    op.drop_table("research_llm_results")
    op.drop_index("ix_research_events_run", table_name="research_events")
    op.drop_table("research_events")
    op.drop_table("research_task_dependencies")
    op.drop_index("ix_research_tasks_run", table_name="research_tasks")
    op.drop_index("ix_research_tasks_claim", table_name="research_tasks")
    op.drop_table("research_tasks")
    op.drop_table("research_runs")
