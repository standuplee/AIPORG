"""Event extraction rules that code enforces (spec §9 FactExtractor)."""

import asyncio
from datetime import date

from app.research.events import Event, EventBatch, extract, grounded, resolve_date, same_event

ARTICLE = ("충남도와 산림청은 5일 태안에서 소나무재선충병 산업화 방제 업무협약을 체결했다. "
           "도내 감염목은 5월 말 기준 13만 9922그루로 전년의 26배에 달한다. 태안군의회는 19일 국가재난 지정을 건의했다.")


def test_dates_take_the_year_only_from_the_text_or_the_article() -> None:
    oct6 = date(2026, 10, 6)
    assert resolve_date("10월 5일", oct6) == "2026-10-05"
    assert resolve_date("2025년 9월 9일", oct6) == "2025-09-09"
    assert resolve_date("12월 3일", oct6) == "2025-12-03"  # a later month than the article: last year
    assert resolve_date("5월 말", oct6) == "2026-05"
    assert resolve_date("지난 15일", oct6) is None and resolve_date("10월 5일", None) is None


def test_an_event_needs_its_quote_and_numbers_in_the_article() -> None:
    ok = Event(date="5월 말", event="도내 감염목이 13만 9922그루로 전년의 26배임", category="background",
               quote="도내 감염목은 5월 말 기준 13만 9922그루로 전년의 26배에 달한다")
    assert grounded(ok, ARTICLE)
    assert not grounded(ok.model_copy(update={"event": "감염목 15만 그루"}), ARTICLE)  # number not in the article
    assert not grounded(ok.model_copy(update={"quote": "감염목이 크게 늘었다"}), ARTICLE)  # paraphrased quote


def test_the_same_event_from_two_outlets_is_merged() -> None:
    class LLM:
        async def chat(self, system, user, schema, **kw):
            return EventBatch(events=[Event(date="10월 5일", event="충남도와 산림청이 태안에서 산업화 방제 업무협약을 체결함",
                                            category="action", quote="소나무재선충병 산업화 방제 업무협약을 체결했다")])

    docs = [{"result_id": f"r{i}", "document_id": f"d{i}", "title": "t", "text": ARTICLE, "published": date(2026, 10, 6),
             "url": "u"} for i in range(2)]
    events = asyncio.run(extract(LLM(), {"issue": "소나무재선충병", "region": "충청남도"}, docs))
    assert len(events) == 1 and events[0]["date"] == "2026-10-05" and len(events[0]["evidence"]) == 2
    assert same_event({"date": "2026-10-05", "event": "업무협약 체결"}, {"date": "2026-10-19", "event": "업무협약 체결"}) is False
