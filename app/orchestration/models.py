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


# ----------------------------------------------------------- P0-B collection
# Spec §6·§12: search runs page by page; each page, its raw payload and the
# documents it found are committed together. A document found by several
# queries is stored once; every discovery path is kept.

research_issues = Table(
    "research_issues",
    orchestration_metadata,
    Column("id", String(32), primary_key=True),
    Column("run_id", String(32), ForeignKey("research_runs.id", ondelete="CASCADE"), nullable=False),
    Column("name", String(512), nullable=False),
    UniqueConstraint("run_id", "name", name="uq_research_issues_name"),
)

research_queries = Table(
    "research_queries",
    orchestration_metadata,
    Column("id", String(32), primary_key=True),
    Column("issue_id", String(32), ForeignKey("research_issues.id", ondelete="CASCADE"), nullable=False),
    Column("purpose", String(32), nullable=False),
    Column("provider", String(32), nullable=False),
    Column("channel", String(32), nullable=False),
    Column("sort", String(16), nullable=False),
    Column("round", Integer, nullable=False),
    Column("text", String(1024), nullable=False),
    Column("query_hash", String(64), nullable=False),
    Column("parent_id", String(32)),
    Column("reason", Text),
    Column("created_at_ms", BigInteger, nullable=False),
    UniqueConstraint("issue_id", "query_hash", name="uq_research_queries_hash"),
)

research_search_pages = Table(
    "research_search_pages",
    orchestration_metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("query_id", String(32), ForeignKey("research_queries.id", ondelete="CASCADE"), nullable=False),
    Column("cursor_key", String(64), nullable=False),
    Column("raw_ref", String(256)),
    Column("next_cursor", String(64)),
    Column("status", String(24), nullable=False),
    Column("error", Text),
    Column("item_count", Integer, nullable=False),
    Column("fetched_at_ms", BigInteger, nullable=False),
    Column("round", Integer, nullable=False, server_default="0"),  # exploration round that fetched it (P0-C)
    UniqueConstraint("query_id", "cursor_key", name="uq_research_search_pages_cursor"),
)

research_documents = Table(
    "research_documents",
    orchestration_metadata,
    Column("id", String(32), primary_key=True),
    Column("platform", String(32), nullable=False),
    Column("external_key", String(1024), nullable=False),
    Column("canonical_url", String(2048)),
    Column("type", String(32), nullable=False),
    Column("published_at_ms", BigInteger),
    Column("collected_at_ms", BigInteger, nullable=False),
    Column("content_hash", String(64), nullable=False),
    Column("parent_id", String(32)),  # a comment's video/post (P0-D)
    UniqueConstraint("platform", "external_key", name="uq_research_documents_key"),
)

research_document_versions = Table(
    "research_document_versions",
    orchestration_metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("document_id", String(32), ForeignKey("research_documents.id", ondelete="CASCADE"), nullable=False),
    Column("content_hash", String(64), nullable=False),
    Column("title", Text, nullable=False),
    Column("text", Text, nullable=False),
    Column("raw_ref", String(256)),
    Column("created_at_ms", BigInteger, nullable=False),
    Column("meta_json", Text),  # engagement, comment_total vs collected comments (P0-D)
    UniqueConstraint("document_id", "content_hash", name="uq_research_document_versions_hash"),
)

research_discoveries = Table(
    "research_discoveries",
    orchestration_metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("query_id", String(32), ForeignKey("research_queries.id", ondelete="CASCADE"), nullable=False),
    Column("document_id", String(32), ForeignKey("research_documents.id", ondelete="CASCADE"), nullable=False),
    Column("method", String(32), nullable=False),
    Column("cursor_key", String(64), nullable=False),
    Column("rank", Integer, nullable=False),
    Column("item_json", Text, nullable=False),
    Column("observed_at_ms", BigInteger, nullable=False),
    UniqueConstraint("query_id", "document_id", "method", name="uq_research_discoveries_path"),
)


# --------------------------------------------------------------- P0-C clean
research_issue_documents = Table(
    "research_issue_documents",
    orchestration_metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("issue_id", String(32), ForeignKey("research_issues.id", ondelete="CASCADE"), nullable=False),
    Column("document_id", String(32), ForeignKey("research_documents.id", ondelete="CASCADE"), nullable=False),
    Column("purpose", String(32), nullable=False),
    Column("filter_version", String(32), nullable=False),
    Column("round", Integer, nullable=False),
    Column("decision", String(16), nullable=False),
    Column("reason", String(32), nullable=False),
    Column("duplicate_group", String(32)),
    Column("signals_json", Text, nullable=False),
    Column("decided_at_ms", BigInteger, nullable=False),
    UniqueConstraint("issue_id", "document_id", "purpose", "filter_version", name="uq_research_issue_documents"),
)


# -------------------------------------------------------------- P0-D import
research_assets = Table(
    "research_assets",
    orchestration_metadata,
    Column("id", String(64), primary_key=True),  # sha256 of the file
    Column("path", String(512), nullable=False),
    Column("mime", String(64)),
    Column("size", Integer, nullable=False),
    Column("original_name", String(512)),
    Column("created_at_ms", BigInteger, nullable=False),
)

research_import_batches = Table(
    "research_import_batches",
    orchestration_metadata,
    Column("id", String(128), primary_key=True),
    Column("run_id", String(32), ForeignKey("research_runs.id", ondelete="CASCADE"), nullable=False),
    Column("issue_id", String(32), ForeignKey("research_issues.id", ondelete="CASCADE"), nullable=False),
    Column("purpose", String(32), nullable=False),
    Column("source", String(128)),
    Column("received_at_ms", BigInteger, nullable=False),
)

research_import_items = Table(
    "research_import_items",
    orchestration_metadata,
    Column("batch_id", String(128), ForeignKey("research_import_batches.id", ondelete="CASCADE"), primary_key=True),
    Column("item_key", String(256), primary_key=True),
    Column("status", String(16), nullable=False),  # ACCEPTED | REJECTED
    Column("reason", Text),
    Column("document_id", String(32), ForeignKey("research_documents.id", ondelete="SET NULL")),
    Column("platform", String(32)),
    Column("content_type", String(32)),
    Column("collection_method", String(64)),
    Column("period", String(16)),  # IN_PERIOD | BACKGROUND | AFTER_PERIOD | UNKNOWN
    Column("identity_uncertain", Integer, nullable=False, server_default="0"),
    Column("received_at_ms", BigInteger, nullable=False),
)


# ---------------------------------------------------- P0-E findings & review
# Facts, discussion topics and reactions are versioned per issue; every
# version keeps its payload. Evidence links a finding to the document it
# rests on (with the verbatim quote for reactions). Reviews are append-only.


def _finding_table(name: str) -> Table:
    return Table(
        name,
        orchestration_metadata,
        Column("id", String(32), primary_key=True),
        Column("issue_id", String(32), ForeignKey("research_issues.id", ondelete="CASCADE"), nullable=False),
        Column("entity_key", String(512), nullable=False),
        Column("version", Integer, nullable=False),
        Column("payload_json", Text, nullable=False),
        Column("payload_hash", String(64), nullable=False),
        Column("status", String(16), nullable=False),  # PENDING | APPROVED | EXCLUDED | HELD
        Column("status_reason", Text),
        Column("created_at_ms", BigInteger, nullable=False),
        UniqueConstraint("issue_id", "entity_key", "version", name=f"uq_{name}_version"),
    )


research_facts = _finding_table("research_facts")
research_topics = _finding_table("research_topics")
research_reactions = _finding_table("research_reactions")

research_evidence = Table(
    "research_evidence",
    orchestration_metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("entity_type", String(16), nullable=False),  # fact | topic | reaction
    Column("entity_id", String(32), nullable=False),
    Column("document_id", String(32), ForeignKey("research_documents.id", ondelete="SET NULL")),
    Column("result_id", String(32)),
    Column("quote", Text),
    Column("quote_verified", Integer, nullable=False, server_default="0"),
    Column("locator", String(512)),
)

research_reviews = Table(
    "research_reviews",
    orchestration_metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("entity_type", String(16), nullable=False),
    Column("entity_id", String(32), nullable=False),
    Column("entity_version", Integer, nullable=False),
    Column("decision", String(16), nullable=False),  # APPROVED | EXCLUDED | HELD
    Column("reason", Text),
    Column("reviewer", String(128)),
    Column("reviewed_at_ms", BigInteger, nullable=False),
)

research_llm_calls = Table(
    "research_llm_calls",
    orchestration_metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("run_id", String(32)),
    Column("task_id", String(32)),
    Column("stage", String(64)),
    Column("model_id", String(256)),
    Column("prompt_hash", String(64)),  # SHA-256 of the system prompt: changes when the prompt changes
    Column("schema_name", String(128)),
    Column("input_hash", String(64)),
    Column("output_hash", String(64)),
    Column("duration_ms", Integer, nullable=False),
    Column("ok", Integer, nullable=False),
    Column("error", Text),
    Column("at_ms", BigInteger, nullable=False),
)


# P0-F: computed monthly metrics (spec §10); recomputed after reviews or imports, never edited
research_metrics = Table(
    "research_metrics",
    orchestration_metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("run_id", String(32), nullable=False),
    Column("scope_key", String(256), nullable=False),
    Column("metric_version", String(32), nullable=False),
    Column("provisional", Integer, nullable=False),
    Column("input_hash", String(64), nullable=False),
    Column("payload_json", Text, nullable=False),
    Column("created_at_ms", BigInteger, nullable=False),
    Index("ix_research_metrics_run", "run_id", "provisional", "id"),
)


# P1-B step 7: one issue's report section; every edit is a new version, CONFIRMED is what the month uses
research_issue_outputs = Table(
    "research_issue_outputs",
    orchestration_metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("run_id", String(32), nullable=False),
    Column("version", Integer, nullable=False),
    Column("status", String(16), nullable=False),  # DRAFT | CONFIRMED
    Column("input_hash", String(64), nullable=False),
    Column("payload_json", Text, nullable=False),
    Column("editor", String(128)),
    Column("created_at_ms", BigInteger, nullable=False),
    UniqueConstraint("run_id", "version", name="uq_research_issue_outputs_version"),
)
