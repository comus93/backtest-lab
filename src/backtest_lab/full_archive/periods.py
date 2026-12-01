"""Event-regime and relative-underperformance analysis for FULL archives.

``build_analysis(db_path, research_dir)`` reads curves, holdings, fills and
prices through the shared read-only :class:`direct_read.ArchiveReader` (which
also understands older physical v1 layouts) and writes the v1.3 research
outputs:

* ``research/regime.csv`` -- the versioned ``regime_registry_v1`` chronological
  event registry (E01..E10), one row per case/regime.  BH cases are included.
* ``research/underperformance_periods.csv`` -- ``HWM_RELATIVE`` (method A) and
  ``ROLLING_RETURN`` (method B) episodes for every non-BH case, always
  compared with the same-asset buy-and-hold (BH) case.

v1.3 adds actual min/max exposure and buy/sell counts to both outputs, plus
nullable ex-post fixed-match comparator returns and stable cross-window
``related_period_ids`` to the period output.  ``relative_paths.csv`` is no
longer persisted for new runs; call ``build_analysis(..., write_relative_paths
=True)`` for the legacy v1.2 file or :func:`derive_relative_paths` to obtain the
same rows in memory for host-side publication.

All returns are ratios (``0.10`` = 10%), drawdowns are ``<= 0``, flags are
``0/1``, dates are ISO-8601 strings and missing values are empty CSV cells.
The module is read-only regarding SQLite and never reruns a strategy.
"""

from __future__ import annotations

import bisect
import csv
import hashlib
import math
import os
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from typing import Any, Iterable, Iterator, Mapping, Sequence

import numpy as np

from .direct_read import ArchiveReader

__all__ = [
    "ANALYSIS_VERSION",
    "AnalysisError",
    "EVENT_REGISTRY",
    "METHOD_A",
    "METHOD_B",
    "PERIOD_COLUMNS",
    "PLATEAU_TOL",
    "REGIME_COLUMNS",
    "REGIME_RULE_ID",
    "RELATED_PERIOD_LIMIT",
    "RELATIVE_PATH_COLUMNS",
    "TOP_N",
    "WINDOW_SESSIONS",
    "build_analysis",
    "derive_relative_paths",
    "event_registry",
]

ANALYSIS_VERSION = "1.3.0"
REGIME_RULE_ID = "regime_registry_v1"
METHOD_A = "HWM_RELATIVE"
METHOD_B = "ROLLING_RETURN"
WINDOW_SESSIONS = (21, 63, 126, 252)
TOP_N = 3
# A case can contribute at most TOP_N episodes in each of the other
# WINDOW_SESSIONS, so this cap is also the natural maximum; it keeps the
# joined ID field provably bounded even if the registry grows.
RELATED_PERIOD_LIMIT = 9
# Flat relative-performance plateaus must be compared with a documented
# tolerance, not raw float bit equality: equivalent strategy/BH paths can
# differ by ~1e-16 depending on normalization order.
PLATEAU_TOL = 1e-12

# Versioned registry ``regime_registry_v1``: inclusive chronological windows.
# These are descriptive, overlapping observation windows, not causal
# classifications.
EVENT_REGISTRY: tuple[dict[str, str], ...] = (
    {
        "regime_id": "E01",
        "label": "Global Financial Crisis",
        "requested_start": "2007-01-01",
        "requested_end": "2009-12-31",
        "description": "Global financial crisis observation window",
    },
    {
        "regime_id": "E02",
        "label": "European debt crisis",
        "requested_start": "2010-01-01",
        "requested_end": "2012-12-31",
        "description": "European sovereign-debt observation window",
    },
    {
        "regime_id": "E03",
        "label": "Metals complex",
        "requested_start": "2011-01-01",
        "requested_end": "2015-12-31",
        "description": "Precious/industrial metals observation window",
    },
    {
        "regime_id": "E04",
        "label": "Taper, full calendar year",
        "requested_start": "2013-01-01",
        "requested_end": "2013-12-31",
        "description": "2013 taper observation window",
    },
    {
        "regime_id": "E05",
        "label": "Oil decline",
        "requested_start": "2014-01-01",
        "requested_end": "2016-12-31",
        "description": "2014-2016 oil-price decline observation window",
    },
    {
        "regime_id": "E06",
        "label": "Trade conflict",
        "requested_start": "2018-01-01",
        "requested_end": "2018-12-31",
        "description": "2018 trade-conflict observation window",
    },
    {
        "regime_id": "E07",
        "label": "COVID selloff",
        "requested_start": "2020-02-20",
        "requested_end": "2020-03-23",
        "description": "COVID-19 selloff observation window",
    },
    {
        "regime_id": "E08",
        "label": "COVID rebound",
        "requested_start": "2020-03-24",
        "requested_end": "2020-08-18",
        "description": "COVID-19 rebound observation window",
    },
    {
        "regime_id": "E09",
        "label": "Inflation",
        "requested_start": "2022-01-01",
        "requested_end": "2022-12-31",
        "description": "2022 inflation observation window",
    },
    {
        "regime_id": "E10",
        "label": "AI observation (data end)",
        "requested_start": "2023-01-01",
        "requested_end": "2026-11-20",
        "description": "AI-led expansion observation window",
    },
)

REGIME_COLUMNS = (
    "case_id",
    "regime_id",
    "rule_id",
    "n_observations",
    "start_date",
    "end_date",
    "asset_return",
    "strategy_return",
    "benchmark_return",
    "relative_return",
    "avg_exposure",
    "requested_start",
    "requested_end",
    "is_partial",
    "anchor_date",
    "coverage_status",
    "excess_return",
    "max_drawdown",
    "benchmark_max_drawdown",
    "relative_max_drawdown",
    "start_exposure",
    "end_exposure",
    "fill_count",
    "turnover",
    "cost_total",
    "cost_ratio",
    "min_exposure",
    "max_exposure",
    "buy_count",
    "sell_count",
)

PERIOD_COLUMNS = (
    "case_id",
    "benchmark_case_id",
    "method",
    "rank",
    "window_sessions",
    "period_id",
    "start_date",
    "trough_date",
    "end_date",
    "recovery_date",
    "is_open",
    "relative_return",
    "strategy_return",
    "benchmark_return",
    "asset_return",
    "excess_return",
    "max_drawdown",
    "benchmark_max_drawdown",
    "relative_max_drawdown",
    "mdd_improvement",
    "start_exposure",
    "avg_exposure",
    "end_exposure",
    "n_observations",
    "fill_count",
    "turnover",
    "cost_total",
    "cost_ratio",
    "is_ex_post_match",
    "min_exposure",
    "max_exposure",
    "buy_count",
    "sell_count",
    "episode_duration",
    "peak_to_trough_duration",
    "related_period_ids",
    "matched_comparator_case_id",
    "matched_return",
    "matched_excess",
)

RELATIVE_PATH_COLUMNS = (
    "case_id",
    "benchmark_case_id",
    "timestamp",
    "strategy_drawdown",
    "benchmark_drawdown",
    "relative_performance",
    "relative_drawdown",
)


class AnalysisError(RuntimeError):
    """Raised when the archive cannot be read or analysed."""


def event_registry() -> tuple[dict[str, str], ...]:
    """Return JSON-safe copies of the approved chronological registry."""

    return tuple(dict(item) for item in EVENT_REGISTRY)


@dataclass
class _PriceSeries:
    dates: tuple[str, ...]
    closes: np.ndarray

    def at_or_before(self, stamp: str | None) -> float | None:
        if stamp is None or not self.dates:
            return None
        position = bisect.bisect_right(self.dates, stamp) - 1
        if position < 0:
            return None
        value = float(self.closes[position])
        return value if math.isfinite(value) and value > 0.0 else None


@dataclass
class _FillSeries:
    timestamps: tuple[str, ...]
    notional: np.ndarray
    cost: np.ndarray
    sides: tuple[str | None, ...]


@dataclass
class _CaseSeries:
    case_id: str
    asset_id: str | None
    case_kind: str | None
    start_date: str | None
    end_date: str | None
    case_index: int | None
    dates: tuple[str, ...]
    equity: np.ndarray
    performance_index: np.ndarray
    flows: np.ndarray
    exposure: np.ndarray
    adjusted: np.ndarray
    index_by_date: dict[str, int]


@dataclass
class _AlignedSeries:
    dates: tuple[str, ...]
    s_raw: np.ndarray
    b_raw: np.ndarray
    s_index: np.ndarray
    b_index: np.ndarray
    relative: np.ndarray
    equity: np.ndarray
    exposure: np.ndarray
    index_by_date: dict[str, int]


# ---------------------------------------------------------------------------
# Read-only loading


def _open_readonly(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise AnalysisError(f"database does not exist: {path}")
    uri = "file:" + path.resolve().as_posix().replace("?", "%3f").replace("#", "%23")
    try:
        connection = sqlite3.connect(uri + "?mode=ro", uri=True)
        connection.execute("PRAGMA query_only = ON")
    except sqlite3.Error as exc:  # pragma: no cover - defensive
        raise AnalysisError(f"cannot open database read-only: {exc}") from exc
    return connection


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _optional_float(value: Any) -> float:
    if value is None:
        return float("nan")
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return float("nan")
    return parsed if math.isfinite(parsed) else float("nan")


_ROLE_PRIORITY_SQL = (
    "CASE ca.role WHEN 'trade' THEN 0 WHEN 'reference' THEN 1 "
    "WHEN 'signal' THEN 2 ELSE 3 END"
)


def _load_catalog(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    """Load case metadata from approved v3 tables or legacy ``case_catalog``.

    v3 has no per-case ``asset_id``/``benchmark_case_id``/``case_kind``
    columns.  The primary series is the highest-priority ``case_assets`` role
    (trade, then reference, then signal) joined through ``asset_pk``; the
    declared benchmark relation comes from non-ex-post ``case_benchmarks``
    joined through ``benchmark_case_pk``.  The analysis still selects the
    same-asset BH as its comparison baseline.
    """

    if _table_exists(connection, "cases"):
        return _load_v3_catalog(connection)
    if not _table_exists(connection, "case_catalog"):
        raise AnalysisError("canonical table 'cases' is missing")
    rows = connection.execute(
        "SELECT case_id, asset_id, case_kind, start_date, end_date, "
        "benchmark_case_id, case_index FROM case_catalog "
        "ORDER BY (case_index IS NULL), case_index, case_id"
    ).fetchall()
    catalog: list[dict[str, Any]] = []
    for row in rows:
        catalog.append(
            {
                "case_id": str(row[0]),
                "asset_id": None if row[1] is None else str(row[1]),
                "case_kind": None if row[2] is None else str(row[2]),
                "start_date": None if row[3] is None else str(row[3]),
                "end_date": None if row[4] is None else str(row[4]),
                "benchmark_case_id": None if row[5] is None else str(row[5]),
                "case_index": None if row[6] is None else int(row[6]),
            }
        )
    return catalog


def _load_v3_catalog(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = connection.execute(
        "SELECT case_pk, case_id, label, kind, start_date, end_date, "
        "parameters_json FROM cases ORDER BY case_id"
    ).fetchall()
    primary_asset: dict[int, str] = {}
    if _table_exists(connection, "case_assets"):
        for case_pk, asset_id, _role in connection.execute(
            "SELECT ca.case_pk, a.asset_id, ca.role FROM case_assets AS ca "
            "JOIN assets AS a ON a.asset_pk = ca.asset_pk "
            "ORDER BY ca.case_pk, " + _ROLE_PRIORITY_SQL + ", a.asset_id"
        ):
            primary_asset.setdefault(int(case_pk), str(asset_id))
    benchmark: dict[int, str] = {}
    if _table_exists(connection, "case_benchmarks"):
        for case_pk, benchmark_case_id, benchmark_type in connection.execute(
            "SELECT cb.case_pk, b.case_id, cb.benchmark_type "
            "FROM case_benchmarks AS cb "
            "JOIN cases AS b ON b.case_pk = cb.benchmark_case_pk "
            "WHERE cb.is_ex_post = 0 "
            "ORDER BY cb.case_pk, cb.benchmark_type, b.case_id"
        ):
            case_pk = int(case_pk)
            if case_pk in benchmark:
                continue
            normalized = str(benchmark_type or "").upper().replace(" ", "_")
            if normalized in {"BH", "BUY_HOLD", "BUY_&_HOLD", "BUYHOLD"}:
                benchmark[case_pk] = str(benchmark_case_id)
        for case_pk, benchmark_case_id in connection.execute(
            "SELECT cb.case_pk, b.case_id FROM case_benchmarks AS cb "
            "JOIN cases AS b ON b.case_pk = cb.benchmark_case_pk "
            "WHERE cb.is_ex_post = 0 "
            "ORDER BY cb.case_pk, cb.benchmark_type, b.case_id"
        ):
            benchmark.setdefault(int(case_pk), str(benchmark_case_id))
    catalog: list[dict[str, Any]] = []
    for row in rows:
        case_pk = int(row[0])
        case_id = str(row[1])
        catalog.append(
            {
                "case_id": case_id,
                "asset_id": primary_asset.get(case_pk),
                "case_kind": None if row[3] is None else str(row[3]),
                "start_date": None if row[4] is None else str(row[4]),
                "end_date": None if row[5] is None else str(row[5]),
                "benchmark_case_id": benchmark.get(case_pk),
                "case_index": None,
            }
        )
    return catalog


def _load_cases_with_reader(
    connection: sqlite3.Connection,
    catalog: Sequence[Mapping[str, Any]],
) -> dict[str, _CaseSeries]:
    """Build case series through the shared :class:`ArchiveReader`.

    ``ArchiveReader`` owns the physical-layout knowledge (v1 tables/views and
    the approved v3 zero-view schema).  For v3 the stored ``case_state.nav``
    and ``performance_index`` are authoritative and ``actual_exposure`` is
    read from the same row; for v1 ``equity`` is the NAV series, the stored
    index is used for flow cases and no-flow cases are rebased on the
    pre-start anchor, while exposure is summed from per-asset holdings.
    """

    reader = ArchiveReader(connection)
    layout = reader.layout()
    cases: dict[str, _CaseSeries] = {}
    for meta in catalog:
        case_id = str(meta["case_id"])
        equity_rows = reader.equity(case_id)
        if layout.version == 3:
            exposure = {
                row.timestamp: float(row.actual_exposure)
                for row in reader.state(case_id)
            }
        else:
            exposure = _exposure_by_timestamp(reader.holdings(case_id))
        cases[case_id] = _build_case(
            meta,
            equity_rows,
            exposure,
            authoritative_index=layout.version == 3,
        )
    return cases


def _exposure_by_timestamp(rows: Iterable[Any]) -> dict[str, float]:
    """Sum canonical ``actual_weight`` across assets per valuation timestamp."""

    grouped: dict[str, float] = defaultdict(float)
    for row in rows:
        timestamp = str(row[1])
        weight = _optional_float(row[5])
        if not math.isfinite(weight):
            continue
        grouped[timestamp] += weight
    return dict(grouped)


def _load_fills(connection: sqlite3.Connection) -> dict[str, _FillSeries]:
    if not _table_exists(connection, "fills"):
        return {}
    available = {
        str(row[1])
        for row in connection.execute("PRAGMA table_info(fills)").fetchall()
    }
    optional = [
        name
        for name in ("side", "quantity", "fill_price")
        if name in available
    ]
    grouped: dict[str, list[tuple[str, float, float, str | None]]] = defaultdict(list)
    if "case_pk" in available:
        selected = ", ".join(
            ["c.case_id", "f.timestamp", "f.notional", "f.fee", "f.slippage", "f.cost"]
            + [f"f.{name}" for name in optional]
        )
        cursor = connection.execute(
            "SELECT " + selected + " FROM fills AS f "
            "JOIN cases AS c ON c.case_pk = f.case_pk "
            "ORDER BY c.case_id, f.timestamp, f.fill_id"
        )
        columns = ["case_id", "timestamp", "notional", "fee", "slippage", "cost", *optional]
    else:
        selected = ["case_id", "timestamp", "notional", "fee", "slippage", "cost", *optional]
        cursor = connection.execute(
            "SELECT " + ", ".join(selected) + " FROM fills "
            "ORDER BY case_id, timestamp, fill_id"
        )
        columns = selected
    for row in cursor:
        values = dict(zip(columns, row))
        notional = _optional_float(values.get("notional"))
        fee = _optional_float(values.get("fee"))
        slippage = _optional_float(values.get("slippage"))
        fallback = _optional_float(values.get("cost"))
        if math.isfinite(fee) or math.isfinite(slippage):
            cost = (
                (fee if math.isfinite(fee) else 0.0)
                + (slippage if math.isfinite(slippage) else 0.0)
            )
        else:
            cost = fallback
        if not math.isfinite(notional):
            quantity = _optional_float(values.get("quantity"))
            price = _optional_float(values.get("fill_price"))
            if math.isfinite(quantity) and math.isfinite(price):
                notional = abs(quantity * price)
        side = values.get("side")
        grouped[str(values["case_id"])].append(
            (str(values["timestamp"]), notional, cost, None if side is None else str(side))
        )
    result: dict[str, _FillSeries] = {}
    for case_id, rows in grouped.items():
        result[case_id] = _FillSeries(
            timestamps=tuple(item[0] for item in rows),
            notional=np.asarray([item[1] for item in rows], dtype=float),
            cost=np.asarray([item[2] for item in rows], dtype=float),
            sides=tuple(item[3] for item in rows),
        )
    return result


def _load_prices(connection: sqlite3.Connection) -> dict[str, _PriceSeries]:
    if not _table_exists(connection, "input_prices"):
        return {}
    columns = {
        str(row[1])
        for row in connection.execute("PRAGMA table_info(input_prices)").fetchall()
    }
    if "asset_pk" in columns:
        cursor = connection.execute(
            "SELECT a.asset_id, p.timestamp, p.close FROM input_prices AS p "
            "JOIN assets AS a ON a.asset_pk = p.asset_pk "
            "ORDER BY a.asset_id, p.timestamp"
        )
    else:
        cursor = connection.execute(
            "SELECT asset_id, timestamp, close FROM input_prices "
            "ORDER BY asset_id, timestamp"
        )
    grouped: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for row in cursor:
        close = _optional_float(row[2])
        if math.isfinite(close):
            grouped[str(row[0])].append((str(row[1]), close))
    return {
        asset_id: _PriceSeries(
            dates=tuple(item[0] for item in rows),
            closes=np.asarray([item[1] for item in rows], dtype=float),
        )
        for asset_id, rows in grouped.items()
    }


def _load_initial_nav(connection: sqlite3.Connection) -> float | None:
    if not _table_exists(connection, "run_metadata"):
        return None
    row = connection.execute(
        "SELECT value_json FROM run_metadata WHERE key = 'initial_nav'"
    ).fetchone()
    if row is None:
        return None
    try:
        value = float(row[0])
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value > 0.0 else None


# ---------------------------------------------------------------------------
# Flow-adjusted indices and alignment


def _flow_adjusted_index(
    equity: np.ndarray,
    performance_index: np.ndarray,
    flows: np.ndarray,
) -> np.ndarray:
    """Return the continuous performance index used by every window metric.

    Flow membership is decided once per case.  A case with any non-zero
    external flow uses the stored flow-adjusted index (authoritative
    ``equity_flow_index`` values) unchanged.  A no-flow case is rebased on the
    one-time prestart reference as ``anchor.performance_index * equity /
    anchor.equity``, which keeps old physical archives with an equity series
    but a stale/missing stored index usable without inventing flows.
    """

    size = len(equity)
    if size == 0:
        return np.asarray([], dtype=float)
    has_flow = bool(
        np.isfinite(flows).any()
        and np.any(np.abs(np.where(np.isfinite(flows), flows, 0.0)) > 0.0)
    )
    if has_flow:
        return performance_index.astype(float, copy=True)

    finite_equity = np.isfinite(equity) & (equity > 0.0)
    if not finite_equity.any():
        return performance_index.astype(float, copy=True)
    anchor = int(np.argmax(finite_equity))
    anchor_equity = float(equity[anchor])
    anchor_performance = float(performance_index[anchor])
    base = (
        anchor_performance
        if math.isfinite(anchor_performance) and anchor_performance > 0.0
        else 100.0
    )

    adjusted = np.full(size, np.nan, dtype=float)
    previous: float | None = None
    for index in range(size):
        if finite_equity[index]:
            adjusted[index] = base * float(equity[index]) / anchor_equity
        else:
            stored = float(performance_index[index])
            if math.isfinite(stored) and stored > 0.0:
                adjusted[index] = stored
            elif previous is not None:
                adjusted[index] = previous
        if math.isfinite(adjusted[index]):
            previous = float(adjusted[index])
    return adjusted


def _normalise(values: np.ndarray, base: float = 100.0) -> np.ndarray:
    finite = np.isfinite(values) & (values > 0.0)
    if not finite.any():
        return np.full(len(values), np.nan, dtype=float)
    start = float(values[int(np.argmax(finite))])
    return values / start * base


def _build_case(
    meta: Mapping[str, Any],
    rows: Sequence[Any],
    exposure_by_timestamp: Mapping[str, float],
    *,
    authoritative_index: bool = False,
) -> _CaseSeries:
    dates = tuple(str(row[0]) for row in rows)
    equity = np.asarray([_optional_float(row[1]) for row in rows], dtype=float)
    performance = np.asarray([_optional_float(row[2]) for row in rows], dtype=float)
    flows = np.asarray([_optional_float(row[3]) for row in rows], dtype=float)
    exposure = np.asarray(
        [exposure_by_timestamp.get(stamp, float("nan")) for stamp in dates],
        dtype=float,
    )
    adjusted = (
        performance.astype(float, copy=True)
        if authoritative_index
        else _flow_adjusted_index(equity, performance, flows)
    )
    return _CaseSeries(
        case_id=str(meta["case_id"]),
        asset_id=meta.get("asset_id"),
        case_kind=meta.get("case_kind"),
        start_date=meta.get("start_date"),
        end_date=meta.get("end_date"),
        case_index=meta.get("case_index"),
        dates=dates,
        equity=equity,
        performance_index=performance,
        flows=flows,
        exposure=exposure,
        adjusted=adjusted,
        index_by_date={stamp: index for index, stamp in enumerate(dates)},
    )


def _align(strategy: _CaseSeries, benchmark: _CaseSeries) -> _AlignedSeries:
    dates: list[str] = []
    s_positions: list[int] = []
    b_positions: list[int] = []
    for index, stamp in enumerate(strategy.dates):
        other = benchmark.index_by_date.get(stamp)
        if other is not None:
            dates.append(stamp)
            s_positions.append(index)
            b_positions.append(other)
    s_raw = strategy.adjusted[np.asarray(s_positions, dtype=int)]
    b_raw = benchmark.adjusted[np.asarray(b_positions, dtype=int)]
    s_index = _normalise(s_raw)
    b_index = _normalise(b_raw)
    relative = np.full(len(s_index), np.nan, dtype=float)
    valid = (
        np.isfinite(s_index)
        & np.isfinite(b_index)
        & (s_index > 0.0)
        & (b_index > 0.0)
    )
    relative[valid] = s_index[valid] / b_index[valid]
    return _AlignedSeries(
        dates=tuple(dates),
        s_raw=s_raw,
        b_raw=b_raw,
        s_index=s_index,
        b_index=b_index,
        relative=relative,
        equity=strategy.equity[np.asarray(s_positions, dtype=int)],
        exposure=strategy.exposure[np.asarray(s_positions, dtype=int)],
        index_by_date={stamp: index for index, stamp in enumerate(dates)},
    )


def _adjusted_at(series: _CaseSeries, stamp: str | None) -> float | None:
    if stamp is None:
        return None
    position = bisect.bisect_right(series.dates, stamp) - 1
    if position < 0:
        return None
    value = float(series.adjusted[position])
    return value if math.isfinite(value) and value > 0.0 else None


def _adjusted_path(
    series: _CaseSeries, anchor_date: str, end_date: str, anchor_value: float | None
) -> list[float]:
    values: list[float] = []
    if anchor_value is not None and math.isfinite(anchor_value):
        values.append(float(anchor_value))
    for stamp, value in zip(series.dates, series.adjusted):
        if anchor_date < stamp <= end_date and math.isfinite(value):
            values.append(float(value))
    return values


# ---------------------------------------------------------------------------
# Small numeric helpers


def _return(value: float | None, anchor: float | None) -> float | None:
    if value is None or anchor is None:
        return None
    if not (math.isfinite(value) and math.isfinite(anchor)) or anchor == 0.0:
        return None
    return value / anchor - 1.0


def _growth_relative(
    strategy_value: float | None,
    strategy_anchor: float | None,
    benchmark_value: float | None,
    benchmark_anchor: float | None,
) -> float | None:
    if None in (strategy_value, strategy_anchor, benchmark_value, benchmark_anchor):
        return None
    values = (strategy_value, strategy_anchor, benchmark_value, benchmark_anchor)
    if not all(math.isfinite(value) for value in values):
        return None
    if (
        strategy_anchor == 0.0
        or benchmark_anchor == 0.0
        or benchmark_value == 0.0
    ):
        return None
    strategy_growth = strategy_value / strategy_anchor
    benchmark_growth = benchmark_value / benchmark_anchor
    if benchmark_growth == 0.0:
        return None
    return strategy_growth / benchmark_growth - 1.0


def _mean(values: np.ndarray) -> float | None:
    array = np.asarray(values, dtype=float)
    finite = array[np.isfinite(array)]
    if finite.size == 0:
        return None
    return float(finite.mean())


def _drawdown(values: Iterable[float]) -> float | None:
    array = np.asarray(list(values), dtype=float)
    array = array[np.isfinite(array)]
    if array.size == 0:
        return None
    running = np.maximum.accumulate(array)
    valid = running > 0.0
    if not valid.any():
        return None
    drawdown = np.full(array.shape, np.nan, dtype=float)
    drawdown[valid] = array[valid] / running[valid] - 1.0
    finite = drawdown[np.isfinite(drawdown)]
    if finite.size == 0:
        return None
    return float(finite.min())


def _drawdown_series(values: np.ndarray) -> np.ndarray:
    array = np.asarray(values, dtype=float)
    running = np.maximum.accumulate(
        np.where(np.isfinite(array), array, -math.inf)
    )
    drawdown = np.full(array.shape, np.nan, dtype=float)
    valid = np.isfinite(array) & np.isfinite(running) & (running > 0.0)
    drawdown[valid] = array[valid] / running[valid] - 1.0
    return drawdown


def _ge(a: float, b: float) -> bool:
    """Tolerance-aware ``a >= b`` for flat relative-performance plateaus."""

    if a >= b:
        return True
    return abs(a - b) <= PLATEAU_TOL * max(1.0, abs(a), abs(b))


def _lt(a: float, b: float) -> bool:
    """Tolerance-aware strict ``a < b`` (the complement of :func:`_ge`)."""

    return not _ge(a, b)


def _mean_slice(values: np.ndarray, start: int, end: int) -> float | None:
    if end < start or start < 0:
        return None
    return _mean(values[start : end + 1])


def _exposure_range(
    values: np.ndarray, start: int, end: int
) -> tuple[float | None, float | None]:
    """Return the finite min/max of actual exposure over ``[start, end]``."""

    if end < start or start < 0:
        return None, None
    window = np.asarray(values[start : end + 1], dtype=float)
    finite = window[np.isfinite(window)]
    if finite.size == 0:
        return None, None
    return float(finite.min()), float(finite.max())


def _exact_return(
    series: _CaseSeries | None, start_stamp: str, end_stamp: str
) -> float | None:
    """Return over exactly ``start_stamp -> end_stamp``; no forward fill."""

    if series is None or start_stamp >= end_stamp:
        return None
    start = series.index_by_date.get(start_stamp)
    end = series.index_by_date.get(end_stamp)
    if start is None or end is None:
        return None
    return _return(float(series.adjusted[end]), float(series.adjusted[start]))


def _fixmatch_partner(case_id: str, case_ids: Mapping[str, Any]) -> str | None:
    """Resolve the approved fixed-exposure sibling from the case-id mapping.

    ``X__FIXMATCH_SUFFIX`` pairs with ``X__SUFFIX``; the catalog
    ``benchmark_case_id`` is deliberately ignored because it denotes the
    primary same-asset BH relationship, not the ex-post fixed comparator.
    """

    marker = "__FIXMATCH_"
    if marker in case_id:
        base = case_id.replace(marker, "__", 1)
        return base if base != case_id and base in case_ids else None
    if "__" not in case_id:
        return None
    asset, suffix = case_id.rsplit("__", 1)
    candidate = f"{asset}{marker}{suffix}"
    return candidate if candidate in case_ids else None


def _fill_direction(fills: _FillSeries, index: int) -> str | None:
    side = fills.sides[index]
    if side is not None:
        normalized = side.strip().upper()
        if normalized in {"BUY", "B", "LONG", "COVER"}:
            return "BUY"
        if normalized in {"SELL", "S", "SHORT"}:
            return "SELL"
    value = float(fills.notional[index])
    if math.isfinite(value) and value != 0.0:
        return "BUY" if value > 0.0 else "SELL"
    return None


def _interval_fills(
    fills: _FillSeries | None, anchor_date: str, end_date: str
) -> dict[str, Any]:
    if fills is None or not fills.timestamps:
        return {
            "fill_count": 0,
            "notional": 0.0,
            "cost_total": 0.0,
            "buy_count": 0,
            "sell_count": 0,
        }
    left = bisect.bisect_right(fills.timestamps, anchor_date)
    right = bisect.bisect_right(fills.timestamps, end_date)
    if right <= left:
        return {
            "fill_count": 0,
            "notional": 0.0,
            "cost_total": 0.0,
            "buy_count": 0,
            "sell_count": 0,
        }
    notional = fills.notional[left:right]
    costs = fills.cost[left:right]
    finite_notional = notional[np.isfinite(notional)]
    gross = float(np.abs(finite_notional).sum()) if finite_notional.size else 0.0
    finite_cost = costs[np.isfinite(costs)]
    if finite_cost.size:
        cost_total: float | None = float(finite_cost.sum())
    elif costs.size:
        cost_total = None
    else:  # pragma: no cover - unreachable with right > left
        cost_total = 0.0
    buy_count = sell_count = 0
    for index in range(left, right):
        direction = _fill_direction(fills, index)
        if direction == "BUY":
            buy_count += 1
        elif direction == "SELL":
            sell_count += 1
    return {
        "fill_count": int(right - left),
        "notional": gross,
        "cost_total": cost_total,
        "buy_count": buy_count,
        "sell_count": sell_count,
    }


def _turnover_and_cost(
    gross: float, cost_total: float | None, mean_nav: float | None, fill_count: int
) -> tuple[float | None, float | None]:
    if fill_count == 0:
        return 0.0, 0.0
    if mean_nav is None or not math.isfinite(mean_nav) or mean_nav <= 0.0:
        return None, None
    turnover = gross / mean_nav
    cost_ratio = (
        cost_total / mean_nav
        if cost_total is not None and math.isfinite(cost_total)
        else None
    )
    return turnover, cost_ratio


# ---------------------------------------------------------------------------
# Method A / B candidate scans (detail is computed only for selections)


def _scan_method_a(aligned: _AlignedSeries) -> list[dict[str, Any]]:
    size = len(aligned.dates)
    if size < 2:
        return []
    ratio = aligned.relative
    first = next(
        (index for index in range(size) if math.isfinite(ratio[index])), None
    )
    if first is None or first == size - 1:
        return []

    episodes: list[dict[str, Any]] = []
    high = float(ratio[first])
    last_peak = first
    in_episode = False
    peak_index = first
    peak_value = high
    trough_index = first
    trough_value = high

    for index in range(first + 1, size):
        value = float(ratio[index])
        if not math.isfinite(value):
            continue
        if _ge(value, high):
            if in_episode and _ge(value, peak_value):
                episodes.append(
                    {
                        "peak_index": peak_index,
                        "trough_index": trough_index,
                        "end_index": index,
                        "recovery_index": index,
                        "is_open": 0,
                        "relative_return": trough_value / peak_value - 1.0,
                    }
                )
                in_episode = False
            high = max(high, value)
            # Flat-or-new highs move the peak forward: "tie flat peak last".
            last_peak = index
        else:
            if not in_episode:
                in_episode = True
                peak_index = last_peak
                peak_value = high
                trough_index = index
                trough_value = value
            elif _lt(value, trough_value):  # earliest trough wins on ties
                trough_index = index
                trough_value = value

    if in_episode:
        episodes.append(
            {
                "peak_index": peak_index,
                "trough_index": trough_index,
                "end_index": size - 1,
                "recovery_index": None,
                "is_open": 1,
                "relative_return": trough_value / peak_value - 1.0,
            }
        )

    for episode in episodes:
        episode["duration"] = int(episode["end_index"]) - int(episode["peak_index"])
    episodes.sort(
        key=lambda item: (
            item["relative_return"],
            aligned.dates[item["trough_index"]],
            -item["duration"],
            aligned.dates[item["peak_index"]],
        )
    )
    selected = episodes[:TOP_N]
    for rank, episode in enumerate(selected, start=1):
        episode["rank"] = rank
        episode["window_sessions"] = None
    return selected


def _greedy_select_windows(
    candidates: Sequence[Mapping[str, Any]], limit: int = TOP_N
) -> list[dict[str, Any]]:
    """Greedily keep the worst non-overlapping ``(start, end]`` candidates."""

    selected: list[dict[str, Any]] = []
    for candidate in candidates:
        if len(selected) >= limit:
            break
        start = int(candidate["start_index"])
        end = int(candidate["end_index"])
        overlaps = any(
            start < int(chosen["end_index"]) and int(chosen["start_index"]) < end
            for chosen in selected
        )
        if not overlaps:
            selected.append(dict(candidate))
    for rank, candidate in enumerate(selected, start=1):
        candidate["rank"] = rank
    return selected


def _scan_method_b(aligned: _AlignedSeries, window: int) -> list[dict[str, Any]]:
    size = len(aligned.dates)
    if size <= window:
        return []
    ratio = aligned.relative
    s_raw = aligned.s_raw
    b_raw = aligned.b_raw

    # Vectorised interval returns for every anchor: (start, end] with exactly
    # ``window`` observations after the anchor.
    s_start = s_raw[: size - window]
    s_end = s_raw[window:]
    b_start = b_raw[: size - window]
    b_end = b_raw[window:]
    valid = (
        np.isfinite(s_start)
        & np.isfinite(s_end)
        & np.isfinite(b_start)
        & np.isfinite(b_end)
        & (s_start > 0.0)
        & (s_end > 0.0)
        & (b_start > 0.0)
        & (b_end > 0.0)
    )
    strategy_returns = np.full(s_start.shape, np.nan, dtype=float)
    benchmark_returns = np.full(b_start.shape, np.nan, dtype=float)
    strategy_returns[valid] = s_end[valid] / s_start[valid] - 1.0
    benchmark_returns[valid] = b_end[valid] / b_start[valid] - 1.0
    relative_returns = np.full(s_start.shape, np.nan, dtype=float)
    growth_valid = valid & (benchmark_returns > -1.0)
    relative_returns[growth_valid] = (
        (1.0 + strategy_returns[growth_valid])
        / (1.0 + benchmark_returns[growth_valid])
        - 1.0
    )
    wanted = growth_valid & (relative_returns < 0.0)
    if not wanted.any():
        return []

    windows = np.lib.stride_tricks.sliding_window_view(ratio, window + 1)
    finite = np.isfinite(windows)
    trough_offsets = np.argmin(
        np.where(finite, windows, np.inf), axis=1
    ).astype(int)

    candidates: list[dict[str, Any]] = []
    for start in np.nonzero(wanted)[0]:
        start_index = int(start)
        end_index = start_index + window
        candidates.append(
            {
                "start_index": start_index,
                "end_index": end_index,
                "trough_index": start_index + int(trough_offsets[start_index]),
                "relative_return": float(relative_returns[start_index]),
                "end_date": aligned.dates[end_index],
                "start_date": aligned.dates[start_index],
                "window_sessions": window,
            }
        )
    # Depth first; equal depths resolve by chronology (end, then start).
    candidates.sort(
        key=lambda item: (
            item["relative_return"],
            item["end_date"],
            item["start_date"],
        )
    )
    return _greedy_select_windows(candidates)


# ---------------------------------------------------------------------------
# Detail builders


def _period_metrics(
    aligned: _AlignedSeries,
    *,
    start_index: int,
    anchor_index: int,
    return_index: int,
    mdd_end_index: int,
    activity_end_index: int,
    fills: _FillSeries | None,
    price: _PriceSeries | None,
) -> dict[str, Any]:
    dates = aligned.dates
    s_anchor = float(aligned.s_raw[anchor_index])
    b_anchor = float(aligned.b_raw[anchor_index])
    s_return_value = float(aligned.s_raw[return_index])
    b_return_value = float(aligned.b_raw[return_index])
    strategy_return = _return(s_return_value, s_anchor)
    benchmark_return = _return(b_return_value, b_anchor)
    relative_return = _growth_relative(
        s_return_value, s_anchor, b_return_value, b_anchor
    )
    excess_return = (
        strategy_return - benchmark_return
        if strategy_return is not None and benchmark_return is not None
        else None
    )
    asset_return = _return(
        price.at_or_before(dates[return_index]) if price else None,
        price.at_or_before(dates[anchor_index]) if price else None,
    )

    max_drawdown = _drawdown(aligned.s_raw[anchor_index : mdd_end_index + 1])
    benchmark_max_drawdown = _drawdown(
        aligned.b_raw[anchor_index : mdd_end_index + 1]
    )
    relative_max_drawdown = _drawdown(
        aligned.relative[anchor_index : mdd_end_index + 1]
    )
    mdd_improvement = (
        max_drawdown - benchmark_max_drawdown
        if max_drawdown is not None and benchmark_max_drawdown is not None
        else None
    )

    avg_exposure = _mean_slice(
        aligned.exposure, start_index, activity_end_index
    )
    min_exposure, max_exposure = _exposure_range(
        aligned.exposure, start_index, activity_end_index
    )
    start_exposure = (
        float(aligned.exposure[start_index])
        if math.isfinite(aligned.exposure[start_index])
        else None
    )
    end_exposure = (
        float(aligned.exposure[activity_end_index])
        if math.isfinite(aligned.exposure[activity_end_index])
        else None
    )

    fills_info = _interval_fills(
        fills, dates[start_index], dates[activity_end_index]
    )
    mean_nav = _mean_slice(aligned.equity, start_index + 1, activity_end_index)
    turnover, cost_ratio = _turnover_and_cost(
        fills_info["notional"],
        fills_info["cost_total"],
        mean_nav,
        fills_info["fill_count"],
    )

    return {
        "asset_return": asset_return,
        "strategy_return": strategy_return,
        "benchmark_return": benchmark_return,
        "relative_return": relative_return,
        "excess_return": excess_return,
        "max_drawdown": max_drawdown,
        "benchmark_max_drawdown": benchmark_max_drawdown,
        "relative_max_drawdown": relative_max_drawdown,
        "mdd_improvement": mdd_improvement,
        "start_exposure": start_exposure,
        "avg_exposure": avg_exposure,
        "end_exposure": end_exposure,
        "min_exposure": min_exposure,
        "max_exposure": max_exposure,
        "n_observations": int(activity_end_index - start_index + 1),
        "fill_count": fills_info["fill_count"],
        "buy_count": fills_info["buy_count"],
        "sell_count": fills_info["sell_count"],
        "turnover": turnover,
        "cost_total": fills_info["cost_total"],
        "cost_ratio": cost_ratio,
    }


def _period_row_a(
    case: _CaseSeries,
    benchmark: _CaseSeries,
    aligned: _AlignedSeries,
    episode: Mapping[str, Any],
    fills: _FillSeries | None,
    price: _PriceSeries | None,
    matched: _CaseSeries | None,
    matched_case_id: str | None,
) -> dict[str, Any]:
    peak = int(episode["peak_index"])
    trough = int(episode["trough_index"])
    activity_end = int(episode["end_index"])
    start_date = aligned.dates[peak]
    trough_date = aligned.dates[trough]
    is_open = int(episode["is_open"])
    end_date = "" if is_open else aligned.dates[activity_end]
    recovery_date = "" if is_open else aligned.dates[activity_end]
    metrics = _period_metrics(
        aligned,
        start_index=peak,
        anchor_index=peak,
        return_index=trough,
        mdd_end_index=trough,
        activity_end_index=activity_end,
        fills=fills,
        price=price,
    )
    matched_return = _exact_return(matched, start_date, trough_date)
    strategy_return = metrics["strategy_return"]
    matched_excess = (
        strategy_return - matched_return
        if strategy_return is not None and matched_return is not None
        else None
    )
    return {
        "case_id": case.case_id,
        "benchmark_case_id": benchmark.case_id,
        "method": METHOD_A,
        "rank": int(episode["rank"]),
        "window_sessions": "",
        "period_id": f"{case.case_id}::{METHOD_A}::{int(episode['rank'])}",
        "start_date": start_date,
        "trough_date": trough_date,
        "end_date": end_date,
        "recovery_date": recovery_date,
        "is_open": is_open,
        "relative_return": float(episode["relative_return"]),
        **metrics,
        "is_ex_post_match": int(matched_case_id is not None),
        "episode_duration": activity_end - peak + 1,
        "peak_to_trough_duration": trough - peak + 1,
        "related_period_ids": "",
        "matched_comparator_case_id": matched_case_id or "",
        "matched_return": matched_return,
        "matched_excess": matched_excess,
    }


def _period_row_b(
    case: _CaseSeries,
    benchmark: _CaseSeries,
    aligned: _AlignedSeries,
    candidate: Mapping[str, Any],
    fills: _FillSeries | None,
    price: _PriceSeries | None,
    matched: _CaseSeries | None,
    matched_case_id: str | None,
) -> dict[str, Any]:
    start = int(candidate["start_index"])
    end = int(candidate["end_index"])
    trough = int(candidate["trough_index"])
    start_date = aligned.dates[start]
    end_date = aligned.dates[end]
    metrics = _period_metrics(
        aligned,
        start_index=start,
        anchor_index=start,
        return_index=end,
        mdd_end_index=end,
        activity_end_index=end,
        fills=fills,
        price=price,
    )
    matched_return = _exact_return(matched, start_date, end_date)
    strategy_return = metrics["strategy_return"]
    matched_excess = (
        strategy_return - matched_return
        if strategy_return is not None and matched_return is not None
        else None
    )
    window = int(candidate["window_sessions"])
    rank = int(candidate["rank"])
    return {
        "case_id": case.case_id,
        "benchmark_case_id": benchmark.case_id,
        "method": METHOD_B,
        "rank": rank,
        "window_sessions": window,
        "period_id": f"{case.case_id}::{METHOD_B}::{window}::{rank}",
        "start_date": start_date,
        "trough_date": aligned.dates[trough],
        "end_date": end_date,
        "recovery_date": "",
        "is_open": 0,
        "relative_return": float(candidate["relative_return"]),
        **metrics,
        "is_ex_post_match": int(matched_case_id is not None),
        "episode_duration": "",
        "peak_to_trough_duration": "",
        "related_period_ids": "",
        "matched_comparator_case_id": matched_case_id or "",
        "matched_return": matched_return,
        "matched_excess": matched_excess,
    }


def _assign_related_period_ids(
    entries: Sequence[tuple[dict[str, Any], int, int, int]],
) -> None:
    """Attach stable cross-window B relations using strict ``(start, end]``.

    Two half-open intervals share an observation exactly when
    ``start_a < end_b and start_b < end_a``.  Same-window candidates are
    already non-overlapping by selection, so only other windows can qualify.
    """

    for row, _start, _end, _window in entries:
        row["related_period_ids"] = ""
    for index, (row, start, end, window) in enumerate(entries):
        related: list[tuple[int, int, str]] = []
        for other_index, (other, other_start, other_end, other_window) in enumerate(
            entries
        ):
            if other_index == index or other_window == window:
                continue
            if start < other_end and other_start < end:
                related.append(
                    (other_window, int(other["rank"]), str(other["period_id"]))
                )
        related.sort()
        row["related_period_ids"] = ";".join(
            period_id for _window, _rank, period_id in related[:RELATED_PERIOD_LIMIT]
        )


def _coverage_status(
    clipped_start: bool, clipped_end: bool, first_observation_anchor: bool
) -> str:
    if first_observation_anchor:
        return "first_observation_anchor"
    if clipped_start and clipped_end:
        return "clipped_both"
    if clipped_start:
        return "clipped_start"
    if clipped_end:
        return "clipped_end"
    return "full"


def _regime_row(
    case: _CaseSeries,
    benchmark: _CaseSeries | None,
    spec: Mapping[str, str],
    fills: _FillSeries | None,
    price: _PriceSeries | None,
    aligned: _AlignedSeries | None,
    initial_nav: float | None,
) -> dict[str, Any] | None:
    if not case.dates:
        return None

    coverage_start = case.start_date or next(
        (stamp for stamp in case.dates if stamp > case.dates[0]), case.dates[0]
    )
    coverage_end = case.end_date or case.dates[-1]
    requested_start = spec["requested_start"]
    requested_end = spec["requested_end"]
    clip_start = max(requested_start, coverage_start)
    clip_end = min(requested_end, coverage_end)
    clipped_start = requested_start < coverage_start
    clipped_end = requested_end > coverage_end
    is_partial = int(clipped_start or clipped_end)
    if clip_start > clip_end:
        return None

    start_index = bisect.bisect_left(case.dates, clip_start)
    if start_index >= len(case.dates) or case.dates[start_index] > clip_end:
        return None
    end_index = bisect.bisect_right(case.dates, clip_end) - 1
    if end_index < start_index:
        return None
    start_date = case.dates[start_index]
    end_date = case.dates[end_index]

    anchor_index: int | None = start_index - 1
    while anchor_index is not None and anchor_index >= 0:
        if math.isfinite(case.adjusted[anchor_index]):
            break
        anchor_index -= 1
    if anchor_index is not None and anchor_index < 0:
        anchor_index = None
    first_observation_anchor = anchor_index is None
    anchor_date = case.dates[anchor_index] if anchor_index is not None else start_date

    strategy_anchor = (
        float(case.adjusted[anchor_index])
        if anchor_index is not None
        else float(case.adjusted[start_index])
    )
    strategy_value = float(case.adjusted[end_index])
    benchmark_anchor = (
        _adjusted_at(benchmark, anchor_date) if benchmark is not None else None
    )
    if benchmark_anchor is None and benchmark is not None:
        benchmark_anchor = (
            initial_nav
            if initial_nav is not None
            else (
                float(benchmark.adjusted[start_index])
                if start_index < len(benchmark.adjusted)
                else None
            )
        )
    benchmark_value = (
        _adjusted_at(benchmark, end_date) if benchmark is not None else None
    )

    strategy_return = _return(strategy_value, strategy_anchor)
    benchmark_return = _return(benchmark_value, benchmark_anchor)
    relative_return = _growth_relative(
        strategy_value, strategy_anchor, benchmark_value, benchmark_anchor
    )
    excess_return = (
        strategy_return - benchmark_return
        if strategy_return is not None and benchmark_return is not None
        else None
    )
    asset_return = _return(
        price.at_or_before(end_date) if price else None,
        price.at_or_before(anchor_date) if price else None,
    )
    avg_exposure = _mean_slice(case.exposure, start_index, end_index)
    min_exposure, max_exposure = _exposure_range(
        case.exposure, start_index, end_index
    )
    start_exposure = (
        float(case.exposure[start_index])
        if math.isfinite(case.exposure[start_index])
        else None
    )
    end_exposure = (
        float(case.exposure[end_index])
        if math.isfinite(case.exposure[end_index])
        else None
    )

    max_drawdown = _drawdown(
        [strategy_anchor]
        + [
            float(value)
            for value in case.adjusted[start_index : end_index + 1]
            if math.isfinite(value)
        ]
    )
    benchmark_max_drawdown = None
    relative_max_drawdown = None
    if benchmark is not None:
        benchmark_path = _adjusted_path(
            benchmark, anchor_date, end_date, benchmark_anchor
        )
        benchmark_max_drawdown = _drawdown(benchmark_path)
        if aligned is not None:
            relative_values: list[float] = []
            if (
                math.isfinite(strategy_anchor)
                and benchmark_anchor is not None
                and math.isfinite(benchmark_anchor)
                and benchmark_anchor != 0.0
            ):
                relative_values.append(strategy_anchor / benchmark_anchor)
            for stamp, s_value, b_value in zip(
                aligned.dates, aligned.s_raw, aligned.b_raw
            ):
                if (
                    anchor_date < stamp <= end_date
                    and math.isfinite(s_value)
                    and math.isfinite(b_value)
                    and b_value != 0.0
                ):
                    relative_values.append(float(s_value / b_value))
            relative_max_drawdown = _drawdown(relative_values)

    fills_info = _interval_fills(fills, anchor_date, end_date)
    mean_nav = _mean_slice(case.equity, start_index, end_index)
    turnover, cost_ratio = _turnover_and_cost(
        fills_info["notional"],
        fills_info["cost_total"],
        mean_nav,
        fills_info["fill_count"],
    )

    return {
        "case_id": case.case_id,
        "regime_id": spec["regime_id"],
        "rule_id": REGIME_RULE_ID,
        "n_observations": int(end_index - start_index + 1),
        "start_date": start_date,
        "end_date": end_date,
        "asset_return": asset_return,
        "strategy_return": strategy_return,
        "benchmark_return": benchmark_return,
        "relative_return": relative_return,
        "avg_exposure": avg_exposure,
        "requested_start": requested_start,
        "requested_end": requested_end,
        "is_partial": is_partial,
        "anchor_date": anchor_date,
        "coverage_status": _coverage_status(
            clipped_start, clipped_end, first_observation_anchor
        ),
        "excess_return": excess_return,
        "max_drawdown": max_drawdown,
        "benchmark_max_drawdown": benchmark_max_drawdown,
        "relative_max_drawdown": relative_max_drawdown,
        "start_exposure": start_exposure,
        "end_exposure": end_exposure,
        "fill_count": fills_info["fill_count"],
        "turnover": turnover,
        "cost_total": fills_info["cost_total"],
        "cost_ratio": cost_ratio,
        "min_exposure": min_exposure,
        "max_exposure": max_exposure,
        "buy_count": fills_info["buy_count"],
        "sell_count": fills_info["sell_count"],
    }


# ---------------------------------------------------------------------------
# CSV writing


def _format_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (bool, np.bool_)):
        return "1" if bool(value) else "0"
    if isinstance(value, (int, np.integer)):
        return str(int(value))
    if isinstance(value, (float, np.floating)):
        number = float(value)
        if not math.isfinite(number):
            return ""
        return format(number, ".12g")
    return str(value)


def _stage_csv(
    path: Path, columns: Sequence[str], rows: Iterable[Mapping[str, Any]]
) -> tuple[Path, int]:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    count = 0
    try:
        with temporary.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, lineterminator="\n")
            writer.writerow(columns)
            for row in rows:
                writer.writerow([_format_value(row.get(column)) for column in columns])
                count += 1
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return temporary, count


def _promote_staged(staged: Sequence[tuple[Path, Path]]) -> None:
    try:
        for temporary, final in staged:
            os.replace(temporary, final)
    finally:
        for temporary, _final in staged:
            temporary.unlink(missing_ok=True)


def _artifact_metadata(
    path: Path, columns: Sequence[str], rows: int
) -> dict[str, Any]:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return {
        "path": path.name,
        "columns": list(columns),
        "rows": rows,
        "bytes": path.stat().st_size,
        "sha256": digest.hexdigest(),
        "status": "completed",
    }


# ---------------------------------------------------------------------------
# Public API


def _load_ordered_cases(
    database: Path,
) -> tuple[
    list[_CaseSeries],
    dict[str, _FillSeries],
    dict[str, _PriceSeries],
    float | None,
]:
    connection = _open_readonly(database)
    try:
        catalog = _load_catalog(connection)
        cases = _load_cases_with_reader(connection, catalog)
        fill_map = _load_fills(connection)
        price_map = _load_prices(connection)
        initial_nav = _load_initial_nav(connection)
    finally:
        connection.close()
    ordered = sorted(
        cases.values(),
        key=lambda case: (
            case.case_index if case.case_index is not None else 1 << 30,
            case.case_id,
        ),
    )
    return ordered, fill_map, price_map, initial_nav


_BH_KINDS = frozenset({"BH", "BUY_HOLD", "BUY&HOLD", "BUY & HOLD", "BUYHOLD"})


def _is_bh(case: _CaseSeries) -> bool:
    kind = (case.case_kind or "").strip().upper()
    return kind in _BH_KINDS or case.case_id.endswith("__BH")


def _bh_by_asset(ordered_cases: Sequence[_CaseSeries]) -> dict[str, _CaseSeries]:
    result: dict[str, _CaseSeries] = {}
    for case in ordered_cases:
        if _is_bh(case) and case.asset_id is not None:
            result.setdefault(case.asset_id, case)
    return result


def _benchmark_for(
    case: _CaseSeries, bh_by_asset: Mapping[str, _CaseSeries]
) -> _CaseSeries | None:
    if _is_bh(case):
        return case
    return bh_by_asset.get(case.asset_id) if case.asset_id else None


def _build_alignments(
    ordered_cases: Sequence[_CaseSeries],
    bh_by_asset: Mapping[str, _CaseSeries],
) -> tuple[dict[str, _AlignedSeries | None], list[str]]:
    alignments: dict[str, _AlignedSeries | None] = {}
    missing_benchmark: list[str] = []
    for case in ordered_cases:
        benchmark = _benchmark_for(case, bh_by_asset)
        if benchmark is None or not case.dates or not benchmark.dates:
            alignments[case.case_id] = None
            if not _is_bh(case):
                missing_benchmark.append(case.case_id)
            continue
        alignments[case.case_id] = _align(case, benchmark)
    return alignments, missing_benchmark


def _relative_rows(
    ordered_cases: Sequence[_CaseSeries],
    bh_by_asset: Mapping[str, _CaseSeries],
    alignments: Mapping[str, _AlignedSeries | None],
) -> Iterator[dict[str, Any]]:
    for case in sorted(ordered_cases, key=lambda item: item.case_id):
        benchmark = _benchmark_for(case, bh_by_asset)
        aligned = alignments.get(case.case_id)
        if benchmark is None or aligned is None:
            continue
        s_drawdown = _drawdown_series(aligned.s_index)
        b_drawdown = _drawdown_series(aligned.b_index)
        r_drawdown = _drawdown_series(aligned.relative)
        for index, stamp in enumerate(aligned.dates):
            relative = float(aligned.relative[index])
            yield {
                "case_id": case.case_id,
                "benchmark_case_id": benchmark.case_id,
                "timestamp": stamp,
                "strategy_drawdown": float(s_drawdown[index]),
                "benchmark_drawdown": float(b_drawdown[index]),
                "relative_performance": (
                    relative if math.isfinite(relative) else None
                ),
                "relative_drawdown": float(r_drawdown[index]),
            }


def derive_relative_paths(db_path: str | os.PathLike[str]) -> list[dict[str, Any]]:
    """Return the ``relative_paths.csv`` rows in memory without writing files.

    Host-side publication uses this to derive the shared drawdown/relative
    curves from the same :class:`ArchiveReader` and alignment rules as the
    research outputs.  Row content is data, not raw archive dumps.
    """

    ordered_cases, _fills, _prices, _nav = _load_ordered_cases(Path(db_path))
    bh_by_asset = _bh_by_asset(ordered_cases)
    alignments, _missing = _build_alignments(ordered_cases, bh_by_asset)
    return list(_relative_rows(ordered_cases, bh_by_asset, alignments))


def build_analysis(
    db_path: str | os.PathLike[str],
    research_dir: str | os.PathLike[str],
    *,
    write_relative_paths: bool = False,
) -> dict[str, Any]:
    """Build the shared regime and underperformance outputs.

    Parameters
    ----------
    db_path:
        Read-only path to a FULL SQLite archive (approved Run schema v3 or
        legacy physical v1); the shared ``ArchiveReader`` selects the physical
        layout.
    research_dir:
        Directory receiving ``regime.csv`` and
        ``underperformance_periods.csv``.  ``relative_paths.csv`` is written
        only when ``write_relative_paths`` is true (legacy v1.2 behaviour).
    write_relative_paths:
        Persist the supplementary full-period path CSV.  New runs leave it
        out; host publication calls :func:`derive_relative_paths` instead.

    Returns
    -------
    dict
        Bounded artifact metadata (paths, columns, row counts, bytes,
        SHA-256, coverage and phase timings).  Row content is never returned.
    """

    overall_start = perf_counter()
    database = Path(db_path)
    output_dir = Path(research_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    ordered_cases, fill_map, price_map, initial_nav = _load_ordered_cases(database)
    bh_by_asset = _bh_by_asset(ordered_cases)

    load_seconds = perf_counter() - overall_start

    alignments, missing_benchmark = _build_alignments(ordered_cases, bh_by_asset)
    method_a: dict[str, list[dict[str, Any]]] = {}
    method_b: dict[str, dict[int, list[dict[str, Any]]]] = {}
    for case in ordered_cases:
        benchmark = _benchmark_for(case, bh_by_asset)
        aligned = alignments.get(case.case_id)
        if benchmark is None or aligned is None:
            continue
        if _is_bh(case) or case.case_id == benchmark.case_id:
            continue
        method_a[case.case_id] = _scan_method_a(aligned)
        method_b[case.case_id] = {
            window: _scan_method_b(aligned, window) for window in WINDOW_SESSIONS
        }

    scan_seconds = perf_counter() - overall_start - load_seconds

    detail_start = perf_counter()
    regime_rows: list[dict[str, Any]] = []
    skipped_regimes: list[tuple[str, str]] = []
    partial_regimes = 0
    for case in ordered_cases:
        benchmark = _benchmark_for(case, bh_by_asset)
        price = price_map.get(case.asset_id) if case.asset_id else None
        fill_series = fill_map.get(case.case_id)
        for spec in EVENT_REGISTRY:
            row = _regime_row(
                case,
                benchmark,
                spec,
                fill_series,
                price,
                alignments.get(case.case_id),
                initial_nav,
            )
            if row is None:
                skipped_regimes.append((case.case_id, spec["regime_id"]))
                continue
            if row["is_partial"]:
                partial_regimes += 1
            regime_rows.append(row)
    regime_rows.sort(key=lambda row: (row["case_id"], row["regime_id"]))

    period_rows: list[dict[str, Any]] = []
    cases_without_periods: list[str] = []
    case_index = {case.case_id: case for case in ordered_cases}
    for case in ordered_cases:
        if case.case_id not in method_a:
            continue
        benchmark = _benchmark_for(case, bh_by_asset)
        if benchmark is None:
            continue
        aligned = alignments.get(case.case_id)
        if aligned is None:
            continue
        price = price_map.get(case.asset_id) if case.asset_id else None
        fill_series = fill_map.get(case.case_id)
        matched_id = _fixmatch_partner(case.case_id, case_index)
        matched_series = (
            case_index.get(matched_id) if matched_id is not None else None
        )
        if matched_series is case:
            matched_id, matched_series = None, None
        before = len(period_rows)
        for episode in method_a[case.case_id]:
            period_rows.append(
                _period_row_a(
                    case,
                    benchmark,
                    aligned,
                    episode,
                    fill_series,
                    price,
                    matched_series,
                    matched_id,
                )
            )
        b_entries: list[tuple[dict[str, Any], int, int, int]] = []
        for window in WINDOW_SESSIONS:
            for candidate in method_b.get(case.case_id, {}).get(window, []):
                row = _period_row_b(
                    case,
                    benchmark,
                    aligned,
                    candidate,
                    fill_series,
                    price,
                    matched_series,
                    matched_id,
                )
                b_entries.append(
                    (
                        row,
                        int(candidate["start_index"]),
                        int(candidate["end_index"]),
                        window,
                    )
                )
        _assign_related_period_ids(b_entries)
        period_rows.extend(row for row, _start, _end, _window in b_entries)
        if len(period_rows) == before:
            cases_without_periods.append(case.case_id)
    period_rows.sort(
        key=lambda row: (
            row["case_id"],
            row["method"],
            row["window_sessions"] if row["window_sessions"] != "" else 0,
            row["rank"],
            row["period_id"],
        )
    )

    detail_seconds = perf_counter() - detail_start

    write_start = perf_counter()
    regime_path = output_dir / "regime.csv"
    period_path = output_dir / "underperformance_periods.csv"
    relative_path = output_dir / "relative_paths.csv"
    staged: list[tuple[Path, Path]] = []
    regime_count = period_count = relative_count = 0
    try:
        regime_temp, regime_count = _stage_csv(
            regime_path, REGIME_COLUMNS, regime_rows
        )
        staged.append((regime_temp, regime_path))
        period_temp, period_count = _stage_csv(
            period_path, PERIOD_COLUMNS, period_rows
        )
        staged.append((period_temp, period_path))
        if write_relative_paths:
            relative_temp, relative_count = _stage_csv(
                relative_path,
                RELATIVE_PATH_COLUMNS,
                _relative_rows(ordered_cases, bh_by_asset, alignments),
            )
            staged.append((relative_temp, relative_path))
        _promote_staged(staged)
    finally:
        for temporary, _final in staged:
            temporary.unlink(missing_ok=True)
    regime_artifact = _artifact_metadata(regime_path, REGIME_COLUMNS, regime_count)
    period_artifact = _artifact_metadata(period_path, PERIOD_COLUMNS, period_count)
    relative_artifact = (
        _artifact_metadata(relative_path, RELATIVE_PATH_COLUMNS, relative_count)
        if write_relative_paths
        else None
    )
    write_seconds = perf_counter() - write_start
    full_export_seconds = perf_counter() - overall_start

    curve_rows = sum(len(case.dates) for case in ordered_cases)
    comparison_cases = sum(
        1
        for case in ordered_cases
        if not _is_bh(case) and case.case_id in method_a
    )
    status = "completed" if not missing_benchmark else "partial"

    regime_artifact.update(
        {
            "status": status,
            "reason": "" if not missing_benchmark else "missing same-asset BH",
            "coverage": {
                "cases": len(ordered_cases),
                "regimes": len(EVENT_REGISTRY),
                "partial_rows": partial_regimes,
                "skipped_windows": len(skipped_regimes),
                "skipped_sample": skipped_regimes[:20],
            },
        }
    )
    period_artifact.update(
        {
            "status": status,
            "reason": "" if not missing_benchmark else "missing same-asset BH",
            "coverage": {
                "comparison_cases": comparison_cases,
                "methods": [METHOD_A, METHOD_B],
                "windows": list(WINDOW_SESSIONS),
                "cases_without_periods": len(cases_without_periods),
                "cases_without_periods_sample": cases_without_periods[:20],
            },
        }
    )
    if relative_artifact is not None:
        relative_artifact.update(
            {
                "status": status,
                "reason": "" if not missing_benchmark else "missing same-asset BH",
                "coverage": {
                    "cases": len(ordered_cases) - len(missing_benchmark),
                    "frequency": "daily common valuation dates, one row per case/date",
                },
            }
        )

    limitations = [
        "regime_registry_v1 E01..E10 are descriptive, overlapping observation windows, not causal classifications.",
        "Curves come from the shared read-only ArchiveReader: v3 case_state.performance_index is authoritative; legacy v1 flow cases use the stored index and no-flow cases use anchor.performance_index * equity / anchor.equity.",
        "HWM_RELATIVE and ROLLING_RETURN are descriptive ex-post diagnostics, never trading signals.",
        "The primary benchmark is always the same-asset BH; is_ex_post_match and matched_comparator_case_id describe the approved FIXMATCH case-id sibling only, never a tradable claim.",
        "A returns/MDD are peak-to-trough while exposure, fills and counts cover peak through recovery (open episodes to the last observation).",
        "related_period_ids lists only other-window B periods with strictly overlapping (start_date, end_date] intervals; same-window periods remain non-overlapping.",
        "CONTRA and matched cases are retained in research outputs; publication filters are downstream and are not applied here.",
        "Window returns are cumulative ratios, never CAGR or annualised.",
    ]
    if missing_benchmark:
        limitations.append(
            "No same-asset BH series for: " + ", ".join(sorted(missing_benchmark))
        )
    if skipped_regimes:
        limitations.append(
            f"{len(skipped_regimes)} case/regime windows had no overlapping observations and were recorded in coverage only."
        )
    if cases_without_periods:
        limitations.append(
            f"{len(cases_without_periods)} comparison cases produced no A/B episode and were recorded in coverage."
        )

    return {
        "exporter_version": ANALYSIS_VERSION,
        "rule_ids": {
            "regime": REGIME_RULE_ID,
            "method_a": METHOD_A,
            "method_b": METHOD_B,
            "rolling_windows": list(WINDOW_SESSIONS),
            "related_period_limit": RELATED_PERIOD_LIMIT,
            "matched_comparator": "FIXMATCH case-id sibling",
            "relative_paths_persisted": bool(write_relative_paths),
        },
        "status": status,
        "db_path": str(database),
        "research_dir": str(output_dir),
        "registry": {
            "rule_id": REGIME_RULE_ID,
            "count": len(EVENT_REGISTRY),
            "regimes": [dict(item) for item in EVENT_REGISTRY],
        },
        "artifacts": {
            "regime.csv": regime_artifact,
            "underperformance_periods.csv": period_artifact,
            **(
                {"relative_paths.csv": relative_artifact}
                if relative_artifact is not None
                else {}
            ),
        },
        "timing": {
            "workload": {
                "definition": (
                    "all migrated case curves, regime_registry_v1 E01-E10 for "
                    "every case (BH included), and HWM_RELATIVE plus "
                    "ROLLING_RETURN 21/63/126/252 scans for every non-BH case "
                    "with a same-asset BH"
                ),
                "case_curves": len(ordered_cases),
                "curve_rows": curve_rows,
                "regime_windows": len(ordered_cases) * len(EVENT_REGISTRY),
                "comparison_cases": comparison_cases,
                "method_window_scans": comparison_cases
                * (1 + len(WINDOW_SESSIONS)),
            },
            "phases": {
                "curve_load_seconds": load_seconds,
                "scan_seconds": scan_seconds,
                "detail_seconds": detail_seconds,
                "write_seconds": write_seconds,
                "full_export_seconds": full_export_seconds,
            },
            "baseline": {
                "label": "prior N=100 case-window reference",
                "workload": "100 case windows",
                "curve_load_seconds": 0.480,
                "scan_seconds": 0.254,
                "detail_seconds": 0.267,
                "comparable": False,
                "reason": (
                    f"this run uses {len(ordered_cases)} case curves and "
                    f"{comparison_cases} non-BH comparison cases, not the "
                    "prior 100 case-window workload; phases are recorded but "
                    "not directly comparable"
                ),
            },
        },
        "limitations": limitations,
    }
