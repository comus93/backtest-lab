"""Deterministic research-output exporter for canonical Run SQLite archives.

This module targets the approved Baseline v2 revision 2.1 Run physical schema
(``PRAGMA user_version=3``): INTEGER ``case_pk``/``asset_pk`` keys, sparse
``asset_holdings`` snapshots, an exception-only ``valuation_price_override``
and no physical holdings ``target_weight``.  It is read-only: the database is
opened through SQLite's ``mode=ro`` URI and is never modified.

Canonical contract outputs (core columns first, approved 0005/0007 extension
columns afterwards, then any remaining stored ``metrics_json`` scalar keys in
deterministic order):

* ``summary.csv`` -- one row per case; core metrics come from the ``cases``
  structured columns, extra FFN/strategy metrics from ``metrics_json`` and
  structural trade/fill/decision/target counts from canonical tables.
* ``comparison.csv`` -- one row per approved left/right case pair, using the
  existing ``concept_analysis`` FIX80/MATCH/kind-pair definitions.
* ``annual.csv`` -- one row per case/calendar year on the continuous stored
  path.  The first year anchors on the pre-trade initial capital, which
  captures the initial fill cost.

Supplementary diagnostics (enabled by ``include_diagnostics``):

* ``segments.csv`` -- fixed chronological segments 2007-2011 ... 2022-2026.
* ``exposure_capture.csv`` / ``exposure_return_covariance.csv`` -- prior
  actual exposure paired with the primary trade asset's daily return.
* ``fills_by_return_sign.csv`` -- fills grouped by the linked decision's
  sampled return sign.
* ``yearly_performance.csv`` -- per-year compounded performance-index return.

Only the approved ``concept_analysis`` definitions are used; FFN and the
authoritative performance index are never recalculated.  The period/regime
analysis (``regime.csv`` and ``underperformance_periods.csv``) is delegated to
the separately owned :func:`periods.build_analysis`; ``relative_paths.csv`` is
never written.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

from backtest_lab.strategies.gold_trend_research import concept_analysis

from .periods import build_analysis as build_period_analysis

__all__ = [
    "NativeExportError",
    "NATIVE_EXPORTER_VERSION",
    "SUMMARY_HEADER",
    "COMPARISON_HEADER",
    "ANNUAL_HEADER",
    "SEGMENT_HEADER",
    "EXPOSURE_CAPTURE_HEADER",
    "EXPOSURE_COVARIANCE_HEADER",
    "FILLS_BY_RETURN_SIGN_HEADER",
    "YEARLY_PERFORMANCE_HEADER",
    "export_native_research",
]

NATIVE_EXPORTER_VERSION = "1.0.0"
RUN_SCHEMA_VERSION = 3

SUMMARY_CORE_COLUMNS = (
    "case_id",
    "asset_id",
    "strategy_label",
    "case_kind",
    "start_date",
    "end_date",
    "total_return",
    "cagr",
    "max_drawdown",
    "sharpe",
    "volatility",
    "calmar",
    "avg_actual_exposure",
    "turnover",
    "cost_total",
)

# Approved 0005/0007 summary extension order.  The new schema stores only
# values that are not duplicated by structured columns, so several entries are
# reconstructed from canonical state/fill/decision tables.
SUMMARY_EXTENSION_COLUMNS = (
    "case_index",
    "asset_label",
    "symbol",
    "fixed_target",
    "base_case_id",
    "match_for",
    "is_calibrated_match",
    "ex_post_full_sample_match",
    "sortino",
    "avg_target_exposure",
    "annualized_turnover_ex_initial",
    "avg_monthly_turnover",
    "turnover_includes_initial_trade",
    "gross_traded_notional",
    "buy_notional",
    "sell_notional",
    "trade_count",
    "buy_count",
    "sell_count",
    "fee_total",
    "slippage_total",
    "initial_trade_notional",
    "annualized_cost_drag",
    "cost_bps_of_traded_notional",
    "days_at_lower_bound",
    "days_at_upper_bound",
    "days_at_bound",
    "pct_days_at_bound",
    "decision_count",
    "fill_count",
    "final_equity",
    "final_performance",
    "desired_exposure",
    "calibration_target",
    "calibration_achieved",
    "calibration_difference",
    "achieved_exposure_gap_vs_desired",
    "calibration_difference_achieved_minus_desired",
    "calibration_achieved_run",
    "calibration_reconciliation_error",
)

SUMMARY_HEADER = SUMMARY_CORE_COLUMNS + SUMMARY_EXTENSION_COLUMNS

COMPARISON_CORE_COLUMNS = (
    "comparison_id",
    "left_case_id",
    "right_case_id",
    "benchmark_type",
    "is_ex_post",
    "cagr_left",
    "cagr_right",
    "cagr_diff",
    "max_drawdown_left",
    "max_drawdown_right",
    "max_drawdown_diff",
    "sharpe_left",
    "sharpe_right",
    "sharpe_diff",
    "avg_exposure_left",
    "avg_exposure_right",
    "avg_exposure_diff",
)

COMPARISON_EXTENSION_COLUMNS = ("asset", "comparison", "left_kind")
COMPARISON_HEADER = COMPARISON_CORE_COLUMNS + COMPARISON_EXTENSION_COLUMNS

ANNUAL_CORE_COLUMNS = (
    "case_id",
    "year",
    "start_date",
    "end_date",
    "return",
    "max_drawdown",
    "sharpe",
    "avg_exposure",
    "n_observations",
    "is_partial",
)

ANNUAL_EXTENSION_COLUMNS = ("asset", "kind", "period_label", "cagr", "n_months")
ANNUAL_HEADER = ANNUAL_CORE_COLUMNS + ANNUAL_EXTENSION_COLUMNS

SEGMENT_HEADER = tuple(concept_analysis.SEGMENT_COLUMNS)
EXPOSURE_CAPTURE_HEADER = tuple(concept_analysis.CAPTURE_COLUMNS)
EXPOSURE_COVARIANCE_HEADER = tuple(concept_analysis.COVARIANCE_COLUMNS)
FILLS_BY_RETURN_SIGN_HEADER = tuple(concept_analysis.FILL_REGIME_COLUMNS)
YEARLY_PERFORMANCE_HEADER = (
    "case_id",
    "asset",
    "symbol",
    "kind",
    "case_label",
    "year",
    "return",
)

DIAGNOSTIC_FILENAMES = (
    "segments.csv",
    "exposure_capture.csv",
    "exposure_return_covariance.csv",
    "fills_by_return_sign.csv",
    "yearly_performance.csv",
)

REQUIRED_TABLES = (
    "cases",
    "assets",
    "case_assets",
    "case_state",
    "asset_holdings",
    "input_prices",
    "decisions",
    "decision_targets",
    "fills",
    "case_benchmarks",
)

REQUIRED_COLUMNS: Mapping[str, tuple[str, ...]] = {
    "cases": (
        "case_pk",
        "case_id",
        "label",
        "kind",
        "parameters_json",
        "start_date",
        "end_date",
        "currency",
        "initial_cash",
        "initial_performance",
        "metric_basis",
        "total_return",
        "cagr",
        "max_drawdown",
        "sharpe",
        "volatility",
        "calmar",
        "avg_exposure",
        "turnover",
        "cost_total",
        "metrics_json",
    ),
    "assets": ("asset_pk", "asset_id", "asset_key", "symbol"),
    "case_assets": ("case_pk", "asset_pk", "role"),
    "case_state": (
        "case_pk",
        "timestamp",
        "is_prestart",
        "nav",
        "cash",
        "performance_index",
        "external_flow",
        "actual_exposure",
        "target_exposure",
    ),
    "asset_holdings": (
        "case_pk",
        "timestamp",
        "asset_pk",
        "quantity",
        "market_value",
        "actual_weight",
        "valuation_price_override",
    ),
    "input_prices": ("asset_pk", "timestamp", "close"),
    "decisions": ("case_pk", "decision_id", "timestamp", "details_json"),
    "fills": (
        "case_pk",
        "fill_id",
        "timestamp",
        "asset_pk",
        "side",
        "quantity",
        "reference_price",
        "fill_price",
        "notional",
        "fee",
        "slippage",
        "cost",
    ),
    "case_benchmarks": (
        "case_pk",
        "benchmark_case_pk",
        "benchmark_type",
        "is_ex_post",
    ),
}

# Structured cases columns own these names; JSON must not be used as a second
# source (OPT05).  They are also excluded from the unknown-metrics extension.
_STRUCTURED_SUMMARY_COLUMNS = frozenset(SUMMARY_CORE_COLUMNS) | {
    "avg_exposure",
    "asset_id",
    "case_kind",
    "strategy_label",
    "strategy_id",
    "revision",
    "case_pk",
    "label",
    "kind",
    "parameters_json",
    "initial_cash",
    "initial_performance",
    "metric_basis",
    "metrics_json",
}

_KNOWN_SUMMARY_EXTENSIONS = frozenset(SUMMARY_EXTENSION_COLUMNS)


class NativeExportError(RuntimeError):
    """Raised when a Run archive cannot satisfy the native export contract."""


@dataclass(frozen=True)
class _Asset:
    asset_pk: int
    asset_id: str
    asset_key: str
    symbol: str


@dataclass(frozen=True)
class _MatchEdge:
    base_case_pk: int
    base_case_id: str | None
    base_kind: str | None


@dataclass(frozen=True)
class _Case:
    case_pk: int
    case_id: str
    label: str
    kind: str
    parameters: Mapping[str, Any]
    start_date: str
    end_date: str
    currency: str
    initial_cash: float
    initial_performance: float
    metric_basis: str
    metrics: Mapping[str, Any]
    total_return: float | None
    cagr: float | None
    max_drawdown: float | None
    sharpe: float | None
    volatility: float | None
    calmar: float | None
    avg_exposure: float | None
    turnover: float | None
    cost_total: float | None
    asset: _Asset


@dataclass
class _StateSummary:
    equity: pd.Series
    performance: pd.Series
    exposures: list[tuple[str, float]]
    target_values: list[float]
    first_trading_timestamp: str
    final_equity: float | None
    final_performance: float | None


@dataclass
class _FillSummary:
    gross_notional: float
    buy_notional: float
    sell_notional: float
    trade_count: int
    buy_count: int
    sell_count: int
    fee_total: float
    slippage_total: float
    initial_trade_notional: float


def _quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    if not db_path.is_file():
        raise NativeExportError(f"Run SQLite archive not found: {db_path}")
    uri = db_path.resolve().as_uri() + "?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True)
        connection.row_factory = sqlite3.Row
    except sqlite3.Error as exc:  # pragma: no cover - OS/URI failure path
        raise NativeExportError(
            f"cannot open Run archive read-only: {db_path}"
        ) from exc
    return connection


def _table_names(connection: sqlite3.Connection) -> set[str]:
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
    ).fetchall()
    return {str(row[0]) for row in rows}


def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    rows = connection.execute(
        "SELECT name FROM pragma_table_info(?)", (table,)
    ).fetchall()
    return {str(row[0]).lstrip("\ufeff") for row in rows}


def _require_schema(connection: sqlite3.Connection) -> None:
    try:
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    except (TypeError, sqlite3.Error) as exc:
        raise NativeExportError("cannot read Run archive schema version") from exc
    if version != RUN_SCHEMA_VERSION:
        raise NativeExportError(
            f"native export requires Run schema version {RUN_SCHEMA_VERSION}; "
            f"found {version}"
        )
    tables = _table_names(connection)
    missing_tables = [table for table in REQUIRED_TABLES if table not in tables]
    if missing_tables:
        raise NativeExportError(
            "Run archive is missing required tables: " + ", ".join(missing_tables)
        )
    for table, required in REQUIRED_COLUMNS.items():
        columns = _table_columns(connection, table)
        missing = [column for column in required if column not in columns]
        if missing:
            raise NativeExportError(
                f"{table}: missing required columns: " + ", ".join(missing)
            )


def _decode_json_object(raw: Any, label: str) -> Mapping[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, Mapping):
        return raw
    if not isinstance(raw, str):
        raise NativeExportError(f"{label}: expected a JSON object")
    try:
        decoded = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise NativeExportError(f"{label}: invalid JSON") from exc
    if decoded is None:
        return {}
    if not isinstance(decoded, dict):
        raise NativeExportError(f"{label}: expected a JSON object")
    return decoded


def _optional_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _case_filter_clause(case_pks: Sequence[int]) -> tuple[str, list[int]]:
    if not case_pks:
        return "", []
    placeholders = ", ".join("?" for _ in case_pks)
    return f" WHERE case_pk IN ({placeholders})", [int(value) for value in case_pks]


def _load_cases(
    connection: sqlite3.Connection, case_ids: Sequence[str] | None
) -> list[sqlite3.Row]:
    if case_ids is None:
        return connection.execute(
            "SELECT * FROM cases ORDER BY case_id"
        ).fetchall()
    requested = [str(value) for value in case_ids]
    if not requested:
        return []
    if len(set(requested)) != len(requested):
        raise NativeExportError("case_ids contains duplicate case ids")
    placeholders = ", ".join("?" for _ in requested)
    rows = connection.execute(
        f"SELECT * FROM cases WHERE case_id IN ({placeholders}) ORDER BY case_id",
        requested,
    ).fetchall()
    found = {str(row["case_id"]) for row in rows}
    missing = sorted(set(requested) - found)
    if missing:
        raise NativeExportError(
            "unknown case ids: " + ", ".join(missing[:20])
        )
    return rows


def _load_primary_assets(
    connection: sqlite3.Connection, case_pks: Sequence[int]
) -> dict[int, _Asset]:
    where, params = _case_filter_clause(case_pks)
    role_order = (
        "CASE ca.role WHEN 'trade' THEN 0 WHEN 'reference' THEN 1 "
        "WHEN 'signal' THEN 2 ELSE 3 END"
    )
    rows = connection.execute(
        "SELECT ca.case_pk, ca.asset_pk, a.asset_id, a.asset_key, a.symbol "
        "FROM case_assets AS ca JOIN assets AS a ON a.asset_pk = ca.asset_pk"
        + where.replace("case_pk", "ca.case_pk")
        + f" ORDER BY ca.case_pk, {role_order}, ca.asset_pk",
        params,
    ).fetchall()
    primary: dict[int, _Asset] = {}
    for row in rows:
        case_pk = int(row["case_pk"])
        if case_pk in primary:
            continue
        primary[case_pk] = _Asset(
            asset_pk=int(row["asset_pk"]),
            asset_id=str(row["asset_id"]),
            asset_key=str(row["asset_key"]),
            symbol=str(row["symbol"]),
        )
    missing = sorted(set(int(value) for value in case_pks) - set(primary))
    if missing:
        raise NativeExportError(
            "cases without any case_assets row: "
            + ", ".join(str(value) for value in missing[:20])
        )
    return primary


def _load_match_edges(
    connection: sqlite3.Connection, case_pks: Sequence[int]
) -> dict[int, _MatchEdge]:
    """Return matched control case_pk -> declared base case edge.

    ``case_benchmarks.is_ex_post=1`` is the authoritative matched-control
    marker.  The new Run writes the edge as base case ``case_pk`` ->
    FIXMATCH ``benchmark_case_pk``; therefore the matched control is the
    benchmark side and the base strategy is the owning side.  A ``MATCH*``
    benchmark_type is accepted as the same declared relation for archives
    that encode it only in the type label.
    """
    placeholders = ", ".join("?" for _ in case_pks)
    params = [int(value) for value in case_pks]
    rows = connection.execute(
        "SELECT b.case_pk, b.benchmark_case_pk, b.benchmark_type, b.is_ex_post, "
        "base.case_id AS base_case_id, base.kind AS base_kind "
        "FROM case_benchmarks AS b "
        "LEFT JOIN cases AS base ON base.case_pk = b.case_pk "
        f"WHERE b.case_pk IN ({placeholders}) "
        f"OR b.benchmark_case_pk IN ({placeholders}) "
        "ORDER BY b.case_pk, b.benchmark_type, b.benchmark_case_pk",
        params + params,
    ).fetchall()
    edges: dict[int, _MatchEdge] = {}
    for row in rows:
        is_match = int(row["is_ex_post"]) == 1 or "MATCH" in str(
            row["benchmark_type"] or ""
        ).upper()
        if not is_match:
            continue
        matched_pk = int(row["benchmark_case_pk"])
        edges.setdefault(
            matched_pk,
            _MatchEdge(
                base_case_pk=int(row["case_pk"]),
                base_case_id=(
                    None if row["base_case_id"] is None else str(row["base_case_id"])
                ),
                base_kind=None if row["base_kind"] is None else str(row["base_kind"]),
            ),
        )
    return edges


def _build_cases(
    case_rows: Sequence[sqlite3.Row], primary: Mapping[int, _Asset]
) -> list[_Case]:
    cases: list[_Case] = []
    for row in case_rows:
        case_pk = int(row["case_pk"])
        cases.append(
            _Case(
                case_pk=case_pk,
                case_id=str(row["case_id"]),
                label=str(row["label"]),
                kind=str(row["kind"]),
                parameters=_decode_json_object(
                    row["parameters_json"], f"cases.parameters_json[{case_pk}]"
                ),
                start_date=str(row["start_date"]),
                end_date=str(row["end_date"]),
                currency=str(row["currency"]),
                initial_cash=float(row["initial_cash"]),
                initial_performance=float(row["initial_performance"]),
                metric_basis=str(row["metric_basis"]),
                metrics=_decode_json_object(
                    row["metrics_json"], f"cases.metrics_json[{case_pk}]"
                ),
                total_return=_optional_float(row["total_return"]),
                cagr=_optional_float(row["cagr"]),
                max_drawdown=_optional_float(row["max_drawdown"]),
                sharpe=_optional_float(row["sharpe"]),
                volatility=_optional_float(row["volatility"]),
                calmar=_optional_float(row["calmar"]),
                avg_exposure=_optional_float(row["avg_exposure"]),
                turnover=_optional_float(row["turnover"]),
                cost_total=_optional_float(row["cost_total"]),
                asset=primary[case_pk],
            )
        )
    return cases


def _load_state(
    connection: sqlite3.Connection, cases: Sequence[_Case]
) -> dict[int, _StateSummary]:
    case_pks = [case.case_pk for case in cases]
    case_by_pk = {case.case_pk: case for case in cases}
    where, params = _case_filter_clause(case_pks)
    rows = connection.execute(
        "SELECT case_pk, timestamp, is_prestart, nav, performance_index, "
        "external_flow, actual_exposure, target_exposure FROM case_state"
        + where
        + " ORDER BY case_pk, timestamp",
        params,
    ).fetchall()
    grouped: dict[int, list[sqlite3.Row]] = {}
    for row in rows:
        grouped.setdefault(int(row["case_pk"]), []).append(row)

    states: dict[int, _StateSummary] = {}
    equity_series: dict[str, pd.Series] = {}
    for case_pk in case_pks:
        case_rows = grouped.get(int(case_pk), [])
        if not case_rows:
            raise NativeExportError(f"case_pk {case_pk} has no case_state rows")
        prestart = [row for row in case_rows if int(row["is_prestart"]) == 1]
        trading = [row for row in case_rows if int(row["is_prestart"]) == 0]
        if len(prestart) != 1:
            raise NativeExportError(
                f"case_pk {case_pk} must have exactly one prestart row; "
                f"found {len(prestart)}"
            )
        if not trading:
            raise NativeExportError(
                f"case_pk {case_pk} has no trading case_state rows"
            )
        trading.sort(key=lambda row: str(row["timestamp"]))
        stamps = [str(row["timestamp"]) for row in trading]
        case = case_by_pk[int(case_pk)]
        # Continuous flow-adjusted capital path for period analysis.  With no
        # external flows the authoritative NAV path is used unchanged.  With
        # flows, the stored performance index is rescaled to the case's
        # pre-trade initial capital, never reconstructed from NAV.  Raw NAV is
        # still used for ``final_equity`` below.
        has_flows = any(
            (_optional_float(row["external_flow"]) or 0.0) != 0.0
            for row in trading
        )
        if has_flows:
            scale = case.initial_cash / case.initial_performance
            values = [
                float(row["performance_index"]) * scale for row in trading
            ]
        else:
            values = [float(row["nav"]) for row in trading]
        path = pd.Series(
            values,
            index=pd.DatetimeIndex(pd.to_datetime(stamps)),
            dtype=float,
        )
        perf_values = [float(prestart[0]["performance_index"])] + [
            float(row["performance_index"]) for row in trading
        ]
        perf_stamps = [str(prestart[0]["timestamp"])] + stamps
        performance = pd.Series(
            perf_values,
            index=pd.DatetimeIndex(pd.to_datetime(perf_stamps)),
            dtype=float,
        )
        exposures = [
            (str(row["timestamp"]), float(row["actual_exposure"]))
            for row in trading
        ]
        targets = [
            value
            for row in trading
            if (value := _optional_float(row["target_exposure"])) is not None
        ]
        states[int(case_pk)] = _StateSummary(
            equity=path,
            performance=performance,
            exposures=exposures,
            target_values=targets,
            first_trading_timestamp=stamps[0],
            final_equity=float(trading[-1]["nav"]),
            final_performance=float(trading[-1]["performance_index"]),
        )
    return states


def _load_fills(
    connection: sqlite3.Connection, cases: Sequence[_Case]
) -> tuple[pd.DataFrame, dict[int, _FillSummary]]:
    case_pks = [case.case_pk for case in cases]
    case_ids = {case.case_pk: case.case_id for case in cases}
    where, params = _case_filter_clause(case_pks)
    rows = connection.execute(
        "SELECT case_pk, fill_id, timestamp, side, notional, fee, slippage "
        "FROM fills"
        + where
        + " ORDER BY case_pk, timestamp, fill_id",
        params,
    ).fetchall()
    records: list[dict[str, Any]] = []
    aggregates: dict[int, _FillSummary] = {}
    for row in rows:
        case_pk = int(row["case_pk"])
        records.append(
            {
                "case_pk": case_pk,
                "case_id": case_ids[case_pk],
                "timestamp": str(row["timestamp"]),
                "side": str(row["side"]).lower(),
                "notional": float(row["notional"]),
                "fee": float(row["fee"]),
                "slippage": float(row["slippage"]),
            }
        )
    frame = pd.DataFrame(
        records,
        columns=("case_pk", "case_id", "timestamp", "side", "notional", "fee", "slippage"),
    )
    for case_pk in case_pks:
        subset = frame.loc[frame["case_pk"] == int(case_pk)] if not frame.empty else frame
        buy = subset["side"] == "buy" if not subset.empty else subset
        sell = subset["side"] == "sell" if not subset.empty else subset
        aggregates[int(case_pk)] = _FillSummary(
            gross_notional=float(subset["notional"].sum()) if not subset.empty else 0.0,
            buy_notional=float(subset.loc[buy, "notional"].sum()) if not subset.empty else 0.0,
            sell_notional=float(subset.loc[sell, "notional"].sum()) if not subset.empty else 0.0,
            trade_count=int(len(subset)),
            buy_count=int(buy.sum()) if not subset.empty else 0,
            sell_count=int(sell.sum()) if not subset.empty else 0,
            fee_total=float(subset["fee"].sum()) if not subset.empty else 0.0,
            slippage_total=float(subset["slippage"].sum()) if not subset.empty else 0.0,
            initial_trade_notional=0.0,
        )
    return frame, aggregates


def _load_decisions(
    connection: sqlite3.Connection, cases: Sequence[_Case]
) -> tuple[pd.DataFrame, dict[int, int]]:
    case_pks = [case.case_pk for case in cases]
    case_ids = {case.case_pk: case.case_id for case in cases}
    where, params = _case_filter_clause(case_pks)
    rows = connection.execute(
        "SELECT case_pk, decision_id, timestamp, details_json FROM decisions"
        + where
        + " ORDER BY case_pk, timestamp, decision_id",
        params,
    ).fetchall()
    records: list[dict[str, Any]] = []
    counts: dict[int, int] = {int(value): 0 for value in case_pks}
    for row in rows:
        case_pk = int(row["case_pk"])
        details = _decode_json_object(
            row["details_json"], f"decisions.details_json[{case_pk}]"
        )
        records.append(
            {
                "case_pk": case_pk,
                "case_id": case_ids[case_pk],
                "timestamp": str(row["timestamp"]),
                "sampled_return": _optional_float(details.get("sampled_return")),
            }
        )
        counts[case_pk] += 1
    frame = pd.DataFrame(
        records, columns=("case_pk", "case_id", "timestamp", "sampled_return")
    )
    return frame, counts


def _build_positions(
    states: Mapping[int, _StateSummary],
    cases: Sequence[_Case],
) -> pd.DataFrame:
    records: list[dict[str, Any]] = []
    for case in cases:
        state = states[case.case_pk]
        timestamps = [timestamp for timestamp, _exposure in state.exposures]
        nav_values = state.equity.reindex(
            pd.DatetimeIndex(pd.to_datetime(timestamps))
        ).to_numpy(dtype=float)
        for index, (timestamp, exposure) in enumerate(state.exposures):
            records.append(
                {
                    "case_id": case.case_id,
                    "timestamp": timestamp,
                    "price": float(nav_values[index]),
                    "actual_weight": float(exposure),
                }
            )
    return pd.DataFrame(
        records, columns=("case_id", "timestamp", "price", "actual_weight")
    )


def _build_asset_positions(
    connection: sqlite3.Connection,
    cases: Sequence[_Case],
    states: Mapping[int, _StateSummary],
) -> pd.DataFrame:
    records: list[dict[str, Any]] = []
    for case in cases:
        asset_pk = case.asset.asset_pk
        rows = connection.execute(
            "SELECT s.timestamp, "
            "COALESCE(h.actual_weight, 0.0) AS actual_weight, "
            "COALESCE(h.valuation_price_override, p.close) AS price "
            "FROM case_state AS s "
            "LEFT JOIN asset_holdings AS h ON h.case_pk = s.case_pk "
            "AND h.timestamp = s.timestamp AND h.asset_pk = ? "
            "LEFT JOIN input_prices AS p ON p.asset_pk = ? "
            "AND p.timestamp = s.timestamp "
            "WHERE s.case_pk = ? AND s.is_prestart = 0 "
            "ORDER BY s.timestamp",
            (asset_pk, asset_pk, case.case_pk),
        ).fetchall()
        if len(rows) != len(states[case.case_pk].exposures):
            raise NativeExportError(
                f"{case.case_id}: asset exposure reconstruction row count "
                "does not match case_state"
            )
        for row in rows:
            records.append(
                {
                    "case_id": case.case_id,
                    "timestamp": str(row["timestamp"]),
                    "actual_weight": float(row["actual_weight"]),
                    "price": None if row["price"] is None else float(row["price"]),
                }
            )
    return pd.DataFrame(
        records, columns=("case_id", "timestamp", "actual_weight", "price")
    )


def _analysis_summary(
    cases: Sequence[_Case],
    match_edges: Mapping[int, _MatchEdge] | None = None,
) -> pd.DataFrame:
    edges = match_edges or {}
    records: list[dict[str, Any]] = []
    for case in cases:
        edge = edges.get(case.case_pk)
        match_for = _match_for(case)
        if match_for in (None, "") and edge is not None:
            match_for = edge.base_kind
        records.append(
            {
                "case_id": case.case_id,
                "asset": case.asset.symbol,
                "kind": case.kind,
                "cagr": case.cagr,
                "max_drawdown": case.max_drawdown,
                "sharpe": case.sharpe,
                "avg_actual_exposure": case.avg_exposure,
                "fixed_target": _parameter(case, "fixed_target"),
                "match_for": match_for,
            }
        )
    return pd.DataFrame(records)


def _parameter(case: _Case, key: str) -> Any:
    value = case.parameters.get(key)
    if value is None:
        value = case.metrics.get(key)
    return value


def _match_for(case: _Case) -> Any:
    value = _parameter(case, "match_for")
    if value not in (None, ""):
        return value
    base = _base_case_id(case)
    if isinstance(base, str) and "__" in base:
        return base.rsplit("__", 1)[-1]
    return None


def _base_case_id(case: _Case) -> Any:
    return _parameter(case, "base_case_id")


def _calibrated_match(case: _Case) -> bool:
    explicit = _parameter(case, "is_calibrated_match")
    if explicit is not None:
        return bool(explicit)
    if _match_for(case) not in (None, ""):
        return True
    base = _base_case_id(case)
    if base not in (None, ""):
        return True
    canonical = concept_analysis._canonical(case.kind)
    return "MATCH" in canonical or "MATCH" in concept_analysis._canonical(case.case_id)


def _summary_rows(
    cases: Sequence[_Case],
    states: Mapping[int, _StateSummary],
    fills: Mapping[int, _FillSummary],
    decisions: Mapping[int, int],
    match_edges: Mapping[int, _MatchEdge],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for case in cases:
        state = states[case.case_pk]
        fill = fills[case.case_pk]
        metrics = case.metrics
        parameters = case.parameters
        edge = match_edges.get(case.case_pk)
        targets = state.target_values
        if targets:
            lower = sum(1 for value in targets if value <= 1e-12)
            upper = sum(1 for value in targets if value >= 1.0 - 1e-12)
            bound = lower + upper
            avg_target: float | None = float(np.mean(targets))
            pct_bound: float | None = bound / len(targets)
        else:
            lower = upper = bound = None
            avg_target = None
            pct_bound = None
        initial = fill.initial_trade_notional
        calibrated = edge is not None or _calibrated_match(case)
        base_case_id = _base_case_id(case)
        if base_case_id in (None, "") and edge is not None:
            base_case_id = edge.base_case_id
        match_for = _match_for(case)
        if match_for in (None, "") and edge is not None:
            match_for = edge.base_kind
        unconditional = {
            "symbol": case.asset.symbol,
            "fixed_target": _parameter(case, "fixed_target"),
            "base_case_id": base_case_id,
            "match_for": match_for,
            "is_calibrated_match": calibrated,
            "ex_post_full_sample_match": calibrated,
            "avg_target_exposure": avg_target,
            "gross_traded_notional": fill.gross_notional,
            "buy_notional": fill.buy_notional,
            "sell_notional": fill.sell_notional,
            "trade_count": fill.trade_count,
            "buy_count": fill.buy_count,
            "sell_count": fill.sell_count,
            "fee_total": fill.fee_total,
            "slippage_total": fill.slippage_total,
            "initial_trade_notional": initial,
            "days_at_lower_bound": lower,
            "days_at_upper_bound": upper,
            "days_at_bound": bound,
            "pct_days_at_bound": pct_bound,
            "decision_count": decisions[case.case_pk],
            "fill_count": fill.trade_count,
            "final_equity": state.final_equity,
            "final_performance": state.final_performance,
        }
        row: dict[str, Any] = {
            "case_id": case.case_id,
            "asset_id": case.asset.asset_id,
            "strategy_label": case.label,
            "case_kind": case.kind,
            "start_date": case.start_date,
            "end_date": case.end_date,
            "total_return": case.total_return,
            "cagr": case.cagr,
            "max_drawdown": case.max_drawdown,
            "sharpe": case.sharpe,
            "volatility": case.volatility,
            "calmar": case.calmar,
            "avg_actual_exposure": case.avg_exposure,
            "turnover": case.turnover,
            "cost_total": case.cost_total,
        }
        identity_columns = {
            "symbol",
            "fixed_target",
            "base_case_id",
            "match_for",
            "is_calibrated_match",
            "ex_post_full_sample_match",
        }
        for column in SUMMARY_EXTENSION_COLUMNS:
            if column in identity_columns:
                row[column] = unconditional[column]
                continue
            value = metrics.get(column)
            if value is None:
                value = unconditional.get(column)
            if value is None and column in {
                "case_index",
                "asset_label",
                "desired_exposure",
                "calibration_target",
                "calibration_achieved",
                "calibration_difference",
                "achieved_exposure_gap_vs_desired",
                "calibration_difference_achieved_minus_desired",
                "calibration_achieved_run",
                "calibration_reconciliation_error",
            }:
                value = parameters.get(column)
            if (
                value is None
                and column == "calibration_target"
                and calibrated
            ):
                # OPT05: the calibrated target is the single match parameter
                # and must not be duplicated in metrics_json.  Base FIX cases
                # keep a blank target because they were not calibrated.
                value = _parameter(case, "fixed_target")
            row[column] = value
        extras = sorted(
            key
            for key in metrics
            if key not in _STRUCTURED_SUMMARY_COLUMNS
            and key not in _KNOWN_SUMMARY_EXTENSIONS
        )
        for key in extras:
            row[str(key)] = metrics[key]
        rows.append(row)
    return rows


def _summary_extension_header(rows: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
    seen: list[str] = []
    for row in rows:
        for key in row:
            if key in SUMMARY_HEADER or key in seen:
                continue
            seen.append(str(key))
    return tuple(seen)


def _comparison_rows(
    summary: pd.DataFrame,
) -> list[dict[str, Any]]:
    # ``_comparative`` is the lower-level helper used by
    # ``concept_analysis.make_analysis`` and expects the prepared summary
    # contract (``_kind_key``, ``_fixed_target``, ``_match_for`` and numeric
    # exposure).  The caller prepares it once with the approved helper.
    table = concept_analysis._comparative(summary)
    records: list[dict[str, Any]] = []
    for record in table.to_dict("records"):
        left = str(record["left_case_id"])
        right = str(record["right_case_id"])
        records.append(
            {
                "comparison_id": f"{left}::{right}",
                "left_case_id": left,
                "right_case_id": right,
                "benchmark_type": record["right_kind"],
                "is_ex_post": bool(record["matched_is_ex_post"]),
                "cagr_left": record["cagr_left"],
                "cagr_right": record["cagr_right"],
                "cagr_diff": record["cagr_diff"],
                "max_drawdown_left": record["max_drawdown_left"],
                "max_drawdown_right": record["max_drawdown_right"],
                "max_drawdown_diff": record["max_drawdown_diff"],
                "sharpe_left": record["sharpe_left"],
                "sharpe_right": record["sharpe_right"],
                "sharpe_diff": record["sharpe_diff"],
                "avg_exposure_left": record["avg_exposure_left"],
                "avg_exposure_right": record["avg_exposure_right"],
                "avg_exposure_diff": record["avg_exposure_diff"],
                "asset": record["asset"],
                "comparison": record["comparison"],
                "left_kind": record["left_kind"],
            }
        )
    records.sort(
        key=lambda row: (
            row["left_case_id"],
            row["right_case_id"],
            str(row["benchmark_type"]),
        )
    )
    return records


def _annual_rows(
    cases: Sequence[_Case],
    summary: pd.DataFrame,
    equity: pd.DataFrame,
    positions: pd.DataFrame,
) -> list[dict[str, Any]]:
    grouped: dict[float, list[_Case]] = {}
    for case in cases:
        grouped.setdefault(float(case.initial_cash), []).append(case)
    tables: list[pd.DataFrame] = []
    for initial_cash in sorted(grouped):
        subset_ids = {case.case_id for case in grouped[initial_cash]}
        subset_summary = summary.loc[summary["case_id"].isin(subset_ids)]
        table = concept_analysis._annual_table(
            subset_summary, equity, positions, initial_nav=initial_cash
        )
        if not table.empty:
            tables.append(table)
    records: list[dict[str, Any]] = []
    for table in tables:
        for record in table.to_dict("records"):
            records.append(
                {
                    "case_id": str(record["case_id"]),
                    "year": int(record["year"]),
                    "start_date": str(record["start"]),
                    "end_date": str(record["end"]),
                    "return": record["return"],
                    "max_drawdown": record["max_drawdown"],
                    "sharpe": record["sharpe"],
                    "avg_exposure": record["avg_exposure"],
                    "n_observations": int(record["n_days"]),
                    "is_partial": bool(record["is_partial"]),
                    "asset": record["asset"],
                    "kind": record["kind"],
                    "period_label": record["period_label"],
                    "cagr": record["cagr"],
                    "n_months": int(record["n_months"]),
                }
            )
    records.sort(key=lambda row: (row["case_id"], row["year"]))
    return records


def _annual_output(
    cases: Sequence[_Case],
    states: Mapping[int, _StateSummary],
    summary: pd.DataFrame,
    positions: pd.DataFrame,
) -> list[dict[str, Any]]:
    equity = pd.concat(
        {case.case_id: states[case.case_pk].equity for case in cases}, axis=1
    ).sort_index()
    equity.columns = [str(column) for column in equity.columns]
    return _annual_rows(cases, summary, equity, positions)


def _segment_rows(
    cases: Sequence[_Case],
    states: Mapping[int, _StateSummary],
    summary: pd.DataFrame,
    positions: pd.DataFrame,
) -> list[dict[str, Any]]:
    equity = pd.concat(
        {case.case_id: states[case.case_pk].equity for case in cases}, axis=1
    ).sort_index()
    grouped: dict[float, list[_Case]] = {}
    for case in cases:
        grouped.setdefault(float(case.initial_cash), []).append(case)
    tables: list[pd.DataFrame] = []
    for initial_cash in sorted(grouped):
        subset_ids = {case.case_id for case in grouped[initial_cash]}
        subset_summary = summary.loc[summary["case_id"].isin(subset_ids)]
        table = concept_analysis._segment_table(
            subset_summary, equity, positions, initial_nav=initial_cash
        )
        if not table.empty:
            tables.append(table)
    segment_order = {
        name: index for index, (name, _start, _end) in enumerate(concept_analysis.SEGMENTS)
    }
    records: list[dict[str, Any]] = []
    for table in tables:
        records.extend(table.to_dict("records"))
    records.sort(
        key=lambda row: (
            str(row["case_id"]),
            segment_order.get(str(row["segment"]), len(segment_order)),
        )
    )
    return records


def _yearly_rows(
    cases: Sequence[_Case], states: Mapping[int, _StateSummary]
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for case in cases:
        series = states[case.case_pk].performance.sort_index()
        returns = series.pct_change().dropna()
        for year in sorted({int(value) for value in returns.index.year}):
            group = returns.loc[returns.index.year == year]
            records.append(
                {
                    "case_id": case.case_id,
                    "asset": case.asset.symbol,
                    "symbol": case.asset.symbol,
                    "kind": case.kind,
                    "case_label": case.label,
                    "year": int(year),
                    "return": float((1.0 + group).prod() - 1.0),
                }
            )
    records.sort(key=lambda row: (row["case_id"], row["year"]))
    return records


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, (np.bool_,)):
        return "True" if bool(value) else "False"
    if isinstance(value, (int, np.integer)) and not isinstance(value, bool):
        return str(int(value))
    if isinstance(value, (float, np.floating)):
        parsed = float(value)
        return "" if not math.isfinite(parsed) else str(parsed)
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    if hasattr(value, "isoformat"):
        try:
            return str(value.isoformat())
        except (TypeError, ValueError):
            pass
    return str(value)


def _stage_csv(
    path: Path, header: Sequence[str], rows: Sequence[Mapping[str, Any]]
) -> tuple[Path, dict[str, Any]]:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, lineterminator="\n")
            writer.writerow(header)
            for row in rows:
                writer.writerow([_cell(row.get(column)) for column in header])
        size = temporary.stat().st_size
        digest = hashlib.sha256(temporary.read_bytes()).hexdigest()
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return temporary, {
        "path": str(path),
        "rows": len(rows),
        "bytes": size,
        "sha256": digest,
        "status": "completed",
        "reason": None,
    }


def _promote_staged(staged: Sequence[tuple[Path, Path]]) -> None:
    try:
        for temporary, final in staged:
            os.replace(temporary, final)
    finally:
        for temporary, _final in staged:
            temporary.unlink(missing_ok=True)


def _write_outputs(
    research_dir: Path,
    outputs: Sequence[tuple[str, Sequence[str], Sequence[Mapping[str, Any]]]],
) -> dict[str, dict[str, Any]]:
    artifacts: dict[str, dict[str, Any]] = {}
    staged: list[tuple[Path, Path]] = []
    try:
        for filename, header, rows in outputs:
            final = research_dir / filename
            temporary, metadata = _stage_csv(final, header, rows)
            staged.append((temporary, final))
            artifacts[filename] = metadata
        _promote_staged(staged)
    finally:
        for temporary, _final in staged:
            temporary.unlink(missing_ok=True)
    return artifacts


def export_native_research(
    db_path: str | os.PathLike[str],
    research_dir: str | os.PathLike[str],
    *,
    include_diagnostics: bool = True,
    include_periods: bool = True,
    case_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Export the approved research CSVs from a canonical Run archive.

    ``case_ids=None`` exports every case; a sequence restricts summary,
    comparison, annual and diagnostics to those logical case ids while still
    raising on unknown ids.  The database is opened read-only and is never
    modified.  ``manifest.json`` and ``verification.json`` are owned by the
    orchestration layer and are not written here.

    ``include_diagnostics`` adds the five supplementary chronological
    segment/capture/turnover files.  ``include_periods`` delegates
    ``regime.csv`` and ``underperformance_periods.csv`` to the independently
    owned :func:`periods.build_analysis`; ``relative_paths.csv`` is never
    written.
    """

    database = Path(db_path)
    destination = Path(research_dir)
    connection = _connect_readonly(database)
    try:
        _require_schema(connection)
        case_rows = _load_cases(connection, case_ids)
        if not case_rows:
            raise NativeExportError("Run archive contains no selected cases")
        case_pks = [int(row["case_pk"]) for row in case_rows]
        primary = _load_primary_assets(connection, case_pks)
        cases = _build_cases(case_rows, primary)
        states = _load_state(connection, cases)
        fill_frame, fill_summaries = _load_fills(connection, cases)
        if fill_frame.empty:
            for case in cases:
                fill_summaries[case.case_pk].initial_trade_notional = 0.0
        else:
            for case in cases:
                fill_summaries[case.case_pk].initial_trade_notional = float(
                    fill_frame.loc[
                        (fill_frame["case_pk"] == case.case_pk)
                        & (
                            fill_frame["timestamp"]
                            == states[case.case_pk].first_trading_timestamp
                        ),
                        "notional",
                    ].sum()
                )
        decision_frame, decision_counts = _load_decisions(connection, cases)
        match_edges = _load_match_edges(connection, case_pks)
        positions = _build_positions(states, cases)
        analysis_summary = concept_analysis._prepare_summary(
            _analysis_summary(cases, match_edges)
        )
        # concept_analysis helpers expect timestamps normalized to pandas
        # datetimes (its public make_analysis path prepares them).  Use the
        # approved preparation helpers rather than changing source values.
        positions_for_periods = concept_analysis._prepare_positions(
            positions, analysis_summary
        )
        decisions_for_concept = concept_analysis._prepare_decisions(
            decision_frame, analysis_summary
        )
        fills_for_concept = concept_analysis._prepare_fills(
            fill_frame.loc[:, ["case_id", "timestamp", "side", "notional"]],
            analysis_summary,
        )
        summary_rows = _summary_rows(
            cases, states, fill_summaries, decision_counts, match_edges
        )
        comparison_rows = _comparison_rows(analysis_summary)
        annual_rows = _annual_output(
            cases, states, analysis_summary, positions_for_periods
        )
    finally:
        connection.close()

    outputs: list[tuple[str, Sequence[str], Sequence[Mapping[str, Any]]]] = [
        (
            "summary.csv",
            SUMMARY_HEADER + _summary_extension_header(summary_rows),
            summary_rows,
        ),
        ("comparison.csv", COMPARISON_HEADER, comparison_rows),
        ("annual.csv", ANNUAL_HEADER, annual_rows),
    ]

    if include_diagnostics:
        connection = _connect_readonly(database)
        try:
            _require_schema(connection)
            asset_positions = _build_asset_positions(connection, cases, states)
        finally:
            connection.close()
        asset_positions = concept_analysis._prepare_positions(
            asset_positions, analysis_summary
        )
        capture = concept_analysis._capture(asset_positions, analysis_summary)
        covariance = concept_analysis._covariance(asset_positions, analysis_summary)
        fill_regimes = concept_analysis._fill_regimes(
            fills_for_concept, decisions_for_concept, analysis_summary
        )
        segments = _segment_rows(
            cases, states, analysis_summary, positions_for_periods
        )
        yearly = _yearly_rows(cases, states)
        capture_records = capture.to_dict("records")
        capture_records.sort(key=lambda row: str(row["case_id"]))
        covariance_records = covariance.to_dict("records")
        covariance_records.sort(key=lambda row: str(row["case_id"]))
        fill_records = fill_regimes.to_dict("records")
        fill_records.sort(
            key=lambda row: (
                str(row["case_id"]),
                str(row["sampled_return_sign"]),
            )
        )
        yearly_records = yearly
        for record in capture_records:
            record["asset"] = str(record["asset"])
            record["kind"] = str(record["kind"])
        for record in covariance_records:
            record["asset"] = str(record["asset"])
            record["kind"] = str(record["kind"])
        for record in fill_records:
            record["asset"] = str(record["asset"])
            record["kind"] = str(record["kind"])
        outputs.extend(
            [
                ("segments.csv", SEGMENT_HEADER, segments),
                ("exposure_capture.csv", EXPOSURE_CAPTURE_HEADER, capture_records),
                (
                    "exposure_return_covariance.csv",
                    EXPOSURE_COVARIANCE_HEADER,
                    covariance_records,
                ),
                (
                    "fills_by_return_sign.csv",
                    FILLS_BY_RETURN_SIGN_HEADER,
                    fill_records,
                ),
                ("yearly_performance.csv", YEARLY_PERFORMANCE_HEADER, yearly_records),
            ]
        )

    destination.mkdir(parents=True, exist_ok=True)
    artifacts = _write_outputs(destination, outputs)

    periods_result: dict[str, Any] | None = None
    limitations: list[str] = []
    status = "completed"
    if include_periods:
        try:
            periods_result = build_period_analysis(
                database, destination, write_relative_paths=False
            )
        except Exception as exc:  # noqa: BLE001 - surfaced as export failure
            raise NativeExportError("period analysis failed") from exc
        if "relative_paths.csv" in (periods_result.get("artifacts") or {}):
            raise NativeExportError(
                "period analysis unexpectedly persisted relative_paths.csv"
            )
        artifacts.update(periods_result.get("artifacts") or {})
        if periods_result.get("status") != "completed":
            status = "partial"
        limitations.extend(str(item) for item in periods_result.get("limitations", ()))

    limitations.insert(
        0,
        "Sparse asset_holdings are read only where recorded; a missing snapshot "
        "for the selected asset means zero holding, and valuation uses "
        "valuation_price_override only when stored.",
    )
    limitations.insert(
        1,
        "Exposure diagnostics pair the primary trade/reference asset with its "
        "actual weight; aggregate exposure and target statistics come from "
        "case_state.",
    )

    return {
        "db_path": str(database),
        "research_dir": str(destination),
        "exporter_version": NATIVE_EXPORTER_VERSION,
        "status": status,
        "artifacts": artifacts,
        "periods": periods_result,
        "cases": len(cases),
        "limitations": limitations,
    }
