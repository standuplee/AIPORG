"""Versioned facts, discussion topics and reactions with evidence and an append-only review log
(implementation spec §9·§12, P0-E).

* A finding is identified per issue by a stable ``entity_key`` (a reaction by its post, a topic by its
  normalized name, a fact by its normalized text). Saving the same payload again changes nothing; a
  changed payload becomes a new version and the earlier version stays.
* A reaction's quote must appear verbatim (whitespace ignored) in its source document's stored text.
  If it does not, the reaction is stored EXCLUDED with that reason and cannot be approved (spec T10).
* ``review`` takes the version the reviewer looked at; if a newer version exists the decision is
  refused (spec §15: 409). Every decision is appended to ``research_reviews`` with reviewer and time.
"""

from __future__ import annotations

import argparse
import json
import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Optional

from sqlalchemy import Connection, Engine, Table, func, select

from app.orchestration.cache import cache_key, canonical_json
from app.orchestration.models import (
    research_document_versions,
    research_evidence,
    research_facts,
    research_reactions,
    research_reviews,
    research_topics,
)
from app.orchestration.repository import Clock, _system_clock_ms

TABLES: dict[str, Table] = {"fact": research_facts, "topic": research_topics, "reaction": research_reactions}
DECISIONS = {"approve": "APPROVED", "exclude": "EXCLUDED", "hold": "HELD"}


class ReviewConflict(RuntimeError):
    """The reviewer saw an older version than the current one (HTTP 409 in the API)."""


class ReviewRefused(RuntimeError):
    """The decision is not allowed, e.g. approving a reaction without a verified quote."""


@dataclass
class Evidence:
    document_id: Optional[str]
    result_id: Optional[str] = None
    quote: Optional[str] = None
    locator: Optional[str] = None


@dataclass
class Finding:
    kind: str  # fact | topic | reaction
    entity_key: str
    payload: dict[str, Any]
    evidence: list[Evidence]


def squash(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def norm_key(text: str) -> str:
    return squash(text).casefold()[:400]


class FindingsRepository:
    def __init__(self, engine: Engine, *, clock: Clock = _system_clock_ms) -> None:
        self._engine, self._clock = engine, clock

    # ------------------------------------------------------------------ save
    def save_on(self, conn: Connection, issue_id: str, findings: Iterable[Finding], *,
                replace_kinds: Iterable[str] = ()) -> dict[str, int]:
        """Store findings inside the caller's transaction. Returns counts of new, unchanged, excluded, superseded.

        ``replace_kinds``: this batch is the whole current analysis for those kinds (a rerun of the stage), so an
        unreviewed finding it no longer contains gets a SUPERSEDED version. Reviewed ones keep the reviewer's call.
        """

        findings = list(findings)
        counts = {"new": 0, "unchanged": 0, "excluded": 0, "superseded": 0, "kept_reviewed": 0}
        for kind in replace_kinds:
            table = TABLES[kind]
            keep = {f.entity_key for f in findings if f.kind == kind}
            latest = select(table.c.entity_key, func.max(table.c.version).label("v")).where(
                table.c.issue_id == issue_id).group_by(table.c.entity_key).subquery()
            stale = conn.execute(select(table).join(latest, (table.c.entity_key == latest.c.entity_key)
                                                    & (table.c.version == latest.c.v))
                                 .where(table.c.issue_id == issue_id, table.c.status == "PENDING")).mappings().all()
            for row in stale:
                if row["entity_key"] in keep:
                    continue
                conn.execute(table.insert().values(
                    id=uuid.uuid4().hex, issue_id=issue_id, entity_key=row["entity_key"], version=row["version"] + 1,
                    payload_json=row["payload_json"], payload_hash=row["payload_hash"], status="SUPERSEDED",
                    status_reason="not in the latest analysis", created_at_ms=self._clock()))
                counts["superseded"] += 1
        for finding in findings:
            table = TABLES[finding.kind]
            payload_hash = cache_key(payload=finding.payload)
            current = conn.execute(select(table).where(table.c.issue_id == issue_id, table.c.entity_key == finding.entity_key)
                                   .order_by(table.c.version.desc()).limit(1)).mappings().first()
            if current is not None and current["payload_hash"] == payload_hash:
                counts["unchanged"] += 1
                continue
            if current is not None and current["status"] not in ("PENDING", "SUPERSEDED"):
                counts["kept_reviewed"] += 1  # a rerun never overwrites a reviewer's decision or correction
                continue
            status, reason = "PENDING", None
            verified = []
            for ev in finding.evidence:
                ok = bool(ev.quote) and ev.document_id is not None and \
                    squash(ev.quote) in squash(self._document_text(conn, ev.document_id))
                verified.append(ok)
            if finding.kind == "reaction" and not any(verified):
                status, reason = "EXCLUDED", "quote not found in the source document"
                counts["excluded"] += 1
            entity_id = uuid.uuid4().hex
            conn.execute(table.insert().values(
                id=entity_id, issue_id=issue_id, entity_key=finding.entity_key,
                version=(current["version"] + 1) if current else 1, payload_json=canonical_json(finding.payload),
                payload_hash=payload_hash, status=status, status_reason=reason, created_at_ms=self._clock()))
            for ev, ok in zip(finding.evidence, verified):
                conn.execute(research_evidence.insert().values(
                    entity_type=finding.kind, entity_id=entity_id, document_id=ev.document_id, result_id=ev.result_id,
                    quote=ev.quote, quote_verified=int(ok), locator=ev.locator))
            counts["new"] += 1
        return counts

    def _document_text(self, conn: Connection, document_id: str) -> str:
        rows = conn.execute(select(research_document_versions.c.title, research_document_versions.c.text).where(
            research_document_versions.c.document_id == document_id)).all()
        return " ".join(f"{r.title} {r.text}" for r in rows)

    # ---------------------------------------------------------------- review
    def review(self, kind: str, entity_id: str, entity_version: int, decision: str, *,
               reason: Optional[str] = None, reviewer: Optional[str] = None) -> dict[str, Any]:
        table = TABLES[kind]
        status = DECISIONS.get(decision, decision.upper())
        if status not in DECISIONS.values():
            raise ValueError(f"unknown decision {decision!r}")
        with self._engine.begin() as conn:
            row = conn.execute(select(table).where(table.c.id == entity_id)).mappings().one()
            latest = conn.execute(select(func.max(table.c.version)).where(
                table.c.issue_id == row["issue_id"], table.c.entity_key == row["entity_key"])).scalar_one()
            if row["version"] != entity_version or latest != entity_version:
                raise ReviewConflict(f"{kind} {row['entity_key']} is at version {latest}, reviewed {entity_version}")
            if status == "APPROVED" and kind == "reaction":
                verified = conn.execute(select(func.count()).where(
                    research_evidence.c.entity_type == kind, research_evidence.c.entity_id == entity_id,
                    research_evidence.c.quote_verified == 1)).scalar_one()
                if not verified:
                    raise ReviewRefused("a reaction can only be approved with a quote found in its source")
            conn.execute(table.update().where(table.c.id == entity_id).values(status=status, status_reason=reason))
            conn.execute(research_reviews.insert().values(
                entity_type=kind, entity_id=entity_id, entity_version=entity_version, decision=status, reason=reason,
                reviewer=reviewer, reviewed_at_ms=self._clock()))
        return {"entity_id": entity_id, "version": entity_version, "status": status}

    def correct(self, kind: str, entity_id: str, entity_version: int, updates: dict[str, Any], decision: str, *,
                reason: Optional[str] = None, reviewer: Optional[str] = None) -> dict[str, Any]:
        """A reviewer's correction (e.g. the speaker or sentiment of a reaction, the date of a fact): a new version
        with the corrected payload and the decision, the evidence carried over, and the review recorded."""

        table = TABLES[kind]
        status = DECISIONS.get(decision, decision.upper())
        if status not in DECISIONS.values():
            raise ValueError(f"unknown decision {decision!r}")
        with self._engine.begin() as conn:
            row = conn.execute(select(table).where(table.c.id == entity_id)).mappings().one()
            latest = conn.execute(select(func.max(table.c.version)).where(
                table.c.issue_id == row["issue_id"], table.c.entity_key == row["entity_key"])).scalar_one()
            if row["version"] != entity_version or latest != entity_version:
                raise ReviewConflict(f"{kind} {row['entity_key']} is at version {latest}, reviewed {entity_version}")
            evidence = conn.execute(select(research_evidence).where(
                research_evidence.c.entity_type == kind, research_evidence.c.entity_id == entity_id)).mappings().all()
            if status == "APPROVED" and kind == "reaction" and not any(e["quote_verified"] for e in evidence):
                raise ReviewRefused("a reaction can only be approved with a quote found in its source")
            payload = json.loads(row["payload_json"])
            for key, value in updates.items():
                payload[key] = {**payload[key], **value} if isinstance(value, dict) and isinstance(payload.get(key), dict) \
                    else value
            new_id = uuid.uuid4().hex
            conn.execute(table.insert().values(
                id=new_id, issue_id=row["issue_id"], entity_key=row["entity_key"], version=entity_version + 1,
                payload_json=canonical_json(payload), payload_hash=cache_key(payload=payload), status=status,
                status_reason=reason, created_at_ms=self._clock()))
            for e in evidence:
                conn.execute(research_evidence.insert().values(
                    entity_type=kind, entity_id=new_id, document_id=e["document_id"], result_id=e["result_id"],
                    quote=e["quote"], quote_verified=e["quote_verified"], locator=e["locator"]))
            conn.execute(research_reviews.insert().values(
                entity_type=kind, entity_id=new_id, entity_version=entity_version + 1, decision=status,
                reason=reason or f"수정: {', '.join(updates)}", reviewer=reviewer, reviewed_at_ms=self._clock()))
        return {"entity_id": new_id, "version": entity_version + 1, "status": status}

    # ----------------------------------------------------------------- reads
    def current(self, issue_id: str, kind: str, *, status: Optional[str] = None) -> list[dict[str, Any]]:
        """Latest version of each finding, with its evidence."""

        table = TABLES[kind]
        with self._engine.connect() as conn:
            latest = select(table.c.entity_key, func.max(table.c.version).label("v")).where(
                table.c.issue_id == issue_id).group_by(table.c.entity_key).subquery()
            query = select(table).join(latest, (table.c.entity_key == latest.c.entity_key) & (table.c.version == latest.c.v)) \
                .where(table.c.issue_id == issue_id)
            if status:
                query = query.where(table.c.status == status)
            rows = [dict(r) for r in conn.execute(query.order_by(table.c.created_at_ms, table.c.entity_key)).mappings()]
            for row in rows:
                row["payload"] = json.loads(row.pop("payload_json"))
                row["evidence"] = [dict(e) for e in conn.execute(select(research_evidence).where(
                    research_evidence.c.entity_type == kind, research_evidence.c.entity_id == row["id"])).mappings()]
        return rows

    def reviews(self, entity_id: str) -> list[dict[str, Any]]:
        with self._engine.connect() as conn:
            return [dict(r) for r in conn.execute(select(research_reviews).where(
                research_reviews.c.entity_id == entity_id).order_by(research_reviews.c.id)).mappings()]


# ---------------------------------------------------------- builders
def reaction_findings(candidates, documents: dict[str, Optional[str]],
                      labels: Optional[dict[str, dict]] = None) -> list[Finding]:
    """``OpinionCandidates.candidates`` → findings; ``documents`` maps result_id → document id.

    ``labels`` (app/research/labels.py) adds who is speaking and the sentiment; an unlabeled
    reaction keeps ``label: null`` and is counted as unlabeled, not guessed.
    """

    labels = labels or {}
    return [Finding("reaction", f"reaction:{c.result_id}", {
        "result_id": c.result_id, "channel": c.channel, "title": c.title, "url": c.url, "quote": c.reaction_evidence,
        "verification_reason": c.verification_reason, "relevance_reason": c.relevance_reason,
        "label": labels.get(c.result_id),
    }, [Evidence(documents.get(c.result_id), c.result_id, c.reaction_evidence, c.url)]) for c in candidates]


def topic_findings(topics, documents: dict[str, Optional[str]]) -> list[Finding]:
    return [Finding("topic", f"topic:{norm_key(t.topic)}", {
        "topic": t.topic, "summary": t.summary, "source_result_ids": list(t.source_result_ids),
    }, [Evidence(documents.get(i), i) for i in t.source_result_ids]) for t in topics]


_FULL_DATE = re.compile(r"(\d{4})[-.년/\s]+(\d{1,2})(?:[-.월/\s]+(\d{1,2}))?")


def period_of_text(value: Optional[str], start, end) -> str:
    """IN_PERIOD / BACKGROUND / AFTER_PERIOD for a date written in a source ("2025-10-21", "2026년 8월"),
    UNKNOWN when no year and month can be read (a bare "8월" is not guessed)."""

    from datetime import date as _date

    found = _FULL_DATE.search(value or "")
    if not found:
        return "UNKNOWN"
    year, month = int(found.group(1)), int(found.group(2))
    if not 1 <= month <= 12:
        return "UNKNOWN"
    day = int(found.group(3)) if found.group(3) else None
    if day is None:  # month precision: compare months
        key, lo, hi = (year, month), (start.year, start.month), (end.year, end.month)
    else:
        try:
            key, lo, hi = _date(year, month, day), start, end
        except ValueError:
            return "UNKNOWN"
    if key < lo:
        return "BACKGROUND"
    if key > hi:
        return "AFTER_PERIOD"
    return "IN_PERIOD"


def fact_findings(fact, documents: dict[str, Optional[str]], start=None, end=None) -> list[Finding]:
    """Key facts and timeline items. With a period, each dated item says whether it happened inside it;
    events before the period are BACKGROUND (spec §4) and are not presented as this month's facts."""

    def period(text: Optional[str]) -> Optional[str]:
        return period_of_text(text, start, end) if start and end else None

    out = [Finding("fact", f"kf:{norm_key(f.fact)}", {"type": "key_fact", "fact": f.fact, "period": period(f.fact),
                                                      "source_result_ids": list(f.source_result_ids)},
                   [Evidence(documents.get(i), i) for i in f.source_result_ids]) for f in fact.key_facts]
    out += [Finding("fact", f"tl:{norm_key((t.date or '') + ' ' + t.event)}", {
        "type": "timeline", "date": t.date, "event": t.event, "period": period(t.date or t.event),
        "source_result_ids": list(t.source_result_ids)},
        [Evidence(documents.get(i), i) for i in t.source_result_ids]) for t in fact.timeline]
    return out


# ---------------------------------------------------------------- CLI
def main(argv: Optional[list[str]] = None) -> None:
    """
    ./.venv/bin/python -m app.research.findings list --run-id <id> [--kind reaction] [--status PENDING]
    ./.venv/bin/python -m app.research.findings decide --run-id <id> --kind reaction --id <entity id> \
        --version 1 --decision approve|exclude|hold [--reason "…"] [--reviewer 이름]
    """

    from app.research.collect import CollectionRepository
    from app.research.pipeline import _repository

    parser = argparse.ArgumentParser(description=main.__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    ls = sub.add_parser("list")
    ls.add_argument("--run-id", required=True)
    ls.add_argument("--kind", choices=list(TABLES), default="reaction")
    ls.add_argument("--status")
    dc = sub.add_parser("decide")
    dc.add_argument("--run-id", required=True)
    dc.add_argument("--kind", choices=list(TABLES), required=True)
    dc.add_argument("--id", required=True)
    dc.add_argument("--version", type=int, required=True)
    dc.add_argument("--decision", choices=list(DECISIONS), required=True)
    dc.add_argument("--reason")
    dc.add_argument("--reviewer")
    args = parser.parse_args(argv)

    repo = _repository()
    findings = FindingsRepository(repo.engine)
    if args.command == "decide":
        try:
            print(findings.review(args.kind, args.id, args.version, args.decision, reason=args.reason,
                                  reviewer=args.reviewer))
        except (ReviewConflict, ReviewRefused) as exc:
            raise SystemExit(f"거부: {exc}")
        return
    issue_id = CollectionRepository(repo.engine).issue_id(args.run_id, repo.run_config(args.run_id)["issue"]["issue"])
    for row in findings.current(issue_id, args.kind, status=args.status):
        p = row["payload"]
        label = p.get("quote") or p.get("topic") or p.get("fact") or p.get("event")
        verified = sum(e["quote_verified"] for e in row["evidence"])
        print(f"{row['id']} v{row['version']} {row['status']:<8} {label[:80]}"
              + (f"  [인용 확인 {verified}]" if args.kind == "reaction" else f"  [근거 {len(row['evidence'])}]"))


if __name__ == "__main__":
    main()
