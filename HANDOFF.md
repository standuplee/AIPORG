# AIPORG 공통 작업 인계

최종 정리: 2026-11-29(구현 명세서 기준 변경 추가). 작업 시작 시 실제 파일과 `git status`를 확인하고 사용자의 최신 요청을 우선한다. 이 문서는 현재 상태 요약이며, 과거 5~23차 상세 기록은 [구현 계획의 이관 기록](docs/superpowers/plans/2026-09-08-aiporg2-implementation.md#2026-10-19-인계-문서에서-이관한-상세-작업-기록)에 있다.

## 현재 목표와 구현 방향

새 PRD 기준 재구성 작업은 `issue-driven-research-engine` 브랜치에서 진행한다. 기존 AIPORG 2.0 구현을 공통 기반으로 보유하며, 제품 요구사항의 기준은 저장소 루트 [PRD.md](PRD.md)다. 현재 첫 구현 단위는 Qwen으로 이슈별 조사 질문과 연결 검색어를 만드는 것이다. 기존 2.0의 마지막 기록된 전체 테스트 결과는 **431 passed**이며 이번 변경에서는 전체 테스트를 다시 실행하지 않았다.

제품 목표는 사용자가 대상·기간·핵심 이슈를 지정하고, 시스템이 이슈별 조사·근거 검증·공개 반응 분석·월간 종합을 수행하는 범용 Issue Research & Analysis Engine이다. 자동 이슈 발굴과 전수 여론 주장은 MVP 범위에서 제외한다.

PRD는 사용자 지정 이슈별 반복 조사, Fact와 Evidence의 추적성, Fact Research와 공개 검색 기반 Opinion Analysis 분리, 이슈별 결과의 월간 합성 및 출처 포함 보고서를 요구한다. 기존 월별 키워드 수집·분석, 서술 검수·승인, HWPX 시제품은 재사용 가능성을 조사할 기존 2.0 기능이며 PRD 전체 요구를 이미 충족한다는 뜻은 아니다. 기존 보고서 기준은 [7월 월간 보고서 요구사항](docs/aiporg2/monthly-keyword-report-requirements.md)이다.

## 보고서 서술: 학습 없이 고치기 (2026-12-29, 맥 전체 테스트 666 통과)

- 사용자 결정: 문단 쓰기만 학습(LoRA)하는 방법은 이후 검토. 먼저 학습 없이 수정.
- `reporting.prompt_echo(text, system)`: 지시문(STYLE·지시·재요청 문구)의 12자 이상 구절이 본문에 있으면 문제로 보고 "지시 사항은 본문에 옮겨 쓰지 않고 자료의 내용만 쓴다"를 붙여 한 번 다시 요청, 그래도 있으면 검증 실패 표시. `drop_filler`: "이상임." 같은 맺음 문단 제거.
- `QwenQueryExpansionService.chat(repeat_penalty=)` → Ollama options. 보고서 서술은 `REPEAT_PENALTY=1.15`(추출 단계는 기본값 유지).
- 이슈 서술을 한 번에 한 문단으로: 현황(5문장) / 논점(이해관계자 입장 포함, 4문장) / 시민 반응(주제·감성·표본, 4문장) / 종합(5문장), 채널 서술 두 문단 각 3문장. 기존 '논점·반응'을 둘로 나눔.
- 지시문 되풀이는 문체 보정(`report_style`, '~한다'→'~함') 전 원문에서 검사(`_section.tidy`).
- 네 번째 생성(23:12): 실패 0, 검증 문제 1(종합에 입력에 없는 숫자 120). 남은 품질 문제 → 사실 종합 `summary`가 SYNTH_PROMPT를 바꿔 쓴 문장이라 그대로 현황 입력·본문에 들어감 → `usable_summary`(표지어 "규칙에 따라"·"문서 발췌" 등 또는 SYNTH_PROMPT 8자 조각 3개 이상이면 버림), 서술 검사에 `prompt_overlap`(지시문 8자 조각 4개 이상)·표지어 추가. 반응 주제 프롬프트 예시('방제 실효성 불신')가 SOC 주제 이름으로 새어 나옴 → 일반형 예시('○○ 기대/우려/비판')로.
- 다섯 번째 생성: 지시문 검사를 넓혔더니 채널 서술·종합이 실패, 재요청문에 되풀이 문구를 인용해 모델이 그 문구를 다시 베낌. 핵심 요약은 비슷한 문단 8개로 반복. → `usable_summary`를 문장 단위로(문서·발췌·규칙·보고서 작성 같은 작업 설명 문장 제거, 남은 내용 30자 미만이면 버림), 묶음 보고서에도 정리된 요약만 넣음. 재요청문에서 되풀이 문구 인용 삭제. 되풀이가 일부 문장뿐이면 `strip_echo`로 그 문장만 잘라냄. `drop_repeats`(4자 조각 40% 이상 겹치는 문단 제거). 핵심 요약 입력에 기간 내 사실 8개(`key_facts`) 추가.
- 여섯 번째 생성: 실패 1(시민 반응에 입력에 없는 숫자 6 = 주제 수). 지시문을 한 단어 바꿔 베낀 줄('감성'→'감정')은 12자 앞머리 검사로 못 잡음 → 문장별 `prompt_overlap(문장, instruction) >= 3`도 되풀이로 봄. 서술 앞에 붙은 마크다운 제목 줄 제거. 시민 반응 입력에 `theme_count` 추가.
- 일곱 번째 생성: 시민 반응이 두 번 모두 STYLE 전체를 바꿔 씀(실패). → 재요청 뒤에도 되풀이면 되풀이 문장만 잘라 40자 이상 남으면 그걸 쓰고, 아니면 `reaction_fallback`(입력의 감성 비율·상위 주제 3개·표본 판단으로 코드가 쓰는 문단, 새 사실·숫자 없음)으로 대체하고 notes에 남김.
- 여덟 번째 생성: 잘라낸 뒤 남은 것이 느슨하게 바꿔 쓴 규칙 문장('길이는 900자를 넘기지 않음')이라 실패. → `echo_sentence`에 STYLE과 5자 조각 3개 이상·'주세요' 포함 조건 추가(이전 보고서 서술 문장에서 오탐 없음 확인).
- 보완 자료 붙여넣기(2026-12-29): 내장 브라우저는 파일 업로드 칸에 파일을 넣을 수 없음 → 검수 화면 '보완 자료 가져오기'에 'JSONL 붙여넣기'(자료 이름 + 본문) 추가, 가져오기 성공 시 `output/research/supplements/<이름>.jsonl`로 저장. 이름은 `review_view.paste_name`으로 정리(경로 불가). X 수집: 내장 브라우저 X 로그인 후 검색(최신·인기, since/until)과 글 페이지 답글. X 검색은 몇 분 쓰면 요청 제한("Something went wrong")이 걸리고 15분쯤 뒤 풀림. 답글은 페이지 스크립트 스크롤로는 안 불러와지고 탭 스크롤로 불러와짐.
- 월간 보고서 생성에 '개별 실행(묶지 않은 이슈)' 선택 추가(`report_command(run_ids=...)`) — 충남 공공기관 이전처럼 단독 이슈 보고서용. `_running`은 pid가 살아 있어도 `ps` 명령줄이 우리 작업(`-m app.research.`·`-m app.search.`·`-m pytest`)이 아니면 끝난 것으로 봄(서버 재시작 뒤 pid 재사용으로 버튼이 막히던 문제, `review_view.is_job_command`).
- 충남 공공기관 이전(run d72c5a3a) 첫 보고서: 핵심 요약이 "충남 공공기관 이전 관련 보고서" 한 줄, 현황에 작업 메모("F3과 F5를 합쳐서 서술함", "(출처: 입력 자료)"). → `drop_work_notes`(사실·주제 번호 F3/T2, '합쳐서 서술', '중복되므로', '입력 자료' 문장 제거), `_section(min_chars=…)`: 핵심 요약은 공백 뺀 80자 미만이면 한 번 다시 요청(막지는 않고 notes에 남김).
- 충남 공공기관 이전 보완(2026-12-30): X 글 24·답글 35, 커뮤니티 122(디시 103·펨코 17·클리앙 2, 내장 브라우저 사이트 검색), 유튜브 영상 99·댓글 1,204 → 반응 15 → 446건(reaction_candidates 76분). 보고서에서 채널 서술이 두 번 모두 STYLE을 베껴 실패 → `channel_fallback`(채널 표 수치만으로 코드가 쓰는 문단). 새 이슈 실행 때는 X·커뮤니티·유튜브 보완까지 같이 진행하는 것이 기본.
- `drop_repeats`를 문장 단위(4자 조각 60% 이상 겹치면 제거)로: 문단 단위 40%는 사업별 문단이 사업명·계획명을 공유해 SOC 핵심 요약이 한 문장만 남았음.
- 핵심 요약: 현재 프롬프트로 qwen이 두 번 다 한 문장만 씀(캐시에 그대로 저장돼 재생성해도 같음) → 다른 문제 없이 짧기만 하면 `summary_fallback`(입력 key_facts 3개+public_themes 3개로 코드가 쓰는 요약, 새 사실·숫자 없음)으로 대체하고 notes에 남김.
- 검수 화면 작업 실행기 `_running`: 끝난 자식 프로세스가 좀비로 남아 '실행 중'으로 보이던 문제 → `waitpid(WNOHANG)`로 회수 후 판정.
- 테스트 `test_research_reporting.py::test_prompt_echo_is_caught_and_asked_again_and_filler_dropped`, `test_qwen_query_expansion.py::test_chat_passes_repeat_penalty_only_when_asked`.

## 월간 보고서에 묶은 이슈를 한 이슈로 (2026-12-29, 맥 전체 테스트 663 통과)

- `reporting.build_group_context(engine, run_ids, name, provisional=, source_offset=)`: 그룹 실행들을 IssueContext 하나로 — 같은 문장·날짜 사실 1건(출처 합침, 앞에 `[사업명]`), 같은 이름 논점 1건(근거 합침, 관심도는 `compute_runs` 집계), 같은 인용·채널 반응 1건, 주제 표본이 한 사업에 치우치지 않게 사업별로 번갈아 배치, 사업별 사실 요약을 `[사업명]`으로 이어 붙임, 기간 다르면 ValueError. `issue["members"]`.
- CLI `--group "SOC 확충"`(반복, `evaluation.group_runs`로 사업별 최신 실행), `--run-id`는 선택이 됨.
- 검수 화면 월별 목록 '월간 보고서 생성'(`review_view.report_command`: 제목·묶은 이슈·출력 폴더 검사·인용, 기본 `--provisional`) → 백그라운드, 로그 `admin-report-*.log`.
- 테스트 `test_research_pipeline.py::test_monthly_report_group_context_merges_runs_into_one_issue`, `test_review_screen_report_command`.
- 첫 생성(12-29 22:16): 서술 4곳(핵심 요약·SOC 논점·반응·종합·채널별 대응)이 답 길이 상한에 걸려 JSON이 잘림(`EOF while parsing`). `SECTION_TOKENS` 900→1400, `LIST_TOKENS` 2500→3500, 잘리면 "더 짧게" 지시와 상한 2배로 한 번 더 요청(`ReportWriter._ask`). 테스트 `test_research_reporting.py::test_a_cut_off_answer_is_asked_again_shorter_with_more_room`. 맥 전체 664 통과. 재생성에서도 '논점·반응'이 상한 2배(8,035자)에서 잘림 — 입력은 작았고 모델이 반복하며 길게 씀 → STYLE에 길이 규칙(지시한 문단 수, 전체 900자 이내, 반복 금지) 추가.
- 세 번째 생성(12-29 22:37, `output/report/2026-11-12_soc`): 여전히 핵심 요약·SOC 논점·반응·채널 서술 실패. 잘린 답을 보면 **모델(qwen3:30b-a3b)이 시스템 지시문(STYLE·재요청 문구)을 text에 옮겨 쓰고 반복** — 시험 실행 `summary` 칸 문제와 같은 현상. 길이 문제가 아님. 성공 서술도 '~했습니다' 혼용, "이상임." 같은 군더더기, 근거 없는 "주민 반대 여론" 같은 문장이 있음. 사실 표는 사업별 실행과 전체 실행의 같은 사실이 표현만 달라 중복(정확히 같은 문장만 합쳐짐).
- 같은 체크리스트로 보고서끼리 채점: 핵심 사실 9/10 vs GPT 7/10, 보조 10/15 vs 11/15, 가중 80% vs 71%, 논점 8/9 vs 6/9, 오류 0 vs 0, 출처 없는 여론 서술 61% vs 78%, 출처 127(비언론 107) vs 12, 7월 목차 블록 7/8(Ⅰ 분석 개요 없음) vs 8/8.
- 다음: (1) 지시문 되풀이 감지(지시문 조각이 text에 있으면 재요청) (2) 묶음 사실 표의 유사 중복 병합 (3) 서술 단계 모델 비교(로컬 dense qwen3:32b vs API) (4) 보고서에 Ⅰ 분석 개요 블록.

## 묶은 이슈 전체 사실 조사: 사실 조사만 하는 실행 (2026-12-29, 맥 전체 테스트 661 통과)

- 근거: SOC 사전 채점에서 AIPORG 누락 사실은 전부 묶음 전체 보도에만 있는 것(20개 사업·33조 8,887억, 보령선 미반영, 완주~세종·태안~안성, 의왕~천안 3복선, 2027 국비 내역).
- `pipeline start --facts-only`(`start_issue_run(facts_only=True)`, 설정 JSON `facts_only`): plan → 사실 질문·수집 → `fact_synthesize` → 새 단계 `fact_findings`(종합된 핵심 사실·일정을 검수 대상으로 저장, `replace_kinds=("fact",)`). 여론 탐색·반응·코퍼스 파일 없음. `rerun --stage fact_synthesize`가 `fact_findings`도 다시 돌림.
- 같은 `--group`으로 묶으면 묶은 이슈 결과물·평가 채점에 구성원으로 들어감(사업명 = 그룹 이름, 사실 앞 `[SOC 확충]`).
- 테스트 `test_research_pipeline.py::test_facts_only_run_saves_facts_without_opinion_stages_and_joins_its_group`.
- 검수 화면 '새 이슈 실행'에서 백그라운드 시작 가능(`review_view.start_command`, 실행 이름 영문·날짜 검사), 사이드바 '관리 → 전체 테스트 실행'(`test_command`), 로그 `output/research/jobs/admin-*.log`.
- 실행 예: `caffeinate -i ./.venv/bin/python -m app.research.pipeline start --name soc_all --region 충청남도 --start 2026-11-01 --end 2026-12-25 --issue "SOC 확충" --group "SOC 확충" --facts-only`

## 실행기: 예약된 재시도를 기다리지 않고 종료하던 문제 (2026-12-29, 맥 전체 테스트 661 통과)

- 증상: 일시 오류(429, Ollama ReadTimeout) 뒤 "2초 뒤 재시도"가 예약됐는데 `run_until_idle`이 '처리할 작업 없음'으로 끝나 작업이 FAILED_RETRYABLE로 남음. 12-28 GTX-C(네이버 429), 12-29 서산공항(4개 동시 실행 중 Ollama 600초 시간 초과) 두 번 발생.
- 수정: `TaskRepository.next_retry_wait_ms()`(활성 실행의 가장 이른 재시도까지 남은 ms, 시도 소진·일시정지 제외), `Worker(sleep=)`와 `run_until_idle(wait_for_retries_s=)` — 준비된 작업이 없고 재시도가 그 안에 예정돼 있으면 기다렸다 이어서 처리. 기본값 0(기존 동작). 파이프라인 CLI(`_drain`)는 `RETRY_WAIT_S=900`.
- 테스트 `test_orchestration_worker.py`의 재시도 대기 2건.
- 참고: 동시 실행 4개는 Ollama 대기열로 요청이 600초를 넘을 수 있음 → 반응 재분석은 2개 이하로 돌리는 것이 안전.

## 검수 화면에서 유튜브 수집 → 다시 분석 실행 (2026-12-29, 맥 전체 테스트 661 통과)

- 사용자가 자리를 비운 동안 Claude가 터미널 대신 검수 화면(내장 브라우저, `localhost:8503` 열림 확인)으로 실행하도록 추가. 터미널은 computer use 정책상 입력 불가.
- `review_view.job_command(python, run_id, youtube_queries=, youtube_require=)`: 유튜브 수집(선택) → `retry` → `rerun --stage reaction_candidates`를 `&&`로 잇는 명령, 모든 값 shell 인용, run id 형식 검사, 유튜브 요청인데 검색어가 없으면 오류.
- `issue_review.job_panel`: '유튜브 수집 후 다시 분석' 폼(검색어 줄마다, 필수어 쉼표) + 기존 '다시 분석 시작' 버튼이 같은 실행기(`start`, 실행당 1개, 로그 첫 줄에 명령)를 씀. 오래 떠 있던 서버가 새 `review_view`를 못 읽는 문제 때문에 `job_command`가 없으면 모듈을 한 번 다시 읽음.
- 테스트 `test_research_pipeline.py::test_review_screen_job_command_quotes_every_value`.
- 12-29 실행(KST 18:52~): 유튜브 GTX-C 영상 76·댓글 432(508건), 충청내륙 45·451(496), 동서횡단 62·144(206), 서산공항 19·80(99) import 후 반응 재분석 4개 동시 진행. 보령~대전은 사용자가 앞서 영상 41·댓글 224 import.

## 커뮤니티 반응이 2차 검증에서 전부 탈락하던 문제 (2026-12-29, 맥 전체 테스트 661 통과)

- 증상: SOC 보령~대전(커뮤니티 6건)·서산공항(6건)이 보완 자료 import 후에도 반응 0건. 1차 판정은 REACTION(각 2·4건)이었으나 전부 `verification_rejected`.
- 원인: 2차 검증(VERIFY)은 1차가 뽑은 인용구와 제목만 봄. 1차가 "고속도로 만든다고 함" 같은 사실 부분을 인용하면 사실 서술로 탈락. 구어·인터넷 말투("40분컷", "어휴", "ㅋㅋ")에 대한 기준도 없었음.
- 수정(`app/search/opinion.py`): FILTER_PROMPT — 사실·평가가 섞이면 평가 부분을 인용, 구어·냉소·탄식·의문도 반응(비속어로 제외하지 않음). VERIFY_PROMPT — 채널과 context(제목·요약)를 함께 보고, 커뮤니티·블로그·카페·유튜브·X 글쓴이의 평가·냉소·의문은 시민 반응, 기사 제목만 옮긴 구절은 아님(예시 4개). 검증 입력에 `channel`·`context` 추가(스키마 변경 없음). 탈락 항목은 인용·이유를 INFO 로그로 남김(`logger` 신설).
- 테스트 `test_opinion_research.py::test_verifier_sees_channel_and_context_and_rejections_are_logged`.
- 다음: 맥 테스트 → SOC 5개 실행 `rerun --stage reaction_candidates`(프롬프트가 바뀌어 전부) → 평가표 재채점.

## 결과 평가지표·채점기 (2026-12-29, 맥 전체 테스트 661 통과)

- 목적: 로컬(Qwen) 결과가 기존 보고서(7~10월 수작업, 11~12월 GPT SOC 보고서)를 대신할 수 있는지 같은 기준으로 비교. 지표 정의 `docs/aiporg2/evaluation-rubric.md`(baseline v2 §8~9 원칙 계승: 정답지는 특정 보고서가 아니라 이슈별 확인 사실·논점 체크리스트, 추정치는 정답 아님, 근거 없으면 유보가 정답).
- 체크리스트 `docs/eval/2026-11-12_soc.yaml`: 사실 25(핵심 10·보조 15, origin 표시), 논점 9, 오류 패턴 4(서산공항 예타 통과 오기, 총사업비=확보예산 오인, 고속도로 착공 오기, GTX-C 5차 반영 오기).
- 채점기 `app/research/evaluation.py`(DB 읽기만, 웹 요청·LLM 없음): 필수어·숫자 정규화 매칭(공백·쉼표 무시, ㎞→km)과 매칭 문장 출력. 대상 두 가지를 같은 체크리스트로 — AIPORG 재료(`material`: 사실·논점·반응 최신 버전, EXCLUDED/SUPERSEDED 제외, `--approved-only`; 집계는 `compute_runs` 저장 없이) / 보고서 마크다운(`score_report`: 번호 장 안의 문장만 본문, [S..]가 붙은 문단·행 전체를 인용으로 인정, 표 머리행 제외, 출처 URL 채널 분류, 7월 목차 블록 존재).
- 지표: 핵심·보조·가중 사실 재현율, 논점 재현율, 오류 수, 근거 있는 반응(시민/이해관계자), 자료 확인 채널, 근거 없는 여론 서술 비율(보고서), 7월 목차 블록, 기간 밖 사실 표기, 체크리스트 밖 사실(추가 발견 후보).
- CLI `./.venv/bin/python -m app.research.evaluation --card docs/eval/2026-11-12_soc.yaml --group "SOC 확충" --report GPT=output/eval/soc/gpt_soc_2026-11-12.md --out output/eval/soc` → `scorecard.md/json`.
- 사전 채점(작업 환경, sqlite 직접 읽기, 검수 전 PENDING 포함): 핵심 사실 AIPORG 8/10 vs GPT 7/10, 보조 6/15 vs 11/15, 논점 7/9 vs 6/9, 오류 0 vs 0, 근거 있는 반응 13(시민 11) vs 비언론 출처 3, GPT 여론 서술의 78%가 출처 표기 없음. AIPORG 누락은 묶음 전체 사실(20개 사업·33조, 보령선, 완주~세종·태안~안성, 의왕~천안 3복선, 국비 내역) → 다음 작업 '묶은 이슈 전체 사실 조사'의 근거.
- 테스트: `tests_v2/unit/test_research_evaluation.py`(정규화·매칭·가중치·오류 패턴·보고서 문장/인용·채널 분류·재료 채점·카드 중복 id), `test_research_pipeline.py::test_evaluation_reads_run_material_without_writing`. 순수 함수 테스트는 작업 환경에서 통과 확인, 나머지는 맥에서.
- 남은 것: 10월(3개 이슈)·8·9월(8개 이슈) 체크리스트 작성(해당 월 재실행 필요), 우리 보고서 생성 후 같은 카드로 보고서 대 보고서 비교.

## 검수 화면 '보완 자료 가져오기' (2026-12-28, 맥 전체 테스트 통과)

- 사용자 결정: X·카페·커뮤니티 보완은 검수 화면(Streamlit)을 Claude 앱 내장 브라우저에서 열어 한 곳에서 이어서 한다(X 로그인은 내장 브라우저에서 사용자가 처음 한 번 직접).
- `issue_review.py` 2단계 아래 `supplement_panel`: 보완 요청 현황(`IssueReview.supplements()` — browser_supplement 작업별 상태·가져온 자료 수·사유), 검색어(기본 이슈명) → `review_view.supplement_links`(X 최신·인기 `since/until`, 다음·네이버 카페, 디시, 클리앙·펨코·루리웹·더쿠는 구글 `site: after: before:`; 끝 날짜+1일), JSONL·JSON 업로드 → `imports.parse_batch` + `import_into_run`(배치 id는 CLI와 같은 `batch_id_for`, 같은 파일 재전송은 duplicate).
- `job_panel`: '다시 분석 시작' 버튼이 `retry` → `rerun --stage reaction_candidates`를 백그라운드(`out_dir/jobs/rerun-<id8>-<시각>.log`, pid 파일로 실행 중 표시)로 돌리고 최근 로그 30줄 표시.
- `engine()`은 캐시된 `repository()`에서 가져옴. `imports.read_batch`는 `parse_batch`를 씀(동작 동일).
- 테스트: `test_supplement_panel_data_links_upload_and_status`. 확인할 것: 내장 브라우저가 맥의 `localhost:8503`을 여는지.

## 묶은 이슈: 여러 실행 → 보고서 한 이슈 (2026-12-28, 사용자 결정, 맥 전체 테스트 통과)

- 결정(사용자): SOC 확충처럼 여러 사업이 묶인 이슈는 사업별 run으로 수집하고 보고서에서는 한 이슈로 합친다. 이슈명은 짧은 고유 표현(여론 질의·관련성 판정이 이슈명을 그대로 쓰기 때문, 아래 유튜브 항목의 주의 참고).
- 묶음 정보는 run 설정 JSON의 `group` 키(새 테이블·컬럼 없음). `pipeline start --group "SOC 확충"`, 나중에 붙이거나 떼기 `pipeline group --run-id … --name "SOC 확충"`(빈 문자열이면 해제, `TaskRepository.set_run_group`, `run_group_set` 이벤트 기록).
- 집계 `MetricsService.compute_runs(run_ids, name=…)`: 기존 `compute(run_id)`는 이것의 run 1개 경우(동작 동일, 다만 같은 문서의 날짜 미상 중복 import는 이제 1건). 여러 run이면 같은 문서 1회(문서는 platform+정규화 URL로 전역 유일), 같은 이름의 논점은 문서 합집합, 같은 인용·채널 반응 1건, 각 run의 이슈명도 키워드에서 제외, 기간이 다르면 ValueError, 묶음 스냅샷은 저장하지 않음. 결과에 `members`.
- 결과물 `issue_output.gather_group(engine, run_ids, name)`: run별 승인 재료(`_material`)를 합쳐 번호를 다시 매김(같은 문장·날짜의 사실은 하나로, 출처 합침), 사실마다 `project`, 서술 프롬프트의 사실 앞에 `[사업명]`. 저장은 `research_issue_outputs.run_id`에 `group_key(name)`("g"+sha256 31자). 단일 run `gather`는 같은 내부 함수로 바꿨고 결과 동일.
- 화면: `issue_review.py`의 7단계 패널을 `output_panel(eng, key, current_of, llm_run_id, prefix)`로 분리하고, 월별 목록에 '묶은 이슈'(`review_view.month_groups`, 그룹별 각 이슈 최신 run) 펼침 패널 — 생성·편집·확정은 단일 이슈와 같다. 새 이슈 실행 안내 명령에 `--group` 입력 추가, `--max-questions 2` 제거.
- 변경: `app/research/metrics.py`, `app/research/issue_output.py`, `app/research/review_view.py`, `app/research/pipeline.py`, `app/orchestration/repository.py`, `streamlit_app/issue_review.py`, `tests_v2/unit/test_research_pipeline.py`(묶음 테스트 1건: 중복 문서·사실·인용 1회, members, group_key 저장, month_groups, 해제, 기간 불일치 오류). 검증: 맥 `.venv`에서 `pytest tests_v2 tests` 전체 통과(2026-12-28).

## 유튜브 수집 → run import (2026-12-28, 맥 전체 테스트 통과)

- 조사 파이프라인에는 유튜브 엔진이 없다(여론 엔진은 다음 블로그·카페, 네이버 블로그, 커뮤니티). 명세 §6(유튜브 1차 = Data API)에 맞춰 `app/research/collect/youtube.py`를 추가했다: run 기간(KST, 종료일 포함)으로 search.list → videos.list(50개씩) → commentThreads.list(최상위 댓글, 댓글 꺼짐·영상 없음은 건너뜀, 그 외 API 오류는 중단), 선택 필수어(`--require`, 제목·설명·태그에 하나라도) 필터, `youtube_api_items`로 import 행 생성 → `<out_dir>/imports/youtube-<hash>.jsonl` 저장 → 한 batch로 import(기간·식별·댓글 부모·멱등은 기존 import 계약 그대로). LLM 호출 없음. 사용 유닛 출력. CLI `./.venv/bin/python -m app.research.collect.youtube --run-id <id> --query … [--require …] [--pages 1] [--comment-pages 1]` 후 `pipeline rerun --stage reaction_candidates`.
- `app/research/imports.py`: CLI의 batch import 부분을 `import_into_run`·`print_import_summary`로 분리(동작 동일), 유튜브 CLI가 재사용.
- 검색어는 명시 입력만 받는다. run의 `opinion_plan` 질의는 이슈 문구 그대로라(아래 주의) 유튜브 검색어로 쓰기 어렵다.
- 주의(실측 2026-12-28, run `af4a40fc…`): 여론 질의(`build_queries`)와 관련성 판정(`key_terms`: 이슈 문구를 공백으로 나눈 토큰 중 하나라도 포함)이 이슈 문구를 그대로 쓴다. 이슈를 긴 문장("SOC 확충: 보령~대전 고속도로·충청내륙철도 등 …")으로 넣으면 질의가 문장 전체가 되고 '등'·'반영' 같은 토큰이 거의 모든 글과 일치해 관련성 필터가 사실상 꺼진다. 이슈명은 짧은 고유 표현으로 넣을 것. 여러 사업을 묶은 이슈(SOC)는 사업별 run이 현재 구조에 맞다 — 묶는 방식은 미결정.
- 변경: `app/research/collect/youtube.py`(신규), `app/research/imports.py`, `tests_v2/unit/test_research_youtube_collect.py`(기간 경계·필수어·중복 제거·댓글 페이지·댓글 꺼짐·오류·import 기간/부모 6건). 검증: 맥 `.venv`에서 `pytest tests_v2 tests` 전체 통과(2026-12-28).

## 로컬 Qwen 모델 설정 (2026-12-28, 맥미니 M6·32GB 이전)

- 조사 엔진의 모든 LLM 호출은 `QwenQueryExpansionService` 하나를 거친다(api·pipeline·events·reporting·runner·Streamlit 검수 화면 7곳). 모델과 Ollama 주소를 환경변수로 바꿀 수 있게 했다: `AIPORG2_QWEN_MODEL`(기본 `qwen3:8b`), `AIPORG2_OLLAMA_BASE_URL`(기본 `http://localhost:11434`). 우선순위는 생성자 인자 > 환경변수 > 기본값. 호출 지점·스키마·프롬프트는 바꾸지 않았다. `RecordingLLM`의 `model_id`에 실제 모델명이 기록되므로 모델을 바꾼 실행은 이전 결과와 섞어 비교하지 않는다(명세 §14 성능·정확도 비교는 별도 측정 필요).
- 변경: `app/research/query_expansion.py`, `tests_v2/unit/test_qwen_query_expansion.py`(기본값·환경변수·인자 우선 3건 추가), `.env.example`.
- 맥미니 설치: Python 3.15 가상환경에서는 scipy·scikit-learn 빌드가 실패하므로 3.12로 만든다. `requirements.txt`의 `lxml==6.1.1`이 `trafilatura==2.3.1`(lxml>=6.1.3 요구)과 충돌해 `lxml>=6.1.3,<7`로 완화했다. 최신 starlette의 TestClient가 `httpx2`를 요구해 `requirements-dev.txt`에 추가했다(fastapi는 `>=0.115`로만 지정돼 있어 설치 시점마다 starlette 버전이 달라짐).
- 검증: 미실행. 맥미니에 `.venv`와 `.env`가 아직 없고, Claude 작업 환경에서는 의존성 설치·Ollama 접속이 불가해 `py_compile`만 확인했다. 다음 행동: 맥미니에서 `.venv` 설치 → `.env` 복사 후 `AIPORG2_QWEN_MODEL` 지정 → `./.venv/bin/python -m pytest tests_v2/unit/test_qwen_query_expansion.py -q` → 전체 테스트 → 통과 시 커밋·푸시.

## 기준 변경: 구현 명세서 v1.0 (2026-11-29, 사용자 결정)

구현 기준은 [AIPORG 개발 에이전트 구현 명세서](docs/superpowers/specs/2026-11-29-aiporg-implementation-spec.md)다. 명세서와 충돌하는 이전 결정은 아래와 같이 명세서 기준으로 대체한다. 명세서 §19에 따라 사용자 데이터 삭제·전면 재작성은 하지 않고 기존 기능은 adapter로 연결한다.

- 스키마: 명세서 §12의 논리 스키마(runs, tasks, task_dependencies, search_pages, document_versions, discoveries, llm_results, reviews, events, assets 등)를 승인된 설계로 본다(AGENTS.md 1번의 '설계 승인' 충족). 마이그레이션과 제약조건은 구현 시 작성한다. 기존 2.0 테이블·Pydantic 모델 이름은 변경하지 않는다.
- 반복 탐색: 명세서 §8의 제한된 반복 루프(초기 max_rounds=3)를 V1에 포함한다. V1 구현 계획서(2026-11-17) 결정 6번 '반복 조사 루프 V1 제외'를 대체한다. 기존 `collect_corpus_adaptive`는 adapter로 재사용 검토.
- 채널: X(사용자 인증 세션)·인스타그램(사용자 캡처)·Chrome 확장 결과를 명세서 §6 import 계약(JSONL/JSON batch, 캡처 SHA256)으로 범위에 포함한다. README의 'X·인스타그램 범위 밖'을 대체한다. 실제 인증 연동은 mock·import 계약 완성 후 사용자 승인 시 진행.
- 실행 구조: 2.0의 단방향 WorkflowStateMachine과 '프로젝트당 수집 1회' 규칙은 건드리지 않고, 명세서 §13의 task/lease 기반 실행 계층을 조사 엔진(`app/research`) 쪽에 새로 둔다. 기존 `run_issue` 단계는 그 위의 task로 이전한다.
- 주별 추이: 명세서 §10 구간(KST 1~7/8~14/15~21/22~28/29~말일)을 따른다(`app/search/quant.py`의 월요일 시작 주 단위와 다름, 이전 대상).
- 현재 공백(점검 결과): 작업 큐·lease·재개 없음(`run_issue`는 전 단계 성공 시에만 파일 저장), 캐시 없음, 조사 결과가 DB가 아닌 `output/research/*.json`, import 계약 없음, API는 3개뿐, 10월 수집 스크립트(`scripts/adhoc/*_oct_*.py`)는 미커밋·파이프라인 밖.
- P0-A 완료(2026-12-01): `app/orchestration/`(cache.py: canonical JSON SHA-256 키 / models.py: 별도 metadata의 `research_runs`·`research_tasks`·`research_task_dependencies`·`research_events`·`research_llm_results`, 시간은 epoch ms / repository.py: 유일한 writer, SQLite `BEGIN IMMEDIATE`·WAL·busy_timeout, claim(준비 조건: PENDING·재시도 시각 지난 FAILED_RETRYABLE·lease 만료 RUNNING, 의존 작업 완료, run 일시정지 아님, 시도 소진 시 FAILED_FINAL), lease_token fencing, complete에 같은 트랜잭션 `writes` 콜백, fail/wait_user/requeue/pause/resume, LLM 결과 캐시 / worker.py: heartbeat 스레드, RetryableError·Retry-After·지수 backoff+jitter, WaitForUser) + 마이그레이션 `20261201_000004`. 2.0 `Base`에 등록하지 않아 기존 baseline 테스트는 영향 없음. 테스트: `tests_v2/unit/test_orchestration_cache.py`, `tests_v2/unit/test_orchestration_worker.py`(T01·T02·T03·T05, 의존·재시도·일시정지·사용자 대기·쓰기 롤백·캐시), `tests_v2/integration/test_orchestration_migration.py`. 검증(2026-12-01, 사용자 맥): 전체 `tests_v2 tests` **561 passed**(기존 Starlette httpx deprecation 경고 1건).
- run_issue → task 이전(2026-12-01): `app/research/pipeline.py`. 단계 plan → fact_question×질문 → fact_synthesize → opinion_collect → (community_dates) → reaction_candidates → save_outputs. 각 단계 결과는 `research_tasks.result_json`에 즉시 저장되고 다음 단계는 저장소에서 읽는다(메모리 전달 없음). plan 단계가 하위 task를 결과 저장과 같은 트랜잭션에서 만든다(`TaskRepository.enqueue_on`). 출력 파일은 tmp+fsync+rename으로 기록. `SearchResult`는 계산 필드 `result_id`를 빼고 저장(SchemaBase extra=forbid). 기존 `runner.run_issue`와 CLI는 그대로 둠. 새 CLI: `python -m app.research.pipeline start|resume|retry|status`. 저장소에 `enqueue_on`·`stage_results`·`run_config`·`tasks` 추가. 테스트 `tests_v2/unit/test_research_pipeline.py`(전체 실행 결과 파일, 종합 단계 실패 후 재시도 시 질문별 분석 재실행 없음, max_questions·커뮤니티 없음). 한계: 질문 단위가 가장 작은 체크포인트(검색 페이지·문서 단위는 P0-B), 시간 초과·연결 오류·429/5xx(requests·httpx)는 핸들러 래퍼가 RetryableError로 바꿔 최대 3회 backoff 재시도, 그 외 오류는 최종 실패(`retry`로 재실행). 첫 실측(2026-12-01, pine, max-questions 2): plan 단계에서 로컬 Ollama 600초 ReadTimeout으로 실패 — Ollama 상태 문제로 판단, 코드 결함 아님.
- 진행 로그(2026-12-01): worker가 작업마다 시작(▶, 시도 n/m)·완료(✔, 소요 초, 전체 완료/총수)·재시도(↻, 대기 초)·실패(✖)·사용자 대기(⏸)를 `app.orchestration.worker` 로거로 남긴다. 파이프라인 단계별 세부(질문별 검색어→결과→관련→본문 확보 수, 사실 종합 문서·사실 수, 여론 코퍼스·제외 사유, 커뮤니티 게시일, 반응 후보 수, 저장 경로)를 기록. CLI는 터미널과 `<out>/logs/run_<id>.log`(resume·retry 시 이어 쓰기)에 함께 남기고 `status`가 로그 경로를 표시. alembic `fileConfig`가 기존 로거를 끄므로 `configure_run_logging`이 `app*` 로거를 다시 켠다. DB `research_events` 기록은 그대로. 오케스트레이션 엔진이 `aiporg2.db`를 WAL로 열어 생기는 `-wal`/`-shm`을 `.gitignore`에 추가.
- 검증(2026-12-03, 사용자 맥): 전체 `tests_v2 tests` **568 passed**. 로그 테스트는 마이그레이션 테스트의 alembic `fileConfig`가 로거를 끄는 순서 문제로 1차 실패 → 테스트에서 로거를 다시 켜도록 수정.
- P0-B 페이지별 수집 저장(2026-12-03, 사용자 맥 전체 테스트 통과): 마이그레이션 `20261203_000005`(research_issues·queries·search_pages·documents·document_versions·discoveries, 같은 별도 metadata). `app/research/collect/`: `SearchPageCollector`(기존 네이버·다음 provider를 한 페이지씩 호출, 예외 대신 SUCCESS/ACCESS_REQUIRED/RATE_LIMITED/UNSUPPORTED/FAILED 상태 반환, Retry-After 보존), `RawStore`(내용 주소 파일, tmp→fsync→rename, 같은 내용은 같은 파일), `CollectionRepository`(질의 정규화 중복 방지, 페이지 저장은 수집 task의 complete와 같은 트랜잭션, 같은 페이지 재저장 무시, 문서는 정규화 URL당 1건·발견 경로는 질의별로 보존, 내용이 바뀌면 새 버전). 파이프라인: plan이 사실 검색어×`FACT_PLAN` 5개 엔진 조합마다 `collect_page` task를 만들고, `fact_question`은 API를 직접 부르지 않고 저장된 발견 결과를 기존 `search_fact`와 같은 순서·중복 제거로 읽는다. 일시 상태(RATE_LIMITED·FAILED)는 시도가 남으면 재시도, 소진되면 그 상태로 페이지를 기록하고 완료(한 채널 실패가 하위 단계를 막지 않음). 원본은 `<out>/raw/`. 한계: 사실 검색은 기존처럼 1페이지만(`max_pages=1`), 원본은 provider가 파싱한 항목+요청 파라미터(API 응답 그대로 아님), 여론 수집(`collect_corpus_adaptive`)은 아직 페이지 저장 미연결(P0-C에서 반복 탐색과 함께). 테스트 `tests_v2/unit/test_research_collect.py` 및 파이프라인 테스트 갱신.
- P0-C 정제·반복 탐색(2026-12-03, 사용자 맥 전체 테스트 통과): 마이그레이션 `20261203_000006`(`research_issue_documents` 판정 테이블, `research_search_pages.round`). `app/research/clean.py`(`FILTER_VERSION=clean-v1`, 순서: 기간 → 텍스트 부족·구조 노이즈 → 같은 이야기 중복(정규화 제목) → 광고·도배 → 관련성. 광고는 판매·연락처·가격·협찬 문구·반복 복제 중 2종 이상일 때만, 정책 내용이 있으면 REVIEW. 결정 ACCEPTED/HELD(날짜 미상, 정성 분석용·월간 분모 제외)/EXCLUDED/REVIEW와 사유·신호 저장). `app/research/explore.py`(채널별 검토 수·신규 유효·누적·기간 적합·관련·광고 비율·접근 문제 측정, 다음 라운드 계획: r1 깊은 페이지+기간어, r2 정책 용어+Qwen 생활어; 종료: 목표 도달·max_rounds·신규 수확률 미만·추가 질의 없음; 부족·접근 문제 채널은 보완 요청). 기본값은 명세 §8 예시(max_rounds 3, 채널별 target 10, min_new_yield 0.15) — 이전 자체 기준(이슈당 50건)을 대체. 파이프라인: `opinion_collect`(collect_corpus_adaptive 일괄 실행)를 `opinion_plan` → 여론 질의×엔진(블로그·카페·커뮤니티) `collect_page` → `opinion_assess:rN`(정제 판정 저장·측정·다음 라운드 task 생성 또는 종료) 루프로 교체. 종료 시 community_dates→reaction_candidates→save_outputs와 부족 채널별 `browser_supplement`(WAITING_USER, 보고서 생성은 막지 않음) 생성. 반응 후보 코퍼스는 ACCEPTED+HELD. 기존 `runner.run_issue`·`collect_corpus_adaptive`는 그대로 둠. 제거된 동작: 파생 질의 적합도(MIN_FIT) 미달 시 결과 전체 폐기 → 문서별 관련성 판정으로 대체. 테스트 `tests_v2/unit/test_research_clean.py`(T07 등), 파이프라인 테스트 갱신(라운드·보완 요청).
- P0-D import 계약(2026-12-04, 사용자 맥 전체 테스트 통과. 실데이터: 10월 YouTube CSV 378행 import 후 재선충분 307행 재import 시 전부 기존 문서에 병합 확인): 마이그레이션 `20261204_000007`(research_assets·import_batches·import_items, documents.parent_id, document_versions.meta_json). `app/research/imports.py`: `ImportItem`(필수 platform·content_type·captured_at·collection_method·external_id/url/evidence_asset_id 중 하나·text/title 중 하나), 플랫폼별 식별(뉴스·블로그·카페·커뮤니티=정규화 URL로 검색 API 문서와 같은 키, YouTube 영상 id·댓글 id, X status id, 인스타그램 shortcode, 캡처만 있으면 `*_capture`+identity_uncertain), 댓글 parent 연결, 기간 판정(KST, 시작 전 BACKGROUND·종료 후 AFTER_PERIOD·날짜 없음 UNKNOWN, 댓글은 자기 날짜 기준), batch_id+item_key 멱등(재전송은 duplicate), 행별 accepted/rejected(사유)/duplicate, 기존 문서와 합쳐지면 merged로 표시하고 발견 경로 유지(`discovery_paths`가 import 경로 포함). `AssetStore`(캡처 원본 SHA-256 내용 주소 저장). 변환기 `youtube_api_items`(Data API videos·commentThreads), `youtube_csv_items`(10월 adhoc CSV, 댓글 id가 없어 합성 키). CLI `python -m app.research.imports batch|asset|youtube-csv`. 파이프라인 `browser_supplement`는 해당 채널 import가 있으면 완료, 없으면 import 방법을 안내하며 WAITING_USER(`retry`로 재확인). 한계: import 문서는 아직 여론 코퍼스·반응 분석에 들어가지 않음(검색 결과 `SearchResult` 기반 흐름) → P0-E에서 문서 테이블 기반 반응 추출로 합칠 것. 보고서 재계산도 P1-B. Chrome 확장 실제 export 형식은 미확인(필드 매핑만 맞추면 됨). 테스트 `tests_v2/unit/test_research_imports.py`(T04·T05·T06·캡처·식별 규칙·변환기·자산), 파이프라인 보완 요청 완료 테스트.
- P0-E 검수 대상·검수 기록·LLM 호출 기록(2026-12-04, 사용자 맥 전체 **604 passed**): 사용자 결정(2026-12-04)으로 `SearchChannel`에 YOUTUBE·X·INSTAGRAM, `SearchProvider`에 IMPORT 값을 추가(AGENTS.md 1번 예외로 승인, 기존 값·이름·저장 JSON 호환). `replay.map_channel`은 YOUTUBE→VIDEO, X·INSTAGRAM→SOCIAL, corpus 출처 유형도 매핑. 마이그레이션 `20261204_000008`(research_facts·topics·reactions[엔티티 키별 버전, payload 해시, 상태 PENDING/APPROVED/EXCLUDED/HELD], research_evidence[문서·result_id·인용·인용 확인 여부], research_reviews[추가 전용 검수 기록: 결정·사유·검수자·버전·시각], research_llm_calls). `app/research/findings.py`: 같은 내용 재저장 무시·변경 시 새 버전, 반응 인용이 원문(저장된 문서 텍스트)에 없으면 EXCLUDED·승인 불가(T10), 검수 시 버전 불일치면 `ReviewConflict`(API 409), CLI `./.venv/bin/python -m app.research.findings list|decide`. `app/research/llm_audit.py`: 작업별 `RecordingLLM`이 모든 chat(expand 내부 포함)의 모델·시스템 프롬프트 해시·스키마·입력/출력 해시·소요·성공/오류를 기록. 파이프라인: 모든 LLM 호출을 기록 래퍼로, `reaction_candidates`가 import 자료(기간 내·날짜 미상, 문서당 1건)를 코퍼스에 합치고(`search_log`에 imports 행), 사실(핵심 사실·일정)·논점·반응을 근거 문서와 함께 같은 트랜잭션에 저장. 세션 JSON(기존 Streamlit 검수 화면)은 그대로 생성 — DB 검수와 JSON 검수의 동기화는 미구현(P1-B UI에서 DB 기준으로 통합). 테스트 `tests_v2/unit/test_research_findings.py`, 파이프라인 테스트 갱신.
- P0-F 반응 라벨·정량 집계(2026-12-05, 맥 테스트 대기): 10월 보고서처럼 시민 반응과 이해관계자 발언을 나누기 위해 `app/research/labels.py`(Qwen이 반응마다 작성 주체 public/official/politician/organization/media/unknown·대상·유형·입장·감성·근거 판정, 명시 없으면 unknown, 질문·요구만으로 부정 아님, 뉴스 인용은 주민이면 news_interview) → 반응 payload `label`에 저장, 답 못 받은 항목은 라벨 없음으로 둠. 사실·일정은 출처에 적힌 연·월(일)로 기간 판정(`period`: IN_PERIOD/BACKGROUND/AFTER_PERIOD, 연도 없으면 UNKNOWN). 마이그레이션 `20261205_000009`(research_metrics: run·범위·버전·잠정 여부·입력 해시·결과). `app/research/metrics.py`(LLM 없이 DB에서 계산): 채널별 유효 게시물(정제 ACCEPTED 여론 글·기간 내 사실 검색 뉴스·기간 내 import, 문서당 1건), 댓글 별도, 날짜 미상은 비율·추이 제외하고 건수만, 비율(분모 포함), 채널 수집 상태(미수집은 0건 아님), 주별 1~7/8~14/15~21/22~28/29~말일(KST), 실제 문서에 등장한 명사구 DF TOP20, 논점별 근거 문서 수·관심도 별 5단계, 감성은 시민/이해관계자 분리·검수 승인 반응만(--provisional이면 PENDING 포함)·0건 분석 불가·1~2건 판단 어려움·10건 미만 비율 미산출, 브라우저·수동 자료로 처음 확보한 문서 수, 한계 문구. CLI `./.venv/bin/python -m app.research.metrics --run-id <id> [--provisional]`. 테스트 `test_research_labels.py`, `test_research_metrics.py`, 파이프라인 종단 집계 테스트. 다음: P1-A 보고서 생성(10월 보고서 형식, 숫자는 metrics에서만).
- 기간 내 뉴스 보강(2026-12-05, 맥 테스트 대기): 12월에 10월 이슈를 돌리면 네이버 뉴스 API(기간 지정 불가)가 11~12월 기사로 채워져 387d 실행에서 뉴스 162건 중 10월 2건뿐이었음. `app/search/google_news.py`(구글 뉴스 공개 RSS, 질의에 `after:시작 before:종료+1일`, 비공식 형식·페이지 없음·최대 약 100건, 기사 id에 언론사 URL이 보이면 original_url로 풀어 네이버 기사와 같은 문서) → `SearchProvider.GOOGLE_NEWS`, `SearchService(google_news=...)`, 파이프라인 plan이 사실 질의마다 google/NEWS 질의(기간 포함, 30건) 추가. 집계는 뉴스 제목 정규화로 엔진 간 중복 1건 처리. 키워드에서 이슈명·보호어·지역명(약칭 포함)과 그 조각 제외. `pipeline rerun --stage reaction_candidates`(완료된 반응·저장 단계만 다시, `requeue(stages=)`). import 배치 id 기본값에 실행 id 포함, 다른 실행의 배치 id 재사용은 오류.
- P1-A 보고서 생성(2026-12-05, 맥 테스트 대기): `app/research/reporting.py`. 10월 보고서 구성(핵심 요약 → 이슈별 서술·핵심 사실([맥락] 표시)·논점 관심도·시민 반응 주제·이해관계자 입장(집계 제외)·감성 분포·긍정/부정 원인 → 채널별 언급량(수집 상태 포함)·주별 추이 → 키워드 TOP20(카테고리, 일반어 제외) → 정책 과제 표 → 채널별 대응 → 종합 시사점 → 출처 S번호 → 수집 한계). 숫자·표·차트(matplotlib)는 집계·검수 대상에서 코드로 생성, Qwen은 반응 주제 이름 짓기·배정(건수는 코드), 키워드 카테고리, 서술, 과제·대응 행 작성. 서술의 숫자는 그 호출 입력에 있는 숫자만, 출처는 있는 S id만 허용(T19), 실패 시 1회 재요청 후 표시하고 DRAFT. 잠정 집계 사용 시 DRAFT. HTML은 전부 escape(T20). 출처 id는 여러 이슈 실행을 합쳐도 겹치지 않음. CLI `./.venv/bin/python -m app.research.reporting --run-id … [--run-id …] --title … [--provisional] [--no-charts] [--out output/report]`. 집계 키워드 후보를 40개로 늘림(보고서가 일반어를 빼고 20개 표시). 테스트 `test_research_reporting.py`. 남은 것: 보고서 프롬프트만 바꿨을 때 보고서만 재생성(T15), 언론사명(현재 도메인), 전월 비교.
- P1-B 이슈 검수 화면·이슈 결과물(2026-12-06, 맥 테스트 대기): `streamlit_app/issue_review.py`(`--server.port 8503`) 1 검색 계획 → 2 채널별 수집 → 3 핵심 사실 → 4 논점 → 5 반응 → 6 집계 → 7 이슈 결과물, 월별 이슈 목록. 데이터 `app/research/review_view.py`. 검수는 `FindingsRepository.review`(결정)·`correct`(주체·감성·날짜 수정=새 버전+승인), 재실행 시 검수한 항목 유지(kept_reviewed). `app/research/events.py`: 기간 내 기사 전부에서 사건(날짜·내용·분류·인용·주체) 추출, 인용·숫자가 원문에 있는 것만, '10월 5일'은 기사 연도로, 같은 사건은 병합 → fact(type event) 검수 대상. CLI `./.venv/bin/python -m app.research.events --run-id …`(Qwen 기사당 1회, 캐시). `app/research/issue_output.py`: 승인 재료로 2.x 절 — 5문단(배경·규모 / 도정 대응 / 현장 여론 / 온라인 여론 / 종합·과제), 문단마다 자기 재료만, 8월 보고서 문체 예시, 문장 끝 ~함 정규화(`report_style`); 과제 표(추진 현황=연결 사실·날짜, ★=논점, 온라인 반응=배정 반응 비율로 코드가 산정, 3건 미만 판단 어려움); 자료 줄(언론사명·날짜). 버전 저장 `research_issue_outputs`(마이그레이션 `20261206_000010`), 검증 실패·미리보기는 확정 불가. 집계에 날짜별 뉴스 정점(news_peaks). 와이어프레임: Design 캔버스 'AIPORG 이슈 검수·월간 보고서 와이어프레임'. 다음: 월간 보고서 조립 화면, 검증 에이전트로 자동 승인(모델 선택 대기).
- 실행 버전 확인(2026-12-04): 실측 run `5905630a…`는 P0-B 이전 코드로 계획돼 남은 task 모양이 달라(`fact_question` payload에 queries 없음, 없어진 `opinion_collect` 단계) 새 코드로 재개 시 KeyError. `PIPELINE_VERSION=5`를 run 설정에 기록하고, 다른 버전이 계획한 run은 resume·retry를 시작 전에 거부하며 새 run을 안내하도록 함. 그래프·payload 모양을 바꾸면 이 값을 올릴 것.
- 첫 실측 완료(2026-12-04~05, run `387d10b6…`, 재선충 10월, max-questions 2): 1회 RAM 부족으로 맥이 꺼졌으나 `resume`으로 끊긴 `fact_question:RQ02`만 lease 만료 후 재실행되고 이어서 완료(118/120, 사용자 대기 2). RQ01 분석 19분(Qwen AssessmentBatch 53회, 평균 46초). 여론 탐색 r0·r1: BLOG 누적 유효 20, CAFE 12(r1 검토 200건 중 기간 적합 13%), COMMUNITY 유효 0·날짜 미상 48(웹검색 결과에 날짜 없음, community_dates로 4건만 날짜 확인), r1 신규 수확률 미달로 종료. 반응 후보: 코퍼스 54 → 관련 34 → 후보 12, 검수 대상 저장 사실 12·논점 6·반응 12. 세션·코퍼스(84건, 날짜 있음 32) 저장.
- 실측에서 고친 것: (1) `python -m` 실행 시 파이프라인 로거 이름이 `__main__`이라 alembic이 꺼 세부 로그가 빠짐 → 로거 이름 고정. (2) 여론 문서의 채널을 문서가 처음 저장될 때의 유형(사실 검색의 WEB 등)으로 세어 불필요한 WEB 보완 요청이 생김 → 문서를 찾은 여론 질의의 채널로 집계(`issue_documents`). 회귀 테스트 추가. (3) COMMUNITY는 게시일 확인이 평가 이후 단계라 평가 시점엔 전부 날짜 미상 — 순서 조정은 미결.
- 다음 행동: 테스트 통과 확인 → 커밋 → 검수 CLI로 반응 후보 확인 → P0-F(정량 집계, 고정 fixture와 일치).

## PRD 검토 및 현재 작업 상태 (2026-10-23)

- 새 브랜치에 루트 `PRD.md`를 두고 source of truth로 삼는다. 문서는 80개 절로 제품 경계, MVP 요구사항, 데이터/서비스/API 제안, 구현 단계, 수용 기준 및 Definition of Done을 정의한다. 원칙은 “사용자가 이슈를 정하고 AI가 조사”하는 것이며 자동 이슈 발굴이나 전수 SNS 수집은 MVP 범위가 아니다.
- Qwen 첫 연결: 로컬 Ollama의 `qwen3:8b`를 `/api/chat`으로 호출한다. 역할 프롬프트는 [prompts.py](app/research/query/prompts.py)의 `SYSTEM_PROMPT`다. `QueryExpansionResult` JSON Schema를 전달하고 조사 질문과 검색어를 각각 최대 10개로 제한하며 모든 질문이 하나 이상의 검색어에 연결되는지 검증한다. Qwen3의 느린 thinking 응답을 피하기 위해 `think: false`를 지정한다.
- 로컬 Swagger 확인: [api.py](app/research/api.py)에 `POST /query-expansion`을 추가했다. 기존 `IssueInput`을 요청 모델로 재사용하며 Swagger 예시에 `충청남도 / 2026-09-01~2026-09-30 / 삼성디스플레이 67조 투자`를 표시한다. 실행은 `./.venv/bin/uvicorn app.research.api:app --host 127.0.0.1 --port 8000`, 접속은 `http://127.0.0.1:8000/docs`다. Ollama 연결 실패나 생성 오류는 502로 반환한다.
- 이번 변경 파일: `app/research/api.py`, `requirements.txt`, `tests_v2/integration/test_query_expansion_api.py`, `HANDOFF.md`. 기존 미커밋된 PRD/Qwen 작업 파일은 함께 stage하지 않았다.
- 검증: API 통합 테스트 **1 passed**, Qwen 서비스 단위 테스트 **4 passed**, `git diff --check` 통과. Uvicorn을 로컬 실행하고 예시 JSON을 실제 Ollama `qwen3:8b`에 보내 HTTP 200 및 질문 10개·검색어 10개 응답을 확인한 뒤 서버를 종료했다. 테스트 환경에서 Starlette의 `httpx` 사용 deprecation 경고가 1건 나온다.
- Qwen 연결 단계 파일: `app/research/query_expansion.py`, `app/research/query/`, `app/schemas/research.py`, `tests_v2/unit/test_qwen_query_expansion.py`. 이 파일들은 이번 Swagger 변경 전에 작업 트리에 있던 상태다.
- 검증: 지정 단위 테스트 `tests_v2/unit/test_qwen_query_expansion.py` **4 passed** 및 `git diff --check` 통과. 설치된 `qwen3:8b`에 예시 이슈를 보내 실제 생성 결과 질문 10개·검색어 10개, 미연결 질문 0개를 확인했다(약 66초). 외부 API는 호출하지 않았다.
- Qwen 2단계 분리(2026-10-24): `expand()`는 Qwen #1(`ResearchPlan`: decomposition + 질문 11개, 검색어 없음) → Qwen #2(`QueryDraftSet`: 질문당 검색어 2~3개) 순으로 호출한다. 코드가 담당하는 부분: `protected_terms`(이슈 원문 토큰), `REGION_ALIASES` 충청남도/충남 변형 확장, 방향성 단어(`BIAS_TERMS`) 제거(CONCERN 제외), REACTION의 중립 검색어(`OPINION_CORPUS`) 생성. `SearchQuery.purpose`(자유 문자열)를 `search_purpose: SearchPurpose`(FACT_RESEARCH/OPINION_CORPUS/FRAME_DISCOVERY)로 교체. 질문 본문에 남는 "창출" 등은 제거하지 않았다. 단위 테스트·API 테스트 6 passed, 실제 qwen3:8b 2회 호출로 질문 11개/검색어 57개 확인.
- 검색 provider(2026-10-24): `app/search/`에 `SearchProviderBase`(search(query, channel, limit, sort="accuracy|recency")), Naver(NEWS/WEB/BLOG)·Daum(WEB/BLOG/CAFE) provider, `SearchService`(search_fact/search_opinion을 분리, 엔진 하나가 실패해도 나머지 반환하고 경고 로그), URL+정규화 제목 dedup을 추가했다. 키는 기존 `AIPORG2_*` 환경변수를 쓴다. `app/research/api.py`에 `GET /search/fact`, `/search/opinion`을 붙였다. 새 `SearchResult`는 `app/search/schemas.py`에 있어 `app/schemas/document.py`의 동명 모델과 다르다. 미구현: 검색 캐시, 기간 필터, Google provider(cx 없음, 403), 기사 본문 fetch. 단위 테스트 `tests_v2/unit/test_search_service.py`.
- 검색 결과 분석 V2(2026-10-24): 이슈 독립 구조. `IssueDecomposition`에 persons/dates/laws/projects 추가, `config/source_registry.yaml`(도메인→SourceType), `app/search/signals.py`(출처·숫자/날짜 언급·구조적 노이즈를 코드로 산출), `app/search/analyzer.py`(Research Question 기준 Qwen 0~3점 평가, 5건 배치, 누락 id 재요청, matched_terms/discovered_entities를 코드가 제목·스니펫 기준으로 정제). fetch 후보는 점수≥2이고 OUT_OF_PERIOD가 아닌 것(BACKGROUND 질문은 과거 자료 허용). 4개 이슈 회귀(삼성/공공기관 이전/석탄화력 특별법/폭염, 각 RQ01만, 6~7분): 삼성은 점수가 3에 쏠림(19/23), 나머지는 0~3으로 분산되고 나무위키·PDF 노이즈는 낮게 평가됨. 미검증: 같은 문서의 RQ별 점수 차이, 이슈 기간(삼성 외 8~9월은 가정). 다음: Article Fetcher.
- Fact Research V1(2026-10-25): 문서별 평가·claim 추출은 과하다고 판단해 삭제하고 `app/search/fetcher.py`(requests→trafilatura, JSON-LD/메타/time/본문 패턴 날짜 복구, `published_at_source` 기록), `app/search/html_meta.py`, `app/search/synthesizer.py`(공식 출처 우선 최대 8문서×3000자를 Qwen 한 번에 종합 → `FactResearchResult`: summary/key_facts/timeline/current_status/기관·인물·장소/uncertainties/missing_information, 사실당 근거 최대 2개)로 대체했다. Qwen 호출은 `num_ctx=24576`, 타임아웃 600초. 삼성 실측 127초, 요약·상태·출처 연결 합격 수준이나 timeline 날짜 누락, 2027년 2월 착공 누락, uncertainties에 일반 추측 1건 남음. 나머지 3개 이슈는 이전 설정(1500자)으로만 돌렸고 v2 미실행. 다음: Opinion Research. 검색 Analyzer V2는 더 튜닝하지 않는다.
- Opinion/Report V1(2026-10-25~26): 온라인 자료를 두 층으로 나눈다. (A) 논점(Discussion): 관련 글 전체(정책·기사 포함)에서 Qwen이 논점 이름을 제안하고, 코드가 논점 단어를 실제 포함한 글만 근거로 재산정(2건 미만·이슈 자체·80% 이상 중복·거의 모든 글이 언급하는 논점은 제거). 기대·우려를 말하지 못한다. (B) 반응(Reaction): 1차 Qwen 판정+근거 구절 → 코드가 인용 존재만 확인 → 2차 Qwen 확인 → 후보. 반응은 사람이 승인한 것만 ReactionTheme·여론 표정에 쓴다. 자동 승인 모드는 정밀도가 낮아(폭염 11건 중 1건, 석탄화력 12건 중 4~5건) 보고서에 쓰지 않는다. 검토 화면 `streamlit_app/opinion_review.py`(`./.venv/bin/streamlit run ...`, 세션 `output/research/session_*.json`): 1) 논점 후보(기본 선택, 해제 가능) 2) 반응 후보(기본 미검토, 전부 사용/제외 결정해야 분석 버튼 활성화). 보고서 `app/research/report.py`는 "주요 논점"과 "여론 표정"을 분리하고, 반응 0건이어도 논점 섹션은 채우며 시사점은 사실·논점 기반 관리 포인트만 쓴다. 석탄화력 논점은 경제 충격·고용 전환·재정 지원·정의로운 전환·통합본사·탈석탄 원칙 논란이 잡히고, 폭염은 쉼터 확대·기후살인 프레임·인명피해·AI·드론(취약계층은 누락), 삼성은 투자 규모·MOU·부동산·인프라가 잡힘. 미해결: 논점 요약이 "~했다는 내용을 다룬다" 꼴로 사실처럼 읽히는 경우가 있음, 반응 근거 구절이 사실 문장인 경우(석탄화력 성명서), 모든 판정이 로컬 qwen3:8b이며 실행마다 달라짐. 다음: 실제 검토 화면으로 세 이슈를 검토해 보고 반복해서 제외하는 유형이 보이면 후보 생성 개선.
- 반응 표본 단계 분리(2026-10-26): 반응 0건=논점 정상·'반응 부족'·톤 판단 없음, 1~2건=확인된 반응 원문 그대로 표시·톤 '판단 어려움'·시사점은 사실+논점 기반만, 3건 이상=테마·톤 분석. 채널별 특징은 채널 안의 글 3건 이상이 뒷받침하는 논점으로 구성(`ChannelInsight.discussion_topics`), 반응 방향은 반응 3건 이상일 때만 덧붙임. 다음: 세 이슈 처음부터 최종 회귀(검토 화면 거쳐 보고서 비교) 후 분석 V1 종료, 그다음 Streamlit 통합.
- 필수 흐름은 이슈별 검색 계획 → 검색 및 실제 문서 읽기 → Evidence에 연결된 Fact → 정보 공백 판단과 예산 내 반복 검색 → 공개 반응의 채널/대상/감성/프레임/이유 분석 → 이슈·월간 종합 및 출처 추적 가능한 보고서다. 검색 가능한 공개 콘텐츠를 전체 여론으로 표현하지 않고, snippet만으로 VERIFIED Fact를 만들지 않는다.
- 저장소의 사용자 지침을 계속 적용한다: 임의 schema 금지, 기존 Pydantic 모델 이름 유지, Repository 밖 DB write 금지, Collector의 LLM 호출 및 Analyzer의 웹 요청 금지, Writer의 신규 Fact 생성 금지, Evidence 없는 수치 금지. 각 모듈 변경에는 단위 테스트를 작성하고 통합 테스트 실패 시 다음 기능으로 넘어가지 않는다. PRD의 제안은 이 지침을 무효화하지 않는다.
- 기존 2.0은 Streamlit, SQLite/SQLAlchemy, Repository, Collector, Evidence/Fact, Analytics, Narrative 및 Report 기반을 갖고 있다. PRD §63·§75는 FastAPI/PostgreSQL을 제안하지만, PRD §77은 먼저 기존 구조와 관례를 조사하도록 한다. 이전 [설계 초안](docs/superpowers/specs/2026-10-23-issuescope-engine-design.md)은 FastAPI/PostgreSQL 도입을 배제하고 기존 UI/DB 재사용을 제안해 PRD와 충돌한다. 이 초안과 [구현 계획](docs/superpowers/plans/2026-10-23-issuescope-engine.md)은 구현 승인이나 최신 결정이 아니며, 구현 전 PRD 및 사용자 지침 기준으로 재검토·수정해야 한다.
- 기존 2.0의 `Issue`는 근거 기반 분석 그룹이다. 사용자 입력 Research Issue와 같은 개념이라고 간주하지 않는다. PRD 구현 시 기존 모델명과 저장/워크플로 경계를 확인하고, 구체 schema 변경은 사용자 지침을 만족하는 설계가 확정된 뒤에만 진행한다.
- 결정(2026-11-17, 사용자) — 기준 문서는 [V1 구현 계획서](docs/superpowers/plans/2026-11-17-aiporg-v1-implementation.md): V1은 SQLite+Stage Cache, Postgres/pgvector·워크플로 엔진은 향후 확장(시점은 안정화 후 확정). LLM은 로컬 Qwen 기본 + OpenAI·Gemini 활용 유지. 2.0 자산(Streamlit·Narrative 승인·HWPX) 유지. 다수 이슈 월간 종합은 V1 포함(Phase 4). 추가 확정: 반복 조사 루프 V1 제외, Fact Review 최소 기능 V1 포함, 워크플로 엔진 보류, Postgres는 V1 이후. AGENTS.md 1~9 유효, 새 schema는 설계 승인 후. 현재 순서: 세 이슈 검토 화면으로 Phase 2 종료 → Phase 3(키워드·정량).
- Fact Review 최소 기능(2026-11-17): `ReviewSession.fact_selected`("kf0"/"tl0" 위치 키, 기본 유지·해제 시 제외, 기존 세션은 전부 유지)와 `set_fact`/`reviewed_fact()`를 추가했다. 검토 화면 맨 위 '0. 핵심 사실'에서 사실·일정을 출처 링크와 함께 해제할 수 있고 분석 시 `reviewed_fact()`가 보고서에 쓰인다. 요약·현재 상태는 편집 불가(그대로 사용). 단위 테스트 추가, 연관 테스트 166 passed, 전체 `tests_v2`+`tests` 472 passed(2026-11-18). 다음: 사용자가 세 이슈를 검토 화면으로 검토 → Phase 2 종료 → Phase 3.
- Phase 3 키워드 분석 V1(2026-11-21): `app/search/opinion.py::refine_keywords`가 기존 `top_keywords`(문서 빈도) 후보 40개에 대해 Qwen에게 drop/merge/phrases만 짧게 답하게 하고(후보 전체를 다시 쓰게 하면 8B가 느리고 거르지 못함), 코드가 전부 재검증·재집계한다: 합치기는 공통 2글자 이상 표기만, 복원 구절은 논점 이름에 글자 그대로 있고 2건 이상 글에 나올 때만, 절차어는 `GENERIC_KEYWORDS`로 제거, 더 긴 키워드 안에서만 쓰이는 짧은 단어는 흡수(허용 2건, shortcut). `KeywordCount`에 `variants`·`topic_ids` 기본값 필드를 추가(기존 JSON 호환). Qwen 실패 시 일반 빈도로 폴백(경고 로그). `top_keywords` 동률 순서가 프로세스마다 달라지던 비결정성을 이름순으로 고정. 실측(로컬 qwen3:8b, 5~12초): 석탄화력은 정의로운 전환·대체산업·지역경제 등 목표 키워드가 올라오나 에너지·국가·결실 같은 약한 단어가 남고, 삼성은 5개로 과하게 줄며(drop이 실행마다 달라짐), 폭염은 안전·체계 등 일반어가 남는다. 집계는 제목+스니펫 기준이며 본문 기준이 아니다. 전체 테스트 475 passed. 남은 일: 키워드 품질 추가 판단(검토 화면에서 키워드 제외 기능 여부), 보고서 문구에 '수집 문서 기준' 표기, 이후 채널별 언급량·추이(정량).
- Phase 3 정량 분석 V1(2026-11-21): `app/search/quant.py`의 `build_quantitative`(LLM·웹 없음)가 관련 글(`discussion_posts`)을 채널별·일별·주별(월요일 시작, KST)로 센다. 게시일 없는 글은 추이에서 제외하고 별도 집계, 기간 밖 글도 별도 집계, 게시일 확인 글이 5건 미만이면 추이 문장을 만들지 않는다. `DiscussionPost.published_at`(선택)과 `OpinionResearchResult.quantitative`(선택)·`IssueReport.volume`(기본 빈 목록)을 추가해 기존 JSON은 그대로 열린다. 보고서에 '언급량 및 추이' 섹션과 '수집 문서 기준' 한계 문구가 들어간다. 증감률·전월 비교는 비교 기간 자료가 없어 만들지 않는다. 한계: 기존 세션 3개에는 게시일이 저장돼 있지 않아(전부 미확인) 새로 수집해야 추이가 보이며, 이 환경에서는 검색 API 키가 읽히지 않아 실제 블로그·카페의 게시일 확보 비율을 확인하지 못했다(Daum은 datetime, Naver 블로그는 postdate를 사용). 이슈 간 비교와 그래프 렌더링은 미구현. 다음: 키가 있는 환경에서 한 이슈를 새로 수집해 게시일 비율 확인.
- 월간 종합 설계·계획(2026-11-21, 사용자 승인): 7월 구성 유지, 방식 B(새 엔진 수집분을 2.0에 적재해 한 코퍼스에서 모든 수치), 문서 감성은 Qwen 분류+표본 검수. 설계 [월간 종합 설계](docs/superpowers/specs/2026-11-21-monthly-synthesis-design.md), 1단계 구현 계획 [코퍼스 적재·감성 분류·검수](docs/superpowers/plans/2026-11-21-monthly-corpus-ingest-and-sentiment.md)(Task 1~9 구현 완료, 2026-11-21). 확인된 사실: 2.0 Analytics는 `metadata["sentiment"]`만 세고, `upsert_clean`은 메타데이터를 병합하지 않고 덮어쓴다(읽어서 병합 후 저장). 프로젝트 4(지표·장 조립)와 5(시각 자료·HWPX)는 1단계 결과 후 별도 계획. 알려진 공백: 코퍼스를 만드는 end-to-end 실행기가 없고, 기존 세션 3개는 게시일이 없어 전부 보류 대상이다.
- 월간 종합 1단계 구현 완료(2026-11-21): `app/research/corpus.py`(IssueCorpus), `app/collectors/replay.py`(ReplayCollector·채널 매핑·게시일 없는 글 보류), `app/workflows/ingest_issue_corpora.py`(기존 MultiQuery 수집 워크플로로 적재, 이슈명=질의, 같은 이슈명 중복은 오류), `app/sentiment/document_classifier.py`(Qwen 문서 감성 분류+근거 구절 코드 확인, `metadata["sentiment"]`에 병합 저장, 검수 완료 문서는 덮어쓰지 않음), `app/sentiment/review.py`(이슈별 표본 min(전체, 40, max(20, 20%)), 동의/수정 기록), `streamlit_app/sentiment_review.py`와 콘솔 메뉴 '4-2. 감성 분류 검수'. 전체 `tests_v2`+`tests` 511 passed(가짜 Qwen 기준). 검증 못 한 것: 실제 Qwen 분류 품질과 속도, 코퍼스를 만드는 end-to-end 실행기(저장소에 없음, `build_corpus`의 호출처 없음), 기존 세션 3개는 게시일이 없어 전부 보류됨. 같은 프로젝트에 두 번 적재하면 수집 워크플로 상태 규칙 때문에 실패한다(새 월=새 프로젝트). 다음: 한 이슈를 새로 수집해 코퍼스 생성→적재→분류 품질 실측, 그다음 프로젝트 4(지표·장 조립)·5(시각 자료·HWPX) 계획.
- 코퍼스 실행기·적재 CLI(2026-11-21): `app/research/runner.py::run_issue`(계획→사실 검색·분석·본문 수집→종합→반응 수집·후보→검토 세션과 `corpus_<name>.json` 저장, 모든 단계 성공 후에만 파일 기록, `--max-questions`로 질문 수 제한)와 CLI `python -m app.research.runner --name ... --region ... --issue ... --start ... --end ...`, 저장한 코퍼스를 기존 프로젝트에 넣는 `python -m app.workflows.ingest_issue_corpora --project-id <UUID> corpus_*.json`(프로젝트는 콘솔 1단계에서 만든 CREATED 상태). 사실 쪽 코퍼스는 질문별 분석에서 점수 2 이상·기간 내인 모든 검색 결과(8건 종합 제한과 무관). 테스트는 단계를 가짜로 바꾼 배선 검증뿐이며 실제 검색·Qwen으로는 실행하지 못했다(이 환경에 검색 API 키가 읽히지 않음). 11개 질문 전체를 로컬 Qwen으로 분석하면 이슈당 매우 오래 걸릴 수 있어 처음엔 `--max-questions 2`로 시도할 것. 다음: 키가 있는 환경에서 한 이슈 실행→게시일 확보율과 감성 분류 품질 실측.
- 첫 실측(2026-11-22, 석탄화력, `--max-questions 2`): 1·2차 실행은 로컬 Ollama의 연결 끊김/HTTP 500으로 25~35분 뒤 실패해 `QwenQueryExpansionService.chat`에 최대 3회 재시도(연결 오류·5xx만, 600초 타임아웃은 제외)를 추가했다. 3차 실행 41분 성공: 코퍼스 77건(게시일 있음 34건, 사실 쪽 WEB 43건은 전부 게시일 없음). 적재 30건(고유 29), 보류: 게시일 없음 43·채널 미매핑 4. Qwen 감성 분류 3분: 긍정 17·부정 2·중립 3·혼재 2·미분류 5. 문제: 보도자료성 기사에 '법 통과=긍정'을 붙이고 근거 구절이 사실 문장이라, 이 비율은 여론 지표로 쓸 수 없다. 분류 기준(사실 보도는 중립, 입장·평가 표현이 있을 때만 긍정/부정) 재설계와 사람 검수 필요. 프로젝트 `fb581b25-…`가 aiporg2.db에 실측용으로 남아 있다.
- 감성 프롬프트 v2(2026-11-22, `doc-sentiment-v2`): 사실 보도는 평가 표현이 없으면 neutral, `evaluative` 필드가 false인 긍정·부정·혼재는 코드가 neutral로 내림. Qwen이 인용 문장을 `reason`에 넣고 `evidence`를 비우던 문제는 필드 순서·지시로 고침. 같은 29건 재실측: 긍정 10·부정 2·중립 13·혼재 0·미분류 4(v1은 17·2·3·2·5). 남은 문제: 긍정 10건 중 일부는 여전히 사실 문장('통과했다', '밝혔다')이 근거이고, 도지사·의원 본인의 자평(이해관계자 입장)이 긍정으로 잡힌다. 이는 '도민 여론'이 아니라 '행위자 입장'이라 출처 유형(행위자 vs 일반 이용자) 구분이 필요할 수 있어 설계 결정 대기. 검수 화면 표본 검수가 필요.
- 반응 수집 조건부 확장(2026-11-23, 사용자 승인: 목표 50건, "수집 수가 적은 경우에만 확장"): `app/search/opinion.py::collect_corpus_adaptive`. 기본 중립 질의로 모은 반응 글이 50건 미만일 때만 확장한다(최대 2라운드). 1라운드(LLM 없음): 기본 질의의 2~5쪽(`DEEP_PAGES`, provider `search(..., page)`: 다음 `page`·네이버 `start`) + 기간어("2026년 8월"). 2라운드: 사실 조사의 기관·장소 + Qwen 생활어(`LifeTerms`, 코드가 편향어·이슈어·길이 검증)를 이슈명에 붙인 질의. 질의별 적합률은 기간이 아니라 관련성(이슈어 포함·구조 노이즈 아님) 기준이며 파생 질의가 원본 5건 이상에서 0.3 미만이면 그 질의의 글을 버린다. 50건에 못 미쳐도 기준을 낮추지 않고 부족한 채로 보고한다. 질의별 수확량은 `IssueCorpus.search_log`에 저장. 실측(석탄화력, 8월): 12건 → 44건(블로그 38·카페 6), 기간 밖 463건 탈락. 대부분의 증가는 기본 질의의 깊은 페이지에서 나왔고(+22), Qwen 생활어는 3건 추가에 그쳤으며 이슈와 무관한 표현이 다수였다. 한계: 검색 API에 날짜 필터가 없어 과거 월은 원본 결과의 약 10~30%만 기간 안이다. 이 확장은 새 엔진의 블로그·카페(다음/네이버)만 대상이며 2.0의 커뮤니티 5곳(dcinside·clien·fmkorea·theqoo·ruliweb)은 새 엔진 코퍼스에 연결돼 있지 않다(별도 단계). 반복 재투입 루프(채택 문서 공출현 단어 되먹임)와 은어 역추출은 하지 않았다. 전체 528 passed.
- 커뮤니티 5곳 연결(2026-11-23): `app/search/community.py::CommunitySearch`가 2.0 `config/community.yaml`의 enabled·domains·search_hints·exclude_patterns를 그대로 재사용해 활성 사이트마다 네이버 웹검색(`질의 + 사이트 힌트`)으로 글을 찾고, 도메인에 맞는 결과만 새 채널 `SearchChannel.COMMUNITY`로 태그한다. 페이지는 가져오지 않고 제목·스니펫만 쓴다(그래서 robots·요청 간격 정책은 적용되지 않고 enabled·도메인·제외 패턴만 적용). `SearchService(..., community_policies=...)`를 주면 `search_opinion`에 포함되며 runner가 항상 넘긴다. `source_type`·`map_channel`(→ChannelType.COMMUNITY)·`corpus._OPINION_SOURCE`에 COMMUNITY 반영. 실측(석탄화력, 기본 질의): 사이트별 검색 결과 19~67건(dcinside·clien·ruliweb·fmkorea·theqoo), 기본 질의 수집에 5건 유입. 문제: 네이버 웹검색 결과에는 게시일이 없어 커뮤니티 글은 전부 '게시일 없음'이라 지금 상태로는 2.0 월간 적재에서 보류된다(기간 필터도 못 건다). 게시일을 얻으려면 페이지 본문을 가져와야 하며 이는 2.0 수집기의 robots·요청 제한을 지켜야 한다(미구현, 결정 필요). 네이버 웹검색이 동시 요청 시 간헐적으로 HTTPError(사이트별 실패는 건너뛰고 경고 로그). 전체 534 passed.
- 커뮤니티 게시일 확보(2026-11-24, 사용자: 월간 통계에도 필요): `app/search/community_dates.py::resolve_community_dates`가 게시일 없는 커뮤니티 검색 결과를 2.0 `CommunityCollector.fetch_post(url)`(신규 공개 메서드, `search()`와 같은 `_gated_fetch`: 활성 사이트·제외 패턴·URL 형태·robots.txt·사이트별 요청 간격·실행당 상한, fmkorea는 허용 게시판만)로 읽어 날짜를 채우고 기간 밖 글은 버린다. 사이트별 병렬·사이트 안 순차. 가져오지 못한 글(robots 거부·상한 소진·fmkorea 허용 범위 밖·실패)은 undated로 남아 월간 적재에서 보류된다(정성 분석에는 사용). runner가 `CommunityCollector`를 만들어 `run_issue(community=...)`로 넘기고 `search_log`에 `{"round":"community_dates","community","dated","out_of_period","undated"}` 행을 남긴다. 실측(석탄화력 8월, 사이트당 3건 13건): 9건 날짜 확인(전부 8월 밖 → 제외), 4건 undated(fmkorea 3·ruliweb 1). 즉 날짜는 얻지만 검색이 과거 글을 주로 돌려줘 기간 안 커뮤니티 글은 적다. 사이트별 상한(20~25건)과 3~6초 간격 때문에 실제 실행은 사이트당 수 분. 전체 543 passed.
- (구) 다음 행동: 생성된 검색어를 검색 provider에 전달하고, 수집 결과를 근거 기반 Fact pipeline에 연결한다. UI 연결과 반복 조사 루프는 아직 구현하지 않았다.
- PRD 검토 당시 이력: `PRD.md`를 새 브랜치에 복사하고 내용 일치 및 문서 diff를 확인했다. 당시에는 코드·schema·테스트 변경이 없었고 기능 구현도 시작하지 않았다.

## 1.0 정리

- 재생성 가능한 `output_live/`, `output_naver/`, `output_youtube/` 산출물과 사용되지 않던 커뮤니티·YouTube FastAPI 앱을 제거했다. FastAPI/Uvicorn도 의존성에서 삭제했다.
- README와 1.0 CLI 예시의 존재하지 않던 2026-03 fixture 경로를 2026-06 설정으로 수정했다.
- 새 `issue-driven-research-engine` branch는 이 기준에서 PRD 기능을 구현한다.

## 1.0 정리 검토 (2026-10-23)

- 사용처와 진입점을 확인했다. CLI·보고서·분석·수집 코드에는 테스트와 내부 연결이 있다. 설정·예제 데이터는 보존하고, 사용자 승인에 따라 재생성 가능한 `output_live/`, `output_naver/`, `output_youtube/` 결과물은 삭제했다.
- 저장소 내 호출자가 없던 커뮤니티 API와 YouTube 분석 API를 사용자 승인에 따라 삭제했다(`aiporg/api/`, `aiporg/youtube/api.py`). FastAPI/Uvicorn도 다른 코드에서 사용되지 않아 `requirements.txt`에서 제거했다.
- 2.0은 YouTube 영상·댓글 수집을 지원하고 공통 Analytics에서 채널/이슈/키워드 단위로 집계한다. 1.0의 YouTube 전용 토픽·감성·특이동향·요약 분석은 아직 포팅하지 않았다.
- README와 `aiporg/cli.py` 사용 예시가 저장소에 없는 `config/chungnam_202603.yaml`을 가리키던 오류를 실제 fixture 설정인 `config/chungnam_202606.yaml`로 고쳤다.
- 다음 후보: YouTube 전용 API 대신 2.0의 공통 수집·분석·UI에 영상 통계(조회·좋아요)와 영상/댓글을 구분한 이슈·감성 분석을 보강한다. 범위와 화면 설계는 구현 전 확정해야 한다.
- 변경 파일: `README.md`, `aiporg/cli.py`, `HANDOFF.md`, `aiporg/api/`, `aiporg/youtube/api.py`, `aiporg/youtube/__init__.py`, `requirements.txt`, 그리고 위의 세 `output_*` 디렉터리. 전체 테스트에서 API/CLI 관련 회귀를 함께 확인했다.

## 서술 보고서 레이아웃 정리 (2026-10-23)

- 이슈별 초안을 배경·경과 문장, 핵심 과제 표, 근거 출처, 해석 문장 순서로 보여준다. Gemini 응답은 `overview`/`closing` 두 영역으로 받고 문장마다 기존 근거 ID 검증을 유지한다. 템플릿 fallback은 실제 하위 쟁점 감성 건수만 요약한다.
- Narrative 버전에 `issue_id`를 저장해 선택한 이전 버전도 이슈 맥락과 함께 렌더링하며, 레거시 버전은 기존 글머리표 화면으로 표시한다. 온라인 반응 별점은 근거 없는 비율 산식을 만들지 않고 고정 감성 매핑을 쓴다.
- 변경에는 Narrative UI, schema, Gemini adapter, Repository, 단위·통합 테스트가 포함된다. 전체 `tests_v2` + `tests`: **431 passed**. 통합 Streamlit 검증은 임시 `XDG_CACHE_HOME`/`MPLCONFIGDIR` 지정으로 폰트 캐시 권한 문제를 피했다.

## 확정된 결정

- 사용자가 매월 입력한 키워드 목록만 검색어로 쓴다. 고정 지역·기관·인물 조사어는 추가하지 않는다.
- 댓글을 포함한다. 현재 네이버·유튜브 댓글 수집이 구현됐으며 analytics는 본문과 댓글을 분리 집계한다.
- LLM은 Narrative 계층에서 API로 호출한다. 현재 Gemini 어댑터의 기본 설정은 `gemini-2.5-flash`; UI는 키 부재·호출 실패 시 템플릿으로 대체한다. GPT·Claude 어댑터는 미구현이다.
- UI는 로컬 Streamlit이다. 서술·시각자료 수정 이력과 승인은 Repository를 통해 저장한다.
- 커뮤니티는 클리앙·디시인사이드·펨코·루리웹·더쿠이며 현재 `config/community.yaml`에서 모두 활성화되어 있다. robots.txt·요청 제한을 적용하고 펨코는 허용 게시판 범위로 제한한다. X·인스타그램은 현재 범위 밖이다.
- HWPX는 `python-hwpx==6.8.0`을 사용한다. 보고서 구성은 AIPORG에 두고 라이브러리 자체 수정이 필요하면 별도 fork로 전환한다. 로컬 clone 이력은 있지만 GitHub fork는 만들지 않았다.
- TOP10은 형태소 기반 빈도와 실제로 붙어 있는 명사류 구절 병합까지 구현한다. 동시출현 짝짓기와 카테고리 분류는 보류한다.
- 새 schema·workflow 상태를 임의로 추가하지 않는다. 추가 계약이 필요하면 설계 결정부터 한다.

## 현재 구현 상태

- 수집 → 정제·중복 제거 → Evidence → Fact/Issue → Analytics → 서술 생성·수정·승인 → 시각자료 승인 → Report 생성 → HWPX 시제품 다운로드가 UI에 연결됐다.
- 네이버·다음·유튜브·구글·커뮤니티 수집기, 키워드×채널 배치 workflow가 있다. 같은 프로젝트에서는 수집을 한 번만 실행하며 재수집은 새 프로젝트로 진행한다.
- 기사 본문은 `trafilatura`로 추출하고 transport에서 인코딩을 복구한다. `documents` PK는 `(project_id, id)`이며 같은 URL을 다른 프로젝트에서 저장할 수 있다(22차 migration).
- 이슈는 근거 문서의 수집 키워드 기준으로 그룹화한다. 통계는 canonical 문서와 문서 ID 근거를 사용한다. **문서/채널 단위 감성 집계**(AnalyticsService)는 여전히 기존 metadata 라벨만 세고 미지정은 미분류다 — 이건 안 바뀜. 비교기간 데이터가 없으면 증감률을 만들지 않는다.
- **통계 집계는 이제 별도 OS 프로세스에서 백그라운드로 실행된다**(`app/analytics/jobs.py::AnalyticsJobManager`, spawn 방식, 서버 프로세스당 1건, DB 파일 단위 `fcntl.flock`로 중복 실행 차단). Streamlit UI는 `st.json(snapshot.metrics)`로 전체 metrics를 더 이상 렌더링하지 않는다 — 실데이터에서 수 MB·최대 46,542 키워드로 브라우저 탭이 죽던 문제의 원인이었다(2026-10-19 기록). 대신 SQLite JSON1(`json_extract`/`json_each`)로 SQL에서 상한을 건 요약만 Python으로 가져온다(`AnalyticsRepository.get_latest_summary`, 상위 30개, 키 300자 상한). 문서 목록도 `DocumentRepository.list_canonical_page`로 50건씩 페이지네이션한다(body/metadata는 조회하지 않음).
- **이슈 세부(subissue) 단위 감성·입장은 이제 실제로 분류된다**(`app/sentiment/service.py`, 사전 기반, 네트워크·LLM 없음). 감성(긍정/부정/중립/혼재)과 입장(찬성/반대/중립/혼재/해당없음)은 서로 다른 축으로 별도 분류하며, 이전엔 전부 고정 NEUTRAL/NOT_APPLICABLE이었다. `NarrativeContext.positive_reasons`/`negative_reasons`도 이제 분류된 fact 요약으로 실제로 채워진다(최대 5개, 부족하면 있는 만큼만 — 채우려고 지어내지 않음).
- 서술은 프로젝트 단위 버전이다. 이슈를 달리 선택해 생성하면 같은 프로젝트의 새 버전으로 저장된다.
- 시각자료는 VIS-02 채널 비중·VIS-07 TOP10만 구현됐다. 표시 항목 편집·버전 저장·개별 승인을 지원한다.
- 최종 승인 서비스는 최신 서술과 필수 시각자료의 승인 여부를 확인한다. HWPX writer는 표지·목차·요약의 3쪽 구성 시제품이다. 전체 보고서·DOCX·Markdown writer는 아직 없다.

## 남은 제약과 다음 행동

1. **승인 당시 출력 버전 고정이 우선이다.** `app/report/approval.py`는 승인 시 Report를 만들지만 승인된 서술·시각자료 출력 버전 전체를 고정하지 않는다. `streamlit_app/console.py::page_output`은 최신 출력을 다시 읽으며 승인 후 수정본의 재승인을 재검사하지 않는다. 승인본 번들 계약과 출력 게이트를 정리하고 회귀 테스트를 추가해야 한다. 이번 검토에서는 발견·문서화만 했다.
2. HWPX 시제품을 실제 한컴에서 열어 쪽수·줄바꿈·표 넘침을 확인한다. 기존 자동 검증은 패키지/스키마 검증이며 실제 편집기 검증을 대체하지 않는다. 원본 HWPX·표지 사진·로고 확보 여부도 미결정이다.
3. 나머지 VIS 종류와 일반 표 편집, 원자료 변경에 따른 본문 갱신, 전체 월간 HWPX 조립, 동일 승인본 DOCX·Markdown을 구현한다.
4. 2.0 블로그 수집기 범위를 정한다. 구글 결과를 모두 NEWS로 분류하는 단순화, 댓글을 Evidence→Fact→Issue에도 포함하는 현재 동작, 공식 출처 목록/정책도 보완 대상이다. 현재 UI는 공식 출처 목록을 전달하지 않는다.
5. 비교기간 수집의 충분성, 사이트별 실제 수집 가능 범위, API 예산을 운영 시 확인한다. 설정의 활성화는 수집 완전성을 의미하지 않는다.
6. 복합어 TOP10의 동시출현 짝짓기·카테고리 분류는 별도 결정 전 구현하지 않는다. Document/Evidence의 세부 version lineage도 보류 상태다.
7. 감성/입장 분류는 작은 통제 어휘 사전 기반 baseline이다(1.0 `aiporg/analyze/sentiment.py` 포팅·확장). 1.0에 있는 LLM 배치 분류기(`aiporg/llm/sentiment_llm.py`, 사전 폴백 포함)는 아직 포팅하지 않았다 — 정확도를 높이려면 그게 다음 후보다. "주요 원인" 묶기는 지금 fact 단위 그대로이며, 참고 PDF처럼 여러 근거를 하나의 원인으로 요약하는 건 안 한다.

## 실행과 검증

Python 3.12 기반 `.venv`에 `requirements-dev.txt`를 설치하고 `.env.example`을 참고해 2.0 키를 설정한다. `.env` 내용을 인계 문서에 기록하지 않는다.

```bash
./.venv/bin/streamlit run streamlit_app/console.py --server.address 127.0.0.1
# 접속: http://127.0.0.1:8501

./.venv/bin/python -m pytest tests_v2 tests -q
```

앱이 시작 시 Alembic migration을 적용한다. 기본 DB는 `aiporg2.db`이고 환경변수 변경 후 프로세스를 재시작해야 한다. 상세 설치 명령은 [README](README.md#빠른-시작--streamlit-ui)에 있다.

2026-10-19 백그라운드 집계 변경 시점의 전체 테스트 결과는 **417 passed**였다. 이후 서술 보고서 레이아웃 작업에서 **431 passed**가 기록됐다. 이 수치는 모두 과거 실행 결과다.

## 직전 완료 작업: 통계 집계 백그라운드 실행 + 사이드바 진행 표시

- 사용자 요청: 통계 집계 시 브라우저 탭이 메모리 부족으로 종료·새로고침됨 → 백그라운드 실행 + 사이드바 진행 표시 요청. 복합 검색어가 모든 단어 포함 조건인지도 질문.
- 원인: `page_analytics`가 `IssuesToAnalyticsWorkflow.run()`을 Streamlit 프로세스 안에서 동기 실행하고 `st.json(snapshot.metrics)`로 전체 metrics를 렌더링했다. 실데이터 기준 metrics JSON이 3.8~8.1MB, 최대 46,542 키워드·124,774 근거 참조였다.
- [사전 합의된 설계](docs/superpowers/specs/2026-10-19-analytics-background-design.md)대로 구현: 새 schema/DB 테이블 없이 기존 repository/workflow만 사용(AGENTS.md 1·3 준수).
  - `app/repositories/sqlalchemy.py`: `SqlAlchemyAnalyticsRepository.get_latest_summary()`(SQLite `json_extract`/`json_each`로 SQL에서 상위 30개·300자 상한까지 걸러 반환, 전체 metrics 컬럼은 절대 SELECT하지 않음), `SqlAlchemyDocumentRepository.count_canonical()`/`list_canonical_page()`(50건 상한, body/metadata 미조회), `SqlAlchemyEvidenceRepository.count_by_project()`. 세 Repository 프로토콜에도 동일 시그니처 추가.
  - `app/analytics/jobs.py`(신규): `AnalyticsJobManager` — `multiprocessing`(spawn)로 집계 1건을 별도 프로세스에서 실행, 진행 상황은 throttled(0.2초)된 `Queue` IPC로 전달, 부모 프로세스 종료 감지로 좀비 방지, DB 파일 단위 `fcntl.flock`으로 다른 서버 프로세스와의 중복 실행도 차단. 작업자 프로세스는 자체 DB 세션을 만들며 ORM 세션이나 Streamlit 객체가 프로세스 경계를 넘지 않는다.
  - `streamlit_app/analytics_ui.py`(신규): 사이드바 진행 상태, 제한된 요약, 페이지네이션 문서 표 렌더링 — 순수 렌더 함수만 두고 폴링·제출은 `console.py`가 호출.
  - `streamlit_app/console.py::page_analytics`: "통계 집계 실행" 버튼이 `manager.submit()`으로 작업을 제출하고 즉시 반환(동기 대기 없음). `st.json(snapshot.metrics)` 전체 렌더링을 제거하고 `get_latest_summary()` 기반 요약으로 교체. 고유 문서 목록을 전수 조회에서 50건 페이지네이션으로 교체. `main()`에 `st.fragment(run_every=3)` 사이드바 상태 위젯 추가(페이지 이동·새로고침 후에도 같은 서버의 작업 상태 유지). "2. 수집 설정·실행"의 키워드 입력 캡션에 복합 검색어가 AND 조건을 보장하지 않는다는 안내를 추가(코드 확인: 각 줄 전체를 그대로 `query`/`q` 파라미터로 전달, AIPORG 자체의 전체-단어-포함 필터는 없음).
- 테스트: `tests_v2/unit/test_analytics_ui_queries.py`(bounded SQL 검증, 3건), `tests_v2/unit/test_analytics_jobs.py`(프로세스/IPC/락 머신 7건, 모듈 레벨 fake worker 필요 — spawn은 타겟을 import 참조로 pickle), `tests_v2/integration/test_analytics_jobs_integration.py`(실제 spawn 프로세스로 Alembic 마이그레이션된 임시 SQLite에 커밋/롤백 검증, 2건), `tests_v2/unit/test_analytics_ui.py`(`AppTest.from_function` 렌더 함수 7건 — 이 함수는 대상 함수의 소스만 재실행하고 모듈 전역(import, 상수)은 안 가져오므로, 테스트 래퍼가 자체적으로 import하도록 작성). 전체 `tests_v2`+`tests` **417 passed**(409 + 7 UI, 통계 집계 전용 테스트는 409건에 포함).
- 다음 행동(결정 필요 없으면 보류): 실제 브라우저에서 긴 집계를 돌려 사이드바 갱신 체감 확인(자동화 테스트는 UI 함수 단위까지만 검증했고 실제 브라우저 메모리 개선을 직접 재현하지는 않았다). `AnalyticsJobManager`는 서버 프로세스당 1건만 허용하므로 여러 프로젝트를 동시에 집계할 수 없다 — 필요해지면 재설계 대상.

## 이전 검토: 사용자 지정 이슈 기반 조사 엔진 (2026-10-20)

- 최신 목표: 사용자가 기간·지역·핵심 이슈를 정하고 AI가 이슈별 검색 확장·반복 조사·검증·공개 반응 분석·월간 종합을 수행한다. 자동 이슈 발견·전체 뉴스 클러스터링·이슈 중요도 선정은 현재 목표에서 제외하며 이전 검토의 해당 우선순위는 철회한다.
- 완료: Issue Research / Opinion Analysis / Report Synthesis 기준으로 현행 2.0 코드를 정적 비교했다. 기존 검색어별 이슈 구성이 출발점에는 가깝지만, 확장 검색어 여러 개를 원래 사용자 이슈에 연결하는 계약이 필요하다.
- 부족한 기능: 쿼리 생성 LLM·미확인 정보 판별·반복 수집·조사 종료 예산이 없다. workflow는 일방향이며 프로젝트 수집은 한 번만 실행한다. Fact는 앞 500자 근거의 첫 문장·기사 발행일에 의존하고 검증은 출처 수/공식 여부 중심이다. 반응 대상·프레임·이유 분석, 여러 이슈의 월간 종합, 승인본 고정도 보완 대상이다.
- 결정/다음 행동: 구현 착수 아님. 이슈↔검색어 연결과 한 이슈의 제한된 반복 조사부터 설계할 것을 권한다. 기존 Collector·Repository·본문 추출·승인 UI는 재사용한다. 기존 ‘입력 검색어만 사용’은 현행 구현이며 최신 목표는 사용자 지정 이슈 안에서 확장하는 방식이다. LLM을 Narrative에만 두던 배치도 설계 대상이지만 Collector LLM 호출·Analyzer 웹 요청 금지는 유지한다. 새 schema/상태는 임의 추가하지 않는다.
- 변경/검증/막힌 점: 이번 변경은 `HANDOFF.md`뿐이다. 기존 미커밋 구현은 유지했다. 테스트·실수집·외부 사실확인은 수행하지 않았고 기존 417 passed는 이번 검증 결과가 아니다.

## 기능 완료 시 커밋·푸시 규칙
- 기능 단위의 구현과 필요한 테스트가 완료되면 `HANDOFF.md`를 최신 상태로 갱신한 뒤 해당 기능의 변경만 선별하여 커밋하고 원격 브랜치에 푸시한다.
- 커밋 전 `git status`와 diff를 확인한다. 다른 작업자의 변경, 무관한 파일, 비밀값은 포함하지 않는다. 테스트가 실패하거나 기능이 미완성이면 완료 커밋으로 처리하지 않고 상태를 `HANDOFF.md`에 기록한다.
- 커밋 메시지는 `<type>(scope): <subject>` 형식을 사용한다. `scope`는 변경 영역을 나타내며 필요 없으면 생략할 수 있다. 제목은 변경 내용을 짧고 구체적으로 설명한다.
- 타입은 `feat`, `fix`, `docs`, `style`, `refactor`, `test`, `chore` 중 변경 성격에 맞게 선택한다. 설명이 필요한 경우에만 본문을 쓰고, 관련 이슈가 있을 때만 푸터를 쓴다.
- 커밋 메시지에 `commit by Claude`, `Co-authored-by`, 도구 이름, 자동 생성 문구를 넣지 않는다. 변경 내용에 필요한 메시지만 작성한다.
- 푸시가 실패하면 강제 푸시하지 않는다. 실패 원인과 커밋 상태를 `HANDOFF.md`에 기록하고 충돌을 확인한다.
