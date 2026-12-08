# Warning Preview Momentum r01 — 적용 설계
2026-12-08 KST | Strategy ID: warning_preview_momentum | Revision: r01
상태: 설계 및 데이터 확보 검증 대기. 구현, 실행, 게시, OMP 위임 승인 아님.
상위 방향: [vNext](../architecture-vnext.md).

## 연구 질문
가격 상승에 의한 [투자주의]투자경고종목 지정예고 이후 실제 다음 거래일 시가 기준 추가 수익률 및 승률이 유의미한가? DP 유형의 투자 전략 후보이며 r01은 Event Study만 수행한다. 신규 EVENT 계약 적용 예정; 현행 LITE/FULL로 위장 등록하지 않는다. KOSPI/KOSDAQ 보통주, 3/5/15거래일 급등 유형을 공시 원문 기준 분류(시기별 실제 규정/복수 요건 보존). 불건전 거래 단독 유형 제외. B/C 비교군 제외. 2020~2026년은 목표 기간, 실제 커버리지 확인 후 확정. 공시일 전후 20거래일 관찰, 다음 거래일 시가 진입 참조, D+1/2/3/5/10/20 종가 수익률(진입일=D+1), MFE/MAE, 고점 도달일, 평균/중앙값/승률/분포/신뢰구간 및 표본수. 매도세/편도 0.05%와 체결 제한 가정 명시. 실제 포트폴리오 거래로 해석 금지. 실제 경고 전환/정지 여부는 자료 확보 시 별도 집계.

## Phase 0: 공시/가격 PoC
MCSVR에서 dart-fss/OpenDART I003(시장조치/안내)을 최근 완결 1개월(2026-11) 전 시장 대상으로 페이지 전체 조회. 제목 정규화 및 원문 사유 분류, KIND 동일 기간 목록과 공시별 대사(누락/추가/정정/시각), 과거 2020 표본 확인. 실제 API 키는 환경 변수/기존 보안 저장 방식 사용; Git 금지. DART가 날짜만 제공할 경우 정확한 발표시각을 조작하지 말고 precision=date 기록, 보수적 다음 세션 접근 가능 가정 명시. 누락 또는 원문 부족이면 KIND 공급자로 대체 검토, 데이터 소스 혼용/기간 단축 자동 금지.
Toss 공식 API에서 표본 이벤트의 OHLCV 일봉 및 필요 시 분봉, 페이지네이션, 시간대, 종목 매핑, 조정 가격 여부, 거래정지/상폐 종목, 오래된 기간 조회 가능성 확인. 기존 stock.db 업데이트나 변경 금지. 본 레포 main에서 공통 Toss 구현 미확인; 이전 장중 연구 로컬 코드 존재 여부 확인 후 재사용 가능성 판단. PoC는 소량 표본/coverage 보고, 전 기간 수집이나 구현 착수 아님.

## 최소 통합 범위
| 구분 | 기능 | 현재 구조와 조화 |
| --- | --- | --- |
| 신규 | 공통 Toss 가격 provider | providers/toss.py 제안; long-form 종목별 OHLCV 및 coverage, 필요 시 기존 data.py dense 어댑터는 별도 |
| 신규 | dart-fss 공시 provider | providers/dart.py 제안; API 구현 격리, source ID/title/date/time precision/raw body/URL |
| 신규 | 외부 입력 캐시 및 event model/store | Parquet/DuckDB 제안; 기존 stock.db 및 Run DB와 분리, 로컬 경로/ignore 확정 필요 |
| 신규 | Event Study | analysis/event_study.py 제안; 공급자와 무관한 이벤트/가격/달력 입력 및 horizon별 결과 |
| 신규 | 전략별 공시 필터/분류 및 연구 runner | strategies/warning_preview_momentum/r01.py; 특별 규칙은 전략에 유지, 재사용 입증 전 공통 블록으로 승격하지 않음 |
| 확장 | registry + revision YAML | 중앙 인덱스/정형 명세; Python import 직접 사용 |
| 확장 | EVENT 산출물/검증/게시 어댑터 | 기존 Run Output Contract/Catalog가 LITE/FULL 전용이므로 별도 계약 승인 전 공식 등록/게시 금지 |
| 기존 활용 | Run ID/Revision, provenance, 검증 형식, reporting primitives | 기존 경로/원칙 활용, 실제 helper 호환성 확인 |
| 비적용 | core.Runtime, Portfolio, FFN, FULL writer/accounting validator | r01은 자금 배분/체결 회계 연구 아님 |

## 최소 데이터 계약
공시 원문 및 정규화 이벤트를 분리하고 source+source_id 및 이벤트 대상 식별자로 중복을 관리한다. symbol, market, event_type, published_at(가능 시), published_date, time_precision, available_at 또는 명시적 conservative timing policy, effective_date, title, payload, source_url. 정정/취소 이력 보존. 가격은 symbol/session/interval/timestamp/OHLCV/price_basis/source 및 수집 coverage. 거래일은 실제 거래소 세션 기준, 종목 관측 행 수로 대체 금지. 날짜/종목 누락 및 거래정지를 숨기지 않는다. 증분 캐시 키/수집 범위/원본 해시/재시도 상태 기록. 분석은 고정된 입력 snapshot을 읽는다. 캐시 경로는 MCSVR 외부 입력 데이터 위치로 확정 후 Git 제외.
상한가 고정 매수·하한가 고정 매도 등 일봉만으로 확정 불가한 경우 보수적 제외/미확인 상태 기록 및 민감도 분석. 상폐/정지/관측 종료 이벤트를 임의 삭제하거나 대체 수익률로 채우지 않는다. horizon마다 valid/invalid/censored 건수 및 사유를 보고. 반복/중첩 이벤트는 식별하고 종목/시점 의존성 고려(신뢰구간 방법 명시).
 
## EVENT 산출물 계약 초안
runs/<strategy_id>/<revision>/<run_id>/ 아래 기존 ID 및 불변성 규칙 유지. research/manifest.json, verification.json, summary.csv(이벤트 집계 전용), horizon_summary.csv, coverage.csv, events.parquet, event_returns.parquet 및 검증된 입력 snapshot/locator/hash. 실제 데이터 규모에 따라 로컬 원본 및 승인된 Git 요약만 보존. 분석 AI는 기존 SQL/SQLite bounded query 원칙을 준수(Parquet를 결정적으로 조회용 SQLite로 변환하는 기존 방식에 준함; DuckDB는 수집/계산 내부 도구). 포트폴리오 CAGR/Sharpe/MDD 생성 금지. EVENT summary를 기존 LITE case summary로 위장하지 않음. Catalog 및 Pages는 명시적 EVENT 지원 테스트 및 사용자 승인 이후에만 연결. 최초 연구는 로컬 검증/HTML로 충분하며 공식 publication 별도 Gate.
검증: 독립 synthetic fixture, 시점/거래일/가격 정합성, coverage reconciliation, 표본 수·수익률 산식, 재현성, 입력 해시, 기존 LITE/FULL 회귀 영향 범위. 실제 API 호출 실패/누락은 blocked 또는 명시적 제한으로 보고.

## 구현 순서와 범위 제한
0. dart-fss/Toss PoC 및 증거 보고
1. 자료원 결정 후 최소 provider/cache/event schema와 Registry/Blockset 규약 확정
2. 독립 Event Study 및 테스트, r01 전략 명세/YAML 및 runner
3. 고정 입력으로 r01 실행, 검증 및 결과 평가
4. 필요 시 EVENT Catalog/Pages 통합 승인 및 검증
5. 투자 타당성 입증 시 별도 포트폴리오 실행 연구
범용 Composer, 신규 Runtime, 포지션 lifecycle, 전체 시장 스크리너, 기존 전략 이전, FULL baseline 변경은 금지. 실제 구현은 별도 사용자 승인 후 수행한다.
