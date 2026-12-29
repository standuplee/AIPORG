"""이슈별 단계 검수 화면: 검색 계획 → 채널별 수집 → 핵심 사실 → 논점 → 반응 → 집계.

Run: ./.venv/bin/streamlit run streamlit_app/issue_review.py --server.address 127.0.0.1 --server.port 8503
Reads and writes the research tables in the AIPORG database (DATABASE_URL, default aiporg2.db).
"""

import json
import os
import subprocess
import sys
import time
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Optional

import pandas as pd
import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.research.review_view as _review_view  # noqa: E402

if not hasattr(_review_view, "is_job_command"):  # a server started before an update keeps the old module; load the new one
    import importlib

    importlib.reload(_review_view)

from app.research.review_view import (  # noqa: E402
    AUTHOR_KO,
    SENTIMENT_KO,
    STEPS,
    IssueReview,
    month_groups,
    is_job_command,
    month_overview,
    paste_name,
    runs,
    supplement_links,
    theme_preview,
)

ROOT = Path(__file__).resolve().parents[1]
SUPPLEMENTS = ROOT / "output" / "research" / "supplements"

st.set_page_config(page_title="AIPORG 이슈 검수", layout="wide")
DECISIONS = ["미검토", "승인", "제외", "보류"]


@st.cache_resource
def repository():
    from dotenv import load_dotenv

    from app.research.pipeline import _repository

    load_dotenv()
    return _repository()


def engine():
    return repository().engine


def reviewer() -> str:
    return st.session_state.get("reviewer") or os.environ.get("USER", "검수자")


def edit_table(review: IssueReview, kind: str, rows: list[dict], editable: list[str], key: str,
               column_config: dict) -> None:
    if not rows:
        st.info("항목이 없습니다.")
        return
    frame = pd.DataFrame(rows)
    hidden = ["id", "version"]
    edited = st.data_editor(
        frame, key=key, hide_index=True, use_container_width=True,
        disabled=[c for c in frame.columns if c not in editable],
        column_order=[c for c in frame.columns if c not in hidden],
        column_config={"결정": st.column_config.SelectboxColumn("결정", options=DECISIONS, required=True),
                       "링크": st.column_config.LinkColumn("링크", display_text="열기"), **column_config})
    left, right = st.columns([1, 4])
    if left.button("변경 저장", key=f"{key}_save", type="primary"):
        counts = review.apply(kind, rows, edited.to_dict("records"), reviewer=reviewer())
        st.session_state["flash"] = "저장: " + (", ".join(f"{k} {v}건" for k, v in counts.items()) or "변경 없음")
        st.rerun()
    right.caption("결정·수정은 검수 기록으로 남고, 수정하면 새 버전이 만들어집니다. 파이프라인을 다시 돌려도 검수한 항목은 유지됩니다.")


def step_plan(review: IssueReview) -> None:
    plan = review.plan()
    issue = plan["issue"]
    c1, c2, c3 = st.columns(3)
    c1.metric("이슈", issue["issue"])
    c2.metric("분석 기간", f"{issue['start_date']} ~ {issue['end_date']}")
    c3.metric("지역", issue["region"])
    st.markdown("**보호어(반드시 포함되는 핵심어)**: " + (", ".join(plan["protected_terms"]) or "-"))
    st.subheader("조사 질문")
    st.dataframe(pd.DataFrame(plan["questions"]), hide_index=True, use_container_width=True)
    with st.expander(f"사실 조사 검색어 {len(plan['fact_queries'])}개"):
        st.write(", ".join(plan["fact_queries"]))
    st.subheader("여론 수집 질의")
    st.dataframe(pd.DataFrame(plan["opinion_queries"]), hide_index=True, use_container_width=True)
    if plan["open_tasks"]:
        st.subheader("사용자 조치가 필요한 작업")
        st.dataframe(pd.DataFrame(plan["open_tasks"]), hide_index=True, use_container_width=True)


def step_collection(review: IssueReview) -> None:
    data = review.collection_summary()
    m = data["metrics"]
    c1, c2, c3 = st.columns(3)
    c1.metric("기간 내 게시물", m["total_posts"])
    c2.metric("댓글", m["total_comments"])
    c3.metric("가져온 자료로 처음 확보", m["browser_contribution"])
    st.subheader("채널별 수집 상태")
    st.dataframe(pd.DataFrame([{
        "채널": c["channel"], "상태": c["status"], "게시물": c["posts"], "비중(%)": c["share"], "댓글": c["comments"],
        "날짜 미상(제외)": c["held_undated"], "검토한 검색 결과": c["reviewed_results"], "유효율": c["valid_rate"]}
        for c in m["channels"]]), hide_index=True, use_container_width=True)
    for limit in m["limits"]:
        st.caption(f"※ {limit}")
    st.subheader("여론 글 정제 판정 (채널 × 판정)")
    st.dataframe(pd.DataFrame(data["decisions"]), hide_index=True, use_container_width=True)
    docs = pd.DataFrame(data["documents"])
    if not docs.empty:
        f1, f2 = st.columns(2)
        channel = f1.selectbox("채널", ["전체", *sorted(docs["채널"].unique())])
        verdict = f2.selectbox("판정", ["전체", *sorted(docs["판정"].unique())])
        shown = docs[((docs["채널"] == channel) | (channel == "전체")) & ((docs["판정"] == verdict) | (verdict == "전체"))]
        st.dataframe(shown, hide_index=True, use_container_width=True,
                     column_config={"링크": st.column_config.LinkColumn("링크", display_text="열기")})
    supplement_panel(review)


def supplement_panel(review: IssueReview) -> None:
    """Supplement material for short channels: open searches in the browser, import what was found, rerun."""

    from app.research.imports import batch_id_for, import_into_run, parse_batch

    run_id = review.run_id
    st.subheader("보완 자료 가져오기")
    st.caption("이 화면을 Claude 앱 내장 브라우저에서 열면 아래 검색이 같은 브라우저 새 탭으로 열려 X 로그인을 그대로 씁니다"
               "(로그인은 처음 한 번 직접). 찾은 글은 import 형식(JSONL)으로 정리해 아래에 올립니다.")
    waiting = review.supplements()
    if waiting:
        st.dataframe(pd.DataFrame(waiting), hide_index=True, use_container_width=True)
    term = st.text_input("검색어", value=review.issue["issue"], key=f"sup_term_{run_id}")
    links = supplement_links(term, date.fromisoformat(review.issue["start_date"]),
                             date.fromisoformat(review.issue["end_date"]))
    st.dataframe(pd.DataFrame(links), hide_index=True, use_container_width=True,
                 column_config={"url": st.column_config.LinkColumn("열기", display_text="열기")})
    def bring_in(text: str, name: str, source: str, keep: Optional[Path] = None) -> None:
        try:
            rows = parse_batch(text)
            results = import_into_run(repository(), run_id, rows, batch_id=batch_id_for(run_id, Path(name).stem, text),
                                      source=source)
        except (ValueError, KeyError) as exc:  # bad JSON, or a batch id that belongs to another run
            st.error(f"가져오지 못함: {exc}")
            return
        if keep is not None:  # pasted material has no file of its own: keep one beside the other supplements
            keep.parent.mkdir(parents=True, exist_ok=True)
            keep.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
        counts = Counter(r["status"] for r in results)
        st.session_state["flash"] = f"{name}: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
        st.rerun()

    upload = st.file_uploader("수집 자료 (JSONL·JSON, 필수: platform·content_type·captured_at·collection_method·"
                              "external_id/url·text/title)", type=["jsonl", "json"], key=f"sup_file_{run_id}")
    if upload is not None and st.button("이 실행에 가져오기", key=f"sup_import_{run_id}"):
        bring_in(upload.getvalue().decode("utf-8"), upload.name, f"upload:{upload.name}")
    with st.expander("또는 JSONL 붙여넣기"):
        name = st.text_input("자료 이름 (output/research/supplements/<이름>.jsonl로 저장)", key=f"sup_name_{run_id}")
        pasted = st.text_area("JSONL", key=f"sup_paste_{run_id}", height=150)
        if st.button("붙여넣은 자료 가져오기", key=f"sup_paste_go_{run_id}", disabled=not (pasted.strip() and name.strip())):
            try:
                stem = paste_name(name)
            except ValueError as exc:
                st.error(str(exc))
            else:
                bring_in(pasted, stem, f"paste:{stem}", SUPPLEMENTS / f"{stem}.jsonl")
    job_panel(review)


def _job_dir(review: IssueReview) -> Path:
    return Path(review.config["out_dir"]) / "jobs"


def _running(pid_file: Path) -> bool:
    """Whether the job is still running. A finished job started by this server stays a zombie until reaped,
    and a zombie still answers kill(pid, 0) — so reap it first."""

    try:
        pid = int(pid_file.read_text())
    except (OSError, ValueError):
        return False
    try:
        done, _ = os.waitpid(pid, os.WNOHANG)
        if done == pid:
            return False  # it finished; now reaped
    except ChildProcessError:
        pass  # started by an earlier server process
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:  # after a server restart the number may belong to another process: only our own job command counts
        shown = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return True
    return is_job_command(shown)


def job_panel(review: IssueReview) -> None:
    """Background jobs for this run (one at a time): YouTube collection and/or `retry` + reaction rerun; log shown here."""

    from app.research.review_view import job_command

    run_id = review.run_id
    jobs = _job_dir(review)
    logs = sorted(jobs.glob(f"rerun-{run_id[:8]}-*.log")) if jobs.exists() else []
    pid_file = jobs / f"rerun-{run_id[:8]}.pid"
    running = pid_file.exists() and _running(pid_file)

    def start(cmd: str, what: str) -> None:
        jobs.mkdir(parents=True, exist_ok=True)
        log = jobs / f"rerun-{run_id[:8]}-{time.strftime('%Y%m%d-%H%M%S')}.log"
        with log.open("w", encoding="utf-8") as out:
            out.write(f"$ {cmd}\n")
            out.flush()
            proc = subprocess.Popen(["/bin/bash", "-c", cmd], cwd=ROOT, stdout=out, stderr=subprocess.STDOUT,
                                    start_new_session=True)
        pid_file.write_text(str(proc.pid))
        st.session_state["flash"] = f"{what} 시작함 (로그 {log})"
        st.rerun()

    st.markdown("**유튜브 영상·댓글 수집 → 다시 분석** — YouTube Data API(키: .env), 기간은 이 실행의 기간")
    with st.form(f"yt_{run_id}"):
        queries = st.text_area("검색어 (한 줄에 하나)", value=review.issue["issue"], key=f"yt_q_{run_id}")
        require = st.text_input("필수어 (쉼표로 구분, 제목·설명·태그에 하나 이상)", key=f"yt_r_{run_id}")
        if st.form_submit_button("유튜브 수집 후 다시 분석", disabled=running):
            try:
                cmd = job_command(sys.executable, run_id, youtube_queries=queries.splitlines(),
                                  youtube_require=require.split(","))
            except ValueError as exc:
                st.error(str(exc))
            else:
                start(cmd, "유튜브 수집·다시 분석")
    st.markdown("**가져온 뒤 다시 분석** — 보완 요청 확인(retry) → 반응 다시 분석(rerun reaction_candidates)")
    if st.button("다시 분석 시작", key=f"job_{run_id}", disabled=running):
        start(job_command(sys.executable, run_id), "다시 분석")
    if running:
        st.info("작업 중 — 새로고침하면 로그가 갱신됨")
    if logs:
        tail = logs[-1].read_text(encoding="utf-8", errors="replace").splitlines()[-30:]
        st.caption(f"최근 로그: {logs[-1]}")
        st.code("\n".join(tail) or "(아직 출력 없음)", language=None)


ADMIN_JOBS = ROOT / "output" / "research" / "jobs"


def admin_job(label: str, title: str, build) -> None:
    """A background job that is not tied to one run (tests, new runs): one at a time per label, log shown."""

    pid_file = ADMIN_JOBS / f"admin-{label}.pid"
    running = pid_file.exists() and _running(pid_file)
    logs = sorted(ADMIN_JOBS.glob(f"admin-{label}-*.log")) if ADMIN_JOBS.exists() else []
    if st.button(title, key=f"admin_{label}", disabled=running):
        try:
            cmd = build()
        except ValueError as exc:
            st.error(str(exc))
        else:
            ADMIN_JOBS.mkdir(parents=True, exist_ok=True)
            log = ADMIN_JOBS / f"admin-{label}-{time.strftime('%Y%m%d-%H%M%S')}.log"
            with log.open("w", encoding="utf-8") as out:
                out.write(f"$ {cmd}\n")
                out.flush()
                proc = subprocess.Popen(["/bin/bash", "-c", cmd], cwd=ROOT, stdout=out, stderr=subprocess.STDOUT,
                                        start_new_session=True)
            pid_file.write_text(str(proc.pid))
            st.session_state["flash"] = f"{title} 시작함 (로그 {log})"
            st.rerun()
    if running:
        st.info("실행 중 — 새로고침하면 로그가 갱신됨")
    if logs:
        tail = logs[-1].read_text(encoding="utf-8", errors="replace").splitlines()[-15:]
        st.caption(f"최근 로그: {logs[-1].name}")
        st.code("\n".join(tail) or "(아직 출력 없음)", language=None)


def step_facts(review: IssueReview) -> None:
    st.caption("보고서 '정책 추진 현황'의 재료입니다. 출처를 열어 날짜와 내용을 확인하세요. 날짜를 고치면 기간 판정이 바뀝니다.")
    edit_table(review, "fact", review.facts(), ["결정", "날짜"], "facts", {})


def step_topics(review: IssueReview) -> None:
    st.caption("보고서 '주요 논점과 관심도'의 재료입니다. 근거 문서 수가 관심도(★)가 됩니다.")
    edit_table(review, "topic", review.topics(), ["결정"], "topics", {})


def step_reactions(review: IssueReview) -> None:
    rows = review.reactions()
    if not rows:
        st.info("반응 후보가 없습니다.")
        return
    st.caption("여론 집계에는 '승인'한 반응만 쓰입니다. 시민 반응과 공식 발언(공공기관·정치인·단체·언론)을 구분하고 감성을 확인하세요.")
    f1, f2, f3, f4 = st.columns(4)
    channel = f1.selectbox("채널", ["전체", *sorted({r["채널"] for r in rows})])
    author = f2.selectbox("주체", ["전체", *AUTHOR_KO.values()])
    sentiment = f3.selectbox("감성", ["전체", *SENTIMENT_KO.values()])
    status = f4.selectbox("결정", ["전체", *DECISIONS], index=1)
    shown = [r for r in rows if (channel == "전체" or r["채널"] == channel) and (author == "전체" or r["주체"] == author)
             and (sentiment == "전체" or r["감성"] == sentiment) and (status == "전체" or r["결정"] == status)]
    page_size = 50
    pages = max(1, -(-len(shown) // page_size))
    page = st.number_input(f"페이지 (총 {len(shown)}건, {pages}쪽)", 1, pages, 1)
    chunk = shown[(page - 1) * page_size: page * page_size]
    edit_table(review, "reaction", chunk, ["결정", "주체", "감성"], f"reactions_{channel}_{author}_{sentiment}_{status}_{page}",
               {"주체": st.column_config.SelectboxColumn("주체", options=list(AUTHOR_KO.values()), required=True),
                "감성": st.column_config.SelectboxColumn("감성", options=list(SENTIMENT_KO.values()), required=True),
                "인용": st.column_config.TextColumn("인용", width="large")})
    with st.expander("대상별 감성 (현재 필터 기준)"):
        st.dataframe(pd.DataFrame(theme_preview(shown)), hide_index=True, use_container_width=True)


def step_metrics(review: IssueReview) -> None:
    from app.research.metrics import MetricsService

    provisional = st.toggle("검수 전 항목 포함(잠정)", value=False)
    m = MetricsService(review.engine).compute(review.run_id, provisional=provisional, store=False)
    st.subheader("주별 추이")
    if m["weekly"]:
        st.bar_chart(pd.DataFrame(m["weekly"]).set_index("week"))
    st.subheader("키워드 후보 (문서 수)")
    st.dataframe(pd.DataFrame(m["keywords"]), hide_index=True, use_container_width=True)
    st.subheader("논점 관심도")
    st.dataframe(pd.DataFrame(m["topics"]), hide_index=True, use_container_width=True)
    st.subheader("감성")
    s = m["sentiment"]
    st.dataframe(pd.DataFrame([{"구분": label, "표본": part["n"], **part["counts"], "판단": part["judgement"],
                                **{f"{k}(%)": v for k, v in part.get("ratios", {}).items()}}
                               for label, part in (("시민", s["public"]), ("이해관계자", s["stakeholder"]),
                                                   ("주체 미상", s["unknown_author"]))]),
                 hide_index=True, use_container_width=True)
    st.caption(f"반응 {s['reactions']}건 기준. 잠정이 꺼져 있으면 승인한 반응만 셉니다.")


def _llm(run_id: str):
    from app.research.llm_audit import LLMCallRepository, RecordingLLM
    from app.research.query_expansion import QwenQueryExpansionService

    return RecordingLLM(QwenQueryExpansionService(), LLMCallRepository(engine()), run_id=run_id, task_id=None,
                        stage="issue_output")


def step_output(review: IssueReview) -> None:
    from app.research.issue_output import gather

    output_panel(review.engine, review.run_id,
                 lambda include: gather(review.engine, review.run_id, include_pending=include), review.run_id)


def output_panel(eng, key: str, current_of, llm_run_id: str, prefix: str = "") -> None:
    """Issue output of one run, or of a group of runs (``key`` = run id or ``group_key``)."""

    import asyncio

    from app.research.issue_output import (
        IssueOutputRepository,
        build_issue_output,
        render_section_html,
    )
    from app.research.reporting import numbers_in, verify_text
    from app.research.pipeline import _repository

    store = IssueOutputRepository(eng)
    latest = store.latest(key)
    current = current_of(False)
    c1, c2, c3 = st.columns([2, 1, 1])
    include = c2.toggle("검수 전 항목 포함(미리보기)", value=False, help="미리보기는 확정할 수 없음", key=f"{prefix}include")
    number = c3.number_input("이슈 번호", 1, 8, int(latest["number"]) if latest else 1, key=f"{prefix}number")
    if latest:
        state = {"CONFIRMED": "확정", "DRAFT": "초안"}[latest["_status"]]
        stale = latest["_input_hash"] != current["input_hash"] and not latest.get("include_pending")
        c1.markdown(f"**v{latest['_version']} · {state}**" + (" · ⚠ 이후 검수가 바뀜, 다시 생성 필요" if stale else ""))
    else:
        c1.markdown("아직 생성하지 않음")
    st.caption(f"승인한 재료: 사실 {len(current['facts'])}건 · 논점 {len(current['topics'])}건 · 시민 반응 {len(current['public'])}건")
    if st.button("이슈 결과물 생성", type="primary" if not latest else "secondary", key=f"{prefix}generate"):
        with st.spinner("Qwen이 문단과 과제를 쓰는 중 (몇 분 걸릴 수 있음)…"):
            data = current_of(include)
            out = asyncio.run(build_issue_output(_llm(llm_run_id), data, number=int(number), cache=_repository()))
        store.save(key, out, editor=reviewer())
        st.session_state["flash"] = "생성함" + (f" — 검증 실패 {len(out['problems'])}건" if out["problems"] else "")
        st.rerun()
    if not latest:
        return
    out = latest
    if out.get("problems"):
        st.error("검증 실패: " + " / ".join(out["problems"]))
    if out.get("include_pending"):
        st.warning("검수 전 항목이 포함된 미리보기라 확정할 수 없음")
    with st.form(f"{prefix}edit_output"):
        subtitle = st.text_input(f"{out['title']} – 부제", out["subtitle"])
        texts = []
        for i, p in enumerate(out["paragraphs"]):
            texts.append(st.text_area(f"{p['label']} · 재료: {p['basis']}", p["text"], height=150, key=f"{prefix}p{i}"))
        tasks = st.data_editor(pd.DataFrame([{
            "핵심 과제": t["task"], "목적": t["subtitle"], "주요 내용": "\n".join(t["contents"]),
            "추진 현황": "\n".join(t["status"]), "관심도": "★" * (t["stars"] or 0), "온라인 반응": t["reaction"]
            + (f" ({t['reaction_note']})" if t.get("reaction_note") else ""),
            "근거": f"논점 문서 {t['basis']['topic_documents']} · 반응 {t['basis']['reactions']}"} for t in out["tasks"]]),
            hide_index=True, use_container_width=True, disabled=["추진 현황", "관심도", "온라인 반응", "근거"], key=f"{prefix}tasks_edit")
        source_line = st.text_input("자료 줄", out["source_line"])
        saved = st.form_submit_button("편집 저장")
    if saved:
        allowed = numbers_in(json.dumps([f["text"] for f in current["facts"]], ensure_ascii=False))
        ids = [s["id"] for s in out["sources"]]
        edited = {**{k: v for k, v in out.items() if not k.startswith("_")}, "subtitle": subtitle, "source_line": source_line}
        problems = []
        edited["paragraphs"] = []
        for p, text in zip(out["paragraphs"], texts):
            found = verify_text(text, allowed, ids) if not p["label"].startswith("문단 3") else []
            found = [x for x in found if not x.startswith("문체")]
            problems += [f"{p['label']}: {x}" for x in found]
            edited["paragraphs"].append({**p, "text": text, "problems": found})
        rows = tasks.to_dict("records")
        edited["tasks"] = [{**t, "task": r["핵심 과제"], "subtitle": r["목적"],
                            "contents": [x for x in str(r["주요 내용"]).split("\n") if x.strip()]}
                           for t, r in zip(out["tasks"], rows)]
        edited["problems"] = problems
        store.save(key, edited, editor=reviewer())
        st.session_state["flash"] = "편집 저장" + (f" — 검증 실패 {len(problems)}건" if problems else "")
        st.rerun()
    left, right = st.columns([1, 3])
    if left.button("이슈 확정", disabled=out["_status"] == "CONFIRMED", key=f"{prefix}confirm"):
        try:
            version = store.confirm(key, out["_version"], editor=reviewer())
            st.session_state["flash"] = f"v{version}로 확정함. 월간 보고서 조립에 이 버전이 쓰임"
        except ValueError as exc:
            st.session_state["flash"] = f"확정할 수 없음: {exc}"
        st.rerun()
    right.caption("확정 후 검수를 바꾸면 '다시 생성 필요'로 표시됨.")
    st.subheader("미리보기")
    st.html(render_section_html(out, section=f"2.{out['number']}"))


def month_page() -> None:
    st.header("월별 이슈")
    overview = month_overview(engine())
    if not overview:
        st.info("실행이 없습니다.")
        return
    month = st.selectbox("분석 월", list(overview))
    issues = overview[month]
    st.dataframe(pd.DataFrame([{
        "이슈": i["issue"], "실행": i["run_id"][:8], "기간": f"{i['start']}~{i['end']}",
        "사실 미검토": i["progress"].get("3", {}).get("미검토", "-"), "논점 미검토": i["progress"].get("4", {}).get("미검토", "-"),
        "반응 미검토": i["progress"].get("5", {}).get("미검토", "-"), "이슈 결과물": i["output"]} for i in issues]),
        hide_index=True, use_container_width=True)
    groups = month_groups(engine()).get(month, {})
    if groups:
        st.subheader("묶은 이슈")
        st.caption("여러 실행을 보고서의 한 이슈로 묶음(`pipeline start --group` 또는 `pipeline group`). 각 실행을 1~6단계까지 "
                   "검수한 뒤 여기서 묶음 결과물을 만든다. 같은 문서·같은 논점·같은 인용은 한 번만 셈.")
    for n, (group, members) in enumerate(sorted(groups.items())):
        with st.expander(f"{group} — 실행 {len(members)}개: " + ", ".join(m["issue"] for m in members)):
            if len(members) < 2:
                st.info("묶으려면 실행이 2개 이상 필요함.")
                continue
            from app.research.issue_output import gather_group, group_key

            ids = [m["run_id"] for m in members]
            try:
                output_panel(engine(), group_key(group),
                             lambda include, ids=ids, group=group: gather_group(engine(), ids, group, include_pending=include),
                             ids[0], prefix=f"g{n}_")
            except ValueError as exc:
                st.error(f"묶을 수 없음: {exc}")
    with st.expander("월간 보고서 생성"):
        from app.research.review_view import report_command

        title = st.text_input("제목", f"{month[:4]}년 {int(month[5:7])}월 충청남도 온라인 여론분석 보고서", key="rep_title")
        chosen = st.multiselect("묶은 이슈", sorted(groups), default=sorted(groups), key="rep_groups")
        grouped = {m["run_id"] for members in groups.values() for m in members}
        singles = {f"{i['issue']} · {i['run_id'][:8]}": i["run_id"] for i in issues if i["run_id"] not in grouped}
        picked = st.multiselect("개별 실행 (묶지 않은 이슈)", list(singles), key="rep_runs")
        out_dir = st.text_input("출력 폴더", f"output/report/{month}", key="rep_out")
        provisional = st.checkbox("검수 전 항목 포함 (DRAFT)", value=True, key="rep_prov")
        st.caption("Qwen이 서술·주제 이름·과제 표를 쓰고 숫자·표·차트는 코드가 만듦. 결과: report.md / report.html")
        admin_job("report", "보고서 생성", lambda: report_command(
            sys.executable, title=title, groups=chosen, run_ids=[singles[k] for k in picked], out=out_dir,
            provisional=provisional))
    with st.expander("새 이슈 실행"):
        from app.research.review_view import start_command

        name = st.text_input("이슈명 (짧은 고유 표현)", key="new_issue")
        run_name = st.text_input("실행 이름 (영문, 예: soc_all)", key="new_name")
        region = st.text_input("지역", "충청남도", key="new_region")
        start = st.text_input("시작일", f"{month}-01", key="new_start")
        end = st.text_input("종료일", "", key="new_end")
        group = st.text_input("묶을 이슈(선택, 예: SOC 확충)", key="new_group")
        facts_only = st.checkbox("사실 조사만 (여론·반응 없음 — 묶은 이슈 전체 사실용)", key="new_facts_only")
        st.caption("수집·분석은 오래 걸려서 백그라운드로 실행함. 끝나면 이 화면에서 이어서 검수.")
        admin_job("start", "실행 시작", lambda: start_command(
            sys.executable, name=run_name, region=region, issue=name, start=start, end=end, group=group,
            facts_only=facts_only))


PAGES = {"1": step_plan, "2": step_collection, "3": step_facts, "4": step_topics, "5": step_reactions, "6": step_metrics, "7": step_output}


def main() -> None:
    all_runs = runs(engine())
    if not all_runs:
        st.warning("실행이 없습니다. `python -m app.research.pipeline start …`로 이슈를 먼저 수집하세요.")
        return
    with st.sidebar:
        st.title("이슈 검수")
        st.text_input("검수자", key="reviewer", value=os.environ.get("USER", ""))
        with st.expander("관리"):
            from app.research.review_view import test_command

            admin_job("tests", "전체 테스트 실행", lambda: test_command(sys.executable))
        if st.toggle("월별 이슈 목록 보기", value=False):
            st.session_state["view"] = "month"
        else:
            st.session_state["view"] = "issue"
    if st.session_state["view"] == "month":
        month_page()
        return
    with st.sidebar:
        choice = st.selectbox("실행(이슈)", all_runs, format_func=lambda r: f"{r['issue']} · {r['start']}~{r['end']} · "
                                                                         f"{r['run_id'][:8]} ({r['created']})")
        review = IssueReview(engine(), choice["run_id"])
        progress = review.progress()

        def label(step):
            number, name, toc = step
            done = progress.get(number)
            badge = f" — 미검토 {done['미검토']}/{done['전체']}" if done else ""
            return f"{number}. {name}{badge}"

        step = st.radio("단계", STEPS, format_func=label)
        st.caption(f"보고서 목차: {step[2]}")
    number, name, _ = step
    st.header(f"{number}. {name} — {review.issue['issue']}")
    if st.session_state.get("flash"):
        st.success(st.session_state.pop("flash"))
    PAGES[number](review)


main()
