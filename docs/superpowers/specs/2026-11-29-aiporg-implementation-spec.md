# AIPORG — 개발 에이전트 구현 명세서

버전 1.0 | 2026-11-29 | 한국어 월간 도정 여론 조사 및 보고서 자동화

## 1. 목적과 범위

10월 충남 재선충병, 발전공기업 통합본사 유치, 공공기관 2차 이전·내포신도시 조사 경험을 재현한다. 실제 수행: 뉴스 검색 및 원문 조사, 이해관계자·생활어 확장, 광고·도배성 자료 선별, YouTube API 부족 시 Chrome 확장 탐색 병행, X 사용자 로그인 후 Work 탐색, Instagram 사용자 캡처 분석, 기간 확인, 정성 분석 및 보고서 수정. 원본 수집 로그와 정확한 건수는 미확보 상태이며 기존 분포 추정치는 정답 데이터가 아니다. 이하 기술 명세는 신규 구현 제안이며 기존 저장소를 검사한 결과가 아니다.

V1은 사용자 지정 이슈를 대상으로 한다. 자동 이슈 순위 발굴, 전체 인터넷 언급량 추정, 무제한 자율 검색, 분산 클러스터는 제외한다. last30days-skill은 선택적 어댑터 후보이며 설치·인증·과거 기간·한국어 검색·원문 반환을 검증한 기능만 재사용한다. 플랫폼 약관 및 접근 권한을 준수하며 인증 우회는 금지한다.

## 2. 아키텍처 및 기술 결정

권장 초기 스택: Python 3.12, FastAPI, Pydantic, SQLite WAL, 독립 Python worker, Ollama/Qwen, 선택적 외부 LLM, Streamlit 또는 기존 UI, pandas, Jinja2, matplotlib. 기존 프로젝트가 있다면 먼저 스키마와 실행 흐름을 조사하고 호환 계층을 만든다. 프레임워크 교체는 필수가 아니다.

```text
UI → FastAPI → SQLite durable job queue → Worker
                  ↑                         ↓
           검수 / 재개             검색 계획 → 수집 어댑터
                  ↑                         ↓
           보고서 / 통계 ← 분석 ← 정제 ← 원본 저장
```

모듈: domain(스키마/규칙), storage(트랜잭션/마이그레이션), orchestration(작업/복구), collectors(채널별), research(질의/반복), processing(정제), analysis(사실/논점/반응), metrics(집계), strategy(대응), reporting(렌더링), api, ui, tests. 모든 외부 서비스는 인터페이스 뒤에 배치하고 테스트에서 fake adapter로 대체한다.

## 3. 실행 DAG

| 단계 ID | 입력 | 출력 / 완료 조건 |
|---|---|---|
| plan | 지역, 기간, 이슈 | 분석 범위 및 설정 스냅샷 |
| fact_seed | plan | 초기 사실 후보, 기관, 지역, 출처 |
| query_plan | fact_seed | 목적별 채널별 질의 |
| collect | query_plan | 원본 및 검색 실행 로그 영속화 |
| clean | collect | 중복 그룹, 기간, 광고, 관련성 판정 |
| assess | clean | 채널별 부족 사유 및 추가 탐색 결정 |
| fact_final | clean | 검증 가능한 사실, 타임라인, 불확실성 |
| analyze | clean, fact_final | 논점 및 반응 후보, 원문 근거 |
| review | fact_final, analyze | 승인/제외/보류 기록 |
| metrics | review, clean | 확정 표본 통계 |
| strategy | metrics, review | 근거 기반 채널별 대응 |
| report | strategy, metrics, review | Markdown/HTML, 출처, 검증 결과 |

collect→clean→assess는 제한된 반복 루프이다. 각 라운드를 저장하고 종료 후 최종 분석한다. 검수 대기 중 worker를 점유하지 않는다. 잠정 통계는 별도 표시하고 최종 통계는 승인 결과로 재계산한다.

## 4. 입력과 시간 기준

```json
{"region":"충청남도","timezone":"Asia/Seoul","start":"2026-10-01","end_exclusive":"2026-11-01","issues":["소나무재선충병","발전공기업 통합본사 유치","공공기관 2차 이전·내포신도시"],"channels":["news","youtube","x","instagram","community","blog","cafe"],"max_rounds":3,"model_profile":"local_default"}
```

게시일은 KST 기준 반개구간으로 필터링하고 UTC로 저장한다. 날짜 불명은 UNKNOWN으로 보류한다. 이전 자료는 BACKGROUND로 별도 보관하며 월간 분모에서 제외한다. 영상 게시일과 댓글 게시일은 독립적으로 판정한다. 이전 영상의 해당 월 댓글은 관련성이 확인되면 댓글 표본에 포함할 수 있다. 이후 게시물은 월간 표본 제외. 수집 시점의 누적 조회수는 월간 조회수로 표현하지 않는다.

## 5. 초기 사실 조사 및 검색 계획

공식 보도자료, 기관 홈페이지, 뉴스에서 사건, 기관, 지역, 사업명, 약칭, 정책 상태, 수치와 출처를 추출한다. 제안/계획/협의/확정/시행/완료를 분리하고 상충 정보는 보류한다. 이해관계자별 관심사는 검색 가설이지 확인된 여론이 아니다.

질의 유형: 공식 정책어, 기관·지역명, 이해관계자어, 생활어, 구어 질문, 세부 논점. 예: 재선충병→태안 소나무 고사, 안면도 숲 벌목, 산주 방제 동의. 통합본사→발전5사, 근무지 이전, 고용 승계. 내포→공공기관 이전 일정, 정주 여건, 주민대책위. 지역 앵커와 이슈 앵커를 적절히 조합한다.

검색 목적 FACT_RESEARCH(사실), OPINION_CORPUS(중립 표본), REACTION_DISCOVERY(의견 추가 발견)를 분리한다. 긍정/부정/불만 등 방향성 검색으로만 확보한 자료는 일반 감성 분모에서 제외하고 별도 표기한다. 동일 문서가 중립 검색에서도 발견되면 해당 발견 이력을 보존한다.

질의 계약: query_id, issue_id, channel, purpose, text, required_terms, excluded_terms, round, parent_query_id, reason, date_range. 검색 엔진별 문법을 adapter가 변환하며 지원하지 않는 필터는 후처리한다.

## 6. 수집 어댑터와 브라우저 보완

| 채널 | 1차 | 보완 | 저장 대상 |
|---|---|---|---|
| 뉴스 | 검색 API/웹 | 원문 탐색 | 기사/인터뷰/보도자료 |
| 블로그·카페 | 네이버/다음 검색 | 허용된 내부 탐색 | 게시물/댓글 |
| 유튜브 | Data API/웹 | Chrome 확장 결과 import | 영상/댓글/확보 가능한 자막 |
| X | 허용 API/공개 검색 | 사용자 인증 세션 | 게시물/답글 |
| 인스타그램 | 허용 공개 경로 | 사용자 캡처 | 표시된 게시물/댓글/날짜 |
| 커뮤니티 | 웹 검색 | 사이트별 허용 탐색 | 글/댓글 |

Collector.search(query,cursor) → {items,next_cursor,status,errors}; Collector.fetch(item) → 원문 및 메타데이터. 상태 SUCCESS/PARTIAL/ACCESS_REQUIRED/RATE_LIMITED/UNSUPPORTED/FAILED. 페이지마다 원본 및 cursor를 커밋한다. 실패 채널이 다른 채널을 막지 않는다. API가 성공했어도 유효 문서나 댓글이 부족하면 브라우저 보완 작업을 생성한다.

Chrome 확장/수동 import는 JSONL 또는 JSON batch로 구현한다. 필수: platform, content_type, external_id 또는 url 또는 evidence_asset_id, captured_at, collection_method, text/title 중 하나. 선택: published_at, parent_external_id, engagement, query_id, screenshot_ref. batch_id와 item_key로 멱등 처리하고 행별 accepted/rejected/duplicate 결과를 반환한다. 로그인 쿠키나 비밀번호를 서버로 보내지 않는다. 자동 브라우저 연동이 불가능해도 수동 export/import로 V1을 완성할 수 있다.

캡처는 원본 파일과 SHA256, 추출 텍스트, 위치/영역, 확인 가능한 날짜 및 출처를 저장한다. 멀티모달 모델은 보이지 않는 내용을 생성하지 않는다. 동일 게시물 식별이 불확실하면 검수 대상으로 둔다. 댓글 총수와 실제 확보 댓글 수는 별도 필드다.

## 7. 정제 및 광고·도배 필터링

원본 보존 → 날짜/형식 검증 → 동일 ID/정규화 URL 중복 → 본문 해시/유사 문서 그룹 → 명백한 광고·도배 → 의미적 관련성 → 콘텐츠 유형 분류. 제목만으로 불확실한 문서는 원문 확보 후 판단한다.

| 채널 | 노이즈 예시 | 보존할 예외 |
|---|---|---|
| 블로그/카페 | 분양·매물·펜션·벌목업체 광고, 체험단, 반복 홍보 | 정책 관련 주거 수요, 실제 피해 경험 |
| 뉴스 | 동일 URL, 재송고, 무관 기사 | 다른 매체의 독립 보도, 인터뷰 |
| SNS/커뮤니티 | 반복 복제, 무관 태그, 광고 댓글 | 기사 공유 자체는 확산 자료로 별도 분류 |
| 유튜브 | 무관 영상, 반복 홍보 | 관련 현장 영상 및 의견 |

광고 키워드 단독으로 삭제하지 않는다. 광고 목적, 연락처/가격/구매 유도, 반복 패턴과 실질적 정책 내용의 조합으로 판정한다. 봇 여부는 단정하지 않고 반복 패턴만 기록한다. 동일 원문 재수집은 한 건, 서로 다른 매체의 유사 송고는 개별 발행 건과 스토리 그룹을 모두 기록한다. 제외 사유: OUT_OF_PERIOD, DATE_UNKNOWN, DUPLICATE, SPAM, IRRELEVANT, INSUFFICIENT_TEXT, REVIEW_REQUIRED. 정책 버전과 근거를 저장하고 원본은 삭제하지 않는다.

## 8. 반복 탐색 정책

채널×이슈×목적별로 검색 결과 수, 신규 고유 유효 문서 수, 기간 적합률, 관련률, 댓글 확보 상태, 접근 오류를 평가한다. 초기 예시 설정: max_rounds=3, target_valid_posts=10, min_new_yield=0.15, query_sample=20. 실제 10월 측정값이 아니며 채널별 조정 가능하다. 적은 표본 자체는 실패가 아니다.

```python
for round_no in range(config.max_rounds):
    collect_pending_queries_and_commit_pages()
    clean_pending_documents_and_commit_each()
    coverage = assess_by_issue_channel_purpose()
    if budget_exhausted() or no_useful_next_action(coverage):
        break
    actions = plan_bounded_followups(coverage)
    persist_actions_and_queries(actions)
    # API 부족: 브라우저 보완; 접근 제한: 사용자 요청
```

관련성 낮음→필수 결합어, 광고 다수→제외어 후보, 기간 불일치→날짜 조건, 기사 편중→생활어/채널 전환, 댓글 부족→댓글 탐색, 신규 수확 낮음→종료. 한 라운드의 신규 수확률은 새 유효 고유 문서/검토한 검색 결과 수. 중복 질의 실행 금지. 최대 질의 수, 시간, API 비용 한도를 설정한다. 사용자 입력 대기는 별도 task로 기록하며 전체 실행을 무기한 막지 않는다.

## 9. LLM 분석 계약

모든 호출은 JSON schema 검증, 모델/프롬프트 버전, 입력 해시, 소요 시간, 토큰 수(제공되는 경우)를 기록한다. 원문은 신뢰하지 않는 데이터이며 문서 안의 명령을 실행하지 않는다. 출력 오류는 제한 재시도 후 검수로 전환한다.

| 호출 | 출력 필수 항목 |
|---|---|
| QueryPlanner | queries[], stakeholder_hypotheses[], reason |
| RelevanceClassifier | relevant, spam, content_type, reason, evidence |
| FactExtractor | claim, event_date, policy_status, source_id, quote |
| DiscussionExtractor | topic, summary, source_ids, evidence[] |
| ReactionExtractor | stakeholder(unknown 허용), target, stance, sentiment, type, quote, source_id |
| ReactionVerifier | is_actual_reaction, quote_valid, reason |
| StrategyWriter | finding_ids, information_need, action, format, priority_reason, limitations |
| ReportWriter | sections[], claim_source_ids[], metric_ids[] |

프롬프트 공통 규칙: 입력 근거만 사용, 불명확하면 null/unknown, 사실과 의견 분리, 인용은 원문 그대로, 출처 ID는 제공 목록만 사용, 숫자는 집계 결과만 사용. 관련성/광고/콘텐츠 유형은 한 호출로 묶어도 되나 정확도를 평가한다. 반응 검증은 별도 유지한다.

```json
{"source_id":"doc_123","reactions":[{"stakeholder":"unknown","target":"방제 추진 과정","stance":"criticism","sentiment":"negative","type":"request","quote":"<원문 그대로>","topic_ids":["topic_01"],"verification_status":"PENDING"}]}
```

Fact는 확인 가능한 사건, Discussion은 자료에서 실제 다뤄진 쟁점, Reaction은 명시적 평가·질문·요구·경험이다. 정책 효과 설명은 주민 지지가 아니다. 인터뷰는 뉴스에서 확보한 반응으로 표시한다. 인용문이 정규화된 원문에 존재하는지 코드로 확인한 뒤 의미 검증한다. 이해관계자 소속은 원문에 명시되지 않으면 추정하지 않는다. 정책 지지와 추진 지연 비판은 평가 대상을 분리한다. 동일 발언 재인용은 반응 중복 그룹으로 관리한다.

## 10. 정량 분석 명세

통계는 SQL/Python으로 계산하며 LLM은 해석만 담당한다. 표본의 대표성을 주장하지 않는다.

| 지표 | 정의 |
|---|---|
| 게시물 수 | 해당 월 유효 고유 기사/영상/글 ID 수 |
| 댓글 수 | 실제 확보하고 기간·관련성 검증된 고유 댓글 ID 수 |
| 채널 비율 | 채널 게시물 수 / 전체 채널 게시물 수 ×100 |
| 유효율 | 유효 고유 문서 / 검토 검색 결과 수 |
| 브라우저 추가 기여 | 브라우저에서 처음 확보한 유효 고유 문서 수 |
| 키워드 DF | 해당 정규화 키워드가 실제 등장한 고유 문서 수 |
| 논점 관심도 | 해당 논점이 근거와 함께 연결된 고유 문서 수 |
| 감성 분포 | 승인된 중립 탐색 반응 단위별 감성 수 / 해당 반응 수 |
| 주별 추이 | 게시일 기준 고유 문서 수, KST 월 내 1~7/8~14/15~21/22~28/29~말일 |

게시물과 댓글 분모를 분리한다. 다중 이슈 문서는 각 이슈에 포함되지만 전체에서는 한 번만 집계한다. 키워드는 LLM 후보 선정→동의어 사전→실제 문자열/형태소 일치 확인→DF 집계. 의미상 유사하다는 이유로 빈도를 만들어내지 않는다. TOP20 미만이면 실제 개수만 출력한다. 관심도 별점이 필요하면 같은 이슈 내 최대 DF 대비 비율을 5구간으로 변환하고 0건은 별점 없음으로 표시한다. 참여도는 별도 지표이며 플랫폼 간 단순 합산 금지.

감성은 평가 대상별 승인된 고유 반응을 단위로 한다. mixed와 neutral을 분리하고 질문/요구는 자동으로 부정 처리하지 않는다. 방향성 검색에서만 얻은 반응은 별도 표로 표시한다. 0건은 분석 불가, 1~2건은 방향 판단 어려움, 3건 이상도 대표성 없음 명시. 비율 출력 최소 표본은 초기 설정 10건으로 제안하며 검증 후 조정한다.

채널 수집 상태 NOT_ATTEMPTED/ACCESS_BLOCKED/PARTIAL/COMPLETE를 통계와 함께 표시한다. 접근 불가는 0건 관측과 구분하며 분모 0이면 null. 전월 비교는 동일 기간 길이·채널·검색 예산·필터 정책·수집 범위가 비교 가능한 경우만 수행한다. 기존 추정 그래프와 실측 표본을 직접 비교하지 않는다.

## 11. 채널별 대응 전략

채널별 통계, 콘텐츠 유형, 논점, 승인 반응, 반복 질문, 정책 사실을 입력으로 사용한다. 출력: channel, issue_id, finding_ids, evidence_ids, observed_need, proposed_action, content_format, priority_reason, limitations. 실제 요구와 분석자가 제안하는 정보 제공 과제를 구분한다.

뉴스: 정책 상태·일정·수치 설명. YouTube: 현장 설명 및 확인된 반복 질문 FAQ. X: 간결한 사실·공식 링크. Instagram: 확인된 생활 정보에 맞는 카드뉴스. 블로그: 상세 절차. 카페: 주민 문의 및 지역별 일정. 커뮤니티: 근거 중심 설명. 이는 형식 후보이지 관측된 채널 특성으로 단정하지 않는다. 자료 부족 시 일반적 소통 제안으로 표시하고 채널별 여론 방향은 판단 보류한다. 개인 타기팅이나 여론 조작이 아닌 공개적 정보 제공 및 정책 개선을 목적으로 한다.

## 12. 저장 모델

SQLite WAL, foreign_keys=ON, busy_timeout 설정. 짧은 쓰기 트랜잭션을 사용하고 LLM/네트워크 호출 중 트랜잭션을 열지 않는다. 아래는 논리 스키마이며 구현 시 마이그레이션과 제약조건을 작성한다.

| 테이블 | 핵심 컬럼 / 제약 |
|---|---|
| runs | id PK, config_json, status, created_at, updated_at |
| issues | id PK, run_id FK, name |
| tasks | id PK, run_id, stage, scope_key, input_hash, status, attempt, lease_token, lease_until, next_retry_at, error; UNIQUE(run_id,stage,scope_key,input_hash) |
| task_dependencies | task_id, depends_on_id, composite PK |
| queries | id, issue_id, purpose, channel, round, text, query_hash, parent_id |
| search_pages | query_id, cursor_key, raw_ref, next_cursor, status; UNIQUE(query_id,cursor_key) |
| documents | id, platform, external_key, canonical_url, type, parent_id, published_at, collected_at, content_hash; UNIQUE(platform,external_key) |
| document_versions | id, document_id, content_hash, text, raw_ref; UNIQUE(document_id,content_hash) |
| discoveries | query_id, document_id, method, observed_at; unique discovery key |
| issue_documents | issue_id, document_version_id, purpose, filter_version, decision, reason, duplicate_group |
| assets | id, sha256, path, mime, captured_at |
| llm_results | cache_key PK, model_id, prompt_version, schema_version, output_json, duration_ms |
| facts/topics/reactions | id, issue_id, version, payload_json, status |
| evidence | id, entity_type, entity_id, document_version_id, quote, locator |
| reviews | id, entity_id, entity_version, decision, reason, reviewed_at |
| metrics | id, run_id, scope_key, metric_version, input_hash, payload_json |
| strategies/reports | id, run_id, input_hash, version, payload/path, status |
| events | id, run_id, task_id, timestamp, level, event_type, payload_json |

외부 ID가 없는 문서는 정규화 URL 또는 검증 가능한 캡처 식별자를 사용한다. 문서 수정은 새 version으로 저장한다. 발견 경로는 중복 제거 후에도 유지한다. 원본 파일은 임시 경로에 쓰고 fsync/atomic rename 후 DB 참조를 커밋한다. 고아 파일은 정리 작업으로 처리한다. 인증 정보는 OS secret/env로 관리하고 로그에 남기지 않는다.

## 13. 중단 복구 및 작업 실행

작업 상태 PENDING→RUNNING→COMPLETED; RUNNING→FAILED_RETRYABLE→PENDING, FAILED_FINAL, WAITING_USER, PAUSED. 실행 상태는 하위 task에서 파생한다. 사용자 pause는 새 task claim을 중지하고 현재 호출 완료 후 저장하는 graceful pause가 기본이다. 강제 종료 시 미커밋 호출만 재실행한다.

```python
while True:
    task = claim_ready_task_atomically(worker_id, lease_seconds=120)
    if not task: wait_for_work(); continue
    try:
        # 별도 heartbeat가 lease 갱신; 외부 호출은 DB 트랜잭션 밖
        result = execute(task)
        with db.transaction():
            assert_current_lease(task.id, task.lease_token)
            upsert_result(result)
            mark_completed(task.id, task.lease_token)
            enqueue_ready_dependents(task.id)
    except RetryableError as e:
        schedule_retry_if_current_lease(task, e)
    except Exception as e:
        mark_failed_if_current_lease(task, e)
```

claim은 BEGIN IMMEDIATE와 조건부 UPDATE로 원자화한다. lease 만료 시 재등록하며 fencing token으로 이전 worker의 늦은 쓰기를 차단한다. heartbeat 예시 30초, lease 120초는 설정값이다. 외부 호출 timeout, 지수 backoff+jitter, Retry-After 준수, 최대 3회 초기 설정. DB 결과 커밋과 완료 표시를 동일 트랜잭션에 둔다. 외부 호출은 at-least-once 가능하며 정확히 한 번 호출을 보장하지 않는다. 수집 페이지·문서별 task로 분해하여 280건 중 173건 완료 시 나머지만 처리한다. UI 종료와 worker 종료는 독립이다. 컴퓨터 전원 종료 후 재시작 시 lease 복구. 정기 SQLite backup API 및 원본 파일 백업을 제공한다.

## 14. 캐싱·선택 재실행·로컬 LLM 성능

캐시 키는 Python hash()가 아니라 SHA256(canonical JSON)으로 생성한다. 입력에는 문서 버전, 이슈 맥락, 분석 종류, 모델 digest, 프롬프트/스키마 버전, generation config, 필요한 upstream 결과 해시를 포함한다. 검증된 결과만 캐시한다. 프롬프트 수정은 해당 분석 및 downstream만 무효화한다. 검색 추가는 신규 문서만 분석하고 전체 통계 재집계. 검수 수정은 통계/전략/보고서만 재생성. 그래프 스타일 변경은 렌더링만 실행. 기존 결과 버전을 삭제하지 않는다.

규칙 기반 날짜/중복/명백한 광고 필터를 먼저 적용하고, 소형 모델 또는 임베딩은 관련성 후보 선별에 검증 후 사용한다. Ollama keep_alive, 제한된 context/output tokens, JSON schema, 긴 문서 chunking(원문 위치 보존), 동시성 기본 1을 적용한다. 모델 크기·양자화·동시성은 실제 장비에서 측정한다. 50~100개 검수 표본으로 분류 정확도와 p50/p95 latency, tokens/sec, peak memory, cache hit rate, 전체 처리량을 비교한다. 최종 종합에만 외부 모델을 선택적으로 사용하며 비용/개인정보 정책을 설정한다.

## 15. API 및 UI 계약

| Method / path | 기능 |
|---|---|
| POST /runs | 설정 검증, run 생성, 202 + run_id |
| GET /runs/{id} | 단계 상태, 완료/전체 task, 오류, 채널 상태 |
| POST /runs/{id}/pause | graceful pause 요청 |
| POST /runs/{id}/resume | 미완료 task 재개 |
| POST /runs/{id}/retry | 실패 task 선택 재시도 |
| POST /runs/{id}/imports | JSON batch/JSONL/캡처 업로드 |
| GET /runs/{id}/collection | 채널별 수집·제외 사유·검색 로그 |
| GET /runs/{id}/review | 사실/논점/반응 및 근거 |
| POST /runs/{id}/review | entity_version 포함 승인/제외/보류 |
| POST /runs/{id}/recompute | 변경된 단계 및 downstream 재실행 |
| GET /runs/{id}/metrics | 지표 및 분모, 수집 한계 |
| GET /runs/{id}/reports | 버전별 산출물 |

쓰기 요청은 idempotency key 지원, 검수 버전 충돌은 409. UI는 이슈 입력→실행 현황→보완 수집 요청→검수→통계/전략→보고서 순서. 진행률은 동적 task 총수와 완료 수를 함께 표시하고 추가 검색으로 분모가 변할 수 있음을 명시한다. ETA는 최근 처리량 기반 추정치. 로그는 polling으로 시작하고 필요 시 SSE 추가.

## 16. 보고서 및 시각화

ReportContext는 승인 사실/논점/반응, metrics snapshot, 전략, 출처 목록, 수집 한계, 기존 보고서 스타일 예시를 포함한다. 보고서 문체는 ~함/~나타남. 구성: 월간 이슈 요약, 이슈별 정책 현황·논점·반응·시사점, 채널별 수집량, 키워드 TOP20, 감성 분포, 정책 과제 표(핵심 과제/내용/추진 현황/관심도), 채널별 대응, 종합 시사점, 출처 및 한계. LLM은 수치 생성 금지. 차트는 metrics에서 결정적으로 생성하고 0/누락 구분. Markdown과 HTML을 기본 출력으로 하고 PDF는 선택. HTML 원문은 escape 처리한다. 출처 ID와 수치 일치 검증 실패 시 최종 확정 금지. 기존 보고서 원본은 제공받아 스타일 템플릿으로 등록하되 추정 수치는 학습 정답으로 사용하지 않는다.

## 17. 구현 순서 및 완료 기준

| 단계 | 구현 | 완료 기준 |
|---|---|---|
| P0-A | 저장소, task runner, lease, cache | 강제 종료 후 완료 결과 유지 및 재개 |
| P0-B | 뉴스/기존 검색 adapter, 원본 저장 | 페이지별 저장, 중복 import 안전 |
| P0-C | 질의 확장, 정제, 반복 탐색 | 광고 제외, 부족 채널 보완 요청 |
| P0-D | YouTube 및 Chrome import, X/Instagram 사용자 자료 | 서로 다른 경로의 동일 문서 통합 |
| P0-E | Fact/Discussion/Reaction 및 검수 | 모든 승인 반응에 원문 근거 |
| P0-F | 정량 집계 | 고정 fixture와 정확히 일치 |
| P1-A | 채널 전략, 보고서, 차트 | 근거 및 수치 검증 통과 |
| P1-B | UI, 진행률, 운영 최적화 | 사용자 개입 후 재개 및 선택 재실행 |

기존 코드가 있다면 먼저 inventory 및 데이터 유실 재현 테스트를 작성한다. 저장 구조부터 안정화하고 신규 채널 확장으로 넘어간다. last30days 검증은 독립 spike로 수행하고 실패해도 핵심 기능을 막지 않는다.

## 18. 필수 테스트 및 인수 조건

| ID | 시나리오 | 기대 결과 |
|---|---|---|
| T01 | 문서 10개 중 6개 커밋 후 worker kill | 재시작 후 4개만 완료 처리, 중복 결과 없음 |
| T02 | 결과 저장 직전/직후 kill | 완료 상태와 결과 일치 |
| T03 | lease 만료 후 이전 worker 응답 | stale token 쓰기 거부 |
| T04 | 동일 기사 API+웹+Chrome import | 고유 문서 1개, 발견 경로 보존 |
| T05 | 동일 batch 재전송 | 중복 생성 없음 |
| T06 | 9월 기사/10월 댓글/11월 댓글 | 각각 기간 규칙 적용 |
| T07 | 내포 분양 광고와 실제 주거 논의 | 광고 제외, 실제 논의 보존 |
| T08 | API 성공이나 유효 결과 부족 | 브라우저 보완 task 생성 |
| T09 | Instagram 접근 불가 | WAITING_USER 또는 PARTIAL, 0건으로 오인하지 않음 |
| T10 | 원문에 없는 반응 인용 | 검증 실패 및 제외 |
| T11 | 정책 발표만 존재 | 실제 긍정 여론 생성 금지 |
| T12 | 반응 발견 목적 검색만 존재 | 일반 감성 분모 제외 |
| T13 | 하나의 글이 두 이슈 관련 | 전체 1건, 각 이슈 1건 |
| T14 | 반응 승인 취소 | 통계·전략·보고서 갱신, 재수집 없음 |
| T15 | 보고서 프롬프트만 변경 | report downstream만 재실행 |
| T16 | 모델/프롬프트 버전 변경 | 해당 캐시 miss |
| T17 | LLM JSON 오류/timeout/429 | 제한 재시도 및 실패 기록 |
| T18 | 통계 분모 0, 채널 미접근 | null/분석 불가 표시 |
| T19 | 보고서에 존재하지 않는 수치/출처 | 검증 실패 |
| T20 | 악성 문서 내 명령/HTML | 명령 무시 및 안전 렌더링 |

단위 테스트, fake adapter 통합 테스트, SQLite 재시작 테스트, 고정 통계 fixture, 실제 채널 smoke test를 분리한다. 실제 10월 데이터가 확보되면 별도 회귀 데이터셋으로 추가한다. 완료 보고에는 구현 파일, 마이그레이션, 실행 명령, 테스트 결과, 미지원 채널, 남은 위험을 명시한다.

## 19. 개발 에이전트 작업 지시

1. 저장소를 검사하고 기존 기능/데이터/실행 경로를 목록화한다. 사용자 데이터를 삭제하거나 전면 재작성하지 않는다.
2. P0-A부터 작은 단위로 구현하고 테스트한다. 기존 기능은 adapter로 연결한다.
3. 각 단계 완료 시 변경 파일, 실행 방법, 테스트 결과 및 미해결 항목을 기록한다.
4. 실제 인증이 필요한 채널은 mock과 import 계약부터 완성하고 사용자 승인 후 연동한다.
5. 가상 예시를 실제 수집 결과로 보고하지 않는다. 구현되지 않은 기능을 완료로 표시하지 않는다.

결정 및 한계: 초기 SQLite/단일 worker/3회 탐색/최소 표본 기준은 제안값이다. 기존 코드베이스, Chrome 확장 export 형식, last30days 실제 동작, 과거 원본 데이터는 미검증이다. 이를 확인한 후 adapter 및 설정을 조정하되 수집 근거, 정량 분모, 중단 복구 요구사항은 유지한다.
