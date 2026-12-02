# Run Output Contract (Baseline v2 rev 2.1 정합)

상태: 2026-11-30 Baseline v2 revision 2.1 정합. 설계는 사용자 승인되었으며, 구현·실행 결과의 검증과 GPT/사용자 승격 승인 전에는 공식 확정·게시하지 않는다. `20261201-0002`는 2026-12-01 사용자 승인으로 공식 FULL common baseline이 되었으며(2.4), 다른 신규 Baseline에는 승인 Gate를 계속 적용한다. 물리 모델, grain, DDL, Catalog/Market/Run 책임, 검증 기준은 현재 `doc/database/specifications.md`(revision 2.1, OPT01~08 및 2026-12-01 확정 변경)가 유일한 source of truth다. 최초 설계 commit `6019e68c3fe5b3c08635fdb1b3d46544d0b522cd`는 역사 참조다. 본 문서와 충돌하면 그 문서를 우선한다. 이 문서는 LITE/FULL 프로파일, Research Output 형식, AI 컨텍스트 보호, legacy archive 불변 규칙을 유지하면서, 일시 중단된 이전 계획을 **실제 전략 재실행** 기준으로 대체한다.

적용 범위: 모든 신규 연구/백테스트 Run (로컬 OMP/Codex, GitHub Actions 공통).
전략/Runtime/Portfolio/FFN 계산 계약과 Reporting 계약은 기존 명세를 유지한다. 전략별 연구 명세에서 사용자가 승인한 프로파일 및 연구 질문에 필요한 산출물과 분석 기준을 정의한다.

Baseline v2 rev 2.1 요지:
- 신규 FULL Run은 기존 전략 소스를 **실제로 재실행**한다. `20261129-0005`의 확정 입력 snapshot과 전략 설정을 Runtime에 전달하고, 결과를 새 Run SQLite에 직접 기록한 뒤 `20261129-0007` 확정 결과와 비교한다. 기존 상세 Run 데이터를 새 DB로 이관하지 않는다.
- 신규 Run ID는 기존 `YYYYMMDD-NNNN` 자동 배정 규칙을 따르며 특정 serial을 하드코딩하지 않는다.
- 물리 키는 **INTEGER surrogate PK/FK**(`run_pk`/`case_pk`/`asset_pk`)이고 논리 문자열 ID(`run_key`/`case_id`/`asset_id`)는 dimension 테이블에 보존한다. 신규 Run DB는 **schema version 3**, Catalog는 **schema version 2**이며 **SQLite view를 0개** 만든다.
- `asset_holdings`는 **sparse snapshot**이다: 실제 보유 수량(0 제외)만 저장하고, 일별 `target_weight` 물리 컬럼을 두지 않으며, `valuation_price_override`는 실제 평가가격이 공통 입력가와 다르거나 매핑 불가능한 **예외에만** 기록한다.
- `decisions`/`decision_targets`는 판단 시점·순번과 as-of carry-forward 목표를 보존한다.
- `20261129-0005`, `20261129-0006.staging`, `20261129-0007` 및 기존 archive/staging은 수정·재실행·재작성하지 않는다.
- 신규 Run의 필수 Research Output은 7종(manifest, verification, summary, comparison, annual, regime, underperformance_periods)이다.
- OPT01~08 수용 기준과 구 DDL/stale-path 감사가 완료 Gate다. 공식 확정·게시는 GPT 검토와 사용자 승인 이후에만 수행한다. `20261201-0002`는 이 Gate와 2026-12-01 사용자 승인을 통과한 공식 baseline이다.

## 1. 목적과 책임

- Raw Data: 실제 실행에 사용한 가격, 판단, 체결, 회계 및 성과의 재현 가능한 기계 기록. LITE는 기존 CSV archive, FULL은 Run별 SQLite에 저장한다.
- Research Output: 원본 기록과 명시된 분석 규칙에서 프로그램으로 생성하는 연구용 산출물. 필수 범위는 아래 프로파일과 연구 명세를 따른다. GPT, Codex, OMP 및 subagent의 기본 분석 인터페이스다.
- Publication Package: 사용자 승인 범위에 한하여 CSV 또는 SQLite/Research Output에서 결정적으로 추출하는 게시용 파생물. 별도 원천 데이터가 아니며 게시에서 제외된 케이스도 원본에 보존한다.
- DB 책임 분리: Catalog(`backtest-lab/data/catalog.sqlite`)는 전체 연구 이력·Case 성과·산출물 조회용 등록본, Market(`MCSVR D:\WORKSPACE\DB\stock.db`)은 공통 가격의 최신 원본, Run(`runs/<strategy_id>/<revision>/<run_id>/research.sqlite`)은 실행 당시 입력·판단·체결·회계·성과의 불변 원본이다. Catalog는 확정 Run 또는 검증된 LITE 요약에서 복제 가능한 인덱스이며 독립 성과 계산을 하지 않는다.
- AI는 코드/SQL을 작성하고 집계된 증거를 해석한다. 프로그램이 원본을 읽고 계산한다. HTML Reporting은 검증된 데이터만 읽고 투자 계산을 다시 하지 않는다.

## 2. 프로파일, 경로와 불변성

### 2.1 프로파일 선정

LITE/FULL은 실행 호스트(로컬/CI)·머신·연구 규모·데이터 용량이 아니라 **표준 Run DB 관리 모델의 준수 여부**를 나타낸다. LITE는 Run별 표준 SQLite를 만들지 않고 기존 non-DB archive와 Research Output 규약으로 관리하는 모델이고, FULL은 Run별 SQLite를 원본으로 직접 기록·검증하는 모델이다(신규 Run은 schema version 3). 같은 호스트에서 실행된 Run도 어떤 관리 모델을 따르는지로 분류하며, 호스트나 크기만으로 프로파일을 자동 결정하지 않는다.

| 항목 | LITE | FULL |
| --- | --- | --- |
| 분류 기준 | Run별 표준 SQLite 없이 non-DB archive/Research Output 규약 준수 | Run별 SQLite를 원본으로 직접 기록·검증(신규 schema version 3) |
| 목적 | 간단한 가설 확인, 소규모 비교·검증 | 대규모 케이스/시계열, 반복 정밀 분석 |
| 기본 실행 경로 | GitHub Actions (기존 자동화 유지) | MCSVR OMP (로컬) |
| 원본 | CSV 등 기존 non-DB 형식 | Run별 SQLite (3절) |
| 원본 보관 | GitHub의 작은 Run archive | MCSVR의 내구성 있는 로컬 archive |
| Research Output | 4절의 공통 최소 3종 및 연구별 필요 산출물 | 4절의 7종 및 연구별 조건부 산출물 |
| 게시 | 기존 Actions/Pages 경로 | 승인된 최소 게시용 추출물을 GitHub에 반영하고 공통 Actions/Pages renderer 사용 |

프로파일은 실행 전에 사용자와 연구 목적/분석 복잡성/표준 Run DB 관리 필요성을 고려하여 결정한다. 호스트·머신·데이터 크기만으로 자동 분류하지 않으며 AI가 임의 변경하지 않는다. 고정 용량 임계값은 두지 않는다. LITE를 폐기하거나 원본 저장 방식을 변경하지 않는다. LITE가 커져 FULL로 전환할 때 원본 Run을 보존하고 lineage를 기록한다. LITE에 SQLite 원본이나 FULL 분석 전체를 강제하지 않는다. 공통 계산·검증·컨텍스트 보호·Reporting 원칙은 양쪽에 적용한다.

#### 소급 프로파일 분류 (예외)

프로파일이 선언되지 않은 과거 Run은 원칙적으로 Catalog 등록 시 `CatalogClassificationError`로 차단하며, archive 모양이나 호스트로 프로파일을 추정하지 않는다. 사용자가 특정 Run **하나**에 대해 근거와 함께 소급 분류를 명시 승인한 경우에만 그 Run을 등록할 수 있다. 결정은 `runs.settings_json.retroactive_classification`에 `decision`, `scope=this_run_only`, 승인자/승인일, `profile`, `basis`, `not_based_on`, `historical_profile`, `resolved`(status/schema_version)로 기록한다. 이 예외는 다른 과거 Run에 대한 일반 규칙·기본값·추론 경로가 아니며 archive나 Run DB를 수정하지 않는다.

`20261129-0005`는 `profile`/`status`/Run DB schema version이 선언되지 않았고 Run별 표준 SQLite가 없는 로컬 CSV archive다. 2026-11-30 사용자 승인에 따라 이 Run 하나만 Catalog에 `profile=LITE`, `registration_kind=legacy_summary`, `status=unknown`, `schema_version=NULL` 요약으로 소급 등록한다. 분류 근거는 호스트·머신·연구 규모가 아니라 **standard Run DB management compliance**이며, 원본 archive와 `20261129-0007`/candidate는 변경하지 않는다. 0005를 source로 쓰는 신규 candidate payload/manifest는 obsolete blocker를 생성하지 않고 settings에 동일한 `source_run_classification`을 기록한다. 기존 candidate bundle manifest/addendum은 historical evidence로 보존하며, blocker 해소는 별도 update evidence artifact로만 기록한다.

### 2.2 경로

LITE: 기존 `runs/<strategy_id>/<revision>/<run_id>/` 내 CSV archive 구조와 기존 renderer 입력을 유지한다. 신규 공통 최소 산출물은 `research/`를 기본 위치로 하되, 기존 runner의 동등한 파일은 명시적 manifest 매핑으로 재사용할 수 있다. 중복 CSV 생성은 불필요하다. 신규 최소 계약 구현 전 기존 실행 경로는 계속 사용 가능하며 미충족 항목만 명시한다.

FULL:

```text
runs/<strategy_id>/<revision>/<run_id>/
  research.sqlite       # schema version 3, zero views (3절)
  research/
    manifest.json
    verification.json
    summary.csv
    comparison.csv
    annual.csv
    regime.csv
    underperformance_periods.csv
  analysis-report.md    # 사용자 요청 시에만
```

`relative_paths.csv`는 `20261129-0007` legacy archive에만 존재하며 신규 Run은 생성·영속하지 않는다. legacy `weakness_events.csv`는 LITE/과거 archive 규칙으로 유지하고 신규 FULL Run은 생성하지 않는다.

Run ID는 기존 YYYYMMDD-NNNN 자동 배정 규칙을 따른다. dispatcher가 request date와 기존 run directory를 보고 다음 serial을 배정하며, 실행자·LLM이 serial을 지정하지 않는다. FULL의 모든 케이스를 같은 Run DB에 저장한다. 완료된 Run은 불변이다. 기존 CSV Run은 삭제·덮어쓰기·재실행하지 않는다. 실패 또는 blocked staging은 공식 latest로 승격하지 않는다. 임시 경로에서 생성·검증하고 close/hash 후 기존 archive와 충돌하지 않는 새 디렉터리로 원자적으로 확정한다.

### 2.3 보관 및 게시

- LITE: 기존 GitHub Actions가 작은 CSV 원본 및 연구 결과를 GitHub에 commit하는 방식을 유지한다. 대용량 Raw가 예상되거나 발생하면 무리하게 Git에 올리지 말고 FULL 전환을 제안한다. 임시 Actions runner/기간 제한 artifact를 유일한 보관본으로 삼지 않는다.
- FULL: 전체 SQLite와 Raw/재현 정보는 MCSVR의 내구성 있는 로컬 archive에 보존한다. GitHub에는 사용자 승인된 Research Output, manifest/locator, 소스 및 게시용 최소 추출물만 commit한다. 전체 SQLite, 대량 Raw CSV, 대형 로그, 임시 파일은 Git에 올리지 않는다. Catalog와 Run 파일은 로컬 보존하며 Git에는 승인된 요약/게시용 산출물·코드·명세만 반영한다.
- 신규 외부 파일 저장소(Cloudflare R2 등), 독립 연구 플랫폼/외부 DB 서버/일반 금융 회계/별도 가격 수집 시스템/ORM 도입은 범위 밖이다. DB를 별도 서비스로 공개하지 않는다.
- GitHub Pages 게시와 Run 생성/공식 승격은 별도 단계다. FULL은 게시용 추출물을 GitHub에 반영한 후 Actions가 기존 공통 renderer로 읽기 전용 게시한다. 기존 latest locator인 automation/backtest-result.md는 성과 복제 없이 Run identity, profile, 저장 위치, manifest와 승인된 report URL만 지칭한다.
- 게시는 host-side에서 좁게 수행한다. 승인된 asset(GLD, SPY, QQQ)과 허용 case만 공통 direct reader로 읽어 시각화 파생 곡선(drawdown/relative path)을 선택 case당 정확히 한 번 계산하고 페이지에 넘긴다. `CONTRA*`와 `FIXMATCH_CONTRA2`는 DB와 Research Output에는 72 case 전체로 보존하지만 게시 dashboard/selector와 파생 계산 대상에서는 제외한다. 게시 제외는 원본 삭제나 재계산을 의미하지 않는다.
- host-side 파생물은 Run 디렉토리에 영속하는 Research Output이 아니며 `relative_paths.csv`로 저장하지 않는다. 파생 대상 인터벌은 아카이브된 `start_date..end_date`(open A episode는 마지막 관측)와 정확히 일치해야 한다. matched comparator를 표시할 때도 동일 인터벌로만 잘라 쓰고 ex-post임을 명시하며, 없으면 NULL/미표시로 둔다. Reporting은 전달받은 파생값을 재계산하지 않는다.

게시용 snapshot은 [Run 단위 Index 규약](reporting/catalog-pages.md)에 따른다. FULL은 기존 연구 Catalog에서, LITE는 표준 Research Output에서 승인된 메타데이터를 추출한다. 별도 웹 DB는 만들지 않으며, 개별 Case의 중복 성과 수치를 게시용 JSON에 보존하지 않는다. 개별 Case ID·label·symbols는 승인된 상세 Dashboard coverage 검증에 필요한 최소 정보로만 유지한다. Root Index는 Run 목록과 독립 Run ID 컬럼의 단일 상세 진입 링크를 제공하고 상세 차트에서 성과를 비교한다. Run별 index.html과 report_manifest.json은 논리적 Dashboard의 게시 계약이며 별도 Dashboard ID를 도입하지 않는다. Strategy ID와 순차 Revision, Run ID는 기존 분리 컬럼 유지. 부모 Revision/Run 관리 요구사항 없음.

### 2.4 공식 FULL common baseline identity (2026-12-01 사용자 승인)

`gold_trend_research/r01/20261201-0002`를 공식 FULL common baseline으로 지정한다. 이후 FULL 공통 Reporting/검증은 이 Run identity와 clean DB hash를 기준으로 하며, 기존 `20261201-0002` staging을 재실행하거나 데이터를 재작성하지 않는다.

| 항목 | 확정 값 |
| --- | --- |
| Run ID / run_key | `20261201-0002` / `gold_trend_research/r01/20261201-0002` |
| 저장 계약 | Run schema version 3, zero views, INTEGER PK/FK, sparse holdings |
| 규모 | 72 cases / 8 assets / 16 indicator methods |
| Clean DB | `research.sqlite` SHA-256 `b3d522bde9759e007b1ae34c020f9fda3b77a6332d2cd5939d27fe1479c9ee22` (77,807,616 bytes) |
| Execution DB (pre-clean) | SHA-256 `3fda58b61dbb00edf0ace7bdd8a2548da50c73b272cf1b38183dd78a01f89662` |
| Lineage | frozen input `20261129-0005`; comparison `20261129-0007`; prior archives immutable |
| Execution provenance | `20261201-0002-sources.zip` SHA-256 `61c9350a82dd49e878a52b17c7b19bc020adef71aa758af3150a44037d4f34dc` (20 files), each matching the staged Run manifest `dirty_code_sha256` |

Clean DB는 원 실행 DB에서 저장된 SMA 계산값 78,384개(39,192 numeric + 39,192 null)만 제거하고 895,465 rows를 대사한 결과다. 전략 재실행, 판단/체결/성과 변경, 과거 Run 수정은 없다. Run manifest에는 git commit SHA가 없으므로 특정 commit SHA를 실행 SHA로 기록하지 않는다. 비교 Reporting/UI를 위해 이후 수정된 소스는 execution provenance가 아니며, baseline 데이터는 재실행하지 않고 표시 계층에만 적용한다.

공개/게시 범위: SPY/QQQ/GLD, 공개 6개 전략(Buy & Hold, Trend 2.0 (2/2), Trend 2.5 (2.5/2), Fixed 80/20, SMA105 LONG, 3LB LineBreak Long/Cash). 기존 72-case DB와 Research Output은 보존하며 `Equal Exposure (Trend 2.0)`/`FIXMATCH_TREND2`는 공개/향후 기본 실행에서 제외하고 `CONTRA*`/`FIXMATCH_CONTRA2`는 selector/게시에서 제외한다. 실제 브라우저/스크린샷/시각·사용성 검증은 사용자 담당이며 OMP는 비UI 검증만 수행한다.

### 2.5 Strategy Revision / Run / Dashboard 관리 규약 (2026-12-01)

- Strategy ID는 연구 주제의 고정 식별자. Revision은 해당 Strategy ID 내 `r01`, `r02`, `r03` 순차 번호이며 핵심 투자 로직 변경 시 증가시킨다. 동일 로직의 자산·기간·파라미터 변경이나 추가 검증은 동일 Revision의 독립 신규 Run으로 저장한다.
- 화면 표기는 `strategy_id-rNN`, 실제 Catalog의 `strategy_id`, `revision`, `run_id`는 별도 컬럼. 전체 논리 식별자는 `strategy_id/revision/run_id`; Run 내부 Case 식별과 기존 PK/FK는 유지한다. 부모 Revision/Run 계보는 필수 관리하지 않으며 기존 nullable parent 컬럼은 호환성으로 보존한다.
- Run ID는 현재 `YYYYMMDD-NNNN` 자동 발급을 유지하고, 날짜와 실행 시작 시각은 구분한다. Strategy·Revision별 날짜 serial을 공통화하는 안은 제안 상태이며 FULL/LITE의 탐색 범위·동시 실행 충돌·날짜 기준을 합의하기 전 allocator를 변경하지 않는다. 기존 Run 번호의 소급 변경·재사용 금지.
- 하나의 Run은 하나의 논리 Dashboard와 하나의 진입 URL을 가진다. 별도 Dashboard ID 없음. Index에서는 Run Name, 독립 Strategy ID - Revision (`strategy_id-rNN`, 정렬 가능), 독립 Run ID 순서로 표시하고 게시된 ID만 링크로 제공한다. 내부 페이지 분할 기준과 파일명은 자산에 종속되지 않으며 `index.html` 및 `report_manifest.json`의 명시적 Case coverage를 따른다.
- 0002는 첫 적용 사례. 기존 research.sqlite 및 72 Case 원본은 불변; 승인 공개 48 Case 중 SPY/QQQ/GLD 18 Case를 게시한 부분 게시 상태. 새 연구에 이 공개 범위를 일반화하지 않는다.
- 상세 Dashboard는 분석을 위한 사용자 화면이다. 구현 규약, 내부 검증 진단·정상 동작 확인·비공개 Case 수 등은 설계 문서와 검증 산출물에 기록하고 UI에 반복 고지하지 않는다. 실제 분석에 영향을 주는 누락·잠정 결과 경고와 전략 설명, 패널별 수익률 단위/해석 기준만 간결하게 표시한다.
- Baseline 표시 및 새로운 자동 승격/버전 관리 기능은 별도 합의 전 도입하지 않는다. 0002의 공식 기술적 reference identity는 유지한다.

## 3. FULL Run SQLite schema version 3

이 절은 FULL에만 적용한다. LITE에는 DB schema나 DB 변환을 강제하지 않는다. **물리 DDL은 `doc/database/specifications.md` 5절(commit `6019e68`)을 그대로 구현한다.** 아래는 구현 계약 요지이며 DDL을 재정의하지 않는다.

공통 규칙:
- 신규 물리 참조는 INTEGER `case_pk`/`asset_pk`(및 Catalog `run_pk`)를 사용하고, 논리 문자열 ID는 dimension에 보존한다. 단일 INTEGER PK는 rowid alias, 복합 PK는 `WITHOUT ROWID`다. 신규 시계열 테이블에 TEXT FK를 두지 않는다.
- Reader는 논리 ID를 최초 1회 매핑하고 CSV/리포트의 기존 문자열 `case_id`/`asset_id`/`run_key`는 유지한다.
- 모든 날짜·시각은 정규 ISO 8601 TEXT, exchange timezone/valuation calendar는 metadata에 선언, 숫자는 REAL/INTEGER, flag는 INTEGER 0/1, JSON은 UTF-8 TEXT, 숫자 없는 경우/비적용은 NULL(0 대체 금지), 금액/수량/가격/수익률은 원본 정밀도 보존, 비중/수익률/수수료율은 ratio(0.10=10%), MDD는 0 이하.
- 연결마다 `PRAGMA foreign_keys=ON`, `PRAGMA user_version=3`. **신규 Run에는 view를 만들지 않으며 legacy 호환 view도 만들지 않는다.**
- 정형 공통 컬럼과 JSON(`metrics_json`/`details_json`/`settings_json`/`extras_json`)에 동일 정보를 중복 저장하지 않는다(OPT05). 원본과 Catalog 요약의 의도된 복제는 예외다.
- 추가 인덱스는 실제 workload/EXPLAIN 근거가 있을 때만 만들고, UNIQUE와 중복되는 인덱스(예: 과거 `runs_strategy_date`)를 만들지 않는다(OPT04/OPT08).
- writer는 타입/유한값/JSON/필수성/중복·시점/자산 역할과 회계 규칙을 검증한다. DDL의 nullable은 레거시/비적용 metric 또는 실제 미제공 값을 위한 것이며 신규 실행의 필수 정보 누락을 허용하지 않는다.

| 테이블 | 키 | 계약 요지 |
| --- | --- | --- |
| run_metadata | key | run_key, schema/contract version, strategy/revision, execution_kind, parent_run_key, code SHA·dirty source hash, dependency versions, initial settings, input fingerprint, source/price basis, calendar/timezone, fee/slippage/flow timing, metric definition, execution status. DB 내부 자기 해시 저장 금지; 닫힌 DB 해시는 외부 manifest에 기록 |
| cases | case_pk | `case_pk INTEGER PRIMARY KEY`, `case_id TEXT NOT NULL UNIQUE`, label, kind, strategy/revision, parameters_json, 실행 기간, currency, `initial_cash>0`, `initial_performance>0`, metric_basis, 공통 성과 컬럼과 `metrics_json`. 정형 공통 컬럼과 JSON 중복 금지; 추가 FFN/전략별 성과만 metrics_json에 원래 이름·값·단위로 보존. benchmark/ex-post 여부는 case_benchmarks/parameters_json에 명시 |
| assets | asset_pk | `asset_pk INTEGER PRIMARY KEY`, `asset_id TEXT NOT NULL UNIQUE`, asset_key(시장+종목 안정 식별자), symbol, market, currency, source, source_symbol, price_basis, calendar; UNIQUE(asset_key,source,source_symbol,price_basis). 같은 asset_key라도 가격 출처/기준이 다르면 별도 asset_id. Case마다 복제하지 않는다 |
| case_assets | case_pk, asset_pk, role | role `signal`/`trade`/`reference`. QQQ 신호→QLD/PSQ 거래, 동일 자산 signal+trade를 표현. Catalog case_assets는 요약 등록 관계이며 Run asset에 직접 FK를 걸지 않는다 |
| input_prices | asset_pk, timestamp | close는 **실제 Runtime에 전달한 가격**, open/high/low/volume/adj_close/dividends/stock_splits/capital_gains는 원본 제공 시 보존. warm-up 포함. 원본 OHLC와 사용 close의 basis가 다르면 구분하며 혼합 계산 금지. Run당 1회 저장 |
| case_state | case_pk, timestamp | case×timestamp post-trade/post-flow 실제 상태. `nav`, `cash`, `performance_index`(authoritative), `external_flow`, `actual_exposure`, `target_exposure`(정의된 목표가 있을 때만). prestart 행 정확히 1개: 첫 daily 이전 timestamp, `is_prestart=1`, nav=initial_cash, cash=initial_cash, performance_index=initial_performance, external_flow=0, actual_exposure=0, target_exposure NULL. unique partial index로 1개 보장. 완료된 case_state는 해당 시점 전체 실제 holdings snapshot 수집·검증 완료를 의미한다 |
| asset_holdings | case_pk, timestamp, asset_pk | sparse snapshot: 실제 보유 수량(`quantity<>0`), `market_value`, `actual_weight`, `valuation_price_override`(nullable). 0보유 행을 저장하지 않으며 없는 자산은 보유량 0으로 해석한다(가격 관측/거래 후보 여부와 별개). `valuation_price_override`는 실제 평가가격이 `input_prices.close`와 다르거나 매핑 불가능한 예외에만 기록하고, NULL은 공통 입력가와 일치를 뜻한다. **일별 자산별 `target_weight` 물리 컬럼을 두지 않는다.** prestart는 현금뿐이므로 holdings 불필요. 누락/미수집을 정상 완료로 기록하지 않는다 |
| decisions | case_pk, decision_id | 전략의 실제 판단 시점·순번과 `decision_type`/`reason`/`target_exposure`(해당 시) 및 `details_json`. 체결 없이 유지된 판단도 보존. 동일 시점 결정 순번 유지. 기존 Momentum 필드(월간 기준가격, sampled_return, previous_target, pretrade_weight, target_change 등)는 details_json에 보존하되 정형 컬럼 내용을 재저장하지 않는다. order 생성 시각과 체결 시각을 혼동하지 않는다 |
| decision_targets | case_pk, decision_id, asset_pk | 판단 시점 자산별 목표 비중. 기본은 결정 시점 발효 자산별 변경값(carry-forward)이며 목표 해제는 명시적 0, 최초 결정 전/비적용은 NULL. 조회 기간 시작 직전 목표를 포함하고 결정 목록을 1회 읽어 as-of 전개하며 매일 상관 서브쿼리를 반복하지 않는다. 목표 전체 합/현금 의미는 전략 계약에 정의 |
| fills | case_pk, fill_id | 실제 순번·자산·체결 시각·수량·reference/fill price·notional·fee·slippage·cost. 현재 비용 산식/단위 유지(금액, 절댓값 notional 등), 새 산식 도입 금지. decision_id는 실제 연결 가능한 경우에만 기록. 같은 날 체결 순서 유지 |
| case_benchmarks | case_pk, benchmark_case_pk, benchmark_type | Buy & Hold, Matched Exposure 등 복수 비교군. ex-post match는 `is_ex_post=1`. 원래 평가 기간과 basis 검증. benchmark 자체는 독립 Case |
| source_files | source_id | locator, role, sha256, bytes, rows, details_json. 기존 원본을 DB에 blob으로 중복 보관하지 않는다 |
| verification | check_id | status `pass`/`fail`/`not_applicable`, expected_json, actual_json, evidence. 실제 실행/비교 근거 |

- `case_state`의 `performance_index`는 Runtime이 확정한 authoritative 값을 직접 저장하며 NAV로 재구성하지 않는다. `actual_exposure`는 ETF 시장가치 기준 `sum(market_value)/NAV`(현재 long-only 현금/ETF 모델)이다. `target_exposure`는 실제 정의된 목표가 있을 때만 저장한다.
- `asset_holdings`의 유효 평가가격은 `valuation_price_override`가 있으면 그 값, 없으면 `input_prices.close`다. 실제 보유 자산만 저장하므로 0007 같은 dense 결과와 비교할 때 프로그램이 거래자산 기준 0행을 복원해 비교하되 영구 저장/호환 View를 만들지 않는다(OPT02/OPT06).
- `decisions` 목표는 판단별 변경값이므로 as-of 전개로 시점별 목표를 복원한다. 판단 당시 target은 `decision_targets`에 남기고 일별 holdings에 목표 컬럼을 두지 않는다(OPT03).
- 전략별 반복 지표는 typed 확장 테이블을 쓴다. `indicator_series`는 입력/파라미터/알고리즘/기간/warm-up이 모두 같을 때만 `fingerprint`로 공유하고, `case_indicator_series`로 Case에 연결한다(예: `psar_indicators`는 `series_pk,timestamp`). 실제 필요한 전략에만 확장 테이블을 만들며 모든 전략 지표를 공통 핵심 테이블에 추가하거나 범용 EAV로 강제하지 않는다(OPT07).
- 파생(일별 drawdown, P&L, 상대성과, rolling 수익률)은 결정적 분석 모듈에서 계산한다. Reporting은 결과만 소비한다. 상대성과 전체 시계열 CSV의 영구 중복 저장은 금지한다.
- `stock.db`는 Backtest-Lab에서 **read-only**다. FULL 일반 실행은 필요 기간 및 warm-up을 추출·검증·고정한 snapshot을 Runtime에 전달하고 같은 Run DB에 1회 저장하며, 동일 read transaction에서 일관된 가격 입력을 확보한다. 기간 부족/NULL/비정상 가격/중복/달력 차이는 보고하고 자동 기간 축소·소스 혼합은 하지 않는다. 이번 Baseline 검증은 `20261129-0005` 확정 입력 snapshot을 재사용하므로 stock.db 재추출은 하지 않는다.
- Catalog 등록: Catalog schema version 2. 신규 완료 Run은 `runs.run_pk`와 `cases(run_pk,case_pk)`를 결정적으로 할당하고 모든 cases/assets/artifacts를 한 트랜잭션으로 등록한다. 기존 Run은 상세 시계열을 이관하지 않고 **요약만** 소급 등록하며 불명확한 필드는 NULL/unknown으로 기록한다. 동일 manifest/hash 등록은 no-op, 불일치는 충돌로 보고한다. Catalog의 성과 정의/기간/통화/basis가 다른 Case는 동등 비교로 간주하지 않는다.

## 4. Research Output 적용 범위 및 표준 형식

| 산출물 | LITE | FULL |
| --- | --- | --- |
| manifest.json | 필수 | 필수 |
| verification.json | 필수 | 필수 |
| summary.csv | 필수 | 필수 |
| comparison.csv | 선택 | 필수 |
| annual.csv | 선택 | 필수 |
| regime.csv | 선택 | 이번 연구 필수 |
| underperformance_periods.csv | 기존 weakness 경로 유지 | 이번 연구 필수 |

선택/조건부 산출물은 연구 질문 및 사용자 승인 명세에 따라 생성한다. LITE는 기존 `weakness_events.csv` 경로와 계약을 그대로 유지한다. `underperformance_periods.csv`는 `20261129-0007` 이후 신규 FULL Run에서 `weakness_events.csv`를 대체하며 두 파일을 같은 Run에 동시에 만들지 않는다. 특정 연구에서 승인한 산출물은 해당 Run의 필수 요건이 된다. 선택 항목 미생성은 manifest에 적용 여부와 이유를 남기고 불필요한 빈 파일을 강제하지 않는다. 필수 분석을 실제 수행했으나 0건이면 header-only 및 상태/사유/coverage를 기록한다. 필수 데이터 부족이나 규칙 미정은 incomplete/blocked로 보고하고 성공으로 선언하지 않는다.

**archive 이력:** `20261129-0005`는 `contract_version`/`profile`/`status`가 없는 원본 non-DB CSV archive이며 v1.1 FULL 7종(또는 weakness_events)을 완료한 Run이 아니다(원본 입력/설정 출처로만 사용). Catalog에는 2.1의 사용자 승인 소급 분류로 `LITE`/`legacy_summary`/`unknown`/`schema_version=NULL` 요약만 등록하며, archive 자체와 상세 시계열은 불변이다. `20261129-0006.staging`은 v1.1 FULL **blocked** staging으로 완료·공식 Run이 아니며 그 `weakness_events.csv`는 staging 안에만 보존한다. `20261129-0007`은 v1.2 FULL local completed 비교 기준 Run이다. 세 archive 모두 재작성하지 않고 read-only source/lineage로만 쓴다. `20261201-0002`는 2026-12-01 승인된 공식 FULL common baseline이며, clean DB hash와 execution provenance는 2.4에 기록한다.

아래 필드/형식은 생성되는 표준 산출물의 계약이다. FULL은 공통 schema와 SQL 기반 exporter를 사용한다. LITE는 기존 FFN/CSV 계산값을 프로그램으로 재사용하고, 기존 파일과 컬럼 의미가 동등할 때 manifest의 경로/필드/단위 매핑으로 제공 가능하다. 형식 호환을 위해 기존 renderer를 깨거나 대규모 분석을 추가하지 않는다. 최소 3종을 아직 제공하지 않는 기존 workflow는 전환 대상이며 작동하는 기존 경로를 즉시 중단하지 않는다.

모두 UTF-8, CSV header 및 고정 core 컬럼 순서(명시적 LITE 호환 매핑 제외), ISO 날짜, ratio 단위, 빈 셀=NULL. case_id 등 안정적인 논리 키로 정렬하고 extension 컬럼은 뒤에 추가한다. FULL exporter는 canonical physical table + parameterized SQL을 기본으로 하며 내부 INTEGER 키를 논리 ID로 1회 매핑한다. FFN 등 기존 canonical 계산 및 Python 후처리는 필요 시 사용한다. Reporting 또는 LLM이 수치를 재작성하지 않는다. 동일 입력/분석 규칙에서 계산값이 재현되어야 한다(생성시각 등 운영 metadata는 예외).

### manifest.json

필수 top-level: contract_version, profile (LITE/FULL), schema_version (FULL Run=3, Catalog=2), run_id, strategy_id, revision, mode, status, lineage, execution, inputs, cases, analysis_rules, artifacts, limitations.
- lineage: 원본 입력 snapshot(`20261129-0005` 등) identity/hash, 비교 기준 Run(`20261129-0007`) identity/hash, 재실행 여부(재실행), 코드 Git SHA 및 dirty 상태/소스 hash, 실행 종류, schema revision(2.1). 상세 데이터 이관(migration)이 아님을 명시한다.
- execution: requested/actual 기간, warmup, timezone/calendar, initial NAV, currency, signal/fill timing, 비용, cash yield, 환경·dependency 및 metric basis.
- inputs: source, symbols, coverage, rows, sha256, 정확한 snapshot/복원 locator.
- cases: case count, 전략/비교군 ID 및 파라미터 조회 위치. 큰 catalog는 DB 또는 원본 archive에 두고 JSON에 전부 나열하지 않는다.
- analysis_rules: exporter version(해당 시), 비교군, 선택/조건부 산출물 적용 여부와 이유, `regime_registry_v1`(E01-E10 requested dates 포함), `HWM_RELATIVE`/`ROLLING_RETURN` 버전과 window(21/63/126/252), top-N/rank, comparator/ex-post 여부, append 필드(min/max·buy/sell·duration·related IDs·matched comparator)와 matched_return 인터벌 규칙, `relative_paths` 미생성을 기록한다.
- artifacts: 파일 상대경로, bytes, sha256(manifest 자기 자신 제외), row count/coverage, status, 접근/보관 locator. DB hash는 확정된 닫힌 파일 기준.
- status: completed / failed / blocked(완료 전 임시 상태는 staging). 제한 및 실행 가정 명시. 비밀정보·credential 금지.

### verification.json

필수 top-level: run_id, contract_version, status, checks, limitations. 각 check: check_id, status(pass/fail/not_applicable), expected, actual, evidence. 테스트 범위/통과 건수, 데이터/키/수치 대조, output coverage, 재현성, context limit 검증을 포함한다. FULL은 DB integrity/foreign_key 검증과 OPT01~08 Gate를 추가한다. LITE는 비적용 DB 검증을 수행하지 않는다. 기존 Run의 검증은 출처를 구분하여 보존하고 새로 수행한 검증과 혼동하지 않는다.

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
차이는 left-right; MDD 차이 양수는 개선. 동일 평가 기간과 통화/basis 확인. ex-post exposure match는 설명용 비교군으로 표시하며 실거래 가능성을 주장하지 않는다. matched comparator를 포함하는 비교는 left/right가 정확히 같은 `[start_date, end_date]`(또는 동일 event 인터벌)을 쓰고 `is_ex_post=1`로 명시해야 하며, comparator가 없거나 경계가 불충분하면 값을 만들지 않고 NULL/미표시로 둔다. matched comparator 때문에 event 선택·ranking을 바꾸지 않는다.

### annual.csv

한 행 = case_id/year. core header:
```text
case_id,year,start_date,end_date,return,max_drawdown,sharpe,avg_exposure,n_observations,is_partial
```
연속 실행 경로에서 집계(연초 전략 reset 금지). 첫 관측 직전 NAV/flow-adjusted reference를 사용하며 연도·부분 연도·지표 basis 명시.

### 4.1 window metric definitions (regime and underperformance)

모든 값은 원본 Run의 연속 경로에서 결정적 프로그램이 계산하며 Reporting/LLM은 재계산하지 않는다.

- 연속 경로: 동일 case의 canonical physical table에서 공통 direct reader로 읽은 equity 경로(신규 Run은 모든 case에서 저장된 authoritative `performance_index`를 그대로 사용하고 NAV로 재구성하지 않는다. 0007 legacy 비교 시에만 해당 archive의 flow-adjusted 기준을 따른다)와 같은 asset의 BH benchmark, `input_prices` adjusted Close를 공통 valuation date로 정렬한다. 중간 reset, 연도별 재기준, 합성 가격, forward fill은 금지한다.
- 포함 구간과 clip: 모든 구간은 `[start_date, end_date]` 양끝 포함이다. regime의 요청 구간은 registry의 `[requested_start, requested_end]`이고 실제 구간은 case의 연속 경로와 교집합으로 자른다. `start_date > end_date`이면 해당 case/regime 행을 만들지 않고 coverage에 기록한다. `is_partial=1`은 실제 구간이 요청 구간보다 짧은 경우다.
- anchor: `start_date` 직전의 마지막 유효 valuation date(같은 연속 경로, non-null nav)를 사용한다. prestart reference row가 있으면 이를 우선한다. 직전 값이 없으면 첫 in-window 관측을 anchor로 쓰고 `coverage_status=first_observation_anchor`로 표시한다. 첫 구간 수익률은 anchor→첫 in-window 관측을 포함한다.
- 수익률: `S = PI_strategy(end)/PI_strategy(anchor) - 1`, `B = PI_benchmark(end)/PI_benchmark(anchor) - 1`, `A = adjusted_close(end)/adjusted_close(anchor) - 1`. `excess_return = S - B`(S-BH 산술 초과). `relative_return = (1+S)/(1+B) - 1`(growth ratio). `1+B = 0`이면 NULL로 두고 사유를 기록한다.
- MDD: anchor 값을 첫 peak로 포함하여 `[anchor, end]` 전 관측에 대해 `min(PI_t / max_{anchor..t} PI - 1)`을 계산한다. `max_drawdown`(전략), `benchmark_max_drawdown`, `relative_max_drawdown`(`(1+S_t)/(1+B_t)` 기준)을 별도 기록한다. `mdd_improvement = max_drawdown - benchmark_max_drawdown`이며 양수는 전략 drawdown이 benchmark보다 작다는 뜻이다. 구간 시작 전에 형성된 선행 peak도 anchor를 통해 포함한다.
- 노출: `case_state.actual_exposure`의 authoritative aggregate를 쓴다. `start_exposure`/`end_exposure`는 각 유효 시작/종료 관측값, `avg_exposure`는 in-window 관측의 산술평균이다. 다종목은 합산 노출이며 target이 아니라 actual을 쓴다. 0007 legacy 비교 시에는 그 archive의 canonical holdings 시점별 `actual_weight` 합계를 쓴다.
- 회전율/비용: `turnover = (Σ buy notional + Σ sell notional) / mean_active_NAV`. regime event window는 요청/실제 관측 구간이 양끝 포함이고 직전 eligible valuation anchor를 사용하므로 fill은 `anchor_date < timestamp <= end_date`, 즉 실제 첫 관측일 fill부터 end까지 포함한다(anchor 당일 fill은 제외). `mean_active_NAV`는 event 관측 `[start_date, end_date]` NAV의 산술평균이다. underperformance period는 `(start_date, end_date]` 반환 구간이므로 fill과 `mean_active_NAV` 모두 `start_date < timestamp <= end_date`/`(start_date, end_date]` 관측을 쓴다. 양 side를 모두 포함하고 `notional = abs(quantity * fill_price)`이며 archive `notional`이 있으면 이를 우선한다. 연율화하지 않는다. `cost_total = Σ(fee + slippage)`; `cost_ratio = cost_total / mean_active_NAV`. fill 0건이면 turnover=0, cost_total=0, cost_ratio=0이다.
- date coverage: regime은 `n_observations`(`[start,end]` 정렬 관측 수), `requested_start`/`requested_end`, `is_partial`, `anchor_date`, `coverage_status`(`full`/`clipped_start`/`clipped_end`/`clipped_both`/`first_observation_anchor`)를 기록한다. periods는 `n_observations`, `start_date`/`trough_date`/`end_date`/`recovery_date`, `fill_count`로 coverage를 나타낸다. window 수익률에 CAGR/연율화를 적용하지 않는다.

### regime.csv

한 행 = case_id/regime_id (동일 규칙 버전). header:
```text
case_id,regime_id,rule_id,n_observations,start_date,end_date,asset_return,strategy_return,benchmark_return,relative_return,avg_exposure,requested_start,requested_end,is_partial,anchor_date,coverage_status,excess_return,max_drawdown,benchmark_max_drawdown,relative_max_drawdown,start_exposure,end_exposure,fill_count,turnover,cost_total,cost_ratio,min_exposure,max_exposure,buy_count,sell_count
```
`rule_id`는 `regime_registry_v1`이고 `regime_id`는 E01-E10 중 하나다. 수익률/MDD/turnover/cost 정의는 4.1을 따른다. regime의 fill/turnover는 `(anchor_date, end_date]`이므로 실제 첫 관측일 fill을 포함하고, 평균 NAV는 event 관측 구간 전체를 쓴다. registry는 고정 chronological 관측 구간이며 시장 국면 분류기나 인과 주장이 아니다. 초기 warmup 미분류는 별도 표시한다. 126거래일 ±10% 분류는 후보일 뿐 승인된 공통 rule이 아니다.

#### regime_registry_v1 (E01-E10)

모든 구간은 양끝 포함(inclusive)이고 요청 구간이다. 실제 행은 4.1의 clip을 적용한다. E01-E10은 서로 겹칠 수 있으며, 겹침은 의도된 descriptive 중첩이다.

| regime_id | requested_start | requested_end | label / description |
| --- | --- | --- | --- |
| E01 | 2007-01-01 | 2009-12-31 | Global Financial Crisis |
| E02 | 2010-01-01 | 2012-12-31 | European debt crisis |
| E03 | 2011-01-01 | 2015-12-31 | Metals complex |
| E04 | 2013-01-01 | 2013-12-31 | Taper, full calendar year |
| E05 | 2014-01-01 | 2016-12-31 | Oil decline |
| E06 | 2018-01-01 | 2018-12-31 | Trade conflict |
| E07 | 2020-02-20 | 2020-03-23 | COVID selloff |
| E08 | 2020-03-24 | 2020-08-18 | COVID rebound |
| E09 | 2022-01-01 | 2022-12-31 | Inflation |
| E10 | 2023-01-01 | 2026-11-20 | AI observation (data end) |

E04는 2013 전체 연도, E05는 2014-2016 전체 연도, E06은 2018 전체 연도, E09는 2022 전체 연도다. E03은 E02/E04/E05와 겹치고, E05도 E03과 겹친다. E07/E08은 인접하지만 겹치지 않으며 E10은 다른 구간과 겹치지 않는다. 이 registry는 사후 서술용이며 인과 추정, 예측, 거래 신호로 사용하지 않는다.

### underperformance_periods.csv

한 행 = stable `period_id`/case/method/rank. header:
```text
case_id,benchmark_case_id,method,rank,window_sessions,period_id,start_date,trough_date,end_date,recovery_date,is_open,relative_return,strategy_return,benchmark_return,asset_return,excess_return,max_drawdown,benchmark_max_drawdown,relative_max_drawdown,mdd_improvement,start_exposure,avg_exposure,end_exposure,n_observations,fill_count,turnover,cost_total,cost_ratio,is_ex_post_match,min_exposure,max_exposure,buy_count,sell_count,episode_duration,peak_to_trough_duration,related_period_ids,matched_comparator_case_id,matched_return,matched_excess
```
`benchmark_case_id`는 같은 asset의 BH case다. `method`는 `HWM_RELATIVE`(A) 또는 `ROLLING_RETURN`(B)이고 `rank`는 1-3이다. BH case 자신은 A/B에서 제외한다(자기 자신과의 상대 성과는 정의하지 않음). regime.csv는 BH를 포함한 전체 72 case를 대상으로 한다. window 수익률에 CAGR을 표시하거나 연율화하지 않는다.

#### append 필드 (regime 및 underperformance 공통/전용)

아래 필드는 기존 header 뒤에 append되며 기존 A/B episode 선택, `period_id`, rank, 행 순서와 기존 계산값을 바꾸지 않는다. 신규 Run의 event/ranking은 `20261129-0007`과 동일해야 한다.

- `min_exposure`/`max_exposure`: `avg_exposure`와 동일한 관측 집합의 actual 노출에 대한 최소/최대다. regime은 `[start_date, end_date]`, A는 peak→`end_date`(open이면 마지막 관측), B는 `(start_date, end_date]`다. 다종목은 합산 actual 노출이며 target은 쓰지 않는다. 관측이 없으면 NULL.
- `buy_count`/`sell_count`: `turnover`/`fill_count`와 동일한 fill window의 실제 `fills`를 side별로 센 값이다. BUY/SELL 실제 체결만 세고, decision/target/no-fill 판단은 세지 않는다. fill 0건이면 0이다.
- `episode_duration` (A 전용): peak `start_date`부터 `end_date`(회복일, open이면 마지막 관측)까지 양끝 포함 valuation-observation 수다. A의 `n_observations`와 같다. B는 NULL.
- `peak_to_trough_duration` (A 전용): peak `start_date`부터 `trough_date`까지 양끝 포함 valuation-observation 수다. B는 NULL.
- A의 `strategy_return`/`benchmark_return`/`asset_return`/`excess_return`/MDD는 peak→trough 지표이고, `episode_duration`/노출/회전율/비용은 peak→회복(end_date) 구간 지표다. 손실 크기와 회복까지의 기간을 혼동하지 않도록 두 축을 분리해 기록한다.
- `related_period_ids` (B 전용): 같은 case의 다른 `window_sessions`에서 선택된 B period 중, 이 행의 `(start_date, end_date]` 관측 구간과 하나 이상의 관측 날짜를 공유하는 `period_id`를 결정적으로 정렬해 `;`로 join한 값이다. 같은 window 내 비중복은 선택 단계에서 이미 보장되므로 cross-window 관계만 담는다. 최대 3개 다른 window × 3 rank로 bounded이며, 없으면 빈 셀, A는 NULL이다.
- `matched_comparator_case_id` (nullable): 동일 asset의 정확한 FIXMATCH sibling만 가리킨다(`{asset}__FIXMATCH_{SUFFIX}` ↔ `{asset}__{SUFFIX}`). `cases`의 benchmark나 calibration 결과를 재사용하지 않는다. sibling이 없으면 NULL이고 `is_ex_post_match=0`; sibling이 있으면 `is_ex_post_match=1`이다.
- `matched_return`: 위 sibling의 return을 이 행의 `strategy_return`과 정확히 같은 인터벌(A는 peak→trough, B는 start→end)에서 같은 날짜 join으로 계산한 값이다. `matched_excess = strategy_return - matched_return`이다. sibling이 없거나 경계 관측이 없으면 둘 다 NULL이며 A/B ranking·event 선택에는 영향을 주지 않는다.
- `is_ex_post_match`는 위 matched comparator 존재 여부만 뜻하며, 실거래 가능성·예측·인과 주장이 아니다.

#### Method A: HWM_RELATIVE

상대 성과 `r_t = (1+S_t)/(1+B_t)`(flow-adjusted 연속 경로, 공통 날짜 정렬)의 high-water mark(HWM)로 episode를 정의한다.

- episode 시작: `r_t < P`(직전 HWM `P`)가 처음 발생한 하락의 직전 `start_date`는 마지막 flat peak, 즉 `r = P`인 마지막 날짜다. peak가 여러 날 flat이면 마지막 날을 쓴다.
- trough: episode 내 최소 `r`의 가장 이른 날짜(`trough_date`)다. 동일 최소값이 반복되면 첫 관측을 쓴다.
- 수치 동등성: plateau/tie/recovery 비교는 `rel_tol=1e-12, abs_tol=1e-12`를 적용한다. `|a-b| <= max(1e-12, 1e-12*max(|a|,|b|))`이면 같은 값으로 본다. tolerance 안에서 peak와 같은 값은 마지막 flat peak를 그 날짜로 갱신하고, trough 동률은 가장 이른 날짜를 유지하며, recovery는 `r_t >= P - tol`을 처음 만족하는 날짜로 판정한다.
- recovery: `r_t >= P`(tolerance 적용)를 처음 만족하는 날짜(`recovery_date`)다. 회복 시 `end_date = recovery_date`, `is_open=0`; 데이터 끝까지 회복하지 못하면 `end_date=NULL`, `recovery_date=NULL`, `is_open=1`로 두고 마지막 관측까지를 열린 episode로 기록한다.
- 회복 후에는 그 날짜를 새 peak로 삼아 다음 episode를 찾는다. 하락이 없는 구간은 episode가 아니다.
- `relative_return = r_trough/P - 1`(음수), `strategy_return`/`benchmark_return`/`asset_return`은 peak→trough, `excess_return`은 같은 구간의 S-BH 차이다. `max_drawdown`/`benchmark_max_drawdown`/`relative_max_drawdown`은 peak를 anchor로 포함해 trough까지 계산한다. `avg_exposure`/`turnover`/`cost_total`/`n_observations`/`fill_count`는 peak부터 `end_date`(open이면 마지막 관측)까지의 episode 구간에서 계산한다.
- `window_sessions=NULL`. `rank`는 `relative_return`이 가장 음수인 순서로 1-3위만 저장한다. tie는 `trough_date`가 이른 순, episode 기간이 긴 순, `period_id` 사전순으로 결정한다. episode가 3개 미만이면 존재하는 만큼만 rank를 부여한다. `period_id`는 `{case_id}::HWM_RELATIVE::{rank}` 형식의 결정적 ID다.

#### Method B: ROLLING_RETURN

고정 거래일 구간 21, 63, 126, 252 sessions 각각에 대해 `(start_date, end_date]` 반환 구간을 평가한다. `start_date`는 baseline anchor이고 end는 `start_date`로부터 정확히 w개 관측 뒤다. 반환은 `(start,end]`이므로 start 당일 수익률은 제외되고 end 당일은 포함된다.

- 각 (case, w)에서 모든 유효 anchor의 후보를 만들고 `relative_return = (1+S)/(1+B) - 1 < 0`인 후보만 남긴다. S/B/A는 start→end, MDD는 start를 anchor로 포함해 end까지 계산한다.
- greedy top3: `relative_return`이 가장 음수인 후보부터 선택한다. tie는 `end_date`가 이른 순, `start_date`가 이른 순, `period_id` 사전순으로 결정한다.
- non-overlap: 이미 선택한 구간과 관측 날짜를 공유하지 않을 때만 선택한다. `(start,end]`가 반열린 구간이므로 `start_new == end_accepted`인 shared anchor 경계는 허용하고, 내부가 겹치면(`start_new < end_accepted AND start_accepted < end_new`) 거부한다.
- `end_date`는 구간 종료일, `trough_date`는 구간 내 상대 성과 최소의 첫 날짜, `recovery_date=NULL`, `is_open=0`이다. `window_sessions=w`.
- `rank`는 (case,w)별 1-3위다. 서로 다른 w의 선택 구간은 독립적이며 겹쳐도 각각 보존한다(cross-window overlap 유지). `period_id`는 `{case_id}::ROLLING_RETURN::{w}::{rank}` 형식의 결정적 ID다.

`is_ex_post_match=1`은 위 matched comparator sibling이 존재함을 뜻하며, benchmark가 matched comparator라는 뜻이 아니다. matched comparator는 설명용 ex-post 비교이며 실거래 가능성이나 예측을 주장하지 않는다. A/B 탐지는 사후 진단이며 거래 신호가 아니다.

### relative_paths.csv (0007 legacy only)

`20261129-0007` archive에 이미 존재하는 `relative_paths.csv`만 legacy로 보존하며, 그 legacy 페이지는 파일을 그대로 읽는다. 신규 Run은 이 파일을 생성하지 않는다. 신규 게시는 host-side에서 승인된 asset/case만 읽어 동일한 파생 곡선을 선택 case당 한 번 계산해 renderer에 넘기고 Run에 저장하지 않는다.

legacy 형식(0007):
```text
case_id,benchmark_case_id,timestamp,strategy_drawdown,benchmark_drawdown,relative_performance,relative_drawdown
```
`strategy_drawdown`/`benchmark_drawdown`은 flow-adjusted index의 누적 peak 대비 낙폭(≤0), `relative_performance`는 공통 경로 시작을 1.0으로 둔 `(1+S_t)/(1+B_t)`, `relative_drawdown`은 그 누적 peak 대비 낙폭(≤0)이다. benchmark는 같은 asset BH이며 case별로 한 번만 기록한다. 신규 host-side 파생도 같은 정의를 쓰되 event/window별 복제 없이 선택 case별 1회이며, `CONTRA*`/`FIXMATCH_CONTRA2`는 파생·게시하지 않는다.

#### Legacy weakness_events.csv (v1.1 이하 archive 전용)

`20261129-0005`는 원본 CSV archive로 `weakness_events.csv`를 만들지 않았고, `20261129-0006.staging`은 blocked staging 안에만 `weakness_events.csv`를 보존한다. 신규 Run은 이 파일을 생성하지 않는다. 신규 Reporting은 legacy weakness 파일을 읽지 않는다. legacy core header:
```text
event_id,case_id,benchmark_case_id,event_type,rule_id,start_date,trough_date,end_date,is_open,asset_return,strategy_return,benchmark_return,relative_return,start_exposure,end_exposure
```
legacy taxonomy(DRAWDOWN, RELATIVE_DRAWDOWN, HIGH_EXPOSURE_CRASH, MISSED_REBOUND, CASH_LOCK, WHIPSAW)와 기존 계산값은 재작성하지 않는다. 과거 archive의 원본/계산/공식 지표는 immutable이다.

### 4.2 Analysis reader / exporter API

- 분석 모듈은 신규 Run의 canonical physical table을 parameterized SQL로 읽는다. INTEGER `case_pk`/`asset_pk`는 최초 1회 논리 ID로 매핑하고 CSV/리포트에는 기존 문자열 ID를 쓴다. 선택 case의 정렬 배열을 한 번만 읽고 vectorize하며, 선택된 top3 episode의 상세만 계산·저장한다. 입력 DB를 쓰거나 schema를 변경하지 않으며 read-only 연결(`mode=ro`)과 SELECT만 사용한다.
- `asset_holdings`는 sparse이므로 기간 내 실제 보유 행만 반환한다. 0007 dense 결과와 비교할 때만 거래자산 기준 0행을 프로그램 내부에서 복원하며 DB/View에 영구 저장하지 않는다. 유효 평가가격은 `valuation_price_override`가 있으면 그 값, 없으면 `input_prices.close`로 해석한다.
- 시점별 목표 비중이 필요한 분석은 `decision_targets`를 기간 시작 직전 목표까지 포함해 1회 읽고 as-of 전개하며, 매일 상관 서브쿼리를 반복하지 않는다. 일별 holdings에서 target을 조회하지 않는다.
- 신규 v3 Run에는 view fallback이나 holdings/fills 재구성 경로를 두지 않는다. 기존 0007 archive는 그 archive의 기존 물리 구조/파일을 변경하지 않고 legacy 페이지와 0007 비교 목적의 read-only로만 다루며, 신규 View를 만들지 않는다.
- `research/`에 `regime.csv`, `underperformance_periods.csv`를 결정적 순서로 생성한다. 임시 파일에 쓴 뒤 원자적으로 rename하고, 실패 시 부분 산출물을 승격하지 않는다. 신규 Run은 `relative_paths.csv`를 생성하지 않는다.
- export 결과 dict는 raw 행을 담지 않고 artifact metadata만 담는다: exporter version, rule_ids, artifacts(파일별 path/bytes/sha256/rows/status/reason/coverage), timing, limitations. fill/노출이 없는 case, 0 episode, partial window를 오류로 숨기지 않고 status/reason/coverage에 기록한다.
- 오류/stdout은 5절 한도 내로 제한하고 raw DB 내용을 출력하지 않는다.
- LITE의 AI 분석용 CSV→SQLite 변환은 이관이 아니라 분석 전처리다. 임시 분석 DB는 영구 보존을 강제하지 않는다.

## 5. AI 컨텍스트 및 SQL 접근 계약 (MUST)

GPT, Codex, OMP 및 모든 subagent에 동일하게 적용한다.

- Raw 컨텍스트 한도: 대용량 원본 CSV/JSON/DB/로그 전체를 read/cat/Get-Content, dump, DataFrame print, tool result, 첨부 또는 프롬프트로 직접 읽거나 전달하지 않는다. raw 파일을 다루는 것은 deterministic 프로그램의 책임이다. 사람이 확인할 때도 기본 샘플은 5행 이하이고 header/schema/key/row count/sha256만 프로그램으로 반환한다. base64·압축 텍스트·분할 읽기 반복으로 우회하지 않는다.
- **raw 데이터의 AI 분석은 SQLite/SQL만 사용한다.** FULL은 Run SQLite, LITE는 raw CSV를 결정적 프로그램으로 분석용 SQLite로 변환한 뒤 동일 query 제한을 적용한다. 기존 CSV query 유틸리티가 raw 분석을 제공하면 SQLite 인터페이스로 변경한다. 작은 manifest/명세/요약 CSV는 제한 내 사용 가능하다.
- Research 컨텍스트 한도: `summary.csv`/`comparison.csv`/`regime.csv`/`underperformance_periods.csv` 및 0007 legacy `relative_paths.csv` 등 Research Output도 raw와 동일하게 전체를 dump하지 않는다. 신규 작업은 manifest의 필요한 키와 verification 요약, 관련 case만 조회하고 샘플은 기본 5행이다.
- 기본 최대 100행 AND 10,000 UTF-8 bytes(header 및 응답 metadata 포함), 기본 30초 query timeout. LIMIT만으로 충분하지 않다. 반환 행/바이트 제한, 명시적 truncation/total-or-unknown 표시를 적용하고 wide result/long text도 byte cap을 적용한다. stdout/stderr 및 오류 진단도 제한하며 전체 원본 출력을 금지한다.
- 더 큰 결과가 필요하면 프로그램에서 파일로 export하고 AI에는 경로/행 수/bytes/hash/요약만 반환한다. 이후 필요한 구간을 별도 질의한다. 컨텍스트 cap은 자동 페이지 전체 순회로 우회하지 않는다.
- 확정 DB 조회는 read-only. SQLite CLI -readonly, Python sqlite3 read-only URI, 제한된 공통 wrapper를 사용하며 DB path를 허용된 Run root로 제한하고 SELECT/읽기 전용 조회만 허용한다. ATTACH, extension loading, 쓰기, 위험 pragma는 허용하지 않는다. query timeout/cap은 편의 기능과 별개의 필수 경계다. 임의 원격 DB 공개나 새 서비스 설치는 별도 승인.
- 프로그램 내부의 streaming/chunk 처리·집계·전체 DB 읽기는 허용한다. export/변환 프로세스의 memory/IO 비용과 AI context 소비를 혼동하지 않는다.

## 6. 신규 FULL 실행, 직접 기록 및 0007 비교 검증

1. **실행 방식:** `20261129-0005`의 확정 입력 snapshot(72 case/8자산, 동일 기간·수수료·슬리피지·초기 자금·calibration·전략 파라미터·FFN 정의)을 Runtime에 전달하고 기존 concept 전략 소스(`src/backtest_lab/strategies/gold_trend_research/concept_run.py` 및 관련 실행 경로)를 실제로 재실행한다. 기존 DB/결과 CSV에서 데이터를 복사해 신규 DB를 채우지 않는다. 데이터 재다운로드와 전략 로직 변경도 하지 않는다. 실행 entrypoint는 기존 실험 명령/manifest에서 확인한다.
2. **직접 기록:** Runtime은 `observer(timestamp, prices, portfolio_snapshot, step_fills, external_flow, performance_index, is_prestart)` 콜백을 선택적으로 받아 prestart 1회와 각 post-fill/post-flow valuation 후 1회 호출한다. 기존 Runtime 출력과 투자/체결/현금흐름/FFN 계산은 변경하지 않는다. `RunWriter(db_path)`는 `initialize(metadata, assets, input_prices, cases, case_assets, benchmarks, source_files)`, `observer(case_id, strategy)`(전략 판단과 함께 state/holdings/fills/decision targets를 직접 insert하는 콜백 반환), `finish_case(case_id, result, metrics)`, `finish`/`close`로 Run DB를 직접 기록한다. writer는 논리 `case_id`/`asset_id`를 내부 `case_pk`/`asset_pk`로 매핑하고 sparse holdings·override·as-of targets 계약을 검증한다. raw 결과 CSV 생성 후 DB import하는 방식은 금지한다. View를 만들지 않으며 writer가 3절의 타입/회계/역할 제약을 검증한다.
3. **Run ID:** 새 Run directory는 자동 배정된 `YYYYMMDD-NNNN`을 사용하며 특정 serial을 하드코딩하지 않는다. `20261129-0005`, `20261129-0006.staging`, `20261129-0007`은 수정·재실행하지 않고 read-only 입력/비교 기준으로만 쓴다.
4. **확정:** SQLite 파일은 staging에서 생성하고 FK/integrity/수치/산출물 검증 후 close/hash하고 기존 archive와 충돌하지 않는 새 디렉터리로 확정한다. 완료 후 immutable이며 실패/blocked는 공식 latest로 승격하지 않는다.
5. **0007 비교 기준:** 72 Case/8자산, 360,288 position/holdings, 360,360 equity rows(초기 기준점 포함), 40,032 input prices, 15,304 decisions, 14,314 fills. 새 grain/초기 기준점 등으로 행 수가 다르면 의미상 대응을 보고한다. sparse holdings의 0행 복원, `valuation_price_override` 및 decision as-of 복원을 포함하여 모든 날짜/Case/입력·성과지수/NAV/현금/실제·목표 비중/수량/판단·체결·비용/성과 metric의 의미·값을 프로그램으로 비교한다. 순서·ID·timestamp·판단과 체결 유형은 정확 일치, 부동소수점은 기존 승인 허용오차를 우선하고 없으면 abs 1e-9 + rel 1e-9를 초안 기준으로 적용한다(불일치 보고, 사후 허용오차 완화 금지). 원본에 없던 필드는 회계 불변식으로 검증한다. 성과 변경은 설계 변경 성공으로 간주하지 않는다.
6. **DB 검증:** `integrity_check=ok`, `foreign_key_check=0`, view=0, `PRAGMA user_version=3`(Catalog=2), 정확히 한 prestart/Case, NAV=cash+sum(market_value), holdings/aggregate exposure 일치, target/actual 구분, 실제 flow-adjusted performance 일치. `table_info`/`foreign_key_list`/`typeof`로 INTEGER PK/FK, sparse `quantity<>0`, `target_weight` 물리 컬럼 부재, override 예외만 저장, 중복 인덱스 부재를 확인한다. FK 외의 자산 역할·회계 제약은 writer/verification에서 검증한다. PSAR QQQ signal/QLD·PSQ trade, 독립 5년 Case와 warm-up 및 가상 멀티 에셋 테스트를 포함한다.
7. **OPT01~08 Gate:** OPT01 integer PK/FK, OPT02 override-only, OPT03 no holdings.target_weight + as-of targets, OPT04 중복 인덱스 제거, OPT05 정형/JSON 중복 금지, OPT06 holdings 0행 0건 및 전체 snapshot 완료, OPT07 지표 fingerprint 공유/미사용 확장 테이블 미생성, OPT08 workload 근거 인덱스. 각 항목 PASS/FAIL과 증거를 verification에 기록한다.
8. **stale-path 감사:** 신규 실행 경로 전체(DDL, writer, reader, CLI, exporter, reporting, 테스트, 문서, 캐시/staging)에서 구 초안의 TEXT PK/FK, dense holdings, `valuation_price`/`target_weight` 물리 컬럼, 중복 인덱스, 구 SQL/호환 View/중복 테이블 잔재를 검색·대조한다. 불필요한 구 코드는 제거하되 0005/0007/LITE와 명시적 legacy read-only 호환 경로는 보존하고, 허용 잔재의 경로/이유/비호출 근거를 보고한다. 파괴적 reset/delete는 금지한다.
9. **조회 성능/용량:** 동일 부하/환경에서 0007 대비 전체 Case performance 조회, 단일 Case 반복 조회, holdings/decision/fills 조회를 EXPLAIN 및 반복 측정한다. cold/warm 조건·반복 횟수·통계·DB 용량을 보고하고 서로 다른 부하를 섞지 않는다. 0007 실측 62,009,344 bytes, position_weights+index 51,200,000 bytes를 참고하고 테이블/index별 bytes/payload/unused, 0행/override 수, 중복 가격 여부를 보고한다. 퇴행/과도한 용량 증가는 원인을 보고하며 사용자/GPT 검토 없이 승격하지 않는다.
10. **7종 산출물:** manifest, verification, summary, comparison, annual, regime, underperformance_periods. 기존 승인 사건 10개, relative drawdown 최악 3개, rolling relative return 21/63/126/252일별 최악 3개 규칙을 유지한다. 미완료 최소·최대 비중, 매수/매도 횟수, matched exposure 구간 성과, 관련 구간 ID 및 이력 오류를 기존 승인 범위 안에서 보완하며 산식 변경은 별도 합의한다. Dashboard 기능을 보존하고 중복 데이터를 줄인다. 기존 LITE Actions 경로 회귀를 확인한다.
11. **등록/보고:** 실행/검증 후 Catalog(schema 2)에 신규 Run과 과거 요약을 등록하고, 결과·조회 시간·정합성 증거·실패/제약을 요약 보고한다. **GPT 검토 및 사용자 승격 승인 전에는 신규 Baseline의 공식 확정/게시를 금지한다. `20261201-0002`는 2026-12-01 사용자 승인으로 공식 baseline이며, 이 Gate는 다른 신규 Baseline에 계속 적용한다.**

## 7. 버전 관리

이 계약은 사용자 승인된 Baseline v2 revision 2.1 설계의 정합 문서다. 신규 FULL Run은 view 0개의 물리 schema version 3(INTEGER PK/FK, sparse holdings, override-only, no holdings target_weight, as-of decisions)과 Catalog schema version 2를 사용하며, 실제 전략 재실행과 Runtime 직접 기록, 7종 산출물, append 분석 필드를 정의한다. `relative_paths.csv`는 0007 legacy 전용이다. 이 문서는 기존 archive를 재작성·이관하지 않으며, v1 archive의 원본/계산/공식 지표/물리 구조는 immutable이다. 필수 이름/키/의미·단위 변경은 호환성 영향과 이행 계획을 명시하고 사용자 합의 후 버전을 변경한다. nullable extension은 versioned manifest에 기술한다. Run별 profile, contract version, schema version(Catalog/Run), exporter/rule version과 source hashes를 고정한다. 설계 승인은 DB 구현, 기존 Run 재작성, Actions 배포 또는 Pages 게시 완료를 의미하지 않으며 그 이전에 구현·검증(OPT01~08 및 stale-path 감사 포함)과 GPT/사용자 승격 승인이 필요하다.
