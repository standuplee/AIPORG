"""Add manual/browser/API import batches, capture assets and comment parents (implementation spec §6, P0-D).

Revision ID: 20261204_000007
Revises: 20261203_000006
Create Date: 2026-12-04 00:00:07
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261204_000007"
down_revision: Union[str, Sequence[str], None] = "20261203_000006"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("research_documents") as batch:
        batch.add_column(sa.Column("parent_id", sa.String(32)))
    with op.batch_alter_table("research_document_versions") as batch:
        batch.add_column(sa.Column("meta_json", sa.Text))
    op.create_table(
        "research_assets",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("path", sa.String(512), nullable=False),
        sa.Column("mime", sa.String(64)),
        sa.Column("size", sa.Integer, nullable=False),
        sa.Column("original_name", sa.String(512)),
        sa.Column("created_at_ms", sa.BigInteger, nullable=False),
    )
    op.create_table(
        "research_import_batches",
        sa.Column("id", sa.String(128), primary_key=True),
        sa.Column("run_id", sa.String(32), sa.ForeignKey("research_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("issue_id", sa.String(32), sa.ForeignKey("research_issues.id", ondelete="CASCADE"), nullable=False),
        sa.Column("purpose", sa.String(32), nullable=False),
        sa.Column("source", sa.String(128)),
        sa.Column("received_at_ms", sa.BigInteger, nullable=False),
    )
    op.create_table(
        "research_import_items",
        sa.Column("batch_id", sa.String(128), sa.ForeignKey("research_import_batches.id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("item_key", sa.String(256), primary_key=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("reason", sa.Text),
        sa.Column("document_id", sa.String(32), sa.ForeignKey("research_documents.id", ondelete="SET NULL")),
        sa.Column("platform", sa.String(32)),
        sa.Column("content_type", sa.String(32)),
        sa.Column("collection_method", sa.String(64)),
        sa.Column("period", sa.String(16)),
        sa.Column("identity_uncertain", sa.Integer, nullable=False, server_default="0"),
        sa.Column("received_at_ms", sa.BigInteger, nullable=False),
    )


def downgrade() -> None:
    op.drop_table("research_import_items")
    op.drop_table("research_import_batches")
    op.drop_table("research_assets")
    with op.batch_alter_table("research_document_versions") as batch:
        batch.drop_column("meta_json")
    with op.batch_alter_table("research_documents") as batch:
        batch.drop_column("parent_id")
