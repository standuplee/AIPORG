"""Google News search through its public RSS feed, for articles inside a past period.

The Naver news API has no date range: run in December for an October issue, its pages fill with
November and December articles. The Google News feed takes ``after:YYYY-MM-DD before:YYYY-MM-DD``
inside the query, so the pipeline sends the analysis period with the query text (``period_query``).

The feed is not an official API (its format is documented by users, not by Google) and returns at most
about 100 items, with no paging. Item links go through news.google.com; when the press URL can be read
from the link it is kept as ``original_url`` so the same article found through Naver is one document.
"""

from __future__ import annotations

import base64
import re
import xml.etree.ElementTree as ET
from datetime import date, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import requests

from app.search.base import SearchProviderBase, clean_text
from app.search.schemas import SearchChannel, SearchProvider, SearchResult

FEED = "https://news.google.com/rss/search"
LOCALE = {"hl": "ko", "gl": "KR", "ceid": "KR:ko"}


def period_query(text: str, start: date, end: date) -> str:
    """``before:`` is exclusive, so the day after the inclusive end date is sent."""

    return f"{text} after:{start.isoformat()} before:{(end + timedelta(days=1)).isoformat()}"


_URL_IN_BYTES = re.compile(rb"https?://[\x21-\x7e]+")


def decode_article_url(link: str) -> str | None:
    """The press URL when the article id carries it in plain bytes (older ids); None otherwise.

    Newer ids are opaque and would need extra requests to Google; those keep the news.google.com link.
    """

    parts = urlsplit(link)
    if parts.netloc != "news.google.com" or "/articles/" not in parts.path:
        return None
    token = parts.path.rsplit("/", 1)[-1]
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    except (ValueError, TypeError):
        return None
    found = _URL_IN_BYTES.search(raw)
    if not found:
        return None
    url = found.group(0).decode("ascii", "ignore")
    return url if urlsplit(url).netloc else None


def parse_feed(xml_text: str, query: str, limit: int) -> list[SearchResult]:
    root = ET.fromstring(xml_text)
    results = []
    for rank, item in enumerate(root.iter("item"), 1):
        if rank > limit:
            break
        title = clean_text(item.findtext("title"))
        source = item.find("source")
        press = clean_text(source.text) if source is not None else ""
        if press and title.endswith(f" - {press}"):
            title = title[: -len(f" - {press}")]
        link = (item.findtext("link") or "").strip()
        try:
            published_at = parsedate_to_datetime(item.findtext("pubDate") or "")
        except (TypeError, ValueError):
            published_at = None
        results.append(SearchResult(
            provider=SearchProvider.GOOGLE_NEWS, channel=SearchChannel.NEWS, query=query, sort="accuracy",
            title=title, snippet=f"{title} ({press})" if press else title, url=link,
            original_url=decode_article_url(link), published_at=published_at, rank=rank))
    return results


class GoogleNewsProvider(SearchProviderBase):
    channels = frozenset({SearchChannel.NEWS})

    def _request(self, query, channel, limit, sort, page=1):
        if page > 1:
            return []  # the feed has no paging: everything comes on the first page
        response = requests.get(FEED, params={"q": query, **LOCALE}, timeout=15)
        response.raise_for_status()
        return parse_feed(response.text, query, limit)
