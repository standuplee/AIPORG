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
import json
import re
import time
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


_SIGNATURE = re.compile(r'data-n-a-sg="([^"]+)"')
_TIMESTAMP = re.compile(r'data-n-a-ts="([^"]+)"')
# the URL sits in a JSON string inside a JSON string: "=" and "&" arrive as \u003d / \\u0026
_DECODED = re.compile(r'\[\\"garturlres\\",\\"(https?://(?:[^"\\]|\\+u[0-9a-fA-F]{4})+)')
_UNICODE_ESCAPE = re.compile(r"\\+u([0-9a-fA-F]{4})")
BATCH_URL = "https://news.google.com/_/DotsSplashUi/data/batchexecute"


def resolve_article_url(link: str, *, session=None, timeout: float = 10) -> str | None:
    """The press URL of a news.google.com article link.

    Older ids carry it in plain bytes. Newer ids ("AU_yqL…") are opaque: the article page gives a signature and
    timestamp, and Google's own page endpoint returns the URL for them. This is the same request the Google News
    page makes when a reader clicks a story; it is not a documented API, so any failure returns None and the
    caller keeps the news.google.com link.
    """

    plain = decode_article_url(link)
    if plain:
        return plain
    parts = urlsplit(link)
    if parts.netloc != "news.google.com" or "/articles/" not in parts.path:
        return None
    article_id = parts.path.rsplit("/", 1)[-1]
    http = session or requests
    try:
        page = http.get(f"https://news.google.com/rss/articles/{article_id}", params=LOCALE, timeout=timeout)
        page.raise_for_status()
        sig, ts = _SIGNATURE.search(page.text), _TIMESTAMP.search(page.text)
        if not (sig and ts):
            return None
        inner = ('["garturlreq",[["X","X",["X","X"],null,null,1,1,"KR:ko",null,1,null,null,null,null,null,0,1],'
                 f'"X","X",1,[1,1,1],1,1,null,0,0,null,0],"{article_id}",{ts.group(1)},"{sig.group(1)}"]')
        payload = json.dumps([[["Fbv4je", inner, None, "generic"]]])
        answer = http.post(BATCH_URL, data={"f.req": payload}, timeout=timeout,
                           headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"})
        answer.raise_for_status()
    except (requests.RequestException, ValueError):
        return None
    found = _DECODED.search(answer.text)
    return _UNICODE_ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), found.group(1)) if found else None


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
    """``resolve`` turns opaque article links into press URLs (one page + one request per article, paced),
    so the article text can be fetched and the same story found through Naver is one document."""

    channels = frozenset({SearchChannel.NEWS})

    def __init__(self, *, resolve: bool = True, pause_s: float = 0.4) -> None:
        self.resolve, self.pause_s = resolve, pause_s

    def _request(self, query, channel, limit, sort, page=1):
        if page > 1:
            return []  # the feed has no paging: everything comes on the first page
        response = requests.get(FEED, params={"q": query, **LOCALE}, timeout=15)
        response.raise_for_status()
        results = parse_feed(response.text, query, limit)
        if not self.resolve:
            return results
        out = []
        with requests.Session() as session:
            for result in results:
                if result.original_url is None:
                    time.sleep(self.pause_s)
                    result = result.model_copy(update={"original_url": resolve_article_url(result.url, session=session)})
                out.append(result)
        return out


def main() -> None:
    """./.venv/bin/python -m app.search.google_news "검색어 after:2026-10-01 before:2026-11-01" — resolves 3 links."""

    import sys

    response = requests.get(FEED, params={"q": sys.argv[1], **LOCALE}, timeout=15)
    response.raise_for_status()
    for result in parse_feed(response.text, sys.argv[1], 3):
        print(result.title, "→", resolve_article_url(result.url) or "해석 실패")


if __name__ == "__main__":
    main()
