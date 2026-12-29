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
from app.search.opinion import DiscussionPost, OpinionCandidates, ReactionPost
from app.search.schemas import SearchChannel, SearchProvider, SearchResult, SourceType

ISSUE = IssueInput(region="충청남도", start_date=date(2026, 10, 1), end_date=date(2026, 10, 31), issue="소나무재선충병")
AT = datetime(2026, 10, 7, tzinfo=timezone.utc)
TYPES = ["FACT", "FACT", "DETAIL", "DETAIL", "BACKGROUND", "IMPACT", "IMPACT", "CONCERN", "CONCERN", "REACTION", "FOLLOWUP"]


def state_in_period(env):
    return env.state["in_period"]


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
    post = SearchResult(provider=SearchProvider.DAUM, channel=SearchChannel.BLOG, query="반응 질의", sort="accuracy",
                        title="태안 소나무 재선충 피해 후기", snippet="산에 갈색으로 변한 소나무가 많아졌다",
                        url="https://blog.example.com/99", published_at=AT, rank=1)
    state = {"synth_fails": 0}

    class Qwen:
        async def expand(self, issue):
            calls["expand"] += 1
            return _plan()

    class Provider:
        def __init__(self, name, channels):
            self.name, self.channels = name, frozenset(channels)

        async def search(self, query, channel, limit=10, sort="accuracy", page=1):
            if query.startswith("q"):  # fact queries q1..q11
                calls["provider_fact"] += 1
                if self.name == "naver" and channel is SearchChannel.NEWS and sort == "accuracy":
                    return [_hit(int(query[1:]))]
                return []
            calls["provider_opinion"] += 1
            return [post] if self.name == "daum" and channel is SearchChannel.BLOG else []

    class Search:
        community = None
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

    async def synthesize_facts(qwen, issue, questions, docs, in_period=None):
        calls["synth"] += 1
        state["in_period"] = in_period
        if state["synth_fails"]:
            state["synth_fails"] -= 1
            raise state.get("synth_exc", ValueError)("synthesis failed")
        first = docs[0].result_id
        return FactResearchResult(summary="s", key_facts=[KeyFact(fact="f", source_result_ids=[first])],
                                  organizations=[], persons=[], locations=[], current_status=None,
                                  timeline=[TimelineItem(date="10월", event="e", source_result_ids=[first])],
                                  uncertainties=[], missing_information=[])

    async def resolve_community_dates(collector, posts, issue):
        calls["community"] += 1
        return posts, {"community": 0, "dated": 0, "out_of_period": 0, "undated": 0}

    async def find_reaction_candidates(qwen, issue, queries, corpus, filtered_out, exclude):
        calls["reactions"] += 1
        state["corpus"] = corpus
        quote = "갈색으로 변한 소나무"
        return OpinionCandidates(issue=issue.issue, queries=queries, corpus_size=len(corpus), relevant_count=1,
                                 filtered_out=filtered_out, exclude_keywords=exclude,
                                 candidates=[ReactionPost(result_id=post.result_id, channel="BLOG", title=post.title,
                                                          reaction_evidence=quote, verification_reason="체감 표현",
                                                          url=post.url, snippet=post.snippet)],
                                 discussion_posts=[DiscussionPost(result_id=post.result_id, channel="BLOG", title="글",
                                                                  url=post.url, snippet="s",
                                                                  content_type="NEWS_REPOST", published_at=AT)])

    async def label_reactions(qwen, issue, candidates):
        from app.research.labels import ReactionLabel, finalize

        return {c.result_id: finalize(ReactionLabel(result_id=c.result_id, author_type="public", target="소나무 고사",
                                                    type="experience", stance="experience", sentiment="negative",
                                                    reason="갈색으로 변함"), c.channel) for c in candidates}

    for name, fn in {
        "label_reactions": label_reactions,
        "analyze_results": analyze_results,
        "select_for_fetch": lambda analysis: [SimpleNamespace(result=r) for r in analysis.results],
        "fetch_documents": fetch_documents,
        "synthesize_facts": synthesize_facts,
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

    return SimpleNamespace(repo=repo, calls=calls, worker=worker, state=state, out=tmp_path / "out", post=post,
                           search=Search)


ONE_ROUND = {"max_rounds": 1}


def test_full_run_writes_session_and_corpus(env) -> None:
    run_id = pipeline.start_issue_run(env.repo, ISSUE, "pine", env.out, explore=ONE_ROUND)
    env.worker().run_until_idle()

    status = env.repo.run_status(run_id)
    # plan, 10 fact questions (RQ10 is opinion-only) × 1 query × 5 engine pages, 10 question tasks, synthesis,
    # opinion plan, 1 neutral query × 3 opinion engines, 1 assessment, community dates, reactions, save
    assert status["completed"] == 1 + 50 + 10 + 1 + 1 + 3 + 1 + 3
    # BLOG (1 valid post) and CAFE (none) stay short of the target: a browser/manual supplement is requested
    assert status["counts"] == {"COMPLETED": status["completed"], "WAITING_USER": 2}
    session = load_session(env.out / "session_pine.json")
    corpus = load_corpus(env.out / "corpus_pine.json")
    assert session.issue == ISSUE
    assert session.fact_sources == {_hit(1).result_id: ["제목1", "https://news.example.com/1"]}
    kinds = Counter(item.kind for item in corpus.items)
    assert kinds == Counter({"FACT": 10, "OPINION": 1})
    assert corpus.search_log[-1]["round"] == "community_dates"
    assert state_in_period(env) == {_hit(n).result_id for n in range(1, 12)} - {_hit(10).result_id}  # October hits
    assert not list(env.out.glob("*.tmp"))
    assert list((env.out / "raw").rglob("*.json"))  # every page's raw payload is kept


def test_failure_reruns_only_the_unfinished_stages(env) -> None:
    env.state["synth_fails"] = 1
    run_id = pipeline.start_issue_run(env.repo, ISSUE, "pine", env.out, explore=ONE_ROUND)
    env.worker().run_until_idle()

    failed = [t["stage"] for t in env.repo.tasks(run_id) if t["status"] == TaskStatus.FAILED_FINAL.value]
    assert failed == ["fact_synthesize"]
    assert not (env.out / "session_pine.json").exists()
    analyzed = sum(v for k, v in env.calls.items() if k.startswith("analyze:"))
    assert analyzed == 10
    searched = env.calls["provider_fact"]

    env.repo.requeue(run_id, [TaskStatus.FAILED_FINAL])
    env.worker().run_until_idle()

    assert env.repo.run_status(run_id)["completed"] == 70
    assert env.calls["expand"] == 1
    assert env.calls["provider_fact"] == searched  # stored pages are not fetched again
    assert sum(v for k, v in env.calls.items() if k.startswith("analyze:")) == 10  # question work kept
    assert env.calls["synth"] == 2
    assert (env.out / "session_pine.json").exists()


def test_transient_failure_is_retried_with_backoff(env) -> None:
    import requests

    env.state["synth_fails"] = 1
    env.state["synth_exc"] = requests.ReadTimeout
    run_id = pipeline.start_issue_run(env.repo, ISSUE, "pine", env.out, max_questions=1, explore=ONE_ROUND)
    env.worker().run_until_idle()

    synth = next(t for t in env.repo.tasks(run_id) if t["stage"] == pipeline.FACT_SYNTHESIZE)
    assert synth["status"] == TaskStatus.FAILED_RETRYABLE.value  # waits for its retry time, not final
    assert "ReadTimeout" in synth["error"]


def test_max_questions_and_no_community(env) -> None:
    run_id = pipeline.start_issue_run(env.repo, ISSUE, "pine", env.out, max_questions=2, with_community=False,
                                      explore=ONE_ROUND)
    env.worker(community=None).run_until_idle()

    stages = Counter(t["stage"] for t in env.repo.tasks(run_id))
    assert stages[pipeline.FACT_QUESTION] == 2
    assert pipeline.COMMUNITY_DATES not in stages
    assert env.calls["community"] == 0
    assert (env.out / "corpus_pine.json").exists()


def test_resume_without_a_community_collector_passes_the_corpus_through(env) -> None:
    run_id = pipeline.start_issue_run(env.repo, ISSUE, "pine", env.out, max_questions=1, explore=ONE_ROUND)
    env.worker(community=None).run_until_idle()

    assert (env.out / "corpus_pine.json").exists()
    corpus = load_corpus(env.out / "corpus_pine.json")
    assert corpus.search_log[-1] == {"round": "community_dates", "skipped": True}


def test_run_log_file_records_stage_progress(env) -> None:
    run_id = pipeline.start_issue_run(env.repo, ISSUE, "pine", env.out, max_questions=1, with_community=False,
                                      explore=ONE_ROUND)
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
    assert "전체 15/17 완료" in text  # 2 supplement requests wait for the user
    assert "r0 BLOG: 검토 1건 → 신규 유효 1건" in text


def test_short_channels_get_follow_up_rounds_then_a_supplement_request(env) -> None:  # spec §8, T08
    run_id = pipeline.start_issue_run(env.repo, ISSUE, "pine", env.out, max_questions=1, with_community=False,
                                      explore={"max_rounds": 2, "target_valid_posts": 5})
    env.worker(community=None).run_until_idle()

    assessed = env.repo.stage_results(run_id, pipeline.OPINION_ASSESS)
    assert sorted(assessed) == ["r0", "r1"]
    assert assessed["r0"]["plan"]["actions"] == ["deeper_pages", "period_words"]
    assert assessed["r1"]["plan"]["stop_reason"] == "max_rounds"
    assert assessed["r1"]["coverage"]["BLOG"]["new_valid"] == 0  # the same post again is not new
    waiting = {t["scope_key"]: t["error"] for t in env.repo.tasks(run_id) if t["status"] == "WAITING_USER"}
    assert set(waiting) == {"BLOG", "CAFE"}
    assert "목표 5건 미달" in waiting["BLOG"]
    assert (env.out / "corpus_pine.json").exists()  # the report is not blocked by the requests


def test_supplement_request_completes_once_the_channel_was_imported(env) -> None:
    from app.research.collect import CollectionRepository
    from app.research.imports import ImportRepository

    run_id = pipeline.start_issue_run(env.repo, ISSUE, "pine", env.out, max_questions=1, with_community=False,
                                      explore=ONE_ROUND)
    env.worker(community=None).run_until_idle()
    issue_id = CollectionRepository(env.repo.engine).issue_id(run_id, ISSUE.issue)
    ImportRepository(env.repo.engine).import_batch(
        run_id, issue_id, "cafe-capture", [{
            "platform": "cafe", "content_type": "post", "url": "https://cafe.naver.com/taean/7",
            "text": "재선충 모두베기 신청 안내", "captured_at": "2026-11-20T10:00:00+09:00",
            "collection_method": "manual"}],
        purpose="OPINION_CORPUS", start=ISSUE.start_date, end=ISSUE.end_date)

    env.repo.requeue(run_id, [TaskStatus.WAITING_USER])
    env.worker(community=None).run_until_idle()
    status = {t["scope_key"]: t["status"] for t in env.repo.tasks(run_id) if t["stage"] == pipeline.BROWSER_SUPPLEMENT}
    assert status == {"CAFE": TaskStatus.COMPLETED.value, "BLOG": TaskStatus.WAITING_USER.value}


def test_reactions_and_facts_are_stored_for_review_and_imports_join_the_corpus(env) -> None:
    from app.research.collect import CollectionRepository
    from app.research.findings import FindingsRepository
    from app.research.imports import ImportRepository

    run_id = pipeline.start_issue_run(env.repo, ISSUE, "pine", env.out, max_questions=1, with_community=False,
                                      explore=ONE_ROUND)
    collection = CollectionRepository(env.repo.engine)
    with env.repo.engine.begin() as conn:
        issue_id = collection.ensure_issue_on(conn, run_id, ISSUE.issue)
    ImportRepository(env.repo.engine).import_batch(run_id, issue_id, "yt", [
        {"platform": "youtube", "content_type": "video", "external_id": "v1", "title": "태안 재선충 현장",
         "published_at": "2026-09-20T00:00:00+09:00", "captured_at": "2026-11-20T00:00:00+09:00",
         "collection_method": "youtube_api"},
        {"platform": "youtube", "content_type": "comment", "external_id": "c1", "parent_external_id": "v1",
         "text": "몽산포 소나무가 다 붉게 죽었네요", "published_at": "2026-10-09T00:00:00+09:00",
         "captured_at": "2026-11-20T00:00:00+09:00", "collection_method": "youtube_api"},
    ], purpose="OPINION_CORPUS", start=ISSUE.start_date, end=ISSUE.end_date)

    env.worker(community=None).run_until_idle()

    channels = [r.channel.value for r in env.state["corpus"]]
    assert channels == ["BLOG", "YOUTUBE"]  # the September video is background; its October comment joins
    findings = FindingsRepository(env.repo.engine)
    reactions = findings.current(issue_id, "reaction")
    assert [(r["status"], r["version"]) for r in reactions] == [("PENDING", 1)]
    assert reactions[0]["evidence"][0]["quote_verified"] == 1
    facts = findings.current(issue_id, "fact")
    assert {f["payload"]["type"] for f in facts} == {"key_fact", "timeline"}
    assert all(f["evidence"][0]["document_id"] for f in facts)
    corpus = load_corpus(env.out / "corpus_pine.json")
    assert corpus.search_log[-1] == {"round": "imports", "added": 1, "import_background": 1}


def test_metrics_count_valid_documents_by_channel_and_only_reviewed_reactions(env) -> None:  # spec §10, T18
    from app.research.collect import CollectionRepository
    from app.research.findings import FindingsRepository
    from app.research.imports import ImportRepository
    from app.research.metrics import MetricsService

    run_id = pipeline.start_issue_run(env.repo, ISSUE, "pine", env.out, max_questions=1, with_community=False,
                                      explore=ONE_ROUND)
    collection = CollectionRepository(env.repo.engine)
    with env.repo.engine.begin() as conn:
        issue_id = collection.ensure_issue_on(conn, run_id, ISSUE.issue)
    ImportRepository(env.repo.engine).import_batch(run_id, issue_id, "yt", [
        {"platform": "youtube", "content_type": "video", "external_id": "v1", "title": "태안 재선충 현장",
         "published_at": "2026-10-20T00:00:00+09:00", "captured_at": "2026-11-20T00:00:00+09:00",
         "collection_method": "youtube_api"},
        {"platform": "youtube", "content_type": "comment", "external_id": "c1", "parent_external_id": "v1",
         "text": "몽산포 소나무가 다 붉게 죽었네요", "published_at": "2026-10-21T00:00:00+09:00",
         "captured_at": "2026-11-20T00:00:00+09:00", "collection_method": "youtube_api"},
    ], purpose="OPINION_CORPUS", start=ISSUE.start_date, end=ISSUE.end_date)
    env.worker(community=None).run_until_idle()

    findings = FindingsRepository(env.repo.engine)
    reaction = findings.current(issue_id, "reaction")[0]
    assert reaction["payload"]["label"]["public"] is True
    facts = findings.current(issue_id, "fact")
    assert {f["payload"]["period"] for f in facts} == {"UNKNOWN"}  # "10월" has no year: not guessed

    service = MetricsService(env.repo.engine)
    draft = service.compute(run_id, provisional=True)
    by = {c["channel"]: c for c in draft["channels"]}
    assert by["BLOG"]["posts"] == 1 and by["YOUTUBE"]["posts"] == 1 and by["YOUTUBE"]["comments"] == 1
    assert by["NEWS"]["posts"] == 1  # the one fact-search article, published in the period
    assert by["CAFE"]["posts"] == 0 and by["CAFE"]["share"] == 0.0  # searched, nothing valid: a real zero
    assert draft["total_posts"] == 3 and sum(c["share"] for c in draft["channels"]) == pytest.approx(100, abs=0.2)  # rounded to 0.1
    assert [w["posts"] for w in draft["weekly"]] == [2, 0, 1, 0, 0]  # 7 Oct blog+news, 20 Oct video
    assert draft["browser_contribution"] == 2
    words = {k["keyword"] for k in draft["keywords"]}
    assert words and not words & {"소나무", "재선충", "소나무재선충병"}  # the issue's own search words are not keywords
    assert draft["sentiment"]["public"]["n"] == 1 and draft["sentiment"]["public"]["judgement"] == "방향 판단 어려움"

    final = service.compute(run_id, provisional=False)
    assert final["sentiment"]["reactions"] == 0 and final["sentiment"]["public"]["judgement"] == "분석 불가"
    findings.review("reaction", reaction["id"], reaction["version"], "approve")
    assert service.compute(run_id, provisional=False)["sentiment"]["public"]["n"] == 1
    assert service.latest(run_id, provisional=False)["sentiment"]["public"]["n"] == 1


def test_reaction_stage_reruns_after_a_late_import(env) -> None:
    from app.orchestration.repository import TaskStatus as S
    from app.research.collect import CollectionRepository
    from app.research.imports import ImportRepository

    run_id = pipeline.start_issue_run(env.repo, ISSUE, "pine", env.out, max_questions=1, with_community=False,
                                      explore=ONE_ROUND)
    env.worker(community=None).run_until_idle()
    assert [r.channel.value for r in env.state["corpus"]] == ["BLOG"]

    issue_id = CollectionRepository(env.repo.engine).issue_id(run_id, ISSUE.issue)
    ImportRepository(env.repo.engine).import_batch(run_id, issue_id, "late", [
        {"platform": "youtube", "content_type": "video", "external_id": "v9", "title": "재선충 방제 현장",
         "published_at": "2026-10-12T00:00:00+09:00", "captured_at": "2026-11-20T00:00:00+09:00",
         "collection_method": "youtube_api"}], purpose="OPINION_CORPUS", start=ISSUE.start_date, end=ISSUE.end_date)
    count = env.repo.requeue(run_id, [S.COMPLETED], stages=pipeline.RERUNNABLE[pipeline.REACTION_CANDIDATES])
    assert count == 2  # the reaction stage and the outputs that depend on it; nothing else
    env.worker(community=None).run_until_idle()
    assert [r.channel.value for r in env.state["corpus"]] == ["BLOG", "YOUTUBE"]
    assert env.calls["expand"] == 1 and env.repo.get_task(next(
        t["id"] for t in env.repo.tasks(run_id) if t["stage"] == pipeline.SAVE_OUTPUTS))["status"] == "COMPLETED"


def test_google_news_queries_carry_the_period_and_feed_fact_questions(env, monkeypatch) -> None:
    from app.research.collect import CollectionRepository
    from app.research.metrics import MetricsService

    asked = []

    class GoogleNews:
        channels = frozenset([SearchChannel.NEWS])

        async def search(self, query, channel, limit=10, sort="accuracy", page=1):
            asked.append((query, limit))
            n = int(query.split()[0][1:])
            return [SearchResult(provider=SearchProvider.GOOGLE_NEWS, channel=SearchChannel.NEWS, query=query,
                                 sort="accuracy", title=f"구글 제목{n}", snippet="s", url=f"https://press.example.com/{n}",
                                 published_at=datetime(2026, 10, 20, tzinfo=timezone.utc), rank=1)]

    monkeypatch.setitem(env.search.providers, "google", GoogleNews())
    run_id = pipeline.start_issue_run(env.repo, ISSUE, "pine", env.out, max_questions=1, with_community=False,
                                      explore=ONE_ROUND)
    env.worker(community=None).run_until_idle()

    assert asked == [("q1 after:2026-10-01 before:2026-11-01", pipeline.GOOGLE_NEWS_LIMIT)]
    question = env.repo.get_task(next(t["id"] for t in env.repo.tasks(run_id) if t["stage"] == pipeline.FACT_QUESTION))
    assert len(question["payload"]["queries"][0]["query_ids"]) == 6  # five Naver/Daum engines + Google News
    collection = CollectionRepository(env.repo.engine)
    google = [q for q in collection.queries_of(collection.issue_id(run_id, ISSUE.issue), "FACT_RESEARCH")
              if q["provider"] == "google"]
    assert [q["channel"] for q in google] == ["NEWS"]
    news = next(c for c in MetricsService(env.repo.engine).compute(run_id, provisional=True)["channels"]
                if c["channel"] == "NEWS")
    assert news["posts"] == 2  # the Naver article and the Google one, both in October


def test_issue_review_screen_data_and_decisions(env) -> None:  # streamlit_app/issue_review.py, steps 1~6
    from app.research.review_view import IssueReview, runs

    run_id = pipeline.start_issue_run(env.repo, ISSUE, "pine", env.out, max_questions=1, with_community=False,
                                      explore=ONE_ROUND)
    env.worker(community=None).run_until_idle()

    assert runs(env.repo.engine)[0]["run_id"] == run_id
    review = IssueReview(env.repo.engine, run_id)
    plan = review.plan()
    assert plan["protected_terms"] == ["재선충"] and plan["opinion_queries"]
    assert any(t["상태"] == "WAITING_USER" for t in plan["open_tasks"])  # short channels ask for a supplement
    summary = review.collection_summary()
    assert next(d for d in summary["decisions"] if d["채널"] == "BLOG")["유효"] == 1
    assert summary["documents"][0]["판정"] == "유효"

    facts, reactions = review.facts(), review.reactions()
    assert facts and all(f["결정"] == "미검토" for f in facts)
    assert reactions[0]["주체"] == "시민" and reactions[0]["원문 확인"] is True
    assert review.progress()["5"] == {"전체": 1, "미검토": 1}

    edited = [{**facts[0], "결정": "승인"}, *({**f, "결정": "제외"} for f in facts[1:])]
    assert review.apply("fact", facts, edited, reviewer="t") == {"승인": 1, "제외": len(facts) - 1}
    corrected = [{**reactions[0], "주체": "공공기관", "감성": "중립"}]
    assert review.apply("reaction", reactions, corrected, reviewer="t") == {"수정": 1}
    after = review.reactions()[0]
    assert (after["주체"], after["감성"], after["결정"], after["version"]) == ("공공기관", "중립", "승인", 2)
    assert review.apply("reaction", reactions, corrected, reviewer="t") == {"충돌(다시 불러오기 필요)": 1}  # stale page
    assert review.progress()["3"]["미검토"] == 0 and review.progress()["5"]["미검토"] == 0


def test_issue_output_uses_only_approved_findings_and_confirms(env) -> None:  # step 7
    import asyncio

    from app.research.issue_output import (
        IssueOutputRepository,
        Subtitle,
        TaskAssignments,
        TaskDrafts,
        build_issue_output,
        gather,
        render_section_html,
    )
    from app.research.reporting import SectionDraft
    from app.research.review_view import IssueReview

    run_id = pipeline.start_issue_run(env.repo, ISSUE, "pine", env.out, max_questions=1, with_community=False,
                                      explore=ONE_ROUND)
    env.worker(community=None).run_until_idle()
    review = IssueReview(env.repo.engine, run_id)
    assert gather(env.repo.engine, run_id)["facts"] == []  # nothing approved yet

    facts, reactions = review.facts(), review.reactions()
    review.apply("fact", facts, [{**f, "결정": "승인"} for f in facts], reviewer="t")
    review.apply("reaction", reactions, [{**r, "결정": "승인"} for r in reactions], reviewer="t")
    data = gather(env.repo.engine, run_id)
    assert len(data["facts"]) == len(facts) and len(data["public"]) == 1

    class LLM:
        async def chat(self, system, user, schema, **kw):
            if schema is Subtitle:
                return Subtitle(subtitle="방제 현장 대응")
            if schema is SectionDraft:
                if "출처 id는 붙이지 않는다" in system:
                    return SectionDraft(text="피해 체감에 대한 우려가 나타남.", claim_source_ids=[])
                return SectionDraft(text="재선충 방제가 진행됨 [S1].", claim_source_ids=["S1"])
            if schema is TaskDrafts:
                return TaskDrafts(tasks=[{"id": "K1", "task": "방제 체계 강화", "subtitle": "확산 차단",
                                          "contents": ["감염목 제거 확대", "피해목 123그루 제거"], "fact_ids": ["F1"],
                                          "topic_ids": []}])
            if schema is TaskAssignments:
                return TaskAssignments(assignments=[{"reaction_id": "R1", "task_id": "K1"}])
            raise AssertionError(schema)

    out = asyncio.run(build_issue_output(LLM(), data, number=2))
    assert out["title"] == "이슈 ② 소나무재선충병" and out["subtitle"] == "방제 현장 대응"
    labels = [p["label"].split(" · ")[1] for p in out["paragraphs"]]
    assert labels == ["배경·규모", "도정 대응", "현장 여론", "온라인 여론", "종합·과제"] and not out["problems"]
    texts = {p["label"].split(" · ")[1]: p["text"] for p in out["paragraphs"]}
    assert texts["도정 대응"].startswith("※") and texts["현장 여론"].startswith("※")  # no dated action, no voices: skipped
    assert texts["온라인 여론"] == "피해 체감에 대한 우려가 나타남."
    task = out["tasks"][0]
    assert task["contents"] == ["감염목 제거 확대"]  # a number not in the facts is dropped
    assert task["reaction"] == "판단 어려움" and task["basis"]["reactions"] == 1  # one reaction: no direction
    assert out["source_line"].startswith("자료: ") and "<script>" not in render_section_html(out)

    store = IssueOutputRepository(env.repo.engine)
    v1 = store.save(run_id, out, editor="t")
    v2 = store.confirm(run_id, v1, editor="t")
    assert store.latest(run_id, status="CONFIRMED")["_version"] == v2 == 2
    from app.research.review_view import month_overview

    month = month_overview(env.repo.engine)["2026-10"]
    assert [(i["issue"], i["output"]) for i in month] == [("소나무재선충병", "확정")]
    preview = asyncio.run(build_issue_output(LLM(), gather(env.repo.engine, run_id, include_pending=True)))
    with pytest.raises(ValueError):
        store.confirm(run_id, store.save(run_id, preview), editor="t")  # unreviewed findings never become final


def test_runs_of_one_report_issue_are_merged_without_double_counting(env) -> None:  # 묶은 이슈 (SOC = 사업별 실행)
    import asyncio

    from app.research.issue_output import (
        IssueOutputRepository,
        Subtitle,
        TaskAssignments,
        TaskDrafts,
        build_issue_output,
        gather,
        gather_group,
        group_key,
    )
    from app.research.metrics import MetricsService
    from app.research.reporting import SectionDraft
    from app.research.review_view import IssueReview, month_groups

    other = ISSUE.model_copy(update={"issue": "충청내륙철도"})
    a = pipeline.start_issue_run(env.repo, ISSUE, "pine", env.out, max_questions=1, with_community=False,
                                 explore=ONE_ROUND, group="SOC 확충")
    b = pipeline.start_issue_run(env.repo, other, "rail", env.out, max_questions=1, with_community=False,
                                 explore=ONE_ROUND, group="SOC 확충")
    env.worker(community=None).run_until_idle()
    for run_id in (a, b):
        review = IssueReview(env.repo.engine, run_id)
        facts, reactions = review.facts(), review.reactions()
        review.apply("fact", facts, [{**f, "결정": "승인"} for f in facts], reviewer="t")
        review.apply("reaction", reactions, [{**r, "결정": "승인"} for r in reactions], reviewer="t")

    single = gather(env.repo.engine, a)
    data = gather_group(env.repo.engine, [a, b], "SOC 확충")
    assert data["issue"]["issue"] == "SOC 확충" and data["issue"]["members"] == ["소나무재선충병", "충청내륙철도"]
    # both fake runs found the same documents, facts and quote: each counts once
    assert len(data["facts"]) == len(single["facts"]) and len(data["public"]) == len(single["public"]) == 1
    assert data["metrics"]["total_posts"] == single["metrics"]["total_posts"]
    assert data["metrics"]["members"] == ["소나무재선충병", "충청내륙철도"]
    assert data["run_id"] == group_key("SOC 확충") and len(group_key("SOC 확충")) == 32
    with pytest.raises(ValueError):
        gather_group(env.repo.engine, [a, a], "SOC 확충")  # one run is not a group

    seen = []

    class LLM:
        async def chat(self, system, user, schema, **kw):
            seen.append(user)
            if schema is Subtitle:
                return Subtitle(subtitle="광역교통망 확충")
            if schema is SectionDraft:
                return SectionDraft(text="국가계획 반영이 이어짐.", claim_source_ids=[])
            if schema is TaskDrafts:
                return TaskDrafts(tasks=[])
            if schema is TaskAssignments:
                return TaskAssignments(assignments=[])
            raise AssertionError(schema)

    out = asyncio.run(build_issue_output(LLM(), data, number=1))
    assert out["title"] == "이슈 ① SOC 확충"
    assert any("[소나무재선충병]" in u for u in seen)  # facts tell the writer which project they belong to
    store = IssueOutputRepository(env.repo.engine)
    store.save(group_key("SOC 확충"), out, editor="t")
    assert store.latest(group_key("SOC 확충"))["issue"] == "SOC 확충" and store.latest(a) is None

    assert {m["issue"] for m in month_groups(env.repo.engine)["2026-10"]["SOC 확충"]} == {"소나무재선충병", "충청내륙철도"}
    env.repo.set_run_group(b, "")
    assert [m["issue"] for m in month_groups(env.repo.engine)["2026-10"]["SOC 확충"]] == ["소나무재선충병"]
    assert env.repo.run_config(b).get("group") is None

    late = pipeline.start_issue_run(env.repo, ISSUE.model_copy(update={"end_date": date(2026, 10, 30)}), "late",
                                    env.out, max_questions=1, with_community=False, explore=ONE_ROUND)
    with pytest.raises(ValueError):
        MetricsService(env.repo.engine).compute_runs([a, late], provisional=True, store=False, name="SOC 확충")


def test_supplement_panel_data_links_upload_and_status(env) -> None:  # issue_review.py 2단계 '보완 자료 가져오기'
    import json
    from urllib.parse import parse_qs, urlsplit

    from app.research.imports import batch_id_for, import_into_run, parse_batch
    from app.research.review_view import IssueReview, supplement_links

    links = supplement_links("  서산 공항 ", date(2026, 11, 1), date(2026, 12, 25))
    x = parse_qs(urlsplit(links[0]["url"]).query)
    assert x["q"] == ['"서산 공항" since:2026-11-01 until:2026-12-26'] and x["f"] == ["live"]  # until is exclusive
    google = [link for link in links if "google.com" in link["url"]]
    assert {link["채널"] for link in links} == {"X", "CAFE", "COMMUNITY"} and len(google) == 4
    assert parse_qs(urlsplit(google[0]["url"]).query)["q"] == ["site:clien.net 서산 공항 after:2026-11-01 before:2026-12-26"]
    assert supplement_links("   ", date(2026, 11, 1), date(2026, 12, 25)) == []

    row = {"platform": "cafe", "content_type": "post", "url": "https://cafe.naver.com/taean/7",
           "text": "재선충 모두베기 신청 안내", "captured_at": "2026-10-20T10:00:00+09:00",
           "published_at": "2026-10-19T09:00:00+09:00", "collection_method": "browser"}
    text = json.dumps(row, ensure_ascii=False) + "\n"
    assert parse_batch(text) == parse_batch(json.dumps([row], ensure_ascii=False)) == [row]
    assert parse_batch("  \n") == []

    run_id = pipeline.start_issue_run(env.repo, ISSUE, "pine", env.out, max_questions=1, with_community=False,
                                      explore=ONE_ROUND)
    env.worker(community=None).run_until_idle()
    review = IssueReview(env.repo.engine, run_id)
    before = {s["채널"]: s for s in review.supplements()}
    assert before["CAFE"]["상태"] == "자료 대기" and before["CAFE"]["가져온 자료"] == 0 and before["CAFE"]["사유"]

    batch = batch_id_for(run_id, "cafe_upload", text)
    assert batch == batch_id_for(run_id, "cafe_upload", text) != batch_id_for("other", "cafe_upload", text)
    first = import_into_run(env.repo, run_id, parse_batch(text), batch_id=batch, source="upload:cafe_upload.jsonl")
    again = import_into_run(env.repo, run_id, parse_batch(text), batch_id=batch, source="upload:cafe_upload.jsonl")
    assert [r["status"] for r in again] == ["duplicate"] and first[0]["status"] != "duplicate"
    assert {s["채널"]: s for s in review.supplements()}["CAFE"]["가져온 자료"] == 1

    env.repo.requeue(run_id, [TaskStatus.WAITING_USER])
    env.worker(community=None).run_until_idle()
    assert {s["채널"]: s["상태"] for s in review.supplements()}["CAFE"] == "완료"


def test_evaluation_reads_run_material_without_writing(env) -> None:  # app/research/evaluation.py
    from sqlalchemy import func, select

    from app.orchestration.models import research_facts, research_reactions, research_topics
    from app.research.evaluation import material, score_material

    run_id = pipeline.start_issue_run(env.repo, ISSUE, "pine", env.out, max_questions=1, with_community=False,
                                      explore=ONE_ROUND)
    env.worker(community=None).run_until_idle()

    def counts():
        with env.repo.engine.connect() as conn:
            return [conn.execute(select(func.count()).select_from(t)).scalar() for t in
                    (research_facts, research_topics, research_reactions)]

    before = counts()
    data = material(env.repo.engine, [run_id])
    assert counts() == before  # read only
    assert len(data["facts"]) == before[0] and len(data["topics"]) == before[1]
    assert len(data["reactions"]) == before[2] and all(r["url"] for r in data["reactions"])
    assert data["metrics"]["channels"] and data["out_of_period"] == []
    card = {"name": "pine", "facts": [{"id": "F1", "level": "core", "text": "x", "all": [data["facts"][0].text[:6]]}],
            "discussions": [], "errors": []}
    scored = score_material(card, data)
    assert scored["fact_recall_core"]["found"] == 1 and scored["reactions"]["with_source"] == len(data["reactions"])
    assert material(env.repo.engine, [run_id], approved_only=True)["facts"] == []  # nothing approved yet


def test_review_screen_job_command_quotes_every_value() -> None:  # issue_review.py 보완 자료 → 백그라운드 작업
    import shlex

    from app.research.review_view import job_command

    rid = "a" * 32
    plain = job_command("/v/bin/python", rid)
    assert plain == (f"/v/bin/python -m app.research.pipeline retry --run-id {rid} && "
                     f"/v/bin/python -m app.research.pipeline rerun --run-id {rid} --stage reaction_candidates")
    yt = job_command("/v/bin/python", rid, youtube_queries=["보령 대전 고속도로", "", "x; rm -rf ~"],
                     youtube_require=[" 보령", ""])
    first = shlex.split(yt.split(" && ")[0])
    assert first == ["/v/bin/python", "-m", "app.research.collect.youtube", "--run-id", rid,
                     "--query", "보령 대전 고속도로", "--query", "x; rm -rf ~", "--require", "보령"]
    assert yt.endswith(plain)
    with pytest.raises(ValueError):
        job_command("/v/bin/python", rid, youtube_queries=["  "])  # asked for YouTube but gave no query
    with pytest.raises(ValueError):
        job_command("/v/bin/python", "abc; ls")  # not a run id


def test_facts_only_run_saves_facts_without_opinion_stages_and_joins_its_group(env) -> None:
    from app.research.findings import FindingsRepository
    from app.research.collect import CollectionRepository
    from app.research.issue_output import gather_group

    whole = ISSUE.model_copy(update={"issue": "SOC 확충"})
    umbrella = pipeline.start_issue_run(env.repo, whole, "soc_all", env.out, max_questions=1, with_community=False,
                                        explore=ONE_ROUND, group="SOC 확충", facts_only=True)
    project = pipeline.start_issue_run(env.repo, ISSUE, "pine", env.out, max_questions=1, with_community=False,
                                       explore=ONE_ROUND, group="SOC 확충")
    env.worker(community=None).run_until_idle()

    stages = Counter(t["stage"] for t in env.repo.tasks(umbrella))
    assert stages[pipeline.FACT_FINDINGS] == 1 and stages[pipeline.FACT_SYNTHESIZE] == 1
    assert not {pipeline.OPINION_PLAN_STAGE, pipeline.REACTION_CANDIDATES, pipeline.SAVE_OUTPUTS} & set(stages)
    status = env.repo.run_status(umbrella)
    assert status["completed"] == status["total"] and env.repo.run_config(umbrella)["facts_only"] is True

    issue_id = CollectionRepository(env.repo.engine).issue_id(umbrella, "SOC 확충")
    facts = FindingsRepository(env.repo.engine).current(issue_id, "fact")
    synth = pipeline._one(env.repo.stage_results(umbrella, pipeline.FACT_SYNTHESIZE), pipeline.FACT_SYNTHESIZE)
    assert len(facts) == len(synth["fact"]["key_facts"]) + len(synth["fact"]["timeline"]) > 0
    assert FindingsRepository(env.repo.engine).current(issue_id, "reaction") == []

    data = gather_group(env.repo.engine, [umbrella, project], "SOC 확충", include_pending=True)
    assert set(data["issue"]["members"]) == {"SOC 확충", ISSUE.issue}
    assert any(f["project"] == "SOC 확충" for f in data["facts"])

    # rerunning the fact synthesis also refreshes the saved facts
    assert pipeline.FACT_FINDINGS in pipeline.RERUNNABLE[pipeline.FACT_SYNTHESIZE]


def test_review_screen_start_and_test_commands() -> None:  # issue_review.py 새 이슈 실행·관리
    import shlex

    from app.research.review_view import start_command, test_command

    cmd = start_command("/v/py", name="soc_all", region="충청남도", issue="SOC 확충", start="2026-11-01",
                        end="2026-12-25", group=" SOC 확충 ", facts_only=True)
    assert shlex.split(cmd) == ["/v/py", "-m", "app.research.pipeline", "start", "--name", "soc_all", "--region",
                                "충청남도", "--start", "2026-11-01", "--end", "2026-12-25", "--issue", "SOC 확충",
                                "--group", "SOC 확충", "--facts-only"]
    plain = start_command("/v/py", name="x1", region="충청남도", issue="서산공항", start="2026-11-01", end="2026-11-30")
    assert "--group" not in plain and "--facts-only" not in plain
    for bad in ({"name": "soc all"}, {"name": "a;rm"}, {"issue": " "}, {"end": "2026-13-01"}, {"start": "2026-12-26"}):
        args = {"name": "x", "region": "충청남도", "issue": "i", "start": "2026-11-01", "end": "2026-12-25", **bad}
        with pytest.raises(ValueError):
            start_command("/v/py", **args)
    assert shlex.split(test_command("/v/py")) == ["/v/py", "-m", "pytest", "tests_v2", "tests", "-q"]


def test_monthly_report_group_context_merges_runs_into_one_issue(env) -> None:  # reporting.py --group
    from app.research.reporting import build_context, build_group_context

    a = pipeline.start_issue_run(env.repo, ISSUE, "pine", env.out, max_questions=1, with_community=False,
                                 explore=ONE_ROUND, group="G")
    b = pipeline.start_issue_run(env.repo, ISSUE.model_copy(update={"issue": "충청내륙철도"}), "rail", env.out,
                                 max_questions=1, with_community=False, explore=ONE_ROUND, group="G")
    env.worker(community=None).run_until_idle()

    single = build_context(env.repo.engine, a, provisional=True)
    ctx = build_group_context(env.repo.engine, [a, b], "G", provisional=True, source_offset=3)
    assert ctx.issue["issue"] == "G" and ctx.issue["members"] == [ISSUE.issue, "충청내륙철도"]
    # the fake runs found the same documents: each fact, topic and quote appears once
    assert len(ctx.facts) == len(single.facts) and len(ctx.reactions) == len(single.reactions)
    assert len({t["topic"] for t in ctx.topics}) == len(ctx.topics) == len(single.topics)
    assert all(f["text"].startswith("[") for f in ctx.facts) and [f["id"] for f in ctx.facts][:1] == ["F1"]
    assert ctx.metrics["members"] == [ISSUE.issue, "충청내륙철도"]
    assert all(int(s[1:]) > 3 for s in ctx.sources)  # ids continue after the earlier issues' sources
    cited = {s for item in ctx.facts + ctx.topics + ctx.reactions for s in item["source_ids"]}
    assert cited <= set(ctx.sources)
    with pytest.raises(ValueError):
        build_group_context(env.repo.engine, [a, a], "G", provisional=True)


def test_review_screen_report_command() -> None:
    import shlex

    from app.research.review_view import report_command

    cmd = report_command("/v/py", title="2026년 11~12월 보고서", groups=["SOC 확충", " "], run_ids=["b" * 32],
                         out="output/report/2026-11")
    assert shlex.split(cmd) == ["/v/py", "-m", "app.research.reporting", "--title", "2026년 11~12월 보고서", "--out",
                                "output/report/2026-11", "--group", "SOC 확충", "--run-id", "b" * 32, "--provisional"]
    for bad in ({"title": " "}, {"groups": [], "run_ids": []}, {"run_ids": ["x;ls"]}, {"out": "../etc"}, {"out": "/tmp/x y"}):
        args = {"title": "t", "groups": ["G"], "run_ids": [], "out": "output/report/x", **bad}
        with pytest.raises(ValueError):
            report_command("/v/py", **args)


def test_paste_name_is_a_safe_stem() -> None:
    import pytest

    from app.research.review_view import paste_name

    assert paste_name("x_soc_air") == "x_soc_air"
    assert paste_name("../../etc/x soc.jsonl") == "x_soc"
    assert paste_name(" 서산공항 X ") == "서산공항_X"
    with pytest.raises(ValueError):
        paste_name(" / ")


def test_report_command_for_one_ungrouped_run() -> None:
    from app.research.review_view import report_command

    run = "d72c5a3aa03d4a85b9661d28f6b0e5d6"
    cmd = report_command("py", title="공공기관 이전", groups=[], run_ids=[run], out="output/report/2026-11-12_pubinst")
    assert cmd.endswith(f"--run-id {run} --provisional") and "--group" not in cmd


def test_job_command_recognised_by_its_command_line() -> None:
    from app.research.review_view import is_job_command

    assert is_job_command("/bin/bash -c /Users/x/.venv/bin/python3.12 -m app.research.reporting --title t")
    assert is_job_command("/bin/bash -c py -m pytest tests_v2 tests -q")
    assert not is_job_command("/System/Library/CoreServices/Finder.app/Contents/MacOS/Finder")
    assert not is_job_command("")
