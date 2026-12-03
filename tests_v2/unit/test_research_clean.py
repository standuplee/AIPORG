"""P0-C cleaning (spec §7, T07) and coverage-based follow-up planning (spec §8)."""

from datetime import date, datetime, timezone

from app.research.clean import Cleaner, Decision, Reason, ad_signals
from app.research.explore import ChannelCoverage, ExploreConfig, measure, plan_next, supplement_channels
from app.schemas.research import IssueInput
from app.search.schemas import SearchChannel, SearchProvider, SearchResult

ISSUE = IssueInput(region="충청남도", start_date=date(2026, 10, 1), end_date=date(2026, 10, 31),
                   issue="공공기관 2차 이전 내포신도시")
IN = datetime(2026, 10, 12, tzinfo=timezone.utc)
OLD = datetime(2026, 3, 1, tzinfo=timezone.utc)


def _post(title: str, snippet: str = "", *, at=IN, n: int = 1) -> SearchResult:
    return SearchResult(provider=SearchProvider.DAUM, channel=SearchChannel.BLOG, query="q", sort="accuracy",
                        title=title, snippet=snippet, url=f"https://blog.example.com/{n}", published_at=at, rank=1)


def _cleaner() -> Cleaner:
    return Cleaner(ISSUE, ["내포", "공공기관"])


def test_t07_housing_ad_is_spam_but_a_real_housing_question_stays() -> None:
    cleaner = _cleaner()
    ad = cleaner.judge("d1", _post("내포신도시 아파트 분양 모델하우스 오픈", "상담 문의 010-1234-5678 분양가 3억원대"))
    real = cleaner.judge("d2", _post("내포신도시 공공기관 이전되면 집값 오를까요?", "이사 고민 중인데 의견 궁금합니다", n=2))
    assert (ad.decision, ad.reason) == (Decision.EXCLUDED, Reason.SPAM)
    assert {"sales", "contact", "price"} <= set(ad.signals)
    assert (real.decision, real.reason) == (Decision.ACCEPTED, Reason.OK)


def test_one_ad_word_alone_does_not_exclude() -> None:
    judged = _cleaner().judge("d1", _post("내포 공공기관 이전 소식과 매물 시장 분위기", "도 발표 이후 동네 분위기 정리"))
    assert judged.decision is Decision.ACCEPTED and judged.signals == ["sales"]


def test_ad_signals_with_policy_content_go_to_review() -> None:
    judged = _cleaner().judge("d1", _post("충남도 공공기관 이전 발표 후 내포 분양 상담", "문의 010-2222-3333"))
    assert (judged.decision, judged.reason) == (Decision.REVIEW, Reason.REVIEW_REQUIRED)


def test_repeated_copies_count_as_an_ad_signal() -> None:
    cleaner = _cleaner()
    posts = [_post("내포 원룸 입주 모집 안내 최신", "내포 역 근처 깔끔한 방", n=i) for i in range(3)]
    cleaner.observe(posts)
    judged = cleaner.judge("d0", posts[0])
    assert "repeated" in judged.signals and judged.reason is Reason.SPAM


def test_period_text_duplicate_and_relevance_rules() -> None:
    cleaner = _cleaner()
    assert cleaner.judge("a", _post("내포 공공기관 이전 이야기 정리합니다", at=OLD)).reason is Reason.OUT_OF_PERIOD
    assert cleaner.judge("b", _post("내포 짧은글")).reason is Reason.INSUFFICIENT_TEXT
    assert cleaner.judge("c", _post("주말 캠핑 다녀온 후기 사진 많음", "바다 보고 왔어요")).reason is Reason.IRRELEVANT
    first = cleaner.judge("d", _post("내포 공공기관 이전 주민 집회 다녀왔어요", n=4))
    copy = cleaner.judge("e", _post("내포 공공기관 이전 주민 집회 다녀왔어요!", n=5))
    assert first.decision is Decision.ACCEPTED
    assert (copy.reason, copy.duplicate_of) == (Reason.DUPLICATE, "d")
    held = cleaner.judge("f", _post("내포 공공기관 2차 이전 일정이 궁금합니다", at=None, n=6))
    assert (held.decision, held.reason) == (Decision.HELD, Reason.DATE_UNKNOWN)


def test_ad_patterns_do_not_fire_on_ordinary_policy_text() -> None:
    assert ad_signals("충남도가 정부에 공공기관 50곳 이전을 건의했다") == []


# ---------------------------------------------------------------- explore
def _docs(rows):
    return [{"document_id": f"d{i}", "channel": ch, "round": r, "decision": dec, "reason": reason}
            for i, (ch, r, dec, reason) in enumerate(rows)]


def test_measure_counts_new_valid_and_rates_per_channel() -> None:
    docs = _docs([("BLOG", 0, "ACCEPTED", "OK"), ("BLOG", 1, "ACCEPTED", "OK"), ("BLOG", 1, "EXCLUDED", "OUT_OF_PERIOD"),
                  ("BLOG", 1, "EXCLUDED", "SPAM"), ("CAFE", 1, "HELD", "DATE_UNKNOWN")])
    cov = measure(1, docs, {"BLOG": {"reviewed": 8, "problems": {}}, "CAFE": {"reviewed": 2, "problems": {"RATE_LIMITED": 1}}},
                  ["BLOG", "CAFE", "COMMUNITY"])
    blog = cov["BLOG"]
    assert (blog.reviewed, blog.new_valid, blog.accepted) == (8, 1, 2)
    assert round(blog.period_fit, 2) == 0.67 and round(blog.spam_share, 2) == 0.33
    assert cov["CAFE"].held == 1 and cov["CAFE"].problems == {"RATE_LIMITED": 1}
    assert cov["COMMUNITY"].reviewed == 0


def test_plan_next_rounds_and_stop_conditions() -> None:
    cfg = ExploreConfig(max_rounds=3, target_valid_posts=2, min_new_yield=0.15)
    short = {"BLOG": ChannelCoverage("BLOG", reviewed=10, new_valid=1, accepted=1)}
    assert plan_next(cfg, 0, short).actions == ["deeper_pages", "period_words"]
    assert plan_next(cfg, 1, {"BLOG": ChannelCoverage("BLOG", reviewed=10, new_valid=2, accepted=1)}).actions == [
        "policy_life_terms"]
    assert plan_next(cfg, 1, {"BLOG": ChannelCoverage("BLOG", reviewed=20, new_valid=1, accepted=1)}).stop_reason == "low_yield"
    assert plan_next(cfg, 2, short).stop_reason == "max_rounds"
    done = {"BLOG": ChannelCoverage("BLOG", reviewed=5, new_valid=2, accepted=2)}
    assert plan_next(cfg, 0, done).stop_reason == "target_reached"


def test_supplement_requests_name_blocked_and_short_channels_only() -> None:
    cfg = ExploreConfig(target_valid_posts=3)
    cov = {"BLOG": ChannelCoverage("BLOG", accepted=5), "CAFE": ChannelCoverage("CAFE", accepted=1),
           "COMMUNITY": ChannelCoverage("COMMUNITY", accepted=4, problems={"ACCESS_REQUIRED": 2})}
    out = supplement_channels(cfg, cov)
    assert set(out) == {"CAFE", "COMMUNITY"}
    assert "미달" in out["CAFE"] and "ACCESS_REQUIRED" in out["COMMUNITY"]


def test_explore_config_round_trips_through_the_run_config() -> None:
    cfg = ExploreConfig.from_dict({"max_rounds": 2, "deep_pages": [2]})
    assert ExploreConfig.from_dict(cfg.to_dict()) == cfg and cfg.deep_pages == (2,)
