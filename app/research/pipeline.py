"""`run_issue` as resumable tasks (implementation spec §3·§13).

The stages and their inputs are the same as ``app.research.runner.run_issue``;
the difference is that every stage commits its result to the
``research_tasks`` table as soon as it finishes. A crash, a Qwen timeout or a
closed laptop costs only the unfinished stage: ``resume`` continues from there.

    plan ─┬─ collect_page × (query × engine) ─ fact_question × N ─ fact_synthesize ─ opinion_collect
          │                                         └─ community_dates (optional)
          └──────────────────────────────────────────── reaction_candidates ─ save_outputs

The plan stage enqueues the downstream tasks in the same transaction that
stores the plan, so a re-planned run can never leave orphan tasks.

Usage:
    ./.venv/bin/python -m app.research.pipeline start --name coal --region 충청남도 \
        --start 2026-08-01 --end 2026-08-31 --issue "석탄화력폐지지역 특별법" [--max-questions 2]
    ./.venv/bin/python -m app.research.pipeline resume --run-id <id>
    ./.venv/bin/python -m app.research.pipeline retry  --run-id <id>   # failed / waiting tasks again
    ./.venv/bin/python -m app.research.pipeline status --run-id <id>
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any, Optional

from app.orchestration.repository import ClaimedTask, TaskRepository, TaskStatus
from app.orchestration.worker import Handler, RetryableError, TaskResult
from app.research.collect import CollectionRepository, RawStore, SearchPageCollector
from app.research.collect.collector import TRANSIENT
from app.research.corpus import build_corpus, save_corpus
from app.research.review import new_session, save_session
from app.schemas.research import IssueInput, QueryExpansionResult, SearchPurpose
from app.search.analyzer import analyze_results, select_for_fetch
from app.search.community_dates import resolve_community_dates
from app.search.documents import FactResearchResult, FetchedDocument
from app.search.fetcher import fetch_documents
from app.search.opinion import (
    OpinionCandidates,
    build_queries,
    collect_corpus_adaptive,
    find_reaction_candidates,
    key_terms,
)
from app.search.deduplicator import deduplicate
from app.search.schemas import SearchChannel, SearchResult
from app.search.service import FACT_PLAN
from app.search.synthesizer import synthesize_facts

logger = logging.getLogger(__name__)

PLAN = "plan"
COLLECT_PAGE = "collect_page"
FACT_QUESTION = "fact_question"
FACT_SYNTHESIZE = "fact_synthesize"
OPINION_COLLECT = "opinion_collect"
COMMUNITY_DATES = "community_dates"
REACTION_CANDIDATES = "reaction_candidates"
SAVE_OUTPUTS = "save_outputs"
ISSUE_SCOPE = "issue"


def start_issue_run(
    repo: TaskRepository,
    issue: IssueInput,
    name: str,
    out_dir: Path,
    *,
    max_questions: Optional[int] = None,
    with_community: bool = True,
) -> str:
    """Create a run with only its plan task; the plan stage adds the rest."""

    config = {
        "issue": issue.model_dump(mode="json"),
        "name": name,
        "out_dir": str(out_dir),
        "max_questions": max_questions,
        "with_community": with_community,
    }
    run_id = repo.create_run(config)
    repo.enqueue(run_id, PLAN, ISSUE_SCOPE, {})
    return run_id


def build_handlers(repo: TaskRepository, *, qwen, search, community=None,
                   collection: Optional[CollectionRepository] = None) -> dict[str, Handler]:
    """Stage handlers. Each reads upstream results from the repository, never from memory."""

    collection = collection or CollectionRepository(repo.engine)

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

    def plan_stage(task: ClaimedTask) -> TaskResult:
        cfg = config(task)
        plan = _run(qwen.expand(IssueInput.model_validate(cfg["issue"])))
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
                    queries.append({"text": query.query, "query_ids": ids})
                if queries:
                    question_tasks.append(repo.enqueue_on(conn, run_id, FACT_QUESTION, q.id,
                                                          {"question_id": q.id, "queries": queries},
                                                          depends_on=[task.id, *page_tasks]))
            synth = repo.enqueue_on(conn, run_id, FACT_SYNTHESIZE, ISSUE_SCOPE,
                                    {"question_ids": [q.id for q in questions]},
                                    depends_on=[task.id, *question_tasks])
            last = repo.enqueue_on(conn, run_id, OPINION_COLLECT, ISSUE_SCOPE, {}, depends_on=[synth])
            if cfg["with_community"]:
                last = repo.enqueue_on(conn, run_id, COMMUNITY_DATES, ISSUE_SCOPE, {}, depends_on=[last])
            reactions = repo.enqueue_on(conn, run_id, REACTION_CANDIDATES, ISSUE_SCOPE, {}, depends_on=[last])
            repo.enqueue_on(conn, run_id, SAVE_OUTPUTS, ISSUE_SCOPE,
                            {"name": cfg["name"], "out_dir": cfg["out_dir"]}, depends_on=[reactions])

        return TaskResult(plan.model_dump(mode="json"), writes=enqueue_downstream)

    def collect_page_stage(task: ClaimedTask) -> TaskResult:
        query = collection.get_query(task.payload["query_id"])
        cursor = task.payload["cursor"]
        collector = SearchPageCollector(search.providers[query["provider"]], limit=10, max_pages=1)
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
                                    raw_ref=raw_ref, next_cursor=page.next_cursor, errors=page.errors)

        return TaskResult({"status": page.status.value, "items": len(page.items), "next_cursor": page.next_cursor,
                           "raw_ref": raw_ref}, writes=save_page)

    def fact_question_stage(task: ClaimedTask) -> TaskResult:
        issue, plan = issue_of(task), plan_of(task)
        question = next(q for q in plan.research_questions if q.id == task.payload["question_id"])
        hits: dict[str, SearchResult] = {}
        for query in task.payload["queries"]:  # stored pages, in the order search_fact would have merged them
            for result in deduplicate(collection.discovered_results(query["query_ids"])):
                hits.setdefault(result.result_id, result)
        analysis = _run(analyze_results(qwen, issue, plan.decomposition, question, list(hits.values())))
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
        fact = _run(synthesize_facts(qwen, issue, questions, list(fetched.values())))
        logger.info("  사실 종합 결과: 핵심 사실 %d개, 일정 %d개", len(fact.key_facts), len(fact.timeline))
        used = dict.fromkeys(i for f in [*fact.key_facts, *fact.timeline] for i in f.source_result_ids)
        fact_sources = {i: [relevant[i].title, relevant[i].original_url or relevant[i].url] for i in used if i in relevant}
        return TaskResult({
            "fact": fact.model_dump(mode="json"),
            "fact_sources": fact_sources,
            "relevant": [_dump_result(r) for r in relevant.values()],
            "fetched": [d.model_dump(mode="json") for d in fetched.values()],
        })

    def opinion_collect_stage(task: ClaimedTask) -> TaskResult:
        issue, plan = issue_of(task), plan_of(task)
        fact = FactResearchResult.model_validate(_synth(repo, task)["fact"])
        queries = build_queries(issue, fact)
        corpus, dropped, search_log = _run(collect_corpus_adaptive(
            search, issue, queries, key_terms(issue, plan.decomposition), qwen=qwen, fact=fact))
        logger.info("  여론 수집: 질의 %d개 → 코퍼스 %d건, 제외 %d건 (%s)", len(queries), len(corpus),
                    sum(dropped.values()), ", ".join(f"{k} {v}" for k, v in dropped.items()) or "없음")
        return TaskResult({
            "queries": queries,
            "corpus": [_dump_result(r) for r in corpus],
            "dropped": dict(dropped),
            "search_log": search_log,
        })

    def community_dates_stage(task: ClaimedTask) -> TaskResult:
        collected = _one(repo.stage_results(task.run_id, OPINION_COLLECT), OPINION_COLLECT)
        if community is None:  # run started with community, resumed without a collector
            return TaskResult({**collected, "search_log": [*collected["search_log"],
                                                            {"round": "community_dates", "skipped": True}]})
        corpus = [SearchResult.model_validate(r) for r in collected["corpus"]]
        corpus, dates = _run(resolve_community_dates(community, corpus, issue_of(task)))
        logger.info("  커뮤니티 게시일: %s", ", ".join(f"{k} {v}" for k, v in dates.items()))
        return TaskResult({
            **collected,
            "corpus": [_dump_result(r) for r in corpus],
            "search_log": [*collected["search_log"], {"round": "community_dates", **dates}],
        })

    def reaction_candidates_stage(task: ClaimedTask) -> TaskResult:
        issue, plan = issue_of(task), plan_of(task)
        collected = _opinion(repo, task)
        corpus = [SearchResult.model_validate(r) for r in collected["corpus"]]
        found = _run(find_reaction_candidates(qwen, issue, collected["queries"], corpus, collected["dropped"],
                                              list(plan.protected_terms)))
        logger.info("  반응 후보: 코퍼스 %d건 → 관련 글 %d건, 반응 후보 %d건", len(corpus),
                    len(found.discussion_posts), len(found.candidates))
        return TaskResult({"found": found.model_dump(mode="json"), "search_log": collected["search_log"]})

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
        OPINION_COLLECT: opinion_collect_stage,
        COMMUNITY_DATES: community_dates_stage,
        REACTION_CANDIDATES: reaction_candidates_stage,
        SAVE_OUTPUTS: save_outputs_stage,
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


def _opinion(repo: TaskRepository, task: ClaimedTask) -> dict[str, Any]:
    dated = repo.stage_results(task.run_id, COMMUNITY_DATES)
    if ISSUE_SCOPE in dated:
        return dated[ISSUE_SCOPE]
    return _one(repo.stage_results(task.run_id, OPINION_COLLECT), OPINION_COLLECT)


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
    from app.search.naver import NaverSearchProvider
    from app.search.service import SearchService

    s = get_settings()
    policies = load_policies()
    search = SearchService(naver=NaverSearchProvider(s.naver_client_id or "", s.naver_client_secret or ""),
                           daum=DaumSearchProvider(s.kakao_rest_api_key or ""), community_policies=policies)
    community = (CommunityCollector(client_id=s.naver_client_id or "", client_secret=s.naver_client_secret or "",
                                    policies=policies) if with_community else None)
    return QwenQueryExpansionService(), search, community


def _drain(repo: TaskRepository, run_id: str) -> None:
    import socket

    from app.orchestration.worker import Worker

    cfg = repo.run_config(run_id)
    log_path = configure_run_logging(Path(cfg["out_dir"]), run_id)
    logger.info("실행 %s 시작: %s / %s~%s / 로그 %s", run_id, cfg["issue"]["issue"], cfg["issue"]["start_date"],
                cfg["issue"]["end_date"], log_path)
    qwen, search, community = _services(cfg["with_community"])
    worker = Worker(repo, build_handlers(repo, qwen=qwen, search=search, community=community),
                    worker_id=f"{socket.gethostname()}:{os.getpid()}")
    worker.run_until_idle()
    _print_status(repo, run_id)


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
    for name in ("resume", "retry", "status"):
        sub.add_parser(name).add_argument("--run-id", required=True)
    args = parser.parse_args(argv)
    load_dotenv()
    repo = _repository()

    if args.command == "start":
        issue = IssueInput(region=args.region, start_date=args.start, end_date=args.end, issue=args.issue)
        run_id = start_issue_run(repo, issue, args.name, args.out, max_questions=args.max_questions,
                                 with_community=not args.no_community)
        print(f"run {run_id} started (resume with: python -m app.research.pipeline resume --run-id {run_id})")
        _drain(repo, run_id)
    elif args.command == "resume":
        repo.resume_run(args.run_id)
        _drain(repo, args.run_id)
    elif args.command == "retry":
        count = repo.requeue(args.run_id, [TaskStatus.FAILED_FINAL, TaskStatus.WAITING_USER])
        print(f"{count} task(s) queued again")
        _drain(repo, args.run_id)
    else:
        _print_status(repo, args.run_id)


if __name__ == "__main__":
    main()
