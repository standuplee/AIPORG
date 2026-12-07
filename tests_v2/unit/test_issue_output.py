"""Rules of one issue's report section that the model must not decide (step 7)."""

from app.research.issue_output import press_name, reaction_label, short_date


def test_task_reaction_label_is_counted_and_needs_three_reactions() -> None:
    assert reaction_label(["positive", "positive"]) == "판단 어려움"
    assert reaction_label(["positive"] * 7 + ["neutral"] * 3) == "매우 긍정"
    assert reaction_label(["positive"] * 5 + ["neutral"] * 3 + ["negative"] * 2) == "대체로 긍정"
    assert reaction_label(["negative"] * 4 + ["neutral"] * 4 + ["positive"] * 2) == "중립-부정"
    assert reaction_label(["neutral"] * 5) == "중립"


def test_press_names_and_dates_for_the_source_line() -> None:
    assert press_name("https://www.yna.co.kr/view/AKR1") == "연합뉴스"
    assert press_name("https://m.cctoday.co.kr/news/1") == "충청투데이"
    assert press_name("https://unknown-press.kr/1") == "unknown-press.kr"
    assert short_date("2026-08-12") == "8.12" and short_date("2026-08") is None
