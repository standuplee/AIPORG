"""Add page-by-page collection tables (implementation spec §6·§12, P0-B).

Revision ID: 20261203_000005
Revises: 20261201_000004
Create Date: 2026-12-03 00:00:05

research_issues, research_queries, research_search_pages, research_documents,
research_document_versions, research_discoveries. Same conventions as
20261201_000004: own metadata, ``research_`` prefix, epoch-ms times.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261203_000005"
down_revision: Union[str, Sequence[str], None] = "20261201_000004"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "research_issues",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("run_id", sa.String(32), sa.ForeignKey("research_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(512), nullable=False),
        sa.UniqueConstraint("run_id", "name", name="uq_research_issues_name"),
    )
    op.create_table(
        "research_queries",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("issue_id", sa.String(32), sa.ForeignKey("research_issues.id", ondelete="CASCADE"), nullable=False),
        sa.Column("purpose", sa.String(32), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("channel", sa.String(32), nullable=False),
        sa.Column("sort", sa.String(16), nullable=False),
        sa.Column("round", sa.Integer, nullable=False),
        sa.Column("text", sa.String(1024), nullable=False),
        sa.Column("query_hash", sa.String(64), nullable=False),
        sa.Column("parent_id", sa.String(32)),
        sa.Column("reason", sa.Text),
        sa.Column("created_at_ms", sa.BigInteger, nullable=False),
        sa.UniqueConstraint("issue_id", "query_hash", name="uq_research_queries_hash"),
    )
    op.create_table(
        "research_search_pages",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("query_id", sa.String(32), sa.ForeignKey("research_queries.id", ondelete="CASCADE"), nullable=False),
        sa.Column("cursor_key", sa.String(64), nullable=False),
        sa.Column("raw_ref", sa.String(256)),
        sa.Column("next_cursor", sa.String(64)),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("error", sa.Text),
        sa.Column("item_count", sa.Integer, nullable=False),
        sa.Column("fetched_at_ms", sa.BigInteger, nullable=False),
        sa.UniqueConstraint("query_id", "cursor_key", name="uq_research_search_pages_cursor"),
    )
    op.create_table(
        "research_documents",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("platform", sa.String(32), nullable=False),
        sa.Column("external_key", sa.String(1024), nullable=False),
        sa.Column("canonical_url", sa.String(2048)),
        sa.Column("type", sa.String(32), nullable=False),
        sa.Column("published_at_ms", sa.BigInteger),
        sa.Column("collected_at_ms", sa.BigInteger, nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.UniqueConstraint("platform", "external_key", name="uq_research_documents_key"),
    )
    op.create_table(
        "research_document_versions",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("document_id", sa.String(32), sa.ForeignKey("research_documents.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("title", sa.Text, nullable=False),
        sa.Column("text", sa.Text, nullable=False),
        sa.Column("raw_ref", sa.String(256)),
        sa.Column("created_at_ms", sa.BigInteger, nullable=False),
        sa.UniqueConstraint("document_id", "content_hash", name="uq_research_document_versions_hash"),
    )
    op.create_table(
        "research_discoveries",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("query_id", sa.String(32), sa.ForeignKey("research_queries.id", ondelete="CASCADE"), nullable=False),
        sa.Column("document_id", sa.String(32), sa.ForeignKey("research_documents.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("method", sa.String(32), nullable=False),
        sa.Column("cursor_key", sa.String(64), nullable=False),
        sa.Column("rank", sa.Integer, nullable=False),
        sa.Column("item_json", sa.Text, nullable=False),
        sa.Column("observed_at_ms", sa.BigInteger, nullable=False),
        sa.UniqueConstraint("query_id", "document_id", "method", name="uq_research_discoveries_path"),
    )


def downgrade() -> None:
    op.drop_table("research_discoveries")
    op.drop_table("research_document_versions")
    op.drop_table("research_documents")
    op.drop_table("research_search_pages")
    op.drop_table("research_queries")
    op.drop_table("research_issues")
