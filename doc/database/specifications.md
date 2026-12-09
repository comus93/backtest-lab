# Backtest-Lab DB 정의서 (Baseline v2, revision 2.1)

작성: 2026-11-30. 개정 2.1: 사용자 승인 OPT01~08 및 기존 구현 잔재 검증. 상태: 2026-12-01 `20261201-0002` 공식 FULL common baseline 승인·구현·비UI 검증·Catalog 등록·게시 완료(12절). 본 문서는 신규 FULL DB의 물리 모델 및 구현 계약이다. 기존 Run은 변경하지 않는다. Run Output Contract 및 AGENTS.md의 역사적 v1/이전 v2 내용과 충돌하면 현재 DB 구현에는 본 문서를 우선 적용한다.

## 관리 규약 참조 (2026-12-01)

Strategy ID, Revision, Run ID의 분리 컬럼과 기존 물리 제약을 유지한다. [Run Output Contract](../run-output-contract.md) 2.5에서 Revision 증가 기준과 Run/Dashboard 1:1 관리 규칙을 정의한다. 부모 계보는 필수 관리하지 않으며 기존 nullable parent_run_pk는 호환성을 위해 보존한다. 별도 Dashboard 테이블/ID를 도입하지 않는다. 기존 Run ID allocator와 DB DDL은 변경하지 않는다.

## 1. 범위 및 역할

- GPT + 사용자: DB/투자 전략 설계, 실험 조건·검증 기준 정의, 결과 검토. OMP: 승인된 명세대로 소스 수정, 실행, DB 적재, 테스트 및 결과 보고. 설계 변경은 사용자/GPT에게 회부.
- 기존 상세 Run 데이터를 신규 DB로 이관하지 않는다. 전략 소스 및 조회 코드를 수정하여 신규 Run을 실제 실행한다. 기존 요약만 Catalog에 소급 등록한다. LITE의 분석용 CSV→SQLite 변환은 이관과 별개다.
- FULL: MCSVR Python/uv 실행, Run별 research.sqlite 및 연구 CSV. LITE: 기존 GitHub Actions/Yahoo 등 입력/CSV 보존. 사용자가 프로파일 선택. LITE를 폐기하거나 원본 저장 방식 변경하지 않는다.
- 독립 연구 플랫폼/외부 DB 서버/일반 금융 회계/별도 가격 수집 시스템/ORM 도입은 범위 밖.

## 2. 물리 구성 및 원본 책임

| DB | 위치 | 책임 |
|---|---|---|
| Catalog | backtest-lab/data/catalog.sqlite | 전체 연구 이력·Case 성과·산출물 조회용 등록본 |
| Market | MCSVR D:\WORKSPACE\DB\stock.db | 공통 국장·미장 가격의 최신 원본, stock-loader 관리 |
| Run | runs/<strategy_id>/<revision>/<run_id>/research.sqlite | 실행 당시 입력·판단·체결·회계·성과의 불변 원본 |

Catalog와 Run 파일은 로컬 보존, Git에는 승인된 요약/게시용 산출물·코드·명세만 반영. Catalog는 확정 Run 또는 검증된 LITE 요약에서 복제 가능한 인덱스이며 독립 성과 계산 금지. stock.db는 Backtest-Lab에서 read-only. 물리 DB 간 FK는 지원되지 않으므로 등록 시 ID·해시·경로를 검증한다. DB를 별도 서비스로 공개하지 않는다.

### 2.1. 마스터 가격 DB와 연구용 증분 가격 데이터 (2026-12-09 합의)

이 절은 LITE/FULL 공통 가격 입력 관리 원칙이다. Catalog/Run DB의 기존 물리 모델 및 실행 계약은 변경하지 않는다.

- `stock.db`는 stock-loader가 관리하는 연속적인 일봉 OHLCV 마스터 RDB이며 backtest-lab에서는 읽기 전용이다. 마스터의 관리 대상 종목·기간 내 정상 거래일 가격 누락은 연구용 증분 수집 대상이 아니라 마스터 데이터 관리 이슈로 취급한다.
- 동적 자산 및 특정 기간을 대상으로 필요 시 수집하는 연구용 가격 데이터는 마스터와 분리된 연구별 Parquet 데이터셋으로 관리한다. 연구 범위 확대에 따른 종목·기간 단위 증분 수집을 지원하며, 기간 불연속은 정상적인 연구 범위의 특성이다.
- 증분 메타데이터(종목, 요청/확보 기간 등)는 해당 연구 내 수집 범위와 재수집 필요 여부를 관리하기 위한 것이다. 마스터 DB에 연구용 부분 시계열을 적재하거나 마스터의 갱신 정책을 변경하지 않는다.
- 마스터와 연구용 데이터셋 간 가격 중복은 허용한다. 연구용 Parquet의 전략 간 재활용이나 별도 공통 Parquet 가격 마스터 운영은 필수 설계 요건이 아니다. 데이터셋의 생명주기는 연구 범위에 따른다.
- DuckDB는 연구용 Parquet의 조회·결합·분석에 활용한다. 저장소 분리의 목적은 처리 효율뿐 아니라 마스터와 연구용 증분 데이터의 관리 정책 및 생명주기 분리다.

## 3. Grain 및 데이터 의미

Run = 한 연구 실행; Case = 독립 초기 자금·기간·전략/파라미터·회계·성과를 갖는 포트폴리오. 하나의 Run에 여러 Case, 하나의 Case에 여러 자산. 자산별 독립 투자 실험은 별도 Case, 함께 자금을 운용하면 하나의 Case. Cash는 자산으로 만들지 않고 case_state.cash에 보존한다. QQQ 신호→QLD/PSQ 거래, 동일 자산의 signal+trade 역할, SPY+GLD 동시 보유, 각 5년 독립 초기화, warm-up, 복수 Benchmark를 지원한다.

Run ID는 기존 YYYYMMDD-NNNN 규칙 유지. Catalog run_key = strategy_id/revision/run_id. Case ID는 Run 내부 안정 식별자; 전체 식별자는 (run_key,case_id). asset_key는 시장+종목의 안정 식별자, asset_id는 Run 내부 정확한 입력 시리즈 식별자(가격 출처/기준이 다르면 별도 ID). role: signal/trade/reference. 논리 ID는 기존 문자열을 유지하되 신규 물리 참조는 INTEGER run_pk/case_pk/asset_pk 사용. Run 내부 case_pk/asset_pk는 Run 로컬 키; Catalog는 (run_pk,case_pk)로 구별하고 기존 요약에도 결정적으로 할당. Reader는 논리 ID를 최초 1회 매핑하고 CSV/리포트의 기존 문자열 ID 유지. 단일 INTEGER PK는 rowid alias, 복합 PK는 WITHOUT ROWID. 날짜는 ISO TEXT 유지. 미검증 이전 초안과 구별하기 위해 Catalog user_version=2, Run user_version=3으로 구분한다. 기존 archive는 변경하지 않는다. 벤치마크 자체는 독립 Case이며 case_benchmarks로 연결한다. Catalog case_assets는 요약 등록 관계이며 Run DB의 asset_id에 직접 FK를 걸지 않는다.

날짜/시각은 정규 ISO 8601 TEXT(일봉 YYYY-MM-DD, 시간봉 등 시각 사용 시 일관된 timezone/basis 선언), 비율 0.1=10%, 금액/수량/가격 REAL 원래 정밀도 보존, 숫자 없는 경우 NULL, JSON TEXT. MDD는 음수 또는 0. SQLite FK ON을 연결마다 설정. writer는 타입/유한값/JSON/필수성/중복·시점·자산 역할 및 회계 규칙을 검증한다. DDL의 nullable은 레거시/비적용 metric 또는 실제 미제공 값을 위한 것이며 신규 실행의 필수 정보 누락을 허용하지 않는다. 모든 신규 Run에는 View를 만들지 않는다.

## 4. Catalog DDL (schema version 2)

```sql
PRAGMA foreign_keys=ON;
PRAGMA user_version=2;
CREATE TABLE strategies(
 strategy_id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT
) WITHOUT ROWID;
CREATE TABLE strategy_revisions(
 strategy_id TEXT NOT NULL, revision TEXT NOT NULL, spec_path TEXT, purpose TEXT,
 PRIMARY KEY(strategy_id,revision),
 FOREIGN KEY(strategy_id) REFERENCES strategies(strategy_id)
) WITHOUT ROWID;
CREATE TABLE runs(
 run_pk INTEGER PRIMARY KEY, run_key TEXT NOT NULL UNIQUE, strategy_id TEXT NOT NULL, revision TEXT NOT NULL,
 run_id TEXT NOT NULL, profile TEXT NOT NULL CHECK(profile IN ('LITE','FULL')),
 status TEXT NOT NULL CHECK(status IN ('staging','completed','failed','blocked','unknown')),
 purpose TEXT, execution_kind TEXT NOT NULL, parent_run_pk INTEGER,
 started_at TEXT, finished_at TEXT, start_date TEXT, end_date TEXT,
 git_sha TEXT, input_hash TEXT, schema_version INTEGER, archive_path TEXT,
 manifest_hash TEXT, settings_json TEXT, registration_kind TEXT NOT NULL
 CHECK(registration_kind IN ('native','legacy_summary','lite_summary')),
 UNIQUE(strategy_id,revision,run_id),
 FOREIGN KEY(strategy_id,revision) REFERENCES strategy_revisions(strategy_id,revision),
 FOREIGN KEY(parent_run_pk) REFERENCES runs(run_pk)
);
CREATE TABLE cases(
 run_pk INTEGER NOT NULL, case_pk INTEGER NOT NULL, case_id TEXT NOT NULL, label TEXT NOT NULL, kind TEXT,
 parameters_json TEXT, start_date TEXT, end_date TEXT, currency TEXT,
 metric_basis TEXT, initial_cash REAL, total_return REAL, cagr REAL,
 max_drawdown REAL, sharpe REAL, volatility REAL, calmar REAL,
 avg_exposure REAL, turnover REAL, cost_total REAL, metrics_json TEXT,
 PRIMARY KEY(run_pk,case_pk), UNIQUE(run_pk,case_id), FOREIGN KEY(run_pk) REFERENCES runs(run_pk)
) WITHOUT ROWID;
CREATE TABLE case_assets(
 run_pk INTEGER NOT NULL, case_pk INTEGER NOT NULL, asset_key TEXT NOT NULL,
 symbol TEXT NOT NULL, market TEXT, role TEXT NOT NULL
 CHECK(role IN ('signal','trade','reference')),
 PRIMARY KEY(run_pk,case_pk,asset_key,role),
 FOREIGN KEY(run_pk,case_pk) REFERENCES cases(run_pk,case_pk)
) WITHOUT ROWID;
CREATE TABLE artifacts(
 run_pk INTEGER NOT NULL, artifact_path TEXT NOT NULL, kind TEXT NOT NULL,
 bytes INTEGER CHECK(bytes>=0), sha256 TEXT,
 PRIMARY KEY(run_pk,artifact_path), FOREIGN KEY(run_pk) REFERENCES runs(run_pk)
) WITHOUT ROWID;
CREATE INDEX case_assets_lookup ON case_assets(symbol,role);
```

runs.settings_json에 입력 범위, warm-up, 실행 설정 및 출처 요약; parent_run_pk는 Catalog 내부 재실행/계승 관계이며 논리 parent_run_key는 등록 시 매핑. 과거 원본이 없으면 NULL과 별도 출처 기록. 과거 Run 등록은 manifest와 제한된 요약 자료를 결정적 프로그램으로 처리하고 불명확한 필드는 NULL/unknown으로 기록한다. 완료·실패·blocked를 혼동하지 않는다. 기존 기록의 run_key가 중복되면 동일 manifest/hash는 no-op, 불일치는 충돌로 보고한다. 신규 완료 Run 등록은 모든 cases/assets/artifacts를 한 Catalog 트랜잭션으로 기록한다. Run DB 확정 이후 등록 실패 시 재시도 가능해야 하며 원본을 수정하지 않는다. 과거 Run의 상세 시계열을 Catalog에 적재하지 않는다. LITE는 완료 후 필요에 따라 MCSVR에서 요약 등록; 기존 Actions에 로컬 DB 연결을 강제하지 않는다. Catalog의 성과 정의와 기간/통화/basis가 다른 Case는 동등 비교로 간주하지 않는다.

## 5. Run DDL (schema version 3)

```sql
PRAGMA foreign_keys=ON;
PRAGMA user_version=3;
CREATE TABLE run_metadata(
 key TEXT PRIMARY KEY, value_json TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE cases(
 case_pk INTEGER PRIMARY KEY, case_id TEXT NOT NULL UNIQUE, label TEXT NOT NULL, kind TEXT NOT NULL,
 strategy_id TEXT NOT NULL, revision TEXT NOT NULL, parameters_json TEXT NOT NULL,
 start_date TEXT NOT NULL, end_date TEXT NOT NULL CHECK(end_date>=start_date),
 currency TEXT NOT NULL, initial_cash REAL NOT NULL CHECK(initial_cash>0),
 initial_performance REAL NOT NULL CHECK(initial_performance>0),
 metric_basis TEXT NOT NULL, total_return REAL, cagr REAL, max_drawdown REAL,
 sharpe REAL, volatility REAL, calmar REAL, avg_exposure REAL, turnover REAL,
 cost_total REAL, metrics_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE assets(
 asset_pk INTEGER PRIMARY KEY, asset_id TEXT NOT NULL UNIQUE, asset_key TEXT NOT NULL, symbol TEXT NOT NULL,
 market TEXT NOT NULL, currency TEXT NOT NULL, source TEXT NOT NULL,
 source_symbol TEXT NOT NULL, price_basis TEXT NOT NULL, calendar TEXT,
 UNIQUE(asset_key,source,source_symbol,price_basis)
);
CREATE TABLE case_assets(
 case_pk INTEGER NOT NULL, asset_pk INTEGER NOT NULL, role TEXT NOT NULL
 CHECK(role IN ('signal','trade','reference')),
 PRIMARY KEY(case_pk,asset_pk,role),
 FOREIGN KEY(case_pk) REFERENCES cases(case_pk),
 FOREIGN KEY(asset_pk) REFERENCES assets(asset_pk)
) WITHOUT ROWID;
CREATE TABLE input_prices(
 asset_pk INTEGER NOT NULL, timestamp TEXT NOT NULL, close REAL NOT NULL,
 open REAL, high REAL, low REAL, volume REAL, adj_close REAL,
 dividends REAL, stock_splits REAL, capital_gains REAL, extras_json TEXT,
 PRIMARY KEY(asset_pk,timestamp), FOREIGN KEY(asset_pk) REFERENCES assets(asset_pk)
) WITHOUT ROWID;
CREATE TABLE case_state(
 case_pk INTEGER NOT NULL, timestamp TEXT NOT NULL, is_prestart INTEGER NOT NULL
 CHECK(is_prestart IN (0,1)), nav REAL NOT NULL, cash REAL NOT NULL,
 performance_index REAL NOT NULL, external_flow REAL NOT NULL DEFAULT 0,
 actual_exposure REAL NOT NULL, target_exposure REAL,
 PRIMARY KEY(case_pk,timestamp), FOREIGN KEY(case_pk) REFERENCES cases(case_pk)
) WITHOUT ROWID;
CREATE UNIQUE INDEX case_state_prestart ON case_state(case_pk) WHERE is_prestart=1;
CREATE TABLE asset_holdings(
 case_pk INTEGER NOT NULL, timestamp TEXT NOT NULL, asset_pk INTEGER NOT NULL,
 quantity REAL NOT NULL CHECK(quantity<>0), market_value REAL NOT NULL,
 actual_weight REAL NOT NULL, valuation_price_override REAL,
 PRIMARY KEY(case_pk,timestamp,asset_pk),
 FOREIGN KEY(case_pk,timestamp) REFERENCES case_state(case_pk,timestamp),
 FOREIGN KEY(asset_pk) REFERENCES assets(asset_pk)
) WITHOUT ROWID;
CREATE TABLE decisions(
 case_pk INTEGER NOT NULL, decision_id INTEGER NOT NULL, timestamp TEXT NOT NULL,
 decision_type TEXT NOT NULL, reason TEXT, target_exposure REAL,
 details_json TEXT NOT NULL DEFAULT '{}',
 PRIMARY KEY(case_pk,decision_id), FOREIGN KEY(case_pk) REFERENCES cases(case_pk)
) WITHOUT ROWID;
CREATE INDEX decisions_case_time ON decisions(case_pk,timestamp,decision_id);
CREATE TABLE decision_targets(
 case_pk INTEGER NOT NULL, decision_id INTEGER NOT NULL, asset_pk INTEGER NOT NULL,
 target_weight REAL NOT NULL,
 PRIMARY KEY(case_pk,decision_id,asset_pk),
 FOREIGN KEY(case_pk,decision_id) REFERENCES decisions(case_pk,decision_id),
 FOREIGN KEY(asset_pk) REFERENCES assets(asset_pk)
) WITHOUT ROWID;
CREATE TABLE fills(
 case_pk INTEGER NOT NULL, fill_id INTEGER NOT NULL, decision_id INTEGER,
 timestamp TEXT NOT NULL, asset_pk INTEGER NOT NULL,
 side TEXT NOT NULL CHECK(side IN ('buy','sell')),
 quantity REAL NOT NULL CHECK(quantity>0), reference_price REAL NOT NULL,
 fill_price REAL NOT NULL, notional REAL NOT NULL, fee REAL NOT NULL,
 slippage REAL NOT NULL, cost REAL NOT NULL,
 PRIMARY KEY(case_pk,fill_id),
 FOREIGN KEY(case_pk) REFERENCES cases(case_pk),
 FOREIGN KEY(case_pk,decision_id) REFERENCES decisions(case_pk,decision_id),
 FOREIGN KEY(asset_pk) REFERENCES assets(asset_pk)
) WITHOUT ROWID;
CREATE INDEX fills_case_time ON fills(case_pk,timestamp,fill_id);
CREATE TABLE case_benchmarks(
 case_pk INTEGER NOT NULL, benchmark_case_pk INTEGER NOT NULL, benchmark_type TEXT NOT NULL,
 is_ex_post INTEGER NOT NULL DEFAULT 0 CHECK(is_ex_post IN (0,1)),
 CHECK(case_pk<>benchmark_case_pk),
 PRIMARY KEY(case_pk,benchmark_case_pk,benchmark_type),
 FOREIGN KEY(case_pk) REFERENCES cases(case_pk),
 FOREIGN KEY(benchmark_case_pk) REFERENCES cases(case_pk)
) WITHOUT ROWID;
CREATE TABLE source_files(
 source_id TEXT PRIMARY KEY, locator TEXT NOT NULL, role TEXT NOT NULL,
 sha256 TEXT, bytes INTEGER CHECK(bytes>=0), rows INTEGER CHECK(rows>=0),
 details_json TEXT NOT NULL DEFAULT '{}'
) WITHOUT ROWID;
CREATE TABLE verification(
 check_id TEXT PRIMARY KEY, status TEXT NOT NULL CHECK(status IN ('pass','fail','not_applicable')),
 expected_json TEXT, actual_json TEXT, evidence TEXT
) WITHOUT ROWID;
```

### 핵심 테이블 계약

- run_metadata: run_key, schema/contract version, strategy/revision, execution_kind, parent_run_key, code SHA 및 dirty source hash, dependency versions, initial settings, input fingerprint, source/price basis, calendar/timezone, fee/slippage/flow timing, metric definition, execution status 등 필수 키. DB 내부 자기 해시 저장 금지; 닫힌 DB 해시는 외부 manifest에 기록.
- cases: 독립 투자 구간과 공통 핵심 성과. 정형 공통 컬럼과 JSON의 중복을 금지하며 추가 FFN/전략별 성과만 metrics_json에 원래 이름·값·단위를 보존(예: turnover basis, fee/slippage totals, calibration). 기존 결과의 모든 필수 지표를 손실시키지 않는다. benchmark 및 ex-post 여부는 case_benchmarks/parameters_json에 명시.
- assets/input_prices: 실제 Runtime에 전달한 가격 시리즈 단위, Case마다 복제하지 않는다. close는 실제 사용 가격, adj_close 등 원본 제공 항목과 basis를 명시. 원본 OHLC와 사용 close가 다른 기준이면 구분하여 보존하며 혼합 계산 금지. extras_json은 원본 추가 필드에 한정. warm-up 포함.
- case_state: 한 Case·한 평가 시점의 post-trade/post-flow 실제 상태. prestart 행 정확히 1개(기존 Runtime의 기준 시점/initial_cash/initial_performance, 외부 flow 0, exposure 0); 거래일 행과 구분한다. authoritative performance_index를 직접 저장, NAV로 재구성하지 않는다. 실제 투자 노출은 ETF 시장가치 기준(레버리지 ETF 내부 배수와 별개); 현재 long-only 현금/ETF 모델은 sum(market_value)/NAV. target_exposure는 실제 정의된 목표가 있을 때만 저장.
- asset_holdings: 평가 시점에 실제 보유한 자산의 수량(0 아닌 값), 평가금액, 실제 비중을 저장하는 sparse snapshot. valuation_price_override는 실제 평가가격이 input_prices.close와 다르거나 매핑 불가능할 때만 저장(NULL=공통 입력 가격과 일치). 수량/평가금액/비중은 직접 조회 및 정합성 검증을 위해 유지. 일별 자산별 target_weight 제거, decision_targets에서 복원. case_state.target_exposure는 유지. 완료된 case_state는 해당 시점 전체 실제 holdings snapshot 수집/검증 완료를 의미하며 없는 자산은 보유량 0(가격 관측/거래 후보 여부는 별개). 누락/미수집을 정상 완료로 기록 금지. 시점별 거래 후보 변화를 연구하는 전략은 필요 시 universe membership 확장 이력에 기록하며 0행 강제 생성 금지. prestart는 현금뿐이므로 holdings 불필요. 기존 dense 결과와 비교할 때 프로그램이 거래자산 기준 0행을 복원하되 영구 저장/호환 View 금지.
- decisions: 전략의 실제 판단 시점과 순번. 체결 없이 유지된 판단도 보존. JSON에는 월간 기준가격, sampled_return, previous_target, pretrade_weight, target_change 등 기존 Momentum 필드를 보존. decision_targets는 판단 당시 자산별 목표 비중이며 0도 명시. 기본은 결정 시점 발효 자산별 변경값(carry-forward), 목표 해제는 명시적 0, 최초 결정 전/비적용은 NULL. 다른 발효 시점/전체 snapshot 방식은 전략 계약에서 구별하여 원래 결과를 검증한다. 동일 시점 결정 순번 유지. 조회 기간 시작 직전 목표 포함, 결정 목록을 1회 읽어 as-of 전개하고 매일 상관 서브쿼리 반복 금지. 공통 정형 컬럼의 내용을 details_json에 재저장하지 않는다. 목표 전체 합/현금 의미는 전략 계약에 정의. 주문 생성 시각과 체결 시각을 혼동하지 않음.
- fills: 실제 순번·자산·체결 시각·수량·reference/fill price·notional·fee·slippage/cost. 현재 비용 산식/단위를 유지(금액, 절댓값 notional 등), 새 산식 도입 금지. decision_id는 실제 연결 가능한 경우에만 기록. 체결 순번은 같은 날 순서를 유지. 소스가 연결을 지원하면 반드시 연결.
- case_benchmarks: Buy & Hold, Matched Exposure 등 복수 비교군; ex-post match는 사후 비교로 표시. 원래 평가 기간과 basis 검증.
- source_files/verification: 출처와 hash 및 검증 요약. 기존 원본 자체를 DB에 blob으로 중복 보관하지 않는다. 검증 결과는 실제 실행/비교 근거.
- 파생: 일별 drawdown, P&L, 상대성과, rolling 수익률은 결정적 분석 모듈에서 계산. Reporting은 결과 소비만. 거래별 P&L은 기존 대응/청산 규칙 유지. 상대성과 전체 시계열 CSV의 영구 중복 저장 금지.

### 전략 확장: 기술 지표 메서드 우선 (2026-12-01)

기술 지표의 기본 관리 대상은 **계산 메서드 및 재현 조건**이며, 계산된 전체 시계열은 영구 저장하지 않는다. SMA 계산값의 DB 영구 저장은 명시적으로 금지하며 typed table, JSON(details_json 포함), 캐시 등 우회 저장도 금지한다. 활성 연구 DB의 기존 SMA 값 잔재는 제거하고 writer/reader/SQL 경로에서 재생성·사용되지 않도록 검증한다. 실제 전략 판단, 체결·성과, 메서드 메타데이터는 보존한다. 기존 schema v3의 선택적 지표 메타데이터 테이블 두 개를 재사용한다. 기존 Run은 변경하지 않는다.

```sql
-- Optional method/series metadata, created only when required.
CREATE TABLE indicator_series(
 series_pk INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL UNIQUE,
 asset_pk INTEGER NOT NULL, indicator_name TEXT NOT NULL,
 parameters_json TEXT NOT NULL, input_hash TEXT NOT NULL,
 warmup_start TEXT NOT NULL, calculation_start TEXT NOT NULL,
 calculation_end TEXT NOT NULL, algorithm_version TEXT NOT NULL,
 FOREIGN KEY(asset_pk) REFERENCES assets(asset_pk)
);
CREATE TABLE case_indicator_series(
 case_pk INTEGER NOT NULL, series_pk INTEGER NOT NULL,
 PRIMARY KEY(case_pk,series_pk),
 FOREIGN KEY(case_pk) REFERENCES cases(case_pk),
 FOREIGN KEY(series_pk) REFERENCES indicator_series(series_pk)
) WITHOUT ROWID;
```

- indicator_name은 등록된 안정적인 계산 메서드 식별자, parameters_json은 정규화된 실제 파라미터(입력 필드/초기화 정책 포함), algorithm_version은 실제 구현 버전/해시를 식별한다. 계산 함수 자체는 Python 소스에서 관리하며 DB에 실행 코드를 넣지 않는다. 허용된 메서드 레지스트리에서만 해석하고 동적 eval 금지.
- input_hash, asset_pk, 가격 기준, warmup_start, calculation_start/end, 실제 코드 및 의존성 버전/해시는 해당 Run의 immutable input_prices, run_metadata/source_files와 연결한다. 미커밋 소스도 재현 가능한 정확한 버전을 보존한다. fingerprint는 이 조건의 정규화된 해시이며 하나라도 다르면 공유하지 않는다.
- 실행과 host-side 분석/표시 준비는 동일한 메서드를 호출한다. 검증 시 원래 실행에서 사용한 지표/신호와 재현값의 일치(날짜, 결측, 수치, 방향/확정 블록 등)를 확인하고 결과 fingerprint/검증 요약을 보존한다. 메서드/원본/버전 불일치 시 실패를 명시하고 다른 값으로 조용히 대체하지 않는다.
- SMA, Line Break, PSAR 등은 원칙적으로 계산값 테이블 없이 지원한다. 페이지 생성 시 동일 fingerprint당 한 번 계산해 메모리에서 공유하고 필요한 표시 데이터만 HTML에 포함한다. 브라우저나 공통 renderer가 투자 지표/전략/성과를 재계산하지 않는다. 확대/접기/전략 전환은 기존 데이터만 사용한다.
- 포트폴리오 상태에 의존하는 실제 판단/주문/체결/성과는 기존 decisions, decision_targets, fills, case_state 등 권위 있는 결과로 보존한다. 지표 재생은 이를 변경하거나 대체하지 않는다. 단순 지표 값 반복 저장이나 신규 EAV/VIEW 금지.
- 예외적으로 재현 불가능한 외부 입력 또는 실측 성능상 필요한 지표 값 보존은 GPT/사용자 사전 승인 후 typed 확장 테이블로 정의한다. 기존 PSAR typed 예시의 일률적 저장 요구를 본 메서드 우선 정책으로 대체한다. 과거 PSAR Golden Master 및 기존 아카이브는 불변.


## 6. stock.db 연동 계약

실제 MCSVR에서 확인한 global_price(Date,ticker,Open,High,Low,Close,AdjClose,Volume), PK(Date,ticker), index(ticker,Date); global_ticker(Symbol,country,Exchange,...)로 종목 매핑. 예시:

```sql
SELECT Date, Open, High, Low, Close, AdjClose, Volume
FROM global_price
WHERE ticker = ? AND Date BETWEEN ? AND ?
ORDER BY Date;
```

- stock-loader가 MCSVR 기준 가격 갱신과 보충을 담당. 별도 market.sqlite 생성 안 함. Backtest-Lab은 read-only. 티커 시장/통화/출처 매핑 명시(삼성전자 005930, 005930.KS 자동 추측 금지). 현재 global_price가 ticker만으로 키를 구성하므로 시장 간 충돌 가능성을 loader/매핑 단계에서 검증.
- FULL 일반 신규 실행은 stock.db 우선, 실제 필요 기간 및 warm-up 추출 후 검증·고정된 snapshot을 Runtime에 전달하고 같은 Run DB에 1회 저장. 동일 read transaction에서 일관된 가격 입력 확보. 정규화된 입력의 순서·타입·NULL·basis 및 coverage를 포함한 deterministic hash 기록. Run 간 중복 제거/가격 버전 관리 시스템은 도입하지 않는다.
- Close/AdjClose 및 OHLC 조정 여부를 전략별로 명시. AdjClose 비율로 OHLC 조정하는 경우 공식·원본·사용값을 구별. 기간 부족/NULL/비정상 가격/중복/달력 차이는 보고; 자동 기간 축소·소스 혼합 금지. LITE는 Yahoo 등 기존 loader 이용.
- 실측한 Reference ETF 10종은 2009-12-31~2026-11-06에 4,239행씩 존재. 기존 약 20년 실험과 2007년 PSAR 전구간은 부족. stock.db 현실화는 별도 과제이며 이번 회귀 실행은 기존 0005 확정 입력 snapshot을 재사용한다. 결과 데이터 마이그레이션이 아니다.

## 7. Runtime / Writer / Reader 구현 계약

기존 core.Runtime은 final Portfolio, fills, performance, equity를 반환하며 일별 holdings/cash는 공통 반환하지 않는다. 공통 Runtime에 실제 post-fill/post-flow state/holdings 기록을 추가하거나 동등한 공통 observer를 연결한다. 기존 투자/체결/현금흐름/FFN 계산은 변경하지 않는다. 전략별 판단/지표는 adapter가 기록하며 기존 on_step 전략 호환을 유지한다. Writer는 실행 결과를 직접 저장한다. 신규 FULL 경로에서 raw 결과 CSV 생성 후 DB import하는 방식 금지.

권장 책임: InputLoader→validated snapshot; Runtime→state/holding/fill stream 및 authoritative performance; strategy adapter→decision/indicator; RunWriter→transactional insert; Analysis/ArchiveReader→canonical table 조회; Exporter→research CSV 및 게시 추출; CatalogRegistrar→확정 결과 등록. 실제 Python 함수명은 OMP가 기존 프로젝트에 맞춰 결정하되 데이터 계약은 변경 금지. SQLite 파일은 staging에서 생성, FK/integrity/수치/산출물 검증, close/hash 후 기존 archive와 충돌하지 않는 새 디렉터리로 확정. 완료 후 immutable. 실패/blocked는 공식 latest로 승격 금지.

대표 조회:

```sql
-- 성과 / 투자 비중: 단일 물리 테이블
SELECT timestamp,nav,cash,performance_index,external_flow,actual_exposure,target_exposure
FROM case_state WHERE case_pk=? ORDER BY timestamp;
-- 보유 자산 비중: 기간 내 실제 상태
SELECT timestamp,asset_pk,quantity,market_value,actual_weight,valuation_price_override
FROM asset_holdings WHERE case_pk=? AND timestamp BETWEEN ? AND ?
ORDER BY timestamp,asset_pk;
-- 실제 체결
SELECT timestamp,asset_pk,side,quantity,fill_price,fee,cost
FROM fills WHERE case_pk=? AND timestamp BETWEEN ? AND ? ORDER BY timestamp,fill_id;
-- Catalog 검색
SELECT r.run_key,c.case_id,c.label,c.start_date,c.end_date,c.cagr,c.max_drawdown,c.sharpe
FROM cases c JOIN runs r USING(run_pk)
WHERE r.status='completed' AND EXISTS (
 SELECT 1 FROM case_assets a WHERE a.run_pk=c.run_pk AND a.case_pk=c.case_pk
 AND a.symbol=? AND a.role='trade')
ORDER BY c.sharpe DESC LIMIT 20;
```

SELECT는 parameterize. 다른 grain을 연결할 때만 JOIN; 신규 View/legacy compatibility View 금지. 핵심 기간 조회 PK 및 fill/decision 인덱스 이용. 추가 인덱스는 실제 EXPLAIN/부하 근거로 판단.

## 8. AI Context 보호 (MUST)

GPT/Codex/OMP/모든 서브에이전트에 적용. 원시 CSV/JSON/대형 DataFrame/DB dump를 LLM context에 직접 전달 금지. raw 데이터의 AI 분석은 SQLite/SQL만 사용. LITE raw CSV는 필요 시 결정적 프로그램으로 분석용 SQLite에 변환하고 동일 query 제한을 적용; 임시 DB 영구 보존 강제 없음. 작은 manifest/명세/요약 CSV는 제한 내 사용 가능. 프로그램이 원본을 읽고 계산하는 행위는 허용하나 raw를 stdout/LLM에 출력하지 않는다. 기존 CSV query 유틸리티가 raw 분석을 제공하면 SQLite 인터페이스로 변경.

기본 5행 샘플, 최대 100행 AND 10,000 UTF-8 bytes(헤더/metadata 포함), 기본 30초 query timeout. read-only URI/query_only 및 허용된 경로·SELECT 제한(ATTACH, 쓰기, extension, 위험 PRAGMA 금지). 강제 실행시간/결과 제한, 잘림 및 전체 행 수 또는 unknown 표시. 큰 결과는 파일에 저장 후 path/count/hash/요약만 반환. 반복 분할 조회로 우회 금지. 결정적 프로그램 내부 전체 처리 허용. AI-facing query와 내부 exporter의 처리 제한을 혼동하지 않는다.

## 9. 실제 검증: 마지막 Momentum Trend 실험 재실행

검증은 별도 추상 PoC가 아니라 기존 마지막 연구의 실제 실행 및 조회 소스를 신규 스키마에 맞춰 수정하고 동일 연구를 재실행한 결과로 한다.

- 원본: runs/gold_trend_research/r01/20261129-0005의 확정 입력 및 전략 설정, 비교 기준: 20261129-0007 확정 결과. 기존 0005/0007/0006 staging과 PSAR Golden Master 불변. 기존 OMP checkpoint 확인 후 수정분을 설계에 대조; 미승인 모델을 자동 채택하지 않음.
- 72 Case/8자산/기존 동일 기간 및 수수료·슬리피지·초기 자금·calibration·전략 파라미터·FFN 정의로 신규 실제 실행. 기존 DB/결과 CSV에서 데이터를 복사해 신규 DB 채우지 않는다. 신규 Run ID는 기존 자동 할당, 0008을 하드코딩하지 않음.
- 실제 runner(concept_run 및 관련 실행 경로), analysis/exporter, full_archive reader/query, optimized_full_report 및 연동 테스트를 신규 canonical 테이블에 맞게 수정. 구체적인 실제 entrypoint는 OMP가 기존 실험 명령/manifest에서 확인. 조회를 위해 View를 만들거나 결과값을 다시 계산하는 호환 경로 금지.
- 0007의 72 Case/8자산, 360,288 position/holdings, 360,360 equity rows(초기 기준점 포함), 40,032 input prices, 15,304 decisions, 14,314 fills를 비교 기준으로 사용. 새 grain/초기 기준점 등으로 행 수가 다르면 의미상 대응을 보고. sparse holdings의 0행 복원, valuation override 및 decision as-of 복원을 포함하여 모든 날짜/Case/입력·성과지수/NAV/현금/실제·목표 비중/수량/판단·체결·비용/성과 metric의 의미·값을 프로그램으로 비교. 순서·ID·timestamp·판단과 체결 유형은 정확 일치, 부동소수점은 기존 승인된 허용오차를 우선 사용하고 없으면 abs 1e-9 + rel 1e-9를 초안 기준으로 적용(불일치 보고, 사후 허용오차 완화 금지). 원본에 없던 필드는 회계 불변식으로 검증. 성과 변경은 설계 변경 성공으로 간주하지 않는다.
- DB integrity_check=ok, foreign_key_check=0, view=0, 정확히 한 prestart/Case, NAV=cash+sum(market_value), holdings/aggregate exposure, target/actual 구분, 실제 flow-adjusted performance 일치. FK 외의 자산 역할·회계 제약은 writer/verification에서 검증. PSAR QQQ signal/QLD·PSQ trade, 독립 5년 Case와 warm-up 및 가상 멀티 에셋 테스트.
- 동일 부하/환경에서 0007 대비 전체 Case performance 조회, 단일 Case 반복 조회, holdings/decision/fills 조회를 EXPLAIN 및 반복 측정. cold/warm 조건·반복 횟수·통계·DB 용량 보고. 원래 0.591/1.435초와 0.640/0.484초의 서로 다른 부하를 섞지 않음. 조회 성능 퇴행/과도한 용량 증가는 원인 보고, 사용자/GPT 검토 없이 승격하지 않는다.
- 마지막 실험의 연구 산출물 7종: manifest.json, verification.json, summary.csv, comparison.csv, annual.csv, regime.csv, underperformance_periods.csv. 기존 승인한 사건 10개, relative drawdown 최악 3개, rolling relative return 21/63/126/252일별 최악 3개 규칙 유지. 미완료 최소·최대 비중, 매수/매도 횟수, matched exposure 구간 성과, 관련 구간 ID 및 이력 오류를 기존 승인 범위 안에서 보완; 산식 변경은 별도 합의. Dashboard 기능 보존 및 중복 데이터 감소. 기존 LITE Actions 경로 회귀 확인.
- 실행/검증 후 Catalog 등록(신규 및 과거 요약), 결과·조회 시간·정합성 증거·실패/제약을 요약 보고. GPT 검토 및 사용자 승인 전 신규 Baseline의 공식 확정/게시 금지.

## 10. 개정 2.1: OPT01~08 및 이전 구현 잔재 검증 (필수 Gate)

| ID | 수용 기준 |
|---|---|
| OPT01 | 신규 대량 PK/FK INTEGER, 문자열 ID는 dimension에 보존. 구 TEXT FK 및 시계열 이중 ID 금지. PRAGMA table_info/foreign_key_list와 실제 typeof 검사. |
| OPT02 | holdings valuation_price_override만 허용, 공통 가격과 일치하면 NULL. 예외 가격만 저장하고 의미상 복원 검증. |
| OPT03 | holdings.target_weight 물리 컬럼 없음. decision_targets의 시점/순번/0/NULL/carry-forward 및 기간 전 목표 복원 검증. |
| OPT04 | UNIQUE와 중복되는 runs_strategy_date 제거. index_list/index_xinfo로 동일 인덱스 검사. |
| OPT05 | 정형 컬럼과 JSON의 동일 정보 중복 금지(metrics_json/details_json/settings_json/extras_json 등). 실제 JSON key/의미 검사. 원본과 Catalog 요약 등 의도된 복제는 예외. |
| OPT06 | holdings quantity=0 행 0건. 전체 holdings 수집 완료 및 회계 정합성, 과거 dense 0 복원, 미관측/거래 후보 의미 분리. |
| OPT07 | 입력/파라미터/알고리즘/기간/warm-up 동일 지표만 공유; 동일/상이 fingerprint fixture 검증. 사용하지 않는 지표 확장 테이블 강제 생성 금지. |
| OPT08 | 추가 인덱스는 실제 workload/EXPLAIN 근거로 제한; 동일 부하 성능 측정. |

- 기존 Job과 작업자에게 최신 명세 전파, 이전 DDL 기반 구현/실행 확정 중지 및 checkpoint 보존. 변경된 TODO/테스트 및 작업자별 적용 commit 확인.
- 신규 실행 경로 전체(DDL, writer, reader, CLI, exporter, reporting, 테스트, 문서, 캐시/staging)에서 구 초안의 TEXT PK/FK, dense holdings, valuation_price/target_weight 물리 컬럼, 중복 인덱스, 구 SQL/호환 View/중복 테이블의 잔재를 검색·대조한다. 구 코드가 필요 없으면 제거하되 기존 0005/0007, LITE, 명시적인 legacy read-only 호환 경로는 보존. 허용된 잔재의 경로/이유/신규 경로 비호출 근거를 보고한다. 파괴적 reset/delete 금지. 이전 staging을 공식 결과로 승격하지 않는다.
- 실제 신규 DB에서 sqlite_master, PRAGMA user_version/table_info/foreign_key_list/index_list/index_xinfo, typeof, row counts, dbstat, query plan 확인. Catalog schema=2, Run schema=3. 구 DDL 기반 생성/적재 경로가 호출되지 않는 것을 통합 테스트로 증명.
- 0007 실측 전체 62,009,344 bytes, position_weights와 관련 인덱스 51,200,000 bytes. 360,288행 holdings 메모리 실측 TEXT 전체 27,521,024 / INTEGER 전체 22,138,880 / INTEGER+수량·평가금액·실제비중 16,142,336 bytes. 마지막 값은 nullable override와 sparse 효과를 포함하지 않은 참고치이며 전체 신규 DB 용량 보장 아님. 신규 실측에서 테이블/index별 bytes/payload/unused, 총량, 0행/override 수, 중복 가격 여부와 동일 부하 성능 보고. 기존 대비 증가 시 원인 및 필요성 설명. 별도 중복 DB/캐시/raw CSV 영구 생성 금지.
- 잔재 감사(파일/심볼/검색 결과/허용 예외), OPT01~08별 PASS/FAIL 및 증거, 9절 실제 신규 실험/전체 회귀 검증을 독립 최종 검증 TODO로 등록하고 terminal reporting의 선행 조건으로 삼는다. 불일치 또는 미검증이면 완료 선언 금지.

## 11. TODO 및 완료 Gate

| 담당 | TODO |
|---|---|
| GPT+사용자 | 아키텍처·Grain·DDL·조회·연동·검증 정의(본 문서); 운영/설계 변경 결정, 실행 결과 리뷰 |
| OMP | 기존 checkpoint 대조, Runtime/Writer/Catalog/Loader/Reader/LITE 변환 구현, 단위·회귀 테스트 |
| OMP | 마지막 Momentum Trend 소스/쿼리 변경, 신규 실행, 기존 결과 대비 실제 비교, 연구 CSV 및 Reporting 검증 |
| OMP | 과거 요약 등록, Catalog 일치 검증, 성능 및 Context 규약 확인, 관련 명세 정합화 |
| GPT+사용자 | 실제 결과 리뷰 및 Baseline 승인; `20261201-0002`는 2026-12-01 승인 완료, 후속 변경은 별도 승인 |

2026-12-01: DB/실험/Reporting 구현·검증 TODO는 `20261201-0002` 공식 FULL common baseline에서 완료되었으며, Catalog 등록과 공식 게시는 별도 승인 실행 단계다. 상세는 12절을 따른다.

초기 설계 DDL의 독립 SQLite 메모리 smoke test(빈 DB 및 가상 multi-asset/decision/FK, View 0)는 통과. 실제 연구 결과 검증은 `20261201-0002`에서 완료되었다. 기존 파일/DB/전략 및 OMP 작업은 설계 작성 단계에서 수정/재개하지 않았다.

개정 2.1 DDL 메모리 생성/스키마 버전/integrity/FK/holdings 컬럼 smoke test 통과. 실제 연구 실행/검증은 2026-12-01 `20261201-0002` 공식 FULL common baseline에서 완료되었으며, 상세 identity·provenance는 12절과 [Run Output Contract](../run-output-contract.md) 2.4를 따른다.

## 12. 공식 FULL baseline `20261201-0002` (2026-12-01 사용자 승인)

- Identity: `gold_trend_research/r01/20261201-0002`, Run schema version 3, zero views, 72 cases / 8 assets / 16 indicator methods. Clean `research.sqlite` SHA-256 `b3d522bde9759e007b1ae34c020f9fda3b77a6332d2cd5939d27fe1479c9ee22` (77,807,616 bytes).
- Clean DB는 원 실행 DB(SHA-256 `3fda58b61dbb00edf0ace7bdd8a2548da50c73b272cf1b38183dd78a01f89662`)에서 저장된 SMA 계산값 78,384개(39,192 numeric + 39,192 null)만 제거한 결과다. 895,465 rows를 대사했고 전략 재실행, 판단/체결/성과 변경, 과거 Run 수정은 없다. 실행 검증 95 checks, independent 46 checks, clean audit 33/33 pass.
- Lineage: frozen `20261129-0005` input snapshot(source snapshot tree SHA-256 `392f0fe39ed4245d0c1c13a8567d7b9a92bc2386ba75d6c9988a993df74d12cd`), 비교 기준 `20261129-0007`. `0005`/`0006.staging`/`0007`과 이전 archive는 immutable이다.
- Execution provenance: `20261201-0002-sources.zip` SHA-256 `61c9350a82dd49e878a52b17c7b19bc020adef71aa758af3150a44037d4f34dc` (20 files), each matching the staged Run manifest `dirty_code_sha256`. Run manifest에는 git commit SHA가 없으므로 특정 commit SHA를 실행 SHA로 주장하지 않는다. 이후 비교 Reporting/UI 소스는 execution provenance가 아니며 표시 계층에만 적용한다.
- Publication scope: SPY/QQQ/GLD × 공개 6개 전략. 기존 72-case DB와 Research Output은 보존하고 `Equal Exposure (Trend 2.0)`/`FIXMATCH_TREND2`는 공개/향후 기본 실행에서, `CONTRA*`/`FIXMATCH_CONTRA2`는 selector/게시에서 제외한다. 공개 HTML만 게시하며 SQLite/raw CSV/민감 로컬 경로는 올리지 않는다. 실제 UI 검증은 사용자 담당이고 OMP는 비UI 검증만 수행한다.
