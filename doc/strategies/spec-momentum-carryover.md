# Spec Delta: Momentum Trend r01 후속 연구 및 Carry-over

- 작성일: 2026-11-30
- 상태: 기존 합의사항의 분리 기록, 실행/위임/승격 미승인
- 대상: gold_trend_research/r01, 후속 신규 Run. Strategy revision 변경은 승인되지 않음.
- 기존 명세: [Trend Research r01](20261127-gold-trend-research-r01.md)
- 상위 계약: [Backtest-Lab Framework Reporting Baseline V3](../reporting/spec-reporting-baseline-v3.md)
- 본 문서는 개별 연구 조건만 관리한다. 공통 Reporting 요건이나 DB DDL을 재정의하지 않는다.

## Objective

이전에 검증한 SMA105 Long/Cash와 3LB Long/Cash를 현재 Momentum Trend 연구에 계승하여 전략 비교와 공통 Reporting 기능을 실증한다. 기존 0001 및 과거 Run은 수정하지 않는다.

## 연구별 요구사항

기존 혼합 Delta의 EX-01~07 중 연구 특화 부분을 이곳에 보존한다. EX ID는 원래 요구사항의 추적용이며 공통 명세의 EX와 별개로 아래 행을 연구 기준으로 해석한다.

| 원래 ID | 합의된 연구 조건 |
|---|---|
| EX-01 | 공개 연구 전략 7개: Buy & Hold, Trend 2.0 (2/2), Trend 2.5 (2.5/2), Fixed 80/20, Equal Exposure (Trend 2.0), SMA105 LONG, 3LB LineBreak Long/Cash. 동일 자산별 독립 Case. |
| EX-02 | Fixed 60/40 및 Fixed Match Trend 2.5는 향후 연구 실행 대상에서 탈락(단순 숨김 아님). 기존 Run/Case/성과/URL 삭제 금지. 비공개 Contrarian 계열의 향후 제외 여부는 미결정. |
| EX-03 | Equal Exposure (Trend 2.0)는 기존 FIXMATCH_TREND2의 표시 명칭 변경. 전체 표본의 Trend 2.0 실제 평균 투자 비중과 일치하도록 고정 목표 비중을 보정한 월별 리밸런싱 사후 비교군. 실전 전략으로 오인하지 않도록 ex-post 표기 및 실제 보정 목표/평균 비중 제공. |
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
| Equal Exposure (Trend 2.0) | 사후 비교군, 목표 및 실제 평균 노출 표기 |
| Buy & Hold | 기준 수익률/MDD 비교, Monthly P&L |

SMA105 선택 시 SMA105 overlay 기본 표시, 다른 전략에서도 독립 참고 지표로 활성화 가능. 3LB 대체 차트는 기본 접힘. 이 표는 프레임워크의 필수 전략 목록이 아니라 이번 연구의 검증 표본이다.

### 검증 기준

- 기존 SMA105/3LB 소스와 동일 입력/기간/비용/신호 및 체결 가정에서 결과 일치. 기존 R01의 10년 성과를 신규 장기간 성과로 복사하지 않는다.
- 활성기간 변경으로 0001 전체 기간 성과와 직접 동일성 비교하지 않는다. 유지 전략은 동일 frozen input/새 공통 활성기간/초기자본/기존 정책의 독립 기준 실행에 대해 abs+rel 1e-9 이내 대조. 0001의 원래 기간 및 결과는 불변.
- 대표 공개 검토 자산 SPY/QQQ/GLD. 공통 명세 AC-01~09를 역할별로 적용한다. OMP는 비UI 검증과 HTML 생성, 사용자는 실제 desktop/모바일 UI 검증을 수행한다. 나머지 자산 공개는 별도 결정.
- 과거 Parent Run Comparison의 대상은 multi_asset_weekly_sma/r01/20261127-0008. Close-only 대비 새 adjusted OHLC 재실행의 total_return/CAGR/Sharpe/MDD 차이 검증 자료이며 일반 리포트에서 제외하고 verification에 보존.

## 연구별 Open Questions

| ID | 미확정 사항 | 처리 |
|---|---|---|
| OQ-01 | 비공개 Contra 2.0 / Fixed Match Contra 2.0의 향후 연구 실행 제외 여부 | 임의 제외하지 않음. 공개 범위에서는 기존처럼 제외. |
| OQ-03 | 8개 연구 자산 전체에서 신규 전략 실행 가능 여부와 공개 확대 범위 | 기존 입력 자산군 유지 원칙, 공개 검증 SPY/QQQ/GLD 우선. |

위 항목은 개별 연구 실행에 대한 결정 사항이며 공통 Framework 명세의 미확정 사항이 아니다. 별도 사용자 지시 전에는 OMP 위임, Run 재실행, 코드 변경을 하지 않는다.

2026-12-01 확정: OQ-02는 C안(공통 활성기간을 warm-up 이후로 통일)으로 해결. 실제 공통 시작일은 계산 상태/캘린더 검증에 따라 결정하고 보고한다. 기술 지표는 메서드 기반 재현 정책을 적용한다.
