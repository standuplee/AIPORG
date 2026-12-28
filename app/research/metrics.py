"""Deterministic monthly metrics for one issue run (implementation spec §10, P0-F).

Numbers are computed here, never by the LLM. Every figure keeps its denominator, and a channel that
was not collected is reported as such, never as zero (spec T18).

* posts per channel — valid unique documents of the month: cleaned opinion posts (ACCEPTED), fact-search
  news published in the period, imports published in the period. Undated posts are reported as
  ``held`` and stay out of shares and trends. Comments are counted separately from posts.
* share — channel posts / all channel posts × 100 (null when there are none).
* weekly — KST 1~7 / 8~14 / 15~21 / 22~28 / 29~month end, by publish date.
* keywords — document frequency of noun phrases that actually occur in the valid documents.
* topic interest — distinct documents behind each discussion topic, 5 stars relative to the top topic.
* sentiment — per labeled reaction, public and stakeholder separately; 0 → 분석 불가, 1~2 → 방향 판단
  어려움, below ``MIN_RATIO_SAMPLE`` → counts only, no percentages.
* provisional — includes reactions/topics still PENDING; final metrics use APPROVED ones only.
"""

from __future__ import annotations

import argparse
import calendar
import json
import math
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Optional

from sqlalchemy import Engine, select

from app.orchestration.cache import cache_key, canonical_json
from app.orchestration.models import (
    orchestration_metadata,
    research_discoveries,
    research_document_versions,
    research_documents,
    research_import_batches,
    research_import_items,
    research_metrics,
    research_queries,
    research_search_pages,
)
from app.orchestration.repository import Clock, _system_clock_ms
from app.search.deduplicator import normalize_title

KST = timezone(timedelta(hours=9))
METRIC_VERSION = "metrics-v1"
MIN_RATIO_SAMPLE = 10  # spec §10 initial value
TOP_KEYWORDS = 40  # the report drops generic words and shows 20
COMMENT_SUFFIX = "_COMMENT"
REGION_SHORT = {"충청남도": "충남", "충청북도": "충북", "경상남도": "경남", "경상북도": "경북", "전라남도": "전남",
                "전라북도": "전북", "전북특별자치도": "전북", "강원특별자치도": "강원", "경기도": "경기",
                "제주특별자치도": "제주", "세종특별자치시": "세종"}

def week_bucket(day: date) -> str:
    last = calendar.monthrange(day.year, day.month)[1]
    for lo, hi in ((1, 7), (8, 14), (15, 21), (22, 28)):
        if lo <= day.day <= hi:
            return f"{lo}~{hi}일"
    return f"29~{last}일"


def stars(value: int, top: int) -> Optional[int]:
    if value <= 0 or top <= 0:
        return None
    return max(1, min(5, math.ceil(5 * value / top)))


def sentiment_summary(labels: list[dict]) -> dict[str, Any]:
    counts = Counter(l["sentiment"] for l in labels)
    n = sum(counts.values())
    out: dict[str, Any] = {"n": n, "counts": {k: counts.get(k, 0) for k in ("positive", "neutral", "negative", "mixed")}}
    if n == 0:
        out["judgement"] = "분석 불가"
    elif n < 3:
        out["judgement"] = "방향 판단 어려움"
    elif n < MIN_RATIO_SAMPLE:
        out["judgement"] = f"표본 {n}건으로 비율 미산출 (대표성 없음)"
    else:
        out["judgement"] = "표본 기준 비율 (대표성 없음)"
        out["ratios"] = {k: round(100 * v / n, 1) for k, v in out["counts"].items()}
    return out


class MetricsService:
    def __init__(self, engine: Engine, *, clock: Clock = _system_clock_ms, stopwords: Iterable[str] = ()) -> None:
        self._engine, self._clock = engine, clock
        self._stopwords = {w.casefold() for w in stopwords}

    def compute(self, run_id: str, *, provisional: bool, store: bool = True) -> dict[str, Any]:
        """``store=False`` for screens that only show the numbers (no snapshot row per page view)."""

        return self.compute_runs([run_id], provisional=provisional, store=store)

    def compute_runs(self, run_ids: list[str], *, provisional: bool, store: bool = True,
                     name: Optional[str] = None) -> dict[str, Any]:
        """Metrics of one issue, or of several issue runs reported as one issue (e.g. SOC = one run per project).

        A document found by more than one run is counted once; topics with the same name are one topic whose
        documents are the union. All runs must cover the same period. A group snapshot is not stored (its runs'
        own snapshots stay as they are)."""

        from app.research.clean import FILTER_VERSION, Decision
        from app.research.collect import CollectionRepository
        from app.research.findings import FindingsRepository
        from app.orchestration.repository import TaskRepository

        if not run_ids:
            raise ValueError("no runs to compute")
        tasks = TaskRepository(self._engine)
        configs = [tasks.run_config(r) for r in run_ids]
        periods = {(c["issue"]["start_date"], c["issue"]["end_date"]) for c in configs}
        if len(periods) != 1:
            raise ValueError(f"runs cover different periods: {sorted(periods)}")
        issue = dict(configs[0]["issue"])
        if name:
            issue["issue"] = name
        start, end = date.fromisoformat(issue["start_date"]), date.fromisoformat(issue["end_date"])
        collection = CollectionRepository(self._engine)
        issue_ids = []
        for run_id, cfg in zip(run_ids, configs):
            issue_id = collection.issue_id(run_id, cfg["issue"]["issue"])
            if issue_id is None:
                raise LookupError(f"run {run_id} has no collected issue yet")
            issue_ids.append(issue_id)

        def in_period(ms: Optional[int]) -> Optional[date]:
            if ms is None:
                return None
            day = datetime.fromtimestamp(ms / 1000, tz=timezone.utc).astimezone(KST).date()
            return day if start <= day <= end else None

        posts: dict[str, dict[str, Any]] = {}  # document id → {channel, day, comment}
        held: Counter = Counter()
        held_seen: set[tuple[str, str]] = set()  # (channel, document) so a group counts an undated post once

        def hold(channel: str, document_id: str) -> None:
            if (channel, document_id) not in held_seen:
                held_seen.add((channel, document_id))
                held[channel] += 1

        titles: set[str] = set()
        imported_ids: set[str] = set()
        pages: list = []
        for run_id, issue_id in zip(run_ids, issue_ids):
            # opinion posts: cleaning decisions, channel of the query that found them
            for doc in collection.issue_documents(issue_id, "OPINION_CORPUS", FILTER_VERSION):
                if doc["decision"] == Decision.ACCEPTED.value:
                    day = doc["result"].published_at.astimezone(KST).date() if doc["result"].published_at else None
                    posts.setdefault(doc["document_id"], {"channel": doc["channel"], "day": day, "comment": False})
                elif doc["decision"] == Decision.HELD.value:
                    hold(doc["channel"], doc["document_id"])
            with self._engine.connect() as conn:
                # fact-search news published in the period (one document once, whatever query found it)
                news = conn.execute(
                    select(research_documents.c.id, research_documents.c.published_at_ms, research_queries.c.channel,
                           research_discoveries.c.item_json)
                    .join(research_discoveries, research_discoveries.c.document_id == research_documents.c.id)
                    .join(research_queries, research_queries.c.id == research_discoveries.c.query_id)
                    .where(research_queries.c.issue_id == issue_id, research_queries.c.purpose != "OPINION_CORPUS",
                           research_queries.c.channel == "NEWS")).all()
                # the same article from Naver and Google News can be two documents when its press URL is unknown
                for row in sorted(news, key=lambda r: r.id):
                    day = in_period(row.published_at_ms)
                    title = normalize_title(json.loads(row.item_json).get("title", ""))
                    if day and row.id not in posts and not (title and title in titles):
                        titles.add(title)
                        posts[row.id] = {"channel": "NEWS", "day": day, "comment": False}
                # imports published in the period; comments apart
                imported = conn.execute(
                    select(research_import_items.c.document_id, research_import_items.c.period, research_documents.c.type,
                           research_documents.c.published_at_ms)
                    .join(research_import_batches, research_import_batches.c.id == research_import_items.c.batch_id)
                    .join(research_documents, research_documents.c.id == research_import_items.c.document_id)
                    .where(research_import_batches.c.run_id == run_id, research_import_items.c.status == "ACCEPTED")).all()
                for row in imported:
                    comment = row.type.endswith(COMMENT_SUFFIX)
                    channel = row.type.removesuffix(COMMENT_SUFFIX)
                    if row.period == "IN_PERIOD":
                        imported_ids.add(row.document_id)
                        posts.setdefault(row.document_id, {"channel": channel, "day": in_period(row.published_at_ms),
                                                           "comment": comment})
                    elif row.period == "UNKNOWN" and not comment:
                        hold(channel, row.document_id)
                pages += conn.execute(
                    select(research_queries.c.channel, research_search_pages.c.status, research_search_pages.c.item_count)
                    .join(research_queries, research_queries.c.id == research_search_pages.c.query_id)
                    .where(research_queries.c.issue_id == issue_id)).all()
        with self._engine.connect() as conn:
            api_found = {r[0] for r in conn.execute(select(research_discoveries.c.document_id)).all()}

        page_status: dict[str, Counter] = defaultdict(Counter)
        reviewed: Counter = Counter()
        for channel, status, items in pages:
            page_status[channel][status] += 1
            reviewed[channel] += items or 0

        post_count = Counter(p["channel"] for p in posts.values() if not p["comment"])
        comment_count = Counter(p["channel"] for p in posts.values() if p["comment"])
        total = sum(post_count.values())
        channel_names = sorted(set(post_count) | set(comment_count) | set(page_status) | set(held))
        channels = []
        for ch in channel_names:
            statuses = page_status.get(ch, Counter())
            if not statuses:
                status = "IMPORTED" if (post_count[ch] or comment_count[ch] or held[ch]) else "NOT_ATTEMPTED"
            elif statuses.get("SUCCESS", 0) == 0 and statuses.get("ACCESS_REQUIRED", 0):
                status = "ACCESS_BLOCKED"
            elif sum(v for k, v in statuses.items() if k != "SUCCESS"):
                status = "PARTIAL"
            else:
                status = "COMPLETE"
            channels.append({
                "channel": ch, "status": status, "posts": post_count[ch], "comments": comment_count[ch],
                "held_undated": held[ch], "share": round(100 * post_count[ch] / total, 1) if total else None,
                "reviewed_results": reviewed[ch] or None,
                "valid_rate": round(post_count[ch] / reviewed[ch], 3) if reviewed[ch] else None,
            })

        weekly = Counter(week_bucket(p["day"]) for p in posts.values() if p["day"] and not p["comment"])
        daily_news = Counter(p["day"].isoformat() for p in posts.values()
                             if p["day"] and not p["comment"] and p["channel"] == "NEWS")
        peaks = [{"date": d, "posts": n} for d, n in sorted(daily_news.items(), key=lambda kv: (-kv[1], kv[0]))[:3]]
        buckets = [week_bucket(date(start.year, start.month, d)) for d in (1, 8, 15, 22, 29)
                   if d <= calendar.monthrange(start.year, start.month)[1]]
        trend = [{"week": b, "posts": weekly.get(b, 0)} for b in buckets] if start.month == end.month else None

        protected: list[str] = []
        for run_id, cfg in zip(run_ids, configs):
            plan = next(iter(tasks.stage_results(run_id, "plan").values()), {})
            # each member's own issue name was its search word too, so it is not reported as a keyword
            protected += [*plan.get("protected_terms", []), *([cfg["issue"]["issue"]] if name else [])]
        keywords = self._keywords(list(posts), issue, list(dict.fromkeys(protected)))
        browser = sum(1 for doc_id in imported_ids if doc_id not in api_found)

        findings = FindingsRepository(self._engine)
        wanted = {"APPROVED"} if not provisional else {"APPROVED", "PENDING"}
        topic_docs: dict[str, dict[str, Any]] = {}
        for issue_id in issue_ids:
            for t in findings.current(issue_id, "topic"):
                if t["status"] not in wanted:
                    continue
                row = topic_docs.setdefault(t["payload"]["topic"], {"status": t["status"], "docs": set()})
                row["docs"] |= {e["document_id"] for e in t["evidence"] if e["document_id"]}
                if t["status"] == "PENDING":
                    row["status"] = "PENDING"
        topic_rows = [{"topic": k, "status": v["status"], "documents": len(v["docs"])} for k, v in topic_docs.items()]
        top = max((t["documents"] for t in topic_rows), default=0)
        for t in topic_rows:
            t["stars"] = stars(t["documents"], top)
        topic_rows.sort(key=lambda t: -t["documents"])

        reactions = []
        seen_quotes: set[tuple[str, str]] = set()
        for issue_id in issue_ids:
            for r in findings.current(issue_id, "reaction"):
                # across runs the same quote can be found twice; within one run every reaction counts
                key = (r["payload"].get("quote", ""), r["payload"].get("channel", "")) if len(run_ids) > 1 else (r["id"], "")
                if r["status"] in wanted and key not in seen_quotes:
                    seen_quotes.add(key)
                    reactions.append(r)
        labeled = [r["payload"]["label"] for r in reactions if r["payload"].get("label")]
        sentiment = {
            "public": sentiment_summary([l for l in labeled if l.get("public")]),
            # officials, politicians, organizations and reporters; a speaker the text does not name is neither
            "stakeholder": sentiment_summary([l for l in labeled if l["author_type"] not in ("public", "unknown")]),
            "unknown_author": sentiment_summary([l for l in labeled if l["author_type"] == "unknown"]),
            "unlabeled": len(reactions) - len(labeled),
            "reactions": len(reactions),
            "by_author": dict(Counter(l["author_type"] for l in labeled)),
        }

        limits = []
        for c in channels:
            if c["status"] in ("NOT_ATTEMPTED", "ACCESS_BLOCKED"):
                limits.append(f"{c['channel']}: {c['status']} (0건이 아니라 미수집)")
            if c["held_undated"]:
                limits.append(f"{c['channel']}: 게시일 미상 {c['held_undated']}건은 비율·추이에서 제외")
        if provisional:
            limits.append("잠정 통계: 검수 전(PENDING) 논점·반응 포함")

        payload = {
            "metric_version": METRIC_VERSION, "provisional": provisional, "issue": issue["issue"],
            "period": [issue["start_date"], issue["end_date"]], "total_posts": total,
            "total_comments": sum(comment_count.values()), "channels": channels, "weekly": trend,
            "keywords": keywords, "browser_contribution": browser, "news_peaks": peaks, "topics": topic_rows, "sentiment": sentiment,
            "limits": limits,
        }
        if len(run_ids) > 1:
            payload["members"] = [c["issue"]["issue"] for c in configs]
        if store and len(run_ids) == 1:
            self._store(run_ids[0], f"issue:{issue['issue']}", provisional, payload)
        return payload

    def _keywords(self, document_ids: list[str], issue: dict[str, Any], issue_terms: Iterable[str] = ()) -> list[dict[str, Any]]:
        """The issue's own words (its name, protected terms, region) are what every document was searched
        for, so they are not reported as keywords; nor are fragments of them ("소나무", "선충")."""

        from app.analytics.service import _extract_keyword_tokens
        from app.search.opinion import GENERIC_KEYWORDS

        if not document_ids:
            return []
        with self._engine.connect() as conn:
            rows = conn.execute(select(research_document_versions.c.document_id, research_document_versions.c.title,
                                       research_document_versions.c.text)
                                .where(research_document_versions.c.document_id.in_(document_ids))).all()
        text: dict[str, str] = defaultdict(str)
        for row in rows:
            text[row.document_id] += f" {row.title} {row.text}"
        stop = {w.casefold() for w in GENERIC_KEYWORDS} | self._stopwords
        region = issue.get("region", "")
        own = [re.sub(r"\s+", "", t).casefold() for t in (issue["issue"], region, REGION_SHORT.get(region, ""), *issue_terms) if t]
        df: Counter = Counter()
        for doc_id, body in text.items():
            squashed = re.sub(r"\s+", "", body).casefold()
            terms = {t for t in _extract_keyword_tokens(body) if len(t) >= 2 and t.casefold() not in stop
                     and not any(re.sub(r"\s+", "", t).casefold() in w for w in own)}
            df.update(t for t in terms if re.sub(r"\s+", "", t).casefold() in squashed)  # must occur verbatim
        ranked = sorted(df.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_KEYWORDS]
        return [{"rank": i, "keyword": k, "doc_count": n} for i, (k, n) in enumerate(ranked, 1)]

    def _store(self, run_id: str, scope: str, provisional: bool, payload: dict[str, Any]) -> None:
        with self._engine.begin() as conn:
            conn.execute(research_metrics.insert().values(
                run_id=run_id, scope_key=scope, metric_version=METRIC_VERSION, provisional=int(provisional),
                input_hash=cache_key(payload=payload), payload_json=canonical_json(payload),
                created_at_ms=self._clock()))

    def latest(self, run_id: str, *, provisional: Optional[bool] = None) -> Optional[dict[str, Any]]:
        query = select(research_metrics.c.payload_json).where(research_metrics.c.run_id == run_id)
        if provisional is not None:
            query = query.where(research_metrics.c.provisional == int(provisional))
        with self._engine.connect() as conn:
            raw = conn.execute(query.order_by(research_metrics.c.id.desc()).limit(1)).scalar_one_or_none()
        return json.loads(raw) if raw else None


def render_text(m: dict[str, Any]) -> str:
    lines = [f"[{m['issue']}] {m['period'][0]}~{m['period'][1]} {'잠정' if m['provisional'] else '확정'} 통계",
             f"게시물 {m['total_posts']}건, 댓글 {m['total_comments']}건 (검색 API가 아닌 가져온 자료로 처음 확보 {m['browser_contribution']}건)"]
    for c in m["channels"]:
        share = "-" if c["share"] is None else f"{c['share']}%"
        lines.append(f"  {c['channel']:<10} {c['status']:<14} 게시물 {c['posts']:>4} ({share}) 댓글 {c['comments']}"
                     f" 날짜미상 {c['held_undated']}")
    if m["weekly"]:
        lines.append("주별: " + ", ".join(f"{w['week']} {w['posts']}" for w in m["weekly"]))
    lines.append("키워드: " + ", ".join(f"{k['keyword']}({k['doc_count']})" for k in m["keywords"][:20]))
    for t in m["topics"]:
        lines.append(f"  논점 {t['topic']}: 문서 {t['documents']}건 {'★' * (t['stars'] or 0)}")
    s = m["sentiment"]
    for who in ("public", "stakeholder", "unknown_author"):
        part = s[who]
        ratio = f" {part['ratios']}" if "ratios" in part else ""
        lines.append(f"감성({ {'public': '시민', 'stakeholder': '이해관계자', 'unknown_author': '주체 미상'}[who] }): n={part['n']} {part['counts']} — {part['judgement']}{ratio}")
    lines.append(f"반응 {s['reactions']}건 중 라벨 없음 {s['unlabeled']}건, 주체별 {s['by_author']}")
    lines += [f"한계: {x}" for x in m["limits"]]
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> None:
    """./.venv/bin/python -m app.research.metrics --run-id <id> [--provisional]"""

    from app.research.pipeline import _repository

    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--provisional", action="store_true", help="include reactions/topics not yet reviewed")
    args = parser.parse_args(argv)
    repo = _repository()
    print(render_text(MetricsService(repo.engine).compute(args.run_id, provisional=args.provisional)))


if __name__ == "__main__":
    main()
