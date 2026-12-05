"""Google News RSS: news inside a past period (Naver news has no date range)."""

from datetime import date

from app.search.google_news import decode_article_url, parse_feed, period_query
from app.search.schemas import SearchChannel, SearchProvider

OLD_ID = "CBMiK2h0dHBzOi8vd3d3LnlvbmhhcG5ld3MuY28ua3IvYXJ0aWNsZS8xMjPSAQA"
FEED = f"""<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>q - Google 뉴스</title>
<item><title>태안 소나무재선충병 방제 착수 - 연합뉴스</title>
<link>https://news.google.com/rss/articles/{OLD_ID}?oc=5</link>
<pubDate>Tue, 07 Oct 2026 01:00:00 GMT</pubDate>
<description>&lt;a href="x"&gt;태안 소나무재선충병 방제 착수&lt;/a&gt;&lt;font&gt;연합뉴스&lt;/font&gt;</description>
<source url="https://www.yna.co.kr">연합뉴스</source></item>
<item><title>보령 재선충 피해 - 충청투데이</title><link>https://news.google.com/rss/articles/CBMiopaqueXYZ?oc=5</link>
<pubDate>Wed, 15 Oct 2026 03:00:00 GMT</pubDate><source url="https://www.cctoday.co.kr">충청투데이</source></item>
</channel></rss>"""


def test_period_is_sent_with_an_exclusive_end() -> None:
    assert period_query("소나무재선충병 충남", date(2026, 10, 1), date(2026, 10, 31)) == \
        "소나무재선충병 충남 after:2026-10-01 before:2026-11-01"


def test_feed_items_become_news_results_without_the_press_suffix() -> None:
    results = parse_feed(FEED, "q", limit=10)
    assert [r.title for r in results] == ["태안 소나무재선충병 방제 착수", "보령 재선충 피해"]
    first = results[0]
    assert (first.provider, first.channel, first.rank) == (SearchProvider.GOOGLE_NEWS, SearchChannel.NEWS, 1)
    assert first.published_at.isoformat() == "2026-10-07T01:00:00+00:00"
    assert first.original_url == "https://www.yonhapnews.co.kr/article/123"  # same id as the Naver hit of this URL
    assert results[1].original_url is None  # opaque id: keeps the news.google.com link
    assert len(parse_feed(FEED, "q", limit=1)) == 1


def test_only_google_article_links_are_decoded() -> None:
    assert decode_article_url("https://example.com/rss/articles/abc") is None
    assert decode_article_url("https://news.google.com/rss/articles/!!!") is None


def test_opaque_links_are_resolved_through_the_article_page() -> None:
    from types import SimpleNamespace

    from app.search.google_news import resolve_article_url

    class Session:
        def __init__(self):
            self.posted = None

        def get(self, url, **kw):
            assert url == "https://news.google.com/rss/articles/CBMiAU_yqLopaque"
            return SimpleNamespace(text='<div data-n-a-sg="SIG" data-n-a-ts="1700000000"></div>', raise_for_status=lambda: None)

        def post(self, url, data, **kw):
            self.posted = data["f.req"]
            body = (')]}\'\n[["wrb.fr","Fbv4je","[\\"garturlres\\",'
                    '\\"https://www.newscj.com/news/articleView.html?idxno\\\\u003d3335\\\\u0026p\\\\u003d1\\",1]",null]]')
            return SimpleNamespace(text=body, raise_for_status=lambda: None)

    session = Session()
    link = "https://news.google.com/rss/articles/CBMiAU_yqLopaque?oc=5"
    assert resolve_article_url(link, session=session) == "https://www.newscj.com/news/articleView.html?idxno=3335&p=1"
    assert "CBMiAU_yqLopaque" in session.posted and "SIG" in session.posted and "1700000000" in session.posted

    class Broken(Session):
        def get(self, url, **kw):
            return SimpleNamespace(text="<html>no signature</html>", raise_for_status=lambda: None)

    assert resolve_article_url(link, session=Broken()) is None  # keeps the Google link
