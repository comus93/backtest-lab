# KOSPI Intraday Morning Direction — r01 (Design Draft)

- Date: 2026-12-04 (KST)
- Strategy ID: `kospi_intraday_morning_direction`
- Revision: `r01` (initial research draft; no implementation)
- Profile: **LITE** (user-selected)
- Status: **Design / data acquisition pending**. This document records discussion, **not** approval to develop, run, publish, or delegate to OMP.
- Framework: [Welcome Pack](../llm-welcome-pack.md), [AGENTS.md](../../AGENTS.md), [Run Output Contract](../run-output-contract.md).

## 1. Research hypothesis

The directional price change of a KOSPI 200 ETF from **10:00 through 11:00 KST** contains predictive information about the **rest of the same trading day**. A long/inverse position opened only *after* the 11:00 signal and closed before the regular session ends may have positive net expectancy.

This is a hypothesis, not an established effect. Distinguish (a) sign prediction accuracy of the afternoon movement and (b) executable net trading returns after costs. Compare rising and falling morning signals separately; check that unusually large winners and a few market regimes do not explain all profits.

## 2. Agreed initial instruments and data

| Role | Instrument | Code | Notes |
| --- | --- | --- | --- |
| Signal and bullish execution | KODEX 200 | `069500` | Actual traded ETF prices, **not** the KOSPI index or PLUS 200 |
| Bearish execution | KODEX 인버스 | `114800` | -1x daily inverse product, **not** 2x leveraged inverse |

- Time zone: Asia/Seoul; Korean equity regular sessions and valid exchange trading days.
- Preferred market data: historical intraday OHLCV, **10-minute bars** for both ETF instruments.
- Planned source candidate: **Kiwoom REST API**, access/token to be arranged by user. Actual history coverage, available fields, bar timestamp meaning, paging/rate limits, corporate-action/price adjustment, ETF listing date, and missing-minute treatment must be verified before implementation.
- A provider's support for a 10-minute bar API does **not** by itself establish multi-year historical coverage. Do not silently shorten the test window or blend sources. Determine the common usable date range after inspecting coverage.
- For fill-realism, higher resolution (e.g. 1-minute bars) may be requested later, **not yet agreed**.
- Never commit API credentials, access tokens or account details; use secrets/environment settings.

## 3. Proposed baseline trade logic (precise conventions pending confirmation)

For each valid session, define the observation interval `[10:00, 11:00)`: the six 10-minute candles starting 10:00, 10:10, 10:20, 10:30, 10:40, 10:50.

- Signal return: `KODEX_200.close_of_10:50_bar / KODEX_200.open_of_10:00_bar - 1` (proposed operational definition; confirm vendor candle timestamps).
- Positive: enter **KODEX 200 long** following signal finalization at 11:00.
- Negative: enter **KODEX 인버스 long** following signal finalization at 11:00.
- Exactly zero: do not enter (proposed).
- Close the entire position around **15:00 KST** (30 minutes before 15:30 regular close). Never carry overnight; maximum one entry and one exit per day.
- No extra trend filters, stops, take-profit or pyramiding in the initial hypothesis test.

**Look-ahead guard:** At 11:00 the completed 10:50 candle may be inspected, but trading cannot be filled with an earlier unavailable closing price. Precise order submission/fill bar and price, time alignment, and execution slippage are **pending design**. In particular, do **not** assume a guaranteed 11:00 fill at the 11:00 candle's opening price without an explicitly valid execution convention. Exit time/price convention also pending.

**Capital and risk:** Allocation fraction, initial cash, quantity rounding, order sizing, no-trade/insufficient-liquidity handling, transaction fees and slippage are **not yet finalized**. The legacy 0.05% per-side all-in cost is a *reference proposal only*, not approved for this study. A no-shorts interpretation is used: buy inverse ETF for bearish signal.

## 4. Validation questions and reporting requirements

1. **Prediction:** conditional direction hit-rate for subsequent `11:00→15:00` movement, with number of trades, binomial uncertainty, and no-signal days. Do not confuse an ETF's inverse tracking with a frictionless short of KODEX 200.
2. **Economics:** net/day trade return (including zero-signal days), cumulative performance, drawdown, volatility, Sharpe where meaningful, annual and monthly returns, total turnover and fees.
3. **Asymmetry:** positive-signal long versus negative-signal inverse: separate sample count, win rate, average/median return, tails, losses, contribution to total performance.
4. **Stress/robustness:** performance by calendar year and market regime, tail losses / sharp late reversals, concentration in selected episodes; if enough history, reserve an out-of-sample period. Avoid optimization before demonstrating a baseline effect.
5. **Comparators (proposed; confirm):** buy-and-hold KODEX 200, intraday long-only baseline or all-cash baseline; show daily flat/overnight risk differences clearly. Compare gross versus net results.
6. **Visualization:** reuse common reporting when applicable, including intraday actual fills and price, strategy performance, P&L, drawdown and exposure. An intraday chart must distinguish decision time from actual fills; never synthesize OHLC.
7. **Validation:** deterministic tests for 10-minute bar boundary and session calendar, no future row, signal polarity, same-day exit, real ETF fill price/cost reconciliation and missing bars. Explicit coverage report for both ETFs.

## 5. LITE contract and framework reuse

- LITE = **no standard per-Run FULL research.sqlite**; it is a research/archive model, not a statement about host or data size. Default automation is existing GitHub Actions; actual pipeline suitability for Kiwoom data will be assessed after credentials and coverage are known.
- Keep existing Strategy → Runtime → Portfolio boundaries and reuse public common accounting/analysis/reporting functions rather than creating a parallel runtime/ledger.
- Minimum standard output: manifest, verification, summary. Extra comparison, annual, by-side and intraday breakdown reports are subject to agreed study needs.
- Run identity: `runs/kospi_intraday_morning_direction/r01/YYYYMMDD-NNNN/`; Run ID auto-allocated; completed results immutable. User authorizes execution and publication separately.
- Raw data investigation follows [Run Output Contract §5](../run-output-contract.md): deterministic program / SQL for bulk analysis; do not place full intraday CSVs or large logs in GPT/OMP context. Default five-row sample, max 100 rows AND 10,000 UTF-8 bytes, 30-second query timeout; LITE raw converted to temporary SQLite for analytical SQL if necessary.
- Only small approved source/results are committed to GitHub; do not upload large intraday datasets or secrets.

## 6. Open decisions / next steps

**User action:** Obtain Kiwoom API access. No API key should be pasted into documentation or committed to git.

**Before implementation approval:**
1. Test query on **both 069500 and 114800** to determine real accessible historical range, OHLCV completeness, bar labeling, adjustment and paging; verify allowable archival/reuse.
2. Confirm signal and order fill conventions: first observable 11:00 post-signal entry, 15:00 exit, price source, rounding, slippage/cost.
3. Confirm desired sample period, initial capital and sizing, benchmark and statistical success criteria.
4. Discuss whether 10-minute bars can support credible fills, and whether a 1-minute supplementary series is required.

**Approval gate:** Strategy discussion, this spec and API procurement do not authorize code changes, data collection jobs, a LITE run, publication, or OMP delegation. Request explicit user approval for those steps.
