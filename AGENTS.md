# AGENTS.md

## Source of truth

개발 전 다음 문서를 우선 확인한다.

1. `doc/architecture.md`
2. `doc/specifications.md`
3. DB/Run 저장·Catalog·stock.db 연동이면 `doc/database/specifications.md` (Baseline v2, 물리 DDL·grain·검증 기준의 유일한 source of truth)
4. Reporting 개발·변경이면 `doc/reporting/specifications.md`와 `doc/reporting/architecture.md`
5. 관련 전략 작업이면 `doc/strategies/`의 해당 revision 명세
6. 백테스트 자동 실행 작업이면 `doc/automation.md`
7. Agent handover가 필요한 작업이면 `ai-share/PROTOCOL.md`
8. 모든 신규 Run/결과 분석 작업이면 `doc/run-output-contract.md` (필수 산출물 및 AI 컨텍스트 규약)

LITE/FULL 프로파일은 실행 호스트나 연구 규모가 아니라 **표준 Run DB 관리 모델의 준수 여부**를 뜻한다. LITE 연구는 기존 GitHub Actions 자동화, FULL 연구는 MCSVR OMP 로컬 실행을 기본 경로로 사용한다. 연구 프로파일은 사용자와 합의하고 AI가 임의 변경하지 않으며, manifest에 없는 과거 Run의 프로파일을 추정하지 않는다. 사용자가 특정 Run 하나에 한해 근거와 함께 소급 분류를 명시 승인한 경우에만 그 Run의 Catalog `settings_json`에 결정과 근거를 기록한다. Codex Agent는 workflow 실패, 데이터 이상, 구현 결함 등 deterministic automation만으로 해결하기 어려운 예외 진단에 사용한다.

## Development principles

- Strategy는 자유로운 Python 코드로 유지한다. 고정 DSL을 만들지 않는다.
- Core 책임은 `Strategy -> Runtime -> Portfolio` 구조를 따른다.
- Runtime은 fills와 flow-adjusted performance series를 생성한다.
- Portfolio는 cash와 symbol별 aggregate position을 중심으로 현재 회계 상태를 관리한다.
- Lot은 core에 추가하지 않는다. 특수 전략 상태는 Strategy에서 필요에 따라 관리한다.
- fee/slippage는 단순 global/run-level 설정으로 유지한다.
- FULL의 현재 운영 market data source는 MCSVR의 read-only SQLite stock.db다. 기존 Local MySQL, FinanceDataReader, Yahoo Finance 경로는 호환 지원하며 Strategy와 Runtime은 source-agnostic하게 유지한다.
- DB 접속 정보와 비밀값은 `.env`에서 읽고 repository에 commit하지 않는다.
- FFN은 performance analysis에 사용한다. Runtime/Portfolio accounting을 FFN에 맡기지 않는다.
- `bt`는 dependency가 아니라 설계 reference다.
- 흔한 요건을 단순하게 처리하고 실제 반복 요구가 없는 추상화는 추가하지 않는다.

## Reporting subsystem

- 사용자 Dashboard에 개발 명세·정상 실행 진단·비공개 Case 수·지표 재현 로그 등의 장황한 기술 설명을 출력하지 않는다. 설계·검증 기록에 보존한다. 실제 분석에 필요한 전략 설명, 패널별 수치 해석 및 데이터 누락/잠정 결과 경고만 간결하게 제공한다. Run/Revision/게시 관리의 최신 규약은 `doc/run-output-contract.md` 2.5와 `doc/reporting/catalog-pages.md`를 따른다.


- Reporting 계약은 `doc/reporting/specifications.md`, 설계는 `doc/reporting/architecture.md`를 따른다.
- Reporting은 이미 계산된 Runtime/FFN 결과를 읽기 전용으로 시각화하며, 매매·회계·성과 지표를 재계산하지 않는다.
- 신규 실험은 `reporting/composer.py`의 ChartComposer/Layer/Glyph 합성 계약 및 공통 selectable 성과 패널을 사용한다. 데이터 계산 기준과 렌더링은 분리하고 공통 엔진에는 전략/종목/지표별 조건을 하드코딩하지 않는다.
- 전략 특수 데이터 매핑은 reporting adapter가 담당한다. PSAR v1 렌더러는 신규 개발에서 deprecated이며 기존 기록 재현용으로 보존한다. 신규 엔진은 레이어 합성, 단위, 공유 시간축, 표시 범위, archived 결과 불변성을 검증한다. 기존 PSAR 회귀 테스트는 호환성 유지용이다.

- GitHub Pages 루트는 Run 단위의 공통 Research Index다. Run Name/ID, 실행 시각(KST), Profile, Assets, Strategies, Description, 기간, 검증 상태, 게시 여부, 상세 Dashboard 링크를 제공한다. 개별 Case 성과의 중복 게시와 Case 단위 필터는 폐기한다. Baseline 표시 및 자동 Run ID 발급 규칙의 통일은 별도 합의 전 구현하지 않는다. Strategy ID와 Revision은 기존 분리 컬럼으로 관리하고 핵심 로직 변경 시 Revision을 순차 증가시킨다. Run과 Dashboard는 논리적으로 1:1이며 부모 Revision/Run 및 별도 Dashboard ID 관리 요구사항은 없다. 승인된 게시용 snapshot에서 Run 메타데이터와 실제 상세 Dashboard 링크만 보여준다. Case 성과는 상세 Dashboard에서 분석하며 Index에 복제하지 않는다. Index는 Run Name, 독립 Strategy ID - Revision (`strategy_id-rNN`, 정렬 가능), 독립 Run ID 순서로 표시하며 앞쪽 독립 Run ID 컬럼의 ID를 단일 상세 진입 링크로 사용하고, Run 내부 HTML 분할은 연구별로 자유롭게 하되 report_manifest.json에 실제 포함 Case를 명시한다. 기존 파일 기반 연구 탐색은 Legacy에 유지한다. 게시 계약은 `doc/reporting/catalog-pages.md`를 따른다.

## Strategy management

전략 명세는 `doc/strategies/YYYYMMDD-<strategy-name>-rNN.md`로 관리한다.

- 날짜는 해당 revision을 만든 날짜다.
- 명세에는 `Strategy ID`와 `Revision`을 명시한다.
- 현재는 `Strategy ID = strategy_name`으로 운영한다. 예: `market_momentum`.
- 향후 별도 식별자가 실제로 필요해지면 Strategy ID 규칙을 확장한다.
- revision을 올릴지는 사용자가 결정한다. Agent/LLM이 임의로 revision을 증가시키지 않는다.
- 새 revision이 생겨도 이전 명세와 구현은 유지한다.
- 구현 수정 이력은 Git이 담당한다.

전략 전역 연구 리포트는 다음 경로를 사용한다.

```text
doc/strategies/reports/<strategy_id>.md
```

전략 리포트는 여러 revision/run을 관통하여 전략의 배경, 핵심 개념, 누적 evidence, hypotheses, 현재 판단, risk/open issue, 다음 전략적 질문과 User-LLM 합의 insight를 기록하는 living document다.

실제 전략 소스는 다음 경로를 사용한다.

```text
src/backtest_lab/strategies/<strategy_id>/<revision>.py
```

예:

```text
src/backtest_lab/strategies/market_momentum/r01.py
```

각 revision module에는 다음 식별값을 둔다.

```python
STRATEGY_ID = "market_momentum"
REVISION = "r01"
```

revision 전략은 명시적으로 import한다.

```python
from backtest_lab.strategies.market_momentum.r01 import MarketMomentumStrategy
```

`strategies/<strategy_id>/__init__.py`에서 특정 revision을 latest/default처럼 재-export하지 않는다.

공통 재사용 전략은 기능 이름의 module로 분리한다. 예: `strategies/target_weight.py`. 기존 public import가 있으면 `strategies/__init__.py`에서 re-export해 호환성을 유지한다.

전략 revision 테스트는 다음 경로를 사용한다.

```text
tests/strategies/<strategy_id>/test_<revision>.py
```

별도 Strategy registry/manager는 실제 필요가 생기기 전까지 두지 않는다.

## Run output management

전략 실행 결과는 다음 경로에 저장한다.

```text
runs/<strategy_id>/<revision>/<run_id>/
```

`run_id` 형식은 다음과 같다.

```text
YYYYMMDD-NNNN
```

운영 규칙:

- 4자리 serial은 같은 전략 revision의 같은 날짜 안에서 `0001`부터 순차 증가한다.
- 날짜가 바뀌면 serial은 다시 `0001`부터 시작한다.
- 실행마다 새 run directory를 만든다. 기존 run 결과를 덮어쓰지 않는다.
- 신규 Run의 LITE/FULL 프로파일별 산출물·보관·검증·게시 및 AI 조회 규약은 [`doc/run-output-contract.md`](doc/run-output-contract.md)를 반드시 따른다. 연구별 추가 산출물은 승인된 명세에서 정의한다.
- LITE는 기존 non-DB CSV 및 GitHub Actions 경로를 유지한다. FULL은 Run별 `research.sqlite`와 프로파일/연구 명세에 필요한 Research Output을 생성하고 전체 원본은 MCSVR에 보존한다. 모든 Run에 SQLite나 7종 분석을 강제하지 않는다. 기존 archive는 불변 보존한다.
- LITE/FULL은 실행 호스트나 데이터 크기가 아니라 **표준 Run DB 관리 모델**의 준수 여부다. `20261129-0005`는 2026-11-30 사용자 승인에 따라 이 Run 하나만 Catalog에 `LITE`/`legacy_summary`/`unknown`/`schema_version=NULL` 요약으로 소급 등록하며, 근거는 `runs.settings_json.retroactive_classification`에 기록한다. 다른 과거 Run에 일반화하지 않는다.
- GPT/Codex/OMP 및 모든 subagent는 대용량 Raw CSV/DB 전체를 컨텍스트에 직접 읽지 않는다. 프로그램/SQL로 처리하고 제한된 결과(기본 100행 및 10,000 UTF-8 bytes)와 요약만 받는다.
- LITE는 작은 원본 CSV를 GitHub에 보존한다. FULL은 승인된 Research Output/게시용 최소 추출물만 GitHub에 저장한다. 신규 외부 파일 저장소 도입은 보류한다.
- 자동 실행은 analysis report를 만들지 않는다.
- 사용자와 논의 후 사용자가 저장을 요청할 때만 같은 run directory에 Markdown analysis report를 작성한다.
- analysis report 기본 파일명은 `analysis-report.md`이며 사용자가 별도 파일명을 지정하면 사용자 지시를 따른다.
- analysis report는 Markdown/YAML tags를 사용하고 계산 사실, LLM 해석, 사용자와 합의된 결론을 구분한다.
- `Agreed Insights`는 자동 생성하지 않는다.
- 기존 `llm-analysis.md`는 과거 운영 방식의 유효한 historical artifact로 유지하며 자동화가 생성하거나 덮어쓰지 않는다.
- Run Analysis와 전략 전역 report는 상호 배타적일 필요가 없으며 필요한 evidence와 insight는 중복 기록할 수 있다.

### Database baseline (v2 rev 2.1, approved design)

DB·Run·Catalog·stock.db의 물리 모델, grain, DDL 및 검증 기준은 현재 `doc/database/specifications.md`(Baseline v2 revision 2.1, OPT01~08 및 2026-12-01 확정 변경)를 따른다. 최초 설계 commit `6019e68c3fe5b3c08635fdb1b3d46544d0b522cd`는 역사 참조이며 최신 명세를 대체하지 않는다. 이 절은 운영 규칙 요약이며 충돌 시 그 문서를 우선한다. 설계는 사용자 승인되었으며, 구현·실행 결과의 검증과 GPT/사용자 승격 승인 전에는 신규 Baseline을 공식 확정·게시하지 않는다. `20261201-0002`는 2026-12-01 사용자 승인으로 공식 FULL common baseline이 되었으며, 아래 identity를 따른다.

- 신규 FULL Run은 전략을 **실제로 재실행**한다. `20261129-0005`의 확정 입력 snapshot을 Runtime에 전달하고 결과를 새 Run SQLite에 직접 기록한 뒤 `20261129-0007` 확정 결과와 비교한다. 기존 상세 Run 데이터를 새 DB로 이관하지 않으며 전략 로직도 변경하지 않는다.
- Run ID는 기존 `YYYYMMDD-NNNN` 자동 배정 규칙을 따르고 특정 serial을 하드코딩하지 않는다. `0005`/`0006.staging`/`0007`은 수정·재실행하지 않고 read-only 입력/비교 기준으로만 쓴다.
- 신규 물리 키는 **INTEGER `run_pk`/`case_pk`/`asset_pk` PK/FK**이고 논리 문자열 ID는 dimension에 보존한다(OPT01). Catalog는 **schema version 2**, Run은 **schema version 3**이며 **view를 하나도 만들지 않는다**.
- `case_state`(case×timestamp)가 nav, cash, authoritative performance index, external flow, prestart, aggregate actual exposure, target exposure(정의 시)를 직접 보유한다. prestart 행은 Case당 정확히 1개로 nav=initial_cash, cash=initial_cash, performance_index=initial_performance, external_flow=0, actual_exposure=0, target_exposure NULL이다.
- `asset_holdings`는 **sparse snapshot**이다: 실제 보유 수량(0 제외)만 저장하고, 일별 `target_weight` 물리 컬럼을 두지 않으며(OPT03), `valuation_price_override`는 실제 평가가격이 공통 입력가와 다르거나 매핑 불가능한 예외에만 기록한다(NULL=공통 입력가 일치, OPT02). 없는 자산은 보유량 0으로 해석하되 누락/미수집을 정상 완료로 기록하지 않는다(OPT06).
- 판단·목표·체결은 `decisions`/`decision_targets`/`fills`에, 성과는 `cases`+`metrics_json`에 기록한다. 목표는 판단 시점 carry-forward 변경값(해제는 명시적 0, 최초 전/비적용은 NULL)이며 기간 시작 직전 목표를 포함해 1회 as-of 전개한다. 실제 판단 시점과 체결 시점을 구분하고 no-fill 판단도 보존한다(OPT03/OPT05).
- 전략별 반복 지표는 typed 확장 테이블을 쓰며, `indicator_series`는 입력/파라미터/알고리즘/기간/warm-up이 모두 같을 때만 fingerprint로 공유하고 미사용 지표 테이블을 강제 생성하지 않는다(OPT07). 전체 테이블·키·제약은 Database 명세 5절 DDL을 그대로 구현한다.
- `stock.db`는 Backtest-Lab에서 **read-only**다. 별도 market DB를 만들지 않으며 기간 부족/NULL/비정상 가격/중복/달력 차이는 보고하고 자동 기간 축소·소스 혼합은 금지한다.
- Catalog(`data/catalog.sqlite`)는 확정 Run의 요약 인덱스다. 신규 완료 Run은 `run_pk`/`case_pk`를 결정적으로 할당하고 cases/assets/artifacts를 한 트랜잭션으로 등록하며, 과거 Run은 상세 시계열 없이 **요약만** 소급 등록한다. Catalog에서 독립 성과 계산을 하지 않는다.
- 분석·리포트는 canonical physical table을 parameterized SQL로 직접 읽고 INTEGER 키를 논리 ID로 1회 매핑한다. SQL은 항상 parameterize하고 식별자는 allow-list로 제한하며 read-only 연결과 허용된 Run root, allowed SELECT만 사용한다. 대량 raw 출력은 공통 context 한도(5 samples, 100 rows AND 10,000 UTF-8 bytes, 30초 timeout)를 따른다.
- **raw 데이터의 AI 분석은 SQLite/SQL만 사용한다.** LITE raw CSV는 필요 시 결정적 프로그램으로 분석용 SQLite로 변환한 뒤 동일 제한을 적용하며, 이 변환은 데이터 이관이 아니다. 기존 CSV query 유틸리티가 raw 분석을 제공하면 SQLite 인터페이스로 변경한다.
- 완료 Gate는 OPT01~08 검증과 신규 경로 전체의 구 DDL/stale-path 감사다. TEXT PK/FK, dense holdings, `valuation_price`/`target_weight` 물리 컬럼, 중복 인덱스, 구 View/중복 테이블 잔재를 확인하고 허용 잔재의 이유를 보고한다. 파괴적 reset/delete와 검증되지 않은 이전 staging의 공식 승격은 금지한다.
- 분석/리포트가 반환하는 값은 archive에서 결정적으로 도출되어야 하며, Reporting은 투자 수치를 다시 계산하지 않는다. host-side 게시 파생물은 승인된 asset/case에 한해 한 번만 계산하고 원본 Run에 영속하지 않는다.

#### 공식 FULL common baseline (2026-12-01 사용자 승인)

- `gold_trend_research/r01/20261201-0002`를 공식 FULL common baseline으로 지정한다. schema version 3, view 0, 72 cases/8 assets/16 indicator methods이며 clean `research.sqlite` SHA-256은 `b3d522bde9759e007b1ae34c020f9fda3b77a6332d2cd5939d27fe1479c9ee22`(77,807,616 bytes)다.
- Lineage는 frozen `20261129-0005` 입력 snapshot과 `20261129-0007` 비교 기준이다. `0005`/`0006.staging`/`0007`과 그 이전 archive는 수정하지 않는다.
- 실행 provenance는 Run manifest의 `dirty_code_sha256`와 일치하는 `20261201-0002-sources.zip`(SHA-256 `61c9350a82dd49e878a52b17c7b19bc020adef71aa758af3150a44037d4f34dc`, 20 files)이다. Run manifest에 git commit SHA는 없으므로 특정 commit SHA를 실행 SHA로 주장하지 않는다. 이후 비교 Reporting/UI 소스는 실행 provenance가 아니며 데이터 재실행 없이 표시 계층에만 적용한다.
- 공개 범위는 SPY/QQQ/GLD와 공개 6개 전략(Buy & Hold, Trend 2.0, Trend 2.5, Fixed 80/20, SMA105 LONG, 3LB LineBreak Long/Cash)이다. 기존 72-case DB/Research Output은 보존하고 `CONTRA*`/`FIXMATCH_CONTRA2`와 `FIXMATCH_TREND2`는 selector/게시에서 제외한다. 공개 HTML만 게시하며 SQLite/raw CSV/민감 로컬 경로는 올리지 않는다.
- 실제 브라우저/스크린샷/시각·사용성 검증은 사용자 담당이며 OMP는 비UI 검증과 HTML 정적 검사만 수행한다.

LITE CSV archive 예 (신규 필수 요건은 Run 계약 참조):

```text
runs/tripod_nasdaq_leverage/r01/20260904-0001/
├─ input_prices.csv
├─ ffn_stats.csv
├─ performance_summary.csv
├─ equity_curves.csv
├─ daily_signals.csv
├─ regime_summary.csv
├─ yearly_performance.csv
├─ exposure.csv
└─ analysis-report.md   # 사용자 요청이 있을 때만
```

## FULL Runner entry point

신규 FULL 실행은 `backtest_lab.full_archive.runner.run_full(RunRequest, RunExecution)` 한 곳에서 시작한다. Runner가 Run ID/staging, execute→export→validate→document→finalize→register 단계, 단계별 재개, 완료 archive 불변성 및 Catalog 등록을 담당한다. 전략 고유 조각(입력 snapshot, case 실행, 선택 export/validate/document 확장)만 hook으로 제공하고, 공통 exporter/validator/manifest/Catalog registrar는 각각 `export.py`, `validation.py`, `manifest.py`, `catalog.py`를 재사용한다. 개발/테스트는 `register=False`로 Catalog 등록을 생략할 수 있고, 게시·공식 Baseline 승격은 별도 사용자 승인 없이는 수행하지 않는다. r02의 실제 실행 경로인 `r02_pipeline.execute_r02_run`도 같은 Runner를 호출하며, 기존 r01 경로는 보존한다.

## Backtest automation

GitHub Actions 기반 자동 실행의 상세 규칙은 `doc/automation.md`를 따른다.

Trigger:

```text
automation/backtest-request.json
```

- LLM은 실행을 요청할 때 이 파일을 갱신한다.
- request는 `strategy_id`, `revision`, `mode` 등 declarative field만 포함한다.
- shell command, Python expression, 임의 module path 같은 executable text를 넣지 않는다.
- dispatcher가 `(strategy_id, revision, mode)`를 source code의 명시적 allow-list에 매핑한다.
- LLM이 run serial을 지정하지 않는다. dispatcher가 request date와 기존 run directory를 보고 다음 serial을 배정한다.
- workflow는 pytest 통과 후에만 실데이터 backtest를 실행한다.
- GitHub Actions는 LITE 연구의 검증된 작은 CSV archive 및 결과 locator를 commit/push한다. FULL의 백테스트는 MCSVR에서 수행하고 승인된 게시용 결과만 Actions로 전달한다.

Latest result manifest:

```text
automation/backtest-result.md
```

- 이 파일은 performance report가 아니다.
- latest successful run의 identity, output directory, output filename, 향후 `report_url`만 지칭한다.
- CAGR, Sharpe, drawdown 등 raw result 값은 복사하지 않는다.
- LLM은 manifest와 제한된 Research Output/SQL 결과를 사용한다. raw 파일 전체를 직접 읽지 않는다.

## Implementation discipline

- 구현은 작고 추적 가능하게 유지한다.
- Strategy 판단, Runtime execution, Fill, Portfolio 변경의 경계가 코드에서 명확해야 한다.
- 동일 입력과 설정은 동일 결과를 만들어야 한다.
- core 테스트는 `doc/specifications.md`, 전략 테스트는 해당 revision 명세의 acceptance/test scenarios를 기준으로 한다.
- 신규 구현의 초기 검증에서는 전체 테스트를 실행한다. 이후 수정에서는 변경 영향 범위의 테스트만 실행하며, 영향 범위가 불명확하거나 공통/core 변경이 있는 경우에만 필요한 범위로 확대한다.
- 설계 결정을 바꿔야 할 필요가 생기면 임의로 확대 구현하지 말고 blocker/question으로 공유한다.

## AI Share

ChatGPT와 Codex 간 메시지 및 세션 handover가 실제로 필요한 경우 `./ai-share/PROTOCOL.md`를 따른다.

정상적인 백테스트 실행/검증 결과 전달에는 `agent-to-llm.md`를 사용하지 않는다. GitHub Actions의 `automation/backtest-result.md`와 해당 Run의 표준 Research Output 및 제한된 SQL 조회가 기본 전달 경로다.

Agent를 예외 진단에 사용한 경우에만 작업 결과를 `agent-to-llm.md`에 최소한으로 정리하고 GitHub remote에 commit/push한 뒤 완료로 간주한다.
