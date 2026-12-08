# Backtest-Lab vNext: 전략 분류와 재사용 블록
날짜: 2026-12-08 KST. 사용자와 합의한 확장 방향 기록. 세부 경로와 EVENT 산출물 계약은 적용 설계안이며 구현/실행/게시 승인이 아니다. 기존 architecture, specifications, DB baseline 및 LITE/FULL 계약은 변경하지 않는다.

## 1. 전략 분류 (두 독립 축)
- Static: 투자 대상 종목을 실행 전에 확정한다. 현금 전환은 동적 선정이 아니다.
- Dynamic: 실행 중 후보군에서 투자 대상을 선정한다. Base universe(탐색 범위)와 선정된 투자 대상은 구분한다. 당시 상장/구성 정보만 사용한다.
- Exposure: 자산 또는 포트폴리오 목표 노출도/비중을 관리한다.
- Position: 투자 기회의 진입, 보유, 청산 수명과 상태를 관리한다. 주문 수량 또는 비율이라는 표현 방식으로 분류하지 않는다.
| | Exposure | Position |
| --- | --- | --- |
| Static | SE: GOLD 3LB 피라미딩, PSAR, ETF 배분 | SP: 고정 ETF 장중 진입·청산 |
| Dynamic | DE: 모멘텀 상위주 정기 배분, 시총 상위주 교체 | DP: 공시, 텔레그램 뉴스, 스크리닝 기반 진입·익절 |

기본 운용 단위에서 분류하며 복합 전략은 복수 단위 조합으로 설명한다. 분류는 메타데이터이며 클래스/엔진/프로파일을 강제하지 않는다. 기술 지표, 팩터, 공시, 뉴스는 구성 요소다.

## 2. 연구 모드와 프로파일
Signal/Event Study는 개별 신호 이후 반응을 조사한다. Portfolio Backtest는 자본, 주문, 체결, 회계 및 성과를 시뮬레이션한다. 두 모드는 전략 분류와 독립적이다.
LITE/FULL은 현행 저장 계약을 유지한다. EVENT는 이벤트/신호 연구의 별도 산출물 계약으로 신설하는 방향이며 현재 구현되지 않았다. DP 전용이 아니며 SE의 지표 신호에도 적용 가능하다. 실제 DP 포트폴리오 백테스트는 적합한 LITE/FULL 계약을 선택할 수 있다. 기존 Run 소급 재분류 금지.

## 3. Strategy Block Store 및 Blockset
Block은 검증된 실제 Python 함수/클래스/모듈로 독립 재사용 가치가 있는 단위다. 역할별 인터페이스는 대체 구현 또는 공통 계약이 필요한 경우에만 정의한다. 기존 구현 위치를 존중한다. Provider, Universe, Feature/Indicator, Signal, Screening, Filter, Capital, Entry, Exit, Execution, Storage, Analysis, Reporting 등은 탐색용 카테고리이며 빈 패키지나 클래스 계층을 선제 생성하지 않는다.
- 제안 위치: blocks/store.yaml (중앙 탐색 인덱스). id, category, description, module, callable, interface(해당 시), status, test/contract locator(해당 시). 실제 구현과 테스트 검증 후 등록; 계획은 전략 명세에 별도 관리한다. Store는 Python 구현체의 집합이고 store.yaml은 탐색 인덱스일 뿐이다. 미구현 블록을 사용 가능하다고 등록하지 않는다.
- 전략 revision YAML: 분류, 가설/명세, 사용하는 Block ID 목록, research mode/profile. Python에서 직접 import 및 호출. 단순 설정값 읽기는 허용하되 실행 파라미터의 이중 정의는 피한다.
- YAML 기반 객체 생성, 자동 연결, Composer, DSL, decorator 자동 등록, 플러그인 엔진은 범위 밖.
- Python 및 테스트가 블록 동작의 기준, 기존 revision Markdown은 전략 서술/의도, YAML은 정형 명세와 참조, Run manifest는 실제 실행값과 코드/입력 provenance 기준. 불일치 시 실행 완료 처리하지 않는다.
- 신규 연구 전 Store 검색, 적합한 블록 재사용/호환 확장, 필요한 신규 블록만 개발/테스트/등록. 과거 전략 이전 및 일괄 등록 불필요.

## 4. 프레임워크 경계
기존 Strategy → Runtime → Portfolio, FFN, read-only Reporting, FULL baseline, Run ID/Revision/불변 archive는 보존한다. 외부 데이터 공급자와 이벤트 연구는 독립 모듈로 추가하고 기존 core에 API 의존성을 넣지 않는다. 이벤트 데이터와 가격 데이터는 provider-neutral 계약으로 분리. 공시 데이터와 공시 신호 해석은 별도 책임이다.
신규 연구는 기존 실행/검증/게시 기능을 필요한 만큼 활용한다. 기존 Runtime은 dense price matrix, 즉시 체결, 결측 불허 등의 제한이 있다. 향후 동적 포지션 실행은 실제 요구가 확인될 때 설계한다. Event Study에 회계/FFN을 강제하지 않는다.
Toss Provider는 기존 가격 전략 및 분봉 전략에도 재사용 가능한 공통 블록이다. 공시 공급자는 KIND `krx-kind-data-api` 0.1.0 (commit `aa03c840b700e21de5cf185ea8cb45cb7c46ba80`)을 채택하고 DART는 보류한다. KIND 라이브러리는 공식 API가 아니라 HTTP/HTML 접근 라이브러리다. 외부 의존성은 선택적 extras와 독립 환경으로 격리한다.

## 5. 설계와 실행 책임
GPT/사용자는 투자 가설, 자료원 및 접근권한, 전략/공통 모듈 경계, 연구 정책과 수용 기준을 확정한다. OMP Orchestrator는 승인된 범위에서 코드 조사, 상세 기술 계획, 구현, 테스트, 데이터 수집 및 Run 검증을 담당한다. 사용자 결정이 필요한 사항은 임의 대체하지 않는다. OMP Orchestrator는 rules.md의 Job Alert 규약을 참조한다.

## 6. 최초 적용
[투자경고 지정예고 r01 적용 설계](strategies/20261208-warning_preview_momentum-r01.md). 이번에는 자료원 PoC → 필요한 블록/계약만 구현 → 이벤트 연구. 포트폴리오 실행 엔진, 전체 시장 스캐너, 범용 lifecycle, 기존 FULL/LITE 이관은 보류. 별도 레포로 분리하지 않는다.

## 변경 이력
- 2026-12-08: Block Registry 명칭을 Strategy Block Store로 변경. 실행 자산과 탐색 인덱스 구분 및 GPT/사용자–OMP 책임 경계 명시. 기존 코드/운영 계약 변경 없음.
