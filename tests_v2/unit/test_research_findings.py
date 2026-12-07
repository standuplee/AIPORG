"""P0-E: versioned findings with evidence (T10), review with version check and audit log, LLM call log (§9)."""

import asyncio
from pathlib import Path

import pytest
from pydantic import BaseModel

from app.orchestration.models import orchestration_metadata
from app.orchestration.repository import TaskRepository, create_orchestration_engine
from app.research.collect import CollectionRepository, CollectStatus
from app.research.findings import (
    Evidence,
    Finding,
    FindingsRepository,
    ReviewConflict,
    ReviewRefused,
    reaction_findings,
)
from app.research.imports import ImportRepository
from app.research.llm_audit import LLMCallRepository, RecordingLLM
from app.search.opinion import ReactionPost
from app.search.schemas import SearchChannel, SearchProvider, SearchResult

POST = SearchResult(provider=SearchProvider.DAUM, channel=SearchChannel.CAFE, query="q", sort="accuracy",
                    title="태안 소나무 다 베었네요", snippet="방제가 너무 늦었다는 생각이 듭니다",
                    url="https://cafe.daum.net/taean/1", rank=1)


def _setup(tmp_path: Path):
    engine = create_orchestration_engine(f"sqlite:///{tmp_path / 'findings.db'}")
    orchestration_metadata.create_all(engine)
    tasks = TaskRepository(engine)
    collection = CollectionRepository(engine)
    run_id = tasks.create_run({})
    with engine.begin() as conn:
        issue_id = collection.ensure_issue_on(conn, run_id, "소나무재선충병")
        query_id = collection.ensure_query_on(conn, issue_id, purpose="OPINION_CORPUS", provider="daum", channel="CAFE",
                                              sort="accuracy", text="태안 재선충")
        collection.save_page_on(conn, query_id, "1", status=CollectStatus.SUCCESS, items=[POST], raw_ref=None,
                                next_cursor=None)
    docs = collection.document_ids([POST])
    return engine, FindingsRepository(engine), issue_id, docs, run_id


def _reaction(quote: str) -> ReactionPost:
    return ReactionPost(result_id=POST.result_id, channel="CAFE", title=POST.title, reaction_evidence=quote,
                        verification_reason="평가 표현", url=POST.url, snippet=POST.snippet)


def _save(engine, findings, issue_id, items):
    with engine.begin() as conn:
        return findings.save_on(conn, issue_id, items)


def test_reaction_with_a_real_quote_is_pending_and_can_be_approved(tmp_path: Path) -> None:
    engine, findings, issue_id, docs, _ = _setup(tmp_path)
    assert _save(engine, findings, issue_id, reaction_findings([_reaction("방제가 너무 늦었다")], docs))["new"] == 1
    row = findings.current(issue_id, "reaction")[0]
    assert row["status"] == "PENDING" and row["evidence"][0]["quote_verified"] == 1

    result = findings.review("reaction", row["id"], 1, "approve", reason="실제 주민 평가", reviewer="서라")
    assert result["status"] == "APPROVED"
    log = findings.reviews(row["id"])
    assert [(r["decision"], r["reviewer"], r["entity_version"]) for r in log] == [("APPROVED", "서라", 1)]


def test_t10_quote_not_in_the_source_is_excluded_and_cannot_be_approved(tmp_path: Path) -> None:
    engine, findings, issue_id, docs, _ = _setup(tmp_path)
    counts = _save(engine, findings, issue_id, reaction_findings([_reaction("도정에 크게 실망했다")], docs))
    assert counts["excluded"] == 1
    row = findings.current(issue_id, "reaction")[0]
    assert (row["status"], row["status_reason"]) == ("EXCLUDED", "quote not found in the source document")
    with pytest.raises(ReviewRefused):
        findings.review("reaction", row["id"], 1, "approve")


def test_same_payload_is_not_saved_twice_and_a_change_is_a_new_version(tmp_path: Path) -> None:
    engine, findings, issue_id, docs, _ = _setup(tmp_path)
    first = reaction_findings([_reaction("방제가 너무 늦었다")], docs)
    assert _save(engine, findings, issue_id, first) == {"new": 1, "unchanged": 0, "excluded": 0, "superseded": 0, "kept_reviewed": 0}
    assert _save(engine, findings, issue_id, first) == {"new": 0, "unchanged": 1, "excluded": 0, "superseded": 0, "kept_reviewed": 0}
    old = findings.current(issue_id, "reaction")[0]
    _save(engine, findings, issue_id, reaction_findings([_reaction("너무 늦었다는 생각")], docs))
    new = findings.current(issue_id, "reaction")[0]
    assert (old["version"], new["version"]) == (1, 2)

    with pytest.raises(ReviewConflict):  # the reviewer looked at version 1
        findings.review("reaction", old["id"], 1, "approve")
    assert findings.review("reaction", new["id"], 2, "exclude", reason="중복")["status"] == "EXCLUDED"


def test_a_rerun_supersedes_unreviewed_findings_it_no_longer_contains(tmp_path: Path) -> None:
    for name, approve, expected in (("pending", False, "SUPERSEDED"), ("approved", True, "APPROVED")):
        (tmp_path / name).mkdir()
        engine, findings, issue_id, docs, _ = _setup(tmp_path / name)
        _save(engine, findings, issue_id, reaction_findings([_reaction("방제가 너무 늦었다")], docs))
        if approve:
            row = findings.current(issue_id, "reaction")[0]
            findings.review("reaction", row["id"], row["version"], "approve")
        with engine.begin() as conn:  # the rerun no longer finds it
            counts = findings.save_on(conn, issue_id, [], replace_kinds=("reaction",))
        assert counts["superseded"] == (0 if approve else 1)
        assert findings.current(issue_id, "reaction")[0]["status"] == expected  # a reviewer's call is kept


def test_a_correction_is_a_new_reviewed_version_that_reruns_do_not_overwrite(tmp_path: Path) -> None:
    engine, findings, issue_id, docs, _ = _setup(tmp_path)
    items = reaction_findings([_reaction("방제가 너무 늦었다")], docs,
                              {POST.result_id: {"author_type": "unknown", "sentiment": "positive", "public": False}})
    _save(engine, findings, issue_id, items)
    row = findings.current(issue_id, "reaction")[0]
    out = findings.correct("reaction", row["id"], row["version"],
                           {"label": {"author_type": "public", "public": True, "sentiment": "negative"}}, "approve",
                           reviewer="검수자")
    now = findings.current(issue_id, "reaction")[0]
    assert (now["version"], now["status"]) == (2, "APPROVED") and out["version"] == 2
    assert now["payload"]["label"] == {"author_type": "public", "sentiment": "negative", "public": True}
    assert now["evidence"][0]["quote_verified"] == 1  # evidence carried over
    assert findings.reviews(now["id"])[0]["reason"] == "수정: label"
    with pytest.raises(ReviewConflict):
        findings.correct("reaction", row["id"], row["version"], {}, "approve")
    assert _save(engine, findings, issue_id, items)["kept_reviewed"] == 1  # the rerun keeps the correction
    assert findings.current(issue_id, "reaction")[0]["version"] == 2


def test_facts_and_topics_keep_their_evidence_documents(tmp_path: Path) -> None:
    engine, findings, issue_id, docs, _ = _setup(tmp_path)
    _save(engine, findings, issue_id, [
        Finding("fact", "kf:x", {"fact": "도-산림청 협약 체결"}, [Evidence(docs[POST.result_id], POST.result_id)]),
        Finding("topic", "topic:방제지연", {"topic": "방제 지연"}, [Evidence(None, "unknown-id")]),
    ])
    fact = findings.current(issue_id, "fact")[0]
    assert fact["status"] == "PENDING" and fact["evidence"][0]["document_id"] == docs[POST.result_id]
    assert findings.current(issue_id, "topic")[0]["evidence"][0]["document_id"] is None
    assert findings.review("fact", fact["id"], 1, "hold")["status"] == "HELD"


def test_imported_documents_for_analysis_follow_the_period_rules(tmp_path: Path) -> None:
    engine, _, issue_id, _, run_id = _setup(tmp_path)
    rows = [{"platform": "x", "content_type": "post", "url": f"https://x.com/a/status/{n}", "text": f"글 {n}",
             "published_at": at, "captured_at": "2026-11-20T00:00:00+09:00", "collection_method": "x_logged_in"}
            for n, at in [(1, "2026-10-03T00:00:00+09:00"), (2, "2026-11-03T00:00:00+09:00"), (3, None)]]
    from datetime import date
    ImportRepository(engine).import_batch(run_id, issue_id, "x", rows, purpose="OPINION_CORPUS",
                                          start=date(2026, 10, 1), end=date(2026, 10, 31))
    docs, skipped = ImportRepository(engine).analysis_documents(run_id)
    assert [r.snippet for _, r in docs] == ["글 1", "글 3"]
    assert {r.channel for _, r in docs} == {SearchChannel.X} and docs[0][1].provider is SearchProvider.IMPORT
    assert skipped == {"import_after_period": 1}


class _Answer(BaseModel):
    ok: bool


class _FakeQwen:
    model = "qwen3:8b"

    def __init__(self, fail=False):
        self.fail = fail

    async def chat(self, system, user, schema, **kw):
        if self.fail:
            raise TimeoutError("slow")
        return schema(ok=True)

    async def expand(self, issue):
        return await self.chat("plan prompt", str(issue), _Answer)


def test_llm_calls_are_logged_with_model_prompt_and_input_hashes(tmp_path: Path) -> None:
    engine, _, _, _, run_id = _setup(tmp_path)
    calls = LLMCallRepository(engine)
    llm = RecordingLLM(_FakeQwen(), calls, run_id=run_id, task_id="t1", stage="plan")
    asyncio.run(llm.expand("issue"))  # expand's inner chat goes through the recorder
    with pytest.raises(TimeoutError):
        asyncio.run(RecordingLLM(_FakeQwen(fail=True), calls, run_id=run_id, task_id="t2", stage="llm")
                    .chat("sys", "user", _Answer))
    rows = calls.calls(run_id)
    assert [(r["stage"], r["ok"], r["schema_name"], r["model_id"]) for r in rows] == [
        ("plan", 1, "_Answer", "qwen3:8b"), ("llm", 0, "_Answer", "qwen3:8b")]
    assert len(rows[0]["prompt_hash"]) == 64 and rows[0]["output_hash"] and "TimeoutError" in rows[1]["error"]
