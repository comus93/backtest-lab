# Spec Delta: Backtest-Lab Framework Reporting Baseline V3

- 작성일: 2026-11-30
- 상태: 2026-12-01 공식 FULL common baseline `20261201-0002` 승인·검증 완료. 사용자 승인 비교 Reporting 개선을 반영하며, 상충하는 이전 문구는 12절 변경 추적에 따라 대체한다. 실제 UI 검증은 사용자 담당이고 OMP 완료는 비UI 범위와 검토용 HTML 준비를 뜻한다.
- 적용 대상: Backtest-Lab 공통 실행/분석/Reporting 계약. 신규 FULL 리포트의 필수 기능과 LITE에서 해당되는 기능을 정의한다. 개별 연구의 전략 집합, 파라미터, 자산, 기간, 검증 표본은 전략 명세 소관.
- 기존 계약: [Core](../specifications.md), [Reporting v2](specifications.md), [Reporting Architecture](architecture.md), [DB Baseline v2 rev 2.1](../database/specifications.md), [Run Output Contract](../run-output-contract.md)
- 회귀 참조: 기존 R01과 PSAR Golden Master. 구체적인 연구 검증 대상은 [별도 전략 Delta](../strategies/spec-momentum-carryover.md)에 정의한다. 과거 Run 및 공개 URL은 불변.
- 본 문서는 후속 변경의 구현 완료 선언이 아니다. `20261201-0002`의 비UI 구현/검증과 공식 baseline 지정은 완료되었고, 실제 UI 검증은 사용자 담당이다. 승인된 변경 범위는 본 Delta를 따르며, 변경하지 않는 부분은 기존 명세를 상속한다.

## 1. Objective

개인 투자 연구자가 동일 자산의 여러 전략을 비교하고 매수/매도, 수익, 위험, 투자 비중, 취약 구간을 직접 확인한다. DB 재구성으로 기존 필수 Reporting 기능이 사라지는 회귀를 방지한다. 데이터 저장 모델의 변경과 사용자 기능의 변경은 별개다. DB 검증 PASS는 Reporting 검증 PASS를 뜻하지 않는다.

성공은 기존 R01의 유용한 분석/시각화 기능을 계승하고, schema v3에서 이진 매매와 부분 매매를 동일한 공통 Reporting 계약으로 지원하는 것이다. 신규 투자 알고리즘 개발이나 DB 재설계가 목적은 아니다. 프레임워크는 전략/자산/기간/파라미터를 하드코딩하지 않으며 연구별 계약을 입력으로 받는다.

### 책임 경계

| 영역 | 책임 | 계약 |
|---|---|---|
| 연구 실행 | 기존 전략 및 Runtime, 데이터 검증, Run 기록 | 검증된 입력, 결정, 체결, 상태, 지표 |
| 연구 분석 | FFN, P&L, Annual Returns, 취약 구간 | 저장된 실행 결과에 대한 검증된 분석값 |
| Reporting | 읽기 전용 변환, 차트 조합, UI, 게시 | 실행/분석 결과의 정확한 표현 |

## 2. Tech Stack

Python >=3.11, uv 기존 환경, SQLite, pandas, FFN, Bokeh standalone HTML, pytest, GitHub Actions/Pages. MCSVR 기존 환경 실측: Python 3.12.13, SQLite 3.53.1, pandas 3.0.5, ffn 1.1.5, Bokeh 3.10.1, pytest 9.1.1. 이는 관측 버전이며 신규 버전 고정 또는 설치 요건이 아니다.

FULL: MCSVR의 기존 stock.db 읽기 전용 및 Run별 SQLite. Catalog schema v2 / Run schema v3, INTEGER 물리 키, zero Views, sparse holdings 등 기존 DB 명세 준수. LITE: 기존 경량 경로 유지. FULL/LITE는 저장 계약 준수 기준이며 호스트와 규모의 구분이 아니다.

## 3. Commands

MCSVR Windows 기존 repo root에서 실행한다. 아래는 기존 실행 환경의 명령이며 이 명세 저장 단계에서는 backtest를 실행하지 않는다.

```powershell
$py = ".venv/Scripts/python.exe"
& $py -m pytest -q
& $py -m pytest -q tests/test_core.py tests/test_analysis.py tests/test_analysis_windows.py tests/full_archive
& $py -m pytest -q tests/test_chart_composer.py tests/test_selectable_trade_charts.py tests/test_optimized_full_report.py tests/test_reporting_common.py tests/test_reporting_golden.py tests/test_multi_asset_weekly_sma_reporting.py tests/test_psar_reporting.py tests/test_catalog_pages.py tests/test_research_index.py
& $py -m pytest -q tests/strategies/gold_trend_research tests/strategies/multi_asset_weekly_sma
& $py -m backtest_lab.full_archive.native_pipeline --help
git diff --check
```

현재 native pipeline의 CLI는 위 --help로 확인한다. 후속 Run 및 preview 생성 명령은 구현 계획에서 실제 CLI를 확인한 뒤 정확한 인수와 함께 기록한다. 기존 Run ID를 고정하거나 검증되지 않은 기존 staging을 공식 승격하지 않는다. `20261201-0002`는 2026-12-01 사용자 승인된 공식 baseline 예외다. 신규 linter, CI 변경, 패키지 설치는 요구하지 않는다. UI 실제 브라우저/스크린샷/시각·사용성 검증은 사용자가 담당한다. OMP는 브라우저를 실행하거나 해당 검증을 TODO/완료 게이트로 등록하지 않는다. 코드·데이터·HTML 구조/정적 모델/회귀 테스트 및 검토용 HTML 생성은 OMP가 수행한다.

## 4. Project Structure

| 경로 | 책임 |
|---|---|
| src/backtest_lab/core.py | 공통 Runtime, Portfolio, fills, performance |
| src/backtest_lab/strategies/multi_asset_weekly_sma/r01.py, line_break.py | 기존 SMA105/3LB 로직 참조 및 재사용 |
| src/backtest_lab/strategies/gold_trend_research/ | Momentum Trend 실행/분석 |
| src/backtest_lab/full_archive/ | FULL SQLite 저장, 조회, 검증, export |
| src/backtest_lab/reporting/composer.py | 공통 Layer/Glyph 조합 |
| src/backtest_lab/reporting/optimized_full_report.py | 신규 FULL 어댑터/리포트 |
| src/backtest_lab/reporting/gold_trend_research_report.py, selectable_charts.py | 기존 R01 표현/동작 회귀 기준 |
| tests/full_archive/, tests/strategies/, tests/test_*report*.py | 실행/분석/Reporting 검증 |
| doc/database/, doc/reporting/, doc/strategies/ | 명세와 근거 |
| data/catalog.sqlite, runs/<strategy>/<revision>/<run_id>/ | 로컬 저장, 원본 불변 |
| publication/, .github/workflows/ | 승인된 게시 산출물, Pages |

## 5. Code Style

기존 Python typed interfaces, snake_case, Layer/Glyph 모델을 재사용한다. 공통 renderer는 전략명으로 알고리즘을 분기하지 않는다. 어댑터가 데이터 단위, 표시 메타데이터, 거래 유형을 전달한다. 예시(기존 composer 사용 방식):

```python
composer.add(line_layer(
    "sma", "SMA105", sma.sma105,
    unit=currency, basis="105 trading-day adjusted Close",
    color="#b98a42", width=1.6,
))
```

FFN, Runtime, 데이터 원천의 정의를 바꾸지 않는다. SQL은 read-only parameterized query, 식별자 allow-list, AI 조회 기본 5행/최대 100행 및 10,000 UTF-8 bytes, 30초 제한. 원시 전체 데이터를 모델 컨텍스트로 읽지 않는다.

## 6. Functional Requirements

### 6.1 공통 실행 및 분석 계약

아래 EX ID는 기존 Delta의 추적성을 유지하기 위해 보존하되, 개별 연구의 구체적인 전략 선정과 실행 조건은 별도 전략 Delta로 이동한다.

| ID | 필수 요건 |
|---|---|
| EX-01 | 연구별 명세에서 지정한 전략, 자산, 파라미터, 실행기간 및 Case를 실행하고 식별할 수 있어야 한다. 프레임워크는 특정 전략 집합이나 자산 수를 강제하지 않는다. |
| EX-02 | 신규 실행 대상의 추가/제외와 과거 Run의 보존은 별개다. 과거 Run/Case/성과/URL을 변경하거나 삭제하지 않는다. |
| EX-03 | 전략 및 비교군 메타데이터를 명시적으로 전달한다. 사후 보정된 비교군은 ex-post로 구분하고 보정 기준 및 실제 노출을 제공할 수 있어야 한다. |
| EX-04 | 기존 Strategy 인터페이스와 Runtime을 재사용한다. 신호 시점과 체결 시점을 분리하고 해당 전략 명세의 실행 규칙을 보존한다. 특정 알고리즘이나 체결 규칙을 프레임워크에 강제하지 않는다. |
| EX-05 | 입력, 실행기간, 초기 자본, 비용 및 체결 가정은 연구별 명세에 따라 기록한다. 비교군 간 동일 조건 또는 차이와 근거를 명시한다. 다른 기간의 기존 성과를 복사하지 않는다. |
| EX-06 | 전략이 요구하는 warm-up 및 데이터 커버리지/가격 기준을 검증한다. 부족할 경우 명시적 실패/제약 보고. 무단 기간 축소, 미래 데이터 사용, 임의 source 혼합 금지. 특정 warm-up 기간/출처는 연구별 명세 소관이다. |
| EX-07 | FULL은 표준 schema v3에 실제 실행 결과 직접 기록. case_state, asset_holdings, decisions/targets, fills, 공통 OHLC 및 필요한 지표 메서드/파라미터/재현 조건 메타데이터 활용. 지표 전체 계산값의 영구 저장은 기본적으로 하지 않는다. 기존 DB 확장 계약에 따라 동일 메서드 및 입력으로 재현 검증한다. 기존 DB 덮어쓰기 금지. |
| EX-08 | FFN 성과 정의 유지. 필수 Summary, 선별 FFN 통계, 연도별 수익률/부분기간 및 비용 포함 P&L을 분석 단계에서 산출·보존한다. |
| EX-09 | 전량 진입/청산의 Trade P&L은 실제 완료된 포지션 순손익/수익률; 미청산의 실현 손익 생성 금지. 부분 매매 및 B&H는 Monthly Portfolio P&L(월별 NAV 손익, 실현·미실현 포함; 외부 현금흐름 분리/조정). 월별 금액 합계는 검증된 전체 순손익과 일치해야 한다. |
| EX-10 | 연구가 요구하는 benchmark/underperformance/regime 분석 계약을 지원한다. 방법, window, 순위, 기간, 기준 및 계산 결과는 해당 연구 명세에서 정의하고 분석 단계에서 보존한다. Reporting에서 재랭킹하지 않는다. |

### 6.2 공통 Reporting: 필수 화면 순서 및 표시 정책

| 순서 | 컴포넌트 | 기본 |
|---|---|---|
| 01 | Performance Summary | 표시 |
| 02 | Strategy (Primary) / Compare / Description | 표시 |
| 03 | Actual Fills + Indicator Overlay (Full Period 리셋은 legend 행) | 항상 표시 |
| 04 | Alternative Chart (3LB 등, 데이터가 있을 때) | 접힘 |
| 05 | Performance (%) | 펼침 |
| 06 | Relative Performance | 접힘, 용량 문제 시 제거 우선 |
| 10 | Strategy Exposure (%) | 펼침 |
| 07 | P&L | 펼침 |
| 08 | MDD | 펼침 |
| 11 | Annual Returns | 표시 (Show/Hide 체크박스, 기본 Show) |
| 12 | FFN Comparison Summary | 표시 |
| 13 | Underperformance / Regime (해당 연구에서 제공 시) | 표시 |

09 Relative Drawdown 차트는 HTML에서 제거한다. 내부 분석에 필요한 상대성과 데이터는 유지하며 중복 최적화는 후속 과제. 위 행 순서가 실제 표시 순서이며 번호는 기존 대화/리뷰 추적 번호로 09가 없는 것은 의도된 것이다.

Annual Returns는 다른 접이/표시 패널과 동일한 Show/Hide 체크박스 규칙을 사용하며 기본값은 Show다. 이는 2026-12-01 승인 사항이며 추가 패널/설계 확장을 의미하지 않는다.

| ID | 필수 요건 |
|---|---|
| RPT-01 | Performance Summary 최상단. 전략, start_date, end_date, total_return, cagr, volatility, sharpe, max_drawdown, avg_monthly_turnover, avg_exposure 필수. Calmar/Sortino 추가 제안. 저장된 FFN/분석값과 단위 유지, 비교 가능성 및 부분기간 명시. 전략 행 클릭 선택 연동 및 정렬은 권장. |
| RPT-02 | PC 상단 동일 행 가이드: Strategy(Primary) 22%, Compare 22%, 두 전략 Description 56%. Full Period 버튼은 상단 controls와 별도 행에서 제거하고 Actual Fills legend와 동일 행 우측 끝에 배치한다. 두 선택기는 동일 공개 목록을 사용하고 Compare 기본값은 None이며 동일 전략 중복을 금지한다(충돌 시 Compare를 None으로 되돌림). 모바일에서는 두 선택기를 설명 아래에 나란히 배치하고 화면 넘침을 금지하며 두 전략 설명을 함께 표시한다. Full Period는 전체 X 범위를 복원하고 Primary/Compare 선택, 공유 X/zoom, 접기·표시 상태를 유지한다. Compare 변경은 Primary 설정과 X/zoom/접기 상태를 유지한다. 이벤트 행 선택은 Primary를 변경하고 Compare는 유지하되 동일 전략 충돌 시 None으로 한다. 상세 표시 범위는 아래 2026-12-01 Primary/Compare 표시 계약을 따른다. |
| RPT-03 | Description은 선택 전략 로직/핵심 파라미터/체결 가정 및 비교군 의미를 사람이 이해할 수 있게 표시. 전략 메타데이터에서 공급하고 선택 시 갱신. 사후 노출 일치 비교군은 실제 해당 자산 목표/평균 비중과 사후 비교 목적을 표기. |
| RPT-04 | Actual Fills에서 실제 Close line 및 실제 OHLC candle 선택. Price View 선택기는 가격 차트 하단 indicator checkbox 행 우측에 배치하고 별도 행을 두지 않으며, checkbox가 없으면 우측 정렬을 유지한다. PC에서는 동일 행, 좁은 모바일에서만 자연스럽게 wrap하고 기존 스크롤 gutter를 보존한다. OHLC 없으면 candle 비활성/설명, 합성 OHLC 금지. 일상적 recorded OHLC/price basis/fill 투영 안내문은 표시하지 않되 실제 OHLC 미제공 같은 유의미한 경고는 유지한다. 전환 시 선택 전략, 실제 fill, holding, overlay, X 범위 유지. |
| RPT-05 | 매매 타점은 실제 체결 시점/가격, START(0→보유) 큰 매수 ▲, EXIT(보유→0) 큰 매도 ▼. ADD/PARTIAL 작은 삼각형. 별도 마름모/사각형으로 대체하지 않는다. 한 체결을 중복 glyph로 표현하지 않는다. OPEN은 가짜 청산으로 표시하지 않는다. |
| RPT-06 | 전량 매매 전략에서만 실제 START→EXIT 구간 연결, 가격 상승/하락/보합 색상 구분. OPEN은 마지막 관측일까지 구분된 선 허용, 가짜 매도 금지. 부분 매매 전략은 전체 보유기간 및 구간 연결선을 생략하되 실제 타점은 유지. 거래 유형은 전략 메타데이터로 구분. 같은 날 체결 순서, 재진입 및 sparse holdings 의미 보존. |
| RPT-07 | 기술 지표 Overlay는 Actual Fills에 조합한다. 선택 전략이 사용하는 지표는 기본 표시하도록 메타데이터로 정의하고 다른 전략에서도 제공된 참고 지표를 독립적으로 켜고 끌 수 있다. 가격과 동일 단위만 overlay; 다른 단위는 별도 접을 수 있는 패널. 얇은 선/저채도 브라운·퍼플 공통 팔레트. host-side 표시 준비에서 실행과 동일한 검증된 지표 메서드/입력/버전으로 재현하여 공급; renderer/browser의 별도 계산 금지. |
| RPT-08 | 대체 차트는 Actual Fills 바로 아래, 기본 접힘, 해당 데이터가 있을 때만 제공. Line Break 등은 확정 블록의 실제 날짜, 마지막 확정 Close 점선 연결, 공통 X 축, 별도 단위. 가짜 블록/미래 가격/시간 압축 금지. 2026-12-01: 대체 차트에도 Primary의 실제 체결 타점을 표시하며 기존 체결 소스/날짜/가격/마커 규칙을 재사용한다. Compare 체결은 표시하지 않는다. 대체 차트 축이 다를 때 투영 좌표는 실제 fill과 구분한다. 구체적인 대체 차트 유형은 연구별 메타데이터로 제공. |
| RPT-09 | Actual Fills 이외 각 차트는 접기/펼치기 지원. 접어도 다른 차트와 전체 화면 스크롤 유지. 다시 펼쳐도 선택 전략/공유 X 범위 보존. 기술 지표 및 가격 표현 전환도 X 범위 유지. |
| RPT-10 | 패널 명칭은 Performance. 기존 canonical performance_index의 초기 기준 대비 % 표현(초기 100이면 index-100). DB index 유지, 중복 성과 index 생성/저장 금지. 전략별 고유 색상 legend로 Primary+Compare+B&H의 고유 라인을 한 차트에 표시하고 동일 전략을 중복하지 않는다(Compare None이면 Primary+B&H). 라인별 hover hit에 의존하지 않고 X축 실제 거래일 기준으로 날짜에 snap된 단일 tooltip에 YYMMDD와 표시 전략별 누적 return %를 소수점 두 자리로 표시한다. |
| RPT-11 | Relative Performance는 각 전략/B&H 기존 ratio(성장 비율), 기본 접힘. Primary와 Compare 각각의 B&H 대비 ratio를 표시하고 Compare None이면 Primary만 표시한다. 실제 표시되는 Primary/Compare vs B&H 계열의 색상과 일치하는 legend를 표시하고 선택 변경 시 동적으로 갱신하며, None·B&H 중복·빈 시리즈를 처리한다. 기존 tooltip은 유지한다. 용량 문제 시 필수 차트/테이블보다 먼저 제거. Relative Drawdown 차트는 HTML/glyph/payload에서 제외(이벤트 계산은 유지). |
| RPT-12 | P&L은 필수 차트. Y축과 tooltip은 지수나 금액이 아닌 실제 return %를 소수점 두 자리로 표시한다. 전량 매매는 완료 거래별 net return(청산 날짜, 비용 포함), 부분 매매/B&H는 월별 NAV return(월말/실제 마지막 관측). 선택에 따라 명칭/hover/데이터 전환, 0 기준 및 양/음 구분. 기존 값과 단위를 검증하며 월별 수익률 테이블의 삭제와 무관. |
| RPT-13 | MDD 차트 명칭은 MDD(Absolute 접두사 없음). 실제 시계열은 각 전략의 누적 고점 대비 drawdown %, 0 기준. Primary+Compare+B&H의 고유 라인과 색상 legend를 사용하고 동일 전략을 중복하지 않는다(Compare None이면 Primary+B&H). Primary는 기존 R01 저채도 붉은 선/면적, Compare/B&H는 저채도 비교선. 라인별 hit 없이 Performance와 동일하게 날짜에 snap된 단일 tooltip에 YYMMDD와 표시 전략별 해당일 drawdown %를 두 자리로 표시한다. 각 MDD 수치 표기, 상대 낙폭과 혼합하지 않음. |
| RPT-14 | Strategy Exposure (%)는 동일 선택 전략의 실제 투자 비중 및 목표 투자 비중. Actual/Target 범례, 목표 미정의는 NULL/미표시, 0으로 대체 금지. 비레버리지 long/cash 0~100% 축; 다른 유형은 해당 연구의 승인된 실제 범위 및 단위 지원. |
| RPT-15 | Annual Returns 전략×연도 비교 매트릭스, 실제 연도별 결과와 부분기간 표기. 다른 패널과 동일한 Show/Hide 체크박스(기본 Show)를 제공하고 전체 공개 전략 목록을 유지한다. Monthly Returns 테이블은 신규 HTML에서 제외, 원본 분석 산출물/Monthly P&L은 보존. |
| RPT-16 | FFN Comparison Summary: ffn.GroupStats 통계 기반 선별 비교표. 예: Total Return, CAGR, MDD, Daily Sharpe, Sortino, Calmar, best/worst month/year, 평균 drawdown 기간, winning year %. Raw FFN 전체 덤프는 HTML 필수 아님. 사용 가능한 통계만 정확히 표시(결측은 —); 신규 분석에서 필요한 값 보존. |
| RPT-17 | Ranking Method/Window 필터는 Underperformance Events 테이블 바로 위. 방법은 사용자 친화적 명칭과 설명, window는 해당 방법이 요구할 때만 표시/활성화. HWM_RELATIVE는 상대 낙폭, ROLLING_RETURN은 기간별 상대수익률; HWM에서 stale window 무효화. 선택 가능한 기간은 연구의 저장 결과/메타데이터를 따른다. 필터 즉시 테이블에 반영, 행 선택 시 해당 Case 및 공통 X 범위 정확히 변경. Regime 필터/차트 선택과 혼동 금지. |
| RPT-18 | Parent Run Comparison은 입력/실행 변경에 대한 성과차 검증 자료로 분류한다. 일반 상세 화면에서 제외하고 lineage/verification에 보존. 구체적인 비교 대상과 지표는 해당 연구 명세에서 정의. |
| RPT-19 | 모든 차트 실제 날짜 공유, 각자 날짜 눈금과 독립 viewport Y auto-fit(Exposure 명시 범위 예외), pan/wheel/box zoom/reset, 선택 Case의 체결/holding/기술 지표 기본값 및 성과 데이터 표시(명시적으로 켠 참고 지표/비교군 허용). 24px 수준 스크롤 여백 및 모바일 화면 가로 overflow 방지(표 내부 가로 스크롤 허용). |
| RPT-20 | HTML standalone, 공통 가격/시계열 및 Bokeh 데이터 소스 중복 최소화. 접기는 용량 축소를 의미하지 않는다. relative 계열 차트 제거가 필요할 때 우선하고 필수 Summary/P&L/MDD/Annual/FFN을 임의로 삭제하지 않는다. 실제 HTML 크기 비교 및 중복 조사 결과 보고. |
| RPT-21 | 기존 Catalog의 실행일시(KST, 실제 시각 출처/미확인 명시), profile/registration/status, 정렬/필터, Case 주요 성과, 실제 Run 링크 및 legacy 등록을 유지. 새 Run은 검토와 공식 승격을 구분한다. 공개 HTML만 게시하며 원본 SQLite/민감 로컬 경로/RAW 파일 업로드 금지. |

#### 2026-12-01 Primary/Compare 표시 계약 (승인, 2026-12-02 배치 갱신)

- 상단 선택기는 Strategy(Primary)와 Compare 두 개이며 동일 공개 목록을 쓴다. Compare 기본값은 None이고 동일 전략 중복은 금지한다(충돌 시 None). 데스크톱 가이드는 Strategy 22%, Compare 22%, 두 전략 Description 56%이고 Full Period는 상단이 아니라 Actual Fills legend 행 우측 끝에 둔다. 모바일은 두 선택기를 설명 아래에 나란히 둔다. 두 전략 설명을 함께 표시한다.
- 표시 범위: Performance와 MDD는 Primary+Compare+B&H의 고유 라인, Relative Performance는 각 전략/B&H 기존 ratio와 실제 visible 계열 색상 legend를 표시한다. Price/Fills/Alternative/Exposure Actual·Target/P&L 및 기본 지표는 Primary만 표시한다.
- 테이블: Annual Returns, FFN Comparison Summary, Underperformance/Regime는 Primary/Compare로 축소하지 않고 전체 공개 목록을 유지한다.
- 상태: Compare 변경은 Primary 선택/설정, 공유 X/zoom, 접기·표시 상태를 유지한다. Full Period는 두 선택과 상태를 유지한다. 이벤트 행 선택은 Primary를 변경하고 Compare를 유지하되 동일 전략 충돌 시 None으로 한다.
- 공통 Reporting은 자동 matched 비교군을 연결하거나 표시하지 않는다. 비교는 명시적 Compare 선택만 사용한다. 기존 nullable `matched_comparator_case_id`, `matched_return`/`matched_excess`, 구현 메서드는 소스/DB에 보존하되 공통 표시 경로에서 호출하지 않는다.
- 위 승인 범위 외 추가 패널, 추가 자동 비교, 새 비교 조합 데이터, DB 변경, backtest 실행은 하지 않는다.

## 7. Testing Strategy

기존 테스트 프레임워크 pytest를 유지. 신규 기능은 실패 테스트 → 최소 구현 → 리팩토링. 기존 PSAR Golden Master, 기존 R01 결과 및 링크 불변성을 회귀 테스트한다. 대표적인 full-rotation/부분 매매/indicator/alternative chart 표본은 연구별 검증 명세에서 지정한다. 전체 테스트와 영향 범위 테스트 모두 기록하되 중복 실행 수를 합산하지 않는다. 기존 OPT01~08 및 schema 검증은 Reporting 테스트와 별개로 유지한다. OMP는 브라우저/스크린샷/실제 UI 검증을 실행하지 않으며, 해당 항목은 사용자 리뷰로 이관한다.

| 검증 ID | 검증 대상 / 완료 조건 |
|---|---|
| AC-01 | EX-01~04: 연구 명세와 실제 Case/전략/제외 목록 일치, 기존 로직 재사용 시 동일 입력/기간/비용 결과 및 신호·체결의 회귀 검증. 구체적인 비교 Run과 허용오차는 연구 명세에 정의. |
| AC-02 | EX-05~07: input provenance/coverage, warm-up 충분성 및 미래 데이터 없음, schema/PK/FK/views/행수/zero holdings/OPT01~08/잔재 검사, 기존 Run hash 불변. 신규 실행 후 실제 신규 DB 기록. 지표 메서드 fingerprint/재현 일치 및 값 테이블 미생성 확인. |
| AC-03 | EX-08~10/RPT-01/12/15/16: stored FFN 및 연도별 수익/손익과 표시값 대조. 완료 Trade 수와 실현 P&L, OPEN 제외, 부분 매매 월별 손익 합계 대사, 요약의 필수 컬럼/단위 확인. P&L Y축/tooltip이 실제 return % 두 자리인지 기존 값과 대조. |
| AC-04 | RPT-02~04/07~09: 사용자 UI 검토 항목: desktop + 390px 실제 환경에서 Strategy(Primary)/Compare 두 선택기 배치(22/22/56% 상단 가이드, Full Period는 Actual Fills legend 행 우측), Compare 기본 None·중복 방지, 두 설명, 전략 변경/Description 갱신, Price View 선택기와 indicator checkbox 동일 행·우측 정렬, line/candle, overlay on/off, Relative Performance 색상 legend, Exposure가 Relative Performance와 P&L 사이인지, 대체 차트와 모든 보조 차트 접기/펼치기, Annual Show/Hide, Full Period 동작. 선택/X/zoom/접기 상태 유지, 페이지 스크롤 및 plot Y 적응 확인. |
| AC-05 | RPT-05~06: full-rotation 표본에서 실제 START/EXIT 연결 및 색상, OPEN, same-day/reentry 확인. 부분 매매 표본에서 모든 holding line 부재 및 작은 부분매매 마커/큰 START·EXIT 실제 체결 수 일치, 가짜 체결 없음. 표본 전략은 연구 명세로 지정. |
| AC-06 | RPT-10~14: B&H 대비 Performance 및 MDD 대조, Primary+Compare+B&H 고유 라인/중복 없음, 날짜 snap 단일 tooltip의 YYMMDD 및 전략별 return/drawdown % 두 자리, 상대낙폭 renderer/payload 없음, 실제/목표 exposure/NULL 및 P&L % 전환 확인. 그래프 선택 전략 정확 및 단위 확인. |
| AC-07 | RPT-15~18: Annual Show/Hide 기본 Show, FFN 표시, 전체 공개 목록 유지, Monthly Returns 및 Parent 비교 일반 화면 없음. 각 ranking/window 조합으로 테이블 내용 변화, HWM에서 window 영향 없음, 이벤트 선택 후 공유 X 및 Primary/Compare 상태 검증. |
| AC-08 | RPT-19~21: OMP: 대표 검토용 HTML 생성, 파일 크기 및 중복 감사, Catalog 링크/정렬/시간/legacy 및 정적 모델 회귀. OMP는 브라우저/스크린샷/실제 UI 검증을 수행하지 않는다. 사용자: 실제 desktop/모바일 UI, 각 차트 날짜/독립 Y, pan/box zoom/페이지 스크롤 등 사용성 확인. 특정 자산/게시 범위는 연구 명세 소관. |
| AC-09 | 최종 검증표에 모든 EX/RPT 요건별 PASS/FAIL/NA 및 담당자, 코드/정적 HTML/DB 검증 근거와 제약 기록. 사용자 실제 UI 항목은 USER_REVIEW_PENDING으로 분리하며 OMP task/완료 조건에서 제외한다. 미검증 UI를 PASS로 표기하지 않는다. OMP 완료는 비UI 범위 검증과 검토용 HTML 준비 완료를 뜻하며 공식 승격/게시 승인과 구분한다. |

## 8. Boundaries

### Always
- 승인된 연구 범위/명세, 데이터 및 투자 규칙, 기존 Run 불변성, 검증 결과를 보존한다.
- 저장 계약과 표현 계약의 검증을 분리한다. 요건 삭제/변경은 명세 먼저 갱신한다.
- GPT/사용자가 설계·검토하고 OMP는 명시적 위임 후 구현/실행한다.
- 기존 로컬 변경과 GitHub Catalog/preview 커밋을 모두 보존하며 충돌을 확인한다.
- 구현 완료 후에도 공식 Baseline 승격 및 공개 배포는 사용자 결정으로 구분한다.

### Ask First
- DB DDL 변경, 전략 revision 증가, 신규 데이터 출처/가격 기준/warm-up 정책, 기존 신호/체결 로직·비용 변경.
- 연구 범위 또는 게시 범위 변경, 신규 의존성/CI 변경, 필수 요건 삭제, 용량 제한으로 필수 기능이 불가능한 경우.
- 공식 Baseline 승격, 실제 실행/코드 변경 위임, 외부 영구 백업 또는 공개 배포.

### Never
- 기존 Run 덮어쓰기, 원본 SQLite 업로드, 원시 DB/CSV 전체 AI 컨텍스트 로딩.
- 가짜 OHLC/블록/매매/수익, 사후 비교군의 실전 가능 주장, browser에서 투자지표 재계산.
- 임의 범위 축소, 테스트 제거/skip로 PASS 처리, 승인 없는 DDL·전략 변경.
- 기존 OMP 미커밋 변경을 reset/checkout/force-push 등으로 훼손.

## 9. Success Criteria / 승인 Gate

2026-12-01 사용자 승인으로 `20261201-0002`를 공식 FULL common baseline으로 지정했다. AC-01~09 중 비UI 증거와 clean DB/acceptance 검증은 이 baseline에서 완료되었고, 실제 UI 항목은 사용자 검토로 남는다. 다른 신규 Baseline은 AC-01~09와 기존 연구 결과/새 연구 결과의 identity 명확성 요건 전에는 공식 완료 또는 승격을 선언하지 않는다.

## 10. Out of Scope (Deferred)

- 개별 투자 알고리즘, 전략 파라미터, 연구 대상 자산/기간, 신규 지표/레버리지 전략의 연구 결정. 프레임워크는 확장 인터페이스를 제공하며 실제 연구 구현은 전략 명세를 따른다.
- Relative Drawdown HTML 제거 이외의 relative 데이터 중복/물리 최적화 및 추가 DB 개편.
- Monthly Returns 전체 표/Raw FFN 전체 덤프/Parent Run Comparison 일반 화면 복원.
- 외부 영구 저장소 도입, 기존 Run 마이그레이션, CI 개편, 새 작업 관리 시스템.

## 11. Open Questions (프레임워크)

| ID | 미확정 사항 | 처리 |
|---|---|---|
| OQ-04 | HTML 용량의 정량 상한 및 FFN 선별 통계 최종 컬럼 | 현행 페이지 크기/성능 측정 후 필요 시 협의. 필수 항목 유지. |

전략 제외 여부(기존 OQ-01), warm-up 확보(기존 OQ-02), 자산별 실행/공개 범위(기존 OQ-03)는 개별 연구의 문제이므로 [전략 Delta](../strategies/spec-momentum-carryover.md)에서만 관리한다. 프레임워크 명세 승인 또는 공통 기능 완료 기준의 미확정 사항으로 분류하지 않는다.

## 12. 변경 추적

### 2026-12-02 상세 UI 배치·범례 개선 (사용자 승인)

- Full Period 리셋 버튼을 상단 controls와 별도 행에서 제거하고 Actual Fills legend와 동일 행 우측 끝에 배치한다. 상단 Description 가이드는 해제된 폭을 포함한 56%가 된다. 전체 공유 X 복원 및 선택/접기/표시 상태 유지 의미는 그대로다.
- Price View(Close line/OHLC candle) 선택기를 가격 차트 하단 indicator checkbox 행 우측에 배치하고 별도 행을 없앤다. checkbox가 없으면 우측 정렬을 유지하며 PC는 동일 행, 좁은 모바일은 자연스럽게 wrap하고 기존 스크롤 gutter를 보존한다.
- recorded input OHLC/asset price basis 및 다른 자산 fill 투영 안내 문구는 표시하지 않는다. OHLC 미제공처럼 해석에 유의미한 경고는 유지한다.
- Relative Performance에 실제 visible Primary/Compare vs B&H 계열 색상과 일치하는 legend를 추가하고 선택 변경 시 동적으로 갱신한다. Compare None, Primary/Compare의 B&H 중복, 빈 시리즈를 처리하고 기존 tooltip은 유지한다.
- Exposure를 Relative Performance 바로 아래, P&L 위로 이동한다. 다른 패널 순서와 기본 접힘은 유지한다.
- 위 항목은 2026-12-01 기록 중 상단 Full Period 배치와 그에 따른 Description 폭만 대체한다. Run-level Index/게시·manifest 정책과 역사 기록은 변경하지 않는다.

### 2026-12-01 사용자 화면 기술 고지 제거

- 장황한 공통 안내문(archive/read-only, Primary/Compare 내부 동작, X/Y range, glyph 및 체결 처리, 계산 provenance)과 정상 진단(비공개 Case 수, 지표 replay 성공)은 상세 페이지에서 제거한다. 기존 RPT/EX/AC 동작·정합성 요구사항은 그대로 유지하며 사용자에게 해당 내용을 고지하라는 요구로 해석하지 않는다.
- 실제 전략 설명, 패널 단위/해석 기준, 데이터 누락·잠정 결과 경고는 필요한 위치에 간결하게 표시한다. 내부 검증과 진단은 원본 검증 기록/메타데이터에 유지한다.
- Run/Revision 및 Dashboard 1:1 관리 규약은 Run Output Contract 2.5와 catalog-pages.md를 따른다.


### 2026-12-01 Run 단위 Index 최종 합의

- 공통 Index는 [게시 규약](catalog-pages.md)에 따라 Run 목록만 제공한다. Run Name/ID, 실제 실행 일시, Profile, Assets, Strategies, Description, 기간, 검증 상태, 게시 여부와 상세 Dashboard 링크. Case 성과 테이블/성과 정렬/Case 단위 게시 필터는 폐기한다.
- 공식 0002는 원본 72 Case 보존, 승인 공개 48 Case 중 SPY/QQQ/GLD 18 Case를 상세 게시(부분 게시). 게시 범위는 연구별 승인 사항이며 다른 Run에 일반화하지 않는다.
- 2026-12-01 공식 승격 job의 [최종 완료 증거](https://github.com/comus93/llm_share/issues/28): FULL/native/completed Catalog 등록, 최종 공식 HTML 및 HTTP/hash 검증, 전체 pytest 732 passed / 2 host symlink skips. Run-level Index와 Case 필터 철회까지 합의 완료하여 Issue closed. 실제 UI 검증은 사용자 담당. 독립 off-host backup은 미검증.
- 신규 Baseline UI 표시와 FULL/LITE ID 발급 규칙 통일은 보류. Strategy ID + Revision과 독립 Run ID로 관리하며 1 Run = 1 논리 Dashboard, 별도 Dashboard ID·부모 관리 없음. 상세 게시 규약은 catalog-pages.md 참조. 이미 승인된 0002의 기술적 기준 Run identity는 변경하지 않는다.


### 2026-12-01 공식 FULL common baseline `20261201-0002`

- Identity: `gold_trend_research/r01/20261201-0002`, Run schema version 3, zero views, 72 cases / 8 assets / 16 indicator methods. Clean `research.sqlite` SHA-256 `b3d522bde9759e007b1ae34c020f9fda3b77a6332d2cd5939d27fe1479c9ee22` (77,807,616 bytes).
- Provenance: 실행은 candidate code snapshot으로 수행되었고 `20261201-0002-sources.zip` SHA-256 `61c9350a82dd49e878a52b17c7b19bc020adef71aa758af3150a44037d4f34dc`(20 files, staged manifest `dirty_code_sha256` 일치)가 execution provenance다. Run manifest에는 git commit SHA가 없으므로 특정 commit SHA를 실행 SHA로 주장하지 않는다. 이후 비교 Reporting/UI 소스는 실행 provenance가 아니며 baseline 데이터 재실행 없이 표시 계층에만 적용한다.
- Scope: SPY/QQQ/GLD × 공개 6개 전략. 기존 72-case DB/Research Output은 보존하고 `Equal Exposure (Trend 2.0)`/`FIXMATCH_TREND2`는 공개/향후 기본 실행에서, `CONTRA*`/`FIXMATCH_CONTRA2`는 selector/게시에서 제외한다. 공개 HTML만 게시하며 SQLite/raw CSV/민감 로컬 경로는 올리지 않는다. 실제 UI 검증은 사용자 담당이고 OMP는 비UI 검증만 수행한다.
- Lineage: frozen `20261129-0005` input snapshot, 비교 `20261129-0007`; `0005`/`0006.staging`/`0007`과 이전 archive는 immutable이다.

2026-11-30 사용자 리뷰 UI-01~30 및 후속 수정: EX-01~07 (공통 실행 계약; UI-07/08/21/22의 전략 선택은 별도 전략 Delta), RPT-02~03 (UI-03/06), RPT-05~06 (UI-04/05), RPT-04/07~09 (UI-09/15~20), RPT-10~14 (UI-10~14/24/25; Relative Drawdown 삭제가 최신 결정), RPT-01/15~18 (UI-01/02/23/26~29), RPT-20 (UI-30). 독립 패널 확장(가격과 다른 단위 지표)은 공통 ChartComposer 계약 상속. 기술 구현 계획과 task 분해는 이 문서에 포함하지 않는다.

2026-11-30 분리 정정: 프레임워크 명세와 개별 전략 명세의 책임을 분리. 기존 전략 관련 요건과 OQ-01~03을 별도 전략 Delta로 이동하고, 공통 요건은 전략 독립적으로 유지했다.

2026-12-01 사용자 결정: 기술 지표는 계산값이 아닌 메서드 및 재현 조건을 기본으로 관리한다. DB 명세의 선택적 메타데이터 모델을 재사용하며 host-side 표시 준비에서 동일 메서드를 재사용한다. 기존 판단/체결/성과는 변경하지 않는다.

### 2026-12-01 검증 역할 분리 (최신 결정)
사용자만 실제 UI·시각·사용성 검증을 담당한다. 위 AC/RPT의 UI 요건은 폐기하지 않지만 브라우저 실행, 스크린샷, 모바일/desktop 인터랙션 점검은 OMP TODO에 등록하지 않고 사용자 리뷰 체크리스트로 이관한다. OMP는 비UI 검증, 전체 테스트, HTML 정적 모델/데이터/용량·중복 감사 및 결과 보고에 한정한다. 사용자 리뷰가 미완료라는 이유만으로 OMP 작업을 BLOCKED 처리하거나 반복 검증하지 않는다.

### 2026-12-01 사용자 승인 비교 Reporting 개선 (2026-12-02 배치 갱신으로 일부 대체)

2026-12-01 사용자가 20261201-0002 clean baseline(실행 provenance는 candidate code snapshot)과 기존 구현 소스를 대상으로 아래 비교 Reporting 개선을 승인했다. 이 절은 위 2026-11-30/12-01 기록을 삭제하지 않고, 상충하는 RPT-02/08/10~13/15 및 패널 명칭만 대체하며 관련 AC 항목은 검증 정합화만 수행한다. 승인 범위 외 추가 설계 확장은 하지 않는다.

1. Annual Returns도 다른 패널과 동일한 Show/Hide 체크박스를 제공하고 기본값은 Show다.
2. Alternative Chart에도 Primary의 실제 체결 타점을 표시하고 기존 체결 소스/날짜/가격/마커 규칙을 재사용한다.
3. Cumulative Return 패널 명칭을 Performance로 변경한다. 전략별 고유 색상 legend를 사용하고 라인 hit 없이 X축 실제 거래일 기준으로 날짜에 snap된 단일 tooltip에 YYMMDD와 표시 전략별 누적 return % 두 자리를 표시한다. MDD도 같은 방식으로 해당일 drawdown % 두 자리를 표시한다.
4. P&L Y축과 tooltip은 지수/금액이 아닌 실제 return % 두 자리로 표시한다. 전량 회전은 완료 거래별 net return, 비중 조절/B&H는 월별 NAV return이며 기존 값과 단위를 검증한다.
5. Strategy(Primary)/Compare 두 선택기: 동일 공개 목록, Compare 기본 None, 동일 전략 중복 금지. 데스크톱 22/22/46/10% Strategy/Compare/Description/Full Period 가이드, 모바일은 두 선택기를 설명 아래에 나란히 배치한다. 두 전략 설명을 표시한다. Performance/MDD는 Primary+Compare+B&H 고유 라인, Relative Performance는 각 전략/B&H 기존 ratio. Price/Fills/Alternative/P&L/Exposure Actual·Target 및 기본 지표는 Primary만. Compare 변경은 Primary 설정과 X/zoom/접기 상태를 유지하고 Full Period는 두 선택을 유지한다. 이벤트 행은 Primary를 변경하고 Compare를 유지하되 충돌 시 None으로 한다. Annual/FFN/Underperformance는 전체 공개 목록을 유지한다.
6. 공통 Reporting의 특수 matched 자동 연결을 삭제한다. 구현 메서드는 소스에 보존하되 공통 표시에 사용하지 않는다. Compare가 유일한 비교 경로다. 기존 72-case DB와 과거 결과는 보존하며 현재 preview는 기존 DB에서 공개 6개 전략만 필터하고 private case를 공개하지 않는다. 공개 6개와 FIXMATCH_TREND2의 향후 기본 실행 제외는 [전략 Delta](../strategies/spec-momentum-carryover.md)에서 관리한다.
7. 신규 비교 조합 데이터/DB/backtest 실행/복제 시계열 없이 기존 shared data source, renderer visibility, 날짜 인덱스, 기존 fill/P&L payload를 활용한다. 이전 3 HTML 대비 bytes, 데이터 source 및 renderer 수, 생성 시간/중복을 조사한다. SMA 계산값 DB 저장 금지 유지.
8. 비UI 검증만 수행한다. 실제 브라우저/스크린샷/시각·사용성 검증은 사용자 담당이며 OMP는 브라우저 자동화를 실행하지 않는다. 단위/전체 회귀 테스트, HTML 정적 구조/수치/선택 로직, DB 및 기존 archive 불변, SPY/QQQ/GLD 별도 revision preview, 해시/경로/사용자 체크리스트 보고에 한정한다. 새 소스 반영/게시/공식 승격은 2026-12-01 사용자 승인 범위이며, 실행은 이 문서 작업과 분리한다.
