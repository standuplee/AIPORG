"""Data for the step-by-step issue review screen (spec §15 P1-B, streamlit_app/issue_review.py).

One issue run is reviewed in the order the evidence builds up, following the monthly report's contents:

1 분석 개요(검색 계획) → 2 채널별 수집 → 3 핵심 사실 → 4 논점 → 5 반응 → 6 집계 (→ 7~11 보고서 단계).

Everything is read from the database; decisions go through ``FindingsRepository`` (append-only reviews,
versioned corrections). The screen itself only lays these rows out.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import quote

from sqlalchemy import Engine, select

from app.orchestration.models import research_document_versions, research_documents, research_runs
from app.research.metrics import KST

EVENT_KO = {"background": "배경·규모", "action": "도정 대응", "budget": "재정", "demand": "요구·건의",
            "statement": "공식 발언", "field": "현장 목소리", "other": "기타"}
STATUS_KO = {"PENDING": "미검토", "APPROVED": "승인", "EXCLUDED": "제외", "HELD": "보류", "SUPERSEDED": "대체됨"}
DECISION_OF = {"승인": "approve", "제외": "exclude", "보류": "hold"}
AUTHOR_KO = {"public": "시민", "official": "공공기관", "politician": "정치인", "organization": "단체",
             "media": "언론", "unknown": "미상"}
AUTHOR_OF = {v: k for k, v in AUTHOR_KO.items()}
SENTIMENT_KO = {"positive": "긍정", "neutral": "중립", "negative": "부정", "mixed": "혼재"}
SENTIMENT_OF = {v: k for k, v in SENTIMENT_KO.items()}
CLEAN_KO = {"ACCEPTED": "유효", "HELD": "보류(게시일 미상)", "EXCLUDED": "제외", "REVIEW": "검토 필요", None: "판정 전"}

STEPS = [
    ("1", "분석 개요·검색 계획", "Ⅰ 1.2~1.3"),
    ("2", "채널별 수집 결과", "Ⅲ 3.1 근거"),
    ("3", "핵심 사실", "Ⅱ 정책 현황"),
    ("4", "논점", "Ⅱ 논점"),
    ("5", "반응", "Ⅱ 여론·Ⅳ 근거"),
    ("6", "집계", "Ⅲ 3.1·3.2, Ⅳ 4.1"),
    ("7", "이슈 결과물", "Ⅱ 2.x"),
]


def month_overview(engine: Engine) -> dict[str, list[dict[str, Any]]]:
    """Month (YYYY-MM) → its issues: the latest run of each issue name with review and output progress."""

    from app.research.issue_output import IssueOutputRepository

    months: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for run in runs(engine):  # newest first: the first run seen per issue is its latest
        if not run["start"] or run["version"] is None:
            continue
        month = run["start"][:7]
        if run["issue"] in months[month]:
            continue
        try:
            progress = IssueReview(engine, run["run_id"]).progress()
        except Exception:  # a run that never collected: no issue row yet
            progress = {}
        store = IssueOutputRepository(engine)
        latest, confirmed = store.latest(run["run_id"]), store.latest(run["run_id"], status="CONFIRMED")
        months[month][run["issue"]] = {
            **run, "progress": progress,
            "output": "확정" if confirmed and latest and latest["_status"] == "CONFIRMED" else
                      "초안" if latest else "없음"}
    return {m: list(v.values()) for m, v in sorted(months.items(), reverse=True)}


def _day(ms: Optional[int]) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).astimezone(KST).strftime("%Y-%m-%d") if ms else "-"


def runs(engine: Engine) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        rows = conn.execute(select(research_runs).order_by(research_runs.c.created_at_ms.desc())).mappings().all()
    out = []
    for r in rows:
        cfg = json.loads(r["config_json"]) if r.get("config_json") else {}
        issue = cfg.get("issue") or {}
        out.append({"run_id": r["id"], "issue": issue.get("issue", "?"), "start": issue.get("start_date"),
                    "end": issue.get("end_date"), "created": _day(r["created_at_ms"]),
                    "version": cfg.get("pipeline_version"), "group": cfg.get("group")})
    return out


def month_groups(engine: Engine) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """Month → group name → its member runs (the latest run of each member issue), for issues reported together."""

    groups: dict[str, dict[str, dict[str, dict[str, Any]]]] = defaultdict(lambda: defaultdict(dict))
    for run in runs(engine):  # newest first
        if not run.get("group") or not run["start"] or run["version"] is None:
            continue
        members = groups[run["start"][:7]][run["group"]]
        members.setdefault(run["issue"], run)
    return {m: {g: list(v.values()) for g, v in gs.items()} for m, gs in sorted(groups.items(), reverse=True)}


def documents(engine: Engine, ids: list[str]) -> dict[str, dict[str, Any]]:
    ids = [i for i in dict.fromkeys(ids) if i]
    if not ids:
        return {}
    with engine.connect() as conn:
        docs = {r.id: r for r in conn.execute(select(research_documents).where(research_documents.c.id.in_(ids))).all()}
        titles: dict[str, str] = {}
        for r in conn.execute(select(research_document_versions.c.document_id, research_document_versions.c.title)
                              .where(research_document_versions.c.document_id.in_(ids))
                              .order_by(research_document_versions.c.id)).all():
            titles[r.document_id] = r.title
    return {i: {"title": titles.get(i) or "(제목 없음)", "url": d.canonical_url, "date": _day(d.published_at_ms),
                "type": d.type} for i, d in docs.items()}


COMMUNITY_SITES = (("클리앙", "clien.net"), ("에펨코리아", "fmkorea.com"), ("루리웹", "ruliweb.com"),
                   ("더쿠", "theqoo.net"))


def paste_name(name: str) -> str:
    """A safe file stem for pasted supplement material: letters, digits, '_' and '-' only, never a path."""

    stem = re.sub(r"[^0-9A-Za-z가-힣_-]+", "_", Path(name.strip()).name.removesuffix(".jsonl").removesuffix(".json"))
    stem = stem.strip("_-")
    if not stem:
        raise ValueError("자료 이름이 비었음")
    return stem[:80]


def supplement_links(term: str, start: date, end: date) -> list[dict[str, str]]:
    """Search pages to open in a logged-in browser for channels the APIs barely reach (X, cafes, communities).

    X and Google take the period as operators (``until``/``before`` are exclusive, so end + 1 day); the cafe and
    dcinside searches have no date operator, so their posts are judged by date after import.
    """

    q = " ".join(term.split())
    if not q:
        return []
    until = (end + timedelta(days=1)).isoformat()
    x = quote(f'"{q}" since:{start.isoformat()} until:{until}')
    links = [
        {"채널": "X", "검색": "X 최신순", "url": f"https://x.com/search?q={x}&f=live"},
        {"채널": "X", "검색": "X 인기순", "url": f"https://x.com/search?q={x}&f=top"},
        {"채널": "CAFE", "검색": "다음 카페", "url": f"https://search.daum.net/search?w=cafe&q={quote(q)}"},
        {"채널": "CAFE", "검색": "네이버 카페", "url": f"https://section.cafe.naver.com/ca-fe/home/search/articles?q={quote(q)}"},
        {"채널": "COMMUNITY", "검색": "디시인사이드", "url": f"https://search.dcinside.com/post/q/{quote(q)}"},
    ]
    for name, site in COMMUNITY_SITES:
        g = quote(f"site:{site} {q} after:{start.isoformat()} before:{until}")
        links.append({"채널": "COMMUNITY", "검색": name, "url": f"https://www.google.com/search?q={g}"})
    return links


def job_command(python: str, run_id: str, *, youtube_queries: Optional[list[str]] = None,
                youtube_require: Optional[list[str]] = None) -> str:
    """Shell command the review screen runs in the background: optional YouTube collection into the run, then
    `retry` (clears answered supplement requests) and the reaction rerun. Every value is shell-quoted."""

    import shlex

    if not re.fullmatch(r"[0-9a-f]{32}", run_id):
        raise ValueError(f"not a run id: {run_id!r}")
    py = shlex.quote(python)
    steps = []
    queries = [q.strip() for q in youtube_queries or [] if q.strip()]
    if youtube_queries is not None and not queries:
        raise ValueError("유튜브 검색어가 없습니다")
    if queries:
        args = " ".join(f"--query {shlex.quote(q)}" for q in queries)
        args += "".join(f" --require {shlex.quote(r.strip())}" for r in youtube_require or [] if r.strip())
        steps.append(f"{py} -m app.research.collect.youtube --run-id {run_id} {args}")
    steps.append(f"{py} -m app.research.pipeline retry --run-id {run_id}")
    steps.append(f"{py} -m app.research.pipeline rerun --run-id {run_id} --stage reaction_candidates")
    return " && ".join(steps)


def start_command(python: str, *, name: str, region: str, issue: str, start: str, end: str,
                  group: Optional[str] = None, facts_only: bool = False) -> str:
    """`pipeline start` for the review screen's new-run button (runs in the background, every value quoted)."""

    import shlex

    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", name or ""):
        raise ValueError("실행 이름은 영문·숫자·_- 만 (예: soc_all)")
    if not (issue or "").strip() or not (region or "").strip():
        raise ValueError("이슈명과 지역이 필요합니다")
    for value in (start, end):
        date.fromisoformat(value)  # ValueError on a bad date
    if start > end:
        raise ValueError("시작일이 종료일보다 늦습니다")
    q = shlex.quote
    cmd = (f"{q(python)} -m app.research.pipeline start --name {q(name)} --region {q(region.strip())} "
           f"--start {start} --end {end} --issue {q(issue.strip())}")
    if group and group.strip():
        cmd += f" --group {q(group.strip())}"
    if facts_only:
        cmd += " --facts-only"
    return cmd


def report_command(python: str, *, title: str, groups: list[str], run_ids: list[str], out: str,
                   provisional: bool = True) -> str:
    """`reporting` for the review screen's report button: groups and single runs as issues, in the given order."""

    import shlex

    q = shlex.quote
    groups = [g.strip() for g in groups if g and g.strip()]
    if not (title or "").strip():
        raise ValueError("보고서 제목이 필요합니다")
    if not groups and not run_ids:
        raise ValueError("이슈(묶은 이슈 또는 실행)를 하나 이상 고르세요")
    for run_id in run_ids:
        if not re.fullmatch(r"[0-9a-f]{32}", run_id):
            raise ValueError(f"not a run id: {run_id!r}")
    if not re.fullmatch(r"[A-Za-z0-9_./-]{1,120}", out) or ".." in out:
        raise ValueError("출력 폴더는 영문 상대 경로 (예: output/report/2026-11-12)")
    cmd = f"{q(python)} -m app.research.reporting --title {q(title.strip())} --out {q(out)}"
    cmd += "".join(f" --group {q(g)}" for g in groups) + "".join(f" --run-id {r}" for r in run_ids)
    return cmd + (" --provisional" if provisional else "")


def is_job_command(command_line: str) -> bool:
    """Whether a process command line (``ps -o command=``) is one of the review screen's background jobs."""

    return bool(re.search(r"-m (app\.research\.|app\.search\.|pytest)", command_line or ""))


def test_command(python: str) -> str:
    """The full test suite, for running it from the review screen when no terminal is at hand."""

    import shlex

    return f"{shlex.quote(python)} -m pytest tests_v2 tests -q"


class IssueReview:
    def __init__(self, engine: Engine, run_id: str) -> None:
        from app.orchestration.repository import TaskRepository
        from app.research.collect import CollectionRepository
        from app.research.findings import FindingsRepository

        self.engine, self.run_id = engine, run_id
        self.tasks = TaskRepository(engine)
        self.collection = CollectionRepository(engine)
        self.findings = FindingsRepository(engine)
        self.config = self.tasks.run_config(run_id)
        self.issue = self.config["issue"]
        self.issue_id = self.collection.issue_id(run_id, self.issue["issue"])

    def supplements(self) -> list[dict[str, Any]]:
        """Channels the run asked to supplement (browser_supplement tasks) and how much was imported for each."""

        from app.research.imports import ImportRepository

        imports = ImportRepository(self.engine)
        return [{"채널": t["scope_key"], "상태": "완료" if t["status"] == "COMPLETED" else
                 ("자료 대기" if t["status"] == "WAITING_USER" else t["status"]),
                 "가져온 자료": imports.accepted_count(self.run_id, t["scope_key"]), "사유": t["error"] or ""}
                for t in self.tasks.tasks(self.run_id) if t["stage"] == "browser_supplement"]

    # ---- step 1
    def plan(self) -> dict[str, Any]:
        plan = next(iter(self.tasks.stage_results(self.run_id, "plan").values()), {})
        opinion = self.collection.queries_of(self.issue_id, "OPINION_CORPUS") if self.issue_id else []
        waiting = [t for t in self.tasks.tasks(self.run_id) if t["status"] not in ("COMPLETED",)]
        return {
            "issue": self.issue, "protected_terms": plan.get("protected_terms", []),
            "questions": [{"id": q["id"], "유형": q["type"], "질문": q["question"]}
                          for q in plan.get("research_questions", [])][: self.config.get("max_questions") or None],
            "fact_queries": sorted({q["query"] for q in plan.get("queries", []) if q["search_purpose"] != "OPINION_CORPUS"}),
            "opinion_queries": [{"라운드": q["round"], "엔진": q["provider"], "채널": q["channel"], "질의": q["text"]}
                                for q in opinion],
            "open_tasks": [{"단계": t["stage"], "대상": t["scope_key"], "상태": t["status"], "내용": (t["error"] or "")[:300]}
                           for t in waiting],
        }

    # ---- step 2
    def collection_summary(self) -> dict[str, Any]:
        from app.research.clean import FILTER_VERSION
        from app.research.metrics import MetricsService

        metrics = MetricsService(self.engine).compute(self.run_id, provisional=True, store=False)
        docs = self.collection.issue_documents(self.issue_id, "OPINION_CORPUS", FILTER_VERSION)
        table = Counter((d["channel"], CLEAN_KO.get(d["decision"], d["decision"])) for d in docs)
        decisions = sorted({k[1] for k in table})
        by_channel = [{"채널": ch, **{dec: table.get((ch, dec), 0) for dec in decisions}}
                      for ch in sorted({k[0] for k in table})]
        samples = [{"채널": d["channel"], "판정": CLEAN_KO.get(d["decision"], d["decision"]), "사유": d["reason"] or "-",
                    "게시일": d["result"].published_at.astimezone(KST).strftime("%Y-%m-%d") if d["result"].published_at else "-",
                    "제목": d["result"].title, "링크": d["result"].url} for d in docs]
        return {"metrics": metrics, "decisions": by_channel, "documents": samples}

    # ---- steps 3~5
    def _rows(self, kind: str) -> list[dict[str, Any]]:
        rows = [r for r in self.findings.current(self.issue_id, kind) if r["status"] != "SUPERSEDED"]
        info = documents(self.engine, [e["document_id"] for r in rows for e in r["evidence"]])
        for r in rows:
            r["sources"] = [info[e["document_id"]] for e in r["evidence"] if e["document_id"] in info]
        return rows

    def facts(self) -> list[dict[str, Any]]:
        out = []
        for r in self._rows("fact"):
            p = r["payload"]
            out.append({"id": r["id"], "version": r["version"], "결정": STATUS_KO[r["status"]],
                        "날짜": p.get("date") or "", "기간": {"IN_PERIOD": "기간 내", "BACKGROUND": "맥락(이전)",
                                                       "AFTER_PERIOD": "기간 후"}.get(p.get("period"), "미상"),
                        "내용": p.get("event") or p.get("fact"),
                        "구분": EVENT_KO.get(p.get("category"), "사건") if p["type"] == "event"
                        else "일정" if p["type"] == "timeline" else "핵심 사실",
                        "출처": " / ".join(f"{s['date']} {s['title'][:40]}" for s in r["sources"][:2]),
                        "링크": r["sources"][0]["url"] if r["sources"] else None})
        return sorted(out, key=lambda x: (x["날짜"] == "", x["날짜"]))

    def topics(self) -> list[dict[str, Any]]:
        return [{"id": r["id"], "version": r["version"], "결정": STATUS_KO[r["status"]], "논점": r["payload"]["topic"],
                 "요지": r["payload"]["summary"], "근거 문서": len({s["url"] for s in r["sources"]}),
                 "예시": r["sources"][0]["title"][:50] if r["sources"] else "-",
                 "링크": r["sources"][0]["url"] if r["sources"] else None} for r in self._rows("topic")]

    def reactions(self) -> list[dict[str, Any]]:
        out = []
        for r in self._rows("reaction"):
            p, label = r["payload"], r["payload"].get("label") or {}
            out.append({"id": r["id"], "version": r["version"], "결정": STATUS_KO[r["status"]],
                        "인용": p["quote"], "채널": p["channel"],
                        "주체": AUTHOR_KO.get(label.get("author_type"), "미상"),
                        "감성": SENTIMENT_KO.get(label.get("sentiment"), "중립"),
                        "대상": label.get("target") or "", "유형": label.get("type") or "",
                        "판정 근거": label.get("reason") or "", "원문 확인": bool(any(e["quote_verified"] for e in r["evidence"])),
                        "글 제목": p.get("title") or "", "링크": p.get("url")})
        return out

    def progress(self) -> dict[str, dict[str, int]]:
        out = {}
        for step, kind in (("3", "fact"), ("4", "topic"), ("5", "reaction")):
            statuses = Counter(r["status"] for r in self.findings.current(self.issue_id, kind) if r["status"] != "SUPERSEDED")
            out[step] = {"전체": sum(statuses.values()), "미검토": statuses.get("PENDING", 0)}
        return out

    # ---- decisions from an edited table
    def apply(self, kind: str, before: list[dict[str, Any]], after: list[dict[str, Any]], *, reviewer: str) -> dict[str, int]:
        """Rows whose 결정 or correctable fields changed. Corrections (날짜, 주체, 감성) make a new version;
        a plain decision is a review of the current version. Returns counts per outcome."""

        from app.research.findings import ReviewConflict, ReviewRefused

        old = {r["id"]: r for r in before}
        counts: Counter = Counter()
        for row in after:
            prev = old.get(row["id"])
            if prev is None:
                continue
            updates: dict[str, Any] = {}
            if kind == "reaction":
                label = {}
                if row["주체"] != prev["주체"]:
                    label["author_type"] = AUTHOR_OF[row["주체"]]
                    label["public"] = label["author_type"] == "public"
                if row["감성"] != prev["감성"]:
                    label["sentiment"] = SENTIMENT_OF[row["감성"]]
                if label:
                    updates["label"] = label
            if kind == "fact" and row["날짜"] != prev["날짜"]:
                updates["date"] = row["날짜"] or None
            decision = DECISION_OF.get(row["결정"])
            if not updates and (row["결정"] == prev["결정"] or decision is None):
                continue
            try:
                if updates:
                    self.findings.correct(kind, row["id"], row["version"], updates, decision or "approve",
                                          reviewer=reviewer)
                    counts["수정"] += 1
                else:
                    self.findings.review(kind, row["id"], row["version"], decision, reviewer=reviewer)
                    counts[row["결정"]] += 1
            except ReviewConflict:
                counts["충돌(다시 불러오기 필요)"] += 1
            except ReviewRefused:
                counts["승인 불가(원문 인용 없음)"] += 1
        return dict(counts)


def theme_preview(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Counts by 대상 among the shown reactions: a quick check before the report groups them into themes."""

    groups: dict[str, Counter] = defaultdict(Counter)
    for r in rows:
        groups[r["대상"] or "-"][r["감성"]] += 1
    return sorted(({"대상": k, "건수": sum(v.values()), **dict(v)} for k, v in groups.items()), key=lambda g: -g["건수"])
