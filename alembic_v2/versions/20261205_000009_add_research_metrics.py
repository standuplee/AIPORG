"""Store computed monthly metrics with their input hash (implementation spec §10, P0-F).

Revision ID: 20261205_000009
Revises: 20261204_000008
Create Date: 2026-12-05 00:00:09
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261205_000009"
down_revision: Union[str, Sequence[str], None] = "20261204_000008"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "research_metrics",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("run_id", sa.String(32), nullable=False),
        sa.Column("scope_key", sa.String(256), nullable=False),
        sa.Column("metric_version", sa.String(32), nullable=False),
        sa.Column("provisional", sa.Integer, nullable=False),
        sa.Column("input_hash", sa.String(64), nullable=False),
        sa.Column("payload_json", sa.Text, nullable=False),
        sa.Column("created_at_ms", sa.BigInteger, nullable=False),
    )
    op.create_index("ix_research_metrics_run", "research_metrics", ["run_id", "provisional", "id"])


def downgrade() -> None:
    op.drop_index("ix_research_metrics_run", table_name="research_metrics")
    op.drop_table("research_metrics")
