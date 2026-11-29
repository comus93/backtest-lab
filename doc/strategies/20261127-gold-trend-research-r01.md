# Trend Research r01

- Strategy ID: `gold_trend_research`
- Revision: `r01`
- Parent evidence: `multi_asset_weekly_sma/r01/20261127-0008`
- Status: active Momentum Trend research; original timing controls retained

## Objective

Current research focus (2026-11-29): continuous price-linked monthly
allocation (Momentum Trend), rather than selecting a binary trend
indicator. See the [living research report](reports/gold_trend_research.md)
for sensitivity evidence and open downside/leveraged exposure research.
The existing internal strategy ID and revision remain unchanged.
The following original objective describes the initial experiment.


Gold was the initial research asset. The approved limited expansion compares the same independent rules on GLD, SPY and Silver (SLV), separately, not as a combined portfolio. The central
research challenge is visualizing each strategy in its native chart form
against the actual asset price, not merely comparing aggregate returns.
The parent run remains immutable and separately accessible.

## Data and execution

Download genuine daily adjusted OHLC for GLD and GLL (Yahoo Finance,
auto_adjust=True), starting 2016-01-01 through 2026-11-20; archive the
exact input as input_prices.csv. Active period 2016-11-21 to 2026-11-20
(end-exclusive 2026-11-21). Use GLD adjusted Close for signals and long
execution; actual GLL adjusted Close for inverse execution. No synthetic
OHLC, no forward-filled prices or fabricated short returns. Fresh OHLC
data may differ from the parent's Close-only snapshot; report baseline
differences rather than overwriting parent evidence. GLD and GLL are USD;
GLL targets daily -2x and is not a symmetric spot short.

Use the parent r01 SMA105 and 3-Line Break rules and original position
variants as controls. Use Runtime/FFN, independent initial capital
1,000,000, full-position rotation, 0.015% fee per side and default zero
slippage (Runtime configuration), no cash yield or forced exit. Signals
use completed bars; fills occur at the next eligible real session Close.
Long-only uses GLD dates; inverse strategies use the common GLD/GLL calendar.

## Heikin Ashi initial rule (implementation choice)

For each actual OHLC candle:
- HA Close = (O + H + L + C)/4.
- First HA Open = (O + C)/2; subsequent HA Open = previous
  (HA Open + HA Close)/2.
- HA High = max(actual High, HA Open, HA Close).
- HA Low = min(actual Low, HA Open, HA Close).
- Bullish if HA Close > HA Open; bearish if less; equality neutral.

Long/Cash: bullish -> GLD; bearish or neutral -> cash.
Long/Inverse: bullish -> GLD; bearish -> GLL; neutral -> cash.
No extra confirmation, wick filter or optimized thresholds in this
initial experiment. Synthetic HA prices are never execution prices.

## Comparison matrix

SMA105 Long/Cash, Inverse/Cash, Long/Inverse;
3LB Long/Cash, Long/Inverse; Heikin Ashi Long/Cash, Long/Inverse;
Buy & Hold last. Additional strategies such as 4LB are deferred.

## Visualization contract

One strategy selector controls the following five vertically aligned
panels sharing the same calendar X range:

1. GLD actual price with default Close line and optional real OHLC
   candles. Actual execution dates, buy/sell markers, and holding spans.
2. Native selected strategy chart: actual price plus SMA105; 3LB
   blocks only on actual formation dates; or genuine computed HA
   candles with open/high/low/close. Buy/sell dates and holding intervals
   projected onto chart coordinates, not synthetic fill prices.
3. Performance: selected strategy against Buy & Hold.
4. Realized fee-net trade P/L.
5. Strategy drawdown.

The 3LB chart uses actual calendar dates rather than compressed line
indices, leaving gaps when no line formed. Execution markers may fall
on dates without new blocks. Preserve independent adaptive Y min/max,
manual Y tools, shared X pan/zoom and time range on selector changes.
All transformed OHLC and signal values are archived by the strategy;
reporting reads them rather than recalculating strategy rules.
Annual/monthly return matrices and FFN metrics read the archived results.

## Acceptance

Test HA recursion, causality, execution on real prices only, strategy
ordering, same linked X range, native chart glyphs, and existing PSAR
regressions. Run through the registered GitHub Actions dispatcher.
Publish the gold series separately at research/gold_trend_research/.


## Reporting v2 migration

The native strategy panel uses the canonical ChartComposer. Extended 3LB connects each last confirmed Close with horizontal dotted segments until the next block (or final date). SMA105 and other compatible archived layers can be independently enabled over 3LB or HA without altering strategy decisions. The strategy selector restores native defaults; execution marker projection remains tied to the selected strategy, with actual fills on the raw chart.


## Approved limited multi-asset extension

The strategy ID and r01 remain unchanged for compatibility. Display title:
Trend Research. Explicit asset list and navigation source of truth:
`src/backtest_lab/strategies/gold_trend_research/assets.json`.

| Asset | Long / signal | Actual inverse | Currency |
| --- | --- | --- | --- |
| Gold | GLD | GLL (-2x daily) | USD |
| S&P 500 | SPY | SH (-1x daily) | USD |
| Silver | SLV | ZSL (-2x daily) | USD |

The same eight rules, evaluation dates, warm-up and execution semantics apply
independently in local currency. Expanded mode uses the original Gold input
snapshot from r01/20261127-0001 and actual adjusted daily OHLC for the other
two assets; no previous Run is modified. Each asset has an independent
archive under the new run's assets/<id>/ directory with its own input and
results. The root input snapshot is a union of the calendars, not an execution
calendar. No cross-market forward filling. Each asset has an archived comparison
with its corresponding parent 0008 controls.

### Navigation and publication

The existing research/gold_trend_research/ URL is the lightweight entry page.
Independent Bokeh HTML pages are assets/gold.html, assets/sp500.html and
assets/silver.html. Common navigation.js reads the shared assets.json
at runtime and preserves the selected strategy via a URL query parameter
when available in the destination. A missing page is shown as pending.
The manifest is **manually maintained**, copied verbatim during publication,
never generated by GitHub Actions. Add a new asset by explicitly editing
assets.json after agreement, running the approved experiment and publishing
its page. Do not generalize this navigation to other research series yet.
Existing HTML pages do not need changes merely to display a new manifest entry;
the current Pages build regenerates report pages from the selected archived Run.

### Adjusted OHLC precision validation

Yahoo adjusted OHLC may differ by floating-point roundoff at equal candle endpoints. Validate positive finite prices and reject geometry violations larger than eight float64 machine epsilons (relative). Canonicalize only roundoff-level High/Low endpoints to enclose the original Open/Close; do not change Open or Close. This is not a strategy revision.

### Universe change (2026-11-28)

User approved replacing Nikkei 225 with Silver (SLV/ZSL). The active universe is GLD, SPY and SLV. Strategy rules, revision r01 and evaluation window remain unchanged. The prior expanded run 20261128-0001, including Nikkei 225, remains immutable. The new run uses the existing expanded-mode data-loading policy; Silver and SPY are downloaded as adjusted OHLC and Gold uses the original archived input.

### Line Break reversal sensitivity (approved 2026-11-28)

Compare 3LB, 4LB and 5LB Long/Cash and Buy & Hold on GLD and SPY only, reusing the exact archived adjusted OHLC inputs from expanded run 20261128-0002. The only strategy parameter varied is the number of confirmed lines in the reversal range (not trading days); both entry and exit use the same N. Keep the original active period, warm-up, initial capital, fees, slippage, zero cash yield and prior confirmed signal / next session Close execution. No inverse, no SLV, no optimization or extra filter. The explicit dispatcher mode is line_break_sensitivity, with separate per-asset CSVs under line_break_sensitivity/<asset>/ in a new r01 Run; each line-break signal row identifies reversal_lines. The existing full asset dashboards continue to use the latest complete expanded/reference Run, not this narrower experiment. No strategy revision increment.

### Active reporting scope (approved 2026-11-28)

The Trend Research asset dashboards display only four strategies, with
presentation aliases: Long/Cash -> SMA105 LONG; LineBreak Long/Cash ->
3LB LineBreak Long/Cash; LineBreak Long/Inverse -> 3LB LineBreak Long/Inverse;
Buy & Hold unchanged. Apply this whitelist to all tables, chart data and
strategy selectors. Do not serialize unused strategies or load/render the
Heikin Ashi layer. The five native layers are raw close, raw candles,
SMA105, 3LB extended and execution/holding. Existing archived strategy
names, results, computation and the separate sensitivity Run remain unchanged.

### GLD 80 / Cash 20 monthly benchmark (approved 2026-11-29)

An independent comparison case, not a change to the existing trend rules.
Reuse the frozen GLD adjusted OHLC input from expanded run 20261128-0002;
same active period 2016-11-21 through 2026-11-20, initial USD 1,000,000,
0.015% fee per side, zero slippage, zero cash yield, fractional shares,
no external flows or terminal liquidation. At first active Close and
first observed trading Close of each subsequent calendar month, target
80% of pre-trade NAV in GLD, trading only the quantity difference;
remaining cash stays in Portfolio, not a synthetic security. Fees are
applied by Runtime so post-trade weight may differ slightly from 80%.
Between rebalances weights drift. Compare canonical FFN metrics and
turnover against the archived controls from the same snapshot.
Explicit dispatcher mode gold_cash_monthly; new immutable Run stores
gold_cash_monthly/ standard outputs and position_weights.csv with daily
NAV, cash, quantity, asset value and weights. Existing full-rotation
chart adapter is not used for partial rebalancing fills; no change to
the active Trend Research dashboard or revision.

### Monthly price-linked trend allocation (2026-11-29)

Initial target 60%, k=1, independent GLD/SPY/SLV, frozen expanded
20261128-0002 adjusted OHLC, same active period and Runtime settings.
At first active close buy toward 60%; thereafter at first trading close
of each calendar month update target from the previous target plus the
simple return between consecutive rebalancing closes, clipped to [0,1].
Use the previous target, not drifted actual weight. At boundaries keep
updating the previous reference price, allowing recovery on reversal.
Trade only the target quantity difference; Runtime handles cost and
cash constraint. No future price band, log return, optimization, or
additional signal. Same-close execution assumption as the static
monthly benchmark; the first interval may be shorter than a month.
Keep a separate fixed 80/20 comparator for each asset, plus standard
Runtime/FFN outputs, daily position weights and monthly trend target
audit in monthly_trend/<asset>/ in a new immutable r01 Run.
The mode is monthly_trend. Existing reports and archived runs are
unchanged; partial fills are not sent to the full-rotation renderer.

### Selected monthly trend candidates (approved 2026-11-29)

Keep three candidate pairs (up/down): 2/2, 2/1.5, 2.5/2.
All use initial 60% and the same monthly simple-return update, clipping
and fee/price assumptions as the k=1 experiment. No additional risk
overlay. Retain monthly fixed 80/20 as comparator, not a fourth candidate.
New mode monthly_candidates saves each asset's four strategies, including
daily actual/target weights, rebalance targets, and monthly_pnl.csv
(portfolio NAV changes including realized and unrealized P/L, net of fees).
Monthly P/L sums to terminal NAV minus initial capital, including partial
first/last calendar months. Existing archived runs stay unchanged.
The existing Trend Research asset pages combine the frozen expanded
20261128-0002 controls with this new run only if input prices match.
Strategy selection switches execution markers, performance, drawdown,
monthly P/L and a linked actual/target allocation panel. Do not fabricate
round trips or holding spans for partial fills. The existing full-rotation
strategies retain their original trade P/L and holding spans.


### Momentum Trend research continuation (2026-11-29)

The approved three candidate rules remain exactly as specified above.
Official run 20261129-0003 succeeded; use 2.5/2 as the baseline for
the next research discussion, retaining 2/2 and 2/1.5 as candidates.
The 2026-11-28 four-strategy reporting whitelist is extended only by
these three monthly candidates and the fixed monthly 80/20 comparator.
No additional downside overlay, stop, or leverage is approved yet.
The current research question is improving downside protection without
sacrificing rebound capture and separately testing high-exposure leverage
(e.g. target >=90%, not an agreed threshold). Evidence and hypotheses
belong in the living report, not this executable contract.
