"""Gold Trend Research r02: fixed-order-unit 3LB pyramiding (research engine).

This module implements the r02 transaction rules from
``doc/strategies/20261202-gold-trend-research-r02.md`` on top of the shared
Runtime/Portfolio accounting path:

* ``PYRAMID``: confirmed 3-line-break blocks only.  A no-position up block is
  the first entry; an up block while holding is an additional buy; the first
  down block after an up phase is the exit; later down blocks are additional
  sells.  The order unit is fixed once at ``initial_cash * order_ratio`` and
  is never recalculated from NAV, cash or holdings.  Confirmed signals execute
  at the next trading day's close.  Quantities are integers and are limited by
  the order budget, available cash (costs included) and current holdings.
  Decision rows use the judgment/signal close for ``timestamp`` and keep the
  next-session fill separately in ``execution_date``; no-fill judgments are
  retained, and a confirmed final block with no next session is stored as
  ``execution_status='pending'`` with a null execution date.
* ``SMA50``: prior completed 50-day SMA deviation, ``D = 100 * (close / SMA50
  - 1)``.  Warm-up is allowed and execution is at the next close.  A new
  non-positive deviation or its first positive recovery buys one entry unit;
  a positive deviation above its prior value buys one buy unit (or one entry
  unit when flat); a lower deviation sells two sell units regardless of sign.
  Equal or invalid deviations hold.  ``U = initial_cash * order_ratio`` is
  fixed, there is no forced liquidation, and the final signal remains pending.
  Decisions carry both deviations, their delta, order intent, fixed budget,
  quantity, pre-trade state and execution prices.  The replay frame is exposed
  in memory but no indicator values are persisted.
* ``TREND25``: r01 carry-over Trend 2.5 monthly target update (k_up=2.5,
  k_down=2.0, initial target 0.60) with integer order quantities.
* ``BH``: integer Buy & Hold.

Costs
-----
The single research parameter is ``TRANSACTION_COST_RATE = 0.0005`` per side
(the r01 carry-over EX-05 contract: fee 0.015% + slippage 0.035%).  It is
mapped once into ``RuntimeConfig`` through :func:`runtime_config`; fee and
slippage are not additionally applied by the strategy.

Limitation (unresolved, deliberately not claimed)
--------------------------------------------------
The integer quantity is an integer number of *adjusted-close research units*.
It is not a broker-tradable share count: adjusted historical prices and real
share lots do not reconcile.  Real-data execution is therefore out of scope
and must stay fail-closed outside this module.  The regression tests use
synthetic fixtures only; this module never fetches market data.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

import pandas as pd

from backtest_lab.core import (
    BacktestResult,
    Order,
    PortfolioSnapshot,
    Runtime,
    RuntimeConfig,
    RuntimeObserver,
    StrategyContext,
)
from backtest_lab.strategies.multi_asset_weekly_sma.line_break import (
    DEFAULT_REVERSAL_LINES,
    daily_line_break_signals,
)
from .concept_engine import (
    DECISION_COLUMNS,
    FILL_COLUMNS,
    INITIAL_CASH,
    POSITION_COLUMNS,
    TREND_INITIAL_TARGET,
    _MonthlyTrend,
    _normalize_close,
)
from .indicator_methods import INDICATOR_SMA50_DEVIATION, build_indicator_series

STRATEGY_ID = "gold_trend_research"
REVISION = "r02"

TRANSACTION_COST_RATE = 0.0005
EX05_FEE_RATE = 0.00015
EX05_SLIPPAGE_BPS = 3.5
_FEE_SHARE = EX05_FEE_RATE / TRANSACTION_COST_RATE
_SLIPPAGE_SHARE = (EX05_SLIPPAGE_BPS / 10_000.0) / TRANSACTION_COST_RATE

TREND25_K_UP = 2.5
TREND25_K_DOWN = 2.0

KINDS = ("BH", "TREND25", "PYRAMID", "SMA50")
CASE_LABELS = {
    "BH": "Buy & Hold",
    "TREND25": "Trend 2.5",
    "PYRAMID": "3LB Pyramiding",
    "SMA50": "SMA50 Deviation Pyramiding",
}

PYRAMID_COLUMNS = (
    "timestamp",
    "signal_date",
    "execution_date",
    "execution_status",
    "reference_close",
    "execution_reference_close",
    "direction",
    "line_formed",
    "reversal",
    "block",
    "order_type",
    "requested_budget",
    "quantity",
    "pretrade_quantity",
    "pretrade_cash",
    "order_unit",
)

SMA50_COLUMNS = (
    "timestamp",
    "signal_date",
    "execution_date",
    "execution_status",
    "reference_close",
    "execution_reference_close",
    "deviation",
    "previous_deviation",
    "delta",
    "order_type",
    "requested_budget",
    "quantity",
    "pretrade_quantity",
    "pretrade_cash",
    "order_unit",
)

PARAM_NAMES = (
    "order_ratio",
    "entry_multiplier",
    "buy_multiplier",
    "exit_multiplier",
    "sell_multiplier",
)


def runtime_config(transaction_cost_rate: float = TRANSACTION_COST_RATE) -> RuntimeConfig:
    """Map the single per-side research cost into the existing Runtime knobs.

    The EX-05 split is preserved at 0.015% fee / 3.5 bps slippage when the rate
    is 5 bps.  For other rates the same 30/70 split is used deterministically.
    Both legs are applied once by Runtime; the strategy adds no cost.
    """
    rate = float(transaction_cost_rate)
    if not math.isfinite(rate) or rate < 0.0:
        raise ValueError("transaction_cost_rate must be finite and non-negative")
    if math.isclose(rate, TRANSACTION_COST_RATE, rel_tol=0.0, abs_tol=1e-15):
        return RuntimeConfig(
            fee_rate=EX05_FEE_RATE,
            slippage_bps=EX05_SLIPPAGE_BPS,
            initial_performance=100.0,
            constrain_buys_to_cash=True,
        )
    return RuntimeConfig(
        fee_rate=rate * _FEE_SHARE,
        slippage_bps=rate * 10_000.0 * _SLIPPAGE_SHARE,
        initial_performance=100.0,
        constrain_buys_to_cash=True,
    )


RUNTIME_CONFIG = runtime_config()


@dataclass(frozen=True)
class PyramidParams:
    """The five independently tunable r02 order-sizing variables."""

    order_ratio: float = 0.10
    entry_multiplier: float = 1.0
    buy_multiplier: float = 1.2
    exit_multiplier: float = 2.0
    sell_multiplier: float = 2.0

    def __post_init__(self) -> None:
        values = {name: getattr(self, name) for name in PARAM_NAMES}
        for name, value in values.items():
            if not math.isfinite(float(value)) or float(value) < 0.0:
                raise ValueError(f"{name} must be finite and non-negative")
        if not 0.0 < float(self.order_ratio) <= 1.0:
            raise ValueError("order_ratio must be in (0, 1]")

    def as_dict(self) -> dict[str, float]:
        return {name: float(getattr(self, name)) for name in PARAM_NAMES}


DEFAULT_PYRAMID_PARAMS = PyramidParams().as_dict()
DEFAULT_SMA50_PARAMS = PyramidParams(
    entry_multiplier=1.0,
    buy_multiplier=1.0,
    sell_multiplier=2.0,
).as_dict()


def pyramid_params(**overrides: float) -> dict[str, float]:
    """Return validated PYRAMID parameters with optional overrides."""
    unknown = sorted(set(overrides) - set(PARAM_NAMES))
    if unknown:
        raise ValueError(f"Unknown PYRAMID parameter(s): {', '.join(unknown)}")
    base = PyramidParams().as_dict()
    base.update({name: float(value) for name, value in overrides.items()})
    return PyramidParams(**base).as_dict()


def _normalize_kind(kind: str) -> str:
    normalized = str(kind).strip().upper()
    if normalized not in KINDS:
        raise ValueError(f"Unsupported r02 case kind {kind!r}; expected one of {', '.join(KINDS)}")
    return normalized


def _floor_quantity(value: float) -> int:
    if not math.isfinite(float(value)) or value <= 0.0:
        return 0
    return int(math.floor(float(value) + 1e-12))


def _affordable_quantity(cash: float, fill_price: float, fee_rate: float) -> int:
    """Largest integer quantity whose all-in buy cost fits available cash."""
    if cash <= 0.0 or fill_price <= 0.0:
        return 0
    per_share = fill_price * (1.0 + fee_rate)
    quantity = int(math.floor(cash / per_share + 1e-12))
    while quantity > 0 and quantity * per_share > cash + 1e-9:
        quantity -= 1
    return quantity


def _budget_quantity(budget: float, reference_price: float) -> int:
    """Largest integer quantity whose reference notional does not exceed budget."""
    if budget <= 0.0 or reference_price <= 0.0:
        return 0
    quantity = int(math.floor(budget / reference_price + 1e-12))
    while quantity > 0 and quantity * reference_price > budget + 1e-9:
        quantity -= 1
    return quantity


def _buy_quantity(
    budget: float,
    cash: float,
    reference_price: float,
    config: RuntimeConfig,
) -> int:
    fill_price = reference_price * (1.0 + config.slippage_bps / 10_000.0)
    return min(
        _budget_quantity(budget, reference_price),
        _affordable_quantity(cash, fill_price, config.fee_rate),
    )


def _sell_quantity(budget: float, held: float, reference_price: float) -> int:
    return min(_budget_quantity(budget, reference_price), _floor_quantity(held))


@dataclass
class ThreeLineBreakPyramiding:
    """Fixed-order-unit 3LB pyramiding strategy (processes only confirmed blocks)."""

    symbol: str
    signals: pd.DataFrame
    initial_cash: float
    sizing: PyramidParams = field(default_factory=PyramidParams)
    config: RuntimeConfig = field(default_factory=runtime_config)
    decisions: list[dict[str, Any]] = field(default_factory=list)
    _last_signal_date: pd.Timestamp | None = None
    _down_phase: bool = False

    def __post_init__(self) -> None:
        if not self.symbol:
            raise ValueError("symbol is required")
        if self.initial_cash <= 0.0:
            raise ValueError("initial_cash must be positive")
        required = {"direction", "line_formed", "reversal", "line_close"}
        missing = required - set(self.signals.columns)
        if missing:
            raise ValueError(f"signals missing columns: {', '.join(sorted(missing))}")

    @property
    def params(self) -> dict[str, float]:
        return self.sizing.as_dict()

    @property
    def order_unit(self) -> float:
        return float(self.initial_cash) * float(self.sizing.order_ratio)

    def _classify(self, direction: int, held: float) -> tuple[str, str, float]:
        """Return (block, intended order type, multiplier) for a confirmed block."""
        if direction > 0:
            self._down_phase = False
            if held <= 0.0:
                return "up", "entry", self.sizing.entry_multiplier
            return "up", "buy", self.sizing.buy_multiplier
        if held <= 0.0:
            # Flat on a down block: nothing to sell.  Remember the down phase
            # so a later down block after a re-entry is an exit.
            self._down_phase = True
            return "down", "hold", 0.0
        if not self._down_phase:
            self._down_phase = True
            return "down", "exit", self.sizing.exit_multiplier
        return "down", "sell", self.sizing.sell_multiplier

    def _record(
        self,
        *,
        signal_date: pd.Timestamp,
        execution_date: pd.Timestamp | None,
        execution_status: str,
        state: pd.Series,
        direction: int,
        block: str,
        order_type: str,
        requested_budget: float,
        quantity: int,
        held: float,
        cash: float,
        execution_close: float,
    ) -> None:
        # DB decision timestamp is the actual judgment/signal time, never the
        # later fill time.  execution_date remains a separate field.
        self.decisions.append(
            {
                "timestamp": signal_date,
                "signal_date": signal_date,
                "execution_date": execution_date,
                "execution_status": execution_status,
                "reference_close": float(state["reference_close"]),
                "execution_reference_close": float(execution_close),
                "direction": direction,
                "line_formed": True,
                "reversal": bool(state["reversal"]),
                "block": block,
                "order_type": order_type,
                "requested_budget": float(requested_budget),
                "quantity": int(quantity),
                "pretrade_quantity": float(held),
                "pretrade_cash": cash,
                "order_unit": self.order_unit,
            }
        )

    def on_step(self, context: StrategyContext) -> list[Order]:
        # Only a completed prior-session signal may trade today.  searchsorted
        # keeps the lookup O(log N) and ignores today's (unobservable) close.
        latest = self.signals.index.searchsorted(context.timestamp, side="left") - 1
        if latest < 0:
            return []
        signal_date = pd.Timestamp(self.signals.index[latest])
        if signal_date >= pd.Timestamp(context.timestamp):
            raise ValueError("signal date must precede execution date")
        if signal_date == self._last_signal_date:
            return []
        self._last_signal_date = signal_date

        state = self.signals.iloc[latest]
        if not bool(state["line_formed"]):
            return []
        direction = int(state["direction"])
        if direction == 0:
            return []

        price = float(context.prices[self.symbol])
        held = context.portfolio.quantity(self.symbol)
        cash = float(context.portfolio.cash)
        block, order_type, multiplier = self._classify(direction, held)
        budget = self.order_unit * float(multiplier)
        if order_type in ("entry", "buy"):
            quantity = _buy_quantity(budget, cash, price, self.config)
            side = "buy"
        elif order_type in ("exit", "sell"):
            quantity = _sell_quantity(budget, held, price)
            side = "sell"
        else:
            quantity = 0
            side = "none"
        if quantity <= 0:
            side = "none"

        self._record(
            signal_date=signal_date,
            execution_date=pd.Timestamp(context.timestamp),
            execution_status="filled" if quantity > 0 else "no_fill",
            state=state,
            direction=direction,
            block=block,
            order_type=order_type,
            requested_budget=budget,
            quantity=quantity,
            held=held,
            cash=cash,
            execution_close=price,
        )
        if quantity <= 0:
            return []
        return [Order(self.symbol, side, float(quantity))]

    def finalize(self, last_timestamp: pd.Timestamp, cash: float, held: float) -> None:
        """Preserve a confirmed block that has no execution session in the case.

        The judgment at the final close is recorded with ``execution_date=NaT``
        and ``execution_status='pending'`` (or ``no_fill`` when no order was
        intended), so a missing next trading day is not silently dropped.
        """
        last_timestamp = pd.Timestamp(last_timestamp)
        position = self.signals.index.searchsorted(last_timestamp, side="right") - 1
        if position < 0 or pd.Timestamp(self.signals.index[position]) != last_timestamp:
            return
        if self._last_signal_date is not None and last_timestamp <= self._last_signal_date:
            return
        self._last_signal_date = last_timestamp
        state = self.signals.iloc[position]
        if not bool(state["line_formed"]):
            return
        direction = int(state["direction"])
        if direction == 0:
            return
        block, order_type, multiplier = self._classify(direction, held)
        self._record(
            signal_date=last_timestamp,
            execution_date=None,
            execution_status="pending" if order_type != "hold" else "no_fill",
            state=state,
            direction=direction,
            block=block,
            order_type=order_type,
            requested_budget=self.order_unit * float(multiplier),
            quantity=0,
            held=held,
            cash=cash,
            execution_close=float("nan"),
        )


@dataclass
class Sma50DeviationPyramiding:
    """Prior-close SMA50 deviation pyramiding with next-close integer orders."""

    symbol: str
    signals: pd.DataFrame
    initial_cash: float
    sizing: PyramidParams = field(default_factory=PyramidParams)
    config: RuntimeConfig = field(default_factory=runtime_config)
    decisions: list[dict[str, Any]] = field(default_factory=list)
    _last_signal_date: pd.Timestamp | None = None

    def __post_init__(self) -> None:
        if not self.symbol:
            raise ValueError("symbol is required")
        if self.initial_cash <= 0.0:
            raise ValueError("initial_cash must be positive")
        required = {
            "reference_close", "deviation", "previous_deviation", "delta"
        }
        missing = required - set(self.signals.columns)
        if missing:
            raise ValueError(f"signals missing columns: {', '.join(sorted(missing))}")

    @property
    def params(self) -> dict[str, float]:
        return self.sizing.as_dict()

    @property
    def order_unit(self) -> float:
        return float(self.initial_cash) * float(self.sizing.order_ratio)

    def _classify(self, deviation: float, previous: float, held: float) -> tuple[str, float]:
        if not (math.isfinite(deviation) and math.isfinite(previous)):
            return "hold", 0.0
        delta = deviation - previous
        if deviation > 0.0 and previous <= 0.0:
            return "entry", self.order_unit * float(self.sizing.entry_multiplier)
        if deviation > 0.0 and delta > 0.0:
            multiplier = self.sizing.buy_multiplier if held > 0.0 else self.sizing.entry_multiplier
            order_type = "buy" if held > 0.0 else "entry"
            return order_type, self.order_unit * float(multiplier)
        if delta < 0.0:
            return "sell", self.order_unit * float(self.sizing.sell_multiplier)
        return "hold", 0.0

    def _record(
        self,
        *,
        signal_date: pd.Timestamp,
        execution_date: pd.Timestamp | None,
        execution_status: str,
        state: pd.Series,
        order_type: str,
        requested_budget: float,
        quantity: int,
        held: float,
        cash: float,
        execution_close: float,
    ) -> None:
        self.decisions.append(
            {
                "timestamp": signal_date,
                "signal_date": signal_date,
                "execution_date": execution_date,
                "execution_status": execution_status,
                "reference_close": float(state["reference_close"]),
                "execution_reference_close": float(execution_close),
                "deviation": float(state["deviation"]),
                "previous_deviation": float(state["previous_deviation"]),
                "delta": float(state["delta"]),
                "order_type": order_type,
                "requested_budget": float(requested_budget),
                "quantity": int(quantity),
                "pretrade_quantity": float(held),
                "pretrade_cash": float(cash),
                "order_unit": self.order_unit,
            }
        )

    def _orders(self, context: StrategyContext, state: pd.Series, signal_date: pd.Timestamp,
                execution_date: pd.Timestamp | None, pending: bool = False) -> list[Order]:
        price = float(context.prices[self.symbol])
        held = float(context.portfolio.quantity(self.symbol))
        cash = float(context.portfolio.cash)
        order_type, budget = self._classify(
            float(state["deviation"]), float(state["previous_deviation"]), held
        )
        if order_type in ("entry", "buy"):
            quantity = _buy_quantity(budget, cash, price, self.config)
            side = "buy"
        elif order_type == "sell":
            quantity = _sell_quantity(budget, held, price)
            side = "sell"
        else:
            quantity = 0
            side = "none"
        if quantity <= 0:
            side = "none"
        status = "no_fill"
        if pending and order_type != "hold":
            status = "pending"
            quantity = 0
        elif quantity > 0:
            status = "filled"
        self._record(
            signal_date=signal_date,
            execution_date=execution_date,
            execution_status=status,
            state=state,
            order_type=order_type,
            requested_budget=budget,
            quantity=quantity,
            held=held,
            cash=cash,
            execution_close=float("nan") if pending else price,
        )
        if pending or quantity <= 0:
            return []
        return [Order(self.symbol, side, float(quantity))]

    def on_step(self, context: StrategyContext) -> list[Order]:
        latest = self.signals.index.searchsorted(context.timestamp, side="left") - 1
        if latest < 0:
            return []
        signal_date = pd.Timestamp(self.signals.index[latest])
        if signal_date >= pd.Timestamp(context.timestamp):
            raise ValueError("signal date must precede execution date")
        if self._last_signal_date is not None and signal_date <= self._last_signal_date:
            return []
        self._last_signal_date = signal_date
        state = self.signals.iloc[latest]
        if not bool(state["deviation"] == state["deviation"]):
            return []
        deviation = float(state["deviation"])
        previous = float(state["previous_deviation"])
        delta = float(state["delta"])
        if not (math.isfinite(deviation) and math.isfinite(previous) and math.isfinite(delta)):
            self._record(
                signal_date=signal_date,
                execution_date=pd.Timestamp(context.timestamp),
                execution_status="no_fill",
                state=state,
                order_type="hold",
                requested_budget=0.0,
                quantity=0,
                held=float(context.portfolio.quantity(self.symbol)),
                cash=float(context.portfolio.cash),
                execution_close=float(context.prices[self.symbol]),
            )
            return []
        return self._orders(context, state, signal_date, pd.Timestamp(context.timestamp))

    def finalize(self, last_timestamp: pd.Timestamp, cash: float, held: float) -> None:
        """Retain the final valid signal without inventing a next session."""
        last_timestamp = pd.Timestamp(last_timestamp)
        position = self.signals.index.searchsorted(last_timestamp, side="right") - 1
        if position < 0 or pd.Timestamp(self.signals.index[position]) != last_timestamp:
            return
        if self._last_signal_date is not None and last_timestamp <= self._last_signal_date:
            return
        self._last_signal_date = last_timestamp
        state = self.signals.iloc[position]
        if not all(math.isfinite(float(state[name])) for name in
                   ("deviation", "previous_deviation", "delta")):
            self._record(
                signal_date=last_timestamp,
                execution_date=None,
                execution_status="no_fill",
                state=state,
                order_type="hold",
                requested_budget=0.0,
                quantity=0,
                held=float(held),
                cash=float(cash),
                execution_close=float("nan"),
            )
            return
        price = float(state["reference_close"])
        # finalize receives only terminal cash/holdings; no fill is attempted.
        context = StrategyContext(
            timestamp=last_timestamp,
            prices={self.symbol: price},
            portfolio=PortfolioSnapshot(
                cash=cash, positions={self.symbol: held} if held else {}
            ),
            history=pd.DataFrame(),
        )
        self._orders(context, state, last_timestamp, None, pending=True)


@dataclass
class _Trend25Integer:
    """r01 Trend 2.5 target logic wrapped with integer-only orders."""

    inner: Any
    symbol: str
    config: RuntimeConfig
    params: dict[str, Any] = field(default_factory=dict)

    @property
    def decisions(self) -> list[dict[str, Any]]:
        return self.inner.decisions

    def on_step(self, context: StrategyContext) -> list[Order]:
        raw_orders = self.inner.on_step(context)
        return _integerize_orders(raw_orders, context, self.symbol, self.config)


@dataclass
class IntegerBuyAndHold:
    symbol: str
    config: RuntimeConfig
    initial_cash: float
    params: dict[str, Any] = field(default_factory=dict)
    decisions: list[dict[str, Any]] = field(default_factory=list)
    _done: bool = False

    def on_step(self, context: StrategyContext) -> list[Order]:
        if self._done:
            return []
        self._done = True
        price = float(context.prices[self.symbol])
        cash = float(context.portfolio.cash)
        fill_price = price * (1.0 + self.config.slippage_bps / 10_000.0)
        quantity = _affordable_quantity(cash, fill_price, self.config.fee_rate)
        self.decisions.append(
            {
                "timestamp": pd.Timestamp(context.timestamp),
                "prior_ref_close": float("nan"),
                "close": price,
                "sampled_return": 0.0,
                "previous_target": 0.0,
                "new_target": 1.0,
                "pretrade_weight": 0.0,
                "trigger_type": "initial",
            }
        )
        if quantity <= 0:
            return []
        return [Order(self.symbol, "buy", float(quantity))]


def _integerize_orders(
    orders: list[Order],
    context: StrategyContext,
    symbol: str,
    config: RuntimeConfig,
) -> list[Order]:
    held = float(context.portfolio.quantity(symbol))
    cash = float(context.portfolio.cash)
    price = float(context.prices[symbol])
    fill_price_buy = price * (1.0 + config.slippage_bps / 10_000.0)
    integer_orders: list[Order] = []
    for order in orders:
        if order.symbol != symbol:
            raise ValueError(f"Unexpected order symbol {order.symbol!r}")
        if order.side == "sell":
            quantity = min(_floor_quantity(order.quantity), _floor_quantity(held))
            held -= quantity
        else:
            quantity = min(
                _floor_quantity(order.quantity),
                _affordable_quantity(cash, fill_price_buy, config.fee_rate),
            )
            cash -= quantity * fill_price_buy * (1.0 + config.fee_rate)
        if quantity > 0:
            integer_orders.append(Order(symbol, order.side, float(quantity)))
    return integer_orders


def make_strategy(
    symbol: str,
    close_series: Any,
    kind: str,
    *,
    params: Mapping[str, float] | None = None,
    initial_cash: float = INITIAL_CASH,
    config: RuntimeConfig | None = None,
    reversal_lines: int = DEFAULT_REVERSAL_LINES,
):
    """Build one r02 case strategy.  No market data is fetched or inferred."""
    normalized_kind = _normalize_kind(kind)
    if params is not None and normalized_kind not in ("PYRAMID", "SMA50"):
        raise ValueError("params only apply to the PYRAMID and SMA50 cases")
    close = _normalize_close(symbol, close_series)
    runtime = config or RUNTIME_CONFIG
    if normalized_kind == "SMA50":
        sma50 = PyramidParams(**dict(params or DEFAULT_SMA50_PARAMS))
        series = build_indicator_series(
            INDICATOR_SMA50_DEVIATION,
            close,
            asset_id=symbol,
            price_basis="adj_close_ratio",
            warmup_start=close.index[0],
            calculation_start=close.index[0],
            calculation_end=close.index[-1],
        )
        return Sma50DeviationPyramiding(symbol, series.frame, initial_cash, sma50, runtime)
    if normalized_kind == "PYRAMID":
        pyramid = PyramidParams(**dict(params or DEFAULT_PYRAMID_PARAMS))
        signals = daily_line_break_signals(close, reversal_lines)
        return ThreeLineBreakPyramiding(symbol, signals, initial_cash, pyramid, runtime)
    if normalized_kind == "TREND25":
        inner = _MonthlyTrend(symbol, TREND25_K_UP, TREND25_K_DOWN)
        return _Trend25Integer(
            inner,
            symbol,
            runtime,
            {"kind": "TREND25", "k_up": TREND25_K_UP, "k_down": TREND25_K_DOWN,
             "initial_target": TREND_INITIAL_TARGET},
        )
    return IntegerBuyAndHold(symbol, runtime, initial_cash, {"kind": "BH", "target": 1.0})


def _decisions_frame(strategy: Any, kind: str) -> pd.DataFrame:
    columns = (
        PYRAMID_COLUMNS if kind == "PYRAMID"
        else SMA50_COLUMNS if kind == "SMA50"
        else DECISION_COLUMNS
    )
    return pd.DataFrame(strategy.decisions, columns=list(columns))


def _fills_frame(result: BacktestResult) -> pd.DataFrame:
    rows: list[dict[str, Any]] = []
    for fill in result.fills:
        notional = float(fill.fill_price) * float(fill.quantity)
        slippage = abs(float(fill.fill_price) - float(fill.reference_price)) * float(fill.quantity)
        rows.append(
            {
                "timestamp": pd.Timestamp(fill.timestamp),
                "side": fill.side,
                "quantity": float(fill.quantity),
                "reference_price": float(fill.reference_price),
                "fill_price": float(fill.fill_price),
                "notional": notional,
                "fee": float(fill.fee),
                "slippage": slippage,
                "cost": float(fill.fee) + slippage,
            }
        )
    return pd.DataFrame(rows, columns=list(FILL_COLUMNS))


def _target_series(decisions: pd.DataFrame, kind: str, timestamps: pd.DatetimeIndex) -> pd.Series:
    if kind in ("PYRAMID", "SMA50"):
        return pd.Series(float("nan"), index=timestamps, dtype=float)
    if kind == "BH":
        return pd.Series(1.0, index=timestamps, dtype=float)
    if decisions.empty:
        return pd.Series(float("nan"), index=timestamps, dtype=float)
    targets = decisions.set_index(pd.DatetimeIndex(decisions["timestamp"]))["new_target"].astype(float)
    return targets.reindex(timestamps).ffill().fillna(0.0)


def run_case(
    symbol: str,
    close_series: Any,
    kind: str,
    *,
    params: Mapping[str, float] | None = None,
    initial_cash: float = INITIAL_CASH,
    config: RuntimeConfig | None = None,
    reversal_lines: int = DEFAULT_REVERSAL_LINES,
    start: Any | None = None,
    end: Any | None = None,
    observer: RuntimeObserver | None = None,
    observer_factory: Callable[[str, Any], RuntimeObserver | None] | None = None,
) -> dict[str, Any]:
    """Run one r02 case on a caller-supplied close series.

    ``close_series`` must include the warm-up history used by the signal.
    ``start``/``end`` only slice the execution window (both inclusive); they do
    not truncate signal warm-up.  The caller owns data acquisition and the
    real-data fail-closed gate.
    """
    if observer is not None and observer_factory is not None:
        raise ValueError("Pass either observer or observer_factory, not both.")
    normalized_kind = _normalize_kind(kind)
    close = _normalize_close(symbol, close_series)
    strategy = make_strategy(
        symbol,
        close,
        normalized_kind,
        params=params,
        initial_cash=initial_cash,
        config=config,
        reversal_lines=reversal_lines,
    )
    runtime = config or RUNTIME_CONFIG
    active = close
    if start is not None:
        active = active.loc[active.index >= pd.Timestamp(start)]
    if end is not None:
        active = active.loc[active.index <= pd.Timestamp(end)]
    if active.empty:
        raise ValueError("execution window contains no observations")

    if observer_factory is not None:
        observer = observer_factory(symbol, strategy)

    position_rows: list[dict[str, Any]] = []

    def record(
        timestamp: pd.Timestamp,
        prices: Mapping[str, float],
        snapshot: Any,
        step_fills: list[Any],
        external_flow: float,
        performance_index: float,
        is_prestart: bool,
    ) -> None:
        if not is_prestart:
            price = float(prices[symbol])
            quantity = float(snapshot.quantity(symbol))
            equity = float(snapshot.value(prices))
            position_rows.append(
                {
                    "timestamp": pd.Timestamp(timestamp),
                    "price": price,
                    "cash": float(snapshot.cash),
                    "quantity": quantity,
                    "equity": equity,
                }
            )
        if observer is not None:
            observer(
                timestamp,
                prices,
                snapshot,
                step_fills,
                external_flow,
                performance_index,
                is_prestart,
            )

    prices = active.rename(symbol).to_frame()
    result = Runtime(strategy, initial_cash, runtime).run(prices, observer=record)

    # A confirmed block on the final close has no next session to execute.
    # Preserve that judgment explicitly instead of dropping it.
    finalize = getattr(strategy, "finalize", None)
    if finalize is not None and position_rows:
        finalize(active.index[-1], position_rows[-1]["cash"], position_rows[-1]["quantity"])

    decisions = _decisions_frame(strategy, normalized_kind)
    if not decisions.empty:
        for column in ("timestamp", "signal_date", "execution_date"):
            if column in decisions.columns:
                decisions[column] = pd.to_datetime(decisions[column])

    positions = pd.DataFrame(position_rows)
    positions["timestamp"] = pd.to_datetime(positions["timestamp"])
    equity_ok = pd.Series(positions["equity"].to_numpy(), index=positions["timestamp"])
    if not equity_ok.index.equals(result.equity.index):
        raise ValueError("position timestamps differ from Runtime equity")
    if not (abs(equity_ok.to_numpy() - result.equity.to_numpy()) <= 1e-6).all():
        raise ValueError("position equity does not reconcile with Runtime equity")
    positions["target_weight"] = _target_series(
        decisions, normalized_kind, pd.DatetimeIndex(positions["timestamp"])
    ).to_numpy()
    positions["actual_weight"] = positions["quantity"] * positions["price"] / positions["equity"]
    positions = positions.loc[:, list(POSITION_COLUMNS)]

    return {
        "result": result,
        "positions": positions,
        "decisions": decisions,
        "fills": _fills_frame(result),
        "strategy": strategy,
        "signals": strategy.signals if normalized_kind == "SMA50" else None,
    }
