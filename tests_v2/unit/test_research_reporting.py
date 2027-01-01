"""Report generation (spec §16): numbers and sources checked (T19), document text escaped (T20)."""

import asyncio
import json

from app.research.metrics import sentiment_summary
from app.research.reporting import (
    ChannelActions,
    IssueContext,
    KeywordLabels,
    PolicyTasks,
    SectionDraft,
    SentimentCauses,
    Source,
    ThemeAssignments,
    ThemeProposals,
    build_report,
    numbers_in,
    render_html,
    render_markdown,
    verify_text,
)


def test_numbers_and_citations_must_come_from_the_input() -> None:
    allowed = numbers_in('{"posts": 67, "share": 57.8, "date": "2026-10-05", "text": "13만9922그루"}')
    assert verify_text("뉴스 67건(57.8%)이 10월 5일에 집중됨 [S1]", allowed, ["S1"]) == []
    assert verify_text("피해목 13만9922그루로 나타남", allowed, []) == []
    problems = verify_text("뉴스가 70건으로 58%를 차지함 [S9]", allowed, ["S1"])
    assert problems == ["입력에 없는 숫자: 58, 70", "없는 출처 id: S9"]


def test_style_and_repeated_citations() -> None:
    from app.research.reporting import collapse_citations

    assert verify_text("피해가 확산됐다. 작년보다 많음 [S1]", set(), ["S1"]) == ["문체: '~다/~요'로 끝난 문장 1개 ('~함/~임/~나타남'으로)"]
    assert collapse_citations("가 나타남 [S3]. 나 나타남 [S3]. 다 [S1]\n\n라 [S3]") == "가 나타남 [S3]. 나 나타남. 다 [S1]\n\n라 [S3]"


def test_fact_ids_used_as_citations_become_their_sources() -> None:
    from app.research.reporting import resolve_aliases

    text = resolve_aliases("협약을 체결함[Fact1]. 예찰 실시 [F2]", {"F1": ["S2", "S3"], "F2": ["S1"]})
    assert text == "협약을 체결함[S2] [S3]. 예찰 실시 [S1]"
    assert verify_text("근거 [Fact9]", set(), ["S1"])[0] == "출처가 아닌 표기: [Fact9]"


def _metrics(provisional=False):
    public = [{"sentiment": "negative"}] * 7 + [{"sentiment": "neutral"}] * 3
    return {"provisional": provisional, "period": ["2026-10-01", "2026-10-31"], "total_posts": 3, "total_comments": 2,
            "channels": [{"channel": "NEWS", "status": "COMPLETE", "posts": 2, "comments": 0, "held_undated": 0, "share": 66.7},
                         {"channel": "YOUTUBE", "status": "IMPORTED", "posts": 1, "comments": 2, "held_undated": 0, "share": 33.3},
                         {"channel": "COMMUNITY", "status": "ACCESS_BLOCKED", "posts": 0, "comments": 0, "held_undated": 0,
                          "share": 0.0}],
            "weekly": [{"week": "1~7일", "posts": 2}, {"week": "8~14일", "posts": 1}],
            "keywords": [{"rank": 1, "keyword": "방제", "doc_count": 3}, {"rank": 2, "keyword": "문제", "doc_count": 2},
                         {"rank": 3, "keyword": "태안", "doc_count": 1}],
            "topics": [{"topic": "방제 실효성", "documents": 2, "stars": 5}],
            "sentiment": {"public": sentiment_summary(public), "stakeholder": sentiment_summary([{"sentiment": "neutral"}]),
                          "unknown_author": sentiment_summary([]), "reactions": 11, "unlabeled": 0, "by_author": {}},
            "limits": ["COMMUNITY: ACCESS_BLOCKED (0건이 아니라 미수집)"]}


def _context(provisional=False):
    public = [{"id": f"R{i}", "quote": f"산이 다 갈색으로 변했어요 {i}", "channel": "YOUTUBE", "status": "PENDING",
               "label": {"author_type": "public", "public": True, "sentiment": "negative", "target": "소나무 피해",
                         "type": "experience"}, "source_ids": ["S2"]} for i in range(1, 11)]
    official = {"id": "R11", "quote": "<script>alert(1)</script> 방제에 총력", "channel": "NEWS", "status": "PENDING",
                "label": {"author_type": "official", "public": False, "sentiment": "neutral", "target": "방제"},
                "source_ids": ["S1"]}
    return IssueContext(
        run_id="run1", issue={"issue": "소나무재선충병", "region": "충청남도"}, metrics=_metrics(provisional),
        summary="충남 서해안 재선충 피해 확산",
        facts=[{"id": "F1", "type": "timeline", "date": "2026-10-05", "text": "산업화 방제 협약", "period": "IN_PERIOD",
                "source_ids": ["S1"], "status": "APPROVED"},
               {"id": "F2", "type": "timeline", "date": "2025-09-29", "text": "수종 전환 결정", "period": "BACKGROUND",
                "source_ids": ["S1"], "status": "APPROVED"}],
        topics=[{"id": "T1", "topic": "방제 실효성", "summary": "s", "documents": 2, "stars": 5, "source_ids": ["S1"]}],
        reactions=[*public, official],
        sources={"S1": Source("S1", "협약 체결", "https://news.example.com/1", "news.example.com", "10.05", "NEWS"),
                 "S2": Source("S2", "재선충 영상", "https://youtube.com/watch?v=1", "youtube.com", "10.07", "YOUTUBE")})


class FakeLLM:
    def __init__(self, bad_sections=0, fail_on=None):
        self.bad_sections, self.fail_on = bad_sections, fail_on
        self.calls = []

    async def chat(self, system, user, schema, **kw):
        assert kw.get("num_predict")  # every report answer has a length cap
        data = json.loads(user)
        if self.fail_on == schema.__name__:
            self.fail_on = None
            raise TimeoutError("read timed out")
        self.calls.append(schema.__name__)
        if schema is ThemeProposals:
            return ThemeProposals(themes=[{"id": "H1", "name": "피해 체감", "description": "산이 변한 모습을 말함"}])
        if schema is ThemeAssignments:
            return ThemeAssignments(assignments=[{"reaction_id": r["id"], "theme_id": "H1"} for r in data["reactions"]])
        if schema is KeywordLabels:
            return KeywordLabels(keywords=[{"keyword": k, "category": "환경/산림", "generic": k == "문제"}
                                           for k in data["keywords"]])
        if schema is SectionDraft:
            if self.bad_sections:
                self.bad_sections -= 1
                return SectionDraft(text="피해목 4321그루로 나타남 [S99]", claim_source_ids=["S99"])
            return SectionDraft(text="재선충 피해 체감이 확산됨 [S1].\n\n대응 요구가 나타남.", claim_source_ids=["S1"])
        if schema is SentimentCauses:
            return SentimentCauses(positive=[], negative=[{"title": "피해 확산 체감", "detail": "갈색 산 목격담이 이어짐",
                                                           "reaction_ids": ["R1", "R2"]}])
        if schema is PolicyTasks:
            return PolicyTasks(tasks=[{"task": "방제 실효성 확보", "content": "산업화 방제 정착", "status": "협약 체결",
                                       "fact_ids": ["run1:F1"], "topic_ids": ["run1:T1"]},
                                      {"task": "근거 없는 과제", "content": "c", "status": "완료", "fact_ids": ["x"],
                                       "topic_ids": []}])
        if schema is ChannelActions:
            return ChannelActions(actions=[{"channel": "YOUTUBE", "observed_need": "피해 현장 설명", "proposed_action": "현장 FAQ",
                                            "content_format": "영상", "finding_ids": ["run1:R1"], "limitations": "댓글 표본"}])
        raise AssertionError(schema)


def test_report_tables_come_from_metrics_and_findings() -> None:
    llm = FakeLLM()
    report = asyncio.run(build_report(llm, [_context()], title="2026년 10월 온라인 여론"))
    md = render_markdown(report)
    assert report.status == "FINAL" and not report.problems
    assert "| 뉴스·언론 | 수집 완료 | 2 | 66.7% | 0 | 0 |" in md
    assert "| 커뮤니티 | 접근 불가 | 0 | 0.0% | 0 | 0 |" in md  # not collected ≠ nothing said
    assert "[맥락] 수종 전환 결정" in md  # background fact marked
    assert "| 피해 체감 | 10 | 부정 10 |" in md  # theme counts are counted by code
    assert "| 시민 | 10 | 0.0% | 30.0% | 70.0% | 0.0% |" in md
    assert "문제" not in [line.split(" | ")[1] for line in md.splitlines() if line.startswith("| 2 | ")]
    assert "| 근거 없는 과제 | c | 확인 필요 |" in md  # a status with no linked fact is not reported
    assert "| 방제 실효성 확보 | 산업화 방제 정착 | 2026-10-05 산업화 방제 협약 | ★★★★★ |" in md  # quoted from the fact
    assert "이해관계자 입장 (여론 집계 제외)" in md
    assert "[S1] news.example.com 10.05 — 협약 체결" in md
    assert "**피해 체감** – 산이 변한 모습을 말함 (부정 반응 10건" in md  # causes come from counted themes


def test_unverifiable_numbers_or_sources_keep_the_report_a_draft() -> None:
    report = asyncio.run(build_report(FakeLLM(bad_sections=2), [_context()], title="t"))
    assert report.status == "DRAFT"
    assert report.problems and "4321" in report.problems[0] and "S99" in report.problems[0]
    assert "확정 전 수정 필요" in render_markdown(report)

    once = asyncio.run(build_report(FakeLLM(bad_sections=1), [_context()], title="t"))
    assert once.status == "FINAL" and not once.problems  # fixed on the re-ask


def test_provisional_metrics_make_a_draft_and_html_escapes_documents() -> None:
    report = asyncio.run(build_report(FakeLLM(), [_context(provisional=True)], title="<b>t</b>"))
    assert report.status == "DRAFT"
    page = render_html(report)
    assert "<script>" not in page and "&lt;script&gt;" in page
    assert "<title>&lt;b&gt;t&lt;/b&gt;</title>" in page


class DictCache:
    def __init__(self):
        self.data = {}

    def cache_get(self, key):
        return self.data.get(key)

    def cache_put(self, key, *, output, **kw):
        self.data[key] = output


def test_a_timeout_marks_one_part_and_a_rerun_reuses_cached_answers() -> None:
    cache = DictCache()
    first = FakeLLM(fail_on="SectionDraft")
    report = asyncio.run(build_report(first, [_context()], title="t", cache=cache))
    assert report.status == "DRAFT" and report.problems == ["핵심 요약: 생성 실패 (TimeoutError)"]
    assert "정책 과제" in render_markdown(report)  # the rest of the report is still written

    again = FakeLLM()
    rerun = asyncio.run(build_report(again, [_context()], title="t", cache=cache))
    assert rerun.status == "FINAL"
    # only the part that failed is asked again (twice: the fake summary is short, so it is re-asked once)
    assert again.calls == ["SectionDraft", "SectionDraft"]


def test_a_cut_off_answer_is_asked_again_shorter_with_more_room() -> None:
    from app.research.reporting import SECTION_TOKENS

    class CutOff(FakeLLM):
        def __init__(self):
            super().__init__()
            self.asks = []

        async def chat(self, system, user, schema, **kw):
            self.asks.append((schema.__name__, kw["num_predict"], "더 짧게" in system))
            if schema is SectionDraft and len([a for a in self.asks if a[0] == "SectionDraft"]) == 1:
                raise ValueError("Qwen response did not match SectionDraft: Invalid JSON: EOF while parsing a string")
            return await super().chat(system, user, schema, **kw)

    llm = CutOff()
    report = asyncio.run(build_report(llm, [_context()], title="t"))
    sections = [a for a in llm.asks if a[0] == "SectionDraft"]
    assert sections[0] == ("SectionDraft", SECTION_TOKENS, False)
    assert sections[1] == ("SectionDraft", SECTION_TOKENS * 2, True)  # shorter, with twice the room
    assert not any("생성 실패" in p for p in report.problems)
    from app.research.reporting import STYLE

    assert "900자" in STYLE  # narratives are told how long they may be


def test_prompt_echo_is_caught_and_asked_again_and_filler_dropped() -> None:
    from app.research.reporting import STYLE, drop_filler, prompt_echo

    assert prompt_echo("문체: 공공기관 보고서체로 '~함'으로 끝맺는다. 보령 고속도로가 반영됨 [S1].", STYLE)
    assert prompt_echo("보령~대전 고속도로가 제3차 계획에 반영됨 [S1]. 이동시간 단축 기대가 나타남.", STYLE) == []
    assert drop_filler("반영됨 [S1].\n\n이상임.\n\n 이상입니다 ") == "반영됨 [S1]."

    class Echo(FakeLLM):
        def __init__(self):
            super().__init__()
            self.systems, self.penalties = [], []

        async def chat(self, system, user, schema, **kw):
            self.penalties.append(kw.get("repeat_penalty"))
            if schema is SectionDraft:
                self.systems.append(system)
                if len(self.systems) == 1:  # first answer copies the style rules into the text
                    return SectionDraft(text="근거: 입력으로 받은 자료만 사용한다. 피해 체감이 확산됨 [S1].",
                                        claim_source_ids=["S1"])
            return await super().chat(system, user, schema, **kw)

    llm = Echo()
    report = asyncio.run(build_report(llm, [_context()], title="t"))
    assert "지시 사항은 본문에 옮겨 쓰지 않고" in llm.systems[1]  # the re-ask names the problem
    assert all(p == 1.15 for p in llm.penalties)  # report prose is asked with a repeat penalty
    assert "입력으로 받은 자료만" not in render_markdown(report)
    assert not any("지시문" in p for p in report.problems)


def test_echoed_fact_summary_is_dropped_and_paraphrased_echo_counted() -> None:
    from app.research.reporting import prompt_overlap, usable_summary
    from app.search.synthesizer import SYNTH_PROMPT

    echo = "서산공항 관련 이슈의 사실관계를 문서 발췌만으로 정리함. 규칙에 따라 문서에 명시된 내용만을 사용함."
    meta = "중부권 동서횡단철도 관련 문서를 기반으로 이슈 보고서를 작성함."
    good = "보령~대전 고속도로가 제3차 고속도로 건설계획에 반영되어 이동시간 단축이 전망됨."
    assert usable_summary(echo) is None and usable_summary(meta) is None and usable_summary("이슈: SOC 확충") is None
    assert usable_summary(good) == good and usable_summary(None) is None
    assert usable_summary("규칙에 따라 정리함. " + good) == good
    assert prompt_overlap(SYNTH_PROMPT[:200], SYNTH_PROMPT) > 50 and prompt_overlap(good, SYNTH_PROMPT) == 0


def test_echoed_sentence_is_cut_and_looping_paragraphs_dropped() -> None:
    from app.research.reporting import drop_repeats, strip_echo

    system = "채널별 언급량 분포를 두 문단(각 3문장 이내)으로 서술한다."
    text = "유튜브 비중이 가장 큼. 채널별 언급량 분포를 두 문단으로 서술한다. 커뮤니티는 65건임."
    assert strip_echo(text, system) == "유튜브 비중이 가장 큼. 커뮤니티는 65건임."
    loop = ("GTX-C 연장 기대와 철도 수요 부족 비판이 여론에서 두드러졌으며, 충청내륙철도 비판 역시 이슈로 대두되었음.\n\n"
            "[SOC 확충] GTX-C 연장 기대와 철도 수요 부족 비판, 충청내륙철도 비판이 여론 흐름에서 주목받고 있음.\n\n"
            "보령~대전 고속도로는 총연장 71.8km임.")
    assert drop_repeats(loop).count("\n\n") == 1 and "71.8km" in drop_repeats(loop)


def test_reworded_instruction_line_is_cut() -> None:
    from app.research.reporting import prompt_overlap, strip_echo

    instruction = "시민 반응 주제와 감성 분포를 한 문단(4문장 이내)으로 쓴다. 표본 수와 한계를 밝힌다."
    line = "시민 반응 주제와 감정 분포를 한 문단(4문장 이내)으로 쓴다."
    assert prompt_overlap(line, instruction) >= 3
    assert strip_echo(line + " 부정 반응이 47.7%임.", instruction) == "부정 반응이 47.7%임."


def test_reaction_fallback_uses_only_input_numbers() -> None:
    from app.research.reporting import numbers_in, reaction_fallback

    part = {"public_reaction_themes": [{"name": "GTX-C 연장 기대", "count": 66}, {"name": "철도 수요 부족 비판", "count": 44}],
            "public_sentiment": {"n": 352, "counts": {}, "ratios": {"negative": 47.7, "neutral": 33.0, "positive": 19.3, "mixed": 0.0},
                                 "judgement": "표본 기준 비율 (대표성 없음)"}}
    text = reaction_fallback(part)
    assert text.startswith("시민 반응 352건 기준 부정 47.7%, 중립 33.0%, 긍정 19.3%")
    assert "GTX-C 연장 기대(66건)" in text and numbers_in(text) <= numbers_in(str(part))
    assert reaction_fallback({"public_sentiment": {"n": 0}}) is None


def test_loosely_reworded_style_rules_are_cut() -> None:
    from app.research.reporting import STYLE, strip_echo

    text = ("공공기관 보고서체로 작성해 주세요. 숫자는 그대로 쓴다(반올림 금지). 출처: 사실은 [S3]처럼 붙임. "
            "길이는 900자를 넘기지 않음. 부정 반응이 47.7%로 가장 많음.")
    assert strip_echo(text, STYLE + "시민 반응을 쓴다.") == "부정 반응이 47.7%로 가장 많음."


def test_background_tag_dropped_when_input_has_no_background_fact() -> None:
    from app.research.reporting import Report, ReportWriter

    class Tag(FakeLLM):
        async def chat(self, system, user, schema, **kw):
            return SectionDraft(text="[맥락] 보령~대전 고속도로가 계획에 반영됨 [S1].", claim_source_ids=["S1"])

    writer, report = ReportWriter(Tag()), Report("t")
    plain = asyncio.run(writer._section(report, "요약", "요약을 쓴다.", {"facts": [{"period": "IN_PERIOD"}]}, ["S1"]))
    kept = asyncio.run(writer._section(report, "현황", "현황을 쓴다.", {"facts": [{"period": "BACKGROUND"}]}, ["S1"]))
    assert not plain.startswith("[맥락]") and kept.startswith("[맥락]")


def test_work_notes_dropped_and_short_summary_reasked() -> None:
    from app.research.reporting import Report, ReportWriter, drop_work_notes

    text = ("정부가 12개 기관 배치를 발표함 [S3]. 다만 F3과 F5는 중복되므로 합쳐서 서술함. "
            "표본이 작아 대표성 없음 [S3]. (출처: 입력 자료)\n\nGTX-F 노선도 반영됨.")
    assert drop_work_notes(text) == "정부가 12개 기관 배치를 발표함 [S3]. 표본이 작아 대표성 없음 [S3].\n\nGTX-F 노선도 반영됨."

    class Short(FakeLLM):
        def __init__(self):
            super().__init__()
            self.asked = 0

        async def chat(self, system, user, schema, **kw):
            self.asked += 1
            text = "충남 공공기관 이전 관련 보고서" if self.asked == 1 else "정부는 충남에 공공기관 12곳을 배치하는 제2차 지방이전 계획을 발표함 [S1]. " * 3
            return SectionDraft(text=text, claim_source_ids=["S1"])

    llm, report = Short(), Report("t")
    out = asyncio.run(ReportWriter(llm)._section(report, "핵심 요약", "요약을 쓴다.", {"기관 수": 12, "차수": 2}, ["S1"], min_chars=80))
    assert llm.asked == 2 and out.startswith("정부는") and not report.problems


def test_channel_fallback_uses_only_table_numbers() -> None:
    from app.research.reporting import channel_fallback, numbers_in

    part = {"채널": [{"채널": "유튜브", "게시물": 99, "비중(%)": 12.4, "댓글": 1098},
                    {"채널": "뉴스·언론", "게시물": 484, "비중(%)": 60.8, "댓글": 0},
                    {"채널": "웹", "게시물": 0, "비중(%)": 0.0, "댓글": 0}]}
    text = channel_fallback(part)
    assert text.startswith("뉴스·언론이 484건(60.8%)으로 가장 많음. 이어서 유튜브 99건 순임.")
    assert "유튜브 1098건" in text and numbers_in(text) <= numbers_in(str(part))
    assert channel_fallback({"채널": []}) is None


def test_summary_fallback_from_key_facts_and_themes() -> None:
    from app.research.reporting import numbers_in, summary_fallback

    payload = {"issues": [{"issue": "SOC 확충", "public_themes": ["GTX-C 연장 기대", "철도 수요 부족 비판"],
                           "key_facts": [{"date": "2026-12-16", "text": "보령~대전 고속도로가 제3차 고속도로 건설계획에 반영됨",
                                          "source_ids": ["S5"]},
                                         {"date": "2026-12-04", "text": "충청내륙철도가 제5차 국가철도망 구축계획안에 반영",
                                          "source_ids": ["S3", "S4", "S9"]}]}]}
    text = summary_fallback(payload)
    assert text.startswith("보령~대전 고속도로가 제3차 고속도로 건설계획에 반영됨. [S5]")
    assert "반영됨. [S3][S4]" in text and "'GTX-C 연장 기대'·'철도 수요 부족 비판'" in text
    assert numbers_in(text) <= numbers_in(str(payload)) and summary_fallback({"issues": []}) is None
