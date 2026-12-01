"""Deterministic host-side analysis for archived carry-over reports.

The report layer must never invent a trade, an exit price, a flow adjustment
or a performance metric in the browser.  This module derives every reported
value from the archived rows of a canonical Run schema v3 archive (or a
legacy v1 archive through the same versioned reader) and returns bounded
tables/series to the caller.  Nothing is persisted and nothing is printed.

Contracts
---------
Monthly Portfolio P&L (EX-09/RPT-12)
    For every calendar month with at least one active observation the month's
    net dollar P&L is ``NAV_end - NAV_baseline - external_flow`` where
    ``external_flow`` is the sum of flows in ``(baseline, end]`` and
    ``baseline`` is the last observation before the month (the pre-start
    anchor for the first month).  The return is the stored performance-index
    ratio, which is the Runtime's flow-adjusted time-weighted return.  The
    month's dollar P&L therefore contains realised *and* unrealised moves and
    reconciles to ``final NAV - initial NAV - total external flow``.

Trade P&L (EX-09/RPT-12)
    Only actual fills are used.  A trade starts with a buy from flat and is
    reported only when the recorded position returns to flat; partial sells
    and still-open positions never produce a realised P&L and no exit price is
    synthesised.  ``fill_price`` already contains the archived slippage, so
    only the recorded fee is applied again (``buy cost = price*qty + fee``,
    ``sell proceeds = price*qty - fee``).  Fills remain in archive order, so
    same-day sell-then-rebuy sequences close one trade and open the next.

Drawdown / cumulative return (RPT-10/RPT-13)
    ``drawdown_pct`` is ``100 * (performance_index / running_max - 1)`` and
    ``cumulative_return_pct`` is ``100 * (performance_index / first - 1)`` on
    the stored canonical index (including the pre-start anchor, where the
    index is 100).  ``max_drawdown`` is the trough of that series as a
    fraction, matching FFN's stored ``max_drawdown``.

FFN summary (RPT-16)
    Stored ``cases`` columns and ``metrics_json`` values take precedence.
    Only fields the archive did not store are derived host-side from the
    stored performance index with FFN; ``derived_fields`` records them.

Legacy archives
    Reading is delegated to :class:`~backtest_lab.full_archive.direct_read.ArchiveReader`,
    which resolves v3 physical tables and legacy v1/optimized tables.  The
    reader owns the connection; the caller owns its lifetime.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from ..full_archive.direct_read import ArchiveReader
from .metrics import raw_ffn_stats, stat_value

__all__ = [
    "ANNUAL_COLUMNS",
    "DAILY_COLUMNS",
    "FFN_COMPARISON_FIELDS",
    "MONTHLY_COLUMNS",
    "CaseAnalysis",
    "ClosedTrade",
    "CarryoverAnalysisError",
    "FfnSummary",
    "OpenPosition",
    "TradePnlResult",
    "analyze_case",
    "analyze_cases",
    "analyze_frames",
    "annual_returns",
    "closed_trade_pnl",
    "daily_presentation",
    "ffn_comparison",
    "ffn_summary",
    "monthly_portfolio_pnl",
]

# Returns, drawdowns and FFN statistics are fractions.  ``*_pct`` columns are
# percentage points.  Dollar comparisons use a small relative tolerance.
_RETURN_TOL = 1e-9
_AMOUNT_ABS_TOL = 1e-6
_AMOUNT_REL_TOL = 1e-9
_QUANTITY_REL_TOL = 1e-9

MONTHLY_COLUMNS = (
    "period",
    "start_date",
    "end_date",
    "nav_start",
    "nav_end",
    "external_flow",
    "net_pnl",
    "return_fraction",
    "partial",
    "observations",
)
ANNUAL_COLUMNS = (
    "year",
    "start_date",
    "end_date",
    "return_fraction",
    "partial",
    "observations",
)
DAILY_COLUMNS = (
    "nav",
    "performance_index",
    "external_flow",
    "cumulative_return_pct",
    "drawdown_pct",
    "is_prestart",
)
FFN_COMPARISON_FIELDS = (
    "total_return",
    "cagr",
    "max_drawdown",
    "volatility",
    "daily_sharpe",
    "daily_sortino",
    "calmar",
    "best_month",
    "worst_month",
    "best_year",
    "worst_year",
    "avg_drawdown",
    "avg_drawdown_days",
    "winning_year_fraction",
)


class CarryoverAnalysisError(RuntimeError):
    """The archived rows cannot be analysed without inventing values."""


@dataclass(frozen=True, slots=True)
class ClosedTrade:
    """One fee-net long trade closed by actual fills from flat to flat.

    ``cost_basis`` is the total fee-inclusive buy cost of the whole position
    lifecycle (including adds); ``proceeds`` is the fee-net sell cash.
    ``return_fraction`` is ``net_pnl / cost_basis`` when that basis is
    positive.  No value is derived from an unrecorded exit price.
    """

    case_id: str
    asset_id: str
    direction: str
    start_date: str
    end_date: str
    quantity: float
    average_buy_price: float | None
    average_sell_price: float | None
    buy_notional: float
    sell_notional: float
    fees: float
    cost_basis: float
    proceeds: float
    net_pnl: float
    return_fraction: float | None
    holding_days: int
    fill_count: int


@dataclass(frozen=True, slots=True)
class OpenPosition:
    """A recorded position that is still open; deliberately carries no P&L."""

    case_id: str
    asset_id: str
    start_date: str
    last_fill_date: str
    quantity: float
    cost_basis: float
    fill_count: int


@dataclass(frozen=True, slots=True)
class TradePnlResult:
    """Closed trades plus factual open-position metadata."""

    trades: tuple[ClosedTrade, ...]
    open_positions: tuple[OpenPosition, ...]
    unpaired_fill_count: int
    notes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class FfnSummary:
    """Selected FFN comparison values, stored first and derived only if absent."""

    case_id: str
    start_date: str | None
    end_date: str | None
    metric_basis: str | None
    total_return: float | None
    cagr: float | None
    max_drawdown: float | None
    volatility: float | None
    daily_sharpe: float | None
    daily_sortino: float | None
    calmar: float | None
    best_month: float | None
    worst_month: float | None
    best_year: float | None
    worst_year: float | None
    avg_drawdown: float | None
    avg_drawdown_days: float | None
    winning_year_fraction: float | None
    derived_fields: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CaseAnalysis:
    """Everything the report needs for one case, all host-derived."""

    case_id: str
    start_date: str | None
    end_date: str | None
    prestart_date: str | None
    observation_count: int
    daily: pd.DataFrame
    monthly: pd.DataFrame
    annual: pd.DataFrame
    closed_trades: tuple[ClosedTrade, ...]
    open_positions: tuple[OpenPosition, ...]
    ffn: FfnSummary
    max_drawdown: float
    max_drawdown_date: str | None
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class _EquityFrame:
    frame: pd.DataFrame
    prestart_index: int | None
    missing_flow_count: int


@dataclass
class _TradeState:
    asset_id: str
    start_date: pd.Timestamp
    last_fill_date: pd.Timestamp
    quantity: float
    total_bought: float
    total_sold: float
    buy_notional: float
    sell_notional: float
    buy_fees: float
    sell_fees: float
    fill_count: int

    @property
    def tolerance(self) -> float:
        return _QUANTITY_REL_TOL * max(1.0, self.total_bought)


# ---------------------------------------------------------------------------
# Input normalisation
# ---------------------------------------------------------------------------


def _row_value(row: Any, *names: str) -> Any:
    if isinstance(row, Mapping):
        for name in names:
            if name in row:
                return row[name]
        return None
    if isinstance(row, pd.Series):
        for name in names:
            if name in row.index:
                return row[name]
        return None
    for name in names:
        if hasattr(row, name):
            return getattr(row, name)
    return None


def _as_datetime_index(values: Sequence[Any] | pd.Index) -> pd.DatetimeIndex:
    index = pd.DatetimeIndex(pd.to_datetime(list(values), errors="raise"))
    if index.hasnans:
        raise CarryoverAnalysisError("timestamps must not be missing")
    if index.tz is not None:
        index = index.tz_localize(None)
    return index


def _numeric(series: pd.Series, label: str) -> pd.Series:
    try:
        values = pd.to_numeric(series, errors="raise").astype(float)
    except (TypeError, ValueError) as exc:
        raise CarryoverAnalysisError(f"{label} must be numeric") from exc
    if values.isna().any():
        raise CarryoverAnalysisError(f"{label} must not contain missing values")
    if not np.isfinite(values.to_numpy(dtype=float)).all():
        raise CarryoverAnalysisError(f"{label} must be finite")
    return values


def _equity_frame(
    equity: pd.DataFrame | Sequence[Any],
    *,
    prestart_timestamp: str | pd.Timestamp | None = None,
) -> _EquityFrame:
    """Normalise archived rows or an in-memory equity frame.

    Accepted frames use a ``DatetimeIndex`` or a ``timestamp`` column and
    either ``nav`` or ``equity`` for the portfolio value.  ``performance_index``
    is required and ``external_flow`` is optional (missing/NULL means zero).
    """

    missing_flow_count = 0
    explicit_prestart: list[Any] | None = None

    if isinstance(equity, pd.DataFrame):
        frame = equity.copy()
        if "timestamp" in frame.columns:
            stamps = frame.pop("timestamp")
            frame.index = _as_datetime_index(stamps)
        elif isinstance(frame.index, pd.DatetimeIndex):
            frame.index = _as_datetime_index(frame.index)
        else:
            raise CarryoverAnalysisError(
                "equity frame requires a timestamp column or DatetimeIndex"
            )
        nav_name = "nav" if "nav" in frame.columns else "equity"
        if nav_name not in frame.columns:
            raise CarryoverAnalysisError("equity frame requires a nav/equity column")
        if "performance_index" not in frame.columns:
            raise CarryoverAnalysisError(
                "equity frame requires a performance_index column"
            )
        if "external_flow" in frame.columns:
            flow = frame["external_flow"]
            missing = int(flow.isna().sum())
            missing_flow_count = 0 if missing == len(frame) else missing
            flow_values = flow.fillna(0.0)
        else:
            flow_values = pd.Series(0.0, index=frame.index)
        if "is_prestart" in frame.columns:
            explicit_prestart = list(frame["is_prestart"].fillna(False))
        normalised = pd.DataFrame(
            {
                "nav": _numeric(frame[nav_name], "nav"),
                "performance_index": _numeric(
                    frame["performance_index"], "performance_index"
                ),
                "external_flow": _numeric(flow_values, "external_flow"),
            },
            index=frame.index,
        )
    else:
        rows = list(equity)
        if not rows:
            raise CarryoverAnalysisError("case has no equity observations")
        stamps: list[Any] = []
        nav: list[Any] = []
        performance: list[Any] = []
        flows: list[Any] = []
        prestart_flags: list[Any] = []
        missing_flows = 0
        all_flow_values_missing = True
        for row in rows:
            stamp = _row_value(row, "timestamp")
            if stamp is None:
                raise CarryoverAnalysisError("equity row has no timestamp")
            stamps.append(stamp)
            nav.append(_row_value(row, "nav", "equity"))
            performance.append(_row_value(row, "performance_index"))
            flow = _row_value(row, "external_flow")
            if flow is None:
                missing_flows += 1
                flow = 0.0
            else:
                all_flow_values_missing = False
            flows.append(flow)
            flag = _row_value(row, "is_prestart")
            prestart_flags.append(None if flag is None else bool(flag))
        missing_flow_count = 0 if all_flow_values_missing else missing_flows
        index = _as_datetime_index(stamps)
        normalised = pd.DataFrame(
            {
                "nav": _numeric(pd.Series(nav, index=index), "nav"),
                "performance_index": _numeric(
                    pd.Series(performance, index=index), "performance_index"
                ),
                "external_flow": _numeric(
                    pd.Series(flows, index=index), "external_flow"
                ),
            },
            index=index,
        )
        if any(flag is not None for flag in prestart_flags):
            explicit_prestart = prestart_flags

    if normalised.empty:
        raise CarryoverAnalysisError("case has no equity observations")
    if explicit_prestart is not None and len(explicit_prestart) != len(normalised):
        raise CarryoverAnalysisError("pre-start flags do not match equity rows")
    if explicit_prestart is not None:
        normalised["_prestart_flag"] = [
            bool(flag) for flag in explicit_prestart
        ]
    else:
        normalised["_prestart_flag"] = False
    normalised = normalised.sort_index(kind="stable")
    if normalised.index.has_duplicates:
        raise CarryoverAnalysisError("equity timeline contains duplicate timestamps")
    if (normalised["performance_index"] <= 0).any():
        raise CarryoverAnalysisError("performance_index must be positive")

    prestart_index: int | None = None
    true_positions = np.flatnonzero(
        normalised["_prestart_flag"].to_numpy(dtype=bool)
    )
    if true_positions.size:
        if true_positions.size != 1:
            raise CarryoverAnalysisError(
                "equity timeline contains multiple pre-start rows"
            )
        prestart_index = int(true_positions[0])
    elif prestart_timestamp is not None:
        stamp = pd.Timestamp(prestart_timestamp)
        if stamp.tz is not None:
            stamp = stamp.tz_localize(None)
        matches = np.flatnonzero(normalised.index == stamp)
        if matches.size:
            prestart_index = int(matches[0])
    normalised = normalised.drop(columns=["_prestart_flag"])

    if prestart_index is not None and prestart_index != 0:
        raise CarryoverAnalysisError("pre-start row must be the first observation")

    normalised["is_prestart"] = False
    if prestart_index is not None:
        normalised.iloc[
            prestart_index, normalised.columns.get_loc("is_prestart")
        ] = True
    return _EquityFrame(normalised, prestart_index, missing_flow_count)


def _active_positions(equity: _EquityFrame) -> np.ndarray:
    return np.flatnonzero(~equity.frame["is_prestart"].to_numpy(dtype=bool))


# ---------------------------------------------------------------------------
# Daily presentation
# ---------------------------------------------------------------------------


def _daily_frame(equity: _EquityFrame) -> pd.DataFrame:
    frame = equity.frame
    performance = frame["performance_index"].to_numpy(dtype=float)
    running_max = np.maximum.accumulate(performance)
    daily = pd.DataFrame(
        {
            "nav": frame["nav"].to_numpy(dtype=float),
            "performance_index": performance,
            "external_flow": frame["external_flow"].to_numpy(dtype=float),
            "cumulative_return_pct": (performance / performance[0] - 1.0) * 100.0,
            "drawdown_pct": (performance / running_max - 1.0) * 100.0,
            "is_prestart": frame["is_prestart"].to_numpy(dtype=bool),
        },
        index=frame.index,
    )
    return daily.loc[:, DAILY_COLUMNS]


def daily_presentation(
    equity: pd.DataFrame | Sequence[Any],
    *,
    prestart_timestamp: str | pd.Timestamp | None = None,
) -> pd.DataFrame:
    """Return the canonical cumulative-return and drawdown presentation."""

    return _daily_frame(_equity_frame(equity, prestart_timestamp=prestart_timestamp))


# ---------------------------------------------------------------------------
# Monthly portfolio P&L
# ---------------------------------------------------------------------------


def _empty_frame(columns: Sequence[str]) -> pd.DataFrame:
    return pd.DataFrame({column: pd.Series(dtype="object") for column in columns})


def _monthly_frame(equity: _EquityFrame) -> pd.DataFrame:
    frame = equity.frame
    active = _active_positions(equity)
    if active.size == 0:
        return _empty_frame(MONTHLY_COLUMNS)

    nav = frame["nav"].to_numpy(dtype=float)
    performance = frame["performance_index"].to_numpy(dtype=float)
    flows = frame["external_flow"].to_numpy(dtype=float)
    stamps = frame.index
    periods = stamps.to_period("M")

    unique_periods: list[pd.Period] = []
    seen: set[pd.Period] = set()
    for period in periods:
        if period not in seen:
            seen.add(period)
            unique_periods.append(period)
    reported = [
        period
        for period in unique_periods
        if any(
            not bool(frame["is_prestart"].iloc[position])
            for position in np.flatnonzero(periods == period)
        )
    ]
    if not reported:
        return _empty_frame(MONTHLY_COLUMNS)
    first_period = reported[0]
    last_period = reported[-1]
    first_active_stamp = stamps[int(active[0])]
    last_stamp = stamps[len(stamps) - 1]

    rows: list[dict[str, Any]] = []
    for period in reported:
        positions = np.flatnonzero(periods == period)
        first = int(positions[0])
        last = int(positions[-1])
        baseline = first - 1 if first > 0 else first
        flow_values = flows[baseline + 1 : last + 1]
        external_flow = float(flow_values.sum()) if flow_values.size else 0.0
        nav_start = float(nav[baseline])
        nav_end = float(nav[last])
        perf_start = float(performance[baseline])
        perf_end = float(performance[last])
        net_pnl = nav_end - nav_start - external_flow
        return_fraction = perf_end / perf_start - 1.0
        partial = False
        if period == first_period:
            partial = partial or (
                first_active_stamp.normalize() != period.start_time.normalize()
            )
        if period == last_period:
            partial = partial or (
                last_stamp.normalize() != period.end_time.normalize()
            )
        active_in_month = int(
            np.count_nonzero(
                ~frame["is_prestart"].to_numpy(dtype=bool)[positions]
            )
        )
        rows.append(
            {
                "period": str(period),
                "start_date": stamps[baseline].date().isoformat(),
                "end_date": stamps[last].date().isoformat(),
                "nav_start": nav_start,
                "nav_end": nav_end,
                "external_flow": external_flow,
                "net_pnl": net_pnl,
                "return_fraction": return_fraction,
                "partial": bool(partial),
                "observations": active_in_month,
            }
        )
    return pd.DataFrame(rows, columns=list(MONTHLY_COLUMNS))


def monthly_portfolio_pnl(
    equity: pd.DataFrame | Sequence[Any],
    *,
    prestart_timestamp: str | pd.Timestamp | None = None,
) -> pd.DataFrame:
    """Return monthly flow-adjusted dollar P&L and time-weighted returns."""

    return _monthly_frame(_equity_frame(equity, prestart_timestamp=prestart_timestamp))


# ---------------------------------------------------------------------------
# Annual returns
# ---------------------------------------------------------------------------


def _annual_frame(equity: _EquityFrame) -> pd.DataFrame:
    frame = equity.frame
    active = _active_positions(equity)
    if active.size == 0:
        return _empty_frame(ANNUAL_COLUMNS)

    performance = frame["performance_index"].to_numpy(dtype=float)
    stamps = frame.index
    years = np.asarray(stamps.year, dtype=int)
    unique_years = list(dict.fromkeys(years.tolist()))
    reported = [
        year
        for year in unique_years
        if any(
            not bool(frame["is_prestart"].iloc[position])
            for position in np.flatnonzero(years == year)
        )
    ]
    if not reported:
        return _empty_frame(ANNUAL_COLUMNS)
    first_year = reported[0]
    last_year = reported[-1]
    first_active_stamp = stamps[int(active[0])]
    last_stamp = stamps[len(stamps) - 1]

    rows: list[dict[str, Any]] = []
    for year in reported:
        positions = np.flatnonzero(years == year)
        first = int(positions[0])
        last = int(positions[-1])
        baseline = first - 1 if first > 0 else first
        perf_start = float(performance[baseline])
        perf_end = float(performance[last])
        partial = False
        if year == first_year:
            partial = partial or (
                first_active_stamp.normalize()
                != pd.Timestamp(year=int(year), month=1, day=1)
            )
        if year == last_year:
            partial = partial or (
                last_stamp.normalize()
                != pd.Timestamp(year=int(year), month=12, day=31)
            )
        active_in_year = int(
            np.count_nonzero(
                ~frame["is_prestart"].to_numpy(dtype=bool)[positions]
            )
        )
        rows.append(
            {
                "year": int(year),
                "start_date": stamps[baseline].date().isoformat(),
                "end_date": stamps[last].date().isoformat(),
                "return_fraction": perf_end / perf_start - 1.0,
                "partial": bool(partial),
                "observations": active_in_year,
            }
        )
    return pd.DataFrame(rows, columns=list(ANNUAL_COLUMNS))


def annual_returns(
    equity: pd.DataFrame | Sequence[Any],
    *,
    prestart_timestamp: str | pd.Timestamp | None = None,
) -> pd.DataFrame:
    """Return calendar-year returns from the stored performance index."""

    return _annual_frame(_equity_frame(equity, prestart_timestamp=prestart_timestamp))


# ---------------------------------------------------------------------------
# Closed-trade P&L from actual fills
# ---------------------------------------------------------------------------


def _fill_records(fills: pd.DataFrame | Sequence[Any]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    if isinstance(fills, pd.DataFrame):
        frame = fills
        if "timestamp" not in frame.columns and not isinstance(
            frame.index, pd.DatetimeIndex
        ):
            raise CarryoverAnalysisError(
                "fills frame requires a timestamp column or DatetimeIndex"
            )
        for position in range(len(frame)):
            row = frame.iloc[position]
            stamp = (
                row["timestamp"]
                if "timestamp" in frame.columns
                else frame.index[position]
            )
            asset = _row_value(row, "asset_id", "symbol", "asset")
            records.append(
                {
                    "timestamp": stamp,
                    "asset_id": asset,
                    "side": _row_value(row, "side"),
                    "quantity": _row_value(row, "quantity"),
                    "fill_price": _row_value(row, "fill_price"),
                    "fee": _row_value(row, "fee"),
                }
            )
    else:
        for row in fills:
            records.append(
                {
                    "timestamp": _row_value(row, "timestamp"),
                    "asset_id": _row_value(row, "asset_id", "symbol", "asset"),
                    "side": _row_value(row, "side"),
                    "quantity": _row_value(row, "quantity"),
                    "fill_price": _row_value(row, "fill_price"),
                    "fee": _row_value(row, "fee"),
                }
            )

    normalised: list[dict[str, Any]] = []
    for record in records:
        stamp = record["timestamp"]
        if stamp is None:
            raise CarryoverAnalysisError("fill has no timestamp")
        stamp = pd.Timestamp(stamp)
        if pd.isna(stamp):
            raise CarryoverAnalysisError("fill timestamp must not be missing")
        if stamp.tz is not None:
            stamp = stamp.tz_localize(None)
        asset = record["asset_id"]
        if asset is None or str(asset).strip() == "":
            raise CarryoverAnalysisError(f"fill at {stamp} has no asset id")
        side = str(record["side"] or "").strip().lower()
        if side not in {"buy", "sell"}:
            raise CarryoverAnalysisError(
                f"fill at {stamp} has unsupported side {record['side']!r}"
            )
        try:
            quantity = float(record["quantity"])
            fill_price = float(record["fill_price"])
        except (TypeError, ValueError) as exc:
            raise CarryoverAnalysisError(
                f"fill at {stamp} has non-numeric quantity/price"
            ) from exc
        if not math.isfinite(quantity) or quantity <= 0:
            raise CarryoverAnalysisError(
                f"fill at {stamp} must have a positive finite quantity"
            )
        if not math.isfinite(fill_price) or fill_price <= 0:
            raise CarryoverAnalysisError(
                f"fill at {stamp} must have a positive finite fill_price"
            )
        fee_value = record["fee"]
        fee = 0.0 if fee_value is None else float(fee_value)
        if not math.isfinite(fee) or fee < 0:
            raise CarryoverAnalysisError(
                f"fill at {stamp} must have a non-negative finite fee"
            )
        normalised.append(
            {
                "timestamp": stamp,
                "asset_id": str(asset),
                "side": side,
                "quantity": quantity,
                "fill_price": fill_price,
                "fee": fee,
            }
        )

    # Archive order is authoritative for same-day fills; only out-of-order
    # timestamps are stably sorted, which keeps equal-date order intact.
    if any(
        normalised[index]["timestamp"] > normalised[index + 1]["timestamp"]
        for index in range(len(normalised) - 1)
    ):
        normalised.sort(key=lambda item: item["timestamp"])
    return normalised


def _close_trade(case_id: str, state: _TradeState) -> ClosedTrade:
    buy_notional = state.buy_notional
    sell_notional = state.sell_notional
    fees = state.buy_fees + state.sell_fees
    cost_basis = buy_notional + state.buy_fees
    proceeds = sell_notional - state.sell_fees
    net_pnl = proceeds - cost_basis
    return_fraction = None if cost_basis <= 0 else net_pnl / cost_basis
    return ClosedTrade(
        case_id=case_id,
        asset_id=state.asset_id,
        direction="long",
        start_date=state.start_date.date().isoformat(),
        end_date=state.last_fill_date.date().isoformat(),
        quantity=state.total_bought,
        average_buy_price=(
            None if state.total_bought <= 0 else buy_notional / state.total_bought
        ),
        average_sell_price=(
            None if state.total_sold <= 0 else sell_notional / state.total_sold
        ),
        buy_notional=buy_notional,
        sell_notional=sell_notional,
        fees=fees,
        cost_basis=cost_basis,
        proceeds=proceeds,
        net_pnl=net_pnl,
        return_fraction=return_fraction,
        holding_days=(state.last_fill_date - state.start_date).days,
        fill_count=state.fill_count,
    )


def _trade_pnl(
    fills: pd.DataFrame | Sequence[Any],
    *,
    case_id: str = "",
) -> TradePnlResult:
    states: dict[str, _TradeState] = {}
    trades: list[ClosedTrade] = []
    unpaired = 0
    notes: list[str] = []

    for record in _fill_records(fills):
        stamp: pd.Timestamp = record["timestamp"]
        asset: str = record["asset_id"]
        side: str = record["side"]
        quantity: float = record["quantity"]
        fill_price: float = record["fill_price"]
        fee: float = record["fee"]
        state = states.get(asset)

        if side == "buy":
            if state is None:
                state = _TradeState(
                    asset_id=asset,
                    start_date=stamp,
                    last_fill_date=stamp,
                    quantity=0.0,
                    total_bought=0.0,
                    total_sold=0.0,
                    buy_notional=0.0,
                    sell_notional=0.0,
                    buy_fees=0.0,
                    sell_fees=0.0,
                    fill_count=0,
                )
                states[asset] = state
            state.quantity += quantity
            state.total_bought += quantity
            state.buy_notional += fill_price * quantity
            state.buy_fees += fee
            state.last_fill_date = stamp
            state.fill_count += 1
            continue

        if state is None or state.quantity <= state.tolerance:
            unpaired += 1
            if len(notes) < 5:
                notes.append(
                    f"Sell without a recorded opening buy for {asset} at "
                    f"{stamp.date().isoformat()}; no trade P&L invented."
                )
            continue

        remaining = state.quantity - quantity
        if remaining < -state.tolerance:
            unpaired += 1
            if len(notes) < 5:
                notes.append(
                    f"Sell exceeds the recorded position for {asset} at "
                    f"{stamp.date().isoformat()}; trade P&L omitted."
                )
            del states[asset]
            continue

        state.quantity = 0.0 if remaining <= state.tolerance else remaining
        state.total_sold += quantity
        state.sell_notional += fill_price * quantity
        state.sell_fees += fee
        state.last_fill_date = stamp
        state.fill_count += 1
        if state.quantity == 0.0:
            trades.append(_close_trade(case_id, state))
            del states[asset]

    open_positions: list[OpenPosition] = []
    for state in sorted(
        states.values(), key=lambda item: (item.start_date, item.asset_id)
    ):
        open_positions.append(
            OpenPosition(
                case_id=case_id,
                asset_id=state.asset_id,
                start_date=state.start_date.date().isoformat(),
                last_fill_date=state.last_fill_date.date().isoformat(),
                quantity=state.quantity,
                cost_basis=state.buy_notional + state.buy_fees,
                fill_count=state.fill_count,
            )
        )
    if open_positions and len(notes) < 5:
        notes.append(
            "Open positions remain at the last archived fill; no realised "
            "P&L or synthetic exit is reported for them."
        )
    trades.sort(key=lambda trade: trade.end_date)
    return TradePnlResult(
        trades=tuple(trades),
        open_positions=tuple(open_positions),
        unpaired_fill_count=unpaired,
        notes=tuple(notes),
    )


def closed_trade_pnl(
    fills: pd.DataFrame | Sequence[Any],
    *,
    case_id: str = "",
) -> TradePnlResult:
    """Return fee-net P&L for positions actually closed by recorded fills."""

    return _trade_pnl(fills, case_id=case_id)


# ---------------------------------------------------------------------------
# FFN summary
# ---------------------------------------------------------------------------


def _decode_metrics(row: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if row is None:
        return {}
    raw = row.get("metrics_json")
    if isinstance(raw, Mapping):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            decoded = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return decoded if isinstance(decoded, Mapping) else {}
    return {}


def _finite_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _stored_value(
    row: Mapping[str, Any] | None, metrics: Mapping[str, Any], *keys: str
) -> float | None:
    for key in keys:
        if row is not None and key in row:
            value = _finite_number(row.get(key))
            if value is not None:
                return value
        if key in metrics:
            value = _finite_number(metrics.get(key))
            if value is not None:
                return value
    return None


def _derived_ffn(performance: pd.Series) -> dict[str, float]:
    if len(performance) < 2:
        return {}
    try:
        stats = raw_ffn_stats(performance)
    except Exception:  # FFN rejects some very short/degenerate series
        return {}
    keys = {
        "total_return": ("total_return",),
        "cagr": ("cagr",),
        "max_drawdown": ("max_drawdown",),
        "volatility": ("daily_vol",),
        "daily_sharpe": ("daily_sharpe",),
        "daily_sortino": ("daily_sortino",),
        "calmar": ("calmar",),
        "best_month": ("best_month",),
        "worst_month": ("worst_month",),
        "best_year": ("best_year",),
        "worst_year": ("worst_year",),
        "avg_drawdown": ("avg_drawdown",),
        "avg_drawdown_days": ("avg_drawdown_days",),
        "winning_year_fraction": ("win_year_perc",),
    }
    derived: dict[str, float] = {}
    for field, stat_keys in keys.items():
        for stat_key in stat_keys:
            value = stat_value(stats, stat_key)
            if math.isfinite(value):
                derived[field] = float(value)
                break
    return derived


def _ffn_summary(
    performance: pd.Series,
    *,
    case_id: str,
    case_row: Mapping[str, Any] | None,
    start_date: str | None,
    end_date: str | None,
) -> FfnSummary:
    metrics = _decode_metrics(case_row)
    stored: dict[str, float | None] = {
        "total_return": _stored_value(case_row, metrics, "total_return"),
        "cagr": _stored_value(case_row, metrics, "cagr"),
        "max_drawdown": _stored_value(case_row, metrics, "max_drawdown"),
        "volatility": _stored_value(case_row, metrics, "volatility", "daily_vol"),
        "daily_sharpe": _stored_value(case_row, metrics, "daily_sharpe", "sharpe"),
        "daily_sortino": _stored_value(case_row, metrics, "daily_sortino", "sortino"),
        "calmar": _stored_value(case_row, metrics, "calmar"),
        "best_month": _stored_value(case_row, metrics, "best_month"),
        "worst_month": _stored_value(case_row, metrics, "worst_month"),
        "best_year": _stored_value(case_row, metrics, "best_year"),
        "worst_year": _stored_value(case_row, metrics, "worst_year"),
        "avg_drawdown": _stored_value(case_row, metrics, "avg_drawdown"),
        "avg_drawdown_days": _stored_value(
            case_row, metrics, "avg_drawdown_days"
        ),
        "winning_year_fraction": _stored_value(
            case_row, metrics, "winning_year_fraction", "win_year_perc"
        ),
    }
    derived_values: dict[str, float] = {}
    if any(value is None for value in stored.values()):
        derived_values = _derived_ffn(performance)
    derived_fields: list[str] = []
    values: dict[str, float | None] = {}
    for field, stored_value in stored.items():
        if stored_value is not None:
            values[field] = stored_value
        elif field in derived_values:
            values[field] = derived_values[field]
            derived_fields.append(field)
        else:
            values[field] = None
    metric_basis = None
    if case_row is not None and case_row.get("metric_basis") is not None:
        metric_basis = str(case_row.get("metric_basis"))
    return FfnSummary(
        case_id=case_id,
        start_date=start_date,
        end_date=end_date,
        metric_basis=metric_basis,
        derived_fields=tuple(derived_fields),
        **values,
    )


def ffn_summary(
    performance_index: pd.Series,
    *,
    case_id: str = "",
    case_row: Mapping[str, Any] | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> FfnSummary:
    """Return stored FFN comparison values, deriving only absent fields."""

    if not isinstance(performance_index, pd.Series) or performance_index.empty:
        raise CarryoverAnalysisError("performance_index must be a non-empty Series")
    perf = _numeric(performance_index, "performance_index")
    perf.index = _as_datetime_index(perf.index)
    perf = perf.sort_index(kind="stable")
    if perf.index.has_duplicates:
        raise CarryoverAnalysisError(
            "performance_index contains duplicate timestamps"
        )
    if (perf <= 0).any():
        raise CarryoverAnalysisError("performance_index must be positive")
    return _ffn_summary(
        perf,
        case_id=case_id,
        case_row=case_row,
        start_date=start_date,
        end_date=end_date,
    )


def ffn_comparison(
    analyses: Mapping[str, CaseAnalysis],
) -> pd.DataFrame:
    """Return one row per case with the selected FFN comparison fields."""

    rows: list[dict[str, Any]] = []
    for case_id, analysis in analyses.items():
        summary = analysis.ffn
        row: dict[str, Any] = {"case_id": case_id}
        for field in FFN_COMPARISON_FIELDS:
            row[field] = getattr(summary, field)
        rows.append(row)
    return pd.DataFrame(rows, columns=["case_id", *FFN_COMPARISON_FIELDS])


# ---------------------------------------------------------------------------
# Case assembly
# ---------------------------------------------------------------------------


def _date_string(value: pd.Timestamp | None) -> str | None:
    return None if value is None else value.date().isoformat()


def _notes_for(
    *,
    equity: _EquityFrame,
    monthly: pd.DataFrame,
    annual: pd.DataFrame,
    trade: TradePnlResult,
    ffn: FfnSummary,
    stored_max_drawdown: float | None,
    max_drawdown: float,
) -> tuple[str, ...]:
    notes: list[str] = []
    if equity.prestart_index is None:
        notes.append(
            "No pre-start anchor row; cumulative return and MDD start at the "
            "first archived observation."
        )
    if equity.missing_flow_count:
        notes.append(
            f"{equity.missing_flow_count} equity rows had no external_flow "
            "value; they are treated as zero exactly as archived."
        )
    partial_months = [
        str(row["period"]) for _, row in monthly.iterrows() if bool(row["partial"])
    ]
    if partial_months:
        notes.append("Partial month(s): " + ", ".join(partial_months) + ".")
    partial_years = [
        str(int(row["year"])) for _, row in annual.iterrows() if bool(row["partial"])
    ]
    if partial_years:
        notes.append("Partial year(s): " + ", ".join(partial_years) + ".")
    if not monthly.empty:
        active = _active_positions(equity)
        frame = equity.frame
        expected = (
            float(frame["nav"].iloc[-1])
            - float(frame["nav"].iloc[0])
            - float(frame["external_flow"].iloc[1:].sum())
        )
        difference = float(monthly["net_pnl"].sum()) - expected
        if not math.isclose(
            difference, 0.0, rel_tol=_AMOUNT_REL_TOL, abs_tol=_AMOUNT_ABS_TOL
        ):
            notes.append(
                "Monthly net P&L does not reconcile to the NAV/flow total "
                f"within tolerance (difference {difference:.6f})."
            )
        if active.size and len(equity.frame) >= 2:
            compounded = float(
                np.prod(1.0 + monthly["return_fraction"].to_numpy(dtype=float))
                - 1.0
            )
            total = (
                float(equity.frame["performance_index"].iloc[-1])
                / float(equity.frame["performance_index"].iloc[0])
                - 1.0
            )
            if not math.isclose(
                compounded, total, rel_tol=_RETURN_TOL, abs_tol=1e-12
            ):
                notes.append(
                    "Monthly returns do not compound to the stored "
                    "performance-index total within tolerance."
                )
    if stored_max_drawdown is not None and not math.isclose(
        stored_max_drawdown, max_drawdown, rel_tol=1e-9, abs_tol=1e-9
    ):
        notes.append(
            "Stored FFN max_drawdown differs from the canonical daily "
            "drawdown trough; the chart uses the stored performance index."
        )
    if ffn.derived_fields:
        notes.append(
            "FFN fields derived host-side from the stored performance index: "
            + ", ".join(ffn.derived_fields)
            + "."
        )
    notes.extend(trade.notes)
    if trade.unpaired_fill_count:
        notes.append(
            f"{trade.unpaired_fill_count} fill(s) could not be paired with a "
            "recorded opening buy; no trade P&L was invented for them."
        )
    if monthly.empty:
        notes.append("No active monthly observations are available.")
    return tuple(notes)


def analyze_frames(
    case_id: str,
    equity: pd.DataFrame | Sequence[Any],
    fills: pd.DataFrame | Sequence[Any] = (),
    *,
    case_row: Mapping[str, Any] | None = None,
    prestart_timestamp: str | pd.Timestamp | None = None,
) -> CaseAnalysis:
    """Analyse already-archived rows (or the same columns from a Runtime result).

    ``equity`` accepts the reader's ``EquityRow`` sequence or a frame with a
    DatetimeIndex/``timestamp`` column and ``nav`` or ``equity`` plus
    ``performance_index``.  ``fills`` accepts the reader's ``FillRow``
    sequence or a frame with ``timestamp``, ``asset_id``/``symbol``, ``side``,
    ``quantity``, ``fill_price`` and ``fee``.  No value is persisted.
    """

    equity_frame = _equity_frame(equity, prestart_timestamp=prestart_timestamp)
    daily = _daily_frame(equity_frame)
    monthly = _monthly_frame(equity_frame)
    annual = _annual_frame(equity_frame)
    trade = _trade_pnl(fills, case_id=case_id)

    active = _active_positions(equity_frame)
    frame = equity_frame.frame
    if active.size:
        start_stamp = frame.index[int(active[0])]
        end_stamp = frame.index[int(active[-1])]
    else:
        start_stamp = None
        end_stamp = None
    start_date = _date_string(start_stamp)
    end_date = _date_string(end_stamp)
    prestart_date = (
        _date_string(frame.index[equity_frame.prestart_index])
        if equity_frame.prestart_index is not None
        else None
    )

    max_drawdown = float(daily["drawdown_pct"].min() / 100.0)
    if max_drawdown < 0.0:
        trough_position = int(
            daily["drawdown_pct"].to_numpy(dtype=float).argmin()
        )
        max_drawdown_date = daily.index[trough_position].date().isoformat()
    else:
        max_drawdown_date = None

    summary = _ffn_summary(
        frame["performance_index"],
        case_id=case_id,
        case_row=case_row,
        start_date=start_date,
        end_date=end_date,
    )
    stored_max_drawdown = None
    if case_row is not None:
        stored_max_drawdown = _finite_number(case_row.get("max_drawdown"))
    notes = _notes_for(
        equity=equity_frame,
        monthly=monthly,
        annual=annual,
        trade=trade,
        ffn=summary,
        stored_max_drawdown=stored_max_drawdown,
        max_drawdown=max_drawdown,
    )
    return CaseAnalysis(
        case_id=case_id,
        start_date=start_date,
        end_date=end_date,
        prestart_date=prestart_date,
        observation_count=int(active.size),
        daily=daily,
        monthly=monthly,
        annual=annual,
        closed_trades=trade.trades,
        open_positions=trade.open_positions,
        ffn=summary,
        max_drawdown=max_drawdown,
        max_drawdown_date=max_drawdown_date,
        notes=notes,
    )


def _legacy_metrics_row(
    reader: ArchiveReader, case_id: str
) -> dict[str, Any]:
    """Read one legacy ``performance_metrics`` row when that table exists.

    Canonical v3 keeps these values on ``cases``; the legacy v1 physical
    archive stores them in a separate table.  Only an explicit allow-list of
    read-only columns is selected and the case key is parameterised.
    """

    if reader.layout().version == 3:
        return {}
    table_rows = reader.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' "
        "AND name = 'performance_metrics'"
    )
    if not table_rows:
        return {}
    allowed = (
        "case_id",
        "total_return",
        "cagr",
        "max_drawdown",
        "sharpe",
        "volatility",
        "calmar",
        "sortino",
    )
    available = {
        str(row[1]) for row in reader.execute('PRAGMA table_info("performance_metrics")')
    }
    columns = [name for name in allowed if name in available]
    if "case_id" not in columns:
        return {}
    sql = (
        "SELECT "
        + ", ".join(f'"{name}"' for name in columns)
        + " FROM performance_metrics WHERE case_id = ?"
    )
    rows = reader.execute(sql, (case_id,))
    if not rows:
        return {}
    return dict(zip(columns, rows[0]))


def analyze_case(
    reader: ArchiveReader | sqlite3.Connection, case_id: str
) -> CaseAnalysis:
    """Analyse one case from an open canonical/legacy archive connection.

    ``reader`` may be an :class:`ArchiveReader` or an already-open read-only
    ``sqlite3.Connection``; the caller keeps ownership either way.
    """

    if isinstance(reader, sqlite3.Connection):
        reader = ArchiveReader(reader)
    if not isinstance(reader, ArchiveReader):
        raise TypeError("analyze_case requires an ArchiveReader or connection")
    case_id = str(case_id)
    case_row = reader.case(case_id)
    stored = _legacy_metrics_row(reader, case_id)
    if stored:
        merged = dict(case_row) if case_row is not None else {}
        for key, value in stored.items():
            if key != "case_id":
                merged.setdefault(key, value)
        case_row = merged
    equity_rows = reader.equity(case_id)
    if not equity_rows:
        raise CarryoverAnalysisError(
            f"case {case_id!r} has no equity observations in this archive"
        )
    prestart = reader.prestart(case_id)
    prestart_timestamp = None if prestart is None else prestart.timestamp
    fills = reader.fills(case_id)
    return analyze_frames(
        case_id,
        equity_rows,
        fills,
        case_row=case_row,
        prestart_timestamp=prestart_timestamp,
    )


def analyze_cases(
    reader: ArchiveReader | sqlite3.Connection,
    case_ids: Sequence[str] | None = None,
) -> dict[str, CaseAnalysis]:
    """Analyse several cases in caller order (or every archived case)."""

    if isinstance(reader, sqlite3.Connection):
        reader = ArchiveReader(reader)
    if not isinstance(reader, ArchiveReader):
        raise TypeError("analyze_cases requires an ArchiveReader or connection")
    if case_ids is None:
        case_ids = [
            str(row["case_id"])
            for row in reader.cases()
            if isinstance(row, Mapping) and row.get("case_id") is not None
        ]
    result: dict[str, CaseAnalysis] = {}
    for case_id in case_ids:
        result[str(case_id)] = analyze_case(reader, str(case_id))
    return result
