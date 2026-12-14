"""Standalone research pages for a FULL run archive.

The pages are deliberately read-only: canonical archive curves (prices,
performance index, actual exposure, fills) and upstream research CSVs are
displayed as archived.  Nothing here executes a strategy, matches fills to
trades, or recalculates an investment metric.  P&L, annual returns and FFN
summary rows come from the host-side analysis helper
(:mod:`backtest_lab.analysis.carryover_reporting`); the report only selects,
aligns and formats the returned values.  Technical indicators and the line-break
alternative panel are drawn only when a host-side supplier provides them.  For
a v3 run that records the optional indicator-method metadata, that supplier is
:mod:`backtest_lab.reporting.carryover_prepare`, which replays each recorded
method once per asset/fingerprint and verifies its identity; insufficient
history yields no line, never a shifted or mixed source.  Recorded case
selection/visibility metadata likewise narrows the published cases without
altering legacy archives that declare none.

Curves come from the versioned :class:`backtest_lab.full_archive.direct_read.ArchiveReader`,
which reads the physical tables of the approved v3 Run schema and of legacy
optimized v1 / physical v1 archives.  Cases belong to a page through the
canonical ``case_assets`` relationship (legacy: ``case_catalog.asset_id``),
and an ex-post matched benchmark comes from ``case_benchmarks`` (legacy:
``case_catalog.benchmark_case_id``) for event metadata only; it is never
auto-connected as a chart series.  Relative growth is derived in-memory
from each case's canonical performance index and its asset buy-and-hold index;
new runs do not persist a ``relative_paths.csv``.  Derived relative drawdown
values are never serialised into the page (no glyph, tooltip or payload); a
legacy ``relative_paths.csv`` is still accepted for a legacy v1 archive so
archived 0007 directories render unchanged, never for a v3 run.

Every page owns one asset and one shared X range.  The page serialises exactly
one date/price array for the asset and one value column per case/series in a
single shared series source, one combined fill source, and (only for cases
whose explicit metadata declares full rotation) bounded start/end annotation
sources for holding spans.  Recorded OHLC candles reuse the shared source's
date/close columns instead of serialising a second dense axis; non-currency
indicators are aligned onto that same source before their own-unit panel draws
them.  Every panel reuses those sources, so changing the primary selector only
toggles prebuilt layer visibility and no time series (and no event episode) is
duplicated per event, window, or ranking method.  An optional compare case is
drawn from the same performance/MDD/relative columns; it never duplicates the
primary case or starts a second payload.  Alternative charts reuse the same
fill source for the selected primary's actual executions.  The event matrix
keeps its archived rows once and filters them through a boolean CDS view, so
neither the method nor the window control carries a second copy of the event
payload.  P&L bars use percentage net returns (completed trades, or monthly NAV
for partial-trade/B&H cases), never a monetary axis.  Holding spans are display
geometry derived from archived sparse holdings and actual fill dates: they pair
no buy with a sell and compute no P&L.  Each existing fill row carries its own
interval kind (START/add-buy/partial-sell/EXIT, or UNKNOWN when unresolved) so
individual fills stay distinguishable without a second fill ledger.  The
archived ex-post match is not auto-connected to a chart; only an explicitly
chosen compare case is overlaid.  Tapping a row in the underperformance or
regime matrix selects that primary case and zooms the same shared range.
"""
from __future__ import annotations

import csv
import html as _html
import json
import math
import os
import sqlite3
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

from ..full_archive.direct_read import ArchiveReader
from .composer import ChartComposer
from .palette import DEFAULT_PALETTE

__all__ = [
    "ASSETS",
    "PAGE_NAMES",
    "CASE_COLORS",
    "AlternativeChart",
    "CaseMetadata",
    "CaseSpec",
    "HoldingFill",
    "HoldingInterval",
    "IndicatorLine",
    "PageData",
    "PriceData",
    "render_pages",
]

ASSETS: tuple[str, ...] = ("SPY", "QQQ", "GLD")
PAGE_NAMES = {asset: f"{asset.lower()}_research_report.html" for asset in ASSETS}

CASE_COLORS = {
    "BH": "#111827",
    "TREND2": "#2563eb",
    "TREND25": "#0d9488",
    "FIXMATCH": "#d97706",
    "FIX60": "#7c3aed",
    "FIX80": "#64748b",
}

_STYLE = """<style>
html { overflow-x: clip; }
body { margin: 0; padding: 0 18px 46px; box-sizing: border-box; overflow-x: clip; }
body > [data-root-id] > .bk-Column { max-width: 1480px; margin: 0 auto; }
.bk-data-table { font-variant-numeric: tabular-nums; }
.bk-plot, .bk-plot-wrapper, .bk-canvas { max-width: 100%; }
.bk-DataTable { overflow-x: auto; max-width: 100%; }
.opt-head { font-family: system-ui, -apple-system, "Segoe UI", sans-serif; color:#172033; }
.opt-head h1 { font-size: 25px; margin: 0 0 6px; }
.opt-head h2 { font-size: 17px; margin: 14px 0 4px; }
.opt-head p { color:#475569; margin: 4px 0; }
.opt-caution { color:#9a3412; }
.opt-control-row { flex-wrap: wrap; gap: 10px; align-items: flex-end; }
.opt-strategy-cell, .opt-compare-cell {
  flex: 1 1 calc(22% - 8px); min-width: 160px; max-width: 22%;
}
.opt-description-cell {
  flex: 1 1 calc(56% - 8px); min-width: 240px; max-width: 56%;
}
.opt-description-cell p { margin: 2px 0; font-size: 12px; line-height: 1.45; }
.opt-period-cell { flex: 0 0 auto; }
.opt-legend-row { flex-wrap: nowrap; gap: 8px; align-items: center; }
.opt-price-controls { flex-wrap: nowrap; gap: 10px; align-items: center; }
.opt-toggle { font-size: 12px; color:#475569; }
@media (max-width: 720px) {
  body { padding: 0 24px 32px; }
  .bk-toolbar { flex-wrap: wrap; max-width: 100%; }
  .bk-data-table { font-size: 11px; }
  .opt-head h1 { font-size: 21px; }
  .opt-control-row { gap: 6px; }
  .opt-strategy-cell, .opt-compare-cell {
    flex: 1 1 calc(50% - 3px); min-width: 0; max-width: calc(50% - 3px);
  }
  .opt-description-cell { flex: 1 1 100%; max-width: 100%; order: 2; }
  .opt-legend-row { gap: 6px; }
  .opt-price-controls { flex-wrap: wrap; gap: 6px; }
}
</style>"""

# Bokeh 3.10 renders ``body > [data-root-id] (display: contents) > .bk-Column``
# and its FILE template resets ``html, body`` after the preamble block.  Page
# CSS therefore goes in the postamble block, inside <head> and after Bokeh's
# own reset, so the real document body receives the gutters.  A Div model would
# be sanitised and cannot style the document.
_PAGE_TEMPLATE = """{% block preamble %}
{{ super() }}
<meta name="viewport" content="width=device-width, initial-scale=1">
{% endblock %}
{% block postamble %}
{{ super() }}
""" + _STYLE + """
{% endblock %}"""

# Bokeh 3.10 renders components in shadow DOM, so page-global selectors cannot
# size the header row.  These stylesheets are attached to the models themselves
# and reach their real shadow roots; ``:host`` is the flex item inside the row.
_CONTROL_ROW_CSS = (
    ":host { flex-wrap: wrap; } "
    "@media (max-width: 720px) { :host { gap: 6px; } }"
)
_STRATEGY_CELL_CSS = (
    ":host { flex: 1 1 calc(22% - 8px); min-width: 160px; max-width: 22%; } "
    "@media (max-width: 720px) { "
    ":host { flex: 1 1 calc(50% - 3px); min-width: 0; max-width: calc(50% - 3px); } }"
)
_COMPARE_CELL_CSS = (
    ":host { flex: 1 1 calc(22% - 8px); min-width: 160px; max-width: 22%; } "
    "@media (max-width: 720px) { "
    ":host { flex: 1 1 calc(50% - 3px); min-width: 0; max-width: calc(50% - 3px); } }"
)
_DESCRIPTION_CELL_CSS = (
    ":host { flex: 1 1 calc(56% - 8px); min-width: 240px; max-width: 56%; } "
    "p { margin: 2px 0; font-size: 12px; line-height: 1.45; } "
    "@media (max-width: 720px) { "
    ":host { flex: 1 1 100%; max-width: 100%; order: 2; } }"
)
_PERIOD_CELL_CSS = ":host { flex: 0 0 auto; }"
_LEGEND_ROW_CSS = (
    ":host { flex-wrap: nowrap; gap: 8px; align-items: center; } "
    "@media (max-width: 720px) { :host { gap: 6px; } }"
)
_LEGEND_CELL_CSS = ":host { flex: 1 1 auto; min-width: 0; }"
_PRICE_CONTROLS_CSS = (
    ":host { flex-wrap: nowrap; gap: 10px; align-items: center; } "
    "@media (max-width: 720px) { :host { flex-wrap: wrap; gap: 6px; } }"
)
_PRICE_VIEW_CELL_CSS = (
    ":host { flex: 0 0 auto; } "
    "@media (max-width: 720px) { :host { margin-left: auto; } }"
)

@dataclass(frozen=True, slots=True)
class CaseSpec:
    case_id: str
    label: str
    kind: str
    start_date: str | None
    end_date: str | None
    benchmark_case_id: str | None
    case_index: int
    asset_ids: tuple[str, ...] = ()
    # Stored case row fields used by the generic (metadata-free) description.
    strategy_id: str = ""
    revision: str = ""
    parameters_json: str = ""


@dataclass(frozen=True, slots=True)
class CaseMetadata:
    """Explicit display metadata for one case; never inferred from a name.

    ``trade_type`` is ``"full"`` only when a metadata source declares a
    full-rotation strategy (one real START/EXIT pair at a time).  Everything
    else is ``"partial"``: no holding-span connectors are drawn and P&L uses
    the monthly portfolio basis.  ``indicators`` names supplied recorded series
    to show by default for this case; ``alternative`` names a supplied
    alternative chart (for example a 3-line-break panel).
    """

    case_id: str
    label: str
    description: str
    trade_type: str
    indicators: tuple[str, ...] = ()
    alternative: str | None = None
    ex_post: bool = False


@dataclass(frozen=True, slots=True)
class PriceData:
    """Recorded close plus optional recorded OHLC for the page asset."""

    close: pd.Series
    ohlc: pd.DataFrame | None
    basis: str


@dataclass(frozen=True, slots=True)
class IndicatorLine:
    """A recorded indicator series supplied by analysis; never recomputed here."""

    key: str
    label: str
    unit: str
    basis: str
    values: pd.Series
    color: str = "#b98a42"


@dataclass(frozen=True, slots=True)
class AlternativeChart:
    """A recorded alternative-chart geometry supplied by analysis.

    ``frame`` is indexed by real dates.  ``line_break`` frames carry the block
    columns understood by :func:`backtest_lab.reporting.composer.line_break_layer`
    (``line_open``, ``line_close``, ``direction``, ``line_formed``); ``line``
    frames carry supplied ``values`` and are never computed here.
    """

    key: str
    label: str
    unit: str
    basis: str
    frame: pd.DataFrame
    chart_type: str = "line_break"

    @property
    def kind(self) -> str:
        return self.chart_type


# Archived quantities and prices are floats; these tolerances only decide a
# display classification (held vs flat) and never change an archived value.
_QTY_TOL = 1e-9
_PRICE_TOL = 1e-9

_DIRECTION_COLORS = {
    "up": "#16A34A",
    "down": "#DC2626",
    "flat": "#64748B",
}


@dataclass(frozen=True, slots=True)
class HoldingFill:
    """One archived fill assigned to a holding interval.

    ``kind`` is ``START`` for the opening buy of an interval, ``ADD`` for a
    later buy while the asset stays held, ``PARTIAL`` for a sell that leaves a
    positive position, and ``EXIT`` for a sell that closes it.
    """

    date: pd.Timestamp
    side: str
    kind: str
    quantity: float
    price: float | None
    # Position in the archived per-asset fill sequence.  It is the join key
    # back to the existing fill source, so it does not affect value equality.
    order: int | None = field(default=None, compare=False)


@dataclass(frozen=True, slots=True)
class HoldingInterval:
    """One continuous period in which a case actually held one asset.

    The interval is derived from archived sparse ``asset_holdings`` snapshots
    and actual fill dates.  It assumes no buy/sell round trip: any number of
    add-buys and partial sells share one interval until the archived holding
    returns to zero.  ``direction`` classifies the archived close change from
    ``start_date`` to ``end_date``; it is presentation only, not a return.
    ``quantity_start`` is the position after the opening transition (no buy is
    synthesized for an inherited start) and ``quantity_end`` is the current
    position for ``OPEN`` or 0 for ``EXIT``.
    """

    asset_id: str
    start_date: pd.Timestamp
    end_date: pd.Timestamp
    start_price: float | None
    end_price: float | None
    quantity_start: float
    quantity_end: float
    status: str
    direction: str
    change: float | None
    fills: tuple[HoldingFill, ...] = ()

    @property
    def is_open(self) -> bool:
        return self.status == "OPEN"

    @property
    def add_buys(self) -> tuple[HoldingFill, ...]:
        return tuple(fill for fill in self.fills if fill.kind == "ADD")

    @property
    def partial_sells(self) -> tuple[HoldingFill, ...]:
        return tuple(fill for fill in self.fills if fill.kind == "PARTIAL")

    @property
    def start_fill(self) -> HoldingFill | None:
        return next((fill for fill in self.fills if fill.kind == "START"), None)

    @property
    def exit_fill(self) -> HoldingFill | None:
        return next((fill for fill in self.fills if fill.kind == "EXIT"), None)


@dataclass(frozen=True, slots=True)
class PageData:
    asset: str
    cases: tuple[CaseSpec, ...]
    excluded: tuple[str, ...]
    price: pd.Series
    equity: Mapping[str, pd.Series]
    exposure: Mapping[str, pd.DataFrame]
    fills: Mapping[str, pd.DataFrame]
    holding_intervals: Mapping[str, tuple[HoldingInterval, ...]]
    relative: Mapping[str, pd.DataFrame]
    events: Mapping[str, tuple[dict[str, Any], ...]]
    regimes: Mapping[str, tuple[dict[str, Any], ...]]
    initial_case: str
    bh_case: str
    research_dir: Path
    case_rows: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    metadata: Mapping[str, CaseMetadata] = field(default_factory=dict)
    ohlc: pd.DataFrame | None = None
    price_basis: str = "recorded close"
    analysis: Mapping[str, Any] = field(default_factory=dict)
    annual: Mapping[str, pd.DataFrame] | None = None
    indicators: Mapping[str, IndicatorLine] = field(default_factory=dict)
    alternative: Mapping[str, AlternativeChart] = field(default_factory=dict)
    notes: tuple[str, ...] = ()
    provisional: bool = False
    notice: str = ""
    initial_indicators: tuple[str, ...] = ()
    method_windows: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    methods: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)

    @property
    def case_ids(self) -> list[str]:
        return [case.case_id for case in self.cases]

    def case(self, case_id: str) -> CaseSpec:
        for case in self.cases:
            if case.case_id == case_id:
                return case
        raise KeyError(case_id)

    def matched_case(self, case_id: str) -> str | None:
        """Ex-post fixed-exposure comparison, never a tradable claim."""
        direct = self.case(case_id).benchmark_case_id
        if direct and direct in self.equity and direct != case_id:
            return direct
        for case in self.cases:
            if case.benchmark_case_id == case_id and case.case_id in self.equity:
                return case.case_id
        return None


# ---------------------------------------------------------------------------
# Input loading
# ---------------------------------------------------------------------------


def _connect(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    if not path.is_file():
        raise FileNotFoundError(f"SQLite archive not found: {path}")
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    connection.execute("PRAGMA query_only = ON")
    return connection


def _flag(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, (bool, int, float)):
        return bool(value)
    return str(value).strip().lower() in {"1", "true", "yes", "y", "ex_post"}


def _case_asset_rows(reader: ArchiveReader, case_id: str) -> list[Mapping[str, Any]]:
    rows = reader.case_assets(case_id)
    return [row for row in rows if isinstance(row, Mapping)]


def _asset_symbol(row: Mapping[str, Any]) -> str:
    return str(
        row.get("symbol")
        or row.get("asset_key")
        or row.get("asset_id")
        or ""
    ).strip()


def _matched_benchmark(
    reader: ArchiveReader, case_id: str, row: Mapping[str, Any]
) -> str | None:
    candidates = []
    for benchmark in reader.benchmarks(case_id):
        if not isinstance(benchmark, Mapping):
            continue
        target = benchmark.get("benchmark_case_id")
        if not target or str(target) == case_id:
            continue
        benchmark_type = str(benchmark.get("benchmark_type") or "").strip().lower()
        if not _flag(benchmark.get("is_ex_post")):
            continue
        if benchmark_type in {"buy_and_hold", "buy_hold", "bh", "benchmark"}:
            continue
        candidates.append(str(target))
    if not candidates:
        legacy = row.get("benchmark_case_id")
        return None if legacy is None else str(legacy)
    return sorted(candidates)[0]


def _case_specs(source: "ArchiveReader | sqlite3.Connection", asset: str) -> tuple[list[CaseSpec], list[str]]:
    """Return publishable cases for an asset from the versioned reader.

    ``source`` may be an :class:`ArchiveReader` or an open connection; the
    connection form is kept for callers of the original helper.  A case
    belongs to an asset when one of its canonical ``case_assets`` rows names
    that asset; the matched benchmark is the case's ex-post benchmark link.
    """
    reader = source if isinstance(source, ArchiveReader) else ArchiveReader(source)
    rows: list[tuple[Mapping[str, Any], list[str]]] = []
    for row in reader.cases():
        if not isinstance(row, Mapping):
            continue
        case_id = str(row.get("case_id") or "")
        if not case_id:
            continue
        assets = _case_asset_rows(reader, case_id)
        asset_ids = tuple(
            str(link.get("asset_id"))
            for link in assets
            if link.get("asset_id") is not None and _asset_symbol(link).upper() == asset.upper()
        )
        if not asset_ids:
            continue
        rows.append((row, sorted(set(asset_ids))))
    if not rows:
        raise ValueError(f"No publishable cases for asset {asset!r}")

    def index_key(item: tuple[Mapping[str, Any], list[str]]) -> tuple[Any, ...]:
        row = item[0]
        raw_index = row.get("case_index")
        return (
            raw_index is None,
            int(raw_index or 0),
            str(row.get("case_id") or ""),
        )

    rows.sort(key=index_key)
    specs: list[CaseSpec] = []
    for position, (row, asset_ids) in enumerate(rows):
        case_id = str(row.get("case_id"))
        specs.append(
            CaseSpec(
                case_id=case_id,
                label=str(row.get("label") or case_id),
                kind=str(row.get("kind") or row.get("case_kind") or ""),
                start_date=None if row.get("start_date") is None else str(row["start_date"]),
                end_date=None if row.get("end_date") is None else str(row["end_date"]),
                benchmark_case_id=_matched_benchmark(reader, case_id, row),
                case_index=int(row.get("case_index") or position),
                asset_ids=tuple(asset_ids),
                strategy_id=str(row.get("strategy_id") or ""),
                revision=str(row.get("revision") or ""),
                parameters_json=str(row.get("parameters_json") or ""),
            )
        )
    excluded = [
        case.case_id
        for case in specs
        if case.kind.upper().startswith("CONTRA") or "CONTRA" in case.case_id.upper()
    ]
    excluded_set = set(excluded)
    allowed = tuple(
        case
        for case in specs
        if case.case_id not in excluded_set
        and case.benchmark_case_id not in excluded_set
    )
    if not allowed:
        raise ValueError(f"All cases for {asset} were excluded")
    return list(allowed), excluded


def _price_series(reader: ArchiveReader, asset_id: str) -> pd.Series:
    rows = reader.prices(asset_id)
    if not rows:
        raise ValueError(f"No input_prices rows for asset {asset_id!r}")
    dates = [pd.Timestamp(row[0]) for row in rows]
    closes = [float(row[1]) for row in rows]
    series = pd.Series(closes, index=pd.DatetimeIndex(dates), dtype=float)
    series = series.sort_index()
    if series.index.has_duplicates or series.index.hasnans or not series.index.is_monotonic_increasing:
        raise ValueError(f"Unordered or duplicate prices for {asset_id}")
    return series


def _input_price_columns(reader: ArchiveReader) -> frozenset[str]:
    rows = reader.execute("PRAGMA table_info(input_prices)")
    return frozenset(str(row[1]) for row in rows)


def _ohlc_frame(reader: ArchiveReader, asset_id: str) -> pd.DataFrame | None:
    """Recorded OHLC rows for one asset, or ``None`` when the archive has none.

    Only columns that physically exist are selected.  A row is usable as a
    candle only when Open/High/Low/Close are all finite and internally
    consistent; unusable rows are dropped.  No value is synthesised, and an
    archive without the three extra columns returns ``None`` so the page can
    disable the candle view and explain why.
    """
    columns = _input_price_columns(reader)
    needed = {"open", "high", "low", "close"}
    if not needed <= columns or not reader.layout().integer_keys:
        return None
    rows = reader.execute(
        "SELECT p.timestamp, p.open, p.high, p.low, p.close "
        "FROM input_prices AS p JOIN assets AS a ON a.asset_pk = p.asset_pk "
        "WHERE a.asset_id = ? ORDER BY p.timestamp",
        (asset_id,),
    )
    records = []
    for stamp, opening, high, low, closing in rows:
        values = [_finite(value) for value in (opening, high, low, closing)]
        if any(value is None for value in values):
            continue
        open_value, high_value, low_value, close_value = values
        if high_value < max(open_value, close_value):
            continue
        if low_value > min(open_value, close_value):
            continue
        records.append((pd.Timestamp(stamp), open_value, high_value, low_value, close_value))
    if not records:
        return None
    frame = pd.DataFrame(
        records, columns=["date", "Open", "High", "Low", "Close"]
    ).set_index("date")
    if frame.index.has_duplicates or frame.index.hasnans:
        raise ValueError(f"Unordered or duplicate OHLC rows for {asset_id}")
    return frame.sort_index()


def _price_frame(reader: ArchiveReader, asset_id: str) -> PriceData:
    close = _price_series(reader, asset_id)
    ohlc = _ohlc_frame(reader, asset_id)
    basis = "recorded input Close"
    if ohlc is not None:
        basis = "recorded input OHLC (Close line and candle share the same rows)"
    return PriceData(close=close, ohlc=ohlc, basis=basis)


def _equity_series(
    reader: ArchiveReader, case_ids: Sequence[str]
) -> dict[str, pd.Series]:
    """Stored canonical performance index per case (includes the pre-start anchor)."""
    out: dict[str, pd.Series] = {}
    for case_id in case_ids:
        rows = reader.equity(case_id)
        if not rows:
            continue
        index = [pd.Timestamp(row[0]) for row in rows]
        values = [
            float("nan") if row[2] is None else float(row[2])
            for row in rows
        ]
        series = pd.Series(values, index=pd.DatetimeIndex(index), dtype=float)
        if series.index.has_duplicates:
            # The reader keeps the pre-start anchor distinct from daily rows;
            # collapse an exact legacy duplicate defensively.
            duplicated = series.index[series.index.duplicated()]
            for stamp in duplicated:
                block = series.loc[[stamp]]
                if not np.allclose(
                    block.to_numpy(dtype=float),
                    block.iloc[0],
                    rtol=0.0,
                    atol=0.0,
                    equal_nan=True,
                ):
                    raise ValueError(f"Conflicting equity rows at {stamp} for {case_id}")
            series = series[~series.index.duplicated(keep="first")]
        if series.index.hasnans or not series.index.is_monotonic_increasing:
            raise ValueError(f"Unordered equity series for {case_id}")
        out[str(case_id)] = series.sort_index()
    return out


def _aggregate_exposure_frame(rows: Sequence[Sequence[Any]]) -> pd.DataFrame:
    """Legacy aggregate target/actual weights keyed by timestamp."""
    if not rows:
        return pd.DataFrame(columns=["target_weight", "actual_weight"])
    frame = pd.DataFrame(
        [
            (
                pd.Timestamp(row[0]),
                None if row[1] is None else float(row[1]),
                None if row[2] is None else float(row[2]),
            )
            for row in rows
        ],
        columns=["date", "target_weight", "actual_weight"],
    )
    frame["date"] = pd.to_datetime(frame["date"], errors="raise")
    grouped = (
        frame.groupby("date", sort=True)[["target_weight", "actual_weight"]]
        .sum(min_count=1)
    )
    if grouped.index.has_duplicates or grouped.index.hasnans:
        raise ValueError("Unordered exposure series")
    return grouped


def _state_exposure_frame(rows: Sequence[Any]) -> pd.DataFrame:
    """Authoritative aggregate exposure from ``case_state`` (v3 only).

    The pre-start anchor is cash only and has no invested exposure; it is not
    plotted.  ``target_exposure`` stays NULL until a strategy defines one.
    """
    if not rows:
        return pd.DataFrame(columns=["target_weight", "actual_weight"])
    records = [
        (
            pd.Timestamp(row[0]),
            None if row[6] is None else float(row[6]),
            float(row[5]),
        )
        for row in rows
        if not _flag(row[7])
    ]
    if not records:
        return pd.DataFrame(columns=["target_weight", "actual_weight"])
    frame = pd.DataFrame(records, columns=["date", "target_weight", "actual_weight"])
    frame = frame.sort_values("date").set_index("date")
    if frame.index.has_duplicates or frame.index.hasnans:
        raise ValueError("Duplicate case_state timestamps")
    return frame


def _sparse_exposure_frame(rows: Sequence[Any]) -> pd.DataFrame:
    """Sum actual holdings weights when only sparse asset rows exist.

    The final reader exposes no per-day target weight; a target layer is only
    available from a legacy aggregate ``position_weights`` table.
    """
    if not rows:
        return pd.DataFrame(columns=["target_weight", "actual_weight"])
    frame = pd.DataFrame(
        [
            (pd.Timestamp(row[1]), None, float(row[5]))
            for row in rows
            if row[5] is not None
        ],
        columns=["date", "target_weight", "actual_weight"],
    )
    if frame.empty:
        return pd.DataFrame(columns=["target_weight", "actual_weight"])
    frame = frame.sort_values("date").set_index("date")
    grouped = frame.groupby(level=0, sort=True)[["target_weight", "actual_weight"]].sum(
        min_count=1
    )
    if grouped.index.has_duplicates or grouped.index.hasnans:
        raise ValueError("Unordered exposure series")
    return grouped


def _has_table(connection: sqlite3.Connection, name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def _has_indicator_metadata(connection: sqlite3.Connection) -> bool:
    """True when the optional v3 method-metadata tables carry at least one row."""

    if not (
        _has_table(connection, "indicator_series")
        and _has_table(connection, "case_indicator_series")
    ):
        return False
    row = connection.execute(
        "SELECT 1 FROM indicator_series LIMIT 1"
    ).fetchone()
    return row is not None


def _exposure_frames(
    reader: ArchiveReader,
    connection: sqlite3.Connection,
    case_ids: Sequence[str],
) -> dict[str, pd.DataFrame]:
    """Canonical aggregate exposure; legacy aggregate/sparse holdings otherwise.

    v3 stores the authoritative post-fill ``actual_exposure`` and optional
    ``target_exposure`` once per case/timestamp in ``case_state``.  A legacy
    optimized/physical v1 archive keeps its aggregate ``position_weights``
    table when present; otherwise sparse asset holdings are summed and no
    target layer is claimed.  Neither legacy path is used by a v3 run.
    """
    case_state = reader.layout().case_state
    out: dict[str, pd.DataFrame] = {}
    for case_id in case_ids:
        if case_state:
            frame = _state_exposure_frame(reader.state(case_id))
        elif _has_table(connection, "position_weights"):
            frame = _aggregate_exposure_frame(
                connection.execute(
                    "SELECT timestamp, target_weight, actual_weight FROM position_weights "
                    "WHERE case_id = ? ORDER BY timestamp",
                    (case_id,),
                ).fetchall()
            )
        else:
            frame = _sparse_exposure_frame(reader.holdings(case_id))
        if not frame.empty:
            out[str(case_id)] = frame
    return out


def _optional_number(value: Any) -> float:
    return float("nan") if value is None else float(value)


def _fill_frames(
    reader: ArchiveReader,
    cases: Sequence[CaseSpec],
    *,
    asset_id: str | None = None,
) -> dict[str, pd.DataFrame]:
    """Actual fills for each case, limited to the page asset's series.

    A case can hold a signal asset and trade a different instrument; fills for
    another asset's price series must not be drawn on this page's price panel.
    ``asset_id`` pins the panel's asset; without it only the case's own linked
    assets are kept.
    """
    out: dict[str, pd.DataFrame] = {}
    for case in cases:
        allowed = (
            {str(asset_id)}
            if asset_id is not None
            else (set(case.asset_ids) if case.asset_ids else None)
        )
        records = []
        for row in reader.fills(case.case_id):
            if allowed is not None and str(row[1]) not in allowed:
                continue
            records.append(
                (
                    pd.Timestamp(row[0]),
                    str(row[1]),
                    str(row[2]),
                    float(row[3]),
                    float(row[4]),
                    _optional_number(row[5]),
                    _optional_number(row[6]),
                )
            )
        if not records:
            continue
        frame = pd.DataFrame(
            records,
            columns=[
                "date", "asset_id", "side", "quantity", "fill_price", "fee",
                "notional",
            ],
        )
        frame = frame.sort_values("date", kind="stable").reset_index(drop=True)
        out[case.case_id] = frame
    return out


def _finite(value: Any) -> float | None:
    """A finite float or ``None``; never raises for archived blanks."""
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _row_value(row: Any, index: int, *names: str) -> Any:
    if isinstance(row, Mapping):
        for name in names:
            if name in row:
                return row[name]
        return None
    return row[index]


def _asof_price(price: pd.Series | None, stamp: pd.Timestamp) -> float | None:
    """Archived close on ``stamp`` or the last close at or before it."""
    if price is None or price.empty:
        return None
    series = price.sort_index()
    if stamp in series.index:
        return _finite(series.loc[stamp])
    earlier = series.index[series.index <= stamp]
    if len(earlier) == 0:
        return None
    return _finite(series.loc[earlier[-1]])


def _price_move(
    start_price: float | None, end_price: float | None
) -> tuple[str, float | None]:
    """Classify an archived close move as ``up``/``down``/``flat``.

    A missing side has no observed move and is reported as ``flat`` with no
    percentage.  A zero start price still yields a direction from the absolute
    delta, but no relative change (no division by zero).
    """
    if start_price is None or end_price is None:
        return "flat", None
    delta = end_price - start_price
    scale = max(abs(start_price), abs(end_price))
    tolerance = scale * _PRICE_TOL if scale > 0.0 else _QTY_TOL
    if delta > tolerance:
        direction = "up"
    elif delta < -tolerance:
        direction = "down"
    else:
        direction = "flat"
    change = delta / start_price if start_price != 0.0 else None
    return direction, change


def _fill_events(frame: pd.DataFrame | None) -> dict[str, list[dict[str, Any]]]:
    """Actual fills grouped by logical asset, preserving intraday order."""
    events: dict[str, list[dict[str, Any]]] = defaultdict(list)
    if frame is None or getattr(frame, "empty", True):
        return events
    has_asset = "asset_id" in frame.columns
    for row in frame.itertuples(index=False):
        stamp = pd.Timestamp(getattr(row, "date"))
        if pd.isna(stamp):
            continue
        side = str(getattr(row, "side", "")).strip().lower()
        quantity = _finite(getattr(row, "quantity", None))
        if side not in {"buy", "sell"} or quantity is None or quantity <= 0.0:
            continue
        asset = ""
        if has_asset:
            raw_asset = getattr(row, "asset_id")
            asset = "" if raw_asset is None else str(raw_asset)
        events[asset].append(
            {
                "date": stamp,
                "side": side,
                "quantity": quantity,
                "price": _finite(getattr(row, "fill_price", None)),
                "order": len(events[asset]),
            }
        )
    return events


def _price_for_asset(
    price: pd.Series | Mapping[str, pd.Series] | None, asset: str
) -> pd.Series | None:
    """Resolve the archived close series that belongs to ``asset``."""
    if price is None:
        return None
    if isinstance(price, pd.Series):
        return price
    return price.get(asset)


def _finalize_interval(
    asset: str,
    span: Mapping[str, Any],
    status: str,
    price: pd.Series | None,
) -> HoldingInterval:
    start_price = _asof_price(price, span["start_date"])
    end_price = _asof_price(price, span["end_date"])
    direction, change = _price_move(start_price, end_price)
    return HoldingInterval(
        asset_id=asset,
        start_date=span["start_date"],
        end_date=span["end_date"],
        start_price=start_price,
        end_price=end_price,
        quantity_start=span["start_qty"],
        quantity_end=span["end_qty"],
        status=status,
        direction=direction,
        change=change,
        fills=tuple(span["fills"]),
    )


def _holding_intervals(
    holdings: Sequence[Any],
    fills: pd.DataFrame | None,
    *,
    asset_ids: Sequence[str] | None = None,
    observation_index: pd.DatetimeIndex | None = None,
    price: pd.Series | Mapping[str, pd.Series] | None = None,
    quantity_tolerance: float = _QTY_TOL,
    complete_observations: bool = False,
) -> tuple[HoldingInterval, ...]:
    """Selected case's actual per-asset holding intervals from archived rows.

    ``holdings`` are canonical sparse holdings rows (timestamp, asset_id,
    quantity at indexes 1-3, or a mapping with those keys).  When the asset
    has holdings rows, a timestamp with no row means zero for it: the sparse
    v3 table stores only actual nonzero positions.  ``observation_index``
    supplies the case's valuation dates so a gap is not bridged.

    ``complete_observations`` states whether every observation date is an
    authoritative complete holdings snapshot.  Native v3 ``case_state`` is
    complete, so a missing row is zero even for an asset that has no holdings
    rows anywhere; a fill that leaves no recorded holding is closed at that
    observation without a fabricated EXIT fill and is never marked OPEN.  A
    legacy archive with no holdings coverage passes ``False``: only explicit
    holding rows are state evidence, so fills alone may define the span.

    Fills are applied in archived order starting from the previous snapshot,
    so a day's real sequence decides the classification: the buy that enters
    from zero is ``START``, later buys are add-buys, each sell is a
    ``PARTIAL`` while the running position stays positive, and only the sell
    that reaches zero is ``EXIT``.  A same-day entry and exit is retained
    even when the end-of-day snapshot is zero.  Two same-day sells therefore
    end with one EXIT, and a same-day full exit followed by a re-buy starts a
    second interval at that date even when the end-of-day snapshot is
    positive.  Add-buys and partial sells never split an interval and no buy
    is paired with a sell.  A sell with no observed position is rejected and
    creates no short span.  An interval still held at the case's last
    valuation date is ``OPEN`` and clipped there.  ``direction`` compares the
    respective asset's archived closes at the interval start and end only;
    ``price`` may be one Series for a single-asset page or a mapping keyed by
    asset id.
    """
    allowed = {str(value) for value in asset_ids} if asset_ids else None
    states: dict[str, dict[pd.Timestamp, float]] = defaultdict(dict)
    for row in holdings:
        asset = str(_row_value(row, 2, "asset_id") or "")
        if not asset or (allowed is not None and asset not in allowed):
            continue
        stamp = pd.Timestamp(_row_value(row, 1, "timestamp"))
        if pd.isna(stamp):
            continue
        quantity = _finite(_row_value(row, 3, "quantity"))
        if quantity is None:
            continue
        states[asset][stamp] = 0.0 if abs(quantity) <= quantity_tolerance else quantity

    observations = pd.DatetimeIndex([]) if observation_index is None else pd.DatetimeIndex(
        observation_index
    )
    observations = observations[~observations.isna()].unique().sort_values()
    fill_events = _fill_events(fills)

    intervals: list[HoldingInterval] = []
    fill_assets = {
        asset
        for asset in fill_events
        if asset and (allowed is None or asset in allowed)
    }
    for asset in sorted(set(states) | fill_assets):
        asset_states = states.get(asset, {})
        asset_fills = sorted(
            list(fill_events.get(asset, ())) + list(fill_events.get("", ())),
            key=lambda fill: fill["date"],
        )
        has_snapshots = bool(asset_states)
        # A same-day START->EXIT can leave only a zero end-of-day snapshot;
        # the fills are still a real interval.  Skip only when neither a
        # positive snapshot nor a fill exists.  A fill-only asset has no
        # holdings source at all, so its fills alone define the span.
        if has_snapshots:
            if not asset_fills and not any(
                abs(value) > quantity_tolerance for value in asset_states.values()
            ):
                continue
        elif not asset_fills:
            continue
        # Native v3 observations are complete, so every observation date is
        # an authoritative snapshot and a missing row is zero.  For a legacy
        # archive without holdings coverage only explicit rows are evidence;
        # fills alone may still define the span.
        snapshot_dates = (
            set(observations) | set(asset_states)
            if complete_observations
            else set(asset_states)
        )
        timeline = (
            observations.union(pd.DatetimeIndex(sorted(asset_states)))
            .union(pd.DatetimeIndex(sorted({fill["date"] for fill in asset_fills})))
            .sort_values()
        )
        if timeline.empty:
            continue
        state_at: dict[pd.Timestamp, float | None] = {
            stamp: (
                float(asset_states.get(stamp, 0.0))
                if stamp in snapshot_dates
                else None
            )
            for stamp in timeline
        }
        fills_by_date: dict[pd.Timestamp, list[dict[str, Any]]] = defaultdict(list)
        for fill in asset_fills:
            fills_by_date[fill["date"]].append(fill)
        asset_price = _price_for_asset(price, asset)

        current = 0.0
        open_span: dict[str, Any] | None = None
        for day in timeline:
            # Apply actual fills in archived order.  Only real fills create
            # START/ADD/PARTIAL/EXIT transitions; nothing is synthesized.
            for fill in fills_by_date.get(day, ()):
                if fill["side"] == "buy":
                    if open_span is None or abs(current) <= quantity_tolerance:
                        if open_span is not None:
                            open_span["end_date"] = day
                            open_span["end_qty"] = 0.0
                            intervals.append(
                                _finalize_interval(
                                    asset, open_span, "EXIT", asset_price
                                )
                            )
                            open_span = None
                        current += fill["quantity"]
                        open_span = {
                            "start_date": day,
                            "start_qty": current,
                            "end_qty": current,
                            "fills": [
                                HoldingFill(
                                    date=day,
                                    side="buy",
                                    kind="START",
                                    quantity=fill["quantity"],
                                    price=fill["price"],
                                    order=fill["order"],
                                )
                            ],
                        }
                    else:
                        current += fill["quantity"]
                        open_span["end_qty"] = current
                        open_span["fills"].append(
                            HoldingFill(
                                date=day,
                                side="buy",
                                kind="ADD",
                                quantity=fill["quantity"],
                                price=fill["price"],
                                order=fill["order"],
                            )
                        )
                else:
                    if open_span is None or abs(current) <= quantity_tolerance:
                        # A sell without an observed position remains a
                        # visible fill marker but creates no short span.
                        continue
                    remaining = current - fill["quantity"]
                    if remaining > quantity_tolerance:
                        current = remaining
                        open_span["end_qty"] = current
                        open_span["fills"].append(
                            HoldingFill(
                                date=day,
                                side="sell",
                                kind="PARTIAL",
                                quantity=fill["quantity"],
                                price=fill["price"],
                                order=fill["order"],
                            )
                        )
                    else:
                        open_span["fills"].append(
                            HoldingFill(
                                date=day,
                                side="sell",
                                kind="EXIT",
                                quantity=fill["quantity"],
                                price=fill["price"],
                                order=fill["order"],
                            )
                        )
                        open_span["end_date"] = day
                        open_span["end_qty"] = 0.0
                        intervals.append(
                            _finalize_interval(asset, open_span, "EXIT", asset_price)
                        )
                        open_span = None
                        current = 0.0

            archived = state_at[day]
            if archived is None:
                continue
            if abs(archived) <= quantity_tolerance:
                if open_span is not None:
                    open_span["end_date"] = day
                    open_span["end_qty"] = 0.0
                    intervals.append(
                        _finalize_interval(asset, open_span, "EXIT", asset_price)
                    )
                    open_span = None
                current = 0.0
            elif open_span is None:
                # A position with no opening fill (archive start or an
                # unreconciled snapshot).  The span is real; no fake buy.
                current = archived
                open_span = {
                    "start_date": day,
                    "start_qty": archived,
                    "end_qty": archived,
                    "fills": [],
                }
            else:
                # The archived snapshot is authoritative; reconcile a missing
                # or extra fill without inventing one.
                current = archived
                open_span["end_qty"] = archived

        if open_span is not None:
            last_observation = (
                observations[-1] if len(observations) else timeline[-1]
            )
            open_span["end_date"] = last_observation
            archived_last = state_at.get(last_observation)
            open_span["end_qty"] = (
                float(archived_last) if archived_last is not None else current
            )
            intervals.append(
                _finalize_interval(asset, open_span, "OPEN", asset_price)
            )
    return tuple(intervals)


def _column(fields: set[str], *candidates: str) -> str | None:
    for name in candidates:
        if name in fields:
            return name
    return None


def _number(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _timestamp(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        stamp = pd.Timestamp(value)
    except (TypeError, ValueError):
        return None
    if pd.isna(stamp):
        return None
    return int(stamp.value // 1_000_000)


def _read_relative_paths(path: Path, allowed: set[str]) -> dict[str, pd.DataFrame]:
    """Legacy archived relative paths (kept for 0007 render compatibility)."""
    if not path.is_file():
        raise FileNotFoundError(f"Missing upstream relative path series: {path}")
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        fields = set(reader.fieldnames or ())
        date_col = _column(fields, "date", "timestamp")
        rel_perf = _column(fields, "relative_performance", "relative_perf", "relative_index")
        rel_dd = _column(fields, "relative_drawdown", "relative_dd")
        strategy_dd = _column(fields, "strategy_drawdown", "strategy_dd", "absolute_drawdown")
        benchmark_dd = _column(fields, "benchmark_drawdown", "benchmark_dd", "bh_drawdown")
        missing = [
            name
            for name, column in (
                ("date", date_col),
                ("relative_performance", rel_perf),
                ("relative_drawdown", rel_dd),
                ("strategy_drawdown", strategy_dd),
                ("benchmark_drawdown", benchmark_dd),
            )
            if column is None
        ]
        if missing:
            raise ValueError(
                "relative_paths.csv is missing required columns: " + ", ".join(missing)
            )
        buckets: dict[str, dict[str, list[Any]]] = defaultdict(
            lambda: {"date": [], "relative_performance": [], "relative_drawdown": [],
                     "strategy_drawdown": [], "benchmark_drawdown": []}
        )
        for row in reader:
            case_id = str(row.get("case_id") or "")
            if case_id not in allowed:
                continue
            stamp = _timestamp(row.get(date_col))
            if stamp is None:
                continue
            bucket = buckets[case_id]
            bucket["date"].append(stamp)
            bucket["relative_performance"].append(_number(row.get(rel_perf)))
            bucket["relative_drawdown"].append(_number(row.get(rel_dd)))
            bucket["strategy_drawdown"].append(_number(row.get(strategy_dd)))
            bucket["benchmark_drawdown"].append(_number(row.get(benchmark_dd)))
    out: dict[str, pd.DataFrame] = {}
    for case_id, bucket in buckets.items():
        frame = pd.DataFrame(bucket).dropna(subset=["date"]).sort_values("date")
        if frame["date"].duplicated().any():
            raise ValueError(f"Duplicate relative path timestamps for {case_id}")
        frame["date"] = pd.to_datetime(frame["date"], unit="ms")
        out[case_id] = frame.set_index("date")
    return out


def _pct(value: float | None) -> str:
    return "—" if value is None else f"{value:+.2%}"


def _date(value: Any) -> str:
    if value is None or value == "":
        return "—"
    stamp = pd.Timestamp(value)
    return "—" if pd.isna(stamp) else stamp.strftime("%Y-%m-%d")


def _count(value: Any) -> str:
    number = _number(value)
    return "—" if number is None else str(int(number))


def _exposure_range(row: Mapping[str, Any]) -> str:
    low = _number(row.get("min_exposure"))
    high = _number(row.get("max_exposure"))
    if low is None and high is None:
        return "—"
    return f"{_pct(low)} – {_pct(high)}"


def _event_row(
    row: Mapping[str, Any], fields: set[str], *,
    allowed: set[str] | None = None,
) -> dict[str, Any]:
    start = row.get("start_date")
    end = row.get("end_date")
    trough = row.get("trough_date")
    recovery = row.get("recovery_date")
    is_open = str(row.get("is_open", "")).strip().lower() in {"1", "true", "yes", "open"}
    if is_open:
        status = "open"
    elif recovery:
        status = "recovered " + _date(recovery)
    else:
        status = "closed"
    date_text = _date(start)
    if trough:
        date_text += " → " + _date(trough)
    if end:
        date_text += " → " + _date(end)
    episode = _count(row.get("episode_duration"))
    peak = _count(row.get("peak_to_trough_duration"))
    duration = "— / —" if episode == "—" and peak == "—" else f"{episode} / {peak}"
    matched_case = str(row.get("matched_comparator_case_id") or "")
    raw_matched_case = matched_case
    # A comparator that is private/excluded/retired must never be named in a
    # published payload; its archived return/excess may still be summarised.
    if matched_case and allowed is not None and matched_case not in allowed:
        matched_case = ""
    matched_return = _number(row.get("matched_return"))
    matched_excess = _number(row.get("matched_excess"))
    if not matched_case and matched_return is None and matched_excess is None:
        matched = "—"
    else:
        matched = (
            (matched_case or "matched")
            + f" · {_pct(matched_return)} / {_pct(matched_excess)} (ex-post)"
        )
    related = str(row.get("related_period_ids") or "")
    return {
        "period_id": str(row.get("period_id") or "—"),
        "method": str(row.get("method") or "—"),
        "window_label": str(row.get("window_sessions") or "—"),
        "rank_label": str(row.get("rank") or "—"),
        "dates": date_text,
        "return_display": _pct(_number(row.get(_column(fields, "strategy_return", "return")))),
        "excess_display": _pct(
            _number(row.get(_column(fields, "excess_return", "relative_return")))
        ),
        "relative_display": _pct(_number(row.get("relative_return"))),
        "mdd_display": _pct(
            _number(
                row.get(
                    _column(fields, "mdd_improvement", "drawdown_improvement", "mdd_delta")
                )
            )
        ),
        "exposure_display": _pct(_number(row.get(_column(fields, "avg_exposure", "start_exposure")))),
        "exposure_range_display": _exposure_range(row),
        "trades_display": f"{_count(row.get('buy_count'))} / {_count(row.get('sell_count'))}",
        "duration_display": duration,
        "related_display": related.replace(";", "; ") if related else "—",
        "matched_display": matched,
        "matched_case_id": raw_matched_case,
        "status": status,
        "start_ms": _timestamp(start),
        "end_ms": _timestamp(end),
    }


def _read_events(path: Path, allowed: set[str]) -> dict[str, tuple[dict[str, Any], ...]]:
    """Archived underperformance rows; an absent file means not supplied."""
    if not path.is_file():
        return {}
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        fields = set(reader.fieldnames or ())
        required = {"case_id", "method", "rank", "window_sessions", "period_id",
                    "start_date", "end_date"}
        missing = sorted(required - fields)
        if missing:
            raise ValueError("underperformance_periods.csv missing columns: " + ", ".join(missing))
        buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in reader:
            case_id = str(row.get("case_id") or "")
            if case_id not in allowed:
                continue
            buckets[case_id].append(_event_row(row, fields, allowed=allowed))
    out: dict[str, tuple[dict[str, Any], ...]] = {}
    for case_id, rows in buckets.items():
        rows.sort(key=lambda item: (
            item["method"], item["window_label"], item["rank_label"], item["period_id"]
        ))
        out[case_id] = tuple(rows)
    return out


def _published_event_rows(
    rows: Sequence[Mapping[str, Any]], allowed: set[str]
) -> tuple[dict[str, Any], ...]:
    """Drop the internal comparator id and any unpublished comparator name."""
    out: list[dict[str, Any]] = []
    for row in rows:
        raw = str(row.get("matched_case_id") or "")
        item = {key: value for key, value in row.items() if key != "matched_case_id"}
        if raw and raw not in allowed:
            display = str(item.get("matched_display") or "")
            if display.startswith(raw):
                item["matched_display"] = "matched" + display[len(raw):]
        out.append(item)
    return tuple(out)


def _regime_row(row: Mapping[str, Any], fields: set[str]) -> dict[str, Any]:
    start = row.get("start_date")
    end = row.get("end_date")
    requested_start = row.get("requested_start", row.get("requested_start_date"))
    requested_end = row.get("requested_end", row.get("requested_end_date"))
    requested = "—"
    if requested_start or requested_end:
        requested = f"{_date(requested_start)} → {_date(requested_end)}"
    raw_partial = row.get("is_partial")
    partial = "—" if raw_partial in (None, "") else (
        "yes" if str(raw_partial).strip().lower() in {"1", "true", "yes"} else "no"
    )
    coverage = row.get("coverage_status")
    if coverage:
        partial = f"{partial} · {coverage}"
    return {
        "regime_id": str(row.get("regime_id") or "—"),
        "rule_id": str(row.get("rule_id") or "—"),
        "window": f"{_date(start)} → {_date(end)}",
        "requested": requested,
        "asset_display": _pct(_number(row.get("asset_return"))),
        "strategy_display": _pct(_number(row.get("strategy_return"))),
        "benchmark_display": _pct(_number(row.get("benchmark_return"))),
        "relative_display": _pct(_number(row.get("relative_return"))),
        "exposure_display": _pct(_number(row.get(_column(fields, "avg_exposure", "average_exposure")))),
        "exposure_range_display": _exposure_range(row),
        "trades_display": f"{_count(row.get('buy_count'))} / {_count(row.get('sell_count'))}",
        "observations": str(row.get("n_observations") or "—"),
        "partial": partial,
        "start_ms": _timestamp(start),
        "end_ms": _timestamp(end),
    }


def _read_regimes(path: Path, allowed: set[str]) -> dict[str, tuple[dict[str, Any], ...]]:
    """Archived regime rows; an absent file means not supplied."""
    if not path.is_file():
        return {}
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        fields = set(reader.fieldnames or ())
        required = {"case_id", "regime_id", "rule_id", "n_observations",
                    "start_date", "end_date", "asset_return", "strategy_return",
                    "benchmark_return", "relative_return", "avg_exposure"}
        missing = sorted(required - fields)
        if missing:
            raise ValueError("regime.csv missing columns: " + ", ".join(missing))
        buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in reader:
            case_id = str(row.get("case_id") or "")
            if case_id not in allowed:
                continue
            buckets[case_id].append(_regime_row(row, fields))
    out: dict[str, tuple[dict[str, Any], ...]] = {}
    for case_id, rows in buckets.items():
        rows.sort(key=lambda item: (item["start_ms"] or 0, item["regime_id"]))
        out[case_id] = tuple(rows)
    return out


def _normalise(values: np.ndarray) -> np.ndarray:
    """First finite positive value becomes 100; matches the archived periods path."""
    array = np.asarray(values, dtype=float)
    finite = np.isfinite(array) & (array > 0.0)
    if not finite.any():
        return np.full(array.shape, np.nan, dtype=float)
    start = float(array[int(np.argmax(finite))])
    return array / start * 100.0


def _drawdown_series(values: np.ndarray) -> np.ndarray:
    """Global high-water-mark drawdown; NaN stays NaN, non-finite ignored by the HWM."""
    array = np.asarray(values, dtype=float)
    running = np.maximum.accumulate(np.where(np.isfinite(array), array, -math.inf))
    drawdown = np.full(array.shape, np.nan, dtype=float)
    valid = np.isfinite(array) & np.isfinite(running) & (running > 0.0)
    drawdown[valid] = array[valid] / running[valid] - 1.0
    return drawdown


def _derive_relative_paths(
    equities: Mapping[str, pd.Series], benchmark_case_id: str
) -> dict[str, pd.DataFrame]:
    """Derive archived-equivalent relative paths from canonical performance indices.

    Each case is aligned to the buy-and-hold case on common timestamps.  Both
    indices are normalised to 100 at the first aligned finite value, relative
    performance is their ratio, and every drawdown uses a global high-water
    mark over the full aligned period.  This reproduces 0007
    ``relative_paths.csv`` values to CSV precision without persisting a file.
    """
    benchmark = equities.get(benchmark_case_id)
    if benchmark is None or benchmark.empty:
        raise ValueError(f"Missing buy-and-hold equity series for {benchmark_case_id!r}")
    out: dict[str, pd.DataFrame] = {}
    for case_id, series in equities.items():
        if series.empty:
            continue
        common = series.index.intersection(benchmark.index).sort_values()
        if common.empty:
            continue
        strategy = series.reindex(common).to_numpy(dtype=float)
        reference = benchmark.reindex(common).to_numpy(dtype=float)
        strategy_index = _normalise(strategy)
        reference_index = _normalise(reference)
        with np.errstate(divide="ignore", invalid="ignore"):
            relative = strategy_index / reference_index
            relative[~np.isfinite(relative)] = np.nan
        out[str(case_id)] = pd.DataFrame(
            {
                "relative_performance": relative,
                "relative_drawdown": _drawdown_series(relative),
                "strategy_drawdown": _drawdown_series(strategy_index),
                "benchmark_drawdown": _drawdown_series(reference_index),
            },
            index=common,
        )
    return out


_TRADE_TYPE_ALIASES = {
    "full": "full",
    "full_rotation": "full",
    "full-rotation": "full",
    "rotation": "full",
    "partial": "partial",
    "partial_trades": "partial",
    "partial-trades": "partial",
    "monthly": "partial",
}

_METHOD_DEFAULTS: dict[str, dict[str, Any]] = {
    "HWM_RELATIVE": {
        "label": "Worst relative peak-to-trough fall (high-water mark)",
        "description": (
            "Deepest peak-to-trough fall of strategy growth relative to buy & "
            "hold. It has no rolling window; the window control is hidden."
        ),
        "requires_window": False,
    },
    "ROLLING_RETURN": {
        "label": "Worst rolling relative return",
        "description": (
            "Worst negative relative return over each rolling trading-day "
            "window; only windows recorded for this run are selectable."
        ),
        "requires_window": True,
    },
}


def _trade_type(value: Any) -> str:
    """Explicit metadata only: anything undeclared stays ``partial``."""
    return _TRADE_TYPE_ALIASES.get(str(value or "").strip().lower(), "partial")


def _case_overrides(value: Any, *, source: str) -> dict[str, Any]:
    """Normalise an object-or-list case metadata mapping."""
    if value in (None, ""):
        return {}
    if isinstance(value, list):
        converted: dict[str, Any] = {}
        for item in value:
            if not isinstance(item, Mapping) or not item.get("case_id"):
                raise ValueError(f"{source} case list entries need case_id")
            converted[str(item["case_id"])] = item
        return converted
    if not isinstance(value, Mapping):
        raise ValueError(f"{source} 'cases' must be an object or list")
    for key, item in value.items():
        if not isinstance(item, Mapping):
            raise ValueError(f"{source} case metadata for {key!r} must be an object")
    return dict(value)


def _filter_recorded_cases(
    cases: Sequence[CaseSpec], payload: Mapping[str, Any]
) -> tuple[list[CaseSpec], list[str]]:
    """Apply an explicit recorded release selection and visibility.

    A legacy payload declares neither, so every case the archive exposes stays
    published exactly as before.  A prepared run payload may state
    ``case_ids``/``published_cases`` (full or logical ids) and per-case
    ``visibility``; a private/excluded case is then never rendered even when
    the archive still stores it.
    """

    overrides = _case_overrides(payload.get("cases"), source="case_metadata")
    raw = payload.get("case_ids", payload.get("published_cases"))
    order: list[str] | None = None
    tokens: set[str] | None = None
    if raw not in (None, ""):
        if isinstance(raw, str):
            raw = (raw,)
        if not isinstance(raw, Sequence):
            raise ValueError("case_metadata 'case_ids' must be a list of case ids")
        order = [str(value) for value in raw]
        tokens = set(order)
    selected: list[CaseSpec] = []
    omitted: list[str] = []
    for case in cases:
        item = overrides.get(case.case_id) or {}
        visibility = str(item.get("visibility") or "").strip().lower()
        logical = case.case_id.split("__", 1)[-1]
        if visibility in {"private", "excluded"}:
            omitted.append(case.case_id)
            continue
        if tokens is not None and case.case_id not in tokens and logical not in tokens:
            omitted.append(case.case_id)
            continue
        selected.append(case)
    if not selected:
        raise ValueError("Every case for this asset is excluded by recorded metadata")
    if order is not None:
        ranked: list[CaseSpec] = []
        for token in order:
            for case in selected:
                if case in ranked:
                    continue
                logical = case.case_id.split("__", 1)[-1]
                if token in {case.case_id, logical}:
                    ranked.append(case)
        ranked.extend(case for case in selected if case not in ranked)
        selected = ranked
    return selected, omitted


def _load_case_metadata(research_dir: Path) -> dict[str, Any]:
    """Read the explicit display-metadata sidecar, if the research run has one.

    The sidecar is the only place strategy/fill/indicator meaning is declared;
    the renderer never infers it from a case or strategy name.
    """
    path = research_dir / "case_metadata.json"
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise ValueError(f"Invalid case metadata JSON: {path}") from error
    if not isinstance(payload, dict):
        raise ValueError("case_metadata.json must contain an object")
    cases = _case_overrides(payload.get("cases"), source="case_metadata.json")
    methods = payload.get("methods") or {}
    if not isinstance(methods, dict):
        raise ValueError("case_metadata.json 'methods' must be an object")
    return {**payload, "cases": cases, "methods": methods}


def _merge_metadata(payload: Mapping[str, Any], override: Mapping[str, Any] | None) -> dict[str, Any]:
    """Merge an explicit caller metadata mapping over the sidecar payload."""
    if not override:
        return dict(payload)
    if not isinstance(override, Mapping):
        raise ValueError("case_metadata override must be a mapping")
    if {"cases", "status", "methods", "initial_case"} & set(override):
        merged = {**payload, **override}
        merged["cases"] = {
            **payload.get("cases", {}),
            **_case_overrides(override.get("cases"), source="case_metadata override"),
        }
        merged["methods"] = {
            **payload.get("methods", {}),
            **(override.get("methods") or {}),
        }
        return merged
    return {
        **payload,
        "cases": {**payload.get("cases", {}), **override},
    }


def _parameter_summary(raw: str) -> str:
    if not raw:
        return ""
    try:
        params = json.loads(raw)
    except (TypeError, ValueError):
        return ""
    if not isinstance(params, dict):
        return ""
    parts = []
    for key in sorted(params):
        value = params[key]
        if isinstance(value, (dict, list)):
            value = json.dumps(value, sort_keys=True)
        parts.append(f"{key}={value}")
    return ", ".join(parts)


def _mean_weight(frame: pd.DataFrame | None, column: str) -> float | None:
    if frame is None or frame.empty or column not in frame:
        return None
    values = pd.to_numeric(frame[column], errors="coerce").dropna()
    return float(values.mean()) if not values.empty else None


def _generic_description(
    case: CaseSpec, matched_label: str | None
) -> str:
    """Honest fallback when the archive declares no display metadata."""
    parts = [
        f"Archived case {case.case_id}"
        + (f" from strategy {case.strategy_id!r} revision {case.revision!r}" if case.strategy_id else "")
        + "."
    ]
    params = _parameter_summary(case.parameters_json)
    if params:
        parts.append(f"Recorded parameters: {params}.")
    if matched_label:
        parts.append(
            f"Ex-post fixed-exposure comparison against {matched_label}: the same "
            "interval, not a tradable strategy claim."
        )
    parts.append(
        "This archive declares no trade type or indicator metadata, so holding-span "
        "connectors are omitted and P&L uses the monthly portfolio basis; nothing is "
        "inferred from the case name."
    )
    return " ".join(parts)


def _declared_ex_post(case: CaseSpec) -> bool:
    """An archived case that *is* an ex-post comparator, not a base strategy.

    Historic archives wrote the ``is_ex_post`` edge in either direction
    (comparator -> base, or base -> comparator), so the edge alone cannot name
    the comparator.  The archive's own case kind/parameters remain
    authoritative for the case identity; a name is never inspected.
    """
    kind = case.kind.strip().upper()
    if kind.startswith("MATCH") or "FIXMATCH" in kind:
        return True
    if case.parameters_json:
        try:
            params = json.loads(case.parameters_json)
        except (TypeError, ValueError):
            params = None
        if isinstance(params, Mapping) and _flag(params.get("ex_post")):
            return True
    return False


def _case_metadata_map(
    cases: Sequence[CaseSpec],
    payload: Mapping[str, Any],
    exposure: Mapping[str, pd.DataFrame],
) -> dict[str, CaseMetadata]:
    overrides = _case_overrides(payload.get("cases"), source="case_metadata")
    labels = {case.case_id: case.label for case in cases}
    matched_ids = {case.benchmark_case_id for case in cases if case.benchmark_case_id}
    out: dict[str, CaseMetadata] = {}
    for case in cases:
        item = overrides.get(case.case_id) or {}
        if not isinstance(item, Mapping):
            raise ValueError(f"case metadata for {case.case_id!r} must be an object")
        label = str(item.get("label") or case.label)
        matched = case.benchmark_case_id
        description = str(item.get("description") or "").strip()
        if not description:
            description = _generic_description(
                case, labels.get(matched) if matched else None
            )
        if "ex_post" in item:
            ex_post = _flag(item.get("ex_post"))
        else:
            # The archived edge may be recorded from either side; the case's
            # own kind/parameters identify the comparator.  A recorded target
            # side is also authoritative for new-direction archives, while a
            # base strategy that merely owns a benchmark edge stays normal.
            ex_post = _declared_ex_post(case) or (
                case.case_id in matched_ids and matched is not None
            )
        if ex_post:
            frame = exposure.get(case.case_id)
            actual = _mean_weight(frame, "actual_weight")
            target = _mean_weight(frame, "target_weight")
            if actual is not None or target is not None:
                description += (
                    " Ex-post comparator exposure: average actual "
                    f"{'—' if actual is None else f'{actual:.2%}'}, recorded target "
                    f"{'—' if target is None else f'{target:.2%}'}."
                )
        raw_indicators = item.get("indicators") or ()
        if isinstance(raw_indicators, str):
            raw_indicators = (raw_indicators,)
        indicators = tuple(str(value) for value in raw_indicators)
        alternative = item.get("alternative")
        out[case.case_id] = CaseMetadata(
            case_id=case.case_id,
            label=label,
            description=description,
            trade_type=_trade_type(item.get("trade_type")),
            indicators=indicators,
            alternative=None if alternative in (None, "") else str(alternative),
            ex_post=ex_post,
        )
    return out


def _description_html(meta: CaseMetadata, indicator_labels: Mapping[str, str], alternative_labels: Mapping[str, str]) -> str:
    text = _html.escape(meta.description)
    trade = (
        "full rotation (START/EXIT holding connectors shown)"
        if meta.trade_type == "full"
        else "partial trades (all holding-span connectors omitted; monthly P&L basis)"
    )
    defaults = ", ".join(
        indicator_labels.get(key, key) for key in meta.indicators
    ) or "none declared"
    parts = [
        f'<div class="opt-head"><p><b>{_html.escape(meta.label)}</b> · '
        f'<code>{_html.escape(meta.case_id)}</code></p>',
        f"<p>{text}</p>",
        f"<p>Trade type: {trade}. Default overlays: {_html.escape(defaults)}.</p>",
    ]
    if meta.alternative:
        parts.append(
            f"<p>Alternative chart: {_html.escape(alternative_labels.get(meta.alternative, meta.alternative))}.</p>"
        )
    parts.append("</div>")
    return "".join(parts)


def _normalise_indicators(value: Mapping[str, Any] | None) -> dict[str, IndicatorLine]:
    """Accept supplied analysis lines; no value is computed in the renderer."""
    if not value:
        return {}
    out: dict[str, IndicatorLine] = {}
    for raw_key, item in value.items():
        key = str(raw_key)
        if isinstance(item, IndicatorLine):
            line = item
        elif isinstance(item, pd.Series):
            line = IndicatorLine(
                key=key,
                label=key,
                unit="USD",
                basis="supplied recorded analysis series",
                values=item,
            )
        else:
            raise TypeError(f"indicator {key!r} must be an IndicatorLine or pandas Series")
        if line.key != key:
            raise ValueError(f"indicator key mismatch: {line.key!r} vs {key!r}")
        if not isinstance(line.values.index, pd.DatetimeIndex):
            raise ValueError(f"indicator {key!r} requires a DatetimeIndex")
        if line.values.index.has_duplicates or line.values.index.hasnans:
            raise ValueError(f"indicator {key!r} requires ordered unique timestamps")
        out[key] = line
    return out


def _normalise_alternatives(
    value: Mapping[str, Any] | None,
) -> dict[str, AlternativeChart]:
    if not value:
        return {}
    out: dict[str, AlternativeChart] = {}
    for raw_key, item in value.items():
        key = str(raw_key)
        if not isinstance(item, AlternativeChart):
            raise TypeError(f"alternative {key!r} must be an AlternativeChart")
        if item.key != key:
            raise ValueError(f"alternative key mismatch: {item.key!r} vs {key!r}")
        frame = item.frame
        if not isinstance(frame.index, pd.DatetimeIndex) or frame.empty:
            raise ValueError(f"alternative {key!r} requires a dated frame")
        if frame.index.has_duplicates or frame.index.hasnans:
            raise ValueError(f"alternative {key!r} requires ordered unique dates")
        if item.chart_type == "line_break":
            missing = {"line_open", "line_close", "direction", "line_formed"} - set(frame.columns)
        elif item.chart_type == "line":
            missing = {"values"} - set(frame.columns)
        else:
            raise ValueError(f"alternative {key!r} has unsupported chart type {item.chart_type!r}")
        if missing:
            raise ValueError(
                f"alternative {key!r} is missing columns: " + ", ".join(sorted(missing))
            )
        out[key] = item
    return out


def _load_analyses(reader: ArchiveReader, case_ids: Sequence[str]) -> dict[str, Any]:
    """Host-side analysis from the carry-over reporting helper."""
    from backtest_lab.analysis.carryover_reporting import analyze_case

    analyses: dict[str, Any] = {}
    for case_id in case_ids:
        analysis = analyze_case(reader, str(case_id))
        if analysis is not None:
            analyses[str(case_id)] = analysis
    return analyses


def _read_annual(path: Path, allowed: set[str]) -> dict[str, pd.DataFrame] | None:
    """Prefer archived annual results, including their authoritative partial flags."""
    if not path.is_file():
        return None
    frame = pd.read_csv(path, usecols=["case_id", "year", "return", "is_partial"])
    frame = frame[frame["case_id"].isin(allowed)].copy()
    if frame.duplicated(["case_id", "year"]).any():
        raise ValueError(f"Duplicate case/year in annual results: {path}")
    frame.rename(columns={"return": "return_fraction", "is_partial": "partial"}, inplace=True)
    frame["partial"] = frame["partial"].map(_flag)
    return {
        str(case_id): group.reset_index(drop=True)
        for case_id, group in frame.groupby("case_id", sort=False)
    }


def _method_metadata(
    events: Mapping[str, tuple[dict[str, Any], ...]],
    payload: Mapping[str, Any],
) -> tuple[dict[str, Mapping[str, Any]], dict[str, tuple[str, ...]]]:
    methods: dict[str, Mapping[str, Any]] = {}
    seen: set[str] = set()
    windows: dict[str, set[str]] = defaultdict(set)
    for rows in events.values():
        for row in rows:
            method = row.get("method")
            if not method:
                continue
            method = str(method)
            seen.add(method)
            window = row.get("window_label")
            if window and window != "—":
                windows[method].add(str(window))
    overrides = payload.get("methods") or {}
    for method in seen | set(windows) | set(overrides):
        base = dict(_METHOD_DEFAULTS.get(method, {}))
        base.setdefault("label", method)
        base.setdefault("description", "")
        base.setdefault("requires_window", method == "ROLLING_RETURN")
        override = overrides.get(method) or {}
        if not isinstance(override, Mapping):
            raise ValueError(f"method metadata for {method!r} must be an object")
        base.update(override)
        methods[method] = base
    return methods, {method: tuple(sorted(values)) for method, values in windows.items()}


def _load_page_data(
    connection: sqlite3.Connection,
    asset: str,
    research_dir: Path,
    relative: Mapping[str, pd.DataFrame] | None,
    events: Mapping[str, tuple[dict[str, Any], ...]],
    regimes: Mapping[str, tuple[dict[str, Any], ...]],
    *,
    case_metadata: Mapping[str, Any] | None = None,
    analysis: Mapping[str, Any] | None = None,
    indicators: Mapping[str, Any] | None = None,
    alternatives: Mapping[str, Any] | None = None,
    prepared_notes: Sequence[str] = (),
) -> PageData:
    reader = ArchiveReader(connection)
    layout = reader.layout()
    # Native v3 case_state is a complete per-timestamp snapshot (missing
    # holdings row = zero).  A legacy archive is authoritative only when it
    # exposes a holdings source at all.
    complete_observations = layout.version == 3 or layout.holdings_source != "none"
    payload = _merge_metadata(_load_case_metadata(research_dir), case_metadata)
    cases, excluded = _case_specs(reader, asset)
    cases, omitted = _filter_recorded_cases(cases, payload)
    excluded = [*excluded, *omitted]
    allowed = {case.case_id for case in cases}
    case_ids = [case.case_id for case in cases]
    bh = next((case.case_id for case in cases if case.kind.upper() == "BH"), None)
    if bh is None:
        raise ValueError(f"No buy-and-hold case for asset {asset!r}")
    bh_case = next(case for case in cases if case.case_id == bh)
    page_asset_ids = sorted({asset_id for case in cases for asset_id in case.asset_ids})
    if not page_asset_ids:
        raise ValueError(f"No case asset linked to {asset!r}")
    price_asset_id = next(iter(bh_case.asset_ids), page_asset_ids[0])
    price_data = _price_frame(reader, price_asset_id)
    price = price_data.close
    recorded_basis = ""
    for case in cases:
        for link in _case_asset_rows(reader, case.case_id):
            if str(link.get("asset_id")) == str(price_asset_id):
                recorded_basis = str(link.get("price_basis") or "")
                break
        if recorded_basis:
            break
    price_basis = price_data.basis
    if recorded_basis:
        price_basis = f"{price_basis} · recorded asset price basis: {recorded_basis}"
    asset_prices: dict[str, pd.Series] = {price_asset_id: price}
    for case in cases:
        for asset_id in case.asset_ids:
            asset_id = str(asset_id)
            if asset_id not in asset_prices:
                asset_prices[asset_id] = _price_series(reader, asset_id)
    equity = _equity_series(reader, case_ids)
    exposure = _exposure_frames(reader, connection, case_ids)
    fills = _fill_frames(reader, cases, asset_id=price_asset_id)
    holding_intervals: dict[str, tuple[HoldingInterval, ...]] = {}
    for case in cases:
        series = equity.get(case.case_id)
        if series is None or series.empty:
            continue
        intervals = _holding_intervals(
            reader.holdings(case.case_id),
            fills.get(case.case_id),
            asset_ids=(price_asset_id,),
            observation_index=series.index,
            price=asset_prices,
            complete_observations=complete_observations,
        )
        if intervals:
            holding_intervals[case.case_id] = intervals

    metadata = _case_metadata_map(cases, payload, exposure)
    case_rows = {str(row.get("case_id")): row for row in reader.cases() if row.get("case_id")}
    case_rows = {key: value for key, value in case_rows.items() if key in allowed}

    notes: list[str] = [str(note) for note in prepared_notes]
    if price_data.ohlc is None:
        notes.append(
            f"{asset}: no OHLC columns/rows are recorded, so the candle view is "
            "disabled. No synthetic OHLC is drawn."
        )
    missing_equity = [case_id for case_id in case_ids if case_id not in equity]
    for case_id in missing_equity:
        notes.append(
            f"{case_id}: no archived equity series; its performance panels and "
            "trade connectors are empty."
        )

    if analysis is None:
        analyses = _load_analyses(
            reader, [case_id for case_id in case_ids if case_id in equity]
        )
    else:
        analyses = {str(key): value for key, value in analysis.items() if str(key) in allowed}
    for case_id in case_ids:
        if case_id in equity and case_id not in analyses:
            notes.append(
                f"{case_id}: no host-side P&L/annual/FFN analysis was supplied; "
                "those panels stay empty rather than showing approximate values."
            )

    supplied_indicators = _normalise_indicators(indicators)
    supplied_alternatives = _normalise_alternatives(alternatives)
    for case in cases:
        for key in metadata[case.case_id].indicators:
            if key not in supplied_indicators:
                notes.append(
                    f"{case.case_id}: default indicator {key!r} is declared but no "
                    "recorded analysis series was supplied."
                )
        alternative = metadata[case.case_id].alternative
        if alternative and alternative not in supplied_alternatives:
            notes.append(
                f"{case.case_id}: alternative chart {alternative!r} is declared but "
                "no recorded analysis geometry was supplied."
            )

    initial = payload.get("initial_case")
    if initial is not None:
        initial = str(initial)
        if initial not in allowed:
            matches = [
                case.case_id
                for case in cases
                if initial in {case.label, case.kind}
            ]
            if len(matches) != 1:
                raise ValueError(
                    f"declared initial_case {initial!r} is neither a published "
                    "case id nor a unique case label"
                )
            initial = matches[0]
    if not initial:
        initial = next(
            (case_id for case_id in case_ids if case_id != bh and case_id in equity),
            bh if bh in equity else case_ids[0],
        )
    if initial not in equity and bh in equity:
        initial = bh

    resolved_relative: dict[str, pd.DataFrame] = {}
    if bh in equity and not equity[bh].empty:
        derived = _derive_relative_paths(
            {case_id: series for case_id, series in equity.items() if case_id in allowed},
            bh,
        )
    else:
        derived = {}
        notes.append(
            "Relative performance is unavailable because the buy & hold case has "
            "no archived equity series."
        )
    for case_id in case_ids:
        archived = None if relative is None else relative.get(case_id)
        frame = archived if archived is not None and not archived.empty else derived.get(case_id)
        if frame is not None and not frame.empty:
            resolved_relative[case_id] = frame

    methods, method_windows = _method_metadata(events, payload)
    initial_indicators = tuple(
        key for key in metadata[initial].indicators if key in supplied_indicators
    )
    return PageData(
        asset=asset,
        cases=tuple(cases),
        excluded=tuple(excluded),
        price=price,
        equity={case_id: series for case_id, series in equity.items() if case_id in allowed},
        exposure={case_id: frame for case_id, frame in exposure.items() if case_id in allowed},
        fills={case_id: frame for case_id, frame in fills.items() if case_id in allowed},
        holding_intervals={
            case_id: rows
            for case_id, rows in holding_intervals.items()
            if case_id in allowed
        },
        relative=resolved_relative,
        events={
            case_id: _published_event_rows(rows, allowed)
            for case_id, rows in events.items()
            if case_id in allowed
        },
        regimes={case_id: rows for case_id, rows in regimes.items() if case_id in allowed},
        initial_case=initial,
        bh_case=bh,
        research_dir=research_dir,
        case_rows=case_rows,
        metadata=metadata,
        ohlc=price_data.ohlc,
        price_basis=price_basis,
        analysis=analyses,
        annual=_read_annual(research_dir / "annual.csv", allowed),
        indicators=supplied_indicators,
        alternative=supplied_alternatives,
        notes=tuple(notes),
        provisional=str(payload.get("status") or "").strip().lower() == "provisional",
        notice=str(payload.get("notice") or ""),
        initial_indicators=initial_indicators,
        method_windows=method_windows,
        methods=methods,
    )


# ---------------------------------------------------------------------------
# Bokeh page construction
# ---------------------------------------------------------------------------


def _millis(index: pd.DatetimeIndex) -> list[int]:
    if not isinstance(index, pd.DatetimeIndex) or index.has_duplicates or index.hasnans:
        raise ValueError("Series requires ordered unique timestamps")
    if not index.is_monotonic_increasing:
        raise ValueError("Series requires ordered timestamps")
    return [int(stamp.value // 1_000_000) for stamp in index]


def _nearest_date_cells(millis: Sequence[int]) -> tuple[list[int], list[int]]:
    """Half-open x cells that map every cursor position to one trading date.

    Boundaries sit halfway between adjacent archived timestamps, so a cursor
    selects the nearest actual trading day instead of interpolating a calendar
    day.  The first/last cell extends by half the adjacent gap.
    """
    values = list(millis)
    if not values:
        return [], []
    if len(values) == 1:
        edge = 43_200_000
        return [values[0] - edge], [values[0] + edge]
    boundaries = [values[0] - (values[1] - values[0]) // 2]
    boundaries.extend((a + b) // 2 for a, b in zip(values, values[1:]))
    boundaries.append(values[-1] + (values[-1] - values[-2]) // 2)
    return boundaries[:-1], boundaries[1:]


def _shared_grid(data: PageData) -> pd.DatetimeIndex:
    """One ordered date axis for the asset price and every case series."""
    grid = data.price.index
    if data.ohlc is not None:
        grid = grid.union(data.ohlc.index)
    for line in data.indicators.values():
        grid = grid.union(line.values.index)
    for series in data.equity.values():
        grid = grid.union(series.index)
    for frame in data.relative.values():
        grid = grid.union(frame.index)
    for frame in data.exposure.values():
        grid = grid.union(frame.index)
    grid = grid.sort_values()
    if grid.has_duplicates or grid.hasnans:
        raise ValueError("Shared page grid requires ordered unique timestamps")
    return grid


def _column_name(kind: str, case_id: str) -> str:
    return f"{kind}__{case_id}"


def _aligned(series: pd.Series, grid: pd.DatetimeIndex) -> list[float]:
    return series.reindex(grid).to_numpy(dtype=float).tolist()


def _add_line(
    panel: ChartComposer,
    source: Any,
    field: str,
    *,
    color: str,
    width: float,
    visible: bool,
    name: str,
    dash: str | None = None,
) -> Any:
    line_kwargs: dict[str, Any] = {}
    if dash is not None:
        line_kwargs["line_dash"] = dash
    renderer = panel.figure.line(
        x="date",
        y=field,
        source=source,
        line_color=color,
        line_width=width,
        visible=visible,
        name=name,
        **line_kwargs,
    )
    panel.figure.y_range.renderers = [*panel.figure.y_range.renderers, renderer]
    return renderer


def _add_hover(panel: ChartComposer, renderers: Sequence[Any], tooltips: Sequence[tuple[str, str]]) -> None:
    from bokeh.models import HoverTool

    panel.figure.add_tools(
        HoverTool(
            renderers=list(renderers),
            tooltips=list(tooltips),
            formatters={"@date": "datetime"},
        )
    )


def _share_horizontal_segment_y(renderers: Sequence[Any]) -> None:
    """Point ``y1`` at ``y0`` when a segment carries the same column twice.

    Composer-built horizontal connectors store identical start/end prices in
    both fields.  Reusing the column removes a duplicate array without changing
    any glyph coordinate or tooltip.
    """
    for renderer in renderers:
        glyph = getattr(renderer, "glyph", None)
        source = getattr(renderer, "data_source", None)
        if glyph is None or source is None:
            continue
        y0 = getattr(glyph, "y0", None)
        y1 = getattr(glyph, "y1", None)
        if not isinstance(y0, str) or not isinstance(y1, str) or y0 == y1:
            continue
        data = source.data
        if y0 not in data or y1 not in data or data[y0] != data[y1]:
            continue
        if any(
            other is not renderer
            and getattr(other, "data_source", None) is source
            and getattr(getattr(other, "glyph", None), "y1", None) == y1
            for other in renderers
        ):
            continue
        glyph.y1 = y0
        data.pop(y1, None)


def _fill_records(
    frame: pd.DataFrame,
    case: CaseSpec,
    kinds: Mapping[tuple[str, str, int], str] | None = None,
) -> list[dict[str, Any]]:
    """One row per actual fill, annotated with its interval classification.

    ``kinds`` is keyed by ``(case_id, asset_id, archived_per_asset_order)``.
    A fill outside every interval (for example an unexplained sell from zero)
    stays ``UNKNOWN``; no classification is invented and no fill row is
    duplicated.
    """
    records = []
    orders: dict[str, int] = defaultdict(int)
    has_asset = "asset_id" in frame.columns
    for row in frame.itertuples(index=False):
        side = str(row.side).lower()
        asset = ""
        if has_asset and getattr(row, "asset_id") is not None:
            asset = str(row.asset_id)
        order = orders[asset]
        orders[asset] = order + 1
        kind = "UNKNOWN"
        if kinds is not None:
            kind = kinds.get((case.case_id, asset, order), "UNKNOWN")
        records.append(
            {
                "date": int(pd.Timestamp(row.date).value // 1_000_000),
                "price": float(row.fill_price),
                "side": side,
                "asset": asset,
                "kind": kind,
                "quantity": float(row.quantity),
                "fee": float(row.fee),
                "notional": float(row.notional),
                "case": case.label,
                "case_side": f"{case.case_id}::{side}",
            }
        )
    return records


def _direction_display(interval: HoldingInterval) -> str:
    if interval.change is None:
        return interval.direction
    return f"{interval.direction} {interval.change:+.2%}"


def _fill_summary(interval: HoldingInterval) -> str:
    labels = (
        ("START", sum(1 for fill in interval.fills if fill.kind == "START")),
        ("add-buy", len(interval.add_buys)),
        ("partial-sell", len(interval.partial_sells)),
        ("EXIT", sum(1 for fill in interval.fills if fill.kind == "EXIT")),
    )
    parts = [f"{label} {count}" for label, count in labels if count]
    return " · ".join(parts) if parts else "no archived fill"


def _holding_record(
    interval: HoldingInterval, case: CaseSpec, asset: str
) -> dict[str, Any]:
    """Display row for one holding span; archived values are not modified."""
    return {
        "case_id": case.case_id,
        "case_label": case.label,
        "case_status": f"{case.case_id}::{interval.status.lower()}",
        "asset": asset,
        "start_ms": int(interval.start_date.value // 1_000_000),
        "end_ms": int(interval.end_date.value // 1_000_000),
        "start_price": interval.start_price,
        "end_price": interval.end_price,
        "status": interval.status,
        "status_display": "OPEN · still held" if interval.is_open else "EXIT",
        "direction": interval.direction,
        "direction_display": _direction_display(interval),
        "change_display": (
            "—" if interval.change is None else f"{interval.change:+.2%}"
        ),
        "start_display": interval.start_date.strftime("%Y-%m-%d"),
        "end_display": interval.end_date.strftime("%Y-%m-%d"),
        "quantity_display": (
            f"{interval.quantity_start:g} → {interval.quantity_end:g}"
        ),
        "fills_display": _fill_summary(interval),
        "color": _DIRECTION_COLORS.get(interval.direction, _DIRECTION_COLORS["flat"]),
    }


def _case_color(case: CaseSpec) -> str:
    if case.kind.upper() == "BH":
        return CASE_COLORS["BH"]
    if "FIXMATCH" in case.case_id.upper():
        return CASE_COLORS["FIXMATCH"]
    if case.kind.upper() in CASE_COLORS:
        return CASE_COLORS[case.kind.upper()]
    if "FIX60" in case.case_id.upper():
        return CASE_COLORS["FIX60"]
    if "FIX80" in case.case_id.upper():
        return CASE_COLORS["FIX80"]
    return "#475569"


def _table_source(rows: Sequence[Mapping[str, Any]], fields: Sequence[str]):
    from bokeh.models import ColumnDataSource

    data = {field: [row.get(field) for row in rows] for field in fields}
    return ColumnDataSource(data=data)


def _table_columns(fields: Sequence[tuple[str, str]]):
    from bokeh.models import TableColumn

    return [TableColumn(field=field, title=title) for field, title in fields]


_SUMMARY_FIELDS = (
    ("strategy", "Strategy"),
    ("start", "Start"),
    ("end", "End"),
    ("total_return", "Total return"),
    ("cagr", "CAGR"),
    ("volatility", "Volatility"),
    ("sharpe", "Sharpe"),
    ("mdd", "Max drawdown"),
    ("turnover", "Avg monthly turnover"),
    ("exposure", "Avg exposure"),
    ("sortino", "Sortino"),
    ("calmar", "Calmar"),
    ("basis", "Metric basis"),
)

_FFN_SPECS = (
    ("total_return", "Total return", "pct"),
    ("cagr", "CAGR", "pct"),
    ("max_drawdown", "Max drawdown", "pct"),
    ("volatility", "Volatility", "pct"),
    ("daily_sharpe", "Daily Sharpe", "num"),
    ("daily_sortino", "Sortino", "num"),
    ("calmar", "Calmar", "num"),
    ("best_month", "Best month", "pct"),
    ("worst_month", "Worst month", "pct"),
    ("best_year", "Best year", "pct"),
    ("worst_year", "Worst year", "pct"),
    ("avg_drawdown", "Avg drawdown", "pct"),
    ("avg_drawdown_days", "Avg DD days", "num1"),
    ("winning_year_fraction", "Winning years", "pct"),
)

_FILL_GLYPHS = (
    ("start", "triangle", 14, "buy"),
    ("add", "triangle", 9, "buy"),
    ("partial", "inverted_triangle", 9, "sell"),
    ("exit", "inverted_triangle", 14, "sell"),
    ("unknown_buy", "triangle", 8, "unknown"),
    ("unknown_sell", "inverted_triangle", 8, "unknown"),
)


def _fmt_pct(value: Any, digits: int = 2) -> str:
    number = _number(value)
    return "—" if number is None else f"{number:+.{digits}%}"


def _fmt_num(value: Any, digits: int = 2) -> str:
    number = _number(value)
    return "—" if number is None else f"{number:.{digits}f}"


def _metric_number(row: Mapping[str, Any], *names: str) -> float | None:
    """Stored case metric by column name, then by ``metrics_json`` key."""
    for name in names:
        number = _number(row.get(name))
        if number is not None:
            return number
    raw = row.get("metrics_json")
    if isinstance(raw, str) and raw:
        try:
            extra = json.loads(raw)
        except (TypeError, ValueError):
            extra = {}
        if isinstance(extra, Mapping):
            for name in names:
                number = _number(extra.get(name))
                if number is not None:
                    return number
    return None


def _ffn_value(analysis: Any, name: str) -> float | None:
    summary = getattr(analysis, "ffn", None) if analysis is not None else None
    if summary is None:
        return None
    return _number(getattr(summary, name, None))


def _annual_frame(analysis: Any) -> pd.DataFrame | None:
    frame = getattr(analysis, "annual", None) if analysis is not None else None
    if isinstance(frame, pd.DataFrame) and {"year", "return_fraction"} <= set(frame.columns):
        return frame
    return None


def _monthly_frame(analysis: Any) -> pd.DataFrame | None:
    frame = getattr(analysis, "monthly", None) if analysis is not None else None
    if isinstance(frame, pd.DataFrame) and {"end_date", "net_pnl"} <= set(frame.columns):
        return frame
    return None


def _daily_series(analysis: Any, column: str) -> pd.Series | None:
    daily = getattr(analysis, "daily", None) if analysis is not None else None
    if not isinstance(daily, pd.DataFrame) or column not in daily:
        return None
    values = pd.to_numeric(daily[column], errors="coerce").dropna()
    if not isinstance(values.index, pd.DatetimeIndex) or values.empty:
        return None
    return values


def _summary_rows(data: PageData) -> list[dict[str, Any]]:
    rows = []
    for case in data.cases:
        row = data.case_rows.get(case.case_id, {})
        analysis = data.analysis.get(case.case_id)
        total = _metric_number(row, "total_return")
        if total is None:
            total = _ffn_value(analysis, "total_return")
        cagr = _metric_number(row, "cagr")
        if cagr is None:
            cagr = _ffn_value(analysis, "cagr")
        volatility = _metric_number(row, "volatility")
        if volatility is None:
            volatility = _ffn_value(analysis, "volatility")
        sharpe = _metric_number(row, "sharpe")
        if sharpe is None:
            sharpe = _ffn_value(analysis, "daily_sharpe")
        mdd = _metric_number(row, "max_drawdown")
        if mdd is None:
            mdd = _ffn_value(analysis, "max_drawdown")
        sortino = _metric_number(row, "sortino")
        if sortino is None:
            sortino = _ffn_value(analysis, "daily_sortino")
        calmar = _metric_number(row, "calmar")
        if calmar is None:
            calmar = _ffn_value(analysis, "calmar")
        # ``cases.turnover`` is the annualized figure in the stored run schema;
        # it must not be relabelled as an average monthly value.
        turnover = _metric_number(row, "avg_monthly_turnover", "avg_turnover")
        exposure = _metric_number(row, "avg_exposure")
        if exposure is None:
            exposure = _mean_weight(data.exposure.get(case.case_id), "actual_weight")
        rows.append(
            {
                "case_id": case.case_id,
                "strategy": data.metadata[case.case_id].label,
                "start": _date(case.start_date),
                "end": _date(case.end_date),
                "total_return": _fmt_pct(total),
                "cagr": _fmt_pct(cagr),
                "volatility": _fmt_pct(volatility),
                "sharpe": _fmt_num(sharpe),
                "mdd": _fmt_pct(mdd),
                "turnover": _fmt_pct(turnover),
                "exposure": _fmt_pct(exposure),
                "sortino": _fmt_num(sortino),
                "calmar": _fmt_num(calmar),
                "basis": str(row.get("metric_basis") or "—"),
            }
        )
    return rows


def _ffn_rows(data: PageData) -> list[dict[str, Any]]:
    rows = []
    for case in data.cases:
        analysis = data.analysis.get(case.case_id)
        row: dict[str, Any] = {
            "case_id": case.case_id,
            "strategy": data.metadata[case.case_id].label,
        }
        for key, _label, kind in _FFN_SPECS:
            value = _ffn_value(analysis, key)
            if kind == "pct":
                row[key] = _fmt_pct(value)
            elif kind == "num1":
                row[key] = _fmt_num(value, 1)
            else:
                row[key] = _fmt_num(value)
        rows.append(row)
    return rows


def _annual_rows(data: PageData) -> tuple[list[dict[str, Any]], list[int]]:
    years: set[int] = set()
    for case in data.cases:
        frame = (data.annual.get(case.case_id) if data.annual is not None
                 else _annual_frame(data.analysis.get(case.case_id)))
        if frame is None:
            continue
        for value in frame["year"]:
            number = _number(value)
            if number is not None:
                years.add(int(number))
    ordered = sorted(years)
    rows = []
    for case in data.cases:
        frame = (data.annual.get(case.case_id) if data.annual is not None
                 else _annual_frame(data.analysis.get(case.case_id)))
        item: dict[str, Any] = {
            "case_id": case.case_id,
            "strategy": data.metadata[case.case_id].label,
        }
        partial_years: list[str] = []
        for year in ordered:
            key = f"year_{year}"
            cell = "—"
            if frame is not None:
                matches = frame[frame["year"].apply(lambda value: _number(value) == year)]
                if not matches.empty:
                    record = matches.iloc[0]
                    cell = _fmt_pct(record.get("return_fraction"))
                    if bool(record.get("partial", False)):
                        cell += "*"
                        partial_years.append(str(year))
            item[key] = cell
        item["partial"] = ", ".join(partial_years) if partial_years else "—"
        rows.append(item)
    return rows, ordered


def _fill_glyph(case_id: str, side: str, kind: str) -> str:
    """Exactly one glyph key for one actual fill.

    ``START``/``ADD`` are buys and ``PARTIAL``/``EXIT`` are sells; a mismatched
    or unresolved classification falls back to a small side triangle, never to
    a second glyph for the same row.
    """
    side = str(side).lower()
    kind = str(kind).upper()
    if kind == "START" and side == "buy":
        return f"{case_id}::start"
    if kind == "ADD" and side == "buy":
        return f"{case_id}::add"
    if kind == "PARTIAL" and side == "sell":
        return f"{case_id}::partial"
    if kind == "EXIT" and side == "sell":
        return f"{case_id}::exit"
    return f"{case_id}::unknown_{side}" if side in {"buy", "sell"} else f"{case_id}::unknown"


def _filter_event_rows(
    rows: Sequence[Mapping[str, Any]],
    method: str | None,
    window: str | None,
    methods: Mapping[str, Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    """True table filtering: a method that needs no window ignores it."""
    selected = list(rows)
    if method not in (None, "", "All"):
        selected = [row for row in selected if row.get("method") == method]
    requires_window = (
        method not in (None, "", "All")
        and bool((methods.get(method) or {}).get("requires_window"))
    )
    if requires_window and window not in (None, "", "All"):
        selected = [row for row in selected if row.get("window_label") == str(window)]
    return selected


def _window_key(value: Any) -> tuple[int, Any]:
    text = str(value)
    try:
        return (0, int(text))
    except ValueError:
        return (1, text)


def _performance_series(data: PageData, case_id: str) -> pd.Series | None:
    series = _daily_series(data.analysis.get(case_id), "cumulative_return_pct")
    if series is not None:
        return series
    equity = data.equity.get(case_id)
    if equity is None or equity.empty:
        return None
    # Explicit presentation of the stored canonical index (100 = start).
    return (equity - 100.0).dropna()


def _mdd_series(data: PageData, case_id: str) -> pd.Series | None:
    series = _daily_series(data.analysis.get(case_id), "drawdown_pct")
    if series is not None:
        return series
    equity = data.equity.get(case_id)
    if equity is None or equity.empty:
        return None
    return pd.Series(_drawdown_series(equity.to_numpy(dtype=float)) * 100.0, index=equity.index).dropna()


def _pnl_payload(data: PageData) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Percentage bars and per-case basis notes from the host-side analysis only."""
    rows: list[dict[str, Any]] = []
    specs: dict[str, dict[str, Any]] = {}
    for case in data.cases:
        meta = data.metadata[case.case_id]
        analysis = data.analysis.get(case.case_id)
        label = meta.label
        if analysis is None:
            specs[case.case_id] = {
                "basis": "none",
                "title": f"P&L (%) · {label}",
                "note": "No host-side analysis was supplied for this case.",
            }
            continue
        if meta.trade_type == "full":
            trades = tuple(getattr(analysis, "closed_trades", ()) or ())
            open_positions = tuple(getattr(analysis, "open_positions", ()) or ())
            specs[case.case_id] = {
                "basis": "trade",
                "title": f"P&L · Trade net return (%) · {label}",
                "note": (
                    f"{len(trades)} completed trade(s) shown as net percentage return; "
                    "open positions are excluded and never receive a realized value."
                    + (
                        f" {len(open_positions)} position(s) still open at the end."
                        if open_positions
                        else ""
                    )
                ),
            }
            if not trades:
                continue
            for trade in trades:
                fraction = _number(getattr(trade, "return_fraction", None))
                stamp = getattr(trade, "end_date", None)
                if fraction is None or stamp is None:
                    continue
                pct = fraction * 100.0
                rows.append(
                    {
                        "case": case.case_id,
                        "case_label": label,
                        "basis": "trade",
                        "basis_display": "Trade net return (%)",
                        "date": int(pd.Timestamp(stamp).value // 1_000_000),
                        "pct": pct,
                        "color": DEFAULT_PALETTE.profit if pct >= 0 else DEFAULT_PALETTE.loss,
                        "period": (
                            f"{_date(getattr(trade, 'start_date', None))} → "
                            f"{_date(stamp)}"
                        ),
                        "partial": "",
                        "width": 2 * 24 * 60 * 60 * 1000,
                    }
                )
            continue
        monthly = _monthly_frame(analysis)
        specs[case.case_id] = {
            "basis": "monthly",
            "title": f"P&L · Monthly NAV return (%) · {label}",
            "note": (
                "Monthly net NAV return after external flows, including realized "
                "and unrealized results; month returns reconcile the full net return."
            ),
        }
        if monthly is None:
            specs[case.case_id]["note"] = "Monthly P&L is unavailable in the archived results."
        if monthly is None or monthly.empty:
            continue
        for record in monthly.itertuples(index=False):
            fraction = _number(getattr(record, "return_fraction", None))
            stamp = getattr(record, "end_date", None)
            if fraction is None or stamp is None:
                continue
            pct = fraction * 100.0
            partial = bool(getattr(record, "partial", False))
            rows.append(
                {
                    "case": case.case_id,
                    "case_label": label,
                    "basis": "monthly",
                    "basis_display": "Monthly NAV return (%)",
                    "date": int(pd.Timestamp(stamp).value // 1_000_000),
                    "pct": pct,
                    "color": DEFAULT_PALETTE.profit if pct >= 0 else DEFAULT_PALETTE.loss,
                    "period": str(getattr(record, "period", "")) or _date(stamp),
                    "partial": "partial month" if partial else "",
                    "width": 18 * 24 * 60 * 60 * 1000,
                }
            )
    return rows, specs


def _collapsible(title: str, body: Any, *, name: str, expanded: bool) -> Any:
    from bokeh.layouts import column
    from bokeh.models import CheckboxGroup, CustomJS

    toggle = CheckboxGroup(
        labels=[f"{title} · show/hide"],
        active=[0] if expanded else [],
        name=f"optimized-toggle-{name}",
        css_classes=["opt-toggle"],
    )
    content = column(
        [body],
        visible=expanded,
        sizing_mode="stretch_width",
        name=f"optimized-collapsible-{name}",
    )
    toggle.js_on_change(
        "active",
        CustomJS(
            args=dict(content=content),
            code="content.visible = cb_obj.active.length > 0;",
        ),
    )
    return column(
        [toggle, content],
        sizing_mode="stretch_width",
        name=f"optimized-section-{name}",
    )


def _build_page(data: PageData):
    from bokeh.layouts import column, row
    from bokeh.models import (
        Button,
        BooleanFilter,
        CDSView,
        CheckboxGroup,
        ColumnDataSource,
        CustomJS,
        DataTable,
        Div,
        GroupFilter,
        HoverTool,
        InlineStyleSheet,
        Legend,
        LegendItem,
        Range1d,
        Select,
        Spacer,
        Span,
        TabPanel,
        Tabs,
    )

    from .composer import line_break_layer, line_layer

    palette = DEFAULT_PALETTE
    grid = _shared_grid(data)
    start = int(grid[0].value // 1_000_000)
    end = int(grid[-1].value // 1_000_000)
    x_range = Range1d(start=start, end=end, name="optimized-shared-x-range")

    currency = "USD"
    for case in data.cases:
        row_values = data.case_rows.get(case.case_id, {})
        if row_values.get("currency"):
            currency = str(row_values["currency"])
            break

    series_data: dict[str, list[Any]] = {
        "date": _millis(grid),
        "price": _aligned(data.price, grid),
    }
    # Every indicator is a column on the same shared source and date axis.
    # A separate per-indicator date/value source would duplicate the axis and
    # prevent the layer toggle from reusing one payload.
    for key, line in data.indicators.items():
        if line.values.notna().any():
            series_data[f"ind__{key}"] = _aligned(line.values, grid)
    for case in data.cases:
        case_id = case.case_id
        performance = _performance_series(data, case_id)
        if performance is not None and performance.notna().any():
            series_data[_column_name("perf", case_id)] = _aligned(performance, grid)
        relative = data.relative.get(case_id)
        if (
            relative is not None
            and not relative.empty
            and "relative_performance" in relative
            and relative["relative_performance"].notna().any()
        ):
            series_data[_column_name("rel", case_id)] = _aligned(
                relative["relative_performance"], grid
            )
        mdd = _mdd_series(data, case_id)
        if mdd is not None and mdd.notna().any():
            series_data[_column_name("mdd", case_id)] = _aligned(mdd, grid)
        frame = data.exposure.get(case_id)
        if frame is not None and not frame.empty:
            for kind, field in (("et", "target_weight"), ("ea", "actual_weight")):
                if field in frame and frame[field].notna().any():
                    scaled = pd.to_numeric(frame[field], errors="coerce") * 100.0
                    series_data[_column_name(kind, case_id)] = _aligned(scaled, grid)

    # A transparent full-height picker owns the single series tooltip.  The
    # half-open cells are display geometry on the one shared date axis, so a
    # cursor selects the nearest archived trading day without a second date
    # array or a per-line hit test.
    if series_data["date"]:
        hover_left, hover_right = _nearest_date_cells(series_data["date"])
        series_data["hover_left"] = hover_left
        series_data["hover_right"] = hover_right

    # Candles are dense recorded rows, so they belong on the same date/price
    # source as the close line: the date axis and the close are not repeated.
    if data.ohlc is not None:
        ohlc = data.ohlc.reindex(grid)
        open_values = ohlc["Open"].to_numpy(dtype=float)
        close_values = ohlc["Close"].to_numpy(dtype=float)
        series_data["Open"] = open_values.tolist()
        series_data["High"] = ohlc["High"].to_numpy(dtype=float).tolist()
        series_data["Low"] = ohlc["Low"].to_numpy(dtype=float).tolist()
        series_data["top"] = (
            ohlc[["Open", "Close"]].max(axis=1, skipna=False).to_numpy(dtype=float).tolist()
        )
        series_data["bottom"] = (
            ohlc[["Open", "Close"]].min(axis=1, skipna=False).to_numpy(dtype=float).tolist()
        )
        series_data["color"] = [
            palette.bullish if close_value >= open_value else palette.bearish
            for open_value, close_value in zip(open_values, close_values)
        ]

    series_source = ColumnDataSource(data=series_data, name="optimized-series-source")

    price_panel = ChartComposer(
        f"{data.asset} price · actual fills", x_range, unit=currency, height=430,
        name="optimized-panel-price",
    )
    performance_panel = ChartComposer(
        "Performance (%)", x_range, unit="%", height=210,
        name="optimized-panel-performance",
    )
    relative_panel = ChartComposer(
        "Relative performance (1.0 = parity)", x_range,
        unit="ratio", height=180, name="optimized-panel-relative",
    )
    relative_panel.figure.yaxis.axis_label = "Relative index (1.0 = parity)"
    pnl_panel = ChartComposer(
        "P&L (%)", x_range, unit="%", height=190, name="optimized-panel-pnl",
    )
    mdd_panel = ChartComposer(
        "MDD (%)", x_range, unit="%", height=200, name="optimized-panel-drawdown",
    )
    exposure_panel = ChartComposer(
        "Exposure (% of NAV)", x_range, unit="%", height=170,
        name="optimized-panel-exposure",
    )
    exposure_panel.figure.yaxis.axis_label = "Exposure (% of NAV, long/cash basis)"

    layer_groups: dict[str, dict[str, list[Any]]] = {case.case_id: {} for case in data.cases}
    exposure_actual_renderers: list[Any] = []
    exposure_target_renderers: list[Any] = []

    close_renderer = _add_line(
        price_panel, series_source, "price", color="#334155", width=1.5,
        visible=data.ohlc is None, name=f"{data.asset} close",
    )
    _add_hover(
        price_panel,
        [close_renderer],
        [("Date", "@date{%F}"), ("Series", "$name"), ("Close", "@price{0,0.0000}")],
    )

    candle_source = None
    candle_wicks = None
    candle_bodies = None
    if data.ohlc is not None:
        # The dense date/close arrays already live on the series source; the
        # candle glyphs reuse them instead of serialising a second copy.
        candle_source = series_source
        candle_wicks = price_panel.figure.segment(
            x0="date", y0="High", x1="date", y1="Low", source=candle_source,
            line_color=palette.wick, line_width=1, visible=True,
            name="price-ohlc:wick",
        )
        candle_bodies = price_panel.figure.vbar(
            x="date", width=0.75 * 24 * 60 * 60 * 1000, top="top", bottom="bottom",
            source=candle_source,
            fill_color={"field": "color"}, line_color={"field": "color"},
            visible=True, name="price-ohlc:body",
        )
        price_panel.figure.y_range.renderers = [
            *price_panel.figure.y_range.renderers, candle_wicks, candle_bodies,
        ]
        _add_hover(
            price_panel,
            [candle_wicks, candle_bodies],
            [
                ("Date", "@date{%F}"), ("Open", "@Open{0.0000}"),
                ("High", "@High{0.0000}"), ("Low", "@Low{0.0000}"),
                ("Close", "@price{0.0000}"),
            ],
        )

    # -- technical overlays: supplied recorded series only ------------------
    indicator_renderers: dict[str, list[Any]] = {
        key: [] for key in data.indicators
    }
    other_unit_panels: dict[str, Any] = {}
    for key, line in data.indicators.items():
        field = f"ind__{key}"
        if field not in series_data:
            continue
        panel = price_panel
        if line.unit != currency:
            panel = other_unit_panels.get(line.unit)
            if panel is None:
                panel = ChartComposer(
                    f"Indicator panel · {line.unit}", x_range, unit=line.unit,
                    height=170, name=f"optimized-panel-indicator-{key}",
                )
                other_unit_panels[line.unit] = panel
        renderer = _add_line(
            panel, series_source, field, color=line.color,
            width=1.4, visible=key in data.initial_indicators,
            name=f"indicator:{key}",
        )
        indicator_renderers[key].append(renderer)
        _add_hover(
            panel,
            [renderer],
            [
                ("Layer", line.label),
                ("Basis", line.basis),
                ("Date", "@date{%F}"),
                (line.label, "@{" + field + "}{0.0000}"),
            ],
        )
    indicator_renderers = {
        key: value for key, value in indicator_renderers.items() if value
    }

    # -- actual fills: one glyph per archived fill row ----------------------
    fill_kinds: dict[tuple[str, str, int], str] = {
        (case_id, interval.asset_id, fill.order): fill.kind
        for case_id, intervals in data.holding_intervals.items()
        for interval in intervals
        for fill in interval.fills
        if fill.order is not None
    }
    fill_rows: list[dict[str, Any]] = []
    for case in data.cases:
        frame = data.fills.get(case.case_id)
        if frame is None or frame.empty:
            continue
        for record in _fill_records(frame, case, fill_kinds):
            record["case_glyph"] = _fill_glyph(
                case.case_id, record["side"], record["kind"]
            )
            fill_rows.append(record)
    fill_source = None
    fill_tags: set[str] = set()
    if fill_rows:
        fill_tags = {str(row_value["case_glyph"]) for row_value in fill_rows}
        fill_source = ColumnDataSource(
            data={key: [row_value[key] for row_value in fill_rows] for key in fill_rows[0]},
            name="optimized-fill-source",
        )

    holding_rows: list[dict[str, Any]] = []
    for case in data.cases:
        if data.metadata[case.case_id].trade_type != "full":
            continue
        for interval in data.holding_intervals.get(case.case_id, ()):
            holding_rows.append(_holding_record(interval, case, data.asset))
    holding_source = None
    holding_tags: set[str] = set()
    if holding_rows:
        holding_tags = {str(row_value["case_status"]) for row_value in holding_rows}
        holding_source = ColumnDataSource(
            data={key: [row_value[key] for row_value in holding_rows] for key in holding_rows[0]},
            name="optimized-holdings-source",
        )

    for case in data.cases:
        case_id = case.case_id
        color = _case_color(case)
        if fill_source is not None:
            case_fills: list[Any] = []
            for glyph_key, marker, size, side in _FILL_GLYPHS:
                tag = f"{case_id}::{glyph_key}"
                if tag not in fill_tags:
                    continue
                view = CDSView(
                    filter=GroupFilter(column_name="case_glyph", group=tag),
                    name=f"fills-view:{case_id}:{glyph_key}",
                )
                fill_color = (
                    palette.buy
                    if side == "buy"
                    else palette.sell if side == "sell" else "#94a3b8"
                )
                renderer = price_panel.figure.scatter(
                    x="date", y="price", source=fill_source, view=view,
                    marker=marker, size=size, fill_color=fill_color,
                    line_color="#ffffff", line_width=1, visible=False,
                    name=f"fills:{case_id}:{glyph_key}",
                )
                price_panel.figure.y_range.renderers = [
                    *price_panel.figure.y_range.renderers, renderer,
                ]
                case_fills.append(renderer)
            if case_fills:
                layer_groups[case_id]["fills"] = case_fills
                _add_hover(
                    price_panel,
                    case_fills,
                    [
                        ("Date", "@date{%F}"),
                        ("Case", "@case"),
                        ("Side", "@side"),
                        ("Kind", "@kind"),
                        ("Fill price", "@price{0,0.0000}"),
                        ("Quantity", "@quantity{0,0.0000}"),
                        ("Fee", "@fee{0,0.00}"),
                        ("Notional", "@notional{0,0.00}"),
                    ],
                )
        if holding_source is not None:
            case_holdings: list[Any] = []
            for status, dash in (("EXIT", "solid"), ("OPEN", "dashed")):
                tag = f"{case_id}::{status.lower()}"
                if tag not in holding_tags:
                    continue
                view = CDSView(
                    filter=GroupFilter(column_name="case_status", group=tag),
                    name=f"holdings-view:{case_id}:{status.lower()}",
                )
                renderer = price_panel.figure.segment(
                    x0="start_ms", y0="start_price", x1="end_ms", y1="end_price",
                    source=holding_source, view=view, line_width=3.0,
                    line_color={"field": "color"}, line_alpha=0.85, line_dash=dash,
                    visible=False, name=f"holdings:{case_id}:{status.lower()}",
                )
                case_holdings.append(renderer)
            if case_holdings:
                layer_groups[case_id]["connectors"] = case_holdings
                _add_hover(
                    price_panel,
                    case_holdings,
                    [
                        ("Holding", "@start_display → @end_display"),
                        ("Status", "@status_display"),
                        ("Case", "@case_label"),
                        ("Asset", "@asset"),
                        ("Price move", "@direction_display"),
                        ("Quantity", "@quantity_display"),
                        ("Fills", "@fills_display"),
                    ],
                )

    performance_renderers: dict[str, Any] = {}
    relative_renderers: dict[str, Any] = {}
    mdd_renderers: dict[str, Any] = {}
    mdd_areas: dict[str, Any] = {}
    for case in data.cases:
        case_id = case.case_id
        color = _case_color(case)
        performance_field = _column_name("perf", case_id)
        if performance_field in series_data:
            renderer = _add_line(
                performance_panel, series_source, performance_field, color=color,
                width=2.1 if case_id == data.bh_case else 1.6, visible=False,
                name=f"performance:{case_id}",
            )
            performance_renderers[case_id] = renderer
        relative_field = _column_name("rel", case_id)
        if relative_field in series_data:
            renderer = _add_line(
                relative_panel, series_source, relative_field, color=color,
                width=1.4, visible=False, name=f"relative:{case_id}",
            )
            relative_renderers[case_id] = renderer
        mdd_field = _column_name("mdd", case_id)
        if mdd_field in series_data:
            renderer = _add_line(
                mdd_panel, series_source, mdd_field, color=color,
                width=1.2 if case_id == data.bh_case else 1.4,
                visible=False, name=f"mdd:{case_id}",
            )
            area = mdd_panel.figure.varea(
                x="date", y1=0, y2=mdd_field, source=series_source,
                fill_color=color, fill_alpha=0.10, visible=False,
                name=f"mdd-area:{case_id}",
            )
            mdd_renderers[case_id] = renderer
            mdd_areas[case_id] = area
        target_field = _column_name("et", case_id)
        actual_field = _column_name("ea", case_id)
        for field_name, suffix, column_color, label, width, dash in (
            (target_field, "target", "#94a3b8", "target", 1.2, "dashed"),
            (actual_field, "actual", "#2563eb", "actual", 1.8, None),
        ):
            if field_name not in series_data:
                continue
            renderer = _add_line(
                exposure_panel, series_source, field_name, color=column_color,
                width=width, visible=False, dash=dash,
                name=f"{case.label} {label} exposure",
            )
            layer_groups[case_id].setdefault("exposure", []).append(renderer)
            if suffix == "actual":
                exposure_actual_renderers.append(renderer)
            else:
                exposure_target_renderers.append(renderer)
            _add_hover(
                exposure_panel,
                [renderer],
                [("Date", "@date{%F}"), ("Series", "$name"),
                 ("Exposure (%)", "@{" + field_name + "}{+0.00}")],
            )
    exposure_panel.figure.y_range = Range1d(start=0, end=100)
    exposure_legend_items = []
    if exposure_actual_renderers:
        exposure_legend_items.append(
            LegendItem(label="Actual", renderers=exposure_actual_renderers)
        )
    if exposure_target_renderers:
        exposure_legend_items.append(
            LegendItem(label="Target", renderers=exposure_target_renderers)
        )
    if exposure_legend_items:
        exposure_panel.figure.add_layout(
            Legend(
                items=exposure_legend_items,
                location="top_right",
                orientation="horizontal",
                click_policy="none",
                name="optimized-exposure-legend",
                label_text_font_size="11px",
                spacing=4,
                padding=2,
                background_fill_alpha=0.65,
                border_line_alpha=0.3,
            )
        )

    # -- Performance / MDD / Relative: primary, optional compare, B&H ------
    bh_id = data.bh_case
    performance_fields = {
        case_id: _column_name("perf", case_id) for case_id in performance_renderers
    }
    mdd_fields = {case_id: _column_name("mdd", case_id) for case_id in mdd_renderers}
    relative_fields = {
        case_id: _column_name("rel", case_id) for case_id in relative_renderers
    }

    def _series_tooltips(
        case_ids: Sequence[str],
        fields: Mapping[str, str],
        fmt: str,
        suffix: str,
    ) -> list[tuple[str, str]]:
        rows: list[tuple[str, str]] = [("Date", "@date{%y%m%d}")]
        for case_id in case_ids:
            field = fields.get(case_id)
            if field:
                rows.append(
                    (
                        f"{data.metadata[case_id].label}{suffix}",
                        f"@{{{field}}}{{{fmt}}}",
                    )
                )
        return rows

    def _initial_ids(store: Mapping[str, Any], *, include_bh: bool) -> list[str]:
        ids = [data.initial_case]
        if include_bh and ids[0] != bh_id and bh_id in store:
            ids.append(bh_id)
        return ids

    def _legend(name: str, items: Mapping[str, Any], ids: Sequence[str]) -> None:
        for case_id, item in items.items():
            item.visible = case_id in ids
        if items:
            panel = (
                performance_panel if name == "optimized-performance-legend" else mdd_panel
            )
            panel.figure.add_layout(
                Legend(
                    items=list(items.values()),
                    location="top_left",
                    orientation="horizontal",
                    click_policy="none",
                    name=name,
                    label_text_font_size="11px",
                    spacing=4,
                    padding=2,
                    background_fill_alpha=0.65,
                    border_line_alpha=0.3,
                )
            )

    performance_legend_items = {
        case_id: LegendItem(
            label=data.metadata[case_id].label, renderers=[renderer]
        )
        for case_id, renderer in performance_renderers.items()
    }
    mdd_legend_items = {
        case_id: LegendItem(
            label=data.metadata[case_id].label, renderers=[renderer]
        )
        for case_id, renderer in mdd_renderers.items()
    }
    performance_initial_ids = _initial_ids(performance_renderers, include_bh=True)
    mdd_initial_ids = _initial_ids(mdd_renderers, include_bh=True)
    relative_initial_ids = _initial_ids(relative_renderers, include_bh=False)
    _legend(
        "optimized-performance-legend", performance_legend_items,
        performance_initial_ids,
    )
    _legend("optimized-mdd-legend", mdd_legend_items, mdd_initial_ids)

    relative_legend_items = {
        case_id: LegendItem(
            label=(
                f"{data.metadata[case_id].label} vs "
                f"{data.metadata[bh_id].label}"
            ),
            renderers=[renderer],
            visible=case_id in relative_initial_ids,
        )
        for case_id, renderer in relative_renderers.items()
    }
    if relative_legend_items:
        relative_panel.figure.add_layout(
            Legend(
                items=list(relative_legend_items.values()),
                location="top_left",
                orientation="horizontal",
                click_policy="none",
                name="optimized-relative-legend",
                label_text_font_size="11px",
                spacing=4,
                padding=2,
                background_fill_alpha=0.65,
                border_line_alpha=0.3,
            )
        )

    def _hover_picker(panel: ChartComposer, kind: str, source=series_source) -> Any:
        """One transparent full-height renderer per panel for the tooltip.

        Its glyph cells partition the shared date axis, so Bokeh selects a
        single row (the nearest archived trading date) without requiring the
        cursor to hit any plotted line.
        """
        if "hover_left" not in source.data:
            left, right = _nearest_date_cells(source.data["date"])
            source.data.update(hover_left=left, hover_right=right)
        picker = panel.figure.quad(
            left="hover_left", right="hover_right",
            top=1e12, bottom=-1e12, source=source,
            fill_alpha=0.0, line_alpha=0.0, visible=True,
            name=f"hover-picker:{kind}",
        )
        # The picker spans the viewport; it must never influence auto-ranging.
        panel.figure.y_range.renderers = [
            renderer for renderer in panel.figure.y_range.renderers
            if renderer is not picker
        ]
        return picker

    performance_hover = HoverTool(
        renderers=[_hover_picker(performance_panel, "performance")],
        mode="vline",
        limit=1,
        point_policy="none",
        tooltips=_series_tooltips(
            performance_initial_ids, performance_fields, "+0.00", " (%)"
        ),
        formatters={"@date": "datetime"},
        name="optimized-performance-hover",
    )
    performance_panel.figure.add_tools(performance_hover)
    mdd_hover = HoverTool(
        renderers=[_hover_picker(mdd_panel, "mdd")],
        mode="vline",
        limit=1,
        point_policy="none",
        tooltips=_series_tooltips(mdd_initial_ids, mdd_fields, "+0.00", " (%)"),
        formatters={"@date": "datetime"},
        name="optimized-mdd-hover",
    )
    mdd_panel.figure.add_tools(mdd_hover)
    relative_hover = HoverTool(
        renderers=[_hover_picker(relative_panel, "relative")],
        mode="vline",
        limit=1,
        point_policy="none",
        tooltips=_series_tooltips(
            relative_initial_ids, relative_fields, "+0.0000", " (index)"
        ),
        formatters={"@date": "datetime"},
        name="optimized-relative-hover",
    )
    relative_panel.figure.add_tools(relative_hover)

    # -- P&L: trade vs monthly, chosen from explicit case metadata ----------
    pnl_rows, pnl_specs = _pnl_payload(data)
    pnl_source = None
    pnl_tags: set[str] = set()
    if pnl_rows:
        pnl_tags = {str(row_value["case"]) for row_value in pnl_rows}
        pnl_source = ColumnDataSource(
            data={key: [row_value[key] for row_value in pnl_rows] for key in pnl_rows[0]},
            name="optimized-pnl-source",
        )
        pnl_panel.figure.add_layout(
            Span(
                location=0, dimension="width", line_color="#94a3b8",
                line_dash="dashed", line_width=1,
            )
        )
        for case in data.cases:
            if case.case_id not in pnl_tags:
                continue
            view = CDSView(
                filter=GroupFilter(column_name="case", group=case.case_id),
                name=f"pnl-view:{case.case_id}",
            )
            renderer = pnl_panel.figure.vbar(
                x="date", width="width", top="pct", bottom=0,
                source=pnl_source, view=view, fill_color={"field": "color"},
                line_color={"field": "color"}, visible=False,
                name=f"pnl:{case.case_id}",
            )
            pnl_panel.figure.y_range.renderers = [
                *pnl_panel.figure.y_range.renderers, renderer,
            ]
            layer_groups[case.case_id]["pnl"] = [renderer]
            _add_hover(
                pnl_panel,
                [renderer],
                [
                    ("Date", "@date{%F}"),
                    ("Basis", "@basis_display"),
                    ("Period", "@period"),
                    ("Return (%)", "@pct{+0.00}"),
                    ("Note", "@partial"),
                ],
            )

    # -- alternative charts (supplied recorded geometry) --------------------
    alternative_sections = []
    for key, chart in data.alternative.items():
        composer = ChartComposer(
            chart.label, x_range, unit=chart.unit, height=260,
            name=f"optimized-panel-alternative-{key}",
        )
        if chart.chart_type == "line":
            values = pd.Series(
                pd.to_numeric(chart.frame["values"], errors="coerce").to_numpy(dtype=float),
                index=chart.frame.index,
            ).dropna()
            if values.empty:
                continue
            renderers = composer.add(
                line_layer(key, chart.label, values, unit=chart.unit, basis=chart.basis)
            )
            composer.figure.add_layout(
                Span(location=0, dimension="width", line_color="#94a3b8",
                     line_dash="dashed", line_width=1)
            )
        else:
            renderers = composer.add(
                line_break_layer(
                    key, chart.label, chart.frame, unit=chart.unit, basis=chart.basis
                )
            )
            _share_horizontal_segment_y(renderers)
        # Use the same date-cell picker as performance charts. A line reuses
        # its own source; line break exposes the archived daily confirmed state,
        # including dates where no new block formed.
        if chart.chart_type == "line":
            hover_source = renderers[0].data_source
            fields = [(chart.label, "@value{0.0000}")]
        else:
            frame = chart.frame.loc[
                chart.frame["line_close"].notna()
                & chart.frame["line_open"].notna()
                & chart.frame["direction"].notna()
                & chart.frame["direction"].ne(0)
            ]
            hover_source = ColumnDataSource(dict(
                date=[int(stamp.value // 1_000_000) for stamp in frame.index],
                line_open=frame["line_open"].tolist(),
                line_close=frame["line_close"].tolist(),
                line_formed=frame["line_formed"].tolist(),
            ), name=f"alternative-hover-source:{key}")
            fields = [("Confirmed open", "@line_open{0.00}"),
                      ("Confirmed close", "@line_close{0.00}"),
                      ("New block", "@line_formed")]
        composer.figure.tools = [tool for tool in composer.figure.tools
                                 if not isinstance(tool, HoverTool)]
        composer.figure.add_tools(HoverTool(
            renderers=[_hover_picker(composer, f"alternative:{key}", hover_source)],
            mode="vline", limit=1, point_policy="none",
            tooltips=[("Date", "@date{%F}"), ("Layer", chart.label),
                      ("Basis", chart.basis), *fields],
            formatters={"@date": "datetime"},
            name=f"optimized-alternative-hover:{key}",
        ))
        # Actual execution markers reuse the one shared fill source: same date,
        # recorded fill price, case/glyph classification, and primary-only
        # visibility as the price panel.  No second fill ledger is serialised.
        alternative_fills: list[Any] = []
        if fill_source is not None:
            for case in data.cases:
                case_id = case.case_id
                for glyph_key, marker, size, side in _FILL_GLYPHS:
                    tag = f"{case_id}::{glyph_key}"
                    if tag not in fill_tags:
                        continue
                    view = CDSView(
                        filter=GroupFilter(column_name="case_glyph", group=tag),
                        name=f"alt-fills-view:{key}:{case_id}:{glyph_key}",
                    )
                    fill_color = (
                        palette.buy
                        if side == "buy"
                        else palette.sell if side == "sell" else "#94a3b8"
                    )
                    alt_renderer = composer.figure.scatter(
                        x="date", y="price", source=fill_source, view=view,
                        marker=marker, size=size, fill_color=fill_color,
                        line_color="#ffffff", line_width=1, visible=False,
                        name=f"alt-fills:{key}:{case_id}:{glyph_key}",
                    )
                    alternative_fills.append(alt_renderer)
                    layer_groups[case_id].setdefault("fills", []).append(alt_renderer)
        if alternative_fills:
            _add_hover(
                composer,
                alternative_fills,
                [
                    ("Date", "@date{%F}"),
                    ("Case", "@case"),
                    ("Side", "@side"),
                    ("Kind", "@kind"),
                    ("Fill price", "@price{0,0.0000}"),
                    ("Quantity", "@quantity{0,0.0000}"),
                ],
            )
        alternative_sections.append(
            _collapsible(
                f"Alternative chart · {chart.label}", composer.figure,
                name=f"alternative-{key}", expanded=False,
            )
        )

    indicator_sections = []
    for unit, composer in other_unit_panels.items():
        indicator_sections.append(
            _collapsible(
                f"Indicator panel · {unit}", composer.figure,
                name=f"indicator-{unit}", expanded=False,
            )
        )

    # -- controls ----------------------------------------------------------
    case_options = [
        (case.case_id, f"{data.metadata[case.case_id].label} [{case.case_id}]")
        for case in data.cases
    ]
    strategy_select = Select(
        title="Strategy · 전략 선택",
        value=data.initial_case,
        options=case_options,
        sizing_mode="stretch_width",
        name="optimized-strategy-select",
        css_classes=["opt-strategy-cell"],
        stylesheets=[InlineStyleSheet(css=_STRATEGY_CELL_CSS)],
    )
    compare_select = Select(
        title="Compare · 비교 (optional)",
        value="",
        options=[("", "None"), *case_options],
        sizing_mode="stretch_width",
        name="optimized-compare-select",
        css_classes=["opt-compare-cell"],
        stylesheets=[InlineStyleSheet(css=_COMPARE_CELL_CSS)],
    )
    indicator_labels = {key: line.label for key, line in data.indicators.items()}
    alternative_labels = {key: chart.label for key, chart in data.alternative.items()}
    description = Div(
        text=_description_html(
            data.metadata[data.initial_case], indicator_labels, alternative_labels
        ),
        sizing_mode="stretch_width",
        name="optimized-case-description",
        css_classes=["opt-description-cell"],
        stylesheets=[InlineStyleSheet(css=_DESCRIPTION_CELL_CSS)],
    )
    reset_button = Button(
        label="Full period", button_type="default", width=100,
        name="optimized-reset-view", css_classes=["opt-period-cell"],
        stylesheets=[InlineStyleSheet(css=_PERIOD_CELL_CSS)],
    )
    controls_row = row(
        [strategy_select, compare_select, description],
        sizing_mode="stretch_width", align="center", spacing=8,
        name="optimized-control-row", css_classes=["opt-control-row"],
        stylesheets=[InlineStyleSheet(css=_CONTROL_ROW_CSS)],
    )
    legend = Div(
        text="", sizing_mode="stretch_width", name="optimized-legend",
        css_classes=["opt-legend-cell"],
        stylesheets=[InlineStyleSheet(css=_LEGEND_CELL_CSS)],
    )
    legend_row = row(
        [legend, reset_button], sizing_mode="stretch_width",
        align="center", spacing=8, name="optimized-legend-row",
        css_classes=["opt-legend-row"],
        stylesheets=[InlineStyleSheet(css=_LEGEND_ROW_CSS)],
    )

    candle_options = [("line", "Close line")]
    if data.ohlc is not None:
        candle_options.append(("candle", "OHLC candles"))
    price_view = Select(
        title="Price view", value="candle" if data.ohlc is not None else "line",
        options=candle_options, width=180,
        disabled=data.ohlc is None, name="optimized-price-view",
        css_classes=["opt-price-view-cell"],
        stylesheets=[InlineStyleSheet(css=_PRICE_VIEW_CELL_CSS)],
    )
    price_note = Div(
        text=(
            ""
            if data.ohlc is not None
            else "<p>OHLC is not recorded for this asset, so candles are "
            "disabled; no synthetic OHLC is drawn.</p>"
        ),
        sizing_mode="stretch_width", name="optimized-price-note",
    )

    if indicator_renderers:
        indicator_control = CheckboxGroup(
            labels=[indicator_labels.get(key, key) for key in indicator_renderers],
            active=[
                index
                for index, key in enumerate(indicator_renderers)
                if key in data.initial_indicators
            ],
            inline=True, sizing_mode="stretch_width",
            name="optimized-indicator-control",
        )

        indicator_control.js_on_change(
            "active",
            CustomJS(
                args=dict(
                    keys=list(indicator_renderers),
                    renderers={key: value for key, value in indicator_renderers.items()},
                ),
                code="""
                const enabled = new Set(cb_obj.active);
                for (let i = 0; i < keys.length; i++) {
                    for (const renderer of renderers[keys[i]]) {
                        renderer.visible = enabled.has(i);
                    }
                }
                """,
            ),
        )
    else:
        indicator_control = None

    price_controls = row(
        [
            (
                indicator_control
                if indicator_control is not None
                else Spacer(
                    sizing_mode="stretch_width",
                    name="optimized-price-controls-spacer",
                )
            ),
            price_view,
        ],
        sizing_mode="stretch_width", align="center", spacing=10,
        name="optimized-price-controls", css_classes=["opt-price-controls"],
        stylesheets=[InlineStyleSheet(css=_PRICE_CONTROLS_CSS)],
    )

    if candle_wicks is not None and candle_bodies is not None:
        price_view.js_on_change(
            "value",
            CustomJS(
                args=dict(
                    line=close_renderer, wick=candle_wicks, body=candle_bodies
                ),
                code="""
                const candles = cb_obj.value === "candle";
                line.visible = !candles;
                wick.visible = candles;
                body.visible = candles;
                """,
            ),
        )

    # -- summary table -----------------------------------------------------
    summary_rows = _summary_rows(data)
    summary_fields = ["case_id", *[field for field, _title in _SUMMARY_FIELDS]]
    summary_source = _table_source(summary_rows, summary_fields)
    summary_source.name = "optimized-summary-source"
    summary_table = DataTable(
        source=summary_source,
        columns=_table_columns(list(_SUMMARY_FIELDS)),
        height=200, sizing_mode="stretch_width", selectable=True,
        index_position=None, name="optimized-summary-table",
    )

    # -- annual matrix -----------------------------------------------------
    annual_rows, annual_years = _annual_rows(data)
    annual_fields = [
        "case_id", "strategy", *[f"year_{year}" for year in annual_years], "partial",
    ]
    annual_source = _table_source(annual_rows, annual_fields)
    annual_source.name = "optimized-annual-source"
    annual_table = DataTable(
        source=annual_source,
        columns=_table_columns([
            ("strategy", "Strategy"),
            *[(f"year_{year}", str(year)) for year in annual_years],
            ("partial", "Partial calendar years (*)"),
        ]),
        height=min(280, 60 + 28 * len(annual_rows)),
        sizing_mode="stretch_width", name="optimized-annual-table",
    )

    # -- FFN selected statistics ------------------------------------------
    ffn_rows = _ffn_rows(data)
    ffn_fields = ["case_id", "strategy", *[key for key, _label, _kind in _FFN_SPECS]]
    ffn_source = _table_source(ffn_rows, ffn_fields)
    ffn_source.name = "optimized-ffn-source"
    ffn_table = DataTable(
        source=ffn_source,
        columns=_table_columns([
            ("strategy", "Strategy"),
            *[(key, label) for key, label, _kind in _FFN_SPECS],
        ]),
        height=min(300, 60 + 28 * len(ffn_rows)),
        sizing_mode="stretch_width", name="optimized-ffn-table",
    )

    # -- underperformance / regime matrices -------------------------------
    labels = {case.case_id: data.metadata[case.case_id].label for case in data.cases}

    def _case_rows(source: Mapping[str, Sequence[dict[str, Any]]]):
        rows = []
        for case_id, items in source.items():
            if case_id not in labels:
                continue
            for item in items:
                rows.append({**item, "case_id": case_id, "case_label": labels[case_id]})
        return rows

    event_fields = [
        "case_id", "case_label", "period_id", "method", "window_label",
        "rank_label", "dates", "return_display", "excess_display",
        "relative_display", "mdd_display", "exposure_display",
        "exposure_range_display", "trades_display", "duration_display",
        "related_display", "matched_display", "status", "start_ms", "end_ms",
    ]
    regime_fields = [
        "case_id", "case_label", "regime_id", "rule_id", "window", "requested",
        "asset_display", "strategy_display", "benchmark_display",
        "relative_display", "exposure_display", "exposure_range_display",
        "trades_display", "observations", "partial", "start_ms", "end_ms",
    ]
    event_rows = sorted(
        _case_rows(data.events),
        key=lambda item: (
            item["case_label"], item["method"], item["window_label"],
            item["rank_label"], item["period_id"],
        ),
    )
    regime_rows = sorted(
        _case_rows(data.regimes),
        key=lambda item: (item["case_label"], item["start_ms"] or 0, item["regime_id"]),
    )
    event_source = _table_source(event_rows, event_fields)
    event_source.name = "optimized-event-source"
    # Filtering flips one boolean per row; the event rows themselves are
    # serialized once, never copied into each select callback.
    event_filter = BooleanFilter(booleans=[True] * len(event_rows))
    event_view = CDSView(filter=event_filter, name="optimized-event-view")
    regime_source = _table_source(regime_rows, regime_fields)
    regime_source.name = "optimized-regime-source"

    method_values = sorted(
        {str(item["method"]) for item in event_rows if item.get("method")}
    )
    method_options = [("All", "All methods")] + [
        (method, str(data.methods.get(method, {}).get("label", method)))
        for method in method_values
    ]
    all_windows = sorted(
        {str(item["window_label"]) for item in event_rows if item.get("window_label")},
        key=_window_key,
    )
    method_select = Select(
        title="Ranking method", value="All", options=method_options,
        sizing_mode="stretch_width", name="optimized-method-select",
    )
    window_select = Select(
        title="Window (sessions)", value="All", options=["All", *all_windows],
        sizing_mode="stretch_width", name="optimized-window-select", visible=False,
    )
    method_note = Div(
        text='<div class="opt-head"><p>Choose a ranking method. The window control '
        "appears only for methods that rank rolling windows; HWM ranking ignores it.</p></div>",
        sizing_mode="stretch_width", name="optimized-method-note",
    )

    event_table = DataTable(
        source=event_source,
        view=event_view,
        columns=_table_columns([
            ("case_label", "Case"), ("period_id", "Period"),
            ("method", "Method"), ("window_label", "Window"),
            ("rank_label", "Rank"), ("dates", "Dates"),
            ("return_display", "Strategy return"), ("excess_display", "Excess S−BH"),
            ("relative_display", "Growth relative"),
            ("mdd_display", "MDD improvement"), ("exposure_display", "Exposure"),
            ("exposure_range_display", "Exposure range"),
            ("trades_display", "Buy / sell"),
            ("duration_display", "Duration (episode / P→T)"),
            ("related_display", "Related windows"),
            ("matched_display", "Matched comparator"),
            ("status", "Status"),
        ]),
        height=280, sizing_mode="stretch_width", selectable=True,
        name="optimized-event-table",
    )
    regime_table = DataTable(
        source=regime_source,
        columns=_table_columns([
            ("case_label", "Case"), ("regime_id", "Regime"),
            ("window", "Observed window"), ("requested", "Requested"),
            ("asset_display", "Asset"), ("strategy_display", "Strategy"),
            ("benchmark_display", "BH"), ("relative_display", "Relative"),
            ("exposure_display", "Exposure"),
            ("exposure_range_display", "Exposure range"),
            ("trades_display", "Buy / sell"),
            ("observations", "Obs"), ("partial", "Partial"),
        ]),
        height=260, sizing_mode="stretch_width", selectable=True,
        name="optimized-regime-table",
    )

    event_panel = TabPanel(
        child=column(
            Div(
                text=(
                    '<div class="opt-head"><h3 style="font-size:15px;margin:4px 0">'
                    "Underperformance events</h3><p>Archived rankings for every "
                    "published case. MDD improvement is the archived "
                    "strategy-minus-benchmark drawdown column; positive means the "
                    "strategy drawdown was smaller than buy & hold. HWM ranking has no "
                    "window; rolling methods carry the recorded sessions. Related "
                    "windows list overlapping rolling periods. Matched comparators use "
                    "the exact same interval and are ex-post only. Tap a row to select "
                    "that case and zoom the shared X range.</p></div>"
                ),
                sizing_mode="stretch_width",
            ),
            method_select,
            window_select,
            method_note,
            event_table,
            sizing_mode="stretch_width",
        ),
        title="Underperformance events",
    )
    regime_panel = TabPanel(
        child=column(
            Div(
                text=(
                    '<div class="opt-head"><h3 style="font-size:15px;margin:4px 0">'
                    "Regime windows</h3><p>Overlapping descriptive windows from the "
                    "versioned E01–E10 registry for every published case. Tap a row "
                    "to select that case and zoom.</p></div>"
                ),
                sizing_mode="stretch_width",
            ),
            regime_table,
            sizing_mode="stretch_width",
        ),
        title="Regime windows",
    )

    specs = {
        case.case_id: {
            "label": data.metadata[case.case_id].label,
            "color": _case_color(case),
            "trade_type": data.metadata[case.case_id].trade_type,
        }
        for case in data.cases
    }
    descriptions = {
        case.case_id: _description_html(
            data.metadata[case.case_id], indicator_labels, alternative_labels
        )
        for case in data.cases
    }
    indicator_defaults = {
        case.case_id: [
            index
            for index, key in enumerate(indicator_renderers)
            if key in data.metadata[case.case_id].indicators
        ]
        for case in data.cases
    }
    pnl_titles = {}
    for case in data.cases:
        spec = pnl_specs.get(case.case_id) or {
            "basis": "none",
            "title": f"P&L (%) · {data.metadata[case.case_id].label}",
            "note": "No P&L series is available for this case.",
        }
        pnl_titles[case.case_id] = {
            "basis": spec["basis"],
            "title": spec["title"],
            "note": _html.escape(str(spec["note"])),
        }
    initial_pnl = pnl_titles[data.initial_case]
    pnl_note = Div(
        text=f'<div class="opt-head"><p>{_html.escape(initial_pnl["note"])}</p></div>',
        sizing_mode="stretch_width", name="optimized-pnl-note",
    )

    series_js = """
    const labelOf = (caseId) => (specs[caseId] || {label: caseId}).label;
    const panelIds = (primary, compareId, store) => {
        const ids = [primary];
        if (primary !== bh_id && store[bh_id]) ids.push(bh_id);
        if (compareId && !ids.includes(compareId)) ids.push(compareId);
        return ids;
    };
    const setVisible = (store, ids) => {
        for (const id in store) store[id].visible = ids.includes(id);
    };
    const setLegend = (items, ids) => {
        for (const id in items) items[id].visible = ids.includes(id);
    };
    const tooltipRows = (ids, fields, fmt, suffix) => {
        const rows = [["Date", "@date{%y%m%d}"]];
        for (const id of ids) {
            const field = fields[id];
            if (field) {
                rows.push([labelOf(id) + suffix, "@{" + field + "}{" + fmt + "}"]);
            }
        }
        return rows;
    };
    const titleParts = (primary, compareId) => {
        const parts = [labelOf(primary)];
        if (compareId && compareId !== primary) parts.push(labelOf(compareId));
        if (primary !== bh_id) parts.push("Buy & hold");
        return parts;
    };
    const divLegend = (primary, compareId) => {
        const primarySpec = specs[primary] || {label: primary, color: "#475569"};
        const bhSpec = specs[bh_id] || {label: "Buy & hold", color: "#111827"};
        const parts = [
            '<span style="color:' + primarySpec.color + '">\u25a0</span> selected: ' + primarySpec.label,
            '<span style="color:' + bhSpec.color + '">\u25a0</span> buy & hold: ' + bhSpec.label,
        ];
        if (compareId && compareId !== primary) {
            const compareSpec = specs[compareId] || {label: compareId, color: "#475569"};
            parts.push('<span style="color:' + compareSpec.color + '">\u25a0</span> compare: ' + compareSpec.label);
        }
        return '<div style="font:12px system-ui;color:#475569">' + parts.join(" &nbsp; ") + '</div>';
    };
    const descriptionHtml = (primary, compareId) => {
        let html = descriptions[primary] || "";
        if (compareId && compareId !== primary) {
            html += '<p style="margin-top:6px"><b>Compare</b></p>' +
                (descriptions[compareId] || "");
        }
        return html;
    };
    const applySeries = (primary, compareId) => {
        const performanceIds = panelIds(primary, compareId, performance_renderers);
        const mddIds = panelIds(primary, compareId, mdd_renderers);
        const relativeIds = [primary];
        if (compareId && compareId !== primary) relativeIds.push(compareId);
        setVisible(performance_renderers, performanceIds);
        setVisible(mdd_renderers, mddIds);
        for (const id in mdd_areas) mdd_areas[id].visible = mddIds.includes(id);
        setVisible(relative_renderers, relativeIds);
        setLegend(performance_legend_items, performanceIds);
        setLegend(mdd_legend_items, mddIds);
        setLegend(relative_legend_items, relativeIds);
        performance_hover.tooltips = tooltipRows(performanceIds, performance_fields, "+0.00", " (%)");
        mdd_hover.tooltips = tooltipRows(mddIds, mdd_fields, "+0.00", " (%)");
        relative_hover.tooltips = tooltipRows(relativeIds, relative_fields, "+0.0000", " (index)");
        const parts = titleParts(primary, compareId);
        performance_panel.title.text = "Performance · " + parts.join(" / ") + " (%)";
        mdd_panel.title.text = "MDD · " + parts.join(" / ") + " (%)";
        relative_panel.title.text = "Relative performance · " + parts.join(" / ") + " (1.0 = parity)";
    };
    """

    show_js = series_js + """
    const key = cb_obj.value;
    if (compare.value === key) compare.value = "";
    const allRenderers = [];
    for (const group of Object.values(layers)) {
        for (const renderers of Object.values(group)) allRenderers.push(...renderers);
    }
    for (const renderer of allRenderers) renderer.visible = false;
    const show = (caseId, group) => {
        const entry = layers[caseId];
        if (!entry || !entry[group]) return;
        for (const renderer of entry[group]) renderer.visible = true;
    };
    show(key, "fills");
    show(key, "connectors");
    show(key, "exposure");
    show(key, "pnl");
    applySeries(key, compare.value);

    const spec = specs[key] || {label: key, color: "#475569"};
    exposure_panel.title.text = "Exposure · " + spec.label + " actual vs target (%)";
    price_panel.title.text = "{asset} price · actual fills · " + spec.label;
    pnl_panel.title.text = (pnl_titles[key] || {}).title || ("P&L (%) · " + spec.label);
    pnl_note.text = '<div class="opt-head"><p>' +
        ((pnl_titles[key] || {}).note || "No P&L series is available for this case.") +
        "</p></div>";
    description.text = descriptionHtml(key, compare.value);
    if (indicator_control) indicator_control.active = indicator_defaults[key] || [];
    legend.text = divLegend(key, compare.value);
    """.replace("{asset}", data.asset)

    series_args = dict(
        specs=specs,
        bh_id=data.bh_case,
        performance_renderers=performance_renderers,
        mdd_renderers=mdd_renderers,
        mdd_areas=mdd_areas,
        relative_renderers=relative_renderers,
        performance_fields=performance_fields,
        mdd_fields=mdd_fields,
        relative_fields=relative_fields,
        performance_legend_items=performance_legend_items,
        mdd_legend_items=mdd_legend_items,
        relative_legend_items=relative_legend_items,
        performance_hover=performance_hover,
        mdd_hover=mdd_hover,
        relative_hover=relative_hover,
        performance_panel=performance_panel.figure,
        mdd_panel=mdd_panel.figure,
        relative_panel=relative_panel.figure,
        descriptions=descriptions,
        description=description,
    )
    strategy_select.js_on_change(
        "value",
        CustomJS(
            args=dict(
                **series_args,
                layers=layer_groups,
                indicator_defaults=indicator_defaults,
                indicator_control=indicator_control,
                pnl_titles=pnl_titles,
                exposure_panel=exposure_panel.figure,
                pnl_panel=pnl_panel.figure,
                price_panel=price_panel.figure,
                legend=legend,
                pnl_note=pnl_note,
                compare=compare_select,
            ),
            code=show_js,
        ),
    )
    compare_select.js_on_change(
        "value",
        CustomJS(
            args=dict(
                **series_args,
                strategy=strategy_select,
                legend=legend,
            ),
            code=series_js + """
            applySeries(strategy.value, cb_obj.value);
            legend.text = divLegend(strategy.value, cb_obj.value);
            description.text = descriptionHtml(strategy.value, cb_obj.value);
            """,
        ),
    )

    summary_source.selected.js_on_change(
        "indices",
        CustomJS(
            args=dict(
                source=summary_source, strategy=strategy_select,
                compare=compare_select,
            ),
            code="""
            if (!cb_obj.indices.length) return;
            const index = cb_obj.indices[0];
            const caseId = source.data.case_id[index];
            if (!caseId) return;
            if (compare.value === caseId) compare.value = "";
            if (strategy.value !== caseId) strategy.value = caseId;
            """,
        ),
    )

    requires_map = {
        method: bool(meta.get("requires_window")) for method, meta in data.methods.items()
    }
    method_descriptions = {
        method: str(meta.get("description") or "")
        for method, meta in data.methods.items()
    }
    method_windows = {
        method: [str(value) for value in values]
        for method, values in data.method_windows.items()
    }

    method_js = """
    const method = method_select.value;
    const requiresWindow = requires_map[method] === true;
    const windows = method_windows[method] || [];
    window_select.options = ["All"].concat(windows);
    window_select.value = "All";
    window_select.visible = requiresWindow;
    method_note.text = '<div class="opt-head"><p>' +
        (method_descriptions[method] || "All archived rankings.") + "</p></div>";
    const rows = source.data;
    const visible = [];
    for (let i = 0; i < rows.method.length; i++) {
        visible.push(
            (method === "All" || rows.method[i] === method) &&
            (!requiresWindow || window_select.value === "All" ||
             rows.window_label[i] === window_select.value)
        );
    }
    filter.booleans = visible;
    filter.change.emit();
    source.change.emit();
    source.selected.indices = [];
    """
    window_js = """
    const method = method_select.value;
    const requiresWindow = requires_map[method] === true;
    const rows = source.data;
    const visible = [];
    for (let i = 0; i < rows.method.length; i++) {
        visible.push(
            (method === "All" || rows.method[i] === method) &&
            (!requiresWindow || window_select.value === "All" ||
             rows.window_label[i] === window_select.value)
        );
    }
    filter.booleans = visible;
    filter.change.emit();
    source.change.emit();
    source.selected.indices = [];
    """
    method_select.js_on_change(
        "value",
        CustomJS(
            args=dict(
                source=event_source, filter=event_filter,
                method_select=method_select, window_select=window_select,
                method_note=method_note, requires_map=requires_map,
                method_windows=method_windows, method_descriptions=method_descriptions,
            ),
            code=method_js,
        ),
    )
    window_select.js_on_change(
        "value",
        CustomJS(
            args=dict(
                source=event_source, filter=event_filter,
                method_select=method_select, window_select=window_select,
                requires_map=requires_map,
            ),
            code=window_js,
        ),
    )

    zoom_js = """
    if (!cb_obj.indices.length) return;
    const index = cb_obj.indices[0];
    const caseId = source.data.case_id[index];
    if (caseId && compare.value === caseId) compare.value = "";
    if (caseId && strategy.value !== caseId) strategy.value = caseId;
    const start = source.data.start_ms[index];
    let end = source.data.end_ms[index];
    if (end == null) end = fallback_end;
    if (start != null && end != null && end > start) {
        xr.start = start;
        xr.end = end;
    }
    """
    last_ms = int(grid[-1].value // 1_000_000)
    for source in (event_source, regime_source):
        source.selected.js_on_change(
            "indices",
            CustomJS(
                args=dict(
                    source=source, xr=x_range, strategy=strategy_select,
                    compare=compare_select, fallback_end=last_ms,
                ),
                code=zoom_js,
            ),
        )

    reset_button.js_on_event(
        "button_click",
        CustomJS(
            args=dict(xr=x_range, full_start=start, full_end=end),
            code="xr.start = full_start; xr.end = full_end;",
        ),
    )

    def _title_parts(primary_id: str, compare_id: str | None) -> list[str]:
        parts = [specs[primary_id]["label"]]
        if compare_id and compare_id != primary_id:
            parts.append(specs[compare_id]["label"])
        if primary_id != bh_id:
            parts.append("Buy & hold")
        return parts

    def _div_legend(primary_id: str, compare_id: str | None) -> str:
        primary_spec = specs[primary_id]
        bh_spec = specs[bh_id]
        parts = [
            f'<span style="color:{primary_spec["color"]}">■</span> '
            f"selected: {primary_spec['label']}",
            f'<span style="color:{bh_spec["color"]}">■</span> '
            f"buy & hold: {bh_spec['label']}",
        ]
        if compare_id and compare_id != primary_id:
            compare_spec = specs[compare_id]
            parts.append(
                f'<span style="color:{compare_spec["color"]}">■</span> '
                f"compare: {compare_spec['label']}"
            )
        return '<div style="font:12px system-ui;color:#475569">' + " &nbsp; ".join(parts) + "</div>"

    def _apply_series(primary_id: str, compare_id: str | None) -> None:
        performance_ids = [primary_id]
        if primary_id != bh_id and bh_id in performance_renderers:
            performance_ids.append(bh_id)
        if compare_id and compare_id not in performance_ids:
            performance_ids.append(compare_id)
        mdd_ids = [primary_id]
        if primary_id != bh_id and bh_id in mdd_renderers:
            mdd_ids.append(bh_id)
        if compare_id and compare_id not in mdd_ids:
            mdd_ids.append(compare_id)
        relative_ids = [primary_id]
        if compare_id and compare_id != primary_id:
            relative_ids.append(compare_id)
        for store, ids in (
            (performance_renderers, performance_ids),
            (mdd_renderers, mdd_ids),
            (relative_renderers, relative_ids),
            (mdd_areas, mdd_ids),
        ):
            for case_id, renderer in store.items():
                renderer.visible = case_id in ids
        for items, ids in (
            (performance_legend_items, performance_ids),
            (mdd_legend_items, mdd_ids),
            (relative_legend_items, relative_ids),
        ):
            for case_id, item in items.items():
                item.visible = case_id in ids
        performance_hover.tooltips = _series_tooltips(
            performance_ids, performance_fields, "+0.00", " (%)"
        )
        mdd_hover.tooltips = _series_tooltips(
            mdd_ids, mdd_fields, "+0.00", " (%)"
        )
        relative_hover.tooltips = _series_tooltips(
            relative_ids, relative_fields, "+0.0000", " (index)"
        )
        parts = " / ".join(_title_parts(primary_id, compare_id))
        performance_panel.figure.title.text = f"Performance · {parts} (%)"
        mdd_panel.figure.title.text = f"MDD · {parts} (%)"
        relative_panel.figure.title.text = (
            f"Relative performance · {parts} (1.0 = parity)"
        )

    def _select_initial(case_id: str) -> None:
        for entry in layer_groups.values():
            for renderers in entry.values():
                for renderer in renderers:
                    renderer.visible = False

        def show(target: str, group: str) -> None:
            for renderer in layer_groups.get(target, {}).get(group, ()):
                renderer.visible = True

        show(case_id, "fills")
        show(case_id, "connectors")
        show(case_id, "exposure")
        show(case_id, "pnl")
        _apply_series(case_id, None)

    _select_initial(data.initial_case)

    # Explicit price-window fit. Bokeh's native auto-range can retain bounds
    # contributed by sparse/filtered glyphs or earlier manual Y zoom. Fit only
    # the selected date window of the active price representation and visible
    # same-currency overlays, without letting sparse fill glyphs distort scale.
    from .composer import install_price_window_fit

    install_price_window_fit(
        price_panel.figure, series_source, close_renderer, candle_wicks,
        {
            f"ind__{key}": renderer
            for key, renderers in indicator_renderers.items()
            for renderer in renderers
            if renderer in price_panel.figure.renderers
        },
    )
    initial_spec = specs[data.initial_case]
    exposure_panel.figure.title.text = (
        f"Exposure · {initial_spec['label']} actual vs target (%)"
    )
    price_panel.figure.title.text = (
        f"{data.asset} price · actual fills · {initial_spec['label']}"
    )
    initial_pnl = pnl_titles[data.initial_case]
    pnl_panel.figure.title.text = initial_pnl["title"]
    legend.text = _div_legend(data.initial_case, None)

    # Normal execution diagnostics belong to verification artifacts, not the UI.
    notes = [
        note for note in data.notes
        if "archived case(s) are not published by the recorded visibility/selection metadata." not in str(note)
        and not ("indicator series from recorded metadata once per asset/fingerprint;" in str(note)
                 and "verified host-side." in str(note))
    ]
    notes_html = "".join(
        f"<p>· {_html.escape(str(note))}</p>" for note in notes
    )
    if data.provisional:
        notes_html = (
            '<p class="opt-caution"><b>Provisional local preview</b> · '
            + _html.escape(
                data.notice
                or "recorded archived case set; not a completed new research run."
            )
            + "</p>"
        ) + notes_html
    notes_div = Div(
        text=f'<div class="opt-head">{notes_html}</div>' if notes_html else "",
        sizing_mode="stretch_width", name="optimized-notes",
    )

    intro = Div(
        text=(
            '<div class="opt-head">'
            f"<h1>{data.asset} · strategy research report</h1>"
            "</div>"
        ),
        sizing_mode="stretch_width",
        name="optimized-intro",
    )

    summary_heading = Div(
        text=(
            '<div class="opt-head"><h2>Performance summary</h2>'
            "<p>Click a row to select that strategy.</p></div>"
        ),
        sizing_mode="stretch_width",
    )
    annual_heading = Div(
        text=(
            '<div class="opt-head"><h2>Annual returns</h2>'
            "<p>Actual calendar-year returns per strategy. A trailing * marks a "
            "partial year, also listed in the last column.</p></div>"
        ),
        sizing_mode="stretch_width",
    )
    ffn_heading = Div(
        text=(
            '<div class="opt-head"><h2>FFN comparison summary</h2>'
            "<p>Missing values are shown as —.</p></div>"
        ),
        sizing_mode="stretch_width",
    )

    exposure_note = Div(
        text=(
            '<div class="opt-head"><p>Exposure is the selected case\'s recorded '
            "invested weight on a fixed 0–100% long/cash axis. <b>Actual</b> is the "
            "recorded post-fill exposure; <b>Target</b> is drawn only where the "
            "archive records one. A NULL target is not replaced by zero.</p></div>"
        ),
        sizing_mode="stretch_width", name="optimized-exposure-note",
    )
    tabs = Tabs(
        tabs=[event_panel, regime_panel], sizing_mode="stretch_width",
        name="optimized-matrices",
    )

    sections: list[Any] = [
        intro,
        notes_div,
        summary_heading,
        summary_table,
        controls_row,
        legend_row,
        price_panel.figure,
        price_controls,
        price_note,
        *alternative_sections,
        *indicator_sections,
        _collapsible(
            "Performance (%)", performance_panel.figure,
            name="cumulative", expanded=True,
        ),
        _collapsible(
            "Relative performance", relative_panel.figure,
            name="relative", expanded=False,
        ),
        _collapsible(
            "Exposure (%)",
            column([exposure_panel.figure, exposure_note], sizing_mode="stretch_width"),
            name="exposure", expanded=True,
        ),
        _collapsible(
            "P&L (%)", column([pnl_panel.figure, pnl_note], sizing_mode="stretch_width"),
            name="pnl", expanded=True,
        ),
        _collapsible(
            "MDD (%)", mdd_panel.figure, name="mdd", expanded=True,
        ),
        _collapsible(
            "Annual Returns",
            column([annual_heading, annual_table], sizing_mode="stretch_width"),
            name="annual", expanded=True,
        ),
        ffn_heading,
        ffn_table,
        tabs,
    ]
    layout = column(
        *sections,
        sizing_mode="stretch_width",
        name="optimized-report-page",
    )
    return layout


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _asset_payload(value: Mapping[str, Any] | None, asset: str) -> Mapping[str, Any] | None:
    """Accept page-agnostic or per-asset supplied analysis payloads."""
    if not value:
        return None
    if any(key in ASSETS for key in value):
        selected = value.get(asset)
        return selected if isinstance(selected, Mapping) else None
    return value


def render_pages(
    db_path: str | Path,
    research_dir: str | Path,
    out_dir: str | Path,
    *,
    case_metadata: Mapping[str, Any] | None = None,
    analysis: Mapping[str, Any] | None = None,
    indicators: Mapping[str, Any] | None = None,
    alternatives: Mapping[str, Any] | None = None,
    assets: Sequence[str] = ASSETS,
) -> dict[str, Any]:
    """Render the three standalone asset pages and return bounded metadata.

    ``case_metadata``, ``analysis``, ``indicators`` and ``alternatives`` are
    explicit, already-computed inputs.  When ``analysis`` is omitted the
    host-side carry-over analysis is called for every archived case.  When the
    archive records the optional v3 indicator-method metadata and the caller
    does not supply indicator/alternative inputs, the host-side prepare step
    replays each recorded method once per asset/fingerprint and passes the
    results here; an archive with no recorded metadata still invents nothing.
    Explicit caller inputs override the prepared ones.
    """
    from bokeh.embed import file_html
    from bokeh.resources import INLINE

    started = time.perf_counter()
    db = Path(db_path)
    research = Path(research_dir)
    destination = Path(out_dir)
    if not research.is_dir():
        raise FileNotFoundError(f"Research directory not found: {research}")
    destination.mkdir(parents=True, exist_ok=True)

    connection = _connect(db)
    try:
        allowed: set[str] = set()
        for asset in assets:
            cases, _ = _case_specs(connection, asset)
            allowed.update(case.case_id for case in cases)
        if not allowed:
            raise ValueError("No publishable cases found")
        legacy_relative_path = research / "relative_paths.csv"
        legacy_layout = ArchiveReader(connection).layout()
        relative = (
            _read_relative_paths(legacy_relative_path, allowed)
            if legacy_relative_path.is_file() and not legacy_layout.case_state
            else None
        )
        events = _read_events(research / "underperformance_periods.csv", allowed)
        regimes = _read_regimes(research / "regime.csv", allowed)

        prepared_pages: Mapping[str, Any] | None = None
        if _has_indicator_metadata(connection) and (
            indicators is None or alternatives is None
        ):
            from .carryover_prepare import prepare_report_inputs

            prepared_pages = prepare_report_inputs(db, research, assets=assets)

        pages: dict[str, dict[str, Any]] = {}
        for asset in assets:
            page_started = time.perf_counter()
            page_metadata = _asset_payload(case_metadata, asset)
            page_indicators = _asset_payload(indicators, asset)
            page_alternatives = _asset_payload(alternatives, asset)
            prepared_notes: tuple[str, ...] = ()
            prepared = None if prepared_pages is None else prepared_pages.get(asset)
            if prepared is not None:
                prepared_notes = prepared.notes
                page_metadata = (
                    _merge_metadata(prepared.case_metadata, page_metadata)
                    if page_metadata
                    else prepared.case_metadata
                )
                page_indicators = {
                    **prepared.indicators,
                    **(page_indicators or {}),
                }
                page_alternatives = {
                    **prepared.alternatives,
                    **(page_alternatives or {}),
                }
            data = _load_page_data(
                connection, asset, research, relative, events, regimes,
                case_metadata=page_metadata,
                analysis=analysis,
                indicators=page_indicators,
                alternatives=page_alternatives,
                prepared_notes=prepared_notes,
            )
            layout = _build_page(data)
            html = file_html(
                layout,
                INLINE,
                title=f"{asset} strategy research report",
                template=_PAGE_TEMPLATE,
            )
            # The inline Bokeh bundle contains template strings with
            # "</head>"/"<body>"; the rendered document's head is the last one.
            head = html.rsplit("</head>", 1)[0]
            if (
                'name="viewport"' not in head
                or "body { padding: 0 24px 32px; }" not in head
                or "body > [data-root-id] > .bk-Column" not in head
            ):
                raise ValueError("Page CSS did not reach the document head")
            target = destination / f"{asset.lower()}_research_report.html"
            temporary = target.with_name(target.name + ".tmp")
            temporary.write_text(html, encoding="utf-8", newline="\n")
            os.replace(temporary, target)
            pages[asset] = {
                "path": str(target),
                "bytes": target.stat().st_size,
                "cases": len(data.cases),
                "provisional": data.provisional,
                "notes": len(data.notes),
                "seconds": round(time.perf_counter() - page_started, 3),
            }
    finally:
        connection.close()

    return {
        "db_path": str(db),
        "research_dir": str(research),
        "pages": pages,
        "seconds": round(time.perf_counter() - started, 3),
    }
