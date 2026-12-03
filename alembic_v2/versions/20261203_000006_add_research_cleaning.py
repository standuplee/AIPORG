"""Add cleaning decisions and the exploration round of search pages (implementation spec §7·§8, P0-C).

Revision ID: 20261203_000006
Revises: 20261203_000005
Create Date: 2026-12-03 00:00:06
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261203_000006"
down_revision: Union[str, Sequence[str], None] = "20261203_000005"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("research_search_pages") as batch:
        batch.add_column(sa.Column("round", sa.Integer, nullable=False, server_default="0"))
    op.create_table(
        "research_issue_documents",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("issue_id", sa.String(32), sa.ForeignKey("research_issues.id", ondelete="CASCADE"), nullable=False),
        sa.Column("document_id", sa.String(32), sa.ForeignKey("research_documents.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("purpose", sa.String(32), nullable=False),
        sa.Column("filter_version", sa.String(32), nullable=False),
        sa.Column("round", sa.Integer, nullable=False),
        sa.Column("decision", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(32), nullable=False),
        sa.Column("duplicate_group", sa.String(32)),
        sa.Column("signals_json", sa.Text, nullable=False),
        sa.Column("decided_at_ms", sa.BigInteger, nullable=False),
        sa.UniqueConstraint("issue_id", "document_id", "purpose", "filter_version", name="uq_research_issue_documents"),
    )


def downgrade() -> None:
    op.drop_table("research_issue_documents")
    with op.batch_alter_table("research_search_pages") as batch:
        batch.drop_column("round")
