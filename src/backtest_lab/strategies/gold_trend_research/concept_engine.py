"""Shared engine for the independent 2007-2026 concept study.

The module is intentionally self-contained: it does not import, subclass or
modify the archived ``r01``/factorial research code.  Every case runs through
the same :class:`backtest_lab.core.Runtime`, so fills, cash constraints, fees
and slippage are the production accounting path rather than a research copy.

Decision calendar
-----------------
``BH``
    Buy once at the first active close, target 100%, then hold.
``FIX``
    Rebalance to a fixed target (``0 <= target <= 1``) on the first active
    close and on the first active close of every later calendar month.
``TREND2``, ``TREND25``, ``CONTRA2``
    First active close of each calendar month.  The initial target is 60%.
    Thereafter::

        sampled_return = close / previous_decision_close - 1
        k = k_up if sampled_return >= 0 else k_down
        target = clip(previous_target + k * sampled_return, 0, 1)

    ``TREND2`` uses ``k_up = k_down = 2``, ``TREND25`` uses
    ``k_up = 2.5, k_down = 2`` and ``CONTRA2`` uses ``k_up = k_down = -2``.
    The previous *target* is updated, never the drifted actual weight.

The reference close is reset on every decision, including decisions that clip
the target at 0/1 and therefore produce no order.  The next decision is always
measured from the latest decision close.

Orders use the pre-trade NAV and the decision close; ``Runtime`` executes the
same-close fill, applies slippage/fees and constrains buys to available cash.

``calibrate`` finds a fixed target whose *actual daily mean exposure* matches a
requested exposure.  This is deliberately ex-post: it is a full-sample
matching device for comparison against a path-dependent strategy, not a
tradeable control.
"""
from __future__ import annotations

import math
from typing import Any, Callable

import pandas as pd

from backtest_lab.core import (
    Order,
    Runtime,
    RuntimeConfig,
    RuntimeObserver,
    StrategyContext,
)

INITIAL_CASH = 1_000_000.0
FEE_RATE = 0.00015
SLIPPAGE_BPS = 3.5
RUNTIME_CONFIG = RuntimeConfig(
    fee_rate=FEE_RATE,
    slippage_bps=SLIPPAGE_BPS,
    initial_performance=100.0,
    constrain_buys_to_cash=True,
)

TREND_INITIAL_TARGET = 0.6
BUY_AND_HOLD_TARGET = 1.0
DEFAULT_FIXED_TARGET = 0.8

KINDS = ("BH", "FIX", "TREND2", "CONTRA2", "TREND25")
_TREND_MULTIPLIERS = {
    "TREND2": (2.0, 2.0),
    "TREND25": (2.5, 2.0),
    "CONTRA2": (-2.0, -2.0),
}

POSITION_COLUMNS = (
    "timestamp",
    "price",
    "target_weight",
    "actual_weight",
    "cash",
    "quantity",
    "equity",
)
DECISION_COLUMNS = (
    "timestamp",
    "prior_ref_close",
    "close",
    "sampled_return",
    "previous_target",
    "new_target",
    "pretrade_weight",
    "trigger_type",
)
FILL_COLUMNS = (
    "timestamp",
    "side",
    "quantity",
    "reference_price",
    "fill_price",
    "notional",
    "fee",
    "slippage",
    "cost",
)

_CALIBRATION_XTOL = 1e-12
_CALIBRATION_RTOL = 1e-14


class _MonthlyTrend:
    """Momentum/contra monthly target updater."""

    def __init__(self, symbol: str, k_up: float, k_down: float) -> None:
        self.symbol = symbol
        self.k_up = float(k_up)
        self.k_down = float(k_down)
        self.target = TREND_INITIAL_TARGET
        self.decisions: list[dict[str, Any]] = []
        self._last_month: pd.Period | None = None
        self._reference_close: float | None = None

    def on_step(self, context: StrategyContext) -> list[Order]:
        timestamp = pd.Timestamp(context.timestamp)
        month = timestamp.to_period("M")
        if month == self._last_month:
            return []

        price = float(context.prices[self.symbol])
        nav = float(context.portfolio.value(context.prices))
        held = float(context.portfolio.quantity(self.symbol))
        pretrade_weight = held * price / nav if nav else 0.0
        previous_target = self.target
        prior_ref = self._reference_close

        if prior_ref is None:
            sampled_return = 0.0
            new_target = TREND_INITIAL_TARGET
            trigger_type = "initial"
        else:
            sampled_return = price / prior_ref - 1.0
            k = self.k_up if sampled_return >= 0.0 else self.k_down
            new_target = min(1.0, max(0.0, previous_target + k * sampled_return))
            trigger_type = "monthly"

        self.decisions.append(
            _decision_row(
                timestamp=timestamp,
                prior_ref_close=prior_ref,
                close=price,
                sampled_return=sampled_return,
                previous_target=previous_target,
                new_target=new_target,
                pretrade_weight=pretrade_weight,
                trigger_type=trigger_type,
            )
        )

        # Reset on every decision, including a clipped/no-fill decision.
        self._reference_close = price
        self._last_month = month
        self.target = new_target
        return _target_orders(self.symbol, new_target, nav, price, held)


class _FixedMonthly:
    """Monthly rebalanced fixed-weight control."""

    def __init__(self, symbol: str, target: float) -> None:
        self.symbol = symbol
        self.target = float(target)
        self.decisions: list[dict[str, Any]] = []
        self._last_month: pd.Period | None = None
        self._reference_close: float | None = None

    def on_step(self, context: StrategyContext) -> list[Order]:
        timestamp = pd.Timestamp(context.timestamp)
        month = timestamp.to_period("M")
        if month == self._last_month:
            return []

        price = float(context.prices[self.symbol])
        nav = float(context.portfolio.value(context.prices))
        held = float(context.portfolio.quantity(self.symbol))
        pretrade_weight = held * price / nav if nav else 0.0
        prior_ref = self._reference_close
        sampled_return = 0.0 if prior_ref is None else price / prior_ref - 1.0
        trigger_type = "initial" if prior_ref is None else "monthly"

        self.decisions.append(
            _decision_row(
                timestamp=timestamp,
                prior_ref_close=prior_ref,
                close=price,
                sampled_return=sampled_return,
                previous_target=self.target,
                new_target=self.target,
                pretrade_weight=pretrade_weight,
                trigger_type=trigger_type,
            )
        )

        # The fixed target does not depend on the sample, but the reference is
        # still reset so the audit is identical to the adaptive calendars.
        self._reference_close = price
        self._last_month = month
        return _target_orders(self.symbol, self.target, nav, price, held)


class _BuyAndHold:
    """Buy once at the first active close and hold 100%."""

    def __init__(self, symbol: str) -> None:
        self.symbol = symbol
        self.target = BUY_AND_HOLD_TARGET
        self.decisions: list[dict[str, Any]] = []
        self._done = False

    def on_step(self, context: StrategyContext) -> list[Order]:
        if self._done:
            return []
        self._done = True

        timestamp = pd.Timestamp(context.timestamp)
        price = float(context.prices[self.symbol])
        nav = float(context.portfolio.value(context.prices))
        held = float(context.portfolio.quantity(self.symbol))
        pretrade_weight = held * price / nav if nav else 0.0

        self.decisions.append(
            _decision_row(
                timestamp=timestamp,
                prior_ref_close=None,
                close=price,
                sampled_return=0.0,
                previous_target=BUY_AND_HOLD_TARGET,
                new_target=BUY_AND_HOLD_TARGET,
                pretrade_weight=pretrade_weight,
                trigger_type="initial",
            )
        )
        return _target_orders(
            self.symbol, BUY_AND_HOLD_TARGET, nav, price, held
        )


def _decision_row(
    *,
    timestamp: pd.Timestamp,
    prior_ref_close: float | None,
    close: float,
    sampled_return: float,
    previous_target: float,
    new_target: float,
    pretrade_weight: float,
    trigger_type: str,
) -> dict[str, Any]:
    return {
        "timestamp": timestamp,
        "prior_ref_close": prior_ref_close,
        "close": close,
        "sampled_return": sampled_return,
        "previous_target": previous_target,
        "new_target": new_target,
        "pretrade_weight": pretrade_weight,
        "trigger_type": trigger_type,
    }


def _target_orders(
    symbol: str,
    target: float,
    nav: float,
    price: float,
    held: float,
) -> list[Order]:
    target_quantity = target * nav / price
    delta = target_quantity - held
    if abs(delta) <= 1e-9:
        return []
    return [Order(symbol, "buy" if delta > 0 else "sell", abs(delta))]


def _normalize_kind(kind: str) -> str:
    normalized = str(kind).strip().upper()
    if normalized not in KINDS:
        raise ValueError(
            f"Unsupported case kind {kind!r}; expected one of {', '.join(KINDS)}."
        )
    return normalized


def _normalize_fixed_target(fixed_target: float | None) -> float:
    if fixed_target is None:
        return DEFAULT_FIXED_TARGET
    target = float(fixed_target)
    if not math.isfinite(target) or not 0.0 <= target <= 1.0:
        raise ValueError("fixed_target must be a finite value in [0, 1].")
    return target


def _normalize_close(symbol: str, close_series: Any) -> pd.Series:
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("symbol must be a non-empty string.")
    if isinstance(close_series, pd.DataFrame):
        if close_series.shape[1] != 1:
            raise ValueError("close_series must contain exactly one column.")
        close_series = close_series.iloc[:, 0]
    if not isinstance(close_series, pd.Series):
        close_series = pd.Series(close_series)
    if close_series.empty:
        raise ValueError("close_series must not be empty.")

    index = pd.to_datetime(close_series.index)
    values = pd.to_numeric(close_series, errors="raise").to_numpy(dtype=float)
    close = pd.Series(values, index=index, name=symbol).sort_index()
    if close.index.has_duplicates:
        raise ValueError("close_series index must not contain duplicates.")
    if close.isna().any():
        raise ValueError("close_series must not contain missing values.")
    if not close.map(math.isfinite).all():
        raise ValueError("close_series must contain only finite values.")
    if (close <= 0.0).any():
        raise ValueError("close_series must contain strictly positive prices.")
    return close


def _make_strategy(kind: str, symbol: str, fixed_target: float | None):
    if kind == "BH":
        return _BuyAndHold(symbol)
    if kind == "FIX":
        return _FixedMonthly(symbol, _normalize_fixed_target(fixed_target))
    k_up, k_down = _TREND_MULTIPLIERS[kind]
    return _MonthlyTrend(symbol, k_up, k_down)


def _decisions_frame(decisions: list[dict[str, Any]]) -> pd.DataFrame:
    frame = pd.DataFrame(decisions, columns=DECISION_COLUMNS)
    if not frame.empty:
        frame["timestamp"] = pd.to_datetime(frame["timestamp"])
    return frame


def _fills_frame(result) -> pd.DataFrame:
    rows: list[dict[str, Any]] = []
    for fill in result.fills:
        notional = float(fill.fill_price) * float(fill.quantity)
        slippage = (
            abs(float(fill.fill_price) - float(fill.reference_price))
            * float(fill.quantity)
        )
        rows.append(
            {
                "timestamp": pd.Timestamp(fill.timestamp),
                "side": str(fill.side),
                "quantity": float(fill.quantity),
                "reference_price": float(fill.reference_price),
                "fill_price": float(fill.fill_price),
                "notional": notional,
                "fee": float(fill.fee),
                "slippage": slippage,
                "cost": float(fill.fee) + slippage,
            }
        )
    return pd.DataFrame(rows, columns=FILL_COLUMNS)


def _positions_frame(
    symbol: str,
    close: pd.Series,
    result,
    decisions: pd.DataFrame,
) -> pd.DataFrame:
    """Replay every fill against the Runtime equity and audit reconciliation."""
    fills_by_timestamp: dict[pd.Timestamp, list] = {}
    for fill in result.fills:
        fills_by_timestamp.setdefault(pd.Timestamp(fill.timestamp), []).append(fill)

    target_by_timestamp = {
        pd.Timestamp(row.timestamp): float(row.new_target)
        for row in decisions.itertuples(index=False)
    }

    cash = INITIAL_CASH
    quantity = 0.0
    target = 0.0
    rows: list[dict[str, Any]] = []

    for timestamp, price_value in close.items():
        timestamp = pd.Timestamp(timestamp)
        price = float(price_value)

        for fill in fills_by_timestamp.get(timestamp, []):
            notional = float(fill.fill_price) * float(fill.quantity)
            if fill.side == "buy":
                cash -= notional + float(fill.fee)
                quantity += float(fill.quantity)
            else:
                cash += notional - float(fill.fee)
                quantity -= float(fill.quantity)

        if timestamp in target_by_timestamp:
            target = target_by_timestamp[timestamp]

        equity = float(result.equity.loc[timestamp])
        asset_value = quantity * price
        reconciled = cash + asset_value
        if not math.isclose(reconciled, equity, rel_tol=1e-12, abs_tol=1e-6):
            raise RuntimeError(
                f"{symbol}: cash + position does not reconcile to Runtime "
                f"equity at {timestamp}: {reconciled!r} != {equity!r}."
            )

        rows.append(
            {
                "timestamp": timestamp,
                "price": price,
                "target_weight": target,
                "actual_weight": asset_value / equity,
                "cash": cash,
                "quantity": quantity,
                "equity": equity,
            }
        )

    if not math.isclose(
        cash, float(result.portfolio.cash), rel_tol=1e-12, abs_tol=1e-6
    ):
        raise RuntimeError(
            f"{symbol}: replayed cash {cash!r} does not match Runtime cash "
            f"{result.portfolio.cash!r}."
        )
    if not math.isclose(
        quantity,
        float(result.portfolio.quantity(symbol)),
        rel_tol=1e-12,
        abs_tol=1e-9,
    ):
        raise RuntimeError(
            f"{symbol}: replayed quantity {quantity!r} does not match Runtime "
            f"quantity {result.portfolio.quantity(symbol)!r}."
        )

    return pd.DataFrame(rows, columns=POSITION_COLUMNS)


def run_case(
    symbol: str,
    close_series: Any,
    kind: str,
    fixed_target: float | None = None,
    observer: RuntimeObserver | None = None,
    observer_factory: Callable[[str, Any], RuntimeObserver | None] | None = None,
) -> dict[str, Any]:
    """Run one concept-study case through the production Runtime.

    Returns a mapping with ``result`` (Runtime ``BacktestResult``),
    ``positions``, ``decisions`` and ``fills`` DataFrames.  The runner is
    responsible for adding case identifiers to the frames.

    ``observer`` is forwarded verbatim to :meth:`Runtime.run`.
    ``observer_factory`` receives ``(symbol, strategy)`` after the exact
    strategy instance is built and must return the callback for that run; the
    writer uses the strategy handle to stream the decisions it owns.  The
    strategy, costs, fills and FFN inputs are unchanged whether or not a
    callback is supplied.  Calibration trial runs never receive a callback.
    """
    if observer is not None and observer_factory is not None:
        raise ValueError("Pass either observer or observer_factory, not both.")
    normalized_kind = _normalize_kind(kind)
    close = _normalize_close(symbol, close_series)
    strategy = _make_strategy(normalized_kind, symbol, fixed_target)
    prices = close.rename(symbol).to_frame()
    if observer_factory is not None:
        observer = observer_factory(symbol, strategy)

    result = Runtime(strategy, INITIAL_CASH, RUNTIME_CONFIG).run(
        prices, observer=observer
    )
    decisions = _decisions_frame(strategy.decisions)
    positions = _positions_frame(symbol, close, result, decisions)
    fills = _fills_frame(result)

    return {
        "result": result,
        "positions": positions,
        "decisions": decisions,
        "fills": fills,
    }


def _bisect_fixed_target(exposure, desired: float) -> float:
    lower = 0.0
    upper = 1.0
    for _ in range(80):
        midpoint = 0.5 * (lower + upper)
        if exposure(midpoint) < desired:
            lower = midpoint
        else:
            upper = midpoint
        if upper - lower <= _CALIBRATION_XTOL:
            break
    return 0.5 * (lower + upper)


def calibrate(
    symbol: str,
    close_series: Any,
    desired_exposure: float,
) -> dict[str, float]:
    """Bisect a fixed monthly target to match mean actual daily exposure.

    The objective is the arithmetic mean of ``positions['actual_weight']``
    produced by the Runtime for ``kind='FIX'`` with the same costs.  Brent's
    method is used on the monotone exposure/target curve; endpoint cases are
    handled without a root search.  ``target=0`` is the only exact no-trade
    endpoint and is returned directly when the request is at or below zero.
    """
    close = _normalize_close(symbol, close_series)
    desired = float(desired_exposure)
    if not math.isfinite(desired):
        raise ValueError("desired_exposure must be finite.")

    cache: dict[float, float] = {}

    def exposure(target: float) -> float:
        key = float(target)
        if key not in cache:
            positions = run_case(
                symbol, close, "FIX", fixed_target=key
            )["positions"]
            cache[key] = float(positions["actual_weight"].mean())
        return cache[key]

    lower_exposure = exposure(0.0)
    if desired <= lower_exposure:
        return {
            "target": 0.0,
            "achieved": lower_exposure,
            "difference": lower_exposure - desired,
        }

    upper_exposure = exposure(1.0)
    if desired >= upper_exposure:
        return {
            "target": 1.0,
            "achieved": upper_exposure,
            "difference": upper_exposure - desired,
        }

    from scipy.optimize import brentq

    try:
        target = float(
            brentq(
                lambda value: exposure(value) - desired,
                0.0,
                1.0,
                xtol=_CALIBRATION_XTOL,
                rtol=_CALIBRATION_RTOL,
                maxiter=200,
            )
        )
    except (ValueError, RuntimeError):
        target = _bisect_fixed_target(lambda value: exposure(value), desired)

    achieved = exposure(target)
    return {
        "target": target,
        "achieved": achieved,
        "difference": achieved - desired,
    }
