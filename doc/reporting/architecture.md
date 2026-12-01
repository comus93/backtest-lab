# Reporting Subsystem Architecture

## Current authoritative architecture (v2)

Canonical path for new experiments: archived Runtime/FFN and indicator traces -> strategy adapter -> typed Layer/Glyph descriptions -> ChartComposer -> Bokeh Figure -> standalone report. The shared selectable_charts.py builder supplies the existing performance, P/L and drawdown views and execution selector.

- composer.py owns generic ChartComposer, Layer, Glyph, line_layer, candle_layer and line_break_layer. It composes compatible renderers on a supplied shared datetime range, validates unit/identity/column lengths, manages visible-layer auto-ranging and optional independent visibility controls.
- Strategy adapters own provenance, data mapping, indicator calculation upstream, layer defaults and trade-coordinate projection. The renderer is not a trading DSL, portfolio engine or indicator library.
- Gold Trend Research is the first consumer, combining raw Close/candles, SMA105, extended 3LB and execution layers on shared dates (HA is retained in archived results but excluded from the active Trend Research report). New indicators can use existing generic glyphs without modifying the composer; add helpers only when useful across cases.
- New experiments must use this composition contract and shared performance panels. Multi-Asset Weekly SMA is an active second consumer of the canonical composer, including its fixed-run dashboard. PSAR v1 alone remains deprecated for new development; historical URLs and raw runs remain intact.

## FULL archive reporting and public navigation (2026-12-01)

- 공식 reference Run은 `gold_trend_research/r01/20261201-0002`이다. `full_archive/direct_read.py`와 `research_query.py` 등 canonical reader를 통해 schema v3의 실제 기록을 읽고, 연구 adapter와 host-side indicator preparation을 거쳐 `reporting/optimized_full_report.py`의 standalone HTML을 생성한다. 지표 메서드를 host-side에서 실행해 필요한 표시값만 HTML에 전달하며, 브라우저에서 지표를 재계산하거나 계산값을 DB에 중복 저장하지 않는다.
- 이 Run의 검증된 자산별 HTML은 공통 기능의 회귀 참조이며, 모든 새 연구의 자산 목록이나 Dashboard 분할 단위를 규정하지 않는다. 특히 현재 FULL renderer의 연구별 결합과 일반화가 필요한 지점은 신규 연구 설계에서 확인하고 승인받는다.
- Pages는 별도의 웹 DB 없이 승인된 `publication/catalog_summary.json`과 실제 report 파일로 정적 Index를 생성한다. Index에는 Run만 표시하며 각 Run은 하나의 논리적 Dashboard/index.html을 가진다. 내부 상세 HTML 파일명은 연구별 자유이며 report_manifest.json의 명시적 Case coverage를 검증한다. 여러 Case의 성과 비교는 상세 Dashboard에서 제공한다. 게시 상태는 승인된 공개 Case의 실제 리포트 포함 범위에 근거한다. [게시 규약](catalog-pages.md)이 UI 및 링크의 source of truth다.

## Legacy and historical architecture (v1)

## Module boundary

```text
Strategy / Runtime outputs  ─┐
FFN computed statistics      ─┼─> strategy adapter ─> ReportData + ReportConfig
Other archived source data   ─┘                           │
                                                        v
src/backtest_lab/reporting/                          common renderer
  models.py                  (typed data/config contracts) │
  palette.py                 (shared colors)               ├─ tables.py
  tables.py                  (formatting FFN tables)         ├─ charts.py
  charts.py                  (Bokeh panel constructors)     └─ render.py
  render.py                  (tabs, HTML output)
  adapters/psar.py           (archived PSAR CSV mapping and QLD/QQQ trade projection)
  psar_report.py             (backward-compatible CLI and public wrapper)
```

Reporting is downstream of `backtest_lab.analysis`. It does not modify `ffn`, modify the Strategy, or use `backtesting.py` (whose AGPL plotting source is not copied).

## Responsibilities

- **Adapter** validates and maps source-specific column names, evaluation windows, QQQ indicator dates, QLD fills and paired trades into canonical fields. Pairing is PSAR-specific and must not be silently reused for multi-asset strategies.
- **ReportData** is the normalized result package, without implementation-specific chart decisions. Its pandas frames are input-only; the reporting functions do not mutate them.
- **ReportConfig** controls visible charts, labels, series ordering, indicator overlays, globally shared indicator marker size, price/display symbols, axis details and color scheme. It does not perform data fetching or strategy decisions.
- **Tables** own metric formatting and escaping. Canonical percentages are converted for display only. Raw FFN rows are displayed verbatim.
- **Charts** create independent Bokeh panels with a common time range and shared palette. Only generic overlay definitions/fields enter the price renderer.
- **Renderer** composes period tabs, summary matrices and self-contained HTML. A strategy supplies display strings/notes through its configuration.
- **CLI compatibility**: `python -m backtest_lab.reporting.psar_report --run ... --output ... [--show-volume --volume ...]` remains the supported PSAR entrypoint.

## Baseline and regression

Golden Master: `tests/fixtures/reporting/psar_golden_master.json` generated from the original PSAR report at commit `38eee267...`, with newline-normalized archived CSV SHA-256, four windows' metric tables, date ranges, trade counts, per-plot Bokeh glyph structure, and span colors/geometry.

`tests/test_reporting_golden.py` compares **all these immutable facts** after the refactor. The original source at the pinned commit can be checked out and its HTML rebuilt as the historical implementation reference. Since Bokeh model IDs are randomly generated, byte-identical HTML is not an appropriate assertion. Browser pixel regression is a separate future test and must not be claimed without execution.

## Extension protocol

A second strategy implements its own adapter returning `ReportData` and `ReportConfig`. It must not import `adapters.psar`. `charts.py` must not refer to QQQ, QLD, PSAR or fixed date windows. Add new generic chart types only for demonstrated repeat needs.

To change the renderer: update this architecture and the reporting specifications, modify the common implementation, extend tests and confirm the PSAR Golden Master. Change trade semantics in the adapter or accounting layer, not the chart constructor.


## Shared selectable four-panel chart extension

The common selectable_charts.py builder follows the PSAR panel order,
shared range, palette and execution/holding visualization. It consumes
display-ready column arrays from an adapter and switches the six active
data sources through Bokeh Select/CustomJS, rather than duplicating
figures per strategy. The multi_asset_trade_charts adapter reads archived
performance and sequential full-position fills, validates symbol/quantity
pairing, maps actual execution dates onto recorded long closes, and derives
visual drawdown and fee-net closed-trade P/L from the archived inputs.
No Runtime accounting or FFN summary is recomputed. Open positions are
separate from realized P/L. This does not alter existing OHLC-based
ReportData validation or the PSAR renderer/Golden Master.

The selectable builder enables Bokeh native windowed Y auto-ranging on
each figure and explicitly selects data renderers for its range. It uses
native horizontal and vertical navigation tools; no extra client-side
range engine or dependency is needed.


The independent gold_trend_research_report composes selectable_charts with an additional native signal plot and reorders the raw price first. It reads archived OHLC/indicator traces and uses the shared trade adapter; chart switching is standalone BokehJS. No changes to the parent renderer or Runtime.
