# Specifications

## 0. Active specification delta

- **공통 Framework**: [Framework Reporting Baseline V3 (2026-11-30)](reporting/spec-reporting-baseline-v3.md). 전략 독립적인 실행/분석/Reporting 요건 및 완료 검증 기준. 기존 Core, DB, Reporting 계약 상속.
- **개별 연구 (별도 명세)**: [Momentum Trend r01 carry-over](strategies/spec-momentum-carryover.md). 전략 집합, 연구 데이터/기간, 비교 조건 및 연구별 미확정 사항. Framework 요건과 분리하여 관리한다.
- 현재 운영 기준: `gold_trend_research/r01/20261201-0002` 공식 FULL common baseline. 이후 새로운 전략은 기존 Framework/DB/Reporting 계약을 재사용하되 이 Run의 전략, 자산, 기간을 자동 승계하지 않는다.
- GitHub Pages: [Run 단위 Index 게시 규약](reporting/catalog-pages.md). 별도 Strategy/Case 성과 리스트 없음. Strategy ID + 순차 Revision, 기존 Run ID 및 1 Run = 1 논리 Dashboard 규약을 적용한다. Baseline 표시 및 FULL/LITE ID 발급 규칙 통일은 보류한다.
- 명세 기록은 구현/실행/승격 승인이 아니다.


## 1. Scope

v1은 자유로운 Python Strategy를 실행하고, Portfolio 회계 상태와 체결 기록을 유지하며, FFN 분석용 performance series를 생성하는 최소 백테스트 코어를 구현한다.

## 2. Inputs

### Market data

market data source는 연구별로 명시한다. FULL 운영 기본은 MCSVR의 읽기 전용 SQLite `D:/WORKSPACE/DB/stock.db`이며, LITE는 기존 FDR/Yahoo Finance 등 승인된 source를 선택한다.

- 기존 Local MySQL loader는 호환 경로이며 신규 FULL 저장 모델의 기본이 아니다.
- 접속 정보는 repository에 저장하지 않고 별도 `.env`로 제공한다.
- `MarketDataConfig`는 source, 명시적 symbol mapping, price column, coverage 설정을 관리한다.
- source별 ticker 차이는 명시적 mapping만 허용하며 자동 추측하지 않는다.
- 모든 loader는 timestamp index와 symbol별 가격 정보를 가진 normalized DataFrame을 Runtime에 전달한다.
- Runtime core와 Strategy는 SQLite, MySQL 및 on-demand source에 종속되지 않는다.

### Global execution settings

fee와 slippage는 v1에서 복잡한 model/object hierarchy를 만들지 않고 **전역 설정값**으로 둔다.

예:

```text
FEE_RATE
SLIPPAGE_BPS
```

실제 값은 코드 한 곳의 공통 설정에서 변경할 수 있어야 하며 Strategy별로 별도 구현하지 않는다.

### Strategy

Strategy는 일반 Python 코드로 작성한다. v1 구현과 검증을 위한 Sample Strategy를 함께 제공한다.

#### Sample Strategy

```text
Portfolio
- KODEX 미국S&P500: 70%
- ACE KRX 금현물: 30%

Initial Deposit: 10,000,000 KRW
Rebalancing: Monthly
Period: 2021-01-01 ~ 2026-08-01
```

- Sample Strategy는 위 목표 비중으로 최초 투자하고 월 단위로 70/30 목표 비중에 맞춰 리밸런싱한다.
- 실제 DB 조회에 사용하는 symbol/ticker 값은 Local DB의 저장값에 맞춰 연결한다.
- 이 Sample Strategy는 엔진의 고정 Strategy 형식이 아니라 v1 동작 검증을 위한 예제다.

### Optional external cash flow

Runtime은 필요 시 입금/출금 같은 external cash flow를 입력받을 수 있어야 한다.

## 3. Strategy requirements

- Strategy는 일반 Python 코드로 작성 가능해야 한다.
- 고정 Strategy DSL을 요구하지 않는다.
- Runtime에서 호출 가능한 최소 인터페이스만 요구한다.
- Strategy는 현재 market data, 현재 timestamp까지의 normalized `history` DataFrame, 필요한 Portfolio 상태를 읽을 수 있어야 한다.
- `history`에는 미래 row가 포함되어서는 안 되며 별도 history DSL을 만들지 않는다.
- Strategy는 매매 의사결정을 Runtime에 전달한다.
- Strategy가 Portfolio 내부 상태를 직접 변경해서는 안 된다.

## 4. Portfolio requirements

Portfolio는 최소한 다음 상태를 유지한다.

```text
cash
positions[symbol] = quantity
```

필수 동작:

- Fill 반영
- 매수 시 cash 감소 및 position 증가
- 매도 시 cash 증가 및 position 감소
- 현재 market price를 이용한 total portfolio valuation

같은 symbol을 여러 번 거래해도 position은 aggregate quantity로 정확히 유지되어야 한다.

Lot은 core에서 관리하지 않는다. 차수별 진입 등 특수 전략에 필요한 별도 상태는 해당 Strategy에서 필요에 따라 관리한다.

## 5. Fill requirements

Runtime은 체결마다 Fill을 생성한다.

최소 필드:

```text
timestamp
symbol
side
quantity
reference_price
fill_price
fee
```

요구사항:

- fee/slippage 적용 결과가 Fill에 반영되어야 한다.
- Fill과 Portfolio 상태 변경은 일관되어야 한다.
- 생성된 Fill은 실행 순서대로 보존되어야 한다.

## 6. Runtime requirements

Runtime은 각 입력 step에서 백테스트를 진행한다.

필수 책임:

- 현재 timestamp/market data 설정
- Strategy 실행
- 매매 요청 처리
- execution price 결정
- 전역 fee/slippage 설정 적용
- Fill 생성 및 Portfolio 반영
- external cash flow 반영
- Portfolio valuation
- performance series 갱신
- Runtime instance의 `run()`은 한 번만 허용하며, 재호출은 `BacktestError`를 발생시킨다.

입력 데이터 주기를 daily로 가정하지 않는다.

`run(..., start=...)`는 warm-up data를 허용한다. `start` 이전 row는 Strategy history에만 제공하며 주문, Portfolio, fills, equity, performance에는 반영하지 않는다. `start=None`이면 모든 row를 기존처럼 실행한다.

## 7. Fee and slippage

v1은 간단한 global 설정을 지원한다.

예:

```text
FEE_RATE
SLIPPAGE_BPS
```

요구사항:

- fee는 Portfolio cash와 performance에 반영되어야 한다.
- slippage는 reference price와 실제 fill price의 차이로 반영되어야 한다.
- buy/sell 방향에 맞게 불리한 execution price를 적용할 수 있어야 한다.
- v1에서는 별도의 FeeModel/SlippageModel 객체 계층을 만들지 않는다.

## 8. External cash flow

Runtime은 입금/출금 같은 external cash flow를 반영할 수 있어야 한다.

요구사항:

- external flow는 Portfolio cash/value에는 반영된다.
- external flow 자체는 투자수익으로 계산되지 않는다.

예를 들어 가격 변동 없이 현금만 추가 입금한 경우 performance index는 상승하지 않아야 한다.

## 9. Performance series

Runtime은 FFN 입력용 synthetic performance index를 생성한다.

요구사항:

- valuation step마다 한 값을 기록한다.
- 시작 기준값은 100이다.
- external cash flow를 제거한 투자성과를 표현한다.
- fee/slippage로 발생한 경제적 손실은 performance에 반영한다.
- pandas time series 형태로 FFN에 직접 전달할 수 있어야 한다.

기본 계산 개념:

```text
period_return = current_value / (previous_value + net_external_flow) - 1
performance_index = previous_index * (1 + period_return)
```

## 10. Pre-start reference point

첫 실행 step 이전에 performance index 100의 synthetic reference point를 둔다.

요구사항:

- 첫 step의 거래비용/손익이 전체 성과에서 누락되지 않아야 한다.
- reference point를 '하루 전'으로 하드코딩하지 않는다.
- 입력 데이터 주기에 관계없이 첫 valuation step 이전의 논리적 기준점으로 처리한다.

## 11. FFN integration

- 단일 백테스트의 performance series를 FFN에 전달해 성과 통계를 얻을 수 있어야 한다.
- 여러 백테스트의 performance series를 FFN을 통해 비교할 수 있어야 한다.
- FFN은 Runtime이나 Portfolio 회계를 수행하지 않는다.

## 12. Monthly turnover

성과 분석의 `avg_monthly_turnover`는 다음 canonical 정의를 사용한다.

```text
monthly_turnover = 0.5 * sum(abs(fill_price * quantity)) / monthly_reference_nav
avg_monthly_turnover = active 기간 모든 calendar month의 monthly_turnover 평균
```

- `monthly_reference_nav`는 해당 calendar month의 active `equity` 관측값 평균 NAV다.
- 거래가 없는 active month도 `0`으로 평균에 포함한다.
- 최초 active timestamp의 초기 포트폴리오 구축 fills는 ongoing turnover에서 제외한다. 같은 달의 이후 거래는 포함한다.
- external cash flow 자체는 turnover numerator에 포함하지 않는다.
- buy/sell notional 합계에 `0.5`를 곱하는 one-way 기준을 사용한다.

## 13. Acceptance checks

v1 구현은 최소한 다음을 검증해야 한다.

1. Sample Strategy가 Local DB market data를 사용해 지정 기간에 실행된다.
2. Sample Strategy가 최초 70/30 목표 비중을 구성하고 monthly rebalancing을 수행한다.
3. 외부 현금 입금만으로 performance index가 상승하지 않는다.
4. 보유 자산 가격 상승은 performance index에 반영된다.
5. fee는 성과를 낮춘다.
6. slippage는 Fill price와 Portfolio cash에 반영된다.
7. 동일 symbol 반복 매매 후 aggregate quantity가 정확하다.
8. 첫 step에서 발생한 거래비용/손익이 performance에 포함된다.
9. fills 기록과 Portfolio 상태가 일치한다.
10. 입력 index가 intraday여도 동일한 core 구조로 실행 가능하다.
11. Strategy history에는 현재 step 이후의 미래 market data가 노출되지 않는다.
12. warm-up row는 history에 포함되지만 첫 active step 이전의 주문, valuation, performance에는 포함되지 않는다.

## 14. Quality requirements

- deterministic: 동일 입력과 설정은 동일 결과를 만들어야 한다.
- debuggable: Strategy 판단, Fill, Portfolio 결과의 경계를 추적할 수 있어야 한다.
- minimal: 실제 반복 요구가 없는 추상화 계층을 선제적으로 추가하지 않는다.
- data-source boundary: v1은 Local MySQL을 사용하지만 market data 조회와 실행 코어의 책임은 분리한다.

## Reporting visual subsystem (separate from research narrative)

공통 HTML Reporting은 [`doc/reporting/specifications.md`](reporting/specifications.md)를 따른다. 이는 아래의 사용자·LLM 해석을 기록하는 Run Analysis / Strategy Report 문서와 별도의 읽기 전용 시각화 기능이다. 기존 FFN 계산값을 그대로 표시하며 Runtime, Strategy, archived run을 수정하지 않는다.

## 15. Strategy and run research reporting

신규 Run의 LITE/FULL 프로파일별 저장 형식, Research Output 적용 범위, 데이터 접근/검증/게시 계약은 [Run Output Contract](run-output-contract.md)를 따른다. LITE는 기존 GitHub Actions 및 작은 CSV archive를 유지하고, FULL은 MCSVR SQLite archive와 승인된 연구 산출물을 사용한다. 기존 Run은 불변 보존한다. 대용량 Raw는 AI 컨텍스트에 직접 로딩하지 않는다. 이 계약은 Runtime/FFN 계산 책임을 변경하지 않는다.

### Run Analysis

LLM이 특정 run을 분석한 경우 다음 위치에 기록한다.

```text
runs/<strategy_id>/<revision>/<run_id>/llm-analysis.md
```

Run Analysis는 해당 실행을 중심으로 다음 내용을 기록할 수 있다.

- Key Results
- Interpretation
- Implications
- Hypotheses / Provisional Conclusions
- Risks / Limitations
- Next Questions / Steps
- Agreed Insights

`Agreed Insights`는 자동 생성하지 않고 User와의 후속 논의를 통해 합의된 내용을 기록하며 마지막 섹션에 둔다.

계산/실행 산출물은 Agent가 생성하고 `llm-analysis.md`는 LLM이 작성한다. Agent는 `llm-analysis.md`를 생성하거나 덮어쓰지 않는다.

### Strategy Report

전략 전역 연구 상태는 다음 위치의 living document로 관리한다.

```text
doc/strategies/reports/<strategy_id>.md
```

Strategy Report는 여러 revision과 run을 관통하여 다음 내용을 누적한다.

- 전략의 시작 배경과 목적
- 핵심 컨셉
- revision/run을 통해 축적된 evidence
- 현재 hypotheses와 provisional view
- risks / open issues
- 다음 전략적 질문
- User와 LLM이 합의한 핵심 insights

Run Analysis와 Strategy Report는 상호 배타적일 필요가 없으며 같은 evidence나 insight를 목적에 맞게 중복 기록할 수 있다.

## 16. FULL Runner 공용화 (2026-12-02 사용자 승인)

### Goal
신규 전략 개발 시 기존 FULL 공통 기능을 재사용하여 전략 고유의 구현 및 검증에 집중할 수 있도록 한다. 일반적인 실행은 공통 FULL Runner 한 곳에서 시작하고, 특화 요구는 필요한 구성 기능만 확장하거나 대체한다. 전략을 DSL, 고정 상속 계층, 신규 plugin/registry로 제한하지 않는다. 함수 조합을 기본으로 하며 정확한 Python API와 내부 구조는 구현자가 기존 코드와 계약을 고려해 결정한다. 구성 기능은 Runner 밖에서도 독립적으로 호출 가능해야 한다.

### Framework 개선 범위 (FW-01~07)
- FW-01 Catalog: 표준 Run archive의 manifest, canonical Run DB, verification 및 artifact에서 등록 정보를 결정적으로 추출한다. 전략/리비전 신규 메타데이터 등 원천에 없는 정보는 연구 설정에서 제공한다. 기존 Catalog schema 2 및 Run schema 3을 유지한다. 전략별 PK 매핑, 등록 SQL, hash 생성, 재등록·복구 구현은 불필요해야 한다. 기존 등록/트랜잭션 함수를 활용하고 필요한 부분만 일반화한다.
- FW-02 Run lifecycle: 기본 staging/실행/검증/export/archive 확정/Catalog 등록 경로 제공. Run ID, 상태, archive 불변성 및 Catalog 정합성·복구는 framework 책임. 유효한 결과는 보존하고 실패 단계만 재시도할 수 있게 하되, 계산·전략 결함이 있는 결과는 새 Run이 필요하다. 완료된 archive 불변. 정식 FULL은 검증 성공 후 Catalog 자동 등록, 개발/테스트는 등록 생략 가능. 게시 및 공식 Baseline 승격은 사용자 별도 승인.
- FW-03 Exporter: 표준 Summary/Annual 기본 제공, Comparison의 대상·방식은 연구별 정의, 기존 기간 분석 재사용, 필요한 부분을 확장/대체 가능. 기존 표준 산출물과 데이터 계약 유지, 추가 산출물 허용.
- FW-04 Validator: DB integrity/FK/schema 및 회계 정합성 기본 필수. 거래비용/체결 시점/정수 수량/지표 replay 등은 해당 연구에 적용될 때 선택하여 기존 공통 함수를 재사용; 전략별 검증 추가 가능. 검증 실행 및 결과 저장 인터페이스 통일. 연구의 승인된 필수 검증은 생략 금지.
- FW-05 Manifest/Verification: 공통 생성기가 Run 식별, 환경·데이터 출처, artifact 경로/hash, 검증 취합 담당. 전략 파라미터/특화 정보/추가 메타데이터 확장 가능.
- FW-06 FULL Runner: 기존 공통 함수들을 조합하는 단일 기본 진입점 제공. 데이터 로딩, warm-up, 전략 실행, 분석/export, 검증의 기본 구현과 필요한 확장/대체 경로 제공. 구성 기능 독립 호출 가능. 기존 Runtime/Portfolio/Writer, DB 및 산출물 계약 유지. 새 거대 프레임워크/별도 상세 사용 가이드/불필요한 추상화 금지. 실제 진입점을 AGENTS.md에 짧게 안내하고 코드 시그니처/docstring/테스트를 사용 예시로 활용.
- FW-07 r02를 공통 Runner에 연결하고 대체된 중복 코드 제거. 기존 r01 실행 경로 및 공식 archive 보존. 기존 경로에서 실제 사용하는 구현은 제거하지 않음. 전략 로직/파라미터/연구 범위를 변경하지 않음.

### 승인된 완료 기준 (KPI)
1. r02와 독립적인 단순 테스트 전략이 동일한 FULL Runner로 실행 가능.
2. 전략에서 Catalog 내부 매핑, 등록 및 복구 로직을 다시 구현할 필요 없음.
3. 공통 Summary/Annual/Manifest/Verification 생성 및 특화 확장 가능.
4. 공통 필수 무결성/회계 검증과 재사용 가능한 선택 검증, 전략별 추가 검증 인터페이스 제공.
5. 기본 Run 수명주기 제공, 필요한 실행 단계 확장·대체 허용. Run 식별, archive 확정, Catalog 정합성은 공통 책임. 등록 실패 및 재시도 시 동일 Run의 정합성 보장.
6. r02에서 대체된 공통 기능 중복 구현 제거.
7. 기존 공식 archive 불변, 기존 유효한 전체 회귀 테스트 및 r02 fixture 통합 테스트 통과; 독립 전략 fixture로 범용성 입증.

### 범위 및 운영
정식 r02 백테스트, 신규 연구 Run, 실제 Catalog 등록, 웹 게시 및 공식 Baseline 승격은 이번 구현 범위에서 제외한다. fixture/임시 archive·Catalog만 사용한다. 기존 archive/stock.db/실제 catalog.sqlite 및 사용자 데이터 수정 금지. 기존 SQL/RAW 제한 및 사용자 UI 검증 원칙 유지. 별도 재사용률·코드줄 수·시간 KPI, 관리 대시보드, 전담 agent, 별도 재사용 계획/보고 문서 없음. OMP는 기존 계획 수립 과정에서 재사용을 고려하고 기존 네이티브 task 분배와 검증을 사용한다. 공용화 후보에 대한 사후 조사는 GPT가 담당한다. 신규 설계 판단이 필요한 경우 보고하고 임의 범위 확장 금지.
