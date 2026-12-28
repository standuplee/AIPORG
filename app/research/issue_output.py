"""One issue's report section (보고서 Ⅱ 2.x), built from reviewed findings only (P1-A/P1-B, step 7).

Shape of the 8월·9월 보고서 section, e.g. "2.1 이슈 ① AI 농기계·빠르미향 – AI 기반 농업혁신 현장 실증":

* 제목 + 부제 (Qwen, one line)
* 문단 1 개요 · 문단 2 핵심 성과·추진 현황 — from APPROVED facts, sources cited, numbers checked against them
* 핵심 도정 과제 및 추진 현황 표 — rows proposed by Qwen (과제, 주요 내용 2줄) and filled by code:
  추진 현황 = the month's approved facts linked to the task, with their dates;
  온라인 반응 = ★ (interest of the linked topics) + a label counted from the approved public reactions Qwen
  assigned to the task (fewer than 3 → 판단 어려움; never written by the model)
* 자료 줄 — press name (date, …) of the approved facts' sources
* 문단 3 여론과 과제 — from approved public reaction themes and the tasks

Versions are kept in research_issue_outputs: every edit is a new version; CONFIRMED marks the one the
monthly report uses. A later review change makes the output stale (input hash differs).
"""

from __future__ import annotations

import hashlib

import json
import re
from collections import Counter, defaultdict
from datetime import date
from typing import Any, Optional
from urllib.parse import urlsplit

from pydantic import Field
from sqlalchemy import Engine, func, select

from app.orchestration.cache import cache_key, canonical_json
from app.orchestration.models import research_issue_outputs
from app.orchestration.repository import Clock, _system_clock_ms
from app.research.reporting import STYLE, Report, ReportWriter, SectionDraft, numbers_in, verify_text
from app.schemas.common import SchemaBase

OUTPUT_VERSION = "issue-output-v1"
MIN_TASK_REACTIONS = 3
ASSIGN_BATCH = 40

PRESS = {
    "yna.co.kr": "연합뉴스", "yonhapnews.co.kr": "연합뉴스", "newsis.com": "뉴시스", "news1.kr": "뉴스1",
    "kbs.co.kr": "KBS", "ytn.co.kr": "YTN", "imbc.com": "MBC", "sbs.co.kr": "SBS", "tjb.co.kr": "TJB",
    "chosun.com": "조선일보", "joongang.co.kr": "중앙일보", "donga.com": "동아일보", "hani.co.kr": "한겨레",
    "khan.co.kr": "경향신문", "hankookilbo.com": "한국일보", "seoul.co.kr": "서울신문", "segye.com": "세계일보",
    "ajunews.com": "아주경제", "fnnews.com": "파이낸셜뉴스", "mk.co.kr": "매일경제", "hankyung.com": "한국경제",
    "edaily.co.kr": "이데일리", "newspim.com": "뉴스핌", "kukinews.com": "쿠키뉴스", "nocutnews.co.kr": "노컷뉴스",
    "cctoday.co.kr": "충청투데이", "joongdo.co.kr": "중도일보", "daejonilbo.com": "대전일보", "ggilbo.com": "금강일보",
    "goodmorningcc.com": "굿모닝충청", "dailycc.net": "충청일보", "naeponews.co.kr": "충남내포뉴스",
    "newscj.com": "천지일보", "greened.kr": "녹색경제신문", "nongmin.com": "농민신문", "atnnews.co.kr": "에이티엔뉴스",
    "inews24.com": "아이뉴스24", "news.tf.co.kr": "더팩트", "tf.co.kr": "더팩트", "mtn.co.kr": "MTN",
    "chungnam.go.kr": "충청남도", "forest.go.kr": "산림청", "korea.kr": "정책브리핑", "youtube.com": "유튜브",
}


def press_name(url: Optional[str]) -> str:
    host = urlsplit(url or "").netloc.lower().removeprefix("www.").removeprefix("m.")
    for domain, name in PRESS.items():
        if host == domain or host.endswith("." + domain):
            return name
    return host or "출처 미상"


def short_date(value: Optional[str]) -> Optional[str]:
    """'2026-08-12' → '8.12'; anything without a day stays as written."""

    found = re.fullmatch(r"\d{4}-(\d{2})-(\d{2})", value or "")
    return f"{int(found.group(1))}.{int(found.group(2))}" if found else None


def reaction_label(sentiments: list[str]) -> str:
    """Counted, never written by the model: the share of positive and negative among the task's reactions."""

    n = len(sentiments)
    if n < MIN_TASK_REACTIONS:
        return "판단 어려움"
    counts = Counter(sentiments)
    pos, neg = counts["positive"] / n, counts["negative"] / n
    if pos >= 0.7:
        return "매우 긍정"
    if neg >= 0.7:
        return "매우 부정"
    if pos - neg >= 0.3:
        return "대체로 긍정"
    if neg - pos >= 0.3:
        return "대체로 부정"
    if pos > neg:
        return "긍정-중립"
    if neg > pos:
        return "중립-부정"
    return "중립"


# ------------------------------------------------------------------ LLM contracts
class Subtitle(SchemaBase):
    subtitle: str = Field(min_length=2, max_length=40)


class TaskDraft(SchemaBase):
    id: str
    task: str
    subtitle: str
    contents: list[str]
    fact_ids: list[str]
    topic_ids: list[str]


class TaskDrafts(SchemaBase):
    tasks: list[TaskDraft]


class TaskAssignment(SchemaBase):
    reaction_id: str
    task_id: Optional[str] = None


class TaskAssignments(SchemaBase):
    assignments: list[TaskAssignment]


# ------------------------------------------------------------------ inputs
def _material(engine: Engine, run_id: str, *, include_pending: bool) -> dict[str, Any]:
    """Approved (and, for a preview, pending) facts, topics and reactions of one run, not yet numbered."""

    from app.research.review_view import IssueReview, documents

    review = IssueReview(engine, run_id)
    wanted = {"APPROVED", "PENDING"} if include_pending else {"APPROVED"}
    rows = {kind: [r for r in review.findings.current(review.issue_id, kind) if r["status"] in wanted]
            for kind in ("fact", "topic", "reaction")}
    info = documents(engine, [e["document_id"] for k in rows.values() for r in k for e in r["evidence"]])

    def sources(row) -> list[dict[str, Any]]:
        return [{**info[e["document_id"]], "press": press_name(info[e["document_id"]]["url"])}
                for e in row["evidence"] if e["document_id"] in info]

    project = review.issue["issue"]
    facts = [{"date": r["payload"].get("date"), "period": r["payload"].get("period") or "UNKNOWN",
              "text": r["payload"].get("event") or r["payload"].get("fact"), "sources": sources(r),
              "category": r["payload"].get("category") or ("action" if r["payload"]["type"] == "timeline" else "summary"),
              "actor": r["payload"].get("actor"), "outlets": r["payload"].get("outlets", 1), "project": project}
             for r in rows["fact"]]
    topics = [{"topic": r["payload"]["topic"], "summary": r["payload"]["summary"], "sources": sources(r),
               "project": project} for r in rows["topic"]]
    reactions = [{"quote": r["payload"]["quote"], "channel": r["payload"]["channel"], "project": project,
                  **(r["payload"].get("label") or {})} for r in rows["reaction"]]
    fingerprint = cache_key(rows={k: sorted((r["id"], r["version"], r["status"]) for r in v) for k, v in rows.items()})
    return {"issue": review.issue, "facts": facts, "topics": topics, "reactions": reactions, "input_hash": fingerprint}


def _assemble(material: list[dict[str, Any]], issue: dict[str, Any], metrics: dict[str, Any], *, run_id: str,
              include_pending: bool, input_hash: str) -> dict[str, Any]:
    facts = sorted((f for m in material for f in m["facts"]), key=lambda f: (f["date"] is None, f["date"] or ""))
    if len(material) > 1:  # the same fact found by two projects' runs is one fact with both sources
        unique: dict[tuple[str, Optional[str]], dict[str, Any]] = {}
        for f in facts:
            key = (re.sub(r"\s+", "", f["text"] or ""), f["date"])
            if key in unique:
                known = {s["url"] for s in unique[key]["sources"]}
                unique[key]["sources"] += [s for s in f["sources"] if s["url"] not in known]
            else:
                unique[key] = {**f, "sources": list(f["sources"])}
        facts = list(unique.values())
    facts = [{"id": f"F{n}", **f} for n, f in enumerate(facts, 1) if f["period"] != "AFTER_PERIOD"]
    merged_topics: dict[str, dict[str, Any]] = {}
    for t in (t for m in material for t in m["topics"]):  # the same topic in two projects is one topic
        row = merged_topics.setdefault(t["topic"], {"topic": t["topic"], "summary": t["summary"], "urls": set()})
        row["urls"] |= {s["url"] for s in t["sources"]}
    topics = [{"id": f"T{n}", "topic": t["topic"], "summary": t["summary"], "documents": len(t["urls"])}
              for n, t in enumerate(merged_topics.values(), 1)]
    top = max((t["documents"] for t in topics), default=0)
    for t in topics:
        t["stars"] = max(1, min(5, -(-5 * t["documents"] // top))) if top and t["documents"] else None
    seen, reactions = set(), []
    for r in (r for m in material for r in m["reactions"]):
        key = (r["quote"], r["channel"])
        if len(material) > 1 and key in seen:
            continue
        seen.add(key)
        reactions.append(r)
    reactions = [{"id": f"R{n}", **r} for n, r in enumerate(reactions, 1)]
    public = [r for r in reactions if r.get("author_type") == "public"]
    stakeholders = [r for r in reactions if r.get("author_type") not in (None, "public", "unknown")]
    return {"run_id": run_id, "issue": issue, "facts": facts, "topics": topics, "public": public,
            "stakeholders": stakeholders, "metrics": metrics, "input_hash": input_hash,
            "include_pending": include_pending}


def gather(engine: Engine, run_id: str, *, include_pending: bool = False) -> dict[str, Any]:
    """Approved facts, topics and reactions of one issue run (pending too for a preview)."""

    from app.research.metrics import MetricsService

    material = _material(engine, run_id, include_pending=include_pending)
    metrics = MetricsService(engine).compute(run_id, provisional=include_pending, store=False)
    return _assemble([material], material["issue"], metrics, run_id=run_id, include_pending=include_pending,
                     input_hash=material["input_hash"])


def group_key(name: str) -> str:
    """Storage key of a group's issue output (research_issue_outputs.run_id, 32 characters)."""

    return "g" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:31]


def gather_group(engine: Engine, run_ids: list[str], name: str, *, include_pending: bool = False) -> dict[str, Any]:
    """Several issue runs reported as one issue (e.g. SOC 확충 = one run per project).

    Facts keep the project they came from (``project``) and are numbered together by date; topics of the
    same name are one topic over the union of their documents; a quote found by two runs is one reaction;
    metrics count a shared document once (``MetricsService.compute_runs``)."""

    from app.research.metrics import MetricsService

    if len(set(run_ids)) < 2:
        raise ValueError("a group needs at least two different runs")
    material = [_material(engine, r, include_pending=include_pending) for r in dict.fromkeys(run_ids)]
    members = [m["issue"]["issue"] for m in material]
    issue = {**material[0]["issue"], "issue": name, "members": members}
    metrics = MetricsService(engine).compute_runs(list(dict.fromkeys(run_ids)), provisional=include_pending,
                                                  store=False, name=name)
    fingerprint = cache_key(name=name, members=[(r, m["input_hash"]) for r, m in zip(dict.fromkeys(run_ids), material)])
    return _assemble(material, issue, metrics, run_id=group_key(name), include_pending=include_pending,
                     input_hash=fingerprint)


# ------------------------------------------------------------------ build
async def build_issue_output(llm, data: dict[str, Any], *, number: int = 1, cache=None) -> dict[str, Any]:
    writer = ReportWriter(llm, cache)
    report = Report("issue")
    issue, facts, topics, public = data["issue"], data["facts"], data["topics"], data["public"]
    name = issue["issue"]
    month = date.fromisoformat(issue["start_date"]).month
    sources = {}
    for f in facts:
        f["source_ids"] = []
        for s in f["sources"]:
            key = s["url"] or s["title"]
            if key not in sources:
                sources[key] = {**s, "id": f"S{len(sources) + 1}"}
            f["source_ids"].append(sources[key]["id"])
    source_ids = [s["id"] for s in sources.values()]
    grouped = bool(issue.get("members"))  # several projects reported as one issue: say which project a fact is about
    brief = [{"id": f["id"], "date": f["date"], "period": f["period"],
              "text": (f"[{f['project']}] " if grouped and f.get("project") else "") + f["text"][:160],
              "category": f["category"], "actor": f["actor"], "source_ids": f["source_ids"][:3]} for f in facts]

    subtitle = await writer._ask(STYLE + "이슈 제목 뒤에 붙일 부제를 15자 안팎 명사구로 쓴다(예: 'AI 기반 농업혁신 현장 실증'). "
                                         "숫자를 쓰지 않는다.", {"issue": name, "facts": [f["text"][:80] for f in facts[:8]],
                                                             "topics": [t["topic"] for t in topics[:5]]}, Subtitle, tokens=200)

    tasks = await _tasks(writer, report, name, month, facts, topics, public)
    paragraphs = await _paragraphs(writer, report, data, brief, source_ids, {f["id"]: f["source_ids"] for f in facts},
                                   tasks, month)
    by_press: dict[str, list[str]] = defaultdict(list)
    for s in sources.values():
        if s.get("date") and s["date"] != "-":
            by_press[s["press"]].append(s["date"][5:].replace("-", "."))
    top_press = sorted(by_press.items(), key=lambda kv: -len(set(kv[1])))[:8]
    source_line = "자료: " + ", ".join(f"{press}({', '.join(sorted(set(days))[:4])})" for press, days in top_press) \
        + (" 등" if by_press else "출처 없음")
    return {
        "version_of": OUTPUT_VERSION, "number": number, "issue": name, "month": month,
        "title": f"이슈 {'①②③④⑤⑥⑦⑧'[number - 1] if number <= 8 else number} {name}", "subtitle": subtitle.subtitle,
        "paragraphs": paragraphs, "tasks": tasks, "source_line": source_line,
        "sources": list(sources.values()), "problems": report.problems, "notes": report.notes,
        "input_hash": data["input_hash"], "include_pending": data["include_pending"],
    }


STYLE_EXAMPLES = {
    "배경": "2026년 8월 충남 농업 분야에서는 AI 자율주행 농기계와 충남 자체 개발 벼 품종 ‘빠르미향’을 결합한 스마트농업 실증이 "
            "주요 이슈로 부각됨. 충남도는 7월 31일 당진에서 관련 행사를 열고, 자율주행 콤바인과 AI 무인 트랙터 등을 실제 농작업에 투입함.",
    "대응": "특히 7월 출범한 ‘기후살인 방지 특별전담팀(TF)’의 정책이 8월 들어 실제 현장 대책으로 구체화됨. 농협은행·농축협·하나로마트 등 "
            "684곳을 무더위쉼터로 추가 개방해 도내 쉼터를 총 6,813곳으로 확대함.",
    "현장": "현장 여론에서는 공공기관 이전 지연에 대한 답답함과 충남도의 적극적인 유치 활동을 요구하는 목소리가 확인됨. 다만 집회는 "
            "이해관계 단체가 주도해 일반 여론 전체로 일반화하기는 어려움.",
    "온라인": "온라인에서는 기대와 불만이 엇갈림. 정주여건 개선에 대한 긍정 반응이 나타났으나, 커뮤니티에서는 ‘시설은 좋은데 사람이 없다’는 "
              "평가가 함께 나타남.",
    "종합": "종합적으로 이번 이슈는 공공기관 2차 이전을 통한 지역균형발전 기대와 자족기능 우려가 함께 나타난 현안으로 정리할 수 있음. "
            "향후 충남도의 과제는 ① 이전 대상 기관과 유치 전략의 구체화, ② 정부와의 협의 및 추진 일정 공유에 있음.",
}
CHANNEL_KO = {"NEWS": "뉴스", "BLOG": "블로그", "CAFE": "카페", "COMMUNITY": "커뮤니티", "WEB": "웹", "YOUTUBE": "유튜브",
              "X": "X", "INSTAGRAM": "인스타그램"}
FIELD_CAVEAT_BELOW = 5


def channel_summary(public: list[dict[str, Any]], metrics: dict[str, Any]) -> list[dict[str, Any]]:
    """Per channel, counted by code: reactions, sentiment, most mentioned targets, two short quotes."""

    comments = {c["channel"]: c["comments"] for c in metrics.get("channels", [])}
    by: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in public:
        by[r["channel"]].append(r)
    out = []
    for channel, rows in sorted(by.items(), key=lambda kv: -len(kv[1])):
        sentiment = Counter(r.get("sentiment") for r in rows)
        targets = Counter(r.get("target") for r in rows if r.get("target")).most_common(4)
        quotes = sorted((r["quote"] for r in rows if 8 <= len(r["quote"]) <= 60), key=len)[:2]
        out.append({"채널": CHANNEL_KO.get(channel, channel), "시민 반응": len(rows), "댓글 수": comments.get(channel, 0),
                    "긍정": sentiment["positive"], "중립": sentiment["neutral"], "부정": sentiment["negative"],
                    "많이 언급된 대상": [f"{t}({n})" for t, n in targets], "예시": quotes})
    return out


async def _paragraphs(writer: ReportWriter, report: Report, data: dict[str, Any], brief, source_ids, aliases, tasks,
                      month: int) -> list[dict[str, Any]]:
    """Five paragraphs as in the monthly reports, each given only its own material (no paragraph repeats another)."""

    name, metrics, public = data["issue"]["issue"], data["metrics"], data["public"]
    by_cat: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for f in brief:
        by_cat[f["category"]].append(f)
    news = next((c["posts"] for c in metrics.get("channels", []) if c["channel"] == "NEWS"), 0)
    negative_targets = Counter(r.get("target") for r in public if r.get("sentiment") == "negative" and r.get("target"))
    field = by_cat["field"] + [{"id": None, "text": r["quote"][:120], "who": "주민(기사 인용)"} for r in public
                               if r.get("source_kind") == "news_interview"]
    plan = [
        ("문단 1 · 배경·규모", "배경", True,
         f"{month}월에 이 이슈가 부각된 배경과 피해·사업 규모, 보도량과 보도가 몰린 날을 한 문단(3~4문장)으로 쓴다. "
         "BACKGROUND 사실은 '…기준'처럼 시점을 밝혀 배경으로 쓴다.",
         {"issue": name, "facts": (by_cat["background"] + by_cat["summary"])[:10], "news_posts": news,
          "all_posts": metrics.get("total_posts"), "news_peaks": metrics.get("news_peaks", [])}),
        ("문단 2 · 도정 대응", "대응", True,
         "도·시군·정부가 한 조치를 날짜 순서로 한 문단(4~5문장)으로 쓴다. 예산·국비 문제와 의회·단체의 요구·건의도 포함한다. "
         "날짜는 '10월 5일'처럼 쓴다.",
         {"issue": name, "facts": sorted([f for f in by_cat["action"] + by_cat["budget"] + by_cat["demand"]
                                          if f["period"] == "IN_PERIOD"], key=lambda f: f["date"] or "")[:12]}),
        ("문단 3 · 현장 여론", "현장", True,
         "도지사·공무원·의원의 발언과 기사에 실린 주민 목소리를 구분해 한 문단(3~4문장)으로 쓴다. field_count가 "
         f"{FIELD_CAVEAT_BELOW}건 미만이면 '확인된 현장 목소리가 일부에 한정돼 일반화하기 어려움'을 덧붙인다.",
         {"issue": name, "statements": by_cat["statement"][:6], "field": field[:6], "field_count": len(field),
          "stakeholder_quotes": [{"who": r.get("author_type"), "quote": r["quote"][:120]} for r in data["stakeholders"][:6]]}),
        ("문단 4 · 온라인 여론", "온라인", False,
         "채널별 시민 반응을 한 문단(4~5문장)으로 쓴다. 반응이 많은 채널부터, 무엇에 대한 반응인지와 감성을 쓰고, 비판이 누구를 향하는지"
         "(도, 정부, 산림청 등)를 구분한다. 숫자는 입력의 건수만 쓴다. 출처 id는 붙이지 않는다.",
         {"issue": name, "channels": channel_summary(public, metrics),
          "criticism_targets": [f"{t}({n})" for t, n in negative_targets.most_common(5)], "public_total": len(public)}),
        ("문단 5 · 종합·과제", "종합", False,
         "이 이슈를 '종합적으로 이번 이슈는 …'으로 시작해 정리하고, '향후 충남도는 ① …, ② …, ③ …, ④ …에 집중할 필요가 있음'으로 "
         "과제를 제시한다. 과제는 입력의 과제와 논점에서만 고른다. 출처 id는 붙이지 않는다.",
         {"issue": name, "tasks": [t["task"] for t in tasks], "topics": [t["topic"] for t in data["topics"][:6]],
          "criticism_targets": [t for t, _ in negative_targets.most_common(3)]}),
    ]
    out = []
    for label, example, cite, instruction, payload in plan:
        material = [v for k, v in payload.items() if k not in ("issue",) and v]
        if not material or (label.startswith("문단 4") and not public):
            out.append({"label": label, "text": "※ 이 문단에 쓸 승인 자료가 없어 생략함.", "problems": [], "basis": "재료 없음"})
            continue
        before = len(report.problems)
        text = await writer._section(report, label, f"{instruction}\n문체 예시(내용은 따라 하지 않음): {STYLE_EXAMPLES[example]}",
                                     payload, source_ids if cite else [], aliases)
        basis = ", ".join(f"{k} {len(v) if isinstance(v, list) else v}" for k, v in payload.items() if k != "issue")
        out.append({"label": label, "text": text, "problems": report.problems[before:], "basis": basis})
    return out


async def _tasks(writer: ReportWriter, report: Report, name: str, month: int, facts, topics, public) -> list[dict[str, Any]]:
    if not (facts or topics):
        return []
    ranked = sorted(facts, key=lambda f: (f["period"] != "IN_PERIOD", f["category"] not in ("action", "budget", "demand"),
                                          f["date"] or "9999"))[:30]
    payload = {"issue": name, "facts": [{"id": f["id"], "date": f["date"], "text": f["text"][:140]} for f in ranked],
               "topics": [{"id": t["id"], "topic": t["topic"]} for t in topics]}
    drafts = await writer._ask(STYLE + (
        "이 이슈의 핵심 도정 과제를 3~4개 정한다. id는 K1, K2… task는 '신품종 빠르미향 육성·보급'처럼 10자 안팎의 과제명, "
        "subtitle은 괄호에 들어갈 짧은 목적(예: '조생종 고품질 쌀'), contents는 주요 내용 2개(각 한 줄). fact_ids는 그 과제의 "
        "추진 현황을 보여주는 사실 id, topic_ids는 관련 논점 id. 입력 id만 쓰고, 논점 이름이나 사실 문장을 그대로 베끼지 않는다."),
        payload, TaskDrafts)
    facts_by = {f["id"]: f for f in facts}
    topics_by = {t["id"]: t for t in topics}
    allowed = numbers_in(json.dumps(payload, ensure_ascii=False))
    kept = []
    for d in drafts.tasks[:4]:
        contents = [c for c in d.contents if not verify_text(c, allowed, [])][:2]
        if not contents or d.task in {t["topic"] for t in topics}:
            continue
        kept.append(d.model_copy(update={"contents": contents}))  # lines with a number not in the facts are dropped
    assigned: dict[str, str] = {}
    if public and kept:
        menu = [{"id": d.id, "task": d.task} for d in kept]
        for i in range(0, len(public), ASSIGN_BATCH):
            chunk = public[i: i + ASSIGN_BATCH]
            out = await writer._ask("각 시민 반응이 어느 과제에 대한 것인지 과제 id 하나에 배정한다. 관련 과제가 없으면 null.",
                                    {"tasks": menu, "reactions": [{"id": r["id"], "quote": r["quote"][:120],
                                                                   "target": r.get("target")} for r in chunk]},
                                    TaskAssignments)
            ids = {r["id"] for r in chunk}
            valid = {d.id for d in kept}
            assigned.update({a.reaction_id: a.task_id for a in out.assignments if a.reaction_id in ids and a.task_id in valid})
    by_id = {r["id"]: r for r in public}
    rows = []
    for d in kept:
        linked_facts = [facts_by[i] for i in d.fact_ids if i in facts_by and facts_by[i]["period"] == "IN_PERIOD"]
        status = [f"{f['text'][:48]} ({short_date(f['date'])})" if short_date(f["date"]) else f["text"][:48]
                  for f in linked_facts[:2]] or ["확인 필요"]
        linked_topics = [topics_by[i] for i in d.topic_ids if i in topics_by]
        stars = max((t["stars"] or 0 for t in linked_topics), default=0) or None
        members = [by_id[rid] for rid, tid in assigned.items() if tid == d.id]
        target = Counter(m.get("target") for m in members if m.get("target")).most_common(1)
        rows.append({"task": d.task, "subtitle": d.subtitle, "contents": d.contents[:2], "status": status,
                     "stars": stars, "reaction": reaction_label([m.get("sentiment") for m in members]),
                     "reaction_note": target[0][0] if target and len(members) >= MIN_TASK_REACTIONS else None,
                     "basis": {"topic_documents": sum(t["documents"] for t in linked_topics), "reactions": len(members),
                               "facts": [f["id"] for f in linked_facts]}})
    return rows


# ------------------------------------------------------------------ store
class IssueOutputRepository:
    def __init__(self, engine: Engine, *, clock: Clock = _system_clock_ms) -> None:
        self._engine, self._clock = engine, clock

    def save(self, run_id: str, output: dict[str, Any], *, status: str = "DRAFT", editor: Optional[str] = None) -> int:
        with self._engine.begin() as conn:
            version = (conn.execute(select(func.max(research_issue_outputs.c.version))
                                    .where(research_issue_outputs.c.run_id == run_id)).scalar_one() or 0) + 1
            conn.execute(research_issue_outputs.insert().values(
                run_id=run_id, version=version, status=status, input_hash=output.get("input_hash", ""),
                payload_json=canonical_json(output), editor=editor, created_at_ms=self._clock()))
        return version

    def latest(self, run_id: str, *, status: Optional[str] = None) -> Optional[dict[str, Any]]:
        query = select(research_issue_outputs).where(research_issue_outputs.c.run_id == run_id)
        if status:
            query = query.where(research_issue_outputs.c.status == status)
        with self._engine.connect() as conn:
            row = conn.execute(query.order_by(research_issue_outputs.c.version.desc()).limit(1)).mappings().first()
        if row is None:
            return None
        return {**json.loads(row["payload_json"]), "_version": row["version"], "_status": row["status"],
                "_editor": row["editor"], "_input_hash": row["input_hash"]}

    def confirm(self, run_id: str, version: int, *, editor: Optional[str] = None) -> int:
        """Confirming copies that version as a new CONFIRMED one (history stays append-only)."""

        with self._engine.connect() as conn:
            row = conn.execute(select(research_issue_outputs).where(
                research_issue_outputs.c.run_id == run_id, research_issue_outputs.c.version == version)).mappings().one()
        output = json.loads(row["payload_json"])
        if output.get("include_pending"):
            raise ValueError("a preview with unreviewed findings cannot be confirmed")
        if output.get("problems"):
            raise ValueError("fix the parts that failed verification before confirming")
        return self.save(run_id, output, status="CONFIRMED", editor=editor)


def render_section_html(out: dict[str, Any], *, section: str = "2.1") -> str:
    """The section as the report shows it: heading, paragraphs, the blue task table, the source line."""

    import html as h

    def ul(items):
        return "<ul style='margin:0;padding-left:16px'>" + "".join(f"<li>{h.escape(i)}</li>" for i in items) + "</ul>"

    paras = [p for p in out["paragraphs"]]
    rows = "".join(
        "<tr>"
        f"<td style='padding:10px;border:1px solid #c9d6ee'><b style='color:#1d4688'>{h.escape(t['task'])}</b>"
        f"<div style='font-size:12px;color:#5c6470'>({h.escape(t['subtitle'])})</div></td>"
        f"<td style='padding:10px;border:1px solid #c9d6ee'>{ul(t['contents'])}</td>"
        f"<td style='padding:10px;border:1px solid #c9d6ee'>{ul(t['status'])}</td>"
        f"<td style='padding:10px;border:1px solid #c9d6ee;text-align:center'>"
        f"<div style='color:#2f5fb3'>{'★' * (t['stars'] or 0) + '☆' * (5 - (t['stars'] or 0)) if t['stars'] else '-'}</div>"
        f"<b>{h.escape(t['reaction'])}</b>"
        + (f"<div style='font-size:12px;color:#5c6470'>({h.escape(t['reaction_note'])})</div>" if t.get("reaction_note") else "")
        + "</td></tr>" for t in out["tasks"])
    table = ("<table style='border-collapse:collapse;width:100%;font-size:13px;margin:14px 0 6px'>"
             f"<tr><th colspan='4' style='background:#24477f;color:#fff;padding:9px'>핵심 도정 과제 및 추진 현황</th></tr>"
             "<tr>" + "".join(f"<th style='background:#e9eff9;padding:8px;border:1px solid #c9d6ee'>{c}</th>" for c in
                              ("핵심 과제", "주요 내용", f"{out['month']}월 추진 현황", "온라인 반응")) + "</tr>"
             f"{rows}</table><div style='font-size:12px;color:#5c6470'>{h.escape(out['source_line'])}</div>") if out["tasks"] else ""
    body = "".join(f"<p style='line-height:1.85'>{h.escape(p['text'])}</p>" for p in paras[:2]) + table + \
        "".join(f"<p style='line-height:1.85'>{h.escape(p['text'])}</p>" for p in paras[2:])
    return (f"<h3 style='color:#1d4688'>{h.escape(section)} {h.escape(out['title'])} – {h.escape(out['subtitle'])}</h3>"
            + body)
