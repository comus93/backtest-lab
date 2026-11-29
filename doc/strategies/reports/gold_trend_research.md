# Momentum Trend Research - Living Report

- Strategy ID: `gold_trend_research` (existing internal ID retained)
- Revision: `r01`
- Updated: 2026-11-29
- Status: active research; three monthly allocation candidates implemented, baseline for next discussion is 2.5/2.
- Specification: [r01](../20261127-gold-trend-research-r01.md)
- [Official candidate run](../../../runs/gold_trend_research/r01/20261129-0003/monthly_candidates/) (commit 6c8d3b9)
- [Trend Research dashboard](https://comus93.github.io/backtest-lab/research/gold_trend_research/)

## Current research objective

The focus has shifted from selecting binary SMA/Line Break timing rules to
price-linked, continuous exposure control (working research name Momentum Trend).
Prior timing rules are controls, not the primary research direction. Favor
cross-asset consistency over the best fitted result for any single asset.
Three independent GLD/SPY/SLV experiments, not a combined portfolio.
Static rebalancing restores a constant asset weight (counter-trend trading
mechanics); Momentum Trend intentionally increases target weight on gains
and decreases it on losses. Neither requires an explicit price forecast;
the latter assumes continuation implicitly, not proof of predictability.

## Confirmed base rule

At first active Close, target weight = 0.60 (user-selected starting point,
not fitted from future price bands). Each later first trading Close of the
calendar month: r = P_t / P_previous_rebalance - 1; k = k_up if r >= 0 else
k_down; target = clip(previous target + k*r, 0, 1).
Trade the difference between target quantity (pre-fee NAV * target / price)
and actual position; Runtime handles costs and cash constraints. Maintain
previous reference price even at 0% and 100% so reversal can change exposure.
Use prior target, not drifted actual weight. Actual weight drifts between
rebalances. Simple return accumulation is deliberately retained; round trips
in price need not restore weight, and clipping makes the path dependent.
No daily stop, leverage, inverse, log-return correction or extra filter yet.
Frozen adjusted daily OHLC from expanded run 20261128-0002, active
2016-11-21 through 2026-11-20 inclusive, USD 1m per asset/case, fractional
shares, 0.015% fee each side, no slippage/cash yield/external flows/forced exit.
Same-close signal/execution for monthly strategies is a modeling assumption;
legacy timing controls use confirmed signal then next eligible Close.

## Evidence: evolution and sensitivity

The static 80/20 comparison was first explored on GLD, then SPY/SLV.
Fixed 80/20 did not beat Buy & Hold CAGR on any asset; it reduced MDD.
Compared with an initial 80/20 allocation never rebalanced, monthly rebalancing
reduced CAGR on GLD/SPY and increased it on SLV. Do not confuse cash opportunity
cost or the nonnegative log-return diversification term with evidence of
mean reversion. The static portfolio is a benchmark, not a timing signal.

Official k=1/1 run: 20261129-0002, mode monthly_trend. The later
in-memory exploratory sensitivity grid used the same Runtime, inputs,
fees and initial 60%; no per-combination Pages reports or archived runs
were created. The three selected cases were then formally executed in
20261129-0003, mode monthly_candidates, along with fixed 80/20.
Numbers below are rounded from observed results; exploratory rows are
research evidence, not separately archived formal output.

### CAGR (%) and MDD (%) by asset

| k up/down | GLD CAGR | SPY CAGR | SLV CAGR | GLD MDD | SPY MDD | SLV MDD |
|---|---:|---:|---:|---:|---:|---:|
| 1/1 | 10.11 | 11.95 | 8.33 | -30.67 | -32.48 | -56.66 |
| 1.5/1.5 | 10.47 | 11.69 | 8.50 | -28.51 | -31.87 | -52.14 |
| 1/2 | 3.92 | 5.64 | 2.00 | -24.53 | -22.93 | -46.64 |
| 1.5/2 | 9.66 | 10.32 | 5.13 | -25.79 | -31.25 | -47.35 |
| 1.5/2.5 | 7.62 | 8.00 | 5.04 | -23.02 | -29.99 | -44.33 |
| 2/2 | 10.68 | 11.32 | 8.50 | -26.32 | -31.25 | -48.06 |
| 2/2.5 | 10.09 | 10.05 | 6.89 | -23.56 | -30.63 | -44.91 |
| 2/1 | 10.77 | 12.58 | 9.10 | -31.68 | -32.48 | -58.73 |
| 2/1.5 | 10.82 | 12.09 | 9.16 | -29.02 | -31.87 | -53.25 |
| 2.5/1.5 | 10.88 | 12.24 | 9.20 | -29.54 | -31.87 | -54.35 |
| 2.5/2 | 10.93 | 11.70 | 9.15 | -26.84 | -31.25 | -48.76 |
| Fixed 80/20 | 8.77 | 11.21 | 7.90 | -28.92 | -27.40 | -56.80 |
| Buy & Hold | 10.82 | 13.88 | 8.93 | -34.89 | -33.72 | -64.99 |

### Increasing k_up with k_down fixed

With k_down=2, raising k_up 1 -> 1.5 -> 2 -> 2.5 increased CAGR
on all three assets (GLD 3.92 -> 9.66 -> 10.68 -> 10.93;
SPY 5.64 -> 10.32 -> 11.32 -> 11.70; SLV 2.00 -> 5.13 -> 8.50 -> 9.15).
Mean exposure rises and rebound participation improves; MDD generally
worsens or remains similar, not necessarily monotonically at every step.
At k_down=1.5, increasing k_up from 1.5 to 2 to 2.5 also raises CAGR
on all three. Interpret this as a sample-specific participation effect,
not a demonstrated independent timing edge or a universal monotonic law.

### Increasing k_down with k_up fixed

With k_up=1.5, increasing k_down 1.5 -> 2 -> 2.5 reduced CAGR on
all three and improved MDD. Mean actual exposures:
GLD 85.5 -> 74.7 -> 59.6%; SPY 92.3 -> 86.9 -> 77.4%;
SLV 73.9 -> 50.2 -> 35.6%.
At fixed k_up=2, raising k_down 1 -> 1.5 -> 2 -> 2.5 improves MDD
for all three; SPY CAGR decreases consistently, GLD/SLV peak at 1.5 then
decline. Higher downside sensitivity can drain exposure during repeated
down/up sequences and delay re-entry, especially for volatile SLV.
For equal price up/down round trips, simple returns are asymmetric and
different k values create additional drift. No guarantee of a lower
drawdown out of sample. Larger k_down cannot help when the sampled return
is positive despite an intra-month crash.

### Official selected candidates (20261129-0003)

| k up/down | GLD Sharpe / avg exposure | SPY Sharpe / avg exposure | SLV Sharpe / avg exposure |
|---|---|---|---|
| 2/2 | 0.760 / 84.5% | 0.755 / 91.3% | 0.442 / 70.1% |
| 2/1.5 | 0.748 / 89.4% | 0.770 / 94.4% | 0.451 / 83.3% |
| 2.5/2 | 0.764 / 88.3% | 0.766 / 93.3% | 0.455 / 79.4% |
| Fixed 80/20 | 0.698 / 80.1% | 0.815 / 80.1% | 0.423 / 80.1% |

All three selected pairs exceed fixed 80/20 CAGR in all three assets;
risk-adjusted dominance is not universal (SPY fixed benchmark Sharpe
and MDD are better). Compared with 2/2, 2.5/2 increases CAGR and Sharpe
in each asset with only 0-0.71 percentage points worse MDD. It beats
Buy & Hold CAGR for GLD and SLV, not SPY; MDD improves on all three.
Mean exposure is not matched and parameter exploration is in-sample.
User retained all three candidates; 2.5/2 is the next research baseline,
not a final optimum. Existing timing controls (CAGR/MDD):
GLD SMA105 8.70/-25.36, 3LB LC 11.19/-19.11;
SPY SMA105 12.06/-20.02, 3LB LC 7.12/-20.22;
SLV SMA105 1.86/-56.18, 3LB LC 0.53/-58.06.
Binary timing results depend more strongly on asset; ER filtering was
rejected and removed, not an active feature. 4LB/5LB sensitivity remains
in the separate archived run 20261128-0003.

## Weakness diagnosis: 2.5/2

Source: official daily position_weights, rebalance_targets, equity_curves,
fills and frozen Close. Drawdown episode dates below are strategy peak
and trough, not independently chosen asset peaks.

| Asset | Peak | Trough | Asset return | Strategy return | Initial actual weight |
|---|---|---|---:|---:|---:|
| GLD | 2026-01-29 | 2026-11-20 | -34.89% | -26.84% | 100% |
| GLD | 2020-08-06 | 2022-09-26 | -22.00% | -21.88% | 100% |
| SPY | 2020-02-19 | 2020-03-23 | -33.72% | -31.25% | 99.6% |
| SPY | 2022-01-03 | 2022-09-30 | -24.37% | -22.31% | 100% |
| SLV | 2026-01-28 | 2026-10-30 | -57.77% | -48.76% | 100% |
| SLV | 2020-08-10 | 2022-10-14 | -37.74% | -39.81% | 100% |

1. Blindness between monthly decisions and after a crash inside a net
   positive sampling interval. 2026-01-30 GLD -10.27%, SLV -28.54%
   in one session with 100% preceding actual exposure, so portfolio
   losses equal asset losses. SLV -31.40% from Jan 28 peak to Feb 2
   rebalance. Yet Feb 2 sampled return +10.17% (GLD +7.24%) and
   Mar 2 +12.60% (GLD +14.72%), hence both target 100% throughout.
   First reduced target Apr 1: SLV 67.07%, GLD 78.70%. In GLD March
   2020, the sampled return was +0.17% despite -12.53% intra-interval
   peak-to-trough. Changing k_down alone cannot detect these losses.
2. Delayed recovery after selling. SPY Feb 3 2020 target 99.54%,
   Mar 2 90.26%, Apr 1 50.47% (after Mar 23 trough), May 1 87.69%.
   Apr 1-May 1 SPY +14.89% vs strategy +7.51%. SLV Sep 1-Oct 3
   2022 +16.61% vs +4.76%, initial actual 28.71%.
   GLD Nov 1-Dec 1 2022 +9.37% vs +6.27%, initial 67%.
3. Volatile prolonged declines / allocation whipsaw: SLV 2020-08-10
   to 2022-10-14 loses more than the underlying (-39.81 vs -37.74%).
   On positive rebalance intervals immediately following negative ones,
   GLD 25 intervals, mean start exposure 82.11%, mean return shortfall
   0.61pp; SPY 25, 83.90%, 1.10pp; SLV 32, 67.07%, 2.35pp.
   This is descriptive, not causal proof that every loss is from whipsaw.
4. Saturation at 100% removes the cash buffer. Before introducing
   leverage, inspect high target weight intervals separately.

### High-exposure regime (candidate leverage research)

Intervals start at a scheduled decision and end at next scheduled
decision Close or last sample Close (last interval may be incomplete).
Classify by starting target >=90%; count asset Close-to-Close return
and intra-interval running-peak Close drawdown (not intraday High/Low).

| Asset | Intervals | Positive / negative | Mean return | DD >=5% | DD >=10% |
|---|---:|---|---:|---:|---:|
| GLD | 72 | 40 / 32 | +1.24% | 21 | 3 |
| SPY | 88 | 57 / 31 | +0.52% | 19 | 4 |
| SLV | 44 | 24 / 20 | +2.35% | 31 | 15 |

High exposure records past gains; it is not a validated forecast.
SLV has a >=10% within-interval drawdown in 15/44 high-target intervals.
No leverage implementation or backtest has yet been approved or run.
A threshold of 90% is a research example, not a fixed rule.

## Next research questions (open, not implemented)

- Preserve the baseline rule; test a separate downside risk overlay.
  First discuss event detection (monthly blind spot / trailing peak
  drawdown / SMA105 / 3LB or another rule), decision frequency, cap
  versus reset, and explicit recovery/re-entry. No chosen indicator,
  stop threshold, execution timing or re-entry rule yet.
- Study leverage when cash buffer becomes small (e.g. target >=90%),
  separately from defense. Decide eligible product / effective exposure,
  limit, switching, daily reset/path dependence, costs, crash controls
  and how to restore unlevered exposure before execution.
- Compare base alone, defense alone, leverage alone and combination
  only after rules are agreed. Require cross-asset consistency,
  exposure-aware benchmarks (fixed matched exposure if useful),
  CAGR/MDD/Sharpe/turnover, drawdown episodes, rebound capture,
  time at high exposure, and robustness beyond the fitted sample.
  Keep small sensitivity sets, use backend exploratory runs without
  creating a report for every pair; promote agreed candidates through
  the normal Actions path. No code changes or additional execution
  before discussion and user approval of the next experiment.

## Implementation and reporting status

`src/backtest_lab/strategies/gold_trend_research/r01.py`:
MonthlyTrendWeight, MONTHLY_CANDIDATES, run_monthly_candidates.
Mode monthly_candidates, archive 20261129-0003 (successful).
Daily actual/target weights, fills, equity, FFN, monthly/yearly returns,
rebalance targets and monthly_pnl.csv (NAV change including unrealized
P/L, not synthetic round trips). Published report includes 3 candidates
and static benchmark alongside original four selected timing/B&H rows.
Linked price, allocation, performance, P/L and drawdown panels.
Mobile scroll gutter patch cfaddc3 (24px mobile / 16px desktop);
Pages run 46211821369 succeeded. Browser emulation verified scrolling;
physical mobile test not performed.
Internal strategy ID, r01, archived runs and URL remain unchanged.
No new revision or separate repository is authorized by the research
focus change.

## Historical charter and earlier decisions

The following original charter and dated entries are preserved for
provenance. Proposed scope/status in these historical sections is
superseded by the current research state above.

## Objective and scope

Fix the asset to gold and compare alternative trading rules independently.
The original multi-asset series varies assets while comparing common rules;
this series varies rules on one asset. Neither series replaces the other.
New experiments must have their own strategy ID, revision and run directories.

## Inherited control experiment

Use [the authoritative parent specification](../20261127-multi-asset-weekly-sma-r01.md)
and [the archived gold result](../../../runs/multi_asset_weekly_sma/r01/20261127-0008/assets/gold/)
as frozen reference evidence. Parent archive commit:
`59ef7b7a4c3efe0e1b4291bf58ff547e47ae865a`.

For a fair initial comparison, propose retaining GLD adjusted daily Close as
the signal and long-price series, the observed GLL daily -2x price series for
existing inverse cases, the original price snapshot including warm-up, USD,
2016-11-21 through 2026-11-20, initial capital 1,000,000, full-position
rotation, next eligible Close fills after confirmed signals, 0.015% fee per
side, zero slippage and no cash yield. Inverse results are real product
returns, not a synthetic symmetric short. The exact inherited six controls:

| Signal | Position rule |
| --- | --- |
| SMA105 | Long/Cash |
| SMA105 | Inverse/Cash |
| SMA105 | Long/Inverse |
| Daily 3-Line Break | Long/Cash |
| Daily 3-Line Break | Long/Inverse |
| None | Buy & Hold (GLD benchmark) |

The gold-only work must not modify the parent strategy or its historical
runs. Reproduce the six control results against the frozen input before
interpreting new strategies. Domestic ETF and KRW execution remain separate.

## Candidate experiments (proposals, not approved rules)

- 4-Line Break and optionally 5-Line Break, to examine reversal sensitivity
  and whipsaw versus delayed trend capture.
- SMA hysteresis or confirmation rules, to reduce repeated crossings.
- Other independent trend indicators or combined signal models only after
  their exact entry, exit and position rules are agreed. OHLC-dependent
  indicators require real OHLC and a separately documented data change.

Avoid selecting an optimal rule using the same ten-year sample alone.
Report risk-adjusted performance, drawdown, exposure, turnover, trade
frequency and trade/holding behavior, as well as annual/monthly returns.
Any out-of-sample or walk-forward design is a subsequent decision.

## Reporting and lifecycle

Reuse Runtime, FFN and the selectable four-panel detail renderer with linked
time axes and viewport-based independent Y auto-scaling. A gold-only report
should compare strategies directly rather than require an asset selector.
Retain Buy & Hold as benchmark and read archived inputs without mutation.
Proposed independent source/output paths after r01 is agreed:

- `doc/strategies/YYYYMMDD-gold-trend-research-r01.md`
- `src/backtest_lab/strategies/gold_trend_research/r01.py`
- `runs/gold_trend_research/r01/<run_id>/`
- `research/gold_trend_research/` (future Pages route)

The next research decision is which additional strategies and position
rules enter r01. No new run or performance claim is made here.


## r01 visualization experiment (2026-11-27)

User prioritized native strategy visualization using genuine OHLC, linked raw-price and strategy panels, visible actual execution/holding intervals, plus existing performance and P/L. Heikin Ashi is the first new indicator. See [r01 specification](../20261127-gold-trend-research-r01.md). Initial HA direction and position variants are implementation choices, not an optimized strategy or a confirmed finding.


## Limited multi-asset extension

The user approved SPY and Nikkei225 alongside GLD, independent asset HTML pages, a manually maintained assets.json and shared navigation preserving strategy selection. Display name is Trend Research; internal ID and historical Gold archive remain unchanged. See the current r01 specification for the asset list and maintenance rules.


## Universe update (2026-11-28)

The user confirmed the working deployed navigation and requested replacing Nikkei 225 with Silver (SLV/ZSL). Active Trend Research assets: GLD, SPY, SLV. Prior Nikkei results remain in run 20261128-0001. No strategy revision or rule change.
