"""YouTube Data API collection for a research run: period bounds in KST, video de-duplication across
queries, required-term filter, comment pages (skipped when disabled) and import into the run."""

from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from app.orchestration.models import orchestration_metadata
from app.orchestration.repository import TaskRepository, create_orchestration_engine
from app.research.collect.youtube import ApiResponse, YouTubeApi, YouTubeApiError, collect, matches, period_bounds
from app.research.imports import import_into_run, youtube_api_items

START, END = date(2026, 11, 1), date(2026, 12, 25)


def _video(vid: str, title: str, comments: int = 1, published: str = "2026-12-16T05:00:00Z") -> dict:
    return {"id": vid, "snippet": {"title": title, "description": "", "publishedAt": published},
            "statistics": {"viewCount": "10", "likeCount": "1", "commentCount": str(comments)}}


def _thread(cid: str, vid: str, text: str = "드디어 뚫리네요", published: str = "2026-12-17T01:00:00Z") -> dict:
    return {"snippet": {"videoId": vid, "totalReplyCount": 0, "topLevelComment": {
        "id": cid, "snippet": {"videoId": vid, "textOriginal": text, "publishedAt": published, "likeCount": 2}}}}


class FakeGet:
    def __init__(self, routes: dict) -> None:
        self.routes, self.calls = routes, []

    def __call__(self, url: str, params) -> ApiResponse:
        resource = url.rsplit("/", 1)[-1]
        self.calls.append((resource, dict(params)))
        handler = self.routes[resource]
        return handler(dict(params)) if callable(handler) else handler


def test_period_bounds_cover_whole_kst_days() -> None:
    assert period_bounds(START, END) == ("2026-10-31T15:00:00Z", "2026-12-25T15:00:00Z")


def test_matches_requires_any_term_ignoring_spaces_and_case() -> None:
    video = _video("a", "보령 대전 고속도로 국가계획 반영")
    assert matches(video, []) is True
    assert matches(video, ["보령대전"]) is True
    assert matches(video, ["서산공항"]) is False


def test_collect_dedups_videos_filters_and_reads_comment_pages() -> None:
    searches = {"보령 대전 고속도로": {"items": [{"id": {"videoId": "v1"}}, {"id": {"videoId": "v2"}}]},
                "충청내륙철도": {"items": [{"id": {"videoId": "v2"}}, {"id": {"videoId": "v3"}}]}}
    details = {"v1": _video("v1", "보령~대전 고속도로 확정"), "v2": _video("v2", "충청내륙철도 태안 첫 철도"),
               "v3": _video("v3", "전국 고속도로 소식", comments=0)}
    comment_pages = {None: {"items": [_thread("c1", "v1")], "nextPageToken": "p2"},
                     "p2": {"items": [_thread("c2", "v1")]}}

    def comments(params):
        if params["videoId"] == "v2":
            return ApiResponse(403, {"error": {"message": "disabled", "errors": [{"reason": "commentsDisabled"}]}})
        return ApiResponse(200, comment_pages[params.get("pageToken")])

    get = FakeGet({
        "search": lambda p: ApiResponse(200, searches[p["q"]]),
        "videos": lambda p: ApiResponse(200, {"items": [details[i] for i in p["id"].split(",")]}),
        "commentThreads": comments,
    })
    api = YouTubeApi("key", get=get)
    out = collect(api, ["보령 대전 고속도로", "충청내륙철도", "충청내륙철도"], START, END,
                  require=["보령", "충청내륙철도"], comment_pages=2)

    assert [v["id"] for v in out.videos] == ["v1", "v2"]             # v3 fails the required terms
    assert [t["snippet"]["topLevelComment"]["id"] for t in out.threads] == ["c1", "c2"]
    assert out.log == [{"query": "보령 대전 고속도로", "found": 2, "new": 2}, {"query": "충청내륙철도", "found": 2, "new": 1}]
    search_params = [p for r, p in get.calls if r == "search"][0]
    assert (search_params["publishedAfter"], search_params["publishedBefore"]) == period_bounds(START, END)
    assert search_params["key"] == "key"
    assert len([1 for r, _ in get.calls if r == "videos"]) == 1     # one details call for 3 ids
    assert api.units == 2 * 100 + 1 + 3                               # 2 searches, 1 videos, 3 comment pages


def test_collect_raises_on_other_api_errors() -> None:
    get = FakeGet({"search": ApiResponse(403, {"error": {"message": "quota", "errors": [{"reason": "quotaExceeded"}]}})})
    with pytest.raises(YouTubeApiError) as exc:
        collect(YouTubeApi("key", get=get), ["충청내륙철도"], START, END)
    assert exc.value.reason == "quotaExceeded"


def test_empty_key_is_refused() -> None:
    with pytest.raises(ValueError):
        YouTubeApi("")


def test_import_into_run_links_comments_and_judges_period(tmp_path: Path) -> None:
    engine = create_orchestration_engine(f"sqlite:///{tmp_path / 'yt.db'}")
    orchestration_metadata.create_all(engine)
    repo = TaskRepository(engine)
    run_id = repo.create_run({"issue": {"issue": "SOC 확충", "region": "충청남도",
                                        "start_date": START.isoformat(), "end_date": END.isoformat()}})
    rows = youtube_api_items([_video("v1", "보령~대전 고속도로")],
                             [_thread("c1", "v1"), _thread("c2", "v1", published="2026-10-01T00:00:00Z")],
                             captured_at=datetime(2026, 12, 28, tzinfo=timezone.utc))
    results = import_into_run(repo, run_id, rows, batch_id="youtube-test", source="test")
    assert [r["status"] for r in results] == ["accepted", "accepted", "accepted"]
    assert [r["period"] for r in results] == ["IN_PERIOD", "IN_PERIOD", "BACKGROUND"]   # comment judged on its own date
    assert all(r["parent_found"] for r in results)                                       # comments linked to the video
    again = import_into_run(repo, run_id, rows, batch_id="youtube-test", source="test")
    assert {r["status"] for r in again} == {"duplicate"}
