"""P0-B: page collector statuses, raw payload files, idempotent page storage, one document per URL."""

from datetime import datetime, timezone
from pathlib import Path

import requests

from app.orchestration.models import orchestration_metadata
from app.orchestration.repository import TaskRepository, create_orchestration_engine
from app.research.collect import CollectionRepository, CollectStatus, RawStore, SearchPageCollector
from app.search.schemas import SearchChannel, SearchProvider, SearchResult

AT = datetime(2026, 10, 7, tzinfo=timezone.utc)


def _hit(n: int, *, snippet: str = "요약", url: str | None = None) -> SearchResult:
    return SearchResult(provider=SearchProvider.NAVER, channel=SearchChannel.NEWS, query="q", sort="accuracy",
                        title=f"제목{n}", snippet=snippet, url=url or f"https://news.example.com/{n}",
                        published_at=AT, rank=n)


class _Provider:
    channels = frozenset({SearchChannel.NEWS})

    def __init__(self, behaviour):
        self.behaviour = behaviour

    async def search(self, query, channel, limit=10, sort="accuracy", page=1):
        return self.behaviour(page, limit)


def _http_error(code: int, retry_after: str | None = None) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = code
    if retry_after:
        response.headers["Retry-After"] = retry_after
    return requests.HTTPError(response=response)


def _raise(exc):
    def behaviour(page, limit):
        raise exc
    return behaviour


# ---------------------------------------------------------------- collector
def test_success_page_reports_next_cursor_until_max_pages() -> None:
    collector = SearchPageCollector(_Provider(lambda page, limit: [_hit(i) for i in range(limit)]), limit=3, max_pages=2)
    first = collector.search("재선충", SearchChannel.NEWS, "accuracy")
    assert first.status is CollectStatus.SUCCESS and len(first.items) == 3 and first.next_cursor == "2"
    assert first.raw["request"]["page"] == 1 and len(first.raw["items"]) == 3
    assert collector.search("재선충", SearchChannel.NEWS, "accuracy", "2").next_cursor is None


def test_short_page_has_no_next_cursor() -> None:
    collector = SearchPageCollector(_Provider(lambda page, limit: [_hit(1)]), limit=10, max_pages=5)
    assert collector.search("재선충", SearchChannel.NEWS, "accuracy").next_cursor is None


def test_failures_become_statuses_not_exceptions() -> None:
    def status(exc):
        return SearchPageCollector(_Provider(_raise(exc))).search("q", SearchChannel.NEWS, "accuracy")

    limited = status(_http_error(429, "7"))
    assert limited.status is CollectStatus.RATE_LIMITED and limited.retry_after_s == 7
    assert status(_http_error(403)).status is CollectStatus.ACCESS_REQUIRED
    assert status(_http_error(500)).status is CollectStatus.FAILED
    assert status(requests.ReadTimeout("slow")).status is CollectStatus.FAILED
    unsupported = SearchPageCollector(_Provider(lambda p, l: [])).search("q", SearchChannel.CAFE, "accuracy")
    assert unsupported.status is CollectStatus.UNSUPPORTED


# ---------------------------------------------------------------- raw store
def test_raw_store_is_content_addressed_and_atomic(tmp_path: Path) -> None:
    store = RawStore(tmp_path)
    ref = store.put({"items": [1, 2], "q": "재선충"})
    assert store.put({"q": "재선충", "items": [1, 2]}) == ref  # same content, same file
    assert b'"q":"\xec\x9e\xac' in store.get(ref)
    assert not list(tmp_path.rglob("*.tmp"))


# --------------------------------------------------------------- repository
def _setup(tmp_path: Path):
    engine = create_orchestration_engine(f"sqlite:///{tmp_path / 'collect.db'}")
    orchestration_metadata.create_all(engine)
    tasks = TaskRepository(engine)
    collection = CollectionRepository(engine)
    run_id = tasks.create_run({})
    with engine.begin() as conn:
        issue_id = collection.ensure_issue_on(conn, run_id, "소나무재선충병")
        q1 = collection.ensure_query_on(conn, issue_id, purpose="FACT_RESEARCH", provider="naver",
                                        channel="news", sort="accuracy", text="태안 재선충")
        q2 = collection.ensure_query_on(conn, issue_id, purpose="FACT_RESEARCH", provider="daum",
                                        channel="web", sort="accuracy", text="태안 재선충")
        same = collection.ensure_query_on(conn, issue_id, purpose="FACT_RESEARCH", provider="naver",
                                          channel="news", sort="accuracy", text="태안  재선충")
    assert same == q1  # whitespace-normalized duplicate query is not added twice
    return engine, collection, q1, q2


def test_saving_the_same_page_twice_is_a_no_op(tmp_path: Path) -> None:  # spec T05 basis
    engine, collection, q1, _ = _setup(tmp_path)
    for _ in range(2):
        with engine.begin() as conn:
            collection.save_page_on(conn, q1, "1", status=CollectStatus.SUCCESS, items=[_hit(1), _hit(2)],
                                    raw_ref="ab/x.json", next_cursor=None)
    assert collection.counts() == {"documents": 2, "versions": 2, "discoveries": 2, "pages": 1, "queries": 2}
    assert collection.page(q1, "1")["item_count"] == 2


def test_same_article_from_two_queries_is_one_document_with_two_paths(tmp_path: Path) -> None:  # spec T04 basis
    engine, collection, q1, q2 = _setup(tmp_path)
    with engine.begin() as conn:
        new1 = collection.save_page_on(conn, q1, "1", status=CollectStatus.SUCCESS, items=[_hit(1)],
                                       raw_ref=None, next_cursor=None)
        new2 = collection.save_page_on(conn, q2, "1", status=CollectStatus.SUCCESS,
                                       items=[_hit(1, url="https://www.news.example.com/1/?utm_source=x")],
                                       raw_ref=None, next_cursor=None)
    assert (new1, new2) == (1, 0)
    assert collection.counts()["documents"] == 1
    assert {p["query_id"] for p in collection.discovery_paths("https://news.example.com/1")} == {q1, q2}


def test_changed_snippet_adds_a_version_and_results_keep_engine_order(tmp_path: Path) -> None:
    engine, collection, q1, q2 = _setup(tmp_path)
    with engine.begin() as conn:
        collection.save_page_on(conn, q2, "1", status=CollectStatus.SUCCESS, items=[_hit(3), _hit(1, snippet="새 요약")],
                                raw_ref=None, next_cursor=None)
        collection.save_page_on(conn, q1, "1", status=CollectStatus.SUCCESS, items=[_hit(1), _hit(2)],
                                raw_ref=None, next_cursor=None)
    assert collection.counts()["versions"] == 4  # hit 1 seen with two different snippets
    titles = [r.title for r in collection.discovered_results([q1, q2])]
    assert titles == ["제목1", "제목2", "제목3", "제목1"]


def test_failed_page_is_recorded_without_documents(tmp_path: Path) -> None:
    engine, collection, q1, _ = _setup(tmp_path)
    with engine.begin() as conn:
        collection.save_page_on(conn, q1, "1", status=CollectStatus.ACCESS_REQUIRED, items=[], raw_ref=None,
                                next_cursor=None, errors=["HTTP 403"])
    page = collection.page(q1, "1")
    assert page["status"] == "ACCESS_REQUIRED" and page["error"] == "HTTP 403" and page["item_count"] == 0
    assert collection.counts()["documents"] == 0


def test_opinion_documents_take_the_channel_of_the_query_that_found_them(tmp_path: Path) -> None:
    engine, collection, q1, _ = _setup(tmp_path)  # q1 is a FACT_RESEARCH naver/news query
    run_id = TaskRepository(engine).create_run({})  # its own transaction, not nested in the one below
    with engine.begin() as conn:
        issue_id = collection.ensure_issue_on(conn, run_id, "x")
        fact_q = collection.ensure_query_on(conn, issue_id, purpose="FACT_RESEARCH", provider="naver", channel="WEB",
                                            sort="accuracy", text="재선충")
        opinion_q = collection.ensure_query_on(conn, issue_id, purpose="OPINION_CORPUS", provider="daum",
                                               channel="BLOG", sort="accuracy", text="재선충")
        collection.save_page_on(conn, fact_q, "1", status=CollectStatus.SUCCESS, items=[_hit(1)], raw_ref=None,
                                next_cursor=None)
        collection.save_page_on(conn, opinion_q, "1", status=CollectStatus.SUCCESS, items=[_hit(1)], raw_ref=None,
                                next_cursor=None)
    docs = collection.issue_documents(issue_id, "OPINION_CORPUS", "clean-v1")
    assert [d["channel"] for d in docs] == ["BLOG"]  # not WEB/NEWS from the fact search that stored it first
