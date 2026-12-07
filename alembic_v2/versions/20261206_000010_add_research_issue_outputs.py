"""Store each issue's report section by version (P1-B step 7).

Revision ID: 20261206_000010
Revises: 20261205_000009
Create Date: 2026-12-06 00:00:10
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261206_000010"
down_revision: Union[str, Sequence[str], None] = "20261205_000009"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "research_issue_outputs",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("run_id", sa.String(32), nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("input_hash", sa.String(64), nullable=False),
        sa.Column("payload_json", sa.Text, nullable=False),
        sa.Column("editor", sa.String(128)),
        sa.Column("created_at_ms", sa.BigInteger, nullable=False),
        sa.UniqueConstraint("run_id", "version", name="uq_research_issue_outputs_version"),
    )


def downgrade() -> None:
    op.drop_table("research_issue_outputs")
