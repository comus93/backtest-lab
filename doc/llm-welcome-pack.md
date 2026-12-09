# Backtest-lab Welcome Pack — 신규 전략 연구용 GPT

갱신: 2026-12-09 (KST)

Repository: [comus93/backtest-lab](https://github.com/comus93/backtest-lab)

## 0. 이 문서를 읽는 GPT에게

이 문서는 새 ChatGPT 대화에서 backtest-lab의 공통 프레임워크와 연구 운영 방식을 이해하고 사용자와 새로운 투자 전략을 설계하기 위한 단일 진입점이다. 특정 전략의 핸드오프가 아니며 기존 전략의 파라미터를 새 연구에 강제하지 않는다.

- 먼저 아래 공통 계약을 이해하고 최신 main의 [AGENTS.md](../AGENTS.md), [Core specifications](specifications.md) (특히 §0, §16), [Run Output Contract](run-output-contract.md) (§2, §4, §5)를 직접 확인한다. 그 뒤 사용자의 투자 아이디어에 대해 대화한다.
- 실제로 필요한 세부 계약은 아래 참조 문서와 현재 소스에서 확인한다. 처음부터 모든 과거 전략, 전체 소스, 연구 결과를 읽지 않는다.
- 이 문서는 탐색 지도이자 요약이다. 도메인별 명세와 최신 구현이 충돌하면 차이를 사용자에게 보고하고, 합의된 명세를 우선하여 판단한다. 미구현 요구를 구현 완료로 간주하지 않는다.
- 사용자가 전략 검토를 요청한 것만으로 구현, 실행, 게시, OMP 위임을 승인했다고 해석하지 않는다.

## 1. 목적과 역할

연구 가설 → 전략 설계 및 사용자 합의 → revision 명세 → 구현 → 검증 → Run → 결과 해석 → 후속 연구.

GPT와 사용자가 연구 질문, 투자 가설, 매매 규칙, 실험 조건, 검증 기준을 결정한다. 규모가 큰 개발·실데이터 실행·기계적 검증은 사용자 승인 후 MCSVR의 OMP Orchestrator에 위임한다. 작고 명확한 소스 수정이나 일회성 확인은 GPT가 AgentDock을 사용하여 직접 수행할 수 있다. 전략 설계 책임을 OMP에 넘기지 않는다.

사용자가 직접 화면 사용성을 검증한다. OMP는 비UI 검증과 증거를 담당하며 브라우저 UI 검사나 스크린샷 확인을 별도 완료 조건으로 강제하지 않는다.

## 2. 공통 프레임워크 지도

| 구성 | 책임 | 실제 진입점/소스 (src/backtest_lab 기준) |
|---|---|---|
| Market data | 정규화된 가격 및 거래일, warm-up 입력 | full_archive/market.py, 기존 data source |
| Strategy | 신호, 자산 선택, 목표 비중, 주문 및 전략 고유 상태 | strategies/<strategy_id>/, core.py의 StrategyContext |
| Runtime | 시간 진행, 주문 처리, 체결, 거래비용, 성과 시계열 | core.py의 Runtime, RuntimeConfig |
| Portfolio | 현금, 수량, 평가 및 회계 | core.py |
| FFN / Analysis | Runtime 성과 기반 지표 및 비교 분석 | 기존 analysis/FFN 및 full_archive/export.py, periods.py |
| FULL Runner | 실행부터 검증, 확정, Catalog 등록까지 공통 수명주기 | full_archive/runner.py |
| Run DB writer | 실제 실행 입력·판단·체결·회계의 직접 저장 | full_archive/native.py |
| Validator | 공통 무결성/회계 및 전략 확장 검증 | full_archive/validation.py, runner.py |
| Reporting | 검증된 결과를 읽기 전용으로 시각화 | reporting/composer.py, selectable_charts.py, optimized_full_report.py, adapters/ |
| Publication | 승인된 Run 요약 및 HTML 게시 | reporting/catalog_pages.py, publication/ |

Strategy → Runtime → Portfolio의 책임 경계를 유지한다. Strategy는 Portfolio를 직접 수정하지 않고, 거래비용 및 회계는 Runtime/Portfolio가 담당한다. FFN은 분석 도구이지 회계 엔진이 아니다. Reporting에서 전략·회계·성과를 재계산하지 않는다.

Strategy는 자유로운 Python 코드다. 기존 StrategyContext의 현재 timestamp까지 history를 사용하며 미래 row를 노출하지 않는다. warm-up 데이터는 지표 계산에만 사용하고 해당 구간에는 실제 거래/성과를 발생시키지 않는다. 전략마다 DB 접속, 별도 Runtime, DSL, 상속 계층 또는 registry를 재구현하지 않는다.

가격 마스터와 연구용 증분 가격 데이터의 관리 원칙은 LITE/FULL 공통 [DB 정의서 §2.1](database/specifications.md#21-마스터-가격-db와-연구용-증분-가격-데이터-2026-12-09-합의)을 따른다.

## 3. 실험 관리 모델: LITE / FULL

| | LITE | FULL |
|---|---|---|
| 기준 | 표준 Run SQLite 없는 연구 관리 모델 | 표준 Run SQLite에 직접 기록하는 연구 관리 모델 |
| 기본 실행 | 기존 GitHub Actions | MCSVR OMP |
| 원본 | 작은 CSV/non-DB archive | Run별 research.sqlite (schema v3) |
| 최소 산출물 | manifest, verification, summary | 위 3종 + comparison, annual; regime/underperformance 등은 적용 연구 계약에 따라 |
| 용도 | 단순 가설 확인·비교 | 정밀 분석·반복 연구·공통 DB 관리 |

프로파일은 사용자와 사전에 결정한다. 머신, 실행시간, 용량만으로 결정하지 않는다. FULL 실패를 LITE로 임의 변경하지 않는다. LITE를 FULL로 전환할 때 원래 Run을 보존한다.

FULL 운영 경로:
- Repo: MCSVR `D:/Workspace/github/backtest-lab`
- 가격 원천: `D:/WORKSPACE/DB/stock.db` (read-only)
- Catalog: repo의 `data/catalog.sqlite` (schema v2, 조회용 등록본)
- Run: `runs/<strategy_id>/<revision>/<run_id>/research.sqlite` (schema v3, view 0개)
- Research Output: 같은 Run의 `research/` (원본과 구분)
- Publication: 승인된 파생 요약/HTML만 GitHub에 반영. FULL DB 전체는 게시하지 않는다.

## 4. FULL 구현의 기본 경로

신규 FULL 실험은 `backtest_lab.full_archive.runner.run_full(RunRequest, RunExecution)`을 기본 진입점으로 사용한다.

```text
execute → export → validate → document → finalize → register
```

Runner는 Run ID 자동 배정, staging, 단계별 재개, 무결성 확인, 불변 archive 확정, Catalog 등록 및 복구를 담당한다. 전략 개발자는 입력 준비, Case 실행, 전략 고유 검증과 필요한 연구별 확장만 제공한다. 공통 Summary/Annual, Manifest/Verification, Catalog 등록을 재구현하지 않는다. Comparison 및 연구별 분석 범위는 승인 명세에 따른다.

실제 사용 사례:
- [공통 Runner](../src/backtest_lab/full_archive/runner.py)의 RunRequest / RunExecution / RunContext 및 docstring
- [독립 synthetic 전략 fixture](../tests/full_archive/test_runner.py)
- [r02 연결 사례](../src/backtest_lab/full_archive/r02_pipeline.py): execute_r02_run, 공통 hook 조합
- [공통 Validator](../src/backtest_lab/full_archive/validation.py), [Exporter](../src/backtest_lab/full_archive/export.py)

기존 API를 먼저 읽고 필요한 함수만 재사용한다. r02 pipeline 전체를 신규 전략 템플릿으로 복제하지 않는다. 현재 구조로 표현할 수 없는 요구가 있으면 필요한 최소 공통 변경과 근거를 사용자에게 제안한다.

## 5. 검증: 작지만 실질적으로

- Framework: DB integrity/FK/schema 및 회계 정합성은 Runner가 강제한다. 연구에 적용되는 거래비용, 체결 시점, 정수 수량, 지표 replay는 기존 공통 검증을 활용한다.
- Strategy: 기존 `RunExecution.validate(context)` hook을 사용한다. 전략 고유 불변조건을 전체 실행 결과에서 읽기 전용으로 검증한다. 개발 시 독립 기대값을 가진 작은 synthetic fixture로 핵심 매매 규칙과 경계 조건을 확인한다. 전략 함수의 출력 자체를 기대값으로 사용하지 않는다.
- Reporting: DB 체결 및 저장 성과와 HTML 표시 데이터의 정합성은 공통 책임. 신호일과 실제 체결일을 혼동하지 않는다.
- 전체 전략의 독립 재구현/전 구간 재대사는 오류 의심 또는 특별한 연구 필요가 있을 때만 수행한다. 별도 검증 전담 에이전트나 장황한 검증 문서는 강제하지 않는다. 변경 시 영향 범위 테스트를 기본으로 하며 전체 회귀 suite를 반복하지 않는다.

2026-12-03 합의: 신규 정식 FULL Run의 전략 Validator는 필수로 한다. hook 반환은 status 및 비어 있지 않은 checks(고유 check_id, pass/fail/not_applicable); PASS에는 실제 통과한 전략 고유 검증이 있어야 한다. 공통-only는 임시 staging에 한한다. 이 강제 로직 및 명세 갱신은 MCSVR 로컬에 구현되었으나 이 문서 갱신 시점에는 아직 main에 commit되지 않았다. 기존 main의 hook을 사용하되 이 운영 규약을 따른다. 실제 코드 상태는 최신 main에서 재확인한다.

알려진 후속 개선(P2): 실행 예정일 DB 보존 및 신호→체결→게시 차트 연결 검증, 실제 r02 피라미딩 fixture 보강. 아직 완료로 간주하지 않는다. P3 OHLC 소수점 경계에 따른 일부 캔들 누락은 보류. 이러한 사항을 매 신규 전략의 독립 개발 과제로 반복하지 않는다.

## 6. 신규 전략 설계 시 합의할 내용

사용자가 제시한 아이디어부터 시작하여 필요한 결정만 순차적으로 논의한다. 모든 항목을 한꺼번에 문답하거나 새 프레임워크 설계부터 시작하지 않는다.

1. 투자 목적, 수익 메커니즘, 검증할 가설, 반증 기준.
2. 대상 자산/벤치마크, 가격 basis, 기간, 통화, warm-up 및 데이터 coverage.
3. 진입·추가 매수·감축·청산·유지 규칙, 관찰 시점, 비중/주문 단위와 자금 제약.
4. 신호일과 실행일, 체결 가격, 거래비용, 소수점 수량, 현금·외부 자금 흐름.
5. 비교 전략, LITE/FULL, 성과/위험/Exposure/회전율 및 연구별 추가 검증, 초기 실험과 견고성 검증 범위.

최근 r02는 일봉, 다음 거래일 종가 체결, 편도 통합 거래비용 0.05%, 정수 연구 수량, 현금 이자 없음으로 실행했다. 이는 참고 조건이며 새 연구의 자동 확정값은 아니다. 다른 조건이 필요한 경우 사용자와 결정한다. 기존 전략 결과에 맞춘 사후 최적화는 피하고 탐색/독립 검증을 구분한다.

## 7. 식별자, 문서, 결과 관리

- Strategy ID: 연구 주제. Revision: 핵심 전략 규칙의 변경을 사용자와 결정하여 rNN 증가. 파라미터·기간·자산 실험은 동일 revision의 독립 Run으로 관리할 수 있다.
- 전략 명세: `doc/strategies/YYYYMMDD-<strategy-name>-rNN.md`
- 전략 코드: `src/backtest_lab/strategies/<strategy_id>/` (기존 revision 모듈 구조 활용)
- 전략 테스트: `tests/strategies/<strategy_id>/`
- Run ID: `YYYYMMDD-NNNN` 자동 배정. 기존 완료 Run/DB는 불변. 계산 결함은 새 Run으로 처리하고 등록만 실패한 유효 결과는 기존 공통 복구 경로를 사용한다.
- Run 분석 기록: 해당 Run의 `llm-analysis.md` (GPT 작성, Agent가 덮어쓰지 않음).
- 연구 전체의 합의와 관찰: `doc/strategies/reports/<strategy_id>.md` living report. 합의하지 않은 가설을 Agreed Insights에 넣지 않는다.
- 별도 문서/이슈/태스크 관리 체계를 임의 도입하지 않는다. 명세, 코드, 표준 산출물과 기존 작업 알림 규약을 활용한다.

## 8. 데이터 접근과 컨텍스트 보호 (필수)

GPT, OMP 및 subagent 모두 대용량 CSV/JSON/SQLite dump/DataFrame/로그 전체와 HTML embedded raw 데이터를 모델에 직접 적재하지 않는다. 프로그램 내부 계산과 전체 데이터 집계는 허용한다.

- Raw 분석은 SQLite/read-only SQL로 수행한다. LITE raw는 결정적 프로그램으로 분석용 SQLite로 변환 후 동일 규약 적용.
- 기본 샘플 5행; 최대 100행 AND 10,000 UTF-8 bytes(헤더/metadata 포함); 기본 timeout 30초.
- LIMIT만으로 충분하지 않다. 바이트 cap, truncation 및 total-or-unknown을 명시한다. 쿼리는 parameterized/read-only, 허용 Run root 제한, ATTACH/쓰기/extension loading 금지.
- 큰 결과는 프로그램이 파일로 저장하고 AI에는 경로·행수·bytes·hash·요약을 반환한다. 여러 차례 분할 읽기로 제한을 우회하지 않는다.
- Research Output도 필요한 Case/구간/필드만 조회한다. 공통 query.py/research_query.py 등 기존 제한 조회 경로를 확인한다.
- 지표 method/fingerprint/provenance를 관리하고 계산값을 중복 영속하지 않는다. 실제 판단·체결·성과는 원본에 보존한다.

## 9. Reporting 및 게시

기존 Bokeh 공통 차트/adapter와 보고서 계약을 우선 재사용한다. Price/Actual Fills, Indicator/Alternative, Performance, Exposure, P&L, MDD, Annual/FFN 및 필요한 구간 분석을 공통 시간축에 배치한다. 적용되는 패널과 비교 분석은 연구 명세에 맞춘다. Primary/Compare, 실제 체결일·가격의 매수/매도 삼각형 및 툴팁을 유지한다. OHLC가 없으면 합성하지 않는다.

현재 main(c1118d9)의 optimized FULL renderer는 OHLC가 있으면 캔들을 기본으로 사용하고 Actual Fills의 Y축을 현재 X 표시 구간의 가격·활성 가격지표에 맞추는 명시적 범위 계산을 포함한다. 사용자 실제 UI 검증은 후속 Run에서 수행하기로 했다. 기존 HTML은 자동으로 재생성되지 않는다.

[Research Index](https://comus93.github.io/backtest-lab/)는 Run당 한 행, 상세 Dashboard는 논리적으로 Run과 1:1이다. 자산별 내부 HTML 분할 가능; report_manifest.json에 실제 공개 Case와 경로를 기록한다. Case 성과는 상세에서 분석하고 Index에 중복하지 않는다. 완료 Run의 원본과 공식 Baseline을 임의 변경하지 않는다. 게시/공식 승격은 별도 사용자 승인.

## 10. MCSVR OMP 실행 규약

- AgentDock MCSVR의 agentdock_context / workspace_context를 먼저 확인한다. 프로젝트 경로에서 Herdr의 기존 OMP 세션을 찾아 사용한다. ACP 세션으로 위임하지 않는다.
- `herdr workspace list`, `herdr agent list`, `herdr agent get <pane>`, `herdr agent read <pane>`으로 작업 상태를 확인한다. 승인된 과업은 `herdr agent prompt <pane> <instruction>`으로 전달하고 실제 접수 상태를 확인한다. 기존 세션에서 수행 중인 다른 작업을 방해하거나 중복 실행하지 않는다. pane ID와 모델 설정은 실행 시점에 확인한다.
- 위임은 승인된 명세 경로, 목적, 범위, 완료 기준, 금지사항 중심으로 간결하게 한다. 모델/role은 현재 환경을 확인하며 사용자가 요청하지 않은 모델 변경·승인 정책 변경·Codex saved reset은 하지 않는다.
- [Job Alert 운영 규약](https://github.com/comus93/llm_share/blob/main/job-alerting/protocol.md)을 따른다. Orchestrator가 동일 JOB_ALERT_ID로 완료/실패/사용자 판단 필요 블로커/승인 요청을 보고한다. 불필요한 시작/진행 알림 또는 별도 보고 체계를 만들지 않는다.
- Git은 기존 YOLO 운영 설정대로 자율적으로 사용한다. 임의의 Git 명령별 승인 규칙을 추가하지 않는다. Git 권한과 사용자 승인 범위는 별개이며 승인 없는 공식 승격/게시를 허용하지 않는다.

## 11. 참조 문서: 필요한 시점에 읽기

| 문서 | 언제 읽는가 |
|---|---|
| [AGENTS.md](../AGENTS.md) | 매 새 대화/개발 시작 시 최신 운영 규약 |
| [Core architecture](architecture.md), [Core specifications](specifications.md) | 책임 경계, 실제 전략 표현과 검증 계약 |
| [Run Output Contract](run-output-contract.md) | 프로파일·산출물·AI 조회·불변성 |
| [DB specifications](database/specifications.md) | FULL schema, SQL, 저장/복구 설계 |
| [Reporting Baseline V3](reporting/spec-reporting-baseline-v3.md), [Reporting specs](reporting/specifications.md), [Reporting architecture](reporting/architecture.md) | 보고서 변경/새 adapter 필요 시 |
| [Catalog / Pages](reporting/catalog-pages.md), [Automation](automation.md) | 실행·등록·게시 경로 확인 시 |
| [전략별 명세](strategies/), [living reports](strategies/reports/) | 기존 전략을 재사용하거나 이어갈 때만 |
| [Handover protocol](../ai-share/PROTOCOL.md), [세션 핸드오프](../ai-share/llm-to-llm.md) | 특정 진행 중 과제의 실제 인계가 필요한 경우 |

공식 FULL common baseline은 `gold_trend_research/r01/20261201-0002`이며 자세한 근거는 Run Output Contract §2.4에 있다. 공통 FULL Runner 활용 사례는 `gold_trend_research/r02/20261203-0001`이다. 이 Run은 기존 baseline을 대체하지 않는다. 두 전략의 과거 결과나 고정 자산 목록을 새 연구의 기본값으로 복제하지 않는다.

## 12. 읽은 뒤의 첫 응답

프레임워크를 이해했다는 짧은 확인과 사용자 아이디어를 논의할 준비가 되었음을 말한다. 프레임워크 설명을 장황하게 반복하거나 새 전략의 성격을 추측해 구현하지 않는다. 아직 결정되지 않은 전략 요건부터 사용자의 속도에 맞춰 논의한다.

공통 프레임워크나 운영 방식이 변경되면 기존 원본 명세를 먼저 갱신하고 이 문서의 요약 및 링크도 필요한 부분만 갱신한다. 특정 연구의 진행 현황은 해당 전략 명세/living report 또는 실제 핸드오프로 관리한다.
