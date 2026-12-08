# Warning Preview Momentum r01 — OMP 실행 계획 및 Task List
2026-12-08 KST | SDD: [r01](20261208-warning_preview_momentum-r01.md) | [vNext](../architecture-vnext.md)
상태: P0 완료, P1 코드·계약 acceptance 후 P2 순차 승인. 전기간 데이터 coverage와 KIND 이용조건 확인은 별도 gate로 P2 개발을 막지 않는다. P3 및 공식 Run/Catalog/Pages 게시 금지.
## 환경 / 실행 안전
MCSVR, 최신 origin/main 기반 새 worktree/branch (예: feat/warning-preview-event-r01). 기존 main dirty 및 intraday worktree 6cfb81b 보존; reset/stash/clean/전체 merge 금지. 먼저 git fetch origin, git status --short, git worktree list, git log -1 확인; 새 worktree는 승인 후 git worktree add -b feat/warning-preview-event-r01 <새 경로> origin/main (충돌 시 새 이름 제안). 기존 checkout을 덮어쓰지 않는다. 기존 AGENTS 및 관련 doc/architecture.md, doc/specifications.md, doc/run-output-contract.md, vNext와 SDD를 읽고 현재 계약을 우선 보존한다.
인증 준비 H01/H02 완료: Windows User 환경 변수 TOSS_CLIENT_ID, TOSS_CLIENT_SECRET, DART_API_KEY. 기존 프로세스에는 미상속이므로 PowerShell [Environment]::GetEnvironmentVariable(name,'User') 또는 기존 credential helper 사용; child process 환경 내부 주입 허용. 키 출력/명령 인자/로그/commit 금지. 기존 TossClient 인증/2020·2026 일봉 표본 성공, DART direct I003 498건 status 000. 원본 API 호출 및 조회만 허용, 주문 금지. OMP Orchestrator는 rules.md의 Job Alert 규약을 참조한다.
## Task List / 의존 관계
- [x] H01 GPT: Toss 인증/일봉 및 기존 모듈 조사. 증거: SDD pre-flight.
- [x] H02 GPT: DART 인증. 증거: SDD pre-flight.
- [x] P0-01~04: 기존 코드 및 PoC 조사 완료. KIND validation summary의 최근 220건과 2020년 1월 49건이 기존 KIND 기준과 전수 일치하고 원문 269건 확보. 독립적인 전체 시장 완전성 증명은 아님.
- [x] H03/H04 자료원·실행 범위 결정: KIND `krx-kind-data-api` 0.1.0 / `aa03c840b700e21de5cf185ea8cb45cb7c46ba80` 채택, DART 보류. KIND는 공식 API가 아닌 HTTP/HTML 라이브러리. P1/P2 승인 및 P3 별도.
- [x] P1-01: Toss client/reader의 전략 역의존 제거, 1m 호환 및 1d/KST/cursor fixture 검증.
- [x] P1-02: 1m과 분리된 1d cache, atomic write, coverage/hash/재개 및 누락 fixture 검증. 실제 전기간 coverage는 별도 보류.
- [x] P1-03: KIND provider의 공통 limiter, 월별 검색·대사·dedup·원문, 증분 cache 및 명시적 security resolution을 기존 증거와 fixture로 검증. 전체 기간 신규 수집은 별도 보류.
- [x] P1-04: 검증된 provider와 storage callable을 `blocks/store.yaml`에 등록. 선택적 extras는 별도 환경에 설치.
- [x] P2-01: 공급자 중립 Event Study 및 독립 fixture. D+1은 다음 세션 진입일 종가, D+N은 진입일 포함 N번째 세션 종가다. 비용·세금·중복·누락·정지·체결 불확실·중도절단을 분리한다.
- [x] P2-02: EVENT 로컬 산출물·검증·읽기 전용 report adapter와 bounded SQLite 조회, synthetic E2E 및 기존 P0 가격 표본 smoke. 기존 LITE/FULL/Catalog 변경이나 실제 r01 실증은 없다.
- [ ] P3-01 OMP: 전략 고유 필터/명세/YAML/runner. 별도 승인 전 금지.
- [ ] P3-02 OMP: 고정 입력 r01 실증과 성과 평가. 별도 승인 전 금지.
- [ ] H05 GPT+사용자: 투자 타당성 검토.
- [ ] P4/P5: 별도 승인 후 Catalog/Pages, 실제 포트폴리오 전략. 현재 범위 밖.
## 실행/검증 명령
기존 intraday worktree에서 .venv/Scripts/python.exe와 PYTHONPATH=src를 사용한 GPT 호출은 성공. main .venv에는 pyarrow 미설치. 새 worktree의 환경을 확인하고 승인된 extras로 별도 venv 구성; 기존 venv 변경 금지. 현재 프로젝트의 Python>=3.11/pytest 기준. 신규 구현 초기 전체 테스트는 uv run --extra dev pytest -q (설치된 의존성과 실제 CLI에 맞춰 명령 명시), 이후 변경 범위만. Toss 재활용 테스트 경로 tests/market_data/toss, 전략 테스트 tests/strategies/warning_preview_momentum/test_r01.py. 신규 test path/runner CLI는 구현 전 확정해 문서화한다. P0는 production code/pyproject 변경 없이 소량 조사만; 로컬 증거 파일에 raw 공시 및 가격을 제한 보관, Git에는 승인된 요약만. API 키와 raw 데이터 출력 금지; 기존 AI bounded SQL 규칙 유지.
## 실행 승인 범위
P1 코드·계약 수용기준 통과 후 P2를 이어 수행한다. KIND 이용조건 확인은 GPT/사용자 책임이며 전기간 신규 KIND 수집은 확인까지 보류한다. 기존 P0 공시 269건과 가격 표본, synthetic fixture는 개발과 검증에 사용한다. P3와 공식 Run/Catalog/Pages 게시, push는 별도 승인 전 금지. 기존 worktree, stock.db, 1m cache 및 archive를 보존한다.

### 2026-12-08 기존 P0 승인 (이력; 위 최신 승인이 우선)
P0 최근 공시 표본은 2026-09-01~2026-12-07 양 끝 포함, 과거 표본은 2020년 1월이었다. 당시 P1~P3는 별도 승인 대상이었다. Toss provider 및 cache 검증 후 Block Store 등록은 P1 필수 수용 기준이다.

### P1 코드 acceptance와 전기간 coverage 분리
목표는 2020-01-01~2026-11-30 대상 공시와 해당 보통주의 D-20~D+20 거래일 가격이다. 보통주 여부가 불명확하거나 우선주인 건은 별도 기록하고 제외하며 상폐 404와 누락은 보존한다. 전 시장 가격을 일괄 수집하거나 source를 자동 혼합하지 않는다. 기존 P0 자료의 provenance를 검증한다.

KIND 이용조건 확인은 GPT/사용자에게 이관되었고 OMP는 추가 조사하지 않는다. 공식 대량수집 허용 여부는 미확정이며 라이브러리 권고 50 req/min은 KRX 허가가 아니다. 전기간 신규 KIND 수집과 coverage 확보는 별도 보류 상태다. 기존 269건과 확보된 가격 표본 및 synthetic fixture를 이용한 P1 코드·계약 acceptance 후 P2 개발을 진행한다.

기존 가격 표본: `C:/Users/comus/.agentdock/tmp/p0-03-toss-poc/`의 `evidence.json`, `recent_qualifying.json`, `coverage.json`. 표본의 가격 basis 및 calendar coverage는 각각의 증거에서 확인하고 연구 전체 coverage로 일반화하지 않는다.

기준 commit `4acb546e7d5577cb361e65ac51fef1c46e17367f`를 별도 임시 디렉터리에 추출해 `tests/full_archive/test_indicator_methods.py`의 두 실패 테스트를 실행한 결과 모두 동일하게 실패했다. registry의 `sma50_deviation` 추가와 오래된 2개 지표 기대값의 불일치이며 이번 P1/P2에서는 FULL 코드를 변경하지 않는다.

P1 코드·계약 gate: `uv run --no-sync pytest -q tests/market_data/kind tests/market_data/toss` 113 passed. 오프라인 기존 증거 대사는 84페이지, 8,274 목록 행에서 269건 일치 및 269개 원문 hash 일치; 목록 원문 증거의 기록 hash는 CRLF→LF 정규화 후 일치한다. 과거 종목의 시점별 보통주 신원과 독립적인 시장 전체 완전성은 미확인이다.

P2 제한: 현물 일봉의 고가/저가 순서 및 상·하한가 실제 체결은 확인할 수 없다. CI는 일반 정규 근사이며 중첩 이벤트는 표시하지만 군집 의존성을 보정하지 않는다. 기존 P0 실데이터 smoke는 제한된 표본의 동작 검증이며 과거 보통주 신원이나 전기간 연구 coverage를 확정하지 않는다. 전체 기간 신규 KIND 수집은 GPT/사용자의 이용조건 확인까지 보류한다.
