# Run Output Contract (v1.1)

상태: 사용자 승인에 따른 LITE/FULL 프로파일 규약 (2026-11-29). FULL 공통 구현은 후속 작업이다. 기존 LITE 실행 경로는 유지한다.
적용 범위: 모든 신규 연구/백테스트 Run (로컬 OMP/Codex, GitHub Actions 공통).
이 문서는 Run 저장·데이터 교환·검증의 source of truth다. Strategy/Runtime/Portfolio/FFN 계산 계약과 Reporting 계약은 기존 명세를 유지한다. 전략별 연구 명세에서 사용자가 승인한 프로파일 및 연구 질문에 필요한 산출물과 분석 기준을 정의한다.

## 1. 목적과 책임

- Raw Data: 실제 실행에 사용한 가격, 판단, 체결, 회계 및 성과의 재현 가능한 기계 기록. LITE는 기존 CSV archive, FULL은 Run별 SQLite에 저장한다.
- Research Output: 원본 기록과 명시된 분석 규칙에서 프로그램으로 생성하는 연구용 산출물. 필수 범위는 아래 프로파일과 연구 명세를 따른다. GPT, Codex, OMP 및 subagent의 기본 분석 인터페이스다.
- Publication Package: 사용자 승인 범위에 한하여 CSV 또는 SQLite/Research Output에서 결정적으로 추출하는 게시용 파생물. 별도 원천 데이터가 아니며 게시에서 제외된 케이스도 원본에 보존한다.
- AI는 코드/SQL을 작성하고 집계된 증거를 해석한다. 프로그램이 원본을 읽고 계산한다. HTML Reporting은 검증된 데이터만 읽고 투자 계산을 다시 하지 않는다.

## 2. 프로파일, 경로와 불변성

### 2.1 프로파일 선정

| 항목 | LITE | FULL |
| --- | --- | --- |
| 목적 | 간단한 가설 확인, 소규모 비교·검증 | 대규모 케이스/시계열, 반복 정밀 분석 |
| 실행 | GitHub Actions (기존 자동화 유지) | MCSVR OMP (로컬) |
| 원본 | CSV 등 기존 non-DB 형식 | Run별 SQLite (3절) |
| 원본 보관 | GitHub의 작은 Run archive | MCSVR의 내구성 있는 로컬 archive |
| Research Output | 4절의 공통 최소 3종 및 연구별 필요 산출물 | 4절의 기본 5종 및 연구별 조건부 산출물 |
| 게시 | 기존 Actions/Pages 경로 | 승인된 최소 게시용 추출물을 GitHub에 반영하고 공통 Actions/Pages renderer 사용 |

프로파일은 실행 전에 사용자와 연구 목적/예상 데이터 규모/분석 복잡성을 고려하여 결정한다. AI가 임의 변경하지 않으며 고정 용량 임계값은 두지 않는다. 불명확하면 기존 승인된 실행 경로를 유지하고, 신규 연구에서 결정을 필요로 하는 경우 제안한다. LITE가 커져 FULL로 전환할 때 원본 Run을 보존하고 lineage를 기록한다. LITE에 SQLite나 FULL 분석 전체를 강제하지 않는다. 공통 계산·검증·컨텍스트 보호·Reporting 원칙은 양쪽에 적용한다.

### 2.2 경로

LITE: 기존 `runs/<strategy_id>/<revision>/<run_id>/` 내 CSV archive 구조와 기존 renderer 입력을 유지한다. 신규 공통 최소 산출물은 `research/`를 기본 위치로 하되, 기존 runner의 동등한 파일은 명시적 manifest 매핑으로 재사용할 수 있다. 중복 CSV 생성은 불필요하다. 신규 최소 계약 구현 전 기존 실행 경로는 계속 사용 가능하며 미충족 항목만 명시한다.

FULL:

```text
runs/<strategy_id>/<revision>/<run_id>/
  research.sqlite
  research/
    manifest.json
    verification.json
    summary.csv
    comparison.csv
    annual.csv
    regime.csv          # 연구 명세에서 요구 시
    weakness_events.csv # 연구 명세에서 요구 시
  analysis-report.md    # 사용자 요청 시에만
```

Run ID는 기존 YYYYMMDD-NNNN 자동 배정 규칙을 따른다. FULL의 모든 케이스를 같은 Run DB에 저장한다. LITE/FULL 간 ID 충돌을 피하기 위해 공식 archive 등록 시 기존 local/remote identity를 확인한다. 완료된 Run은 불변이다. 기존 CSV Run은 삭제·덮어쓰기·재실행하지 않는다. 마이그레이션은 새 archive directory/Run ID로 생성하며 원본 Run ID 및 input hash를 manifest에 연결한다 (새로운 전략 실행이 아니라 migration이라는 lineage 명시). 동일 원본/계약 버전/설정의 완료된 변환은 재사용하거나 명시적으로 충돌을 보고한다. 임시 경로에서 생성·검증하고 writer 종료 후 원자적으로 확정한다. 실패한 산출물을 latest/official로 승격하지 않는다.

### 2.3 보관 및 게시

- LITE: 기존 GitHub Actions가 작은 CSV 원본 및 연구 결과를 GitHub에 commit하는 방식을 유지한다. 대용량 Raw가 예상되거나 발생하면 무리하게 Git에 올리지 말고 FULL 전환을 제안한다. 임시 Actions runner/기간 제한 artifact를 유일한 보관본으로 삼지 않는다.
- FULL: 전체 SQLite와 Raw/재현 정보는 MCSVR의 내구성 있는 로컬 archive에 보존한다. GitHub에는 사용자 승인된 Research Output, manifest/locator, 소스 및 게시용 최소 추출물만 commit한다. 전체 SQLite, 대량 Raw CSV, 대형 로그, 임시 파일은 Git에 올리지 않는다. 백업/복원 경로와 검증 상태를 기록하며 NAS 등 별도 백업의 도입은 후속 합의 사항이다.
- Cloudflare R2 등 신규 외부 파일 저장소의 도입은 보류한다. 현재 계약을 위해 별도 클라우드 저장소, DB 서비스, API를 구축할 필요가 없다.
- GitHub Pages 게시와 Run 생성/공식 승격은 별도 단계다. FULL은 게시용 추출물을 GitHub에 반영한 후 Actions가 기존 공통 renderer로 읽기 전용 게시한다. 기존 latest locator인 automation/backtest-result.md는 성과 복제 없이 Run identity, profile, 저장 위치, manifest와 승인된 report URL만 지칭한다. 완료/공식 승격에는 필수 산출물 검증 및 원본 보존 확인이 필요하다.

## 3. FULL SQLite 논리 스키마 v1

이 절은 FULL에만 적용한다. LITE에는 DB schema나 DB 변환을 강제하지 않는다.

공통 테이블/뷰 이름, 키, 필수 의미를 유지한다. 물리적 DDL, 타입 제약, migration 및 query 구현은 첫 PoC에서 코드와 테스트로 고정한다. 전략별 확장 테이블은 허용하되 공통 테이블의 의미나 키를 변형하지 않는다. 모든 날짜·시각은 ISO 8601 TEXT로 정규화하고 exchange timezone/valuation calendar는 metadata에 선언한다. 숫자는 REAL/INTEGER, flag는 INTEGER 0/1, JSON은 UTF-8 TEXT, 누락/비적용은 NULL (0으로 대체 금지). 금액/수량/가격/수익률은 원본 정밀도를 보존하고 표시용 반올림을 DB에 적용하지 않는다. 비중/수익률/수수료율은 ratio (0.10 = 10%), MDD는 0 이하, 통화·수량 단위와 비용 기준은 명시한다.

| 이름 | 키 | 최소 필드 / 의미 |
| --- | --- | --- |
| run_metadata | key | key, value_json; Run identity, schema/contract version, 실행 설정·환경·provenance |
| assets | asset_id | asset_id, symbol, currency, source, calendar, price_basis; 기초/실행 자산 매핑은 case metadata에서 구분 |
| input_prices | asset_id, timestamp | asset_id, timestamp, close; open, high, low, volume은 실제 제공 시 보존; warmup 포함 정확한 실행 입력 |
| case_catalog | case_id | case_id, strategy_id, revision, label, parameters_json, start_date, end_date, currency, asset_id(nullable for multi-asset), benchmark_case_id(nullable), case_kind; stable ID, 비교군 관계 |
| position_weights | case_id, timestamp | case_id, timestamp, equity, cash, target_weight, actual_weight; 단일/포트폴리오 전체 투자 노출의 의미·basis 명시; 비적용 target은 NULL; 실제 수량/가격·flow 정보 보존 |
| holdings | case_id, timestamp, asset_id | 실제 종목별 position, quantity, market_value, actual_weight, target_weight(해당 시); 다종목의 경우 필수, 현금과 레버리지 정의는 metadata |
| equity_curves | case_id, timestamp | equity, performance_index, external_flow(해당 시); pre-start reference 포함; DB view 가능하나 원본과 동등해야 함 |
| rebalance_targets | case_id, decision_id | timestamp, decision_id, case_id, prior_ref_close, close, sampled_return, previous_target, new_target, pretrade_weight, trigger_type (해당 전략에서 비적용인 필드는 NULL); 판단/신호와 실행 시점 구분, no-fill 판단도 보존 |
| fills | case_id, fill_id | case_id, fill_id, timestamp, asset_id, side, quantity, reference_price, fill_price, notional, fee, slippage, cost; 원본 sequence와 실제 체결 보존 |
| performance_metrics | case_id | case_id, total_return, cagr, max_drawdown, sharpe, volatility, calmar, avg_actual_exposure, turnover, cost_total; FFN/Runtime 원래 정의 및 단위 유지; 원본 추가 metric 보존 |
| verification | check_id | check_id, status, expected_json, actual_json, evidence; 원본 실행 및 마이그레이션 검증 구분 |

입력 가격이 동일 asset_id에서 서로 다른 source/basis를 사용한다면 별도 stable asset_id로 구분한다. 모든 case-dependent 기록은 case_catalog와 FK로 연결하고 필요 시 asset FK를 둔다. position_weights 및 equity_curves는 날짜 순/케이스 필터, fills 및 rebalance_targets는 case_id와 timestamp로 효율적인 조회가 가능해야 한다. 다종목, 외부 입출금, 부분 체결, short/leverage 등 기존 Runtime의 의미를 단일 자산 long/cash로 강제하지 않는다. 비적용 테이블은 빈 스키마와 명시된 이유를 유지한다. 원본에만 있는 전략별 컬럼·기록·정밀도·초기 reference는 typed 확장 테이블이나 원본 동등 정보로 보존한다. 중복 wide equity CSV는 long-form view로 재구성 가능하되 모든 원본 날짜/값과 대조한다.

## 4. Research Output 적용 범위 및 표준 형식

| 산출물 | LITE | FULL |
| --- | --- | --- |
| manifest.json | 필수 | 필수 |
| verification.json | 필수 | 필수 |
| summary.csv | 필수 | 필수 |
| comparison.csv | 선택 | 필수 |
| annual.csv | 선택 | 필수 |
| regime.csv | 선택 | 조건부 |
| weakness_events.csv | 선택 | 조건부 |

선택/조건부 산출물은 연구 질문 및 사용자 승인 명세에 따라 생성한다. FULL에서 regime/weakness는 명시적 분석 기준이 정의되고 연구에 필요할 때 요구한다. 특정 연구에서 승인한 산출물은 해당 Run의 필수 요건이 된다. 현재 gold_trend_research/r01/20261129-0005 피라미딩 마이그레이션은 이미 합의한 7종 모두 필수다. 선택 항목 미생성은 manifest에 적용 여부와 이유를 남기고 불필요한 빈 파일을 강제하지 않는다. 필수 분석을 실제 수행했으나 0건이면 header-only 및 상태/사유/coverage를 기록한다. 필수 데이터 부족이나 규칙 미정은 incomplete/blocked로 보고하고 성공으로 선언하지 않는다.

아래 필드/형식은 생성되는 표준 산출물의 계약이다. FULL은 공통 스키마와 SQL 기반 exporter를 사용한다. LITE는 기존 FFN/CSV 계산값을 프로그램으로 재사용하고, 기존 파일과 컬럼 의미가 동등할 때 manifest의 경로/필드/단위 매핑으로 제공 가능하다. 형식 호환을 위해 기존 renderer를 깨거나 대규모 분석을 추가하지 않는다. 최소 3종을 아직 제공하지 않는 기존 workflow는 전환 대상이며 작동하는 기존 경로를 즉시 중단하지 않는다.

모두 UTF-8, CSV header 및 고정 core 컬럼 순서(명시적 LITE 호환 매핑 제외), ISO 날짜, ratio 단위, 빈 셀=NULL. case_id 등 안정적인 키로 정렬하고 extension 컬럼은 뒤에 추가한다. FULL은 SQL query/view를 기본으로 하고 LITE는 기존 CSV 및 결정적 프로그램을 사용한다. FFN 등 기존 canonical 계산 및 Python 후처리는 필요 시 사용한다. Reporting 또는 LLM이 수치를 재작성하지 않는다. 동일 입력/분석 규칙에서 계산값이 재현되어야 한다 (생성시각 등 운영 metadata는 예외).

### manifest.json

필수 top-level: contract_version, profile (LITE/FULL), schema_version (FULL은 SQLite schema version, LITE는 해당 없으면 null), run_id, strategy_id, revision, mode, status, lineage, execution, inputs, cases, analysis_rules, artifacts, limitations.
- lineage: 원본 Run identity/hash (migration 여부), 코드 Git SHA 및 dirty 상태/소스 hash, 실행 종류.
- execution: requested/actual 기간, warmup, timezone/calendar, initial NAV, currency, signal/fill timing, 비용, cash yield, 환경·dependency 및 metric basis.
- inputs: source, symbols, coverage, rows, sha256, 정확한 snapshot/복원 locator.
- cases: case count, 전략/비교군 ID 및 파라미터 조회 위치. 큰 catalog는 FULL의 DB 또는 원본 archive에 두고 JSON에 전부 나열하지 않는다.
- analysis_rules: exporter version (해당 시), 비교군, 선택/조건부 산출물의 적용 여부 및 이유, regime/event rule id와 parameter/시점/단위 (해당 시).
- artifacts: 파일 상대경로, bytes, sha256 (manifest 자기 자신 제외), row count/coverage, status, 접근/보관 locator. DB hash는 확정된 닫힌 파일 기준.
- status: completed / failed / blocked (완료 전 임시 상태는 staging). 제한 및 실행 가정 명시. 비밀정보·credential 금지.

### verification.json

필수 top-level: run_id, contract_version, status, checks, limitations. 각 check: check_id, status (pass/fail/not_applicable), expected, actual, evidence. 테스트 범위/통과 건수, 데이터/키/수치 대조, output coverage, 재현성, context limit 검증을 포함한다. FULL은 DB integrity/foreign_key 검증을 추가한다. LITE는 비적용 DB 검증을 수행하지 않는다. 기존 Run의 검증은 출처를 구분하여 보존하고 새로 수행한 검증과 혼동하지 않는다.

### summary.csv

한 행 = case_id. core header:
```text
case_id,asset_id,strategy_label,case_kind,start_date,end_date,total_return,cagr,max_drawdown,sharpe,volatility,calmar,avg_actual_exposure,turnover,cost_total
```
Runtime/FFN 기록을 사용하고 누락 시 실제 비적용/미제공을 명시한다. Gross/net 및 turnover 산식을 manifest에 선언한다. case count와 catalog 일치.

### comparison.csv

한 행 = 명시된 left/right case pair. core header:
```text
comparison_id,left_case_id,right_case_id,benchmark_type,is_ex_post,cagr_left,cagr_right,cagr_diff,max_drawdown_left,max_drawdown_right,max_drawdown_diff,sharpe_left,sharpe_right,sharpe_diff,avg_exposure_left,avg_exposure_right,avg_exposure_diff
```
차이는 left-right; MDD 차이 양수는 개선. 동일 평가 기간과 통화/basis 확인. ex-post exposure match는 설명용 비교군으로 표시하며 실거래 가능성을 주장하지 않는다.

### annual.csv

한 행 = case_id/year. core header:
```text
case_id,year,start_date,end_date,return,max_drawdown,sharpe,avg_exposure,n_observations,is_partial
```
연속 실행 경로에서 집계 (연초 전략 reset 금지). 첫 관측 직전 NAV/flow-adjusted reference를 사용하며 연도·부분 연도·지표 basis 명시.

### regime.csv

한 행 = case_id/regime_id (동일 규칙 버전). core header:
```text
case_id,regime_id,rule_id,n_observations,start_date,end_date,asset_return,strategy_return,benchmark_return,relative_return,avg_exposure
```
기초자산 또는 사전 지정 시장 proxy에 근거하고, 적용 시점에 관측 가능한 데이터로 분류한다. 비연속 국면의 수익률 집계/복리 및 relative_return 산식을 기록하고 연속 구간 CAGR처럼 표시하지 않는다. 초기 warmup 미분류를 별도 표시. 고정 chronological segment는 추가 산출물/명시적 rule로 보존 가능하나 임의 market regime으로 이름 붙이지 않는다. 126거래일 ±10% 분류는 후보이며 아직 승인된 공통 rule이 아니다.

### weakness_events.csv

한 행 = stable event_id/case_id/비교군/탐지 규칙. core header:
```text
event_id,case_id,benchmark_case_id,event_type,rule_id,start_date,trough_date,end_date,is_open,asset_return,strategy_return,benchmark_return,relative_return,start_exposure,end_exposure
```
후보 taxonomy: DRAWDOWN, RELATIVE_DRAWDOWN, HIGH_EXPOSURE_CRASH, MISSED_REBOUND, CASH_LOCK, WHIPSAW. 모든 전략에 모든 유형을 강제하지 않는다. rule_id별 임계값, 기준가격/비중 시점, 구간 경계, peak/trough/recovery, 중복/병합, 상대수익률, 종료 미회복 처리와 min observation 기준을 전략 명세에 선언한다. event 탐지는 사후 진단과 거래 신호를 구분한다. 아직 사용자 합의되지 않은 수치·이벤트 규칙을 임의로 확정하거나 결과를 보고 최적화하지 않는다. 승인된 rule만 계산하며 미승인 rule은 manifest에 blocked/pending으로 표시한다. 빈 결과와 분석 미수행을 구별한다.

## 5. AI 컨텍스트 및 SQL 접근 계약 (MUST)

GPT, Codex, OMP 및 모든 subagent에 동일하게 적용한다.

- 대용량 원본 CSV/DB/로그 전체를 read/cat/Get-Content, dump, DataFrame print, tool result, 첨부 또는 프롬프트로 직접 읽거나 전달하지 않는다. LITE의 소량 요약/파일 조회는 아래 반환 한도 내에서 허용한다. raw 파일을 다루는 것은 deterministic 프로그램의 책임이다. base64·압축 텍스트·분할 읽기 반복으로 우회하지 않는다.
- 신규 작업은 manifest의 필요한 키와 verification의 요약, summary/comparison의 관련 case만 조회한다. 헤더/schema/key/row counts 및 hash는 프로그램으로 확인한다. 샘플은 기본 5행.
- 정밀 분석은 FULL에서 host-local read-only SQL로 filter, join, window, group, aggregate하고, LITE에서는 기존 CSV를 Python 등 결정적 프로그램으로 필터·집계한 뒤 필요한 컬럼만 반환한다. 기본 최대 100행 AND 10,000 UTF-8 bytes (header 및 응답 metadata 포함). LIMIT만으로 충분하지 않다. FULL 공통 query utility 또는 LITE 제한된 프로그램 조회에서 반환 행/바이트 제한, 명시적 truncation/total-or-unknown 표시, timeout(기본 30초)을 적용한다. wide result/long text도 byte cap 적용. stdout/stderr 및 오류 진단도 제한하며 전체 원본 출력 금지.
- 더 큰 결과가 필요하면 프로그램에서 파일로 export하고 AI에는 경로/행 수/bytes/hash/요약만 반환한다. 이후 필요한 구간을 별도 질의한다. 컨텍스트 cap은 자동 페이지 전체 순회로 우회하지 않는다.
- SQLite CLI -readonly, Python sqlite3 read-only URI, OMP native read, AgentDock exec 등을 사용할 수 있다. 단, native tool의 출력 한도가 공통 한도보다 크면 제한된 SQL/공통 wrapper를 경유한다. OMP 자체를 다른 LLM 추론을 위한 중계기로 호출할 필요가 없다.
- 확정 DB 조회는 read-only. 공통 query utility는 DB path를 허용된 Run root로 제한하고 SELECT/읽기 전용 조회만 허용하며 ATTACH/extension loading/쓰기/위험 pragma 등은 허용하지 않는다. query timeout/cap은 편의 기능과 별개의 필수 경계다. 임의 원격 DB 공개나 새 서비스 설치는 별도 승인.
- 프로그램 내부의 streaming/chunk 처리·집계·전체 DB 읽기는 허용한다. migration/export 프로세스의 memory/IO 비용과 AI context 소비를 혼동하지 않는다.

## 6. FULL Migration / 검증 / 신규 Run 적용

1. FULL 최초 PoC는 gold_trend_research/r01/20261129-0005 전체 72 case의 기존 로컬 Run을 대상으로 한다. 분석용 7종과 공통 SQLite 구조를 구현한다. 동적 역추세도 원본에는 보존한다. 게시 대상과 저장 대상은 분리한다.
2. 원본 헤더·타입·행 수·key·SHA-256을 프로그램에서 수집한다. 정해진 타입 mapping, chunk insert, transaction, FK/index로 임시 SQLite에 적재한다. 없는 값은 NULL, 예외는 카운트와 제한된 샘플로 기록. 원본의 numeric precision과 관계를 보존한다.
3. integrity_check, foreign_key_check, unique keys, source/output row counts 및 모든 원본 필드의 의미/값을 기계적으로 대조한다 (수치 허용오차는 명시). NAV/cash/quantity/fills/cost/target/reference/calendar 등 기존 실행 불변식을 검증한다. wide-long 변환 및 pre-start/flow 처리 확인. 기존 run의 FFN 수치/annual/comparison을 재현하며 전략을 다시 실행하지 않는다.
4. 최초 PoC는 Research Output 7종 생성 및 key/coverage/타입/정렬/재현성 검증. 이후 FULL은 4절 및 해당 연구에서 승인한 필수 범위를 검증한다. regime/event rule은 사용자 합의 후 versioned fixture와 synthetic edge tests로 검증한다. 실패 또는 미승인 필수 rule은 완료로 숨기지 않는다.
5. GPT의 AgentDock 경유 SQL, OMP native read 또는 wrapper, Codex CLI/query 방식의 작동 및 출력 cap을 실제 테스트한다. 최초 PoC 완료 조건은 7종과 DB 계약, 원본 보존, 전체 케이스 보존, 검증 통과, 내구성 있는 archive locator.
6. 이후 신규 FULL Run은 공통 writer/exporter/query/validator를 재사용하고 직접 DB 기록을 우선한다. 전략별로 유사한 exporter를 복제하지 않는다. 전략 구현 요청 및 실행 의뢰에 프로파일, 필요한 산출물과 분석 rule을 포함하고 완료 검사에 사용한다. 공통 모듈 위치/API 및 FULL 게시용 adapter는 구현 시 별도 검증한다. 기존 LITE Actions의 CSV 실행/게시 경로를 DB로 전환하지 않는다. LITE는 기존 계산·보관 흐름에서 4절의 최소 산출물과 공통 검증/컨텍스트 원칙을 충족하도록 필요한 부분만 점진 적용한다. 기존 Run의 재현 경로는 유지하며 구현되지 않은 신규 계약 요건은 명시한다.

## 7. 버전 관리

이 계약은 v1.1이다 (SQLite 논리 스키마 v1 유지). v1의 모든 Run SQLite/7종 강제 규정은 본 프로파일 규칙으로 대체한다. 필수 이름/키/의미·단위 변경은 호환성 영향과 migration 계획을 명시하고 사용자 합의 후 버전을 변경한다. nullable extension은 versioned manifest에 기술한다. Run별 profile, contract version 및 적용되는 schema/exporter/rule version과 source hashes를 고정한다. 기존 Run의 원본/계산 결과/공식 지표는 재작성하지 않는다. 이 문서 승인 자체는 DB 구현, 기존 Run migration, Actions 배포 또는 Pages 게시 완료를 의미하지 않는다.
