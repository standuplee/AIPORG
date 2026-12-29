"""`run_issue` as resumable tasks (implementation spec §3·§13).

The stages and their inputs are the same as ``app.research.runner.run_issue``;
the difference is that every stage commits its result to the
``research_tasks`` table as soon as it finishes. A crash, a Qwen timeout or a
closed laptop costs only the unfinished stage: ``resume`` continues from there.

    plan ─ collect_page × (query × engine) ─ fact_question × N ─ fact_synthesize ─ opinion_plan
    opinion_plan ─ collect_page × (query × engine) ─ opinion_assess:r0 ─ [follow-up pages ─ opinion_assess:r1 …]
    last opinion_assess ─ (community_dates) ─ reaction_candidates ─ save_outputs
                        └ browser_supplement × short channel (WAITING_USER until imported)

Each planning stage enqueues its downstream tasks in the same transaction that
stores its own result, so a re-run can never leave orphan tasks. Opinion
search is a bounded loop (spec §8): every ``opinion_assess`` cleans what was
found, measures each channel and either plans the next round or finishes.

Usage:
    ./.venv/bin/python -m app.research.pipeline start --name coal --region 충청남도 \
        --start 2026-08-01 --end 2026-08-31 --issue "석탄화력폐지지역 특별법" [--max-questions 2]
    ./.venv/bin/python -m app.research.pipeline resume --run-id <id>
    ./.venv/bin/python -m app.research.pipeline retry  --run-id <id>   # failed / waiting tasks again
    ./.venv/bin/python -m app.research.pipeline status --run-id <id>
    ./.venv/bin/python -m app.research.pipeline group  --run-id <id> --name "SOC 확충"   # report several runs as one issue
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from collections.abc import Callable
from datetime import date, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from app.orchestration.repository import ClaimedTask, TaskRepository, TaskStatus
from app.orchestration.worker import Handler, RetryableError, TaskResult, WaitForUser
from app.research.collect import CollectionRepository, RawStore, SearchPageCollector
from app.research.clean import FILTER_VERSION, Cleaner, Decision
from app.research.collect.collector import TRANSIENT, CommunityProvider
from app.research.explore import ExploreConfig, measure, plan_next, supplement_channels
from app.research.findings import FindingsRepository, fact_findings, reaction_findings, topic_findings
from app.research.labels import label_reactions
from app.research.imports import ImportRepository
from app.research.llm_audit import LLMCallRepository, RecordingLLM
from app.research.corpus import build_corpus, save_corpus
from app.research.review import new_session, save_session
from app.schemas.research import IssueInput, QueryExpansionResult, SearchPurpose
from app.search.analyzer import analyze_results, select_for_fetch
from app.search.community_dates import resolve_community_dates
from app.search.documents import FactResearchResult, FetchedDocument
from app.search.fetcher import fetch_documents
from app.search.opinion import (
    LIFE_PROMPT,
    LifeTerms,
    OpinionCandidates,
    _clean_terms,
    _period_words,
    build_queries,
    find_reaction_candidates,
    key_terms,
)
from app.search.deduplicator import deduplicate
from app.search.schemas import SearchChannel, SearchResult
from app.search.google_news import period_query
from app.search.service import FACT_PLAN, OPINION_PLAN
from app.search.synthesizer import synthesize_facts

logger = logging.getLogger("app.research.pipeline")  # not __name__: under `python -m` it is "__main__"

# Bump when the task graph or a stage's payload/result shape changes: a run planned by another
# version cannot be resumed by this code (its queued tasks have the old shape).
PIPELINE_VERSION = 5  # P0-E: page collection, cleaning/exploration loop, imports, findings

PLAN = "plan"
COLLECT_PAGE = "collect_page"
FACT_QUESTION = "fact_question"
FACT_SYNTHESIZE = "fact_synthesize"
OPINION_PLAN_STAGE = "opinion_plan"
OPINION_ASSESS = "opinion_assess"
BROWSER_SUPPLEMENT = "browser_supplement"
COMMUNITY_DATES = "community_dates"
REACTION_CANDIDATES = "reaction_candidates"
SAVE_OUTPUTS = "save_outputs"
FACT_FINDINGS = "fact_findings"  # facts-only runs: save the synthesized facts for review, no opinion stages
# stages that can be run again over the same collection (new imports, new labels), with what depends on them
GOOGLE_NEWS_LIMIT = 30  # per query; the feed returns up to ~100 with no paging
RERUNNABLE = {REACTION_CANDIDATES: [REACTION_CANDIDATES, SAVE_OUTPUTS],
              FACT_SYNTHESIZE: [FACT_SYNTHESIZE, REACTION_CANDIDATES, SAVE_OUTPUTS, FACT_FINDINGS]}
ISSUE_SCOPE = "issue"
RETRY_WAIT_S = 900  # a CLI run waits this long for a scheduled retry (backoff caps at 300 s) instead of exiting
KST = timezone(timedelta(hours=9))


def start_issue_run(
    repo: TaskRepository,
    issue: IssueInput,
    name: str,
    out_dir: Path,
    *,
    max_questions: Optional[int] = None,
    with_community: bool = True,
    explore: Optional[dict[str, Any]] = None,
    group: Optional[str] = None,
    facts_only: bool = False,
) -> str:
    """Create a run with only its plan task; the plan stage adds the rest.

    ``group`` names the report issue this run belongs to when one issue is collected as several runs
    (e.g. SOC 확충 = 보령~대전 고속도로 + 충청내륙철도 + …); see ``issue_output.gather_group``.
    ``facts_only`` runs the fact research alone (no opinion search, reactions or corpus files) — for the facts
    that only appear in reporting on the whole group, such as the total of all projects or what was left out."""

    config = {
        "issue": issue.model_dump(mode="json"),
        "name": name,
        "out_dir": str(out_dir),
        "max_questions": max_questions,
        "with_community": with_community,
        "explore": ExploreConfig.from_dict(explore).to_dict(),
        "pipeline_version": PIPELINE_VERSION,
    }
    if group and group.strip():
        config["group"] = group.strip()
    if facts_only:
        config["facts_only"] = True
    run_id = repo.create_run(config)
    repo.enqueue(run_id, PLAN, ISSUE_SCOPE, {})
    return run_id


def build_handlers(repo: TaskRepository, *, qwen, search, community=None,
                   collection: Optional[CollectionRepository] = None) -> dict[str, Handler]:
    """Stage handlers. Each reads upstream results from the repository, never from memory."""

    collection = collection or CollectionRepository(repo.engine)
    llm_calls = LLMCallRepository(repo.engine)
    findings = FindingsRepository(repo.engine)

    def llm(task: ClaimedTask) -> RecordingLLM:
        """The Qwen service for one task; every call is logged with model, prompt hash, input hash and time."""
        return RecordingLLM(qwen, llm_calls, run_id=task.run_id, task_id=task.id, stage=task.stage)

    def config(task: ClaimedTask) -> dict[str, Any]:
        return repo.run_config(task.run_id)

    def issue_of(task: ClaimedTask) -> IssueInput:
        return IssueInput.model_validate(config(task)["issue"])

    def plan_of(task: ClaimedTask) -> QueryExpansionResult:
        return QueryExpansionResult.model_validate(_one(repo.stage_results(task.run_id, PLAN), PLAN))

    def questions_of(task: ClaimedTask, plan: QueryExpansionResult):
        return plan.research_questions[:config(task)["max_questions"]]

    def fact_query_objects(plan: QueryExpansionResult, question_id: str):
        return [q for q in plan.queries
                if q.research_question_id == question_id and q.search_purpose is not SearchPurpose.OPINION_CORPUS]

    def fact_queries(plan: QueryExpansionResult, question_id: str) -> list[str]:
        return [q.query for q in fact_query_objects(plan, question_id)]

    def provider_named(name: str):
        if name == "community":
            return CommunityProvider(search.community)
        return search.providers[name]

    def opinion_engines() -> list[tuple[str, SearchChannel, str]]:
        engines = list(OPINION_PLAN)
        if getattr(search, "community", None) is not None:
            engines.append(("community", SearchChannel.COMMUNITY, "accuracy"))
        return engines

    def enqueue_pages(conn, task: ClaimedTask, query_id: str, cursors, round_no: int, limit: int) -> list[str]:
        return [repo.enqueue_on(conn, task.run_id, COLLECT_PAGE, f"{query_id}:{cursor}",
                                {"query_id": query_id, "cursor": str(cursor), "limit": limit, "round": round_no},
                                depends_on=[task.id])
                for cursor in cursors]

    def enqueue_opinion_queries(conn, task: ClaimedTask, issue_id: str, texts: list[str], round_no: int,
                                channels: Optional[set[str]], limit: int, reason: str) -> list[str]:
        pages = []
        for text in texts:
            for provider, channel, sort in opinion_engines():
                if channels is not None and channel.value not in channels:
                    continue
                query_id = collection.ensure_query_on(
                    conn, issue_id, purpose=SearchPurpose.OPINION_CORPUS.value, provider=provider,
                    channel=channel.value, sort=sort, text=text, round_no=round_no, reason=reason)
                pages += enqueue_pages(conn, task, query_id, ["1"], round_no, limit)
        return pages

    def opinion_documents(task: ClaimedTask) -> tuple[str, list[dict[str, Any]]]:
        issue_id = collection.issue_id(task.run_id, issue_of(task).issue)
        return issue_id, collection.issue_documents(issue_id, SearchPurpose.OPINION_CORPUS.value, FILTER_VERSION)

    def plan_stage(task: ClaimedTask) -> TaskResult:
        cfg = config(task)
        plan = _run(llm(task).expand(IssueInput.model_validate(cfg["issue"])))
        questions = plan.research_questions[:cfg["max_questions"]]

        fact_ids = [q.id for q in questions if fact_queries(plan, q.id)]
        logger.info("  계획: 조사 질문 %d개 중 %d개 사용, 사실 조사 대상 %d개 (%s), 검색어 %d개",
                    len(plan.research_questions), len(questions), len(fact_ids), ", ".join(fact_ids), len(plan.queries))

        def enqueue_downstream(conn) -> None:
            run_id = task.run_id
            issue_id = collection.ensure_issue_on(conn, run_id, cfg["issue"]["issue"])
            question_tasks = []
            for q in questions:
                queries, page_tasks = [], []
                for query in fact_query_objects(plan, q.id):
                    ids = []
                    for provider, channel, sort in FACT_PLAN:  # same engines as SearchService.search_fact
                        query_id = collection.ensure_query_on(
                            conn, issue_id, purpose=query.search_purpose.value, provider=provider,
                            channel=channel.value, sort=sort, text=query.query)
                        ids.append(query_id)
                        page_tasks.append(repo.enqueue_on(conn, run_id, COLLECT_PAGE, f"{query_id}:1",
                                                          {"query_id": query_id, "cursor": "1"}, depends_on=[task.id]))
                    if "google" in search.providers:
                        # Naver news has no date range; Google News takes the period in the query (spec §5)
                        issue = cfg["issue"]
                        text = period_query(query.query, date.fromisoformat(issue["start_date"]),
                                            date.fromisoformat(issue["end_date"]))
                        query_id = collection.ensure_query_on(
                            conn, issue_id, purpose=query.search_purpose.value, provider="google",
                            channel=SearchChannel.NEWS.value, sort="accuracy", text=text)
                        ids.append(query_id)
                        page_tasks.append(repo.enqueue_on(conn, run_id, COLLECT_PAGE, f"{query_id}:1",
                                                          {"query_id": query_id, "cursor": "1",
                                                           "limit": GOOGLE_NEWS_LIMIT}, depends_on=[task.id]))
                    queries.append({"text": query.query, "query_ids": ids})
                if queries:
                    question_tasks.append(repo.enqueue_on(conn, run_id, FACT_QUESTION, q.id,
                                                          {"question_id": q.id, "queries": queries},
                                                          depends_on=[task.id, *page_tasks]))
            synth = repo.enqueue_on(conn, run_id, FACT_SYNTHESIZE, ISSUE_SCOPE,
                                    {"question_ids": [q.id for q in questions]},
                                    depends_on=[task.id, *question_tasks])
            next_stage = FACT_FINDINGS if cfg.get("facts_only") else OPINION_PLAN_STAGE
            repo.enqueue_on(conn, run_id, next_stage, ISSUE_SCOPE, {}, depends_on=[synth])

        return TaskResult(plan.model_dump(mode="json"), writes=enqueue_downstream)

    def collect_page_stage(task: ClaimedTask) -> TaskResult:
        query = collection.get_query(task.payload["query_id"])
        cursor = task.payload["cursor"]
        collector = SearchPageCollector(provider_named(query["provider"]), limit=task.payload.get("limit", 10),
                                        max_pages=int(cursor))  # follow-up pages are planned by opinion_assess
        page = collector.search(query["text"], SearchChannel(query["channel"]), query["sort"], cursor)
        label = f"{query['provider']}/{query['channel']}/{query['sort']} '{query['text']}' p{cursor}"
        if page.status in TRANSIENT and task.attempt < task.max_attempts:
            raise RetryableError(f"{label}: {page.status.value} {'; '.join(page.errors)}",
                                 retry_after_s=page.retry_after_s)
        raw_ref = RawStore(Path(config(task)["out_dir"]) / "raw").put(page.raw) if page.raw is not None else None
        logger.info("  수집 %s: %s %d건%s", label, page.status.value, len(page.items),
                    f" ({'; '.join(page.errors)})" if page.errors else "")

        def save_page(conn) -> None:
            collection.save_page_on(conn, query["id"], cursor, status=page.status, items=page.items,
                                    raw_ref=raw_ref, next_cursor=page.next_cursor, errors=page.errors,
                                    round_no=task.payload.get("round", 0))

        return TaskResult({"status": page.status.value, "items": len(page.items), "next_cursor": page.next_cursor,
                           "raw_ref": raw_ref}, writes=save_page)

    def fact_question_stage(task: ClaimedTask) -> TaskResult:
        issue, plan = issue_of(task), plan_of(task)
        question = next(q for q in plan.research_questions if q.id == task.payload["question_id"])
        hits: dict[str, SearchResult] = {}
        for query in task.payload["queries"]:  # stored pages, in the order search_fact would have merged them
            for result in deduplicate(collection.discovered_results(query["query_ids"])):
                hits.setdefault(result.result_id, result)
        analysis = _run(analyze_results(llm(task), issue, plan.decomposition, question, list(hits.values())))
        picked = [a.result for a in select_for_fetch(analysis)]
        docs = _run(fetch_documents(picked, question.id))
        logger.info("  %s: 검색어 %d개 → 결과 %d건 → 관련 %d건 → 본문 확보 %d건",
                    question.id, len(fact_queries(plan, question.id)), len(hits), len(picked),
                    sum(1 for d in docs if d.text))
        return TaskResult({
            "relevant": [_dump_result(r) for r in picked],
            "fetched": [d.model_dump(mode="json") for d in docs if d.text],
        })

    def fact_synthesize_stage(task: ClaimedTask) -> TaskResult:
        issue, plan = issue_of(task), plan_of(task)
        questions = questions_of(task, plan)
        per_question = repo.stage_results(task.run_id, FACT_QUESTION)
        relevant: dict[str, SearchResult] = {}
        fetched: dict[str, FetchedDocument] = {}
        for question in questions:  # question order, as in run_issue
            part = per_question.get(question.id)
            if part is None:
                continue
            for raw in part["relevant"]:
                result = SearchResult.model_validate(raw)
                relevant.setdefault(result.result_id, result)
            for raw in part["fetched"]:
                doc = FetchedDocument.model_validate(raw)
                fetched.setdefault(doc.result_id, doc)
        logger.info("  사실 종합: 질문 %d개, 관련 결과 %d건, 본문 문서 %d건", len(questions), len(relevant), len(fetched))
        # the month's own documents first (by search date, else the fetched page's date), KST, end inclusive
        def published(result_id: str):
            when = (relevant[result_id].published_at if result_id in relevant else None) or fetched[result_id].published_at
            return when.astimezone(KST).date() if when else None

        in_period = {rid for rid in fetched if (day := published(rid)) and issue.start_date <= day <= issue.end_date}
        logger.info("  사실 종합 문서: 기간 내 %d건 우선", len(in_period))
        fact = _run(synthesize_facts(llm(task), issue, questions, list(fetched.values()), in_period=in_period))
        logger.info("  사실 종합 결과: 핵심 사실 %d개, 일정 %d개", len(fact.key_facts), len(fact.timeline))
        used = dict.fromkeys(i for f in [*fact.key_facts, *fact.timeline] for i in f.source_result_ids)
        fact_sources = {i: [relevant[i].title, relevant[i].original_url or relevant[i].url] for i in used if i in relevant}
        return TaskResult({
            "fact": fact.model_dump(mode="json"),
            "fact_sources": fact_sources,
            "relevant": [_dump_result(r) for r in relevant.values()],
            "fetched": [d.model_dump(mode="json") for d in fetched.values()],
        })

    def opinion_plan_stage(task: ClaimedTask) -> TaskResult:
        cfg, issue = config(task), issue_of(task)
        explore = ExploreConfig.from_dict(cfg.get("explore"))
        fact = FactResearchResult.model_validate(_synth(repo, task)["fact"])
        queries = build_queries(issue, fact)
        engines = opinion_engines()
        logger.info("  여론 탐색 계획: 중립 질의 %d개 × 엔진 %d개 (%s)", len(queries), len(engines),
                    ", ".join(f"{p}/{c.value}" for p, c, _ in engines))

        def enqueue_round0(conn) -> None:
            issue_id = collection.ensure_issue_on(conn, task.run_id, issue.issue)
            pages = enqueue_opinion_queries(conn, task, issue_id, queries, 0, None, explore.per_query_limit,
                                            "base neutral query")
            repo.enqueue_on(conn, task.run_id, OPINION_ASSESS, "r0", {"round": 0}, depends_on=[task.id, *pages])

        return TaskResult({"queries": queries}, writes=enqueue_round0)

    def opinion_assess_stage(task: ClaimedTask) -> TaskResult:
        cfg, issue, plan = config(task), issue_of(task), plan_of(task)
        explore = ExploreConfig.from_dict(cfg.get("explore"))
        round_no = task.payload["round"]
        purpose = SearchPurpose.OPINION_CORPUS.value
        issue_id, docs = opinion_documents(task)

        cleaner = Cleaner(issue, key_terms(issue, plan.decomposition))
        for doc in docs:
            if doc["decision"] in (Decision.ACCEPTED.value, Decision.HELD.value):
                cleaner.remember(doc["document_id"], doc["result"])
        undecided = [d for d in docs if d["decision"] is None]
        cleaner.observe([d["result"] for d in undecided])
        decisions = []
        for doc in undecided:
            judgement = cleaner.judge(doc["document_id"], doc["result"])
            doc["decision"], doc["reason"] = judgement.decision.value, judgement.reason.value
            decisions.append({"document_id": doc["document_id"], "round": doc["round"], "decision": doc["decision"],
                              "reason": doc["reason"], "duplicate_of": judgement.duplicate_of,
                              "signals": judgement.signals})

        channels = sorted({c.value for _, c, _ in opinion_engines()})
        cov = measure(round_no, docs, collection.page_stats(issue_id, purpose, round_no), channels)
        nxt = plan_next(explore, round_no, cov)
        for ch, c in cov.items():
            logger.info("  r%d %s: 검토 %d건 → 신규 유효 %d건, 누적 유효 %d건·날짜 미상 %d건, 기간 적합 %s, 관련 %s, 광고 %s%s",
                        round_no, ch, c.reviewed, c.new_valid, c.accepted, c.held, _pct(c.period_fit),
                        _pct(c.relevance), _pct(c.spam_share), f", 접근 문제 {c.problems}" if c.problems else "")

        base_queries = repo.stage_results(task.run_id, OPINION_PLAN_STAGE)[ISSUE_SCOPE]["queries"]
        short = set(nxt.short_channels)
        follow_texts: list[str] = []
        deeper: list[str] = []
        if "deeper_pages" in nxt.actions:
            deeper = [q["id"] for q in collection.queries_of(issue_id, purpose)
                      if q["round"] == 0 and q["channel"] in short]
        if "period_words" in nxt.actions:
            follow_texts += [f"{q} {w}" for q in base_queries[:2] for w in _period_words(issue)[:2]]
        if "policy_life_terms" in nxt.actions:
            follow_texts += policy_life_queries(task, issue, base_queries)
        follow_texts = [t for t in dict.fromkeys(follow_texts)][:explore.max_queries_per_round]

        stop_reason = nxt.stop_reason
        if stop_reason is None and not (deeper or follow_texts):
            stop_reason = "no_followup"
        supplements = supplement_channels(explore, cov) if stop_reason else {}
        if stop_reason:
            logger.info("  여론 탐색 종료 (r%d, %s); 보완 요청 채널: %s", round_no, stop_reason,
                        ", ".join(f"{k}({v})" for k, v in supplements.items()) or "없음")
        else:
            logger.info("  r%d 추가 탐색: 부족 채널 %s, 깊은 페이지 %d개 질의, 새 질의 %d개 (%s)", round_no + 1,
                        ", ".join(sorted(short)), len(deeper), len(follow_texts), ", ".join(nxt.actions))

        def write(conn) -> None:
            collection.record_decisions_on(conn, issue_id, purpose, FILTER_VERSION, decisions)
            if stop_reason is None:
                pages = []
                for query_id in deeper:
                    pages += enqueue_pages(conn, task, query_id, explore.deep_pages, round_no + 1,
                                           explore.per_query_limit)
                pages += enqueue_opinion_queries(conn, task, issue_id, follow_texts, round_no + 1, short,
                                                 explore.per_query_limit, ",".join(nxt.actions))
                repo.enqueue_on(conn, task.run_id, OPINION_ASSESS, f"r{round_no + 1}", {"round": round_no + 1},
                                depends_on=[task.id, *pages])
                return
            last = task.id
            if cfg["with_community"]:
                last = repo.enqueue_on(conn, task.run_id, COMMUNITY_DATES, ISSUE_SCOPE, {}, depends_on=[last])
            reactions = repo.enqueue_on(conn, task.run_id, REACTION_CANDIDATES, ISSUE_SCOPE, {}, depends_on=[last])
            repo.enqueue_on(conn, task.run_id, SAVE_OUTPUTS, ISSUE_SCOPE,
                            {"name": cfg["name"], "out_dir": cfg["out_dir"]}, depends_on=[reactions])
            for channel, reason in supplements.items():
                repo.enqueue_on(conn, task.run_id, BROWSER_SUPPLEMENT, channel,
                                {"channel": channel, "reason": reason}, depends_on=[task.id])

        return TaskResult({
            "round": round_no,
            "decided": len(decisions),
            "coverage": {ch: c.to_dict() for ch, c in cov.items()},
            "plan": {**nxt.to_dict(), "stop_reason": stop_reason},
            "follow_up": {"deeper_query_ids": deeper, "queries": follow_texts},
            "supplements": supplements,
        }, writes=write)

    def policy_life_queries(task: ClaimedTask, issue: IssueInput, base_queries: list[str]) -> list[str]:
        """Round 2: policy names from the fact research and everyday terms (Qwen), checked in code."""

        fact = FactResearchResult.model_validate(_synth(repo, task)["fact"])
        aliases = set(_region_aliases(issue.region))
        policy = [t for t in [*fact.organizations, *fact.locations] if t not in aliases]
        try:
            life = _run(llm(task).chat(LIFE_PROMPT, json.dumps({"issue": issue.issue, "region": issue.region},
                                                          ensure_ascii=False), LifeTerms)).terms
        except Exception:  # noqa: BLE001 - widening is best effort; policy terms still apply
            logger.warning("  생활어 생성 실패: 정책 용어만 사용", exc_info=True)
            life = []
        extra = _clean_terms([*policy[:4], *life], issue, 8)
        return [f"{base_queries[0]} {t}" for t in extra] if base_queries else []

    def opinion_corpus(task: ClaimedTask) -> tuple[list[SearchResult], dict[str, int]]:
        """Accepted and undated (held) posts in discovery order, plus exclusion reason counts."""

        _, docs = opinion_documents(task)
        kept = [d for d in docs if d["decision"] in (Decision.ACCEPTED.value, Decision.HELD.value)]
        corpus = [d["result"] for d in kept]
        excluded: dict[str, int] = {}
        for d in docs:
            if d["decision"] in (Decision.EXCLUDED.value, Decision.REVIEW.value):
                excluded[d["reason"].lower()] = excluded.get(d["reason"].lower(), 0) + 1
        return corpus, excluded

    def community_dates_stage(task: ClaimedTask) -> TaskResult:
        corpus, _ = opinion_corpus(task)
        if community is None:  # run started with community, resumed without a collector
            return TaskResult({"corpus": [_dump_result(r) for r in corpus],
                               "log": {"round": "community_dates", "skipped": True}})
        corpus, dates = _run(resolve_community_dates(community, corpus, issue_of(task)))
        logger.info("  커뮤니티 게시일: %s", ", ".join(f"{k} {v}" for k, v in dates.items()))
        return TaskResult({"corpus": [_dump_result(r) for r in corpus], "log": {"round": "community_dates", **dates}})

    def reaction_candidates_stage(task: ClaimedTask) -> TaskResult:
        issue, plan = issue_of(task), plan_of(task)
        corpus, excluded = opinion_corpus(task)
        search_log = [{"round": r["round"], "coverage": r["coverage"], "plan": r["plan"], "follow_up": r["follow_up"],
                       "supplements": r["supplements"]}
                      for _, r in sorted(repo.stage_results(task.run_id, OPINION_ASSESS).items(),
                                         key=lambda kv: kv[1]["round"])]
        dated = repo.stage_results(task.run_id, COMMUNITY_DATES).get(ISSUE_SCOPE)
        if dated is not None:
            corpus = [SearchResult.model_validate(r) for r in dated["corpus"]]
            search_log.append(dated["log"])
        document_ids = collection.document_ids(corpus)
        # imported posts and comments (browser, captures, YouTube) join the same analysis (spec §6)
        imported, skipped = ImportRepository(repo.engine).analysis_documents(task.run_id)
        present = {r.result_id for r in corpus}
        added = 0
        for document_id, result in imported:
            if result.result_id not in present:
                corpus.append(result)
                present.add(result.result_id)
                added += 1
            document_ids[result.result_id] = document_id
        excluded = {**excluded, **skipped}
        if imported or skipped:
            search_log.append({"round": "imports", "added": added, **skipped})
        queries = list(dict.fromkeys(q["text"] for q in collection.queries_of(
            collection.issue_id(task.run_id, issue.issue), SearchPurpose.OPINION_CORPUS.value)))
        found = _run(find_reaction_candidates(llm(task), issue, queries, corpus, excluded, list(plan.protected_terms)))
        logger.info("  반응 후보: 코퍼스 %d건(가져온 자료 %d건 포함) → 관련 글 %d건, 반응 후보 %d건", len(corpus), added,
                    len(found.discussion_posts), len(found.candidates))

        synth = _synth(repo, task)
        fact = FactResearchResult.model_validate(synth["fact"])
        fact_docs = collection.document_ids(SearchResult.model_validate(r) for r in synth["relevant"])
        # who is speaking and how (public vs stakeholder, sentiment) — metrics read these labels
        labels = _run(label_reactions(llm(task), issue, found.candidates))
        logger.info("  반응 라벨: %d/%d건", len(labels), len(found.candidates))
        items = [*fact_findings(fact, fact_docs, issue.start_date, issue.end_date),
                 *topic_findings(found.topics, document_ids),
                 *reaction_findings(found.candidates, document_ids, labels)]
        issue_id = collection.issue_id(task.run_id, issue.issue)
        saved: dict[str, int] = {}

        def save_findings(conn) -> None:
            saved.update(findings.save_on(conn, issue_id, items, replace_kinds=("fact", "topic", "reaction")))
            logger.info("  검수 대상 저장: 사실 %d·논점 %d·반응 %d건 (새 버전 %d, 변경 없음 %d, 인용 불일치 제외 %d)",
                        sum(1 for f in items if f.kind == "fact"), len(found.topics), len(found.candidates),
                        saved["new"], saved["unchanged"], saved["excluded"])
            if saved["superseded"]:
                logger.info("  이전 분석에만 있던 검수 전 항목 %d건은 대체됨(SUPERSEDED)", saved["superseded"])

        return TaskResult({"found": found.model_dump(mode="json"), "search_log": search_log}, writes=save_findings)

    def fact_findings_stage(task: ClaimedTask) -> TaskResult:
        """Facts-only runs: the synthesized key facts and timeline become review items, as the reaction stage
        does for full runs."""

        issue = issue_of(task)
        synth = _synth(repo, task)
        fact = FactResearchResult.model_validate(synth["fact"])
        fact_docs = collection.document_ids(SearchResult.model_validate(r) for r in synth["relevant"])
        items = fact_findings(fact, fact_docs, issue.start_date, issue.end_date)
        issue_id = collection.issue_id(task.run_id, issue.issue)
        saved: dict[str, int] = {}

        def save(conn) -> None:
            saved.update(findings.save_on(conn, issue_id, items, replace_kinds=("fact",)))
            logger.info("  검수 대상 저장(사실 조사만): 사실 %d건 (새 버전 %d, 변경 없음 %d, 인용 불일치 제외 %d)",
                        len(items), saved["new"], saved["unchanged"], saved["excluded"])

        return TaskResult({"facts": len(items)}, writes=save)

    def browser_supplement_stage(task: ClaimedTask) -> TaskResult:
        channel = task.payload["channel"]
        imported = ImportRepository(repo.engine).accepted_count(task.run_id, channel)
        if not imported:
            raise WaitForUser(f"{channel}: {task.payload['reason']} — Chrome 확장·수동 수집 자료를 "
                              f"`./.venv/bin/python -m app.research.imports batch --run-id {task.run_id} --file …`로 넣은 뒤 retry")
        logger.info("  %s 보완 자료 %d건 확인", channel, imported)
        return TaskResult({"channel": channel, "imported": imported})

    def save_outputs_stage(task: ClaimedTask) -> TaskResult:
        issue = issue_of(task)
        synth = _synth(repo, task)
        reactions = _one(repo.stage_results(task.run_id, REACTION_CANDIDATES), REACTION_CANDIDATES)
        fact = FactResearchResult.model_validate(synth["fact"])
        found = OpinionCandidates.model_validate(reactions["found"])
        relevant = [SearchResult.model_validate(r) for r in synth["relevant"]]
        fetched = {d.result_id: d for d in (FetchedDocument.model_validate(r) for r in synth["fetched"])}
        session = new_session(issue, found, fact, synth["fact_sources"])
        corpus = build_corpus(issue, relevant, fetched, found.discussion_posts).model_copy(
            update={"search_log": reactions["search_log"]})
        out_dir = Path(task.payload["out_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        name = task.payload["name"]
        session_path = _atomic_write(out_dir / f"session_{name}.json", lambda p: save_session(p, session))
        corpus_path = _atomic_write(out_dir / f"corpus_{name}.json", lambda p: save_corpus(p, corpus))
        logger.info("  저장: %s, %s (코퍼스 %d건)", session_path, corpus_path, len(corpus.items))
        return TaskResult({
            "session": str(session_path),
            "corpus": str(corpus_path),
            "items": len(corpus.items),
            "dated": sum(1 for item in corpus.items if item.published_at),
        })

    handlers = {
        PLAN: plan_stage,
        COLLECT_PAGE: collect_page_stage,
        FACT_QUESTION: fact_question_stage,
        FACT_SYNTHESIZE: fact_synthesize_stage,
        OPINION_PLAN_STAGE: opinion_plan_stage,
        OPINION_ASSESS: opinion_assess_stage,
        BROWSER_SUPPLEMENT: browser_supplement_stage,
        COMMUNITY_DATES: community_dates_stage,
        REACTION_CANDIDATES: reaction_candidates_stage,
        SAVE_OUTPUTS: save_outputs_stage,
        FACT_FINDINGS: fact_findings_stage,
    }
    return {stage: _transient_as_retryable(handler) for stage, handler in handlers.items()}


def _is_transient(exc: BaseException) -> bool:
    """Timeouts, dropped connections and 429/5xx from Ollama or the search APIs."""

    import requests

    if isinstance(exc, (TimeoutError, ConnectionError, asyncio.TimeoutError,
                        requests.Timeout, requests.ConnectionError)):
        return True
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return exc.response.status_code == 429 or exc.response.status_code >= 500
    try:
        import httpx
    except ImportError:  # pragma: no cover - httpx is a test dependency of FastAPI
        return False
    if isinstance(exc, (httpx.TimeoutException, httpx.TransportError)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code == 429 or exc.response.status_code >= 500
    return False


def _transient_as_retryable(handler: Handler) -> Handler:
    """Let the worker retry transient failures with backoff instead of failing the task for good."""

    def wrapped(task: ClaimedTask) -> TaskResult:
        try:
            return handler(task)
        except RetryableError:
            raise
        except Exception as exc:  # noqa: BLE001 - classified below, re-raised unchanged otherwise
            if _is_transient(exc):
                retry_after = None
                response = getattr(exc, "response", None)
                header = getattr(response, "headers", {}).get("Retry-After") if response is not None else None
                if header and str(header).isdigit():
                    retry_after = float(header)
                raise RetryableError(f"{type(exc).__name__}: {exc}", retry_after_s=retry_after) from exc
            raise

    return wrapped


def _dump_result(result: SearchResult) -> dict[str, Any]:
    """``result_id`` is a computed field; leave it out so the forbid-extra model validates again."""

    return result.model_dump(mode="json", exclude={"result_id"})


def _run(coro):
    return asyncio.run(coro)


def _one(results: dict[str, Any], stage: str) -> Any:
    if ISSUE_SCOPE not in results:
        raise LookupError(f"stage {stage!r} has no completed result")
    return results[ISSUE_SCOPE]


def _synth(repo: TaskRepository, task: ClaimedTask) -> dict[str, Any]:
    return _one(repo.stage_results(task.run_id, FACT_SYNTHESIZE), FACT_SYNTHESIZE)


def _region_aliases(region: str) -> list[str]:
    from app.research.query.regions import REGION_ALIASES

    return REGION_ALIASES.get(region, [region])


def _pct(value: Optional[float]) -> str:
    return "-" if value is None else f"{value:.0%}"


def _atomic_write(path: Path, write: Callable[[Path], None]) -> Path:
    """Write next to the target, fsync, then rename, so a crash never leaves half a file."""

    tmp = path.with_name(path.name + ".tmp")
    write(tmp)
    with open(tmp, "rb") as handle:
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    return path


# ---------------------------------------------------------------------- CLI
LOG_FORMAT = "%(asctime)s %(levelname)-7s %(message)s"


def configure_run_logging(out_dir: Path, run_id: str) -> Path:
    """Progress goes to the terminal and to ``<out>/logs/run_<id>.log`` (appended on resume/retry)."""

    log_dir = Path(out_dir) / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / f"run_{run_id}.log"
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_aiporg_run_log", False):
            root.removeHandler(handler)
            handler.close()
    file_handler = logging.FileHandler(path, encoding="utf-8")
    file_handler.setFormatter(logging.Formatter(LOG_FORMAT, "%Y-%m-%d %H:%M:%S"))
    file_handler._aiporg_run_log = True  # type: ignore[attr-defined]
    root.addHandler(file_handler)
    if not any(isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler) for h in root.handlers):
        console = logging.StreamHandler()
        console.setFormatter(logging.Formatter(LOG_FORMAT, "%H:%M:%S"))
        root.addHandler(console)
    root.setLevel(logging.INFO)
    # alembic's fileConfig (run by the migration step) disables loggers that already exist
    for name, item in logging.Logger.manager.loggerDict.items():
        if name.startswith("app") and isinstance(item, logging.Logger):
            item.disabled = False
    for noisy in ("httpx", "httpcore", "urllib3", "requests"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return path


def _repository() -> TaskRepository:
    from alembic import command
    from alembic.config import Config

    from app.core.config import get_settings
    from app.orchestration.repository import create_orchestration_engine

    root = Path(__file__).resolve().parents[2]
    url = get_settings().database_url
    alembic = Config(str(root / "alembic_v2.ini"))
    alembic.set_main_option("script_location", str(root / "alembic_v2"))
    alembic.set_main_option("sqlalchemy.url", url)
    command.upgrade(alembic, "head")
    return TaskRepository(create_orchestration_engine(url))


def _services(with_community: bool):
    from app.collectors.community import CommunityCollector
    from app.collectors.community.policy import load_policies
    from app.core.config import get_settings
    from app.research.query_expansion import QwenQueryExpansionService
    from app.search.daum import DaumSearchProvider
    from app.search.google_news import GoogleNewsProvider
    from app.search.naver import NaverSearchProvider
    from app.search.service import SearchService

    s = get_settings()
    policies = load_policies()
    search = SearchService(naver=NaverSearchProvider(s.naver_client_id or "", s.naver_client_secret or ""),
                           daum=DaumSearchProvider(s.kakao_rest_api_key or ""), community_policies=policies,
                           google_news=GoogleNewsProvider())
    community = (CommunityCollector(client_id=s.naver_client_id or "", client_secret=s.naver_client_secret or "",
                                    policies=policies) if with_community else None)
    return QwenQueryExpansionService(), search, community


def _drain(repo: TaskRepository, run_id: str) -> None:
    import socket

    from app.orchestration.worker import Worker

    cfg = _check_version(repo, run_id)
    log_path = configure_run_logging(Path(cfg["out_dir"]), run_id)
    logger.info("실행 %s 시작: %s / %s~%s / 로그 %s", run_id, cfg["issue"]["issue"], cfg["issue"]["start_date"],
                cfg["issue"]["end_date"], log_path)
    qwen, search, community = _services(cfg["with_community"])
    worker = Worker(repo, build_handlers(repo, qwen=qwen, search=search, community=community),
                    worker_id=f"{socket.gethostname()}:{os.getpid()}")
    worker.run_until_idle(wait_for_retries_s=RETRY_WAIT_S)
    _print_status(repo, run_id)


def _check_version(repo: TaskRepository, run_id: str) -> dict[str, Any]:
    cfg = repo.run_config(run_id)
    if cfg.get("pipeline_version") != PIPELINE_VERSION:
        raise SystemExit(
            f"run {run_id} was planned by pipeline version {cfg.get('pipeline_version', '4 or earlier')}; this code is "
            f"version {PIPELINE_VERSION} and cannot resume it. Start a new run with the same options instead.")
    return cfg


def _print_status(repo: TaskRepository, run_id: str) -> None:
    status = repo.run_status(run_id)
    log_path = Path(repo.run_config(run_id)["out_dir"]) / "logs" / f"run_{run_id}.log"
    if log_path.exists():
        print(f"log: {log_path}")
    print(f"run {run_id}: {status['completed']}/{status['total']} completed, {status['counts']}")
    for task in repo.tasks(run_id):
        if task["status"] != TaskStatus.COMPLETED.value:
            print(f"  {task['stage']}:{task['scope_key']} {task['status']} attempt {task['attempt']}"
                  + (f" — {task['error'][:200]}" if task["error"] else ""))
    done = repo.stage_results(run_id, SAVE_OUTPUTS).get(ISSUE_SCOPE)
    if done:
        print(f"saved {done['session']} and {done['corpus']}: {done['items']} items, {done['dated']} with a publish date")


def main(argv: Optional[list[str]] = None) -> None:
    from dotenv import load_dotenv

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    start = sub.add_parser("start")
    start.add_argument("--name", required=True)
    start.add_argument("--region", required=True)
    start.add_argument("--issue", required=True)
    start.add_argument("--start", type=date.fromisoformat, required=True)
    start.add_argument("--end", type=date.fromisoformat, required=True)
    start.add_argument("--out", type=Path, default=Path("output/research"))
    start.add_argument("--max-questions", type=int, default=None)
    start.add_argument("--no-community", action="store_true")
    start.add_argument("--group", help="보고서에서 이 실행을 묶을 이슈 이름 (예: 'SOC 확충')")
    start.add_argument("--facts-only", action="store_true",
                       help="사실 조사만 (여론 탐색·반응 없음) — 묶은 이슈 전체에 걸친 사실(총사업비, 미반영 사업 등)용")
    for name in ("resume", "retry", "status"):
        sub.add_parser(name).add_argument("--run-id", required=True)
    grouping = sub.add_parser("group", help="report this run under a group issue (e.g. 'SOC 확충'); --name '' clears it")
    grouping.add_argument("--run-id", required=True)
    grouping.add_argument("--name", required=True)
    rerun = sub.add_parser("rerun", help="run finished stages again, e.g. reactions after new imports")
    rerun.add_argument("--run-id", required=True)
    rerun.add_argument("--stage", choices=sorted(RERUNNABLE), required=True)
    args = parser.parse_args(argv)
    load_dotenv()
    repo = _repository()

    if args.command == "start":
        issue = IssueInput(region=args.region, start_date=args.start, end_date=args.end, issue=args.issue)
        run_id = start_issue_run(repo, issue, args.name, args.out, max_questions=args.max_questions,
                                 with_community=not args.no_community, group=args.group,
                                 facts_only=args.facts_only)
        print(f"run {run_id} started (resume with: ./.venv/bin/python -m app.research.pipeline resume --run-id {run_id})")
        _drain(repo, run_id)
    elif args.command == "resume":
        _check_version(repo, args.run_id)
        repo.resume_run(args.run_id)
        _drain(repo, args.run_id)
    elif args.command == "retry":
        _check_version(repo, args.run_id)
        count = repo.requeue(args.run_id, [TaskStatus.FAILED_FINAL, TaskStatus.WAITING_USER])
        print(f"{count} task(s) queued again")
        _drain(repo, args.run_id)
    elif args.command == "group":
        repo.set_run_group(args.run_id, args.name)
        print(f"run {args.run_id}: group = {args.name.strip() or '(없음)'}")
    elif args.command == "rerun":
        _check_version(repo, args.run_id)
        stages = RERUNNABLE[args.stage]
        count = repo.requeue(args.run_id, [TaskStatus.COMPLETED, TaskStatus.FAILED_FINAL], stages=stages)
        print(f"{count} task(s) queued again: {', '.join(stages)}")
        _drain(repo, args.run_id)
    else:
        _print_status(repo, args.run_id)


if __name__ == "__main__":
    main()
