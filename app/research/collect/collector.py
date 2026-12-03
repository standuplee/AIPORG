"""Collector contract (spec §6): one call fetches one page and never raises.

``search(text, channel, sort, cursor) -> PageResult(items, next_cursor, status, errors, raw)``.
A failing engine reports a status instead of an exception, so one channel
cannot stop the others. The caller decides whether a status is worth a retry.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional

import requests

from app.search.base import SearchProviderBase
from app.search.schemas import SearchChannel, SearchResult


class CollectStatus(str, Enum):
    SUCCESS = "SUCCESS"
    PARTIAL = "PARTIAL"
    ACCESS_REQUIRED = "ACCESS_REQUIRED"
    RATE_LIMITED = "RATE_LIMITED"
    UNSUPPORTED = "UNSUPPORTED"
    FAILED = "FAILED"


TRANSIENT = frozenset({CollectStatus.RATE_LIMITED, CollectStatus.FAILED})


@dataclass
class PageResult:
    items: list[SearchResult]
    next_cursor: Optional[str]
    status: CollectStatus
    errors: list[str] = field(default_factory=list)
    raw: Any = None
    retry_after_s: Optional[float] = None


def dump_result(result: SearchResult) -> dict[str, Any]:
    """``result_id`` is computed; leave it out so the forbid-extra model validates again."""

    return result.model_dump(mode="json", exclude={"result_id"})


class SearchPageCollector:
    """Wraps an existing search provider (Naver/Daum API) page by page.

    The providers already parse the API response, so the raw payload kept for
    a page is the parsed item list plus the request parameters.
    """

    def __init__(self, provider: SearchProviderBase, *, limit: int = 10, max_pages: int = 1) -> None:
        self.provider = provider
        self.limit = limit
        self.max_pages = max_pages

    def search(self, text: str, channel: SearchChannel, sort: str, cursor: Optional[str] = None) -> PageResult:
        page = int(cursor or "1")
        request = {"query": text, "channel": channel.value, "sort": sort, "page": page, "limit": self.limit}
        if channel not in self.provider.channels:
            return PageResult([], None, CollectStatus.UNSUPPORTED, [f"{channel.value} not supported"], request)
        try:
            items = asyncio.run(self.provider.search(text, channel, self.limit, sort, page))
        except requests.HTTPError as exc:
            code = exc.response.status_code if exc.response is not None else None
            retry_after = _retry_after(exc.response)
            if code == 429:
                status = CollectStatus.RATE_LIMITED
            elif code in (401, 403):
                status = CollectStatus.ACCESS_REQUIRED
            else:
                status = CollectStatus.FAILED
            return PageResult([], None, status, [f"HTTP {code}"], request, retry_after)
        except (requests.Timeout, requests.ConnectionError, TimeoutError, ConnectionError) as exc:
            return PageResult([], None, CollectStatus.FAILED, [f"{type(exc).__name__}: {exc}"], request)
        next_cursor = str(page + 1) if len(items) >= self.limit and page < self.max_pages else None
        raw = {"request": request, "items": [dump_result(r) for r in items]}
        return PageResult(items, next_cursor, CollectStatus.SUCCESS, [], raw)


class CommunityProvider:
    """Exposes the community web-search (one search per enabled site) as a provider with one channel."""

    channels = frozenset({SearchChannel.COMMUNITY})

    def __init__(self, community) -> None:
        if community is None:
            raise ValueError("community search is not configured")
        self.community = community

    async def search(self, query: str, channel: SearchChannel, limit: int = 10, sort: str = "accuracy",
                     page: int = 1) -> list[SearchResult]:
        return await self.community.search(query, limit, page)


def _retry_after(response) -> Optional[float]:
    header = response.headers.get("Retry-After") if response is not None else None
    return float(header) if header and str(header).isdigit() else None
