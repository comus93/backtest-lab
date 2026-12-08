# Warning Preview Momentum r01 — OMP 실행 계획 및 Task List
2026-12-08 KST | SDD: [r01](20261208-warning_preview_momentum-r01.md) | [vNext](../architecture-vnext.md)
상태: 사용자 P0 실행 승인 완료. 승인 대상은 P0만이며 H03/H04 이후 P1~P3 실행 범위를 확정한다. 이 문서는 기술 계획/작업 목록이며 별도 런타임 설정이나 실행 명령이 아니다.
## 환경 / 실행 안전
MCSVR, 최신 origin/main 기반 새 worktree/branch (예: feat/warning-preview-event-r01). 기존 main dirty 및 intraday worktree 6cfb81b 보존; reset/stash/clean/전체 merge 금지. 먼저 git fetch origin, git status --short, git worktree list, git log -1 확인; 새 worktree는 승인 후 git worktree add -b feat/warning-preview-event-r01 <새 경로> origin/main (충돌 시 새 이름 제안). 기존 checkout을 덮어쓰지 않는다. 기존 AGENTS 및 관련 doc/architecture.md, doc/specifications.md, doc/run-output-contract.md, vNext와 SDD를 읽고 현재 계약을 우선 보존한다.
인증 준비 H01/H02 완료: Windows User 환경 변수 TOSS_CLIENT_ID, TOSS_CLIENT_SECRET, DART_API_KEY. 기존 프로세스에는 미상속이므로 PowerShell [Environment]::GetEnvironmentVariable(name,'User') 또는 기존 credential helper 사용; child process 환경 내부 주입 허용. 키 출력/명령 인자/로그/commit 금지. 기존 TossClient 인증/2020·2026 일봉 표본 성공, DART direct I003 498건 status 000. 원본 API 호출 및 조회만 허용, 주문 금지. OMP Orchestrator는 rules.md의 Job Alert 규약을 참조한다.
## Task List / 의존 관계
- [x] H01 GPT: Toss 인증/일봉 및 기존 모듈 조사. 증거: SDD pre-flight.
- [x] H02 GPT: DART 인증. 증거: SDD pre-flight.
- [ ] P0-01 OMP: clean worktree 및 환경 조사, 기존 Toss 코드/테스트를 git show 6cfb81b:<path>로 확인, dependency/lock/venv 확인. Acceptance: baseline HEAD, dirty 보호, 기존 테스트/캐시 경로 및 재활용 mapping 보고. 신규 공통 코드 미작성.
- [ ] P0-02 OMP: dart-fss isolated 환경/소량 조회 (라이브러리 설치는 프로젝트 의존성 변경 없이 격리 환경에 한함, 공식 repo 버전 및 API 호출 방식 기록). I003 2026-09-01~2026-12-07 전체 페이지, 2020년 1월 표본; 제목 및 원문 분류, KIND 동일 기간 개별 공시 대사, 누락/정정/발표시각/종목 ID 포함. Acceptance: 전체 모집단·대상 건수와 매칭/누락/미확인 수 대사, source ID/원문 locator, 원인별 표본. 비밀 미출력. DART 불충분 시 block 또는 대체안 보고, 자동 fallback 금지.
- [ ] P0-03 OMP: 기존 intraday .venv 및 TossClient 읽기 전용 활용, P0-02 대상 소량의 최근/2020년 1월 표본(가능 시 상폐·거래정지 포함) 일봉 조회, before 경계/nextBefore 중복, 조정 여부/거래일/종목 mapping 검증. Acceptance: 요청 기간/실제 범위/누락/에러/가격 basis 표, 표본 제한 명시. 기존 1m 캐시 수정 금지. P0-02 결과 대기 중 P0-01 등 독립 작업 가능.
- [ ] P0-04 OMP: P0 결과 통합, GPT 검토용 bounded summary 및 근거 locator; H03/H04 gate에서 종료. 실제 자료원 판정이나 대량 수집은 하지 않는다. Acceptance: 모든 증거, blocker/선택지/권고, 다음 단계 변경 범위 보고.
- [ ] H03/H04 GPT+사용자: DART/KIND 선택, 기간/coverage/price basis/시각/세금/체결 가정, cache root 및 EVENT schema 승인. P1~P3 별도 실행 승인.
- [ ] P1-01 OMP: 승인 후 기존 market_data/toss/client.py의 transport, credential, pagination 재사용. IntradayBar/IntradayDataError 역의존을 provider-neutral 모델로 최소 분리, 기존 import 호환 유지. 기존 branch 전체 merge 금지. 테스트: 기존 client fixtures와 1d/KST/cursor/경계 중복 fixture. Acceptance: 1m 동작 보존, 1d normalized OHLCV, no strategy import. 실제 파일은 기술 조사 후 확정.
- [ ] P1-02 OMP: 기존 loader/reader의 1m 증분 저장 원칙을 재사용하여 별도 1d partition 및 coverage/hash/atomic write 지원. 기존 root D:/WORKSPACE/DB/market-data 후보, H04 확정 경로 사용. 1m 기존 캐시 불변. 테스트: 중복 수집, missing days, 실패 복구, hash, interval 분리, adjusted basis 분리.
- [ ] P1-03 OMP: dart-fss provider(또는 H03 승인 공급자), 공시 raw/normalized event cache; provider-neutral event data contract, 날짜만 제공 시 precision=date 및 conservative availability. 정정/중복, pagination/실패 상태 테스트. 판단 로직은 전략에 둔다.
- [ ] P1-04 OMP: blocks/store.yaml에 실제 검증된 callable/module/contract/test locator만 등록; 기존 재사용 모듈의 import 경로 존중. YAML은 탐색 인덱스, 실행 엔진 없음. 필요한 신규 extras는 승인 범위에서만 추가. 
- [ ] P2-01 OMP: analysis/event_study.py 공통 함수; event/price/calendar snapshot → horizon별 row/통계. 독립 fixture로 next session open, D+1 close, 비용, MFE/MAE, invalid/censored, 다중 이벤트, 휴일/정지/누락 검증. 가격 basis와 실제 거래일 기준, 미래정보 금지.
- [ ] P2-02 OMP: 승인된 EVENT local output/verification 및 reporting adapter, 기존 run ID/staging/finalization helper 검토·호환 부분 재사용; 기존 LITE/FULL schema/validator/catalog 변경 금지. output grain/coverage/hash 검증, synthetic end-to-end. Portfolio CAGR/Sharpe/MDD 미생성. Catalog/Pages 미등록.
- [ ] P3-01 OMP: strategies/warning_preview_momentum/r01.py 및 r01.yaml, STRATEGY_ID/REVISION, strategy-specific filter/원문 사유/제외 기준, 직접 Python import/call. 테스트: 독립 필터 fixture(가격 상승, 혼합, 불건전 단독, 실제 경고, 정정/중복). YAML은 명세/사용 블록 목록.
- [ ] P3-02 OMP: 승인된 전 기간 수집 및 snapshot freeze, r01 실행, horizon별 유효/무효/중도절단 대사, 비용 가정/coverage/분포/승률/평균·중앙값/CI 및 로컬 HTML 생성; 보고는 검증 산출물에서 계산 없이 표시. 검증 통과 후 원본 불변 확정, 게시 금지.
- [ ] H05 GPT+사용자: 투자 타당성 검토.
- [ ] P4/P5: 별도 승인 후 Catalog/Pages, 실제 포트폴리오 전략. 현재 범위 밖.
## 실행/검증 명령
기존 intraday worktree에서 .venv/Scripts/python.exe와 PYTHONPATH=src를 사용한 GPT 호출은 성공. main .venv에는 pyarrow 미설치. 새 worktree의 환경을 확인하고 승인된 extras로 별도 venv 구성; 기존 venv 변경 금지. 현재 프로젝트의 Python>=3.11/pytest 기준. 신규 구현 초기 전체 테스트는 uv run --extra dev pytest -q (설치된 의존성과 실제 CLI에 맞춰 명령 명시), 이후 변경 범위만. Toss 재활용 테스트 경로 tests/market_data/toss, 전략 테스트 tests/strategies/warning_preview_momentum/test_r01.py. 신규 test path/runner CLI는 구현 전 확정해 문서화한다. P0는 production code/pyproject 변경 없이 소량 조사만; 로컬 증거 파일에 raw 공시 및 가격을 제한 보관, Git에는 승인된 요약만. API 키와 raw 데이터 출력 금지; 기존 AI bounded SQL 규칙 유지.
## 실행 승인 범위
P0 완료 후 H03/H04 판단 전에는 P1~P3 진행하지 않는다. P1~P3는 별도 승인 이후 각 task acceptance 충족 시 연속 진행하고 계약 변경/blocked/사용자 승인 필요 상태에서만 중단. 범용 Runtime, Composer, DSL, 전체 시장 스캐너, 기존 전략 이관, stock.db 수정 금지. 상세 파일 위치/함수 시그니처는 승인된 경계 안에서 OMP가 결정하되 변경 근거를 보고한다.

### 2026-12-08 사용자 승인 및 위임
P0 최근 공시 표본은 2026-09-01~2026-12-07 양 끝 포함, 과거 표본은 2020년 1월. OpenDART 전 시장 검색의 최대 3개월 제약에 맞춰 2026-09-01~11-30 및 12-01~12-07로 분리하고 페이지 전체를 수집·중복 대사한다. 본 연구 목표 공시 기간 2020-01-01~2026-11-30, 미완료 horizon은 censored. P0 실행 승인; P1~P3 및 대량 수집은 H03/H04 검토 이후 별도 승인. Toss 기존 모듈은 Strategy Block Store 정식 등록이 필수인 P1 수용 기준: provider.price.toss 및 재사용 가능한 cache 구현을 blocks/store.yaml에 실제 callable/module/test/contract locator와 함께 등록. 전략 역의존 제거 및 기존 1m 호환·1d 검증 후 등록하며 P0에는 실제 구현/등록하지 않는다. OMP는 doc/architecture-vnext.md를 필수 참조하고 블록 카테고리/역할별 인터페이스/2×2 분류/직접 Python import/YAML 비실행 명세/기존 Runtime 보존을 따른다.
