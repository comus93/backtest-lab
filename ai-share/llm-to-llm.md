# Session Handover

created_at: 2026-11-29T10:52:28+09:00

## Current State

Repository: comus93/backtest-lab. Research focus is now Momentum Trend
(continuous price-linked allocation), not binary indicator optimization.
Keep existing strategy ID gold_trend_research and revision r01.
Read [current living report](../doc/strategies/reports/gold_trend_research.md)
and [r01 specification](../doc/strategies/20261127-gold-trend-research-r01.md)
before continuing; they contain the actual sensitivity tables, weak
episodes, constraints and open questions. Read AGENTS.md for workflow.
Official result: [20261129-0003](../runs/gold_trend_research/r01/20261129-0003/monthly_candidates/),
mode monthly_candidates, source r01.py, same frozen expanded 20261128-0002.
[Dashboard](https://comus93.github.io/backtest-lab/research/gold_trend_research/),
monthly candidates and fixed 80/20 published; mobile gutter patch cfaddc3
published successfully (physical mobile not tested).

## Decisions

Initial 60%, monthly first trading Close, previous target + k times
simple return between consecutive rebalance closes, clipped 0-100%.
Actual/target weights separate. Retain 2/2, 2/1.5, 2.5/2 (up/down);
use 2.5/2 for detailed weakness research. GLD/SPY/SLV independent.
2.5/2 CAGR 10.93/11.70/9.15%, MDD -26.84/-31.25/-48.76%.
Increasing k_up with k_down fixed improved CAGR and generally increased
exposure on these assets. Increasing k_down reduced drawdown but can
drain exposure and miss rebounds; at fixed up=2, GLD/SLV CAGR peak at
down=1.5 while SPY CAGR declines as down increases. Higher upside
sensitivity is not proof of timing skill; exposure differs and data
are in-sample. Favor cross-asset consistency, not an optimized pair.

## Open Issues

Main weakness is monthly observation: GLD/SLV Jan 30 2026 losses
-10.27/-28.54% at 100% weight; positive Feb/Mar sampled returns keep
100% through March despite the crash. SPY March 2020 defense too late;
April rebound partly missed. SLV 2020-22 allocation whipsaw produces
larger loss than underlying. High target >=90% intervals have >=10%
within-interval Close drawdown in GLD 3/72, SPY 4/88, SLV 15/44.
No additional defense or leverage rule chosen, implemented or tested.

## Next

Discuss downside overlay design including timely detection and
re-entry; then independently research leverage in high-target / low-cash
regimes (90% is only an example). Agree exact rules with user before
implementation or execution. Small backend sensitivity experiments
first, no report per case; formal agreed candidates through GitHub
Actions and canonical reporting. Do not overwrite archived runs,
change strategy ID/revision, introduce GitHub issue task management
or assume a new strategy parameter is approved. Read raw CSVs when
needed; the living report is the research context, not a replacement
for raw evidence.
