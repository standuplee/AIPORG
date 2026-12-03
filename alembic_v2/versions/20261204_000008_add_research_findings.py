"""Add versioned findings, evidence, append-only reviews and the LLM call log (implementation spec §9·§12, P0-E).

Revision ID: 20261204_000008
Revises: 20261204_000007
Create Date: 2026-12-04 00:00:08
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261204_000008"
down_revision: Union[str, Sequence[str], None] = "20261204_000007"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

FINDINGS = ("research_facts", "research_topics", "research_reactions")


def upgrade() -> None:
    for name in FINDINGS:
        op.create_table(
            name,
            sa.Column("id", sa.String(32), primary_key=True),
            sa.Column("issue_id", sa.String(32), sa.ForeignKey("research_issues.id", ondelete="CASCADE"), nullable=False),
            sa.Column("entity_key", sa.String(512), nullable=False),
            sa.Column("version", sa.Integer, nullable=False),
            sa.Column("payload_json", sa.Text, nullable=False),
            sa.Column("payload_hash", sa.String(64), nullable=False),
            sa.Column("status", sa.String(16), nullable=False),
            sa.Column("status_reason", sa.Text),
            sa.Column("created_at_ms", sa.BigInteger, nullable=False),
            sa.UniqueConstraint("issue_id", "entity_key", "version", name=f"uq_{name}_version"),
        )
    op.create_table(
        "research_evidence",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("entity_type", sa.String(16), nullable=False),
        sa.Column("entity_id", sa.String(32), nullable=False),
        sa.Column("document_id", sa.String(32), sa.ForeignKey("research_documents.id", ondelete="SET NULL")),
        sa.Column("result_id", sa.String(32)),
        sa.Column("quote", sa.Text),
        sa.Column("quote_verified", sa.Integer, nullable=False, server_default="0"),
        sa.Column("locator", sa.String(512)),
    )
    op.create_table(
        "research_reviews",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("entity_type", sa.String(16), nullable=False),
        sa.Column("entity_id", sa.String(32), nullable=False),
        sa.Column("entity_version", sa.Integer, nullable=False),
        sa.Column("decision", sa.String(16), nullable=False),
        sa.Column("reason", sa.Text),
        sa.Column("reviewer", sa.String(128)),
        sa.Column("reviewed_at_ms", sa.BigInteger, nullable=False),
    )
    op.create_table(
        "research_llm_calls",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("run_id", sa.String(32)),
        sa.Column("task_id", sa.String(32)),
        sa.Column("stage", sa.String(64)),
        sa.Column("model_id", sa.String(256)),
        sa.Column("prompt_hash", sa.String(64)),
        sa.Column("schema_name", sa.String(128)),
        sa.Column("input_hash", sa.String(64)),
        sa.Column("output_hash", sa.String(64)),
        sa.Column("duration_ms", sa.Integer, nullable=False),
        sa.Column("ok", sa.Integer, nullable=False),
        sa.Column("error", sa.Text),
        sa.Column("at_ms", sa.BigInteger, nullable=False),
    )


def downgrade() -> None:
    op.drop_table("research_llm_calls")
    op.drop_table("research_reviews")
    op.drop_table("research_evidence")
    for name in reversed(FINDINGS):
        op.drop_table(name)
