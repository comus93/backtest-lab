# Warning Preview Momentum r01 — 적용 설계
2026-12-08 KST | Strategy ID: warning_preview_momentum | Revision: r01
상태: P0 실행 및 OMP 위임 사용자 승인 완료. P1~P3 구현/실행 및 게시 미승인.
상위 방향: [vNext](../architecture-vnext.md).

## 연구 질문
가격 상승에 의한 [투자주의]투자경고종목 지정예고 이후 실제 다음 거래일 시가 기준 추가 수익률 및 승률이 유의미한가? DP 유형의 투자 전략 후보이며 r01은 Event Study만 수행한다. 신규 EVENT 계약 적용 예정; 현행 LITE/FULL로 위장 등록하지 않는다. KOSPI/KOSDAQ 보통주, 3/5/15거래일 급등 유형을 공시 원문 기준 분류(시기별 실제 규정/복수 요건 보존). 불건전 거래 단독 유형 제외. B/C 비교군 제외. 2020-01-01~2026-11-30은 본 연구 목표 공시 기간, 실제 커버리지 확인 후 확정. 공시일 전후 20거래일 관찰, 다음 거래일 시가 진입 참조, D+1/2/3/5/10/20 종가 수익률(진입일=D+1), MFE/MAE, 고점 도달일, 평균/중앙값/승률/분포/신뢰구간 및 표본수. 매도세/편도 0.05%와 체결 제한 가정 명시. 실제 포트폴리오 거래로 해석 금지. 실제 경고 전환/정지 여부는 자료 확보 시 별도 집계.

## Phase 0: 공시/가격 PoC
MCSVR에서 dart-fss/OpenDART I003(시장조치/안내)을 최근 표본 2026-09-01~2026-12-07 (KST, 양 끝 포함) 전 시장 대상으로 페이지 전체 조회. 제목 정규화 및 원문 사유 분류, KIND 동일 기간 목록과 공시별 대사(누락/추가/정정/시각), 과거 2020년 1월 표본 확인. 실제 API 키는 환경 변수/기존 보안 저장 방식 사용; Git 금지. DART가 날짜만 제공할 경우 정확한 발표시각을 조작하지 말고 precision=date 기록, 보수적 다음 세션 접근 가능 가정 명시. 누락 또는 원문 부족이면 KIND 공급자로 대체 검토, 데이터 소스 혼용/기간 단축 자동 금지.
Toss 공식 API에서 표본 이벤트의 OHLCV 일봉 및 필요 시 분봉, 페이지네이션, 시간대, 종목 매핑, 조정 가격 여부, 거래정지/상폐 종목, 오래된 기간 조회 가능성 확인. 기존 stock.db 업데이트나 변경 금지. 2026-12-08 GPT 확인: MCSVR 별도 worktree D:/Workspace/github/backtest-lab-intraday-r01, branch feat/kospi-intraday-lite-r01, commit 6cfb81b의 market_data/toss/{client,loader,reader,cli}.py와 테스트를 재사용 후보로 확정. main에는 미반영. 인증 및 삼성전자 2026-12-01/2020-02-01 before 각각 5개 일봉 조회 성공. 기존 client는 1d/1m 지원하나 IntradayBar에 역의존하며 loader는 1m 전용. 기존 cache root D:/WORKSPACE/DB/market-data. PoC는 소량 표본/coverage 보고, 전 기간 수집이나 구현 착수 아님.

## 최소 통합 범위
| 구분 | 기능 | 현재 구조와 조화 |
| --- | --- | --- |
| 재사용·확장 | 공통 Toss 가격 provider | 기존 market_data/toss 경로 유지; transport 재사용, 전략 의존 제거, 일봉 캐시 확장 및 coverage 검증 |
| 신규 | dart-fss 공시 provider | providers/dart.py 제안; API 구현 격리, source ID/title/date/time precision/raw body/URL |
| 신규 | 외부 입력 캐시 및 event model/store | Parquet/DuckDB 제안; 기존 stock.db 및 Run DB와 분리, 로컬 경로/ignore 확정 필요 |
| 신규 | Event Study | analysis/event_study.py 제안; 공급자와 무관한 이벤트/가격/달력 입력 및 horizon별 결과 |
| 신규 | 전략별 공시 필터/분류 및 연구 runner | strategies/warning_preview_momentum/r01.py; 특별 규칙은 전략에 유지, 재사용 입증 전 공통 블록으로 승격하지 않음 |
| 확장 | Strategy Block Store + revision YAML | 중앙 인덱스/정형 명세; Python import 직접 사용 |
| 확장 | EVENT 산출물/검증/게시 어댑터 | 기존 Run Output Contract/Catalog가 LITE/FULL 전용이므로 별도 계약 승인 전 공식 등록/게시 금지 |
| 기존 활용 | Run ID/Revision, provenance, 검증 형식, reporting primitives | 기존 경로/원칙 활용, 실제 helper 호환성 확인 |
| 비적용 | core.Runtime, Portfolio, FFN, FULL writer/accounting validator | r01은 자금 배분/체결 회계 연구 아님 |

## 최소 데이터 계약
공시 원문 및 정규화 이벤트를 분리하고 source+source_id 및 이벤트 대상 식별자로 중복을 관리한다. symbol, market, event_type, published_at(가능 시), published_date, time_precision, available_at 또는 명시적 conservative timing policy, effective_date, title, payload, source_url. 정정/취소 이력 보존. 가격은 symbol/session/interval/timestamp/OHLCV/price_basis/source 및 수집 coverage. 거래일은 실제 거래소 세션 기준, 종목 관측 행 수로 대체 금지. 날짜/종목 누락 및 거래정지를 숨기지 않는다. 증분 캐시 키/수집 범위/원본 해시/재시도 상태 기록. 분석은 고정된 입력 snapshot을 읽는다. 캐시 경로는 MCSVR 외부 입력 데이터 위치로 확정 후 Git 제외.
상한가 고정 매수·하한가 고정 매도 등 일봉만으로 확정 불가한 경우 보수적 제외/미확인 상태 기록 및 민감도 분석. 상폐/정지/관측 종료 이벤트를 임의 삭제하거나 대체 수익률로 채우지 않는다. horizon마다 valid/invalid/censored 건수 및 사유를 보고. 반복/중첩 이벤트는 식별하고 종목/시점 의존성 고려(신뢰구간 방법 명시).
 
## EVENT 산출물 계약 초안
runs/<strategy_id>/<revision>/<run_id>/ 아래 기존 ID 및 불변성 규칙 유지. research/manifest.json, verification.json, summary.csv(이벤트 집계 전용), horizon_summary.csv, coverage.csv, events.parquet, event_returns.parquet 및 검증된 입력 snapshot/locator/hash. 실제 데이터 규모에 따라 로컬 원본 및 승인된 Git 요약만 보존. 분석 AI는 기존 SQL/SQLite bounded query 원칙을 준수(Parquet를 결정적으로 조회용 SQLite로 변환하는 기존 방식에 준함; DuckDB는 수집/계산 내부 도구). 포트폴리오 CAGR/Sharpe/MDD 생성 금지. EVENT summary를 기존 LITE case summary로 위장하지 않음. Catalog 및 Pages는 명시적 EVENT 지원 테스트 및 사용자 승인 이후에만 연결. 최초 연구는 로컬 검증/HTML로 충분하며 공식 publication 별도 Gate.
검증: 독립 synthetic fixture, 시점/거래일/가격 정합성, coverage reconciliation, 표본 수·수익률 산식, 재현성, 입력 해시, 기존 LITE/FULL 회귀 영향 범위. 실제 API 호출 실패/누락은 blocked 또는 명시적 제한으로 보고.

## 구현 순서와 범위 제한
0. dart-fss/Toss PoC 및 증거 보고
1. 자료원 결정 후 최소 provider/cache/event schema와 Block Store/Blockset 규약 확정
2. 독립 Event Study 및 테스트, r01 전략 명세/YAML 및 runner
3. 고정 입력으로 r01 실행, 검증 및 결과 평가
4. 필요 시 EVENT Catalog/Pages 통합 승인 및 검증
5. 투자 타당성 입증 시 별도 포트폴리오 실행 연구
범용 Composer, 신규 Runtime, 포지션 lifecycle, 전체 시장 스크리너, 기존 전략 이전, FULL baseline 변경은 금지. 실제 구현은 별도 사용자 승인 후 수행한다.

## SDD 보완 — 2026-12-08

### Objective / Assumptions
목표는 r01의 재현 가능한 이벤트 성과 검증과 실제 재사용 가능한 공통 블록의 확보다. 2×2 분류 DP는 향후 투자 운용 구조이며 r01은 자금 배분 없는 EVENT 연구다. 최근 표본 2026-09-01~2026-12-07 (KST, 양 끝 포함) PoC 및 2020년 1월 표본을 우선한다. Toss 기존 코드와 인증, 삼성전자 2020/2026 일봉 표본은 확인 완료. 전 종목 역사 데이터 범위 및 DART 대상 공시 커버리지는 미확인이다. KIND는 대조 기준이며 DART 실패 시 대체 후보이지 자동 fallback이 아니다. 세부 경로/라이브러리 버전 및 입력 보관 경로는 현행 checkout 확인 후 확정한다.

### Capability map (기존 Phase 구분 유지)
| Module ID | 책임 | 의존 |
| --- | --- | --- |
| disclosure-provider | dart-fss 검증, 공시 목록/원문 수집, 대사 | 인증 및 자료원 Gate |
| price-provider | Toss 인증 확인 후 과거 OHLCV 수집, coverage | 인증 Gate |
| input-storage | 증분 캐시, event/price 정규화, 고정 snapshot | disclosure-provider, price-provider |
| event-study | 거래일 정렬, horizon 수익률/통계, 독립 fixture | input-storage |
| event-output | EVENT 결과 형식/검증, 로컬 보고서 | event-study |
| strategy-r01 | 가격 급등 공시 필터, Python 조합, blockset 명세, 실증 | 모든 위 모듈 |
순서: Phase 0 두 Provider 소량 PoC → Phase 1 공급자·저장소·Store → Phase 2 Event Study·Output → Phase 3 r01 실행 → Phase 4 Catalog/Pages 별도 승인 → Phase 5 후속 포트폴리오 연구 별도 승인. 두 공급자의 PoC는 준비된 쪽부터 진행 가능하다. 기능별 작은 테스트 가능한 단위로 구현하며 새로운 SDD 문서 세트를 중복 생성하지 않는다. 세부 기술 계획과 작업 목록은 이 명세 승인 이후 작성한다.

### GPT–사용자 사전 준비 / 결정 Gate (OMP 위임 대상과 분리)
| ID | 책임자 | 작업 및 통과 증거 |
| --- | --- | --- |
| H01 | GPT + 사용자 | MCSVR의 기존 Toss API 세팅/공식 인증 방법과 기존 장중 수집 코드 위치 확인. 기존 비밀 저장 방식으로 인증 설정; 읽기 전용 OHLCV 호출 성공 및 비밀값 미노출 증거. 새 키 필요 시 사용자 발급/승인. |
| H02 | GPT + 사용자 | OpenDART 키 존재/유효 여부 확인; 없으면 사용자 발급 후 보안 저장. 인증된 목록 호출 성공 여부만 기록. |
| H03 | GPT + 사용자 | PoC 결과 검토, DART 채택 또는 KIND 대체, 자료 범위/누락 허용 정책, 시각 정밀도 및 가격 basis 확정. |
| H04 | GPT + 사용자 | 외부 입력 캐시의 MCSVR 보관 위치·권한, EVENT 결과 저장 계약, 매도세/체결 가정 및 검증 기준 확정. |
| H05 | GPT + 사용자 | 실증 결과 투자 타당성 해석, 공식 게시 또는 추가 portfolio backtest 승인. |
GPT는 읽기 전용 점검 및 사용자 인증 준비를 맡고 OMP는 준비된 환경을 사용하는 기술 검증을 수행한다. 인증값은 채팅, Git, 로그, 알림에 기록하지 않는다. OMP는 인증을 재발급하거나 계정 설정을 임의 변경하지 않는다. 독립적인 작업은 계속하되 의존 Gate가 미충족인 작업만 block한다. OMP 질문은 구체적 선택지·근거·영향·추천을 포함한다. 연구 판단을 OMP가 대신 확정하지 않는다.

### OMP 실행 범위 / Acceptance
| Phase | OMP 실행 책임 | 수용 증거 및 Gate |
| --- | --- | --- |
| 0 | 기존 checkout/로컬 Toss 코드 조사, 인증 준비된 provider 소량 조회, DART I003 전체 페이지 및 KIND 공시별 대사, 과거 표본/가격 조회 | 건수·누락·정정·시간 정밀도·가격 coverage·제약 및 원본 locator; H03/H04 결정 전 대량 수집/공통 모듈 확장 금지 |
| 1 | provider 경계 구현 및 테스트, 증분 캐시/이벤트 모델, 검증된 실제 구현만 Block Store에 등록 | 동일 구간 재조회 시 중복/불필요한 재수집 방지, 실패 범위 기록, 기존 loader 호환 테스트; 승인된 의존성만 추가 |
| 2 | 공통 Event Study 및 EVENT 로컬 산출물, 테스트/검증 모듈 | 독립 기대값 fixture, 결측/정지/시점/복수 이벤트/관측 종료 및 비용 시나리오 검증, 입력 snapshot 재현, LITE/FULL 동작 불변 |
| 3 | r01 전략 고유 필터/명세/YAML/runner 및 승인된 범위 실데이터 연구 | 공시 모집단→선정→가격 결합→horizon별 분석 건수 대사, 결과/coverage/manifest/verification/hash, 로컬 HTML 및 투자 판단용 요약 |
| 4 | 필요 시 EVENT Catalog/Pages 어댑터 | 별도 사용자 승인 및 회귀 테스트 후에만 실행/게시 |
| 5 | 후속 포트폴리오 연구 | r01 경제성 확인 및 별도 명세/승인 전 금지 |

### Technical structure / Commands / Code style
기존 Python >=3.11, pandas, pytest, uv 프로젝트 유지. dart-fss, Parquet 엔진, DuckDB는 필요성/호환 버전 확인 후 선택적 의존성으로 제안하고 승인받는다. 실제 구현 위치는 기존 최소 통합 표를 따른다. Store 탐색 파일은 blocks/store.yaml, 전략 정형 명세는 src/backtest_lab/strategies/warning_preview_momentum/r01.yaml 제안. 기존 revision Markdown을 유지한다. 비밀과 raw data는 Git 제외.
MCSVR repo D:/Workspace/github/backtest-lab에서 기존 환경과 dirty 상태를 먼저 확인. 검증 명령은 현행 uv 환경 기준 `uv run --extra dev pytest -q`, 변경 범위 테스트는 실제 생성한 경로를 명시하여 `uv run --extra dev pytest -q tests/strategies/warning_preview_momentum` 등으로 실행(경로 생성 후). API 인증 PoC 및 r01 runner 명령은 아직 존재하지 않으므로 구현 계획 단계에서 정확한 CLI/환경 요구를 명세하고 검증한다. 명령 실패 시 우회하여 성공으로 기록하지 않는다.
Python 함수/클래스 직접 import/call, snake_case, 명시적 typed input/output, 시간대와 가격 basis 보존. 예시(계약 스케치, 실제 구현 아님): `from backtest_lab.analysis.event_study import event_study`; 전략에서 명시적으로 함수 호출. YAML은 명세/사용 Block ID 기록이며 동적 객체 생성·연결을 하지 않는다. API 응답 경계 검증 및 pagination/timeout/retry는 provider 책임, 공시 판단은 전략 책임, 분석은 읽기 전용 snapshot 대상이다.

### OMP Orchestrator 지침 및 Job Alert
OMP Orchestrator는 rules.md의 Job Alert 규약을 참조한다.

### Boundaries
Always: 최신 main/AGENTS/architecture-vnext/관련 명세와 실제 코드 확인; 기존 변경 보존; 영향 범위 테스트; 입력 및 결과 provenance 기록; Store 항목은 구현/테스트와 일치; 증거 없는 완료 금지.
Ask first: H01~H05, 데이터 소스/기간/가격 기준 변경, 의존성 추가, 기존 Core/DB/Catalog/CI 계약 변경, 게시, 대량 수집, 연구 규칙 변경. OMP는 기술 세부 구현을 자율 결정하되 계약 변경은 GPT/사용자에게 반환한다.
Never: 기존 FULL baseline 변경, stock.db 쓰기/갱신, 기존 전략 강제 이전, YAML 객체 조립 엔진, 별도 범용 Runtime/포지션 lifecycle/전체 스크리너, 비밀 commit, 무단 데이터 소스 혼합, 결측값 삭제/보간으로 성공 위장, 무단 게시.

### Open questions / Gate
H01/H02 인증 준비 완료(아래 증거). H03/H04 미확정. dart-fss 라이브러리 조회, KIND 대사, 신규 구현 및 OMP dispatch는 미수행. 이 문서는 사용자 검토 후 기술 계획/작업 목록의 기준으로 사용한다.

### Pre-flight 실측 기록 (2026-12-08, GPT)
- H01 PASS: Windows User scope TOSS_CLIENT_ID/TOSS_CLIENT_SECRET 존재, 기존 TossClient로 토큰 1회 발급 및 삼성전자 005930 1d unadjusted 5건씩 조회(before 2026-12-01 및 2020-02-01, KST), cursor 존재. before 경계 2026-12-01 당일 포함 관측: 날짜 범위를 명시적으로 필터링하고 페이지 경계 중복 테스트 필요. 기존 intraday worktree .venv에서 성공; main .venv는 pyarrow 미설치로 import 실패. 기존 환경 변경 없음.
- H02 PASS: Windows User scope DART_API_KEY 존재, 직접 OpenDART list.json I003 2026-11-01~30 page_count=1 응답 status=000, total_count=498(대상 지정예고 수 아님). dart-fss 및 KIND 대사 미실행.
- AgentDock 기존 Process scope에는 세 환경변수 미반영. Windows User scope에서 읽거나 자식 실행 환경에 비밀값을 내부적으로 주입. 출력/로그/명령 인자/manifest/commit에 키 값 금지. 기존 Toss credential helper 활용 가능; DART도 명시적 set_api_key 또는 프로세스 내부 환경 주입. 재시작/계정 설정 변경 불필요.
- MCSVR main worktree HEAD aad5e3f, AGENTS.md, doc/specifications.md, full_archive/runner.py 및 test_runner.py에 기존 미커밋 변경 확인. 여러 기존 untracked archive 존재. 절대 reset/stash/clean/checkout 덮어쓰기 금지. 최신 origin/main 기반 새 worktree 사용. intraday branch 6cfb81b의 코드만 선택적으로 참조/통합, 전체 branch merge 금지(별도 승인). 기존 1m cache 및 archive 불변.
- 상세 실행 계획 및 승인 대상: [OMP execution plan](20261208-warning_preview_momentum-r01-plan.md). P0 실행 위임 승인 완료.

### 2026-12-08 사용자 승인 및 위임
P0 최근 공시 표본은 2026-09-01~2026-12-07 양 끝 포함, 과거 표본은 2020년 1월. OpenDART 전 시장 검색의 최대 3개월 제약에 맞춰 2026-09-01~11-30 및 12-01~12-07로 분리하고 페이지 전체를 수집·중복 대사한다. 본 연구 목표 공시 기간 2020-01-01~2026-11-30, 미완료 horizon은 censored. P0 실행 승인; P1~P3 및 대량 수집은 H03/H04 검토 이후 별도 승인. Toss 기존 모듈은 Strategy Block Store 정식 등록이 필수인 P1 수용 기준: provider.price.toss 및 재사용 가능한 cache 구현을 blocks/store.yaml에 실제 callable/module/test/contract locator와 함께 등록. 전략 역의존 제거 및 기존 1m 호환·1d 검증 후 등록하며 P0에는 실제 구현/등록하지 않는다. OMP는 doc/architecture-vnext.md를 필수 참조하고 블록 카테고리/역할별 인터페이스/2×2 분류/직접 Python import/YAML 비실행 명세/기존 Runtime 보존을 따른다.
