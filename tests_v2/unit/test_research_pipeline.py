"""run_issue as resumable tasks: same outputs, and a failure costs only the unfinished stages."""

from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.orchestration.models import orchestration_metadata
from app.orchestration.repository import TaskRepository, TaskStatus, create_orchestration_engine
from app.orchestration.worker import Worker
from app.research import pipeline
from app.research.corpus import load_corpus
from app.research.review import load_session
from app.schemas.research import (
    IssueDecomposition,
    IssueInput,
    QueryExpansionResult,
    QueryType,
    ResearchQuestion,
    SearchPurpose,
    SearchQuery,
)
from app.search.documents import FactResearchResult, FetchedDocument, FetchStatus, KeyFact, TimelineItem
from app.search.opinion import DiscussionPost, OpinionCandidates
from app.search.schemas import SearchChannel, SearchProvider, SearchResult, SourceType

ISSUE = IssueInput(region="충청남도", start_date=date(2026, 10, 1), end_date=date(2026, 10, 31), issue="소나무재선충병")
AT = datetime(2026, 10, 7, tzinfo=timezone.utc)
TYPES = ["FACT", "FACT", "DETAIL", "DETAIL", "BACKGROUND", "IMPACT", "IMPACT", "CONCERN", "CONCERN", "REACTION", "FOLLOWUP"]


def _hit(n: int, channel=SearchChannel.NEWS) -> SearchResult:
    return SearchResult(provider=SearchProvider.NAVER, channel=channel, query="q", sort="accuracy",
                        title=f"제목{n}", snippet=f"요약{n}", url=f"https://news.example.com/{n}",
                        published_at=AT, rank=1)


def _plan() -> QueryExpansionResult:
    questions = [ResearchQuestion(id=f"RQ{i:02d}", type=QueryType(t), question=f"질문{i}")
                 for i, t in enumerate(TYPES, start=1)]
    queries = [SearchQuery(research_question_id=q.id, type=q.type, query=f"q{i}",
                           search_purpose=SearchPurpose.OPINION_CORPUS if q.type is QueryType.REACTION
                           else SearchPurpose.FACT_RESEARCH)
               for i, q in enumerate(questions, start=1)]
    decomposition = IssueDecomposition(subjects=[], actions=[], amounts=[], locations=["태안"], organizations=[],
                                       policies=[], explicit_in_input=["재선충"], unknowns=[])
    return QueryExpansionResult(issue=ISSUE.issue, decomposition=decomposition, protected_terms=["재선충"],
                                research_questions=questions, queries=queries)


@pytest.fixture
def env(monkeypatch, tmp_path: Path):
    calls: Counter = Counter()
    post = _hit(99, SearchChannel.BLOG)
    state = {"synth_fails": 0}

    class Qwen:
        async def expand(self, issue):
            calls["expand"] += 1
            return _plan()

    class Provider:
        def __init__(self, name, channels):
            self.name, self.channels = name, frozenset(channels)

        async def search(self, query, channel, limit=10, sort="accuracy", page=1):
            calls["provider"] += 1
            if self.name == "naver" and channel is SearchChannel.NEWS and sort == "accuracy":
                return [_hit(int(query[1:]))]
            return []

    class Search:
        providers = {
            "naver": Provider("naver", [SearchChannel.NEWS, SearchChannel.WEB, SearchChannel.BLOG]),
            "daum": Provider("daum", [SearchChannel.WEB, SearchChannel.BLOG, SearchChannel.CAFE]),
        }

    async def analyze_results(qwen, issue, decomposition, question, results):
        calls[f"analyze:{question.id}"] += 1
        return SimpleNamespace(results=results)

    async def fetch_documents(results, rq_id, concurrency=4):
        return [FetchedDocument(result_id=r.result_id, research_question_id=rq_id, requested_url=r.url,
                                fetch_status=FetchStatus.OK, source_type=SourceType.NEWS, text=f"본문 {r.title}")
                for r in results]

    async def synthesize_facts(qwen, issue, questions, docs):
        calls["synth"] += 1
        if state["synth_fails"]:
            state["synth_fails"] -= 1
            raise state.get("synth_exc", ValueError)("synthesis failed")
        first = docs[0].result_id
        return FactResearchResult(summary="s", key_facts=[KeyFact(fact="f", source_result_ids=[first])],
                                  organizations=[], persons=[], locations=[], current_status=None,
                                  timeline=[TimelineItem(date="10월", event="e", source_result_ids=[first])],
                                  uncertainties=[], missing_information=[])

    async def collect_corpus_adaptive(search, issue, queries, terms, *, qwen=None, fact=None):
        calls["collect"] += 1
        return [post], {"no_issue_term": 2}, [{"round": 0, "query": "반응 질의", "raw": 3, "kept": 1}]

    async def resolve_community_dates(collector, posts, issue):
        calls["community"] += 1
        return posts, {"community": 0, "dated": 0, "out_of_period": 0, "undated": 0}

    async def find_reaction_candidates(qwen, issue, queries, corpus, filtered_out, exclude):
        calls["reactions"] += 1
        return OpinionCandidates(issue=issue.issue, queries=queries, corpus_size=len(corpus), relevant_count=1,
                                 filtered_out=filtered_out, exclude_keywords=exclude, candidates=[],
                                 discussion_posts=[DiscussionPost(result_id=post.result_id, channel="BLOG", title="글",
                                                                  url=post.url, snippet="s",
                                                                  content_type="NEWS_REPOST", published_at=AT)])

    for name, fn in {
        "analyze_results": analyze_results,
        "select_for_fetch": lambda analysis: [SimpleNamespace(result=r) for r in analysis.results],
        "fetch_documents": fetch_documents,
        "synthesize_facts": synthesize_facts,
        "collect_corpus_adaptive": collect_corpus_adaptive,
        "resolve_community_dates": resolve_community_dates,
        "find_reaction_candidates": find_reaction_candidates,
        "build_queries": lambda issue, fact=None: ["반응 질의"],
        "key_terms": lambda issue, decomposition=None: ["재선충"],
    }.items():
        monkeypatch.setattr(pipeline, name, fn)

    engine = create_orchestration_engine(f"sqlite:///{tmp_path / 'orch.db'}")
    orchestration_metadata.create_all(engine)
    repo = TaskRepository(engine)

    def worker(community=object()):
        handlers = pipeline.build_handlers(repo, qwen=Qwen(), search=Search(), community=community)
        return Worker(repo, handlers, worker_id="test")

    return SimpleNamespace(repo=repo, calls=calls, worker=worker, state=state, out=tmp_path / "out", post=post)


def test_full_run_writes_session_and_corpus(env) -> None:
    run_id = pipeline.start_issue_run(env.repo, ISSUE, "pine", env.out)
    env.worker().run_until_idle()

    status = env.repo.run_status(run_id)
    # plan, 10 fact questions (RQ10 is opinion-only) × 1 query × 5 engine pages, 10 question tasks, 5 stages
    assert status["completed"] == status["total"] == 1 + 50 + 10 + 5
    session = load_session(env.out / "session_pine.json")
    corpus = load_corpus(env.out / "corpus_pine.json")
    assert session.issue == ISSUE
    assert session.fact_sources == {_hit(1).result_id: ["제목1", "https://news.example.com/1"]}
    kinds = Counter(item.kind for item in corpus.items)
    assert kinds == Counter({"FACT": 10, "OPINION": 1})
    assert corpus.search_log[-1]["round"] == "community_dates"
    assert not list(env.out.glob("*.tmp"))
    assert list((env.out / "raw").rglob("*.json"))  # every page's raw payload is kept


def test_failure_reruns_only_the_unfinished_stages(env) -> None:
    env.state["synth_fails"] = 1
    run_id = pipeline.start_issue_run(env.repo, ISSUE, "pine", env.out)
    env.worker().run_until_idle()

    failed = [t["stage"] for t in env.repo.tasks(run_id) if t["status"] == TaskStatus.FAILED_FINAL.value]
    assert failed == ["fact_synthesize"]
    assert not (env.out / "session_pine.json").exists()
    analyzed = sum(v for k, v in env.calls.items() if k.startswith("analyze:"))
    assert analyzed == 10
    searched = env.calls["provider"]

    env.repo.requeue(run_id, [TaskStatus.FAILED_FINAL])
    env.worker().run_until_idle()

    assert env.repo.run_status(run_id)["completed"] == 66
    assert env.calls["expand"] == 1
    assert env.calls["provider"] == searched  # stored pages are not fetched again
    assert sum(v for k, v in env.calls.items() if k.startswith("analyze:")) == 10  # question work kept
    assert env.calls["synth"] == 2
    assert (env.out / "session_pine.json").exists()


def test_transient_failure_is_retried_with_backoff(env) -> None:
    import requests

    env.state["synth_fails"] = 1
    env.state["synth_exc"] = requests.ReadTimeout
    run_id = pipeline.start_issue_run(env.repo, ISSUE, "pine", env.out, max_questions=1)
    env.worker().run_until_idle()

    synth = next(t for t in env.repo.tasks(run_id) if t["stage"] == pipeline.FACT_SYNTHESIZE)
    assert synth["status"] == TaskStatus.FAILED_RETRYABLE.value  # waits for its retry time, not final
    assert "ReadTimeout" in synth["error"]


def test_max_questions_and_no_community(env) -> None:
    run_id = pipeline.start_issue_run(env.repo, ISSUE, "pine", env.out, max_questions=2, with_community=False)
    env.worker(community=None).run_until_idle()

    stages = Counter(t["stage"] for t in env.repo.tasks(run_id))
    assert stages[pipeline.FACT_QUESTION] == 2
    assert pipeline.COMMUNITY_DATES not in stages
    assert env.calls["community"] == 0
    assert (env.out / "corpus_pine.json").exists()


def test_resume_without_a_community_collector_passes_the_corpus_through(env) -> None:
    run_id = pipeline.start_issue_run(env.repo, ISSUE, "pine", env.out, max_questions=1)
    env.worker(community=None).run_until_idle()

    assert env.repo.run_status(run_id)["completed"] == env.repo.run_status(run_id)["total"]
    corpus = load_corpus(env.out / "corpus_pine.json")
    assert corpus.search_log[-1] == {"round": "community_dates", "skipped": True}


def test_run_log_file_records_stage_progress(env) -> None:
    run_id = pipeline.start_issue_run(env.repo, ISSUE, "pine", env.out, max_questions=1, with_community=False)
    log_path = pipeline.configure_run_logging(env.out, run_id)
    try:
        env.worker(community=None).run_until_idle()
    finally:
        root = __import__("logging").getLogger()
        for handler in list(root.handlers):
            if getattr(handler, "_aiporg_run_log", False):
                root.removeHandler(handler)
                handler.close()
    text = log_path.read_text(encoding="utf-8")
    assert log_path == env.out / "logs" / f"run_{run_id}.log"
    assert "▶ plan:issue 시작" in text
    assert "✔ fact_question:RQ01 완료" in text
    assert "RQ01: 검색어 1개 → 결과 1건 → 관련 1건 → 본문 확보 1건" in text
    assert "전체 11/11 완료" in text
