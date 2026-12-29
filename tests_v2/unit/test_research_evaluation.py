from pathlib import Path

import pytest

from app.research.evaluation import (
    Unit,
    channel_of,
    hits,
    load_card,
    norm,
    report_units,
    score_material,
    score_report,
    score_units,
    scorecard_md,
)

CARD = {
    "name": "테스트",
    "period": ["2026-11-01", "2026-12-25"],
    "facts": [
        {"id": "F01", "level": "core", "text": "총사업비 4조 2,628억 원", "all": ["4조2628억"]},
        {"id": "F02", "level": "minor", "text": "총연장 71.8㎞", "all": ["71.8km"]},
        {"id": "F03", "level": "core", "text": "충청내륙철도 5차 철도망 반영", "all": ["충청내륙철도"], "any": ["5차", "국가철도망"]},
    ],
    "discussions": [{"id": "D01", "label": "보령선 미반영", "all": ["보령선"]}],
    "errors": [{"id": "E01", "label": "예타 통과 오기", "regex": "서산공항.{0,20}예타.{0,8}통과(했|함)"}],
}


def test_norm_ignores_spaces_commas_and_unit_spelling() -> None:
    assert norm("4조 2,628억 원") == "4조2628억원"
    assert norm("71.8㎞ 구간") == norm("71.8 km 구간") == "71.8km구간"
    assert norm("보령∼대전") == "보령~대전"


def test_hits_needs_all_terms_and_one_alternative() -> None:
    item = CARD["facts"][2]
    assert hits(norm("충청내륙철도가 제5차 국가철도망에 반영"), item)
    assert not hits(norm("충청내륙철도 사업비"), item)  # no alternative term
    assert not hits(norm("5차 국가철도망 반영"), item)  # required term missing
    assert not hits("anything", {"id": "X"})  # an item with no terms never matches


def test_score_units_recall_weights_and_errors() -> None:
    units = [Unit("보령~대전 고속도로 총사업비 4조 2,628억 원", "a"), Unit("총연장 71.8 km", "b"),
             Unit("서산공항은 예타를 통과했다", "c")]
    r = score_units(CARD, units, units + [Unit("보령선 제외 비판", "d")])
    assert r["fact_recall_core"] == {"found": 1, "total": 2, "rate": 0.5}
    assert r["fact_recall_minor"]["found"] == 1
    assert r["fact_recall_weighted"] == round(3 / 5, 3)  # core 2 + minor 1 of 2+1+2
    assert r["discussion_recall"]["found"] == 1 and r["facts"]["F01"][0]["where"] == "a"
    assert r["error_count"] == 1 and r["errors"]["E01"][0]["where"] == "c"


def test_report_units_cites_whole_paragraph_and_skips_front_matter() -> None:
    text = "\n".join([
        "# 2026년 11~12월 보고서", "| 항목 | 내용 |", "| --- | --- |", "| 조사 방법 | 댓글 검색 |",
        "## 2. 주요 이슈", "기대가 나타남. 우려도 확인됨. [S01]", "온라인 반응은 엇갈림.",
        "| 과제 | 프레임 |", "| --- | --- |", "| 고속도로 | 긍정·기대 |",
        "## 6. 출처", "- [S01] 연합뉴스 — https://www.yna.co.kr/view/1 반응 정리",
        "- [S02] 디시 — https://gall.dcinside.com/board/view/?id=x&no=1", "- [S03] https://youtu.be/abc",
    ])
    units = report_units(text)
    body = [u for u in units if u.body]
    assert [u.text for u in body] == ["기대가 나타남.", "우려도 확인됨. [S01]", "온라인 반응은 엇갈림.", "고속도로 긍정·기대"]
    assert [u.cited for u in body] == [True, True, False, False]
    assert not any(u.text.startswith("조사 방법") for u in body)  # before the numbered chapters
    r = score_report(CARD, text)
    assert r["opinion_sentences"] == 4 and r["uncited_opinion"] == 2 and r["uncited_opinion_rate"] == 0.5
    assert r["sources"]["by_channel"] == {"NEWS": 1, "COMMUNITY": 1, "YOUTUBE": 1} and r["sources"]["non_news"] == 2
    assert r["structure"]["Ⅵ 출처"] and not r["structure"]["Ⅳ 감성"]


def test_channel_of_known_hosts() -> None:
    assert channel_of("https://blog.naver.com/a/1") == "BLOG"
    assert channel_of("https://cafe.naver.com/b/2") == "CAFE"
    assert channel_of("https://www.fmkorea.com/123") == "COMMUNITY"
    assert channel_of("https://x.com/a/status/1") == "X"
    assert channel_of("https://www.molit.go.kr/x") == "OFFICIAL"
    assert channel_of("https://www.cctoday.co.kr/news/1") == "NEWS"


def test_score_material_reactions_channels_and_extras() -> None:
    data = {
        "facts": [Unit("총사업비 4조 2,628억 원", "보령 · key_fact · PENDING", "fact"), Unit("새 사실", "x", "fact")],
        "topics": [Unit("보령선 미반영 — 비판", "보령 · 논점", "topic")],
        "reactions": [
            {"issue": "보령", "channel": "COMMUNITY", "url": "https://gall.dcinside.com/1", "quote": "40분컷", "title": "",
             "author": "public", "public": True, "status": "PENDING"},
            {"issue": "보령", "channel": "BLOG", "url": None, "quote": "환영", "title": "", "author": "politician",
             "public": False, "status": "PENDING"},
        ],
        "out_of_period": [],
        "metrics": {"total_posts": 30, "channels": [{"channel": "NEWS", "status": "COLLECTED", "posts": 20},
                                                    {"channel": "COMMUNITY", "status": "COLLECTED", "posts": 10},
                                                    {"channel": "X", "status": "NOT_ATTEMPTED", "posts": 0}]},
    }
    r = score_material(CARD, data)
    assert r["reactions"] == {"with_source": 1, "public": 1, "by_author": {"public": 1}, "channels": ["COMMUNITY"]}
    assert r["channels_covered"] == ["COMMUNITY", "NEWS"] and r["channel_status"]["X"]["status"] == "NOT_ATTEMPTED"
    assert r["discussion_recall"]["found"] == 1 and r["extras"] == ["새 사실"]
    md = scorecard_md(CARD, {"AIPORG": r, "GPT": score_report(CARD, "## 1. 요약\n보령선 제외. [S01]")})
    assert "| 핵심 사실 재현율 | 1/2 (50%) | 0/2 (0%) |" in md and "| D01 | 보령선 미반영 | ✓ | ✓ |" in md


def test_card_file_loads_and_rejects_duplicate_ids(tmp_path: Path) -> None:
    card = load_card(Path(__file__).resolve().parents[2] / "docs/eval/2026-11-12_soc.yaml")
    assert len(card["facts"]) >= 20 and all(f.get("all") or f.get("any") for f in card["facts"])
    bad = tmp_path / "bad.yaml"
    bad.write_text("name: x\nfacts:\n  - {id: F1, text: a, all: [a]}\n  - {id: F1, text: b, all: [b]}\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_card(bad)
