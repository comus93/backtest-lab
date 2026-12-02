# Reporting Subsystem Specifications

> 2026-12-01: 신규 FULL에 대한 [Framework Reporting Baseline V3](spec-reporting-baseline-v3.md) 및 [DB 메서드 우선 정책](../database/specifications.md)을 우선 적용한다. 지표 값은 host-side 준비 단계에서 실행과 동일한 메서드/입력/버전으로 재현할 수 있다. renderer/browser의 독립 계산 금지는 유지한다.
>
> 2026-12-01 비교 Reporting 승인: 공통 조항은 Baseline V3의 RPT-02/08/10~13/15 및 Primary/Compare 표시 계약을 따르며, 보고서 수준 범위는 아래 Multi-strategy comparison UI 절에 기록한다.
>
> 2026-12-01 공식 FULL common baseline: `gold_trend_research/r01/20261201-0002`를 공식 baseline으로 지정한다. Clean DB SHA-256 `b3d522bde9759e007b1ae34c020f9fda3b77a6332d2cd5939d27fe1479c9ee22`, schema v3/zero views/72 cases/8 assets/16 indicator methods. 실행 provenance는 candidate code snapshot source zip `61c9350a82dd49e878a52b17c7b19bc020adef71aa758af3150a44037d4f34dc`이며 이후 비교 Reporting/UI 소스는 실행 provenance가 아니다. 공개 범위는 SPY/QQQ/GLD × 공개 6개 전략이고 기존 72-case DB는 보존하며, 실제 UI 검증은 사용자 담당이다. 상세 identity/lineage는 [Run Output Contract](../run-output-contract.md) 2.4를 따른다.

## Public Research Index (2026-12-01)

[Run-level publication contract](catalog-pages.md)는 공통 Index의 권위 있는 명세다. 하나의 Run당 한 행, Run 메타데이터와 실제 Dashboard 링크만 표시한다. 별도 Strategy/Case 성과 테이블 및 Case 필터를 폐기하고 Run 단위 게시 완료/부분 게시/미게시 필터를 사용한다. Case 결과의 원본은 변경하지 않는다. 1 Run = 1 논리 Dashboard이며 Index의 독립 Run ID 컬럼에서 게시된 ID를 클릭하면 Run 대표 index.html로 이동한다. 내부 HTML과 포함 Case는 report_manifest.json으로 명시한다. Baseline 표시 및 FULL/LITE ID 발급 규칙 통일은 후속 합의 대상으로 남긴다.

## User-facing content (2026-12-01)

상세 리포트 상단에는 제목과 필요한 분석·선택 UI만 둔다. 구현 원칙, 차트 내부 동작 규약, 정상 검증 로그, 숨겨진 Case 수 및 지표 replay 성공 로그는 사용자 화면의 필수 고지 대상이 아니며 표시하지 않는다. 내부 진단은 기존 검증 산출물/메타데이터에 유지한다. 잠정 결과 또는 분석값 누락처럼 해석에 실질적인 영향을 주는 경고는 유지한다. P&L 단위, Underperformance 기준, Strategy Description 등 분석에 필요한 설명은 해당 패널에서 간결하게 제공한다. Run/Revision 및 단일 진입 규약은 [Run Output Contract](../run-output-contract.md) 2.5를 따른다.

## Current authoritative contract: composable renderer (v2)

Effective 2026-11-27, the user designated the layer-based Bokeh ChartComposer as the canonical renderer for new backtest-lab experiments. Gold Trend Research is the first consumer; Multi-Asset Weekly SMA is the second active consumer. PSAR-specific ReportData/ReportConfig, charts.py and render_report are deprecated for new work, retained for historical reproduction and existing URLs. Older requirements below describe legacy reports, not restrictions on v2.

### Canonical chart contract

- A panel uses a shared real datetime X range, a declared Y unit, and an independent viewport-based DataRange1d. Each large chart has visible date ticks; native pan/zoom/reset and aligned plot borders are retained.
- A Layer declares a stable key, display label, unit, explicit calculation/data basis and one or more Glyph specifications. A Glyph carries display-ready columns, rendering options, hover fields, and whether it participates in Y auto-ranging. No strategy identifiers or indicator calculation parameters are interpreted by the common composer.
- Compatible layers can coexist. Line, OHLC candles (including explicitly archived transformed OHLC), formed line-break blocks with horizontal dotted connectors, scatter, segment, step, area/band and other supported Bokeh glyphs are composable. One layer may contain multiple glyphs. A unit mismatch requires a separate panel with the same X range, not silent mixed-unit overlay.
- Chart adapters supply archived values and explicit source basis: SMA105 on raw Close remains raw-close SMA105 even when 3LB or HA is visible. No indicator recalculation or investment changes in Reporting. Only visual geometry (body bounds, confirmed-state connectors, coordinate projection) is derived here.
- Extended line break uses only actual formed blocks at their formation dates. Horizontal dotted connectors carry the last confirmed close until the next formation or the last available date; no fabricated new blocks, future prices, or time compression.
- Visible data glyphs define auto-range; decorative execution/holding glyphs can opt out. Actual fills remain distinguished from projected native chart coordinates.
- The strategy selector chooses default layer visibility and existing performance/P&L/drawdown data. Independent checkboxes allow any available compatible layer combination without changing strategy or results; changing strategy restores its default layers.
- The existing selectable performance, realized P/L and drawdown panels are reusable. Future adapters should compose with ChartComposer rather than implement strategy-specific rendering engines. Missing indicators are not invented; Close-only data supports lines, not fabricated candles.
- Reports remain standalone Bokeh HTML. Existing runs are immutable. Validate composition, units, causal bridge geometry, selector behavior and shared time axes; legacy tests remain for retained historical compatibility, not as a design constraint for v2.

### Multi-Asset Weekly SMA migration

The active series and pinned 20261127-0008 dashboard use the canonical composer.
The native signal chart uses archived reference Close, archived SMA observations
on their signal dates and extended Line Break blocks. The actual long instrument
execution chart stays separate, preserving reference/long units in legacy domestic
runs. Both charts display dates and share X with performance, P/L and drawdown.
Layers can be selected independently. Only archived data are rendered: no
synthetic OHLC, no recalculated missing SMA values, no additional HA strategy.
Incomplete historical archives without input prices or instrument metadata retain
their original equity-only fallback. No change to strategy or run files.

### Optimized FULL baseline report (0007 legacy, v1.2)

Run `20261129-0007` is an immutable local v1.2 archive. Its legacy pages
read `summary.csv`, `comparison.csv`, `annual.csv`, `regime.csv`,
`underperformance_periods.csv` and its persisted supplementary
`relative_paths.csv`. They remain standalone Bokeh HTML pages built with
the canonical ChartComposer; keep their files, URLs, metrics, render
paths and existing physical tables unchanged. The 0007 path is not the
template for the schema v3 rerun.

### Optimized baseline rerun report (schema v3, official baseline 20261201-0002)

The Baseline v2 revision 2.1 refinement is a **new FULL Run with an
automatically assigned `YYYYMMDD-NNNN` ID**, not a fixed serial and not a
data migration. It re-executes the existing concept strategies on the
frozen `20261129-0005` input snapshot, writes results directly into the
new Run SQLite, and is compared against `20261129-0007`. Storage and DDL
follow `doc/database/specifications.md` commit `6019e68` (rev 2.1). The
implementation and results were verified (including OPT01–08 and the
stale-path audit) and the user approved `20261201-0002` as the official
FULL common baseline on 2026-12-01. Later comparison Reporting/UI source
changes are not execution provenance; actual browser, screenshot, visual
and usability review remains user-owned.

- The Run has schema version 3 with **zero SQLite views** and INTEGER
  `case_pk`/`asset_pk` physical keys (logical `case_id`/`asset_id` are
  preserved in dimension tables and mapped once for CSV/report output).
  `case_state` is the authoritative case×timestamp portfolio state (nav,
  cash, performance index, external flow, prestart, aggregate actual
  exposure, target exposure when defined). `asset_holdings` is a sparse
  per-asset snapshot of actual nonzero positions: `quantity`,
  `market_value`, `actual_weight`, and `valuation_price_override` only
  when the effective valuation price differs from the common input close
  or cannot be mapped (NULL otherwise). It has no `target_weight` column.
  Analysis and reporting read those canonical physical tables through
  parameterized SQL, not views and not reconstructive holdings/fills
  joins.
- The 7 archived outputs are `summary.csv`, `comparison.csv`,
  `annual.csv`, `regime.csv`, `underperformance_periods.csv` plus
  manifest/verification. The new Run does not create or persist
  `relative_paths.csv`.
- Allowed assets are GLD, SPY and QQQ. From 2026-12-01 the public
  preview/publication strategy list is the six public strategies in the
  [strategy Delta](../strategies/spec-momentum-carryover.md): Buy & Hold,
  Trend 2.0, Trend 2.5, Fixed 80/20, SMA105 LONG and 3LB LineBreak
  Long/Cash. `Equal Exposure (Trend 2.0)`/`FIXMATCH_TREND2` is excluded
  from the research's public list and from the future default execution
  list (not merely hidden); Fixed 60/40 and Fixed Match Trend 2.5 likewise
  remain out of future execution. The existing 72-case DB, archived cases
  and past results are preserved; the preview filters the existing DB to
  the six public strategies and does not expose private cases. `CONTRA*`
  and `FIXMATCH_CONTRA2` remain excluded from selectors, publication
  derivation and published pages even though they remain in the DB and
  Research Output. The earlier seven-item allowed list (including Fixed
  60/40 and both Fixed Match cases) is retained only as historical record
  of the 2026-11-30 candidate design.
- Host-side publication reads only those allowed assets/cases through the
  shared read-only query path and derives the drawdown/relative display
  curves **once per selected case** (never per event, never per page
  load). It passes them to the renderer and does not serialize a new
  `relative_paths.csv` or any other derived full-period file into the Run.
- Load the asset price series once per page and each selected case's
  archived series once. Reuse the same shared series for every event;
  event selection must not create per-event copies, duplicate time series,
  or a second price/equity history.
- Selecting a regime or underperformance period changes the **shared X
  range** to that archived interval (`start_date..end_date`; an open A
  episode ends at the last archived observation; B uses
  `start_date..end_date`). It does not alter, resample or recompute Y values
  or series data. Pan/zoom/reset remain native and all panels keep the
  shared X range with independent viewport Y ranges.
- The event matrix shows archived return, excess, growth-ratio relative
  return, MDD improvement, min/max exposure and buy/sell fill counts by
  case, with method/window/rank for periods and E01-E10 for regimes. A
  duration is shown as peak-to-trough and through-recovery observation
  counts; B may show archived cross-window `related_period_ids`. Clicking
  a ranked row selects and zooms to that event; no aggregation or ranking
  is recalculated in the browser.
- Panels cover linked price and actual fills, performance for the selected
  Strategy (Primary)/Compare/Buy & Hold, relative performance and
  drawdown, absolute drawdown, and target/actual exposure. Target
  exposure is read from `case_state.target_exposure` when defined and
  per-asset targets come from as-of `decision_targets` (the holdings table
  has no target column). The common report does not derive or auto-select
  a matched comparator: comparison is the explicit Compare selector.
  The nullable `matched_comparator_case_id`, archived `matched_return`/
  `matched_excess` and the implementation method remain preserved in the
  source/DB for historical archives, but are not used by the common
  display path.
  Fills are shown from archived records. Selected-case holding intervals
  are segment geometry derived from archived sparse holdings and fill
  dates (next subsection); no binary round-trip pairing or synthetic price
  path is produced.

#### Selected-case holding intervals (approved 2026-11-30 reporting extension)

The user approved reporting position intervals for the selected strategy
case. This is a display derivation over archived physical rows, not a
strategy, accounting, fill-matching, P&L, or metric calculation.

- Inputs are the selected case's canonical sparse `asset_holdings` rows
  (`quantity`, per asset) and its actual `fills` rows (date, fill order,
  side, quantity), plus that asset's archived reference Close. Nothing is
  written back to the Run and no archive/DB/schema changes exist.
  Quantities are compared with a small absolute tolerance, and zero/near-
  zero quantity means not held. For native schema v3, every `case_state`
  observation is a complete holdings snapshot, so a missing
  `asset_holdings` row is zero even when that asset has no holdings rows
  anywhere. A buy that leaves no recorded holding is therefore closed at
  that observation without a fabricated `EXIT` fill and is never marked
  `OPEN`. A legacy archive with no holdings coverage is the explicit
  exception: only explicit holding rows are state evidence, so fills may
  define the span.
- One interval covers one continuous positive actual holding: the first
  observed held timestamp through the closing timestamp. Add-buys and
  partial sells do not split it and are not paired with another fill; a
  case may have many fills in one interval. A same-day entry and exit is
  retained from its fills even when the end-of-day snapshot is zero; a
  sell with no observed position is rejected and creates no short span.
- Fills are applied in archived order from the previous snapshot. The buy
  that enters from zero is `START`; later buys are add-buys. Each sell is
  a partial-sell while the running position stays positive, and only the
  sell that reaches zero is `EXIT`. Two same-day sells therefore end with
  one `EXIT`, and a same-day full exit followed by a re-buy ends the first
  interval and starts a second at that date even when the end-of-day
  holding is positive. The archived EOD snapshot remains authoritative:
  a missing or extra fill is reconciled without inventing a transaction,
  and an inherited position starts an interval with no fake buy.
- A position still held at the case's last valuation timestamp is `OPEN`
  and is clipped to that last archived observation; it never extends
  beyond the archive. An interval that is observed flat later ends at the
  first zero observation, at the actual closing fill if one exists.
- Each interval's price direction compares that same asset's observed
  reference Close at the interval start with that at the interval end (or
  the last archived Close for `OPEN`); another asset's series is never
  substituted. It is classified `up`, `down`, or `flat` with an
  absolute/relative tolerance and is display-only; it is neither a
  realized nor a fee-net P&L and no return, cost, or trade metric is
  computed in Reporting. `quantity_start` is the position after the
  opening transition and `quantity_end` is the current position for
  `OPEN` or 0 for `EXIT`.
- Only the selected case's intervals are visible. Prebuilt per-case
  layers are toggled by the existing selector, so choosing a strategy does
  not recompute or reserialize data. Intervals use the existing
  ChartComposer price panel and shared X range: closed intervals are
  solid, `OPEN` is dashed, colour encodes up/down/flat, and START/EXIT or
  OPEN endpoint markers and hover labels expose the classification.
  The existing combined fill source keeps one row per actual fill and
  annotates it with its own `START`/add-buy/partial-sell/`EXIT` kind using
  the archived per-asset fill order; a fill outside every interval (for
  example an unexplained sell from zero) is shown as `UNKNOWN`, and no
  duplicate fill record or invented classification is created. The fill
  hover exposes that Kind for the selected case's fills. Holding geometry
  is decorative and does not affect Y auto-ranging, pan/zoom/reset, mobile
  CSS, or date scaling. Contrarian cases and their matches remain
  excluded.
- Legacy v1 archives keep their read-only rendering. When a legacy
  archive exposes a holdings table it uses the same interval derivation;
  when it does not, the page simply omits intervals and retains the
  existing fills, curves, and tables.
- Reporting is read-only: no FFN call, no return/drawdown/exposure/turnover
  or cost calculation, and no backend query that returns fresh metrics.
  Values must come from the archived CSVs or the host-side derived
  publication data. Server endpoints return page metadata only, not
  recomputed performance.
- Legacy impact is none. PSAR, multi-asset SMA, prior gold dashboards and
  all v1 archives keep their files, URLs, metrics and render paths.
  `0005` has no completed FULL outputs or `weakness_events.csv`;
  `0006.staging` is blocked and its `weakness_events.csv` stays inside
  staging; `0007` keeps its legacy files. The new pages do not read legacy
  weakness events or rewrite any archived Run.

#### Multi-strategy comparison UI (approved 2026-12-01, layout updated 2026-12-02)

This refinement reuses the existing shared data source, renderer
visibility, date index, fill and P&L payload; it adds no
comparison-combination data, DB change, backtest, duplicated time series
or design expansion. The authoritative common clauses are
`spec-reporting-baseline-v3.md` RPT-02/08/10~13/15 and its 2026-12-01
Primary/Compare contract; this subsection records the report-level scope.

- Top row uses Strategy (Primary), Compare and both descriptions with a
  desktop guide of 22/22/56%. The Full Period reset button is removed
  from the top controls and sits at the right end of the Actual Fills
  legend row, keeping its full shared X restore and
  selection/collapse/visibility semantics. Both selectors use the same
  public list; Compare defaults to None and a duplicate strategy is
  forbidden (collision resets Compare to None). Mobile places the two
  selectors side by side below the descriptions and shows both strategy
  descriptions.
- Performance (renamed from Cumulative Return) uses a per-strategy colour
  legend and Primary+Compare+Buy & Hold unique lines. A single tooltip,
  not per-line hit testing, snaps to actual trading dates and shows
  YYMMDD plus each shown strategy's cumulative return % at two decimals.
  MDD uses the same method with each shown strategy's drawdown % for that
  day.
- Relative Performance shows each strategy/Buy & Hold existing ratio with
  a visible colour legend matching the actual visible Primary/Compare vs
  Buy & Hold series. The legend updates on selection change, handles
  Compare None, Buy & Hold duplicates and empty series, and keeps the
  existing tooltip.
- Performance, Relative Performance, Exposure, P&L and MDD appear in that
  order, so Exposure sits immediately below Relative Performance and above
  P&L. Other panel order and default collapsed state are unchanged.
- The Close line/OHLC candle selector shares the indicator-checkbox row
  below the price chart and is right-aligned when no checkbox exists;
  routine recorded-OHLC/asset-price-basis/fill-projection notices are
  omitted, while meaningful warnings such as missing OHLC remain.
- Price, Fills, Alternative Chart, Exposure Actual/Target and P&L show
  Primary only. The Alternative Chart also shows Primary's actual fill
  markers using the existing fill source, dates, prices and marker rules.
- P&L Y axis and tooltip show actual return % at two decimals instead of
  index or amount: completed-trade net return for full rotation, monthly
  NAV return for position-sizing/Buy & Hold. Existing values and units
  are verified.
- Annual Returns gets the same Show/Hide checkbox as other panels with
  default Show. Annual Returns, FFN Comparison Summary and
  Underperformance/Regime keep the full public list.
- State: Compare changes preserve Primary settings, shared X/zoom and
  collapse/visibility state. Full Period restores the full X range while
  preserving both selections and state. Event-row selection changes
  Primary, retains Compare and resets Compare to None on collision.
- No automatic matched comparator. Explicit Compare is the only
  comparison path; archived matched fields and the implementation method
  remain preserved but unused.
- OMP performs non-UI verification only; actual browser, screenshot,
  visual and usability review belongs to the user. Reporting source
  changes do not modify the official baseline identity/data. Publication
  of the approved 6-strategy × SPY/QQQ/GLD case scope is separate from
  that user-owned UI review; unapproved previews remain review-only.

## Legacy and historical specifications (v1)

## Purpose and scope
Reporting is a **read-only post-processing subsystem** of backtest-lab. It accepts verified backtest output, including FFN analysis results, and publishes an interactive self-contained Bokeh HTML report. It must not execute a Strategy, mutate archived runs, recompute investment returns, or change Runtime/Portfolio accounting.

This first extraction supports the existing PSAR QLD/Cash case study with no functional or visual regression. A second unrelated strategy is **out of scope** until the common boundary passes the PSAR Golden Master.

## Data contract: ReportData

`ReportData` contains an ordered tuple of `ReportPeriod` objects, one per evaluated time window. Each period must carry:

| Field | Required canonical representation |
| --- | --- |
| `window` | A stable, human-readable period label |
| `prices` | datetime-indexed, unique, sorted DataFrame: `Open, High, Low, Close` numeric finite; optional `Volume` nonnegative |
| `equity` | aligned datetime-indexed DataFrame; one numeric performance-index column per `SeriesConfig.key`; each starts from the source's original normalization, never re-based in Reporting |
| `performance` | numeric DataFrame with four metric rows `Total Return, CAGR, Sharpe, Max Drawdown` and one column per displayed series, copied from the archived FFN summary |
| `ffn_stats` | raw FFN result matrix, `metric` column plus the same series keys; no unit conversion |
| `indicators` | optional datetime-indexed DataFrame with strategy-supplied overlay and candle-hover columns |
| `events` | completed or pending **execution events**: `date, display_price, symbol, side, price, qty, fee` |
| `trades` | **completed trades only**: `date, entry_date, entry_display_price, exit_display_price, return_pct, pnl, win, symbol` |

`events.price` is the **execution-instrument fill price**; `events.display_price` and `trades.*_display_price` are positions on the **display-instrument axis**. They must never be silently interchanged.

Date axes are shared among the charts inside a period. Price, equity, and indicators must align on the period's trading timestamps. Partially filled or multi-position portfolios must supply their own appropriately matched completed trades; the PSAR single-position pairing logic is not a generic accounting engine.

All DataFrames are treated as read-only after adaptation. A report may take already-calculated metrics from FFN, but must never recalculate CAGR/Sharpe/MDD from the plotted equity series.

## Configuration contract: ReportConfig

`ReportConfig` describes presentation, not investment logic.

- `series`: ordered `SeriesConfig(key, label, color, width, table_label?)`. Chart legend and comparison-table header can differ while sharing one series key; the first series is the primary strategy for drawdown.
- `overlays`: strategy-selected `OverlayConfig(field, label, color, marker)` for price overlays (e.g. PSAR, not hardcoded in the chart engine). All overlay marker sizes are controlled by one global `ReportConfig.indicator_marker_size` (default 2px).
- Titles/labels and user-facing notes, as well as `signal_symbol`, `execution_symbol`, and `display_symbol`, are explicit.
- Shared `ReportPalette` defines candles, monthly OHLC, trade-span gain/loss, execution markers, grids, and P/L dots.
- `show_volume=False` by default; enabling requires actual complete `Volume` data and adds a short chart immediately below OHLC with the **same x-range**. No synthetic zero bars.
- `show_monthly=True`, `show_trades=True`, and `show_raw_ffn=True` are presentation switches. Unused overlays are omitted rather than treated as mandatory.
- All defaults must preserve the PSAR Golden Master unless explicitly overridden in the PSAR adapter.

## Presentation acceptance criteria

1. Four windows, same normalized equity endpoints, FFN values, trade counts, plotted series and execution dates as the PSAR baseline.
2. Header summary and per-period performance tables have metrics as rows and comparators as columns. Raw FFN table retains its original units.
3. Default panels in each window: Equity, Profit / Loss, Strategy Drawdown, OHLC with monthly overlay, indicator dots, execution triangles and colored dashed trade spans. No redundant cumulative-return panel.
4. Equity hover selects one nearest visible curve, price hover shows OHLC and adapter-provided indicator fields, linked dates permit pan/zoom, and legends can hide series.
5. QQQ Korean-style bullish red / bearish blue daily candles, muted directional monthly OHLC; 3px dashed trade spans with 0.80 alpha, muted profit green and raspberry loss; shared 0.20-alpha grid.
6. Signal/Execution/Display instruments remain distinct; no projected QLD fill price is misrepresented as QQQ dollars. Open trades never receive invented realized-P/L points.
7. Optional real Volume is aligned to price dates; absent/invalid data with volume enabled raises an explicit error.
8. The renderer emits standalone HTML using embedded BokehJS and keeps the CLI/Pages entrypoint compatible.
9. Archived input CSV values and newline-normalized bytes are identical before and after refactoring; tests compare an immutable Golden Master manifest pinned to commit `38eee2673663c11931857b6fd71509968b193a3d`.
10. No new indicator calculation, new backtest run, data download, external network fetch, or PSAR revision change is permitted during report building.

## Boundaries and follow-ups

The FFN adapter here consumes **already archived FFN metrics**. An adapter from live `ffn.GroupStats` or `PerformanceStats`, a configurable multi-position trade ledger, and a second unrelated strategy are future work only after acceptance. The Golden Master freezes deterministic data and Bokeh model structure, not raster-perfect browser screenshots.


## Second case: weekly SMA summary

The 2026-11-27 second-case adapter is limited to its own read-only
archived CSVs and does not alter the PSAR ReportData/ReportConfig contracts,
common charts or immutable PSAR Golden Master fixture.

The multi-asset summary reuses the same performance_summary columns and FFN
values without recalculation. One summary HTML links to separate detail HTMLs.
The current data snapshot contains daily Close only: the adapter uses
Bokeh equity lines instead of inventing OHLC price candles or misplacing
foreign reference instrument prices on a KRW domestic ETF axis.


## Multi-asset daily SMA105 report update (2026-11-27)

New reference-first reports identify 105 trading-day SMA, daily signal
monitoring and next-session Close execution estimate. Legacy archives
without the sma_days metadata remain identifiable as historic 21-week
reports. Existing FFN metric definitions, year/month report matrix and
PSAR Golden Master remain unchanged.


## Inverse/Cash presentation (2026-11-27)

The multi-asset SMA105 reporting adapter displays individual strategy
statistics, equity curves, yearly tables and monthly return matrices
in the same order: Long/Cash, Long/Inverse, Inverse/Cash, Buy & Hold.
Inverse/Cash is missing rather than zero when no eligible inverse
product exists. The combined asset-level FFN summary remains unchanged.
Reporting reads stored results, never calculates inverse gains.


## Reference study Line Break and order (2026-11-27)

All per-asset read-only reporting sequences use:
Long/Cash -> Inverse/Cash -> Long/Inverse ->
LineBreak Long/Inverse -> Buy & Hold (benchmark).
The monthly matrix shows five column positions, with missing values
rather than zero when inverse tickers are absent. Yearly tables
and FFN only show executed strategies. The Line Break signal is
computed in the strategy, not Bokeh/shared FFN tables.
Older archived results and PSAR Golden Master remain untouched.


## Multi-asset summary selector and monthly sticky headers (2026-11-27)

The overview Performance Summary offers a strategy selector in the
canonical five-strategy order, defaulting to Long/Cash. Every selected
view retains one row and detail link per asset, the existing ten FFN
columns, and archived per-asset metric values. Unavailable strategy
metrics are shown as missing, never zero. Show coverage counts and
switch views client-side without recomputing returns or fetching data.
The annual overview remains a comparison of all strategies.
The per-asset monthly matrix uses a single horizontal/vertical scroll
container with sticky opaque header cells, so column labels stay
visible during internal vertical scrolling. These changes are confined
to the multi-asset reporting adapter; archived runs and PSAR are unchanged.


## LineBreak Long/Cash addition

The six-strategy order is Long/Cash, Inverse/Cash, Long/Inverse,
LineBreak Long/Cash, LineBreak Long/Inverse, Buy & Hold.
The overview selector, individual FFN tables, curves, annual and monthly
matrices include the new strategy. Monthly sticky headers remain enabled.
The new long-only strategy is available even without an inverse product.


## Active universe refinement

The latest multi-asset run uses the ten user-selected candidates.
Report links, selector coverage and annual tables follow the archived
asset manifest, not a hardcoded count. The six-strategy order and sticky
monthly headers are unchanged. Historical run reports remain renderable.


## Selectable PSAR-style trade analysis

For each asset with archived closes and instrument coverage, render one
strategy selector and exactly four linked figures: Performance (selected
strategy and Buy & Hold, no duplicate benchmark), realized fee-net
trade P/L, Strategy Drawdown from the archived performance path, and
Execution Date on actual archived daily long closes. For reference-mode
studies the long ticker is the reference ticker. For domestic-mode
archives use and label the actual long execution instrument as the display
axis. Never synthesize OHLC. Source switches preserve the shared date range.
Buy/sell markers use actual fill dates; tooltips distinguish decision
dates, actual instrument and fill price from projected display close.
Trade spans indicate actual holding intervals and fee-net outcome; the
open position extends only to the strategy's last active day and has no
realized P/L point. Cash gaps are uninvested intervals within the active
strategy dates. Use calendar holding days. Same-day rotations may overlap
markers; both fills remain recorded. Only available strategies are selectable.
Read all archived data without changing the run or FFN values. Legacy
incomplete archives may render the original equity-only plot with an
explicit note. Preserve annual/monthly tables and sticky headers.

## Selectable chart viewport Y scaling

All four selectable detail panels use independent Bokeh DataRange1d
ranges with window_axis="x": visible-window data min/max with native
padding, not full-history limits. Use visible performance curves,
realized P/L points, drawdown values and daily display closes respectively.
Decorative zero-fill and holding spans do not influence ranges; execution
markers already lie on daily display closes. No special forced zero bound.
For empty windows Bokeh uses its native fallback; flat ranges use its
default span. Horizontal pan, wheel and box zoom retain the shared X
range; vertical pan/wheel zoom are optional per-panel toolbar tools.
Native Reset restores auto-ranging and resets the selected time window.
This is presentation only; PSAR renderer and archived runs are unchanged.


## Gold native strategy visualization

Gold report composes the shared selectable renderer with a native signal panel. Raw GLD Close is default, real OHLC optional. SMA price/average, calendar-aligned formed 3LB blocks and archived HA candles switch with the selected strategy. All five panels share calendar X and independent viewport Y ranges. Execution prices remain actual instrument prices; synthetic signal chart marker coordinates are only projections. PSAR and existing multi-asset views are unchanged.

The raw price and native strategy charts each show their own date ticks on the shared X range, while retaining aligned plot borders. Each retains its native Bokeh Reset tool for zoom/pan reset; no custom reset callback is introduced.


## Research index

GitHub Pages root is the static research catalog, built after published reports from strategy specifications, living reports, and archived run directories. New series are discovered automatically. Active status is explicit; unspecified series are not deemed retired. Link only to existing generated dashboards, and otherwise link repository documents and run records. The legacy PSAR report is published at research/psar_segment_duration/. No run mutation or backtest execution.
