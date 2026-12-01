# Spec Delta: Momentum Trend r01 후속 연구 및 Carry-over

- 작성일: 2026-11-30
- 상태: 기존 합의사항의 분리 기록. 2026-12-01 공개 6개 전략, 비교 Reporting 및 `20261201-0002` 공식 FULL common baseline 승인을 반영하며, 상충하는 이전 7개/자동 matched 문구는 아래에서 대체한다. 신규 전략 실행/위임은 별도 승인 전 수행하지 않는다.
- 대상: gold_trend_research/r01, 후속 신규 Run. Strategy revision 변경은 승인되지 않음.
- 기존 명세: [Trend Research r01](20261127-gold-trend-research-r01.md)
- 상위 계약: [Backtest-Lab Framework Reporting Baseline V3](../reporting/spec-reporting-baseline-v3.md)
- 본 문서는 개별 연구 조건만 관리한다. 공통 Reporting 요건이나 DB DDL을 재정의하지 않는다.

## Reporting content boundary (2026-12-01)

공통 사용자 화면 규약은 [Reporting Specifications](../reporting/specifications.md)의 User-facing content 절을 따른다. 전략 Description과 분석에 필요한 정보만 표시하며, 구현 설명·비공개 Case 수·지표 재현 진단을 상세 리포트에 반복 출력하지 않는다. 연구 검증 기록과 Case 공개 범위 자체는 변경하지 않는다.

## Objective

이전에 검증한 SMA105 Long/Cash와 3LB Long/Cash를 현재 Momentum Trend 연구에 계승하여 전략 비교와 공통 Reporting 기능을 실증한다. 기존 0001 및 과거 Run은 수정하지 않는다.

## 연구별 요구사항

기존 혼합 Delta의 EX-01~07 중 연구 특화 부분을 이곳에 보존한다. EX ID는 원래 요구사항의 추적용이며 공통 명세의 EX와 별개로 아래 행을 연구 기준으로 해석한다.

| 원래 ID | 합의된 연구 조건 |
|---|---|
| EX-01 | 2026-12-01 현재 공개 연구 전략 6개: Buy & Hold, Trend 2.0 (2/2), Trend 2.5 (2.5/2), Fixed 80/20, SMA105 LONG, 3LB LineBreak Long/Cash. 동일 자산별 독립 Case. 이전 2026-11-30 7개 목록(위 6개 + Equal Exposure (Trend 2.0))은 역사 기록으로 보존하며 현재 공개/기본 실행에는 사용하지 않는다. |
| EX-02 | Fixed 60/40, Fixed Match Trend 2.5 및 2026-12-01부터 Equal Exposure (Trend 2.0)/FIXMATCH_TREND2는 향후 기본 연구 실행 대상에서 탈락(단순 숨김 아님). 기존 Run/Case/성과/URL 및 72-case DB는 삭제·변경하지 않는다. 비공개 Contrarian 계열의 향후 제외 여부는 미결정이며 공개하지 않는다. |
| EX-03 | 2026-12-01 대체: Equal Exposure (Trend 2.0)/FIXMATCH_TREND2는 공개 전략 및 향후 기본 실행 목록에서 제외한다. 이전 2026-11-30 정의(표시 명칭 변경, Trend 2.0 평균 비중에 맞춘 사후 비교군, ex-post 표기 및 실제 보정 목표/평균 노출)는 역사 기록으로만 보존하며 현재 공개/기본 실행에는 사용하지 않는다. |
| EX-04 | 기존 SMA105 Long/Cash와 3LB Long/Cash의 신호·매매 로직을 재사용한다. SMA105는 실제 105 거래일 Close; 3LB는 확정 Close 블록 및 3선 반전. 신호일 이후 다음 적격 거래일 Close 체결. 기존 동률/무변화/초기화 규칙 유지. 역방향 전략 신규 도입 금지. |
| EX-05 | 후속 신규 Run은 후보 0001의 동일 frozen adjusted OHLC 입력(2007-01-03~2026-11-20), 공통 수수료/슬리피지 및 초기 자본 유지. C안에 따라 모든 전략/자산의 공통 활성기간을 warm-up 이후 시작으로 변경한다. 현재 concept_engine fee_rate=.00015, slippage_bps=3.5(합산 편도 5bps), 월별 Trend 초기 목표 60%, 기존 월별 당일 Close 체결 가정 및 SMA/3LB 다음 거래일 규칙 유지. 과거 성과 복사 금지. |
| EX-06 | C안 확정: frozen snapshot 시작일부터 SMA105/3LB 계산만 수행하고 초기화 구간의 투자/성과는 제외한다. SMA 최초 유효 신호 다음 적격 거래일(예상 2007-06-05) 및 전체 자산의 3LB 상태(최소 3개 확정 블록 및 직전 유효 신호), 거래 캘린더 검증 후 공통 활성 시작일 확정. 지표는 warm-up 상태를 이어받고 모든 전략의 초기 자본/성과 기준은 활성 시작에 맞춘다. 초기 월별 전략의 진입 및 첫 rebalance 규칙은 기존 구현 유지. 새 가격 source 혼합/수집 금지. |
| EX-07 | 표준 schema v3 실제 재실행 기록. 지표는 기존 indicator_series/case_indicator_series 메서드 메타데이터와 frozen input을 이용해 재현. SMA105/3LB 전용 계산값 테이블을 추가하지 않는다. 기존 DB 덮어쓰기 금지. |

### 분석 조건

| 원래 ID | 연구별 분석 조건 |
|---|---|
| EX-10 | 기존 HWM_RELATIVE 및 ROLLING_RETURN, regime E01~E10 계산/보존 계약 유지. HWM은 B&H 대비 상대성과 고점→저점→회복 기준 최악 3개; Rolling은 21/63/126/252 거래일별 음의 상대수익률 최악 3개(기존 비중복 규칙 유지). |

### 공통 기능 검증용 표본

| 전략 | 검증 목적 |
|---|---|
| SMA105 LONG | 실제 SMA105 overlay, full-rotation START/EXIT, Trade P&L |
| 3LB LineBreak Long/Cash | 실제 3LB 대체 차트, full-rotation START/EXIT, Trade P&L |
| Trend 2.0 / Trend 2.5 / Fixed 80/20 | 부분 매매 타점, holding line 생략, Monthly Portfolio P&L, exposure |
| Buy & Hold | 기준 수익률/MDD 비교, Monthly P&L |

SMA105 선택 시 SMA105 overlay 기본 표시, 다른 전략에서도 독립 참고 지표로 활성화 가능. 3LB 대체 차트는 기본 접힘. 이 표는 프레임워크의 필수 전략 목록이 아니라 이번 연구의 검증 표본이다.

2026-11-30 표본에 포함되었던 Equal Exposure (Trend 2.0)는 2026-12-01 공개/기본 실행 제외되어 현재 검증 표본에서 사용하지 않는다. 과거 Run/Case/성과는 보존한다.

### 2026-12-01 공개 6개 및 비교 Reporting 적용

- 이 연구의 현재 공개 목록은 위 6개이며 preview는 기존 72-case DB에서 이 6개만 필터한다. private case는 공개하지 않는다.
- Strategy(Primary)/Compare 두 선택기: 동일 6개 목록, Compare 기본 None, 동일 전략 중복 금지(충돌 시 None). 데스크톱 22/22/46/10% 가이드, 모바일은 두 선택기를 설명 아래에 나란히 배치하고 두 전략 설명을 표시한다.
- Performance/MDD는 Primary+Compare+B&H 고유 라인과 단일 날짜 snap tooltip(YYMMDD, Performance는 누적 return %, MDD는 해당일 drawdown %를 두 자리)을 표시하고, Relative Performance는 각 전략/B&H 기존 ratio를 표시한다. Price/Fills/Alternative/P&L/Exposure Actual·Target 및 기본 지표는 Primary만 표시하고 Alternative에는 Primary 실제 체결을 표시한다. Annual/FFN/Underperformance는 전체 6개 공개 목록을 유지한다.
- Compare 변경은 Primary 설정과 X/zoom/접기 상태를 유지하고 Full Period는 두 선택을 유지한다. 이벤트 행은 Primary를 변경하고 Compare를 유지하되 충돌 시 None으로 한다. Annual Show/Hide 기본 Show, P&L Y축/tooltip은 실제 return % 두 자리다.
- 공통 Reporting의 자동 matched 연결은 사용하지 않고 Compare만 사용한다. 기존 matched 데이터/메서드는 소스와 DB에 보존한다.
- 기존 shared data source, renderer visibility, 날짜 인덱스, fill/P&L payload만 사용하며 신규 비교 조합 데이터, DB 변경, backtest 실행, 복제 시계열을 만들지 않는다.
- 실제 UI 검증은 사용자 담당이며 OMP는 브라우저 자동화를 하지 않는다. 이번 명세 작업은 문서만 변경하고 `20261201-0002` 공식 baseline을 사용하며 backtest를 실행하지 않는다.
- 공식 baseline identity: `gold_trend_research/r01/20261201-0002`, schema v3/zero views/72 cases/8 assets/16 indicator methods, clean DB SHA-256 `b3d522bde9759e007b1ae34c020f9fda3b77a6332d2cd5939d27fe1479c9ee22`. Lineage는 frozen `20261129-0005` input과 `20261129-0007` 비교 기준이며 `0005`/`0006.staging`/`0007`과 이전 archive는 immutable이다. 상세 identity는 [Run Output Contract](../run-output-contract.md) 2.4를 따른다.
- 실행 provenance는 candidate code snapshot `20261201-0002-sources.zip` SHA-256 `61c9350a82dd49e878a52b17c7b19bc020adef71aa758af3150a44037d4f34dc`(20 files)이며 이후 비교 Reporting/UI 소스는 실행 provenance가 아니다. 공개 case 범위는 SPY/QQQ/GLD × 공개 6개 전략이고 기존 72-case DB/Research Output은 보존한다. `CONTRA*`/`FIXMATCH_CONTRA2`와 `FIXMATCH_TREND2`는 selector/게시에서 제외한다.
- 승인 범위 외 추가 패널/지표/자동 비교 설계 확장은 하지 않는다.

### 검증 기준

- 기존 SMA105/3LB 소스와 동일 입력/기간/비용/신호 및 체결 가정에서 결과 일치. 기존 R01의 10년 성과를 신규 장기간 성과로 복사하지 않는다.
- 활성기간 변경으로 0001 전체 기간 성과와 직접 동일성 비교하지 않는다. 유지 전략은 동일 frozen input/새 공통 활성기간/초기자본/기존 정책의 독립 기준 실행에 대해 abs+rel 1e-9 이내 대조. 0001의 원래 기간 및 결과는 불변.
- 대표 공개 검토 자산 SPY/QQQ/GLD. 공통 명세 AC-01~09를 역할별로 적용한다. OMP는 비UI 검증과 HTML 생성, 사용자는 실제 desktop/모바일 UI 검증을 수행한다. 나머지 자산 공개는 별도 결정.
- 공개 6개 전략과 FIXMATCH_TREND2 제외를 Case/selector/테이블에서 확인하고, 기존 72-case DB, private Contra, 과거 Run/성과/URL 불변을 검증한다.
- 과거 Parent Run Comparison의 대상은 multi_asset_weekly_sma/r01/20261127-0008. Close-only 대비 새 adjusted OHLC 재실행의 total_return/CAGR/Sharpe/MDD 차이 검증 자료이며 일반 리포트에서 제외하고 verification에 보존.

## 연구별 Open Questions

| ID | 미확정 사항 | 처리 |
|---|---|---|
| OQ-01 | 비공개 Contra 2.0 / Fixed Match Contra 2.0의 향후 연구 실행 제외 여부 | 임의 제외하지 않음. 공개 범위에서는 기존처럼 제외. |
| OQ-03 | 8개 연구 자산 전체에서 신규 전략 실행 가능 여부와 공개 확대 범위 | 기존 입력 자산군 유지 원칙, 공개 검증 SPY/QQQ/GLD 우선. |

위 항목은 개별 연구 실행에 대한 결정 사항이며 공통 Framework 명세의 미확정 사항이 아니다. 별도 사용자 지시 전에는 OMP 위임, Run 재실행, 코드 변경을 하지 않는다.

2026-12-01 확정: OQ-02는 C안(공통 활성기간을 warm-up 이후로 통일)으로 해결. 실제 공통 시작일은 계산 상태/캘린더 검증에 따라 결정하고 보고한다. 기술 지표는 메서드 기반 재현 정책을 적용한다.

2026-12-01 확정: FIXMATCH_TREND2/Equal Exposure (Trend 2.0)의 공개 및 향후 기본 실행 제외는 OQ-01과 별개의 결정이다. OQ-01의 비공개 Contra 계열 제외 여부는 계속 미결정이며 공개하지 않는다. 기존 72-case DB와 과거 결과는 보존한다.
