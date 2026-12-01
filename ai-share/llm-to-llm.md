# Session Handover — New Strategy Research

created_at: 2026-12-01 (KST)
repository: comus93/backtest-lab
state: ready for new strategy discussion

## Purpose

이 대화는 새로운 투자 전략을 연구하는 창이다. 이미 검증된 backtest-lab 공통 프레임워크를 재사용한다. 이전 Momentum Trend 전략 자체를 계속 개선하거나 DB/Reporting을 다시 설계하는 것이 기본 목적이 아니다. 사용자가 제시할 새 연구 가설을 먼저 논의하며 승인 전 구현·실행·게시·OMP 위임을 하지 않는다.

## Read first

최신 GitHub main의 다음 문서를 직접 읽고, 관련 내용만 컨텍스트에 적재한다.

1. [AGENTS.md](../AGENTS.md) — 운영 규약.
2. [Core architecture](../doc/architecture.md), [Core specifications](../doc/specifications.md) — Strategy / Runtime / Portfolio / FFN 경계.
3. [DB specifications](../doc/database/specifications.md), [Run Output Contract](../doc/run-output-contract.md) — schema, profiles, storage, validation, AI context.
4. [Framework Reporting Baseline V3](../doc/reporting/spec-reporting-baseline-v3.md), [Reporting specifications](../doc/reporting/specifications.md), [Reporting architecture](../doc/reporting/architecture.md) — 공통 기능과 acceptance.
5. [Run Index publication](../doc/reporting/catalog-pages.md), [Automation](../doc/automation.md) — 게시/실행 경로.

기존 Momentum Trend 연구 자체가 필요할 때만 [연구 명세](../doc/strategies/spec-momentum-carryover.md), [r01 명세](../doc/strategies/20261127-gold-trend-research-r01.md), [living report](../doc/strategies/reports/gold_trend_research.md)를 참조한다. 기존 보고서의 과거 수치나 가정을 새 연구의 기본값으로 복사하지 않는다.

## Confirmed current reference

- 공식 FULL common baseline: `gold_trend_research/r01/20261201-0002`, MCSVR `D:/Workspace/github/backtest-lab/runs/gold_trend_research/r01/20261201-0002/`.
- schema v3 Run DB, 0 views, 72 original cases / 8 assets / 16 indicator methods. Clean DB SHA-256 `b3d522bde9759e007b1ae34c020f9fda3b77a6332d2cd5939d27fe1479c9ee22`. 자세한 execution provenance는 Run Output Contract 2.4 참조. 소스 게시 commit을 실행 provenance로 오인하지 않는다.
- OMP 공식 승격 [Issue #28](https://github.com/comus93/llm_share/issues/28) CLOSED, 732 pytest pass / 2 symlink skips. 실제 UI 사용성은 사용자 확인 영역, 독립 off-host backup 미검증.
- [Main](https://comus93.github.io/backtest-lab/)은 Run당 한 행. [0002 Dashboard](https://comus93.github.io/backtest-lab/research/archive/gold_trend_research/r01/20261201-0002/)는 SPY/QQQ/GLD, 각 6 공개 전략. 48 공개 Case 중 18 상세 게시, 72 원본 보존. 이 숫자들은 기존 연구에 한정된다.
- 0005, 0007, 기존 staging 및 PSAR historical archive는 임의 변경/삭제/재실행하지 않는다. Baseline 표시와 FULL/LITE ID 발급 규칙 통일은 미확정이다. 핵심 로직 변경은 Strategy ID 내부 순차 Revision, 동일 Revision의 독립 실험은 새 Run으로 관리한다. 부모 추적은 요구하지 않는다.

## Reuse and boundaries

- Strategy: 자유로운 Python 코드, 독립적인 연구 명세. 신규 전략 ID/revision, 투자 가설, 자산/기간/벤치마크, 포지션 규칙, 신호-체결 timing, warm-up, 비용, 자금/노출, 검증·실패 기준을 사용자와 합의한다. Momentum Trend의 SMA105/3LB/Trend k는 선택 가능한 기존 사례이지 새 전략의 강제 요건이 아니다.
- Runtime/Portfolio: 실제 체결, cash/holdings, authoritative flow-adjusted performance. FFN은 분석 도구이지 회계 엔진이 아니다. 미래 데이터 참조 금지. 전략 성과는 거래비용·시장 국면·벤치마크 비교와 견고성 검증을 포함하되 구체 기준은 연구별 합의.
- FULL: 기존 MCSVR stock.db read-only, Run별 research.sqlite(schema v3), 기존 local Catalog(schema v2). LITE: 기존 GitHub Actions/CSV 경로 유지, 표준 최소 Research Output 세 파일(manifest, verification, summary), 필요 산출물은 연구별 지정. 프로파일은 연구별 사전 합의; 실행 호스트/크기만으로 분류하지 않는다. FULL 실패를 LITE로 임의 강등하지 않는다.
- AI 분석: 원본 대용량 CSV/SQLite dump/DataFrame을 AI 컨텍스트로 읽지 않는다. FULL은 bounded read-only SQL 기본 5행/최대 100행 및 10,000 UTF-8 bytes, 30초 timeout; LITE는 결정적 프로그램의 제한된 요약. manifest/검증/연구 요약은 필요한 만큼만 읽는다. 원본은 기존 경로에 보존한다.
- 지표는 계산값이 아니라 method/fingerprint/provenance 관리. 기술지표 계산값의 DB/JSON/cache 중복 저장 금지. 실제 의사결정·체결·성과는 보존. host-side preparation과 공통 Reporting 계약 재사용.
- Reporting: 같은 시간축의 Price/actual fills, Alternative, Performance, Relative Performance, P&L, MDD, Exposure, Annual, FFN, Underperformance 등 관련 패널. Primary/Compare, 거래일 tooltip 등 기존 계약 상속. 실제 사용자 필요 없는 패널·지표는 연구 명세로 결정. 기존 optimized renderer는 Momentum 연구 adapter 결합이 있으므로 새 전략에 재사용 가능한 경계 확인; 공통 엔진에 자산/전략을 하드코딩하지 않는다. 필요 시 작은 adapter 확장을 먼저 제안한다.
- Run은 실행 단위, Case는 독립 포트폴리오 실험, Dashboard는 여러 Case의 분석 표시 단위. Index는 Run name/ID/실행일시/profile/assets/strategies/description/기간/verification/publication/독립 Run ID 컬럼(게시된 ID 자체가 단일 상세 진입 링크)만 표시. 1 Run = 1 논리 Dashboard, 기존 index.html과 report_manifest.json (상대 HTML 경로 및 공개 Case ID) 사용. 자산/파라미터 등 내부 분할 자유, 별도 Dashboard ID 없음. 개별 Case 성과는 상세 Dashboard에서 비교. FULL/LITE 공통 게시 JSON, 별도 웹 DB 없음. 승인된 공개 범위만 게시.
- GPT와 사용자가 연구·설계를 결정, 규모 큰 구현/검증/실행은 MCSVR OMP에 명시적 승인 후 위임. GPT는 작은 작업 직접 수행 가능. OMP UI 브라우저 검증/스크린샷 TODO 금지, UI 검토는 사용자. non-UI 검증/회귀 테스트/증거 확보는 OMP 책임. Codex saved reset은 어떤 경우에도 임의 소비하지 않는다. 원본 archive 불변, 새로운 Run ID 자동 배정, 승인 없는 push/공식 승격/게시 금지.

## Current Run / Revision and user-facing reporting rules

Read Run Output Contract §2.5 for the current management contract. Strategy ID stays fixed within a research topic; core logic evolution increments rNN, parameter/asset/period experiments use independent Runs within a revision. Existing date/serial ID format is retained; allocator harmonization is not yet implemented. No parent lineage or Dashboard ID is required. Index displays the clickable Run ID as the sole entry. Keep technical implementation notes and normal verification diagnostics out of the user-facing Dashboard; retain actual strategy description, relevant panel interpretation, and meaningful missing-data/provisional warnings.

## Next conversation

1. 사용자의 새로운 투자 아이디어를 받고 연구 질문, 수익 메커니즘, 반증 가능한 가설을 정의한다.
2. 초기 실험의 최소 범위, 입력·거래 자산, 신호/청산/비중 규칙, 벤치마크, 기간·비용·검증 기준과 LITE/FULL을 합의한다. 이전 Momentum 설정을 강제로 적용하지 않는다.
3. 해당 연구의 독립 전략 명세를 작성하고 승인받는다. 기존 프레임워크의 변경이 필요한 경우에만 별도로 제안하고, 전략 명세와 공통 프레임워크 명세를 혼합하지 않는다.
4. 승인 후 구현/실행 및 검증, 결과 해석은 실제 데이터로 수행한다. 다음 Run의 공식 승격/공개 범위는 별도 승인으로 결정한다.

Open: FULL/LITE Run ID 발급 규칙 통일 및 Baseline UI, OQ-04 HTML 정량 상한/FFN 최종 선별 통계, 실제 신규 LITE end-to-end 게시, 연구별 adapter 일반화 필요 여부, 독립 off-host backup. 신규 연구를 막는 항목으로 자동 간주하지 않는다.
