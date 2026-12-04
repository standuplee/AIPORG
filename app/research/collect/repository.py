"""The only writer of the collection tables (AGENTS.md rule 3).

``save_page_on`` runs inside the caller's transaction — the collect task's
``complete`` — so "page stored" and "task done" are one commit. Saving the
same page twice is a no-op; the same document found by another query adds a
discovery row, not a second document (spec T04·T05 basis).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterable
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import Connection, Engine, func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.orchestration.cache import cache_key, canonical_json
from app.orchestration.models import (
    research_discoveries,
    research_document_versions,
    research_documents,
    research_import_items,
    research_issue_documents,
    research_issues,
    research_queries,
    research_search_pages,
)
from app.orchestration.repository import Clock, _system_clock_ms
from app.research.collect.collector import CollectStatus, dump_result
from app.search.deduplicator import normalize_url
from app.search.schemas import SearchResult

URL_PLATFORM = "web"  # news, blog, cafe and community posts are identified by their canonical URL


def document_key(result: SearchResult) -> tuple[str, str]:
    return URL_PLATFORM, normalize_url(result.original_url or result.url)


class CollectionRepository:
    def __init__(self, engine: Engine, *, clock: Clock = _system_clock_ms) -> None:
        self._engine = engine
        self._clock = clock

    # ---------------------------------------------------------- issues/queries
    def ensure_issue_on(self, conn: Connection, run_id: str, name: str) -> str:
        found = conn.execute(select(research_issues.c.id).where(
            research_issues.c.run_id == run_id, research_issues.c.name == name)).scalar_one_or_none()
        if found is not None:
            return found
        issue_id = uuid.uuid4().hex
        conn.execute(research_issues.insert().values(id=issue_id, run_id=run_id, name=name))
        return issue_id

    def ensure_query_on(
        self, conn: Connection, issue_id: str, *, purpose: str, provider: str, channel: str, sort: str, text: str,
        round_no: int = 0, parent_id: Optional[str] = None, reason: Optional[str] = None,
    ) -> str:
        """One row per distinct (purpose, provider, channel, sort, text) of an issue: no duplicate query runs."""

        query_hash = cache_key(purpose=purpose, provider=provider, channel=channel, sort=sort,
                               text=" ".join(text.split()))
        found = conn.execute(select(research_queries.c.id).where(
            research_queries.c.issue_id == issue_id, research_queries.c.query_hash == query_hash)).scalar_one_or_none()
        if found is not None:
            return found
        query_id = uuid.uuid4().hex
        conn.execute(research_queries.insert().values(
            id=query_id, issue_id=issue_id, purpose=purpose, provider=provider, channel=channel, sort=sort,
            round=round_no, text=text, query_hash=query_hash, parent_id=parent_id, reason=reason,
            created_at_ms=self._clock(),
        ))
        return query_id

    def get_query(self, query_id: str) -> dict[str, Any]:
        with self._engine.connect() as conn:
            return dict(conn.execute(select(research_queries).where(research_queries.c.id == query_id)).mappings().one())

    # ------------------------------------------------------------------ pages
    def save_page_on(
        self, conn: Connection, query_id: str, cursor_key: str, *, status: CollectStatus, items: Iterable[SearchResult],
        raw_ref: Optional[str], next_cursor: Optional[str], errors: Iterable[str] = (), method: str = "api",
        round_no: int = 0,
    ) -> int:
        """Store one page and its documents. Returns the number of new documents (0 if the page was stored before)."""

        items = list(items)
        now = self._clock()
        inserted = conn.execute(sqlite_insert(research_search_pages).values(
            query_id=query_id, cursor_key=cursor_key, raw_ref=raw_ref, next_cursor=next_cursor, status=status.value,
            error="; ".join(errors) or None, item_count=len(items), fetched_at_ms=now, round=round_no,
        ).on_conflict_do_nothing(index_elements=["query_id", "cursor_key"]))
        if inserted.rowcount == 0:
            return 0
        new_docs = 0
        for rank, item in enumerate(items, start=1):
            platform, key = document_key(item)
            if not key:
                continue
            document_id, created = self._upsert_document(conn, item, platform, key, now)
            new_docs += created
            self._add_version(conn, document_id, item, raw_ref, now)
            conn.execute(sqlite_insert(research_discoveries).values(
                query_id=query_id, document_id=document_id, method=method, cursor_key=cursor_key, rank=rank,
                item_json=canonical_json(dump_result(item)), observed_at_ms=now,
            ).on_conflict_do_nothing(index_elements=["query_id", "document_id", "method"]))
        return new_docs

    def document_ids(self, results: Iterable[SearchResult]) -> dict[str, Optional[str]]:
        """result_id → stored document id (None when the result was never stored)."""

        out: dict[str, Optional[str]] = {}
        with self._engine.connect() as conn:
            for r in results:
                platform, key = document_key(r)
                out[r.result_id] = conn.execute(select(research_documents.c.id).where(
                    research_documents.c.platform == platform,
                    research_documents.c.external_key == key)).scalar_one_or_none()
        return out

    def page(self, query_id: str, cursor_key: str) -> Optional[dict[str, Any]]:
        with self._engine.connect() as conn:
            row = conn.execute(select(research_search_pages).where(
                research_search_pages.c.query_id == query_id,
                research_search_pages.c.cursor_key == cursor_key)).mappings().first()
        return dict(row) if row else None

    # ------------------------------------------------------------------ reads
    def discovered_results(self, query_ids: Iterable[str]) -> list[SearchResult]:
        """Results as the engines returned them, in query order, then page, then rank."""

        ids = list(query_ids)
        if not ids:
            return []
        order = {qid: i for i, qid in enumerate(ids)}
        with self._engine.connect() as conn:
            rows = conn.execute(select(
                research_discoveries.c.query_id, research_discoveries.c.cursor_key,
                research_discoveries.c.rank, research_discoveries.c.item_json,
            ).where(research_discoveries.c.query_id.in_(ids))).all()
        rows = sorted(rows, key=lambda r: (order[r.query_id], _cursor_order(r.cursor_key), r.rank))
        return [SearchResult.model_validate(json.loads(r.item_json)) for r in rows]

    def discovery_paths(self, url: str) -> list[dict[str, Any]]:
        """Every (query, method, page) that found the document at ``url``."""

        with self._engine.connect() as conn:
            document_id = conn.execute(select(research_documents.c.id).where(
                research_documents.c.platform == URL_PLATFORM,
                research_documents.c.external_key == normalize_url(url))).scalar_one_or_none()
            if document_id is None:
                return []
            rows = conn.execute(select(
                research_discoveries.c.query_id, research_discoveries.c.method, research_discoveries.c.cursor_key,
            ).where(research_discoveries.c.document_id == document_id)).mappings().all()
            imported = conn.execute(select(
                research_import_items.c.batch_id, research_import_items.c.item_key,
                research_import_items.c.collection_method,
            ).where(research_import_items.c.document_id == document_id)).mappings().all()
        paths = [dict(r) for r in rows]
        paths += [{"query_id": None, "method": r["collection_method"], "cursor_key": None,
                   "batch_id": r["batch_id"], "item_key": r["item_key"]} for r in imported]
        return paths

    def counts(self) -> dict[str, int]:
        tables = {"documents": research_documents, "versions": research_document_versions,
                  "discoveries": research_discoveries, "pages": research_search_pages, "queries": research_queries}
        with self._engine.connect() as conn:
            return {name: len(conn.execute(select(table.c[next(iter(table.c.keys()))])).all())
                    for name, table in tables.items()}

    # --------------------------------------------------------------- cleaning
    def issue_documents(self, issue_id: str, purpose: str, filter_version: str) -> list[dict[str, Any]]:
        """Every document an issue's ``purpose`` queries found, in discovery order, with its decision if any.

        ``round`` is the exploration round of the page that first found it; ``result`` is that first sighting.
        """

        q, d, p = research_queries, research_discoveries, research_search_pages
        with self._engine.connect() as conn:
            rows = conn.execute(
                # channel of the opinion engine that found it, not the document's first-seen type
                # (a news page first stored by the fact search would otherwise count as a WEB channel)
                select(d.c.id, d.c.document_id, d.c.item_json, p.c.round, q.c.channel)
                .join(q, q.c.id == d.c.query_id)
                .join(p, (p.c.query_id == d.c.query_id) & (p.c.cursor_key == d.c.cursor_key))
                .join(research_documents, research_documents.c.id == d.c.document_id)
                .where(q.c.issue_id == issue_id, q.c.purpose == purpose)
                .order_by(p.c.round, d.c.id)
            ).all()
            decided = {
                r.document_id: r for r in conn.execute(select(research_issue_documents).where(
                    research_issue_documents.c.issue_id == issue_id,
                    research_issue_documents.c.purpose == purpose,
                    research_issue_documents.c.filter_version == filter_version)).all()
            }
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            if row.document_id in out:
                continue
            decision = decided.get(row.document_id)
            out[row.document_id] = {
                "document_id": row.document_id, "round": row.round, "channel": row.channel,
                "result": SearchResult.model_validate(json.loads(row.item_json)),
                "decision": decision.decision if decision else None,
                "reason": decision.reason if decision else None,
            }
        return list(out.values())

    def record_decisions_on(self, conn: Connection, issue_id: str, purpose: str, filter_version: str,
                            decisions: Iterable[dict[str, Any]]) -> None:
        """Insert decisions; a document already decided under this filter version keeps its first decision."""

        now = self._clock()
        for item in decisions:
            conn.execute(sqlite_insert(research_issue_documents).values(
                issue_id=issue_id, document_id=item["document_id"], purpose=purpose, filter_version=filter_version,
                round=item["round"], decision=item["decision"], reason=item["reason"],
                duplicate_group=item.get("duplicate_of"), signals_json=canonical_json(item.get("signals", [])),
                decided_at_ms=now,
            ).on_conflict_do_nothing(index_elements=["issue_id", "document_id", "purpose", "filter_version"]))

    def page_stats(self, issue_id: str, purpose: str, round_no: int) -> dict[str, dict[str, Any]]:
        """Per channel: results reviewed in this round and page statuses other than SUCCESS."""

        q, p = research_queries, research_search_pages
        with self._engine.connect() as conn:
            rows = conn.execute(
                select(q.c.channel, p.c.status, func.count(), func.sum(p.c.item_count))
                .join(q, q.c.id == p.c.query_id)
                .where(q.c.issue_id == issue_id, q.c.purpose == purpose, p.c.round == round_no)
                .group_by(q.c.channel, p.c.status)
            ).all()
        stats: dict[str, dict[str, Any]] = {}
        for channel, status, pages, items in rows:
            entry = stats.setdefault(channel, {"pages": 0, "reviewed": 0, "problems": {}})
            entry["pages"] += pages
            entry["reviewed"] += int(items or 0)
            if status != CollectStatus.SUCCESS.value:
                entry["problems"][status] = entry["problems"].get(status, 0) + pages
        return stats

    def queries_of(self, issue_id: str, purpose: str) -> list[dict[str, Any]]:
        with self._engine.connect() as conn:
            rows = conn.execute(select(research_queries).where(
                research_queries.c.issue_id == issue_id, research_queries.c.purpose == purpose)
                .order_by(research_queries.c.round, research_queries.c.created_at_ms, research_queries.c.id)).mappings().all()
        return [dict(r) for r in rows]

    def issue_id(self, run_id: str, name: str) -> Optional[str]:
        with self._engine.connect() as conn:
            return conn.execute(select(research_issues.c.id).where(
                research_issues.c.run_id == run_id, research_issues.c.name == name)).scalar_one_or_none()

    # ---------------------------------------------------------------- helpers
    def _upsert_document(self, conn: Connection, item: SearchResult, platform: str, key: str, now: int) -> tuple[str, int]:
        found = conn.execute(select(research_documents.c.id).where(
            research_documents.c.platform == platform, research_documents.c.external_key == key)).scalar_one_or_none()
        if found is not None:
            return found, 0
        document_id = uuid.uuid4().hex
        conn.execute(research_documents.insert().values(
            id=document_id, platform=platform, external_key=key, canonical_url=item.original_url or item.url,
            type=item.channel.value, published_at_ms=_ms(item.published_at), collected_at_ms=now,
            content_hash=_content_hash(item),
        ))
        return document_id, 1

    def _add_version(self, conn: Connection, document_id: str, item: SearchResult, raw_ref: Optional[str], now: int) -> None:
        conn.execute(sqlite_insert(research_document_versions).values(
            document_id=document_id, content_hash=_content_hash(item), title=item.title, text=item.snippet,
            raw_ref=raw_ref, created_at_ms=now,
        ).on_conflict_do_nothing(index_elements=["document_id", "content_hash"]))


def _content_hash(item: SearchResult) -> str:
    return cache_key(title=item.title, text=item.snippet)


def _ms(value: Optional[datetime]) -> Optional[int]:
    return int(value.timestamp() * 1000) if value else None


def _cursor_order(cursor: str) -> tuple[int, str]:
    return (int(cursor), "") if cursor.isdigit() else (10**9, cursor)
