"""YouTube videos and comments for one research run (implementation spec §6: 유튜브 1차 = Data API).

The research pipeline has no YouTube engine; YouTube enters a run as an import
batch, like Chrome-extension or manual material. This module searches the
Data API for the run's period, fetches video details and top-level comments,
turns them into import rows with ``youtube_api_items`` and imports them as one
batch, so period judgement, identity, comment→video links and idempotency all
follow the existing import contract. It makes no LLM call; relevance beyond
the optional ``require`` terms is judged later by the reaction stage.

Usage (then re-run the reaction stage so the new material is analysed):
    ./.venv/bin/python -m app.research.collect.youtube --run-id <id> \\
        --query "보령 대전 고속도로" --query "충청내륙철도" [--require 충남 --require 보령] \\
        [--pages 1] [--comment-pages 1]
    ./.venv/bin/python -m app.research.pipeline rerun --run-id <id> --stage reaction_candidates

Quota (free 10,000 units/day): search.list 100 per page, videos.list 1 per 50
videos, commentThreads.list 1 per page — the CLI prints the units it used.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import requests

logger = logging.getLogger("app.research.collect.youtube")

API = "https://www.googleapis.com/youtube/v3"
KST = timezone(timedelta(hours=9))
UNITS = {"search": 100, "videos": 1, "commentThreads": 1}
# Comment pages are skipped (not failed) when the owner turned comments off or the video is gone.
SKIP_COMMENT_REASONS = frozenset({"commentsDisabled", "videoNotFound", "forbidden"})

Getter = Callable[[str, Mapping[str, Any]], "ApiResponse"]


@dataclass
class ApiResponse:
    status_code: int
    payload: dict[str, Any]


class YouTubeApiError(RuntimeError):
    def __init__(self, status: int, reason: str, message: str) -> None:
        super().__init__(f"YouTube API HTTP {status} {reason}: {message}")
        self.status, self.reason = status, reason


def _requests_get(url: str, params: Mapping[str, Any]) -> ApiResponse:
    response = requests.get(url, params=dict(params), timeout=30)
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    return ApiResponse(response.status_code, payload)


class YouTubeApi:
    def __init__(self, api_key: str, *, get: Optional[Getter] = None) -> None:
        if not api_key:
            raise ValueError("YouTube API key is empty (set AIPORG2_YOUTUBE_API_KEY in .env)")
        self._key, self._get = api_key, get or _requests_get
        self.units = 0

    def call(self, resource: str, **params: Any) -> dict[str, Any]:
        self.units += UNITS[resource]
        response = self._get(f"{API}/{resource}", {**params, "key": self._key})
        if 200 <= response.status_code < 300:
            return response.payload
        error = response.payload.get("error", {}) if isinstance(response.payload, dict) else {}
        reasons = [e.get("reason", "") for e in error.get("errors", []) if isinstance(e, dict)]
        raise YouTubeApiError(response.status_code, reasons[0] if reasons else "", str(error.get("message", "")))


def period_bounds(start: date, end: date) -> tuple[str, str]:
    """KST calendar period [start, end] (end inclusive) → RFC 3339 UTC publishedAfter / publishedBefore."""

    after = datetime.combine(start, time.min, KST).astimezone(timezone.utc)
    before = datetime.combine(end + timedelta(days=1), time.min, KST).astimezone(timezone.utc)
    return after.strftime("%Y-%m-%dT%H:%M:%SZ"), before.strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", text or "").casefold()


def matches(video: Mapping[str, Any], require: Iterable[str]) -> bool:
    terms = [_norm(t) for t in require if t.strip()]
    if not terms:
        return True
    sn = video.get("snippet", {})
    text = _norm(f"{sn.get('title', '')} {sn.get('description', '')} {' '.join(sn.get('tags', []) or [])}")
    return any(t in text for t in terms)


@dataclass
class YouTubeCollection:
    videos: list[dict[str, Any]] = field(default_factory=list)
    threads: list[dict[str, Any]] = field(default_factory=list)
    log: list[dict[str, Any]] = field(default_factory=list)


def collect(api: YouTubeApi, queries: list[str], start: date, end: date, *, require: Iterable[str] = (),
            pages: int = 1, comment_pages: int = 1, per_page: int = 50) -> YouTubeCollection:
    after, before = period_bounds(start, end)
    out = YouTubeCollection()
    ids: list[str] = []
    for query in dict.fromkeys(q.strip() for q in queries if q.strip()):
        token, found, new = None, 0, 0
        for _ in range(pages):
            params = {"part": "snippet", "type": "video", "q": query, "maxResults": per_page, "order": "relevance",
                      "publishedAfter": after, "publishedBefore": before, "regionCode": "KR",
                      "relevanceLanguage": "ko"}
            if token:
                params["pageToken"] = token
            page = api.call("search", **params)
            for item in page.get("items", []):
                vid = item.get("id", {}).get("videoId")
                if not vid:
                    continue
                found += 1
                if vid not in ids:
                    ids.append(vid)
                    new += 1
            token = page.get("nextPageToken")
            if not token:
                break
        out.log.append({"query": query, "found": found, "new": new})
        logger.info("  유튜브 '%s': 검색 %d건, 새 영상 %d건", query, found, new)

    details: list[dict[str, Any]] = []
    for i in range(0, len(ids), 50):
        details += api.call("videos", part="snippet,statistics", id=",".join(ids[i:i + 50]),
                            maxResults=50).get("items", [])
    out.videos = [v for v in details if matches(v, require)]
    logger.info("  유튜브 영상: 상세 %d건 중 필수어 일치 %d건", len(details), len(out.videos))

    for video in out.videos:
        if int(video.get("statistics", {}).get("commentCount", 0) or 0) == 0:
            continue
        token = None
        for _ in range(comment_pages):
            params = {"part": "snippet", "videoId": video["id"], "maxResults": 100, "order": "relevance",
                      "textFormat": "plainText"}
            if token:
                params["pageToken"] = token
            try:
                page = api.call("commentThreads", **params)
            except YouTubeApiError as exc:
                if exc.reason in SKIP_COMMENT_REASONS or exc.status == 404:
                    logger.info("  댓글 건너뜀 %s: %s", video["id"], exc.reason or exc.status)
                    break
                raise
            out.threads += page.get("items", [])
            token = page.get("nextPageToken")
            if not token:
                break
    logger.info("  유튜브 댓글: %d건 (영상 %d개)", len(out.threads), len(out.videos))
    return out


def main(argv: Optional[list[str]] = None) -> None:
    from dotenv import load_dotenv

    from app.orchestration.cache import cache_key
    from app.research.imports import import_into_run, print_import_summary, youtube_api_items
    from app.research.pipeline import _repository

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--query", action="append", required=True, help="검색어 (여러 번 지정)")
    parser.add_argument("--require", action="append", default=[],
                        help="제목·설명·태그에 하나라도 있어야 하는 단어 (여러 번 지정, 생략 시 필터 없음)")
    parser.add_argument("--pages", type=int, default=1, help="검색어당 검색 페이지 수 (페이지당 최대 50건, 100유닛)")
    parser.add_argument("--comment-pages", type=int, default=1, help="영상당 댓글 페이지 수 (페이지당 최대 100건)")
    args = parser.parse_args(argv)
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s", datefmt="%H:%M:%S")

    repo = _repository()
    cfg = repo.run_config(args.run_id)
    issue = cfg["issue"]
    api = YouTubeApi(os.getenv("AIPORG2_YOUTUBE_API_KEY") or os.getenv("YOUTUBE_API_KEY") or "")
    found = collect(api, args.query, date.fromisoformat(issue["start_date"]), date.fromisoformat(issue["end_date"]),
                    require=args.require, pages=args.pages, comment_pages=args.comment_pages)
    rows = youtube_api_items(found.videos, found.threads, captured_at=datetime.now(KST))

    out_dir = Path(cfg["out_dir"]) / "imports"
    out_dir.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n"
    batch_id = f"youtube-{cache_key(run=args.run_id, rows=text)[:12]}"
    path = out_dir / f"{batch_id}.jsonl"
    path.write_text(text, encoding="utf-8")
    print(f"유튜브 영상 {len(found.videos)}건·댓글 {len(found.threads)}건 → {path} (API {api.units}유닛 사용)")
    if not rows:
        return
    print_import_summary(batch_id, import_into_run(repo, args.run_id, rows, batch_id=batch_id, source=str(path)))
    print(f"다음: ./.venv/bin/python -m app.research.pipeline rerun --run-id {args.run_id} --stage reaction_candidates")


if __name__ == "__main__":
    main()
