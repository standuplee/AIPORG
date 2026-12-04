"""Deterministic metric rules (spec §10)."""

from datetime import date

from app.research.findings import period_of_text
from app.research.metrics import sentiment_summary, stars, week_bucket


def test_weeks_are_fixed_kst_day_ranges() -> None:
    assert [week_bucket(date(2026, 10, d)) for d in (1, 7, 8, 22, 28, 29, 31)] == \
        ["1~7일", "1~7일", "8~14일", "22~28일", "22~28일", "29~31일", "29~31일"]
    assert week_bucket(date(2026, 2, 28)) == "22~28일"


def test_sentiment_needs_a_sample_before_ratios() -> None:
    assert sentiment_summary([])["judgement"] == "분석 불가"
    assert sentiment_summary([{"sentiment": "negative"}] * 2)["judgement"] == "방향 판단 어려움"
    small = sentiment_summary([{"sentiment": "negative"}] * 5)
    assert "ratios" not in small and small["counts"]["negative"] == 5
    big = sentiment_summary([{"sentiment": "negative"}] * 6 + [{"sentiment": "positive"}] * 4)
    assert big["ratios"] == {"positive": 40.0, "neutral": 0.0, "negative": 60.0, "mixed": 0.0}


def test_interest_stars_are_relative_to_the_top_topic() -> None:
    assert [stars(n, 10) for n in (10, 6, 1, 0)] == [5, 3, 1, None]


def test_dates_in_sources_are_placed_against_the_period() -> None:
    start, end = date(2026, 10, 1), date(2026, 10, 31)
    assert period_of_text("2025-10-21 의회 통과", start, end) == "BACKGROUND"
    assert period_of_text("2026년 10월", start, end) == "IN_PERIOD"
    assert period_of_text("2026.11.02", start, end) == "AFTER_PERIOD"
    assert period_of_text("10월", start, end) == "UNKNOWN"  # no year: not guessed
