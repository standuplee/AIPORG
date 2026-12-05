"""P0-D import contract: one document per post across paths (T04), idempotent batches (T05),
comment periods judged on their own dates (T06), captures flagged for review (T09 basis)."""

from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from sqlalchemy import select

from app.orchestration.models import orchestration_metadata, research_documents
from app.orchestration.repository import TaskRepository, create_orchestration_engine
from app.research.collect import CollectionRepository, CollectStatus
from app.research.imports import (
    AssetStore,
    ImportRepository,
    identity,
    ImportItem,
    read_batch,
    youtube_api_items,
    youtube_csv_items,
)
from app.search.schemas import SearchChannel, SearchProvider, SearchResult

START, END = date(2026, 10, 1), date(2026, 10, 31)
NOW = "2026-11-20T10:00:00+09:00"


def _setup(tmp_path: Path):
    engine = create_orchestration_engine(f"sqlite:///{tmp_path / 'imports.db'}")
    orchestration_metadata.create_all(engine)
    tasks = TaskRepository(engine)
    collection = CollectionRepository(engine)
    run_id = tasks.create_run({})
    with engine.begin() as conn:
        issue_id = collection.ensure_issue_on(conn, run_id, "소나무재선충병")
    imports = ImportRepository(engine)

    def run(batch_id, rows):
        return imports.import_batch(run_id, issue_id, batch_id, rows, purpose="OPINION_CORPUS", start=START, end=END)

    return engine, collection, imports, run, run_id, issue_id


def _row(**kw):
    base = {"platform": "cafe", "content_type": "post", "captured_at": NOW, "collection_method": "chrome_extension"}
    return {**base, **kw}


def test_t04_api_hit_and_chrome_import_of_the_same_post_are_one_document(tmp_path: Path) -> None:
    engine, collection, _, run, _, issue_id = _setup(tmp_path)
    with engine.begin() as conn:
        query_id = collection.ensure_query_on(conn, issue_id, purpose="OPINION_CORPUS", provider="daum",
                                              channel="CAFE", sort="accuracy", text="태안 재선충")
        hit = SearchResult(provider=SearchProvider.DAUM, channel=SearchChannel.CAFE, query="태안 재선충", sort="accuracy",
                           title="태안 소나무 다 베어내네요", snippet="재선충 때문에", url="https://cafe.daum.net/taean/123",
                           rank=1)
        collection.save_page_on(conn, query_id, "1", status=CollectStatus.SUCCESS, items=[hit], raw_ref=None,
                                next_cursor=None)
    result = run("chrome-1", [_row(url="https://www.cafe.daum.net/taean/123/?utm_source=share",
                                   title="태안 소나무 다 베어내네요", text="재선충 때문에 동네 산이 비었어요",
                                   published_at="2026-10-11T09:00:00+09:00")])[0]
    assert result["status"] == "accepted" and result["merged"] is True
    assert collection.counts()["documents"] == 1
    methods = {p["method"] for p in collection.discovery_paths("https://cafe.daum.net/taean/123")}
    assert methods == {"api", "chrome_extension"}  # both discovery paths kept


def test_t05_resending_a_batch_creates_nothing_new(tmp_path: Path) -> None:
    _, collection, imports, run, run_id, _ = _setup(tmp_path)
    rows = [_row(item_key="a", url="https://cafe.naver.com/x/1", text="재선충 방제 일정 문의"),
            _row(item_key="b", url="https://cafe.naver.com/x/2", text="모두베기 신청 방법")]
    first = run("batch-1", rows)
    again = run("batch-1", rows)
    assert [r["status"] for r in first] == ["accepted", "accepted"]
    assert [r["status"] for r in again] == ["duplicate", "duplicate"]
    assert collection.counts()["documents"] == 2 and len(imports.items(run_id)) == 2


def test_a_batch_id_cannot_be_reused_for_another_run(tmp_path: Path) -> None:
    engine, collection, imports, run, _, _ = _setup(tmp_path)
    run("batch-1", [_row(url="https://cafe.naver.com/x/1", text="재선충 방제 일정 문의")])
    other = TaskRepository(engine).create_run({})
    with engine.begin() as conn:
        other_issue = collection.ensure_issue_on(conn, other, "소나무재선충병")
    with pytest.raises(ValueError, match="already belongs"):
        imports.import_batch(other, other_issue, "batch-1", [_row(url="https://cafe.naver.com/x/1", text="t")],
                             purpose="OPINION_CORPUS", start=START, end=END)


def test_t06_comment_period_is_judged_on_the_comment_date(tmp_path: Path) -> None:
    engine, _, _, run, _, _ = _setup(tmp_path)
    video = _row(platform="youtube", content_type="video", external_id="vid1", title="재선충 현장 리포트",
                 published_at="2026-09-28T18:00:00+09:00", comment_total=120)
    comments = [
        _row(platform="youtube", content_type="comment", external_id=f"c{i}", parent_external_id="vid1",
             text=f"댓글 {i}", published_at=at)
        for i, at in enumerate(["2026-10-15T08:00:00+09:00", "2026-11-02T08:00:00+09:00", "2026-10-31T23:30:00+09:00"])
    ]
    results = run("yt", [video, *comments])
    assert [r["period"] for r in results] == ["BACKGROUND", "IN_PERIOD", "AFTER_PERIOD", "IN_PERIOD"]
    with engine.connect() as conn:
        parent = conn.execute(select(research_documents.c.id).where(research_documents.c.external_key == "vid1")).scalar_one()
        parents = conn.execute(select(research_documents.c.parent_id).where(
            research_documents.c.platform == "youtube_comment")).scalars().all()
    assert parents == [parent, parent, parent]


def test_invalid_rows_are_rejected_with_reasons_and_do_not_stop_the_batch(tmp_path: Path) -> None:
    _, collection, _, run, _, _ = _setup(tmp_path)
    results = run("mixed", [
        _row(url="https://cafe.naver.com/x/9"),  # no text or title
        _row(platform="tiktok", url="https://tiktok.com/1", text="t"),
        _row(text="아이디 없음"),
        _row(url="https://cafe.naver.com/x/10", text="정상 글"),
    ])
    assert [r["status"] for r in results] == ["rejected", "rejected", "rejected", "accepted"]
    assert "text or title" in results[0]["reason"] and "platform" in results[1]["reason"]
    assert collection.counts()["documents"] == 1


def test_capture_only_items_are_marked_uncertain(tmp_path: Path) -> None:
    _, _, imports, run, run_id, _ = _setup(tmp_path)
    result = run("insta", [_row(platform="instagram", evidence_asset_id="ab" * 32, text="내포 공공기관 이전 집회 사진")])[0]
    assert result["identity_uncertain"] is True and result["period"] == "UNKNOWN"
    assert imports.items(run_id)[0]["identity_uncertain"] == 1


def test_identity_rules_per_platform() -> None:
    def key(**kw):
        return identity(ImportItem.model_validate(_row(**kw)))[:2]

    assert key(platform="x", url="https://x.com/someone/status/1789?s=20", text="t") == ("x", "1789")
    assert key(platform="instagram", url="https://www.instagram.com/p/AbC-12/", text="t") == ("instagram", "AbC-12")
    assert key(platform="youtube", content_type="video", url="https://youtu.be/vid9", title="t") == ("youtube", "vid9")
    assert key(platform="news", content_type="article", url="https://www.news.com/a/1?utm_medium=x", title="t") == (
        "web", "news.com/a/1")


def test_youtube_api_and_csv_converters(tmp_path: Path) -> None:
    captured = datetime(2026, 11, 20, tzinfo=timezone.utc)
    api_rows = youtube_api_items(
        [{"id": "v1", "snippet": {"title": "태안 재선충", "publishedAt": "2026-10-05T00:00:00Z"},
          "statistics": {"viewCount": "100", "commentCount": "7"}}],
        [{"snippet": {"videoId": "v1", "totalReplyCount": 1,
                      "topLevelComment": {"id": "c1", "snippet": {"textOriginal": "안타깝네요", "likeCount": 3,
                                                                 "publishedAt": "2026-10-06T00:00:00Z"}}}}],
        captured_at=captured)
    assert api_rows[0]["comment_total"] == 7 and api_rows[1]["parent_external_id"] == "v1"

    videos, comments = tmp_path / "v.csv", tmp_path / "c.csv"
    videos.write_text("﻿issue,query,published,channel,title,views,likes,comment_count,duration,video_id,url,description,region\n"
                      "재선충병,q,2026-10-01T00:00:00Z,ch,영상A,10,1,2,PT1M,vA,https://www.youtube.com/watch?v=vA,설명,충남\n",
                      encoding="utf-8")
    comments.write_text("﻿issue,region,in_oct,themes,video_title,channel,published,likes,replies,text\n"
                        "재선충병,충남,Y,t,영상A,ch,2026-10-02T00:00:00Z,1,0,마음이 아프네요\n", encoding="utf-8")
    rows = youtube_csv_items(videos, comments, captured_at=captured)
    assert [r["content_type"] for r in rows] == ["video", "comment"]
    assert rows[1]["parent_external_id"] == "vA" and rows[1]["external_id"].startswith("csv-")
    batch = tmp_path / "rows.jsonl"
    batch.write_text("\n".join(__import__("json").dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    assert read_batch(batch) == rows


def test_asset_store_keeps_one_copy_per_file(tmp_path: Path) -> None:
    engine, *_ = _setup(tmp_path)
    capture = tmp_path / "shot.png"
    capture.write_bytes(b"\x89PNG fake")
    store = AssetStore(engine, tmp_path / "assets")
    first, second = store.add(capture), store.add(capture)
    assert first == second and len(first) == 64
    assert len(list((tmp_path / "assets").rglob("*.png"))) == 1


def test_accepted_count_by_channel(tmp_path: Path) -> None:
    _, _, imports, run, run_id, _ = _setup(tmp_path)
    run("b", [_row(url="https://cafe.naver.com/x/1", text="글"),
              _row(content_type="comment", parent_url="https://cafe.naver.com/x/1", text="댓글", external_id="k1")])
    assert imports.accepted_count(run_id, "CAFE") == 2
    assert imports.accepted_count(run_id, "BLOG") == 0
