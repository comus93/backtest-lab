# backtest-lab

LLM이 자연어 투자 아이디어를 자유로운 Python 전략 코드로 구현하고, 이를 작고 예측 가능한 런타임에서 백테스트하기 위한 경량 연구 프로젝트다.

## Research Index

[연구 대시보드 및 전체 연구 목록](https://comus93.github.io/backtest-lab/)

## Goal

- Strategy는 자유로운 Python 코드로 작성한다.
- Runtime은 시간 진행, 체결, fee/slippage, Fill 생성과 성과 시계열 생성을 담당한다.
- Portfolio는 cash와 종목별 aggregate position의 현재 회계 상태를 관리한다.
- Runtime이 만든 performance series를 `ffn`으로 분석한다.
- 흔한 포트폴리오 전략은 단순하게 처리하고, 특이 전략은 전략별 추가 코드/상태로 구현할 수 있게 한다.

```text
Strategy
   ↓
Runtime
   ↓
Portfolio

Runtime
 ├─ fills
 └─ performance series
          ↓
         FFN
```

## Design stance

- 과도한 Strategy/Signal/Indicator 추상화를 만들지 않는다.
- 특이 전략 하나를 위해 Core 데이터 모델을 확장하지 않는다.
- Strategy는 엔진이 제공하는 최소 실행 기능 위에서 일반 Python/pandas/numpy 코드를 자유롭게 사용할 수 있어야 한다.
- `bt`는 dependency가 아니라 design reference다. 특히 portfolio accounting, external flow, performance series, `ffn` 연계에 관한 선택을 참고한다.
- `ffn`은 성과 분석을 담당한다.

## Documents

- [`doc/llm-welcome-pack.md`](doc/llm-welcome-pack.md): 새 LLM 전략 대화창용 onboarding
- [`doc/architecture.md`](doc/architecture.md): 구조와 R&R
- [`doc/specifications.md`](doc/specifications.md): core 기능 및 검증 요구사항
- [`doc/run-output-contract.md`](doc/run-output-contract.md): LITE/FULL Run 프로파일, CSV/SQLite archive, 연구 산출물, 검증 및 AI 컨텍스트 규약
- [`doc/strategies/`](doc/strategies/): revision별 전략 명세와 전략 연구 리포트
- [`doc/open-issues.md`](doc/open-issues.md): 보류 중인 설계 이슈
- [`AGENTS.md`](AGENTS.md): 개발 및 전략 관리 운영 규칙
