"""Score monthly results against an issue checklist (docs/aiporg2/evaluation-rubric.md).

The same checklist scores AIPORG material (facts, topics, reactions, metrics of one or more runs) and report text
(markdown such as an earlier GPT or hand-written report), so they can be compared item by item. Matching is by
required terms after normalisation (spaces, commas and ㎞ are ignored); every match is printed with the sentence it
came from so a person can confirm it. Reads only — nothing is written to the database, nothing is fetched.

    ./.venv/bin/python -m app.research.evaluation --card docs/eval/2026-11-12_soc.yaml --group "SOC 확충" \
        --report GPT=path/to/report.md --out output/eval/soc
"""

from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import urlsplit

import yaml

CHANNELS = ["NEWS", "BLOG", "CAFE", "COMMUNITY", "YOUTUBE", "X", "INSTAGRAM"]
CHANNEL_KO = {"NEWS": "뉴스", "BLOG": "블로그", "CAFE": "카페", "COMMUNITY": "커뮤니티", "YOUTUBE": "유튜브",
              "X": "X", "INSTAGRAM": "인스타그램", "OFFICIAL": "공공기관"}
COMMUNITY_HOSTS = ("dcinside.com", "fmkorea.com", "clien.net", "ruliweb.com", "theqoo.net", "mlbpark", "inven.co.kr",
                   "ppomppu.co.kr", "82cook.com", "bobaedream.co.kr", "damoang.net", "instiz.net")
OPINION_TERMS = ("여론", "반응", "댓글", "기대", "우려", "비판", "목소리", "공감", "불만", "요구")
STRUCTURE = {  # 7월 보고서 목차의 블록 → 그 블록이 있다고 볼 표현
    "Ⅰ 분석 개요": ("분석개요", "분석항목", "분석대상", "분석기간"),
    "Ⅱ 이슈 동향": ("이슈",),
    "Ⅲ 채널별 동향": ("채널",),
    "Ⅲ 키워드": ("키워드",),
    "Ⅳ 감성": ("감성",),
    "Ⅳ 긍·부정 원인": ("긍정", "부정"),
    "Ⅴ 시사점·대응": ("시사점", "대응"),
    "Ⅵ 출처": ("출처",),
}
STATUS_SKIP = {"EXCLUDED", "SUPERSEDED"}


def norm(text: Optional[str]) -> str:
    """Comparable form: lower case, no spaces or commas, ㎞ → km, one kind of tilde."""

    out = (text or "").casefold().replace("㎞", "km")
    out = re.sub(r"[∼〜～–—]", "~", out)
    return re.sub(r"[\s,]", "", out)


def hits(text: str, item: dict[str, Any]) -> bool:
    """``text`` is already normalised; all ``all`` terms and at least one ``any`` term (if any) appear."""

    need = [norm(t) for t in item.get("all") or []]
    alt = [norm(t) for t in item.get("any") or []]
    if not need and not alt:
        return False
    return all(t in text for t in need) and (not alt or any(t in text for t in alt))


@dataclass
class Unit:
    text: str
    where: str  # what the sentence is: fact, topic, reaction, or the report section / line
    kind: str = "text"
    cited: bool = False  # report text: its paragraph or table row carries a source mark like [S04]
    body: bool = True  # report text: inside the numbered chapters before the sources chapter


def channel_of(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    if "youtube.com" in host or host == "youtu.be":
        return "YOUTUBE"
    if host.endswith("x.com") or "twitter.com" in host:
        return "X"
    if "instagram.com" in host:
        return "INSTAGRAM"
    if host.startswith("blog.") or "tistory.com" in host or "brunch.co.kr" in host or "/blog" in url:
        return "BLOG"
    if host.startswith("cafe.") or "cafe.daum" in url or "cafe.naver" in url:
        return "CAFE"
    if any(h in host for h in COMMUNITY_HOSTS):
        return "COMMUNITY"
    if host.endswith(".go.kr") or (host.endswith(".or.kr") and "news" not in host):
        return "OFFICIAL"
    return "NEWS"


def load_card(path: Path) -> dict[str, Any]:
    card = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    for key in ("facts", "discussions", "errors"):
        card.setdefault(key, [])
    ids = [i["id"] for key in ("facts", "discussions", "errors") for i in card[key]]
    if len(ids) != len(set(ids)):
        raise ValueError(f"{path}: duplicate checklist ids")
    return card


def score_units(card: dict[str, Any], facts: list[Unit], discussion: Optional[list[Unit]] = None) -> dict[str, Any]:
    """Checklist results for one target. ``facts`` are the sentences that state facts; ``discussion`` (default:
    the same sentences) is where points of discussion are looked for."""

    discussion = facts if discussion is None else discussion
    fact_norm = [(u, norm(u.text)) for u in facts]
    disc_norm = [(u, norm(u.text)) for u in discussion]

    def found(item, pool):
        return [{"where": u.where, "text": u.text[:220]} for u, t in pool if hits(t, item)][:3]

    fact_rows = {f["id"]: found(f, fact_norm) for f in card["facts"]}
    disc_rows = {d["id"]: found(d, disc_norm) for d in card["discussions"]}
    errors = {}
    for e in card["errors"]:
        pattern = re.compile(e["regex"], re.I)
        errors[e["id"]] = [{"where": u.where, "text": u.text[:220]} for u, t in
                           {id(u): (u, t) for u, t in fact_norm + disc_norm}.values() if pattern.search(t)][:5]

    def recall(level: Optional[str]) -> dict[str, Any]:
        items = [f for f in card["facts"] if level is None or f.get("level", "minor") == level]
        got = sum(1 for f in items if fact_rows[f["id"]])
        return {"found": got, "total": len(items), "rate": round(got / len(items), 3) if items else None}

    weight = {"core": 2, "minor": 1}
    total_w = sum(weight.get(f.get("level", "minor"), 1) for f in card["facts"])
    got_w = sum(weight.get(f.get("level", "minor"), 1) for f in card["facts"] if fact_rows[f["id"]])
    disc_got = sum(1 for d in card["discussions"] if disc_rows[d["id"]])
    return {
        "facts": fact_rows, "discussions": disc_rows, "errors": errors,
        "fact_recall_core": recall("core"), "fact_recall_minor": recall("minor"),
        "fact_recall_weighted": round(got_w / total_w, 3) if total_w else None,
        "discussion_recall": {"found": disc_got, "total": len(card["discussions"]),
                              "rate": round(disc_got / len(card["discussions"]), 3) if card["discussions"] else None},
        "error_count": sum(len(v) for v in errors.values()),
    }


# ------------------------------------------------------------------ report text
def report_units(text: str) -> list[Unit]:
    """Sentences of a markdown report, with the heading they sit under. Table rows count as one sentence each.

    A source mark ([S04], [S06, S09]) cites the whole paragraph or row it ends, so every sentence in it is cited.
    Only sentences under numbered chapters (## 1 …) and before the sources chapter are report body."""

    units, heading, body = [], "", False
    lines = text.splitlines()
    for n, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or set(stripped) <= set("|-: "):
            continue
        if stripped.startswith("#"):
            heading = stripped.lstrip("#").strip()
            if re.match(r"(\d{1,2}(\.|\s)|[ⅠⅡⅢⅣⅤⅥ]|제\s?\d+\s?장)", heading):
                body = "출처" not in heading
            units.append(Unit(heading, heading, "heading", body=False))
            continue
        if stripped.startswith("```") or stripped.startswith("pie ") or stripped.startswith("xychart"):
            continue
        cited = bool(re.search(r"\[S\d", stripped))
        if stripped.startswith("|"):
            following = lines[n + 1].strip() if n + 1 < len(lines) else ""
            if following.startswith("|") and set(following) <= set("|-: "):
                continue  # a table's header row names columns, it states nothing
            units.append(Unit(" ".join(c.strip() for c in stripped.strip("|").split("|")), heading, "row", cited, body))
            continue
        for sentence in re.split(r"(?<=[.!?。])\s+(?!\[S\d)", stripped):
            if sentence.strip():
                units.append(Unit(sentence.strip(), heading, "sentence", cited, body))
    return units


def score_report(card: dict[str, Any], text: str) -> dict[str, Any]:
    units = report_units(text)
    result = score_units(card, units)
    urls = sorted(set(re.findall(r"https?://[^\s)\]>\"']+", text)))
    by_channel = Counter(channel_of(u) for u in urls)
    opinion = [u for u in units if u.kind in ("sentence", "row") and u.body and any(t in u.text for t in OPINION_TERMS)
               and not re.fullmatch(r"\[?S\d.*", u.text)]
    uncited = [u for u in opinion if not u.cited]
    squashed = norm(text)
    result.update({
        "sources": {"total": len(urls), "by_channel": dict(by_channel),
                    "non_news": sum(n for c, n in by_channel.items() if c not in ("NEWS", "OFFICIAL"))},
        "reactions": {"with_source": sum(n for c, n in by_channel.items() if c not in ("NEWS", "OFFICIAL")),
                      "note": "보고서 출처 중 비언론 URL 수(개별 반응 수 아님)"},
        "channels_covered": sorted(c for c in by_channel if c in CHANNELS),
        "opinion_sentences": len(opinion), "uncited_opinion": len(uncited),
        "uncited_opinion_rate": round(len(uncited) / len(opinion), 3) if opinion else None,
        "uncited_examples": [u.text[:160] for u in uncited[:5]],
        "structure": {k: any(norm(w) in squashed for w in words) for k, words in STRUCTURE.items()},
    })
    return result


# ------------------------------------------------------------------ AIPORG material
def group_runs(engine, name: str) -> list[str]:
    from app.research.review_view import month_groups

    runs = [m["run_id"] for groups in month_groups(engine).values() for g, members in groups.items() if g == name
            for m in members]
    if not runs:
        raise SystemExit(f"그룹 '{name}'에 묶인 실행이 없습니다")
    return runs


def _period_of(value: Optional[str]) -> Optional[str]:
    m = re.match(r"(\d{4})-(\d{2})(?:-(\d{2}))?", value or "")
    return m.group(0) if m else None


def material(engine, run_ids: list[str], *, approved_only: bool = False, group: Optional[str] = None) -> dict[str, Any]:
    """Facts, topics and reactions of the runs as checkable sentences, plus the run metrics."""

    from sqlalchemy import select

    from app.orchestration.models import research_issues
    from app.research.findings import FindingsRepository
    from app.research.metrics import MetricsService

    findings = FindingsRepository(engine)
    with engine.connect() as conn:
        issues = conn.execute(select(research_issues).where(research_issues.c.run_id.in_(run_ids))).mappings().all()
    keep = (lambda s: s == "APPROVED") if approved_only else (lambda s: s not in STATUS_SKIP)
    facts, topics, reactions, out_of_period = [], [], [], []
    from app.orchestration.repository import TaskRepository

    tasks = TaskRepository(engine)
    for issue in issues:
        cfg = tasks.run_config(issue["run_id"])["issue"]
        start, end = date.fromisoformat(cfg["start_date"]), date.fromisoformat(cfg["end_date"])
        for f in findings.current(issue["id"], "fact"):
            if not keep(f["status"]):
                continue
            p = f["payload"]
            text = p.get("fact") or " ".join(x for x in (p.get("date"), p.get("event")) if x)
            facts.append(Unit(text, f"{issue['name']} · {p.get('type', 'fact')} · {f['status']}", "fact"))
            day = _period_of(p.get("date"))
            if p.get("period") == "IN_PERIOD" and day and len(day) == 10 and not (start <= date.fromisoformat(day) <= end):
                out_of_period.append(text[:160])
        for t in findings.current(issue["id"], "topic"):
            if keep(t["status"]):
                p = t["payload"]
                topics.append(Unit(f"{p.get('topic', '')} — {p.get('summary', '')}", f"{issue['name']} · 논점", "topic"))
        for r in findings.current(issue["id"], "reaction"):
            if keep(r["status"]):
                p = r["payload"]
                reactions.append({"issue": issue["name"], "channel": p.get("channel"), "url": p.get("url"),
                                  "quote": p.get("quote", ""), "title": p.get("title", ""),
                                  "author": (p.get("label") or {}).get("author_type", "unlabeled"),
                                  "public": bool((p.get("label") or {}).get("public")), "status": r["status"]})
    metrics = MetricsService(engine).compute_runs(sorted(set(run_ids)), provisional=not approved_only, store=False,
                                                  name=group) if run_ids else {"channels": []}
    return {"facts": facts, "topics": topics, "reactions": reactions, "out_of_period": out_of_period,
            "metrics": metrics}


def score_material(card: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    reaction_units = [Unit(f"{r['title']} {r['quote']}", f"{r['issue']} · 반응 · {r['channel']}", "reaction")
                      for r in data["reactions"]]
    result = score_units(card, data["facts"], data["facts"] + data["topics"] + reaction_units)
    sourced = [r for r in data["reactions"] if r["url"]]
    channels = {c["channel"]: c for c in data["metrics"].get("channels", [])}
    result.update({
        "reactions": {"with_source": len(sourced), "public": sum(1 for r in sourced if r["public"]),
                      "by_author": dict(Counter(r["author"] for r in sourced)),
                      "channels": sorted({r["channel"] for r in sourced if r["channel"]})},
        "channels_covered": sorted(c for c, v in channels.items() if v.get("posts")),
        "channel_status": {c: {"status": v.get("status"), "posts": v.get("posts")} for c, v in channels.items()},
        "out_of_period": data["out_of_period"],
        "sources": {"non_news": sum(v.get("posts") or 0 for c, v in channels.items() if c != "NEWS"),
                    "total": data["metrics"].get("total_posts")},
    })
    checked = set()
    for rows in result["facts"].values():
        checked.update(r["text"] for r in rows)
    result["extras"] = [u.text[:200] for u in data["facts"] if u.text[:220] not in checked][:60]
    return result


# ------------------------------------------------------------------ scorecard
def _pct(x: Optional[float]) -> str:
    return "—" if x is None else f"{x * 100:.0f}%"


def scorecard_md(card: dict[str, Any], results: dict[str, dict[str, Any]]) -> str:
    names = list(results)
    head = "| 지표 | " + " | ".join(names) + " |\n| --- |" + " --- |" * len(names)
    rows = []

    def row(label, fn):
        rows.append(f"| {label} | " + " | ".join(fn(results[n]) for n in names) + " |")

    row("핵심 사실 재현율", lambda r: f"{r['fact_recall_core']['found']}/{r['fact_recall_core']['total']} ({_pct(r['fact_recall_core']['rate'])})")
    row("보조 사실 재현율", lambda r: f"{r['fact_recall_minor']['found']}/{r['fact_recall_minor']['total']} ({_pct(r['fact_recall_minor']['rate'])})")
    row("가중 사실 재현율", lambda r: _pct(r["fact_recall_weighted"]))
    row("논점 재현율", lambda r: f"{r['discussion_recall']['found']}/{r['discussion_recall']['total']} ({_pct(r['discussion_recall']['rate'])})")
    row("단계·사실 오류", lambda r: str(r["error_count"]))
    row("근거 있는 반응(보고서는 비언론 출처 URL)", lambda r: str(r["reactions"]["with_source"]))
    row("└ 시민 반응", lambda r: str(r["reactions"].get("public", "—")))
    row("자료가 확인된 채널", lambda r: ", ".join(CHANNEL_KO.get(c, c) for c in r["channels_covered"]) or "—")
    row("근거 없는 여론 서술", lambda r: f"{r['uncited_opinion']}/{r['opinion_sentences']} ({_pct(r['uncited_opinion_rate'])})"
        if "uncited_opinion" in r else "해당 없음")
    row("7월 목차 블록", lambda r: f"{sum(r['structure'].values())}/{len(r['structure'])}" if "structure" in r else "해당 없음")
    row("기간 밖 사실을 기간 내로 표기", lambda r: str(len(r["out_of_period"])) if "out_of_period" in r else "해당 없음")
    out = [f"# 평가표 — {card['name']}", "", f"기간 {card.get('period')} · 체크리스트 사실 {len(card['facts'])} · 논점 "
           f"{len(card['discussions'])} · 오류 패턴 {len(card['errors'])}", "", "## 요약", "", head, *rows, ""]

    out += ["## 사실 항목", "", "| ID | 중요도 | 사업 | 사실 | " + " | ".join(names) + " |",
            "| --- | --- | --- | --- |" + " --- |" * len(names)]
    for f in card["facts"]:
        out.append(f"| {f['id']} | {f.get('level', 'minor')} | {f.get('project', '')} | {f['text']} | "
                   + " | ".join("✓" if results[n]["facts"][f["id"]] else "–" for n in names) + " |")
    out += ["", "## 논점 항목", "", "| ID | 논점 | " + " | ".join(names) + " |", "| --- | --- |" + " --- |" * len(names)]
    for d in card["discussions"]:
        out.append(f"| {d['id']} | {d['label']} | " + " | ".join("✓" if results[n]["discussions"][d["id"]] else "–"
                                                             for n in names) + " |")
    out += ["", "## 오류 패턴", ""]
    for e in card["errors"]:
        found = {n: results[n]["errors"][e["id"]] for n in names if results[n]["errors"][e["id"]]}
        out.append(f"- **{e['id']}** {e['label']}: " + ("없음" if not found else "; ".join(
            f"{n} — “{x[0]['text'][:100]}”" for n, x in found.items())))
    out += ["", "## 매칭 근거 (사람 확인용)", ""]
    for n in names:
        out.append(f"### {n}")
        for kind, items in (("사실", card["facts"]), ("논점", card["discussions"])):
            table = results[n]["facts" if kind == "사실" else "discussions"]
            for item in items:
                for m in table[item["id"]][:1]:
                    out.append(f"- {item['id']} ({m['where']}): {m['text'][:160]}")
        if results[n].get("extras"):
            out += ["", f"**체크리스트 밖 사실 {len(results[n]['extras'])}건** (유효 발견이면 다음 체크리스트에 편입):"]
            out += [f"- {x}" for x in results[n]["extras"][:30]]
        if results[n].get("uncited_examples"):
            out += ["", "**출처 없는 여론 서술 예:**"] + [f"- {x}" for x in results[n]["uncited_examples"]]
        out.append("")
    return "\n".join(out)


def main(argv: Optional[list[str]] = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--card", type=Path, required=True)
    parser.add_argument("--run-id", action="append", default=[])
    parser.add_argument("--group", help="묶은 이슈 이름 (그 그룹의 사업별 최신 실행 전부)")
    parser.add_argument("--name", default="AIPORG", help="AIPORG 결과 열 이름")
    parser.add_argument("--report", action="append", default=[], help="이름=마크다운 경로 (반복)")
    parser.add_argument("--approved-only", action="store_true", help="검수 승인된 사실·논점·반응만")
    parser.add_argument("--out", type=Path, default=Path("output/eval"))
    args = parser.parse_args(argv)

    card = load_card(args.card)
    results: dict[str, dict[str, Any]] = {}
    for spec in args.report:
        name, _, path = spec.partition("=")
        if not path:
            raise SystemExit(f"--report는 이름=경로 형식: {spec}")
        results[name] = score_report(card, Path(path).read_text(encoding="utf-8"))
    if args.run_id or args.group:
        from dotenv import load_dotenv

        from app.research.pipeline import _repository

        load_dotenv()
        engine = _repository().engine
        run_ids = list(args.run_id) + (group_runs(engine, args.group) if args.group else [])
        data = material(engine, run_ids, approved_only=args.approved_only, group=args.group)
        results[args.name] = score_material(card, data)
    if not results:
        raise SystemExit("--report 또는 --run-id/--group 중 하나는 필요합니다")
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "scorecard.md").write_text(scorecard_md(card, results), encoding="utf-8")
    (args.out / "scorecard.json").write_text(json.dumps(results, ensure_ascii=False, indent=1, default=str),
                                             encoding="utf-8")
    print(f"평가표: {args.out / 'scorecard.md'}")


if __name__ == "__main__":
    main()
