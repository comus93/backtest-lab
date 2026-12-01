"""Carry-over of validated SMA105 and 3LB Long/Cash cases into the V3 Runtime.

This module is an execution adapter, not a new strategy implementation.  It
reuses the archived signal and order logic verbatim:

``multi_asset_weekly_sma.r01.daily_sma_signals``
    SMA over the last 105 actual completed closes of the supplied reference
    series (including the signal close).
``multi_asset_weekly_sma.r01.SMARegimeStrategy``
    Reads only the last reference close strictly before the execution close
    and rebalances to Long/Cash.
``multi_asset_weekly_sma.line_break.daily_line_break_signals``
    Confirmed 3-line-break state from actual closes; no projected lines.

Consequently the signal date is always earlier than the execution close and
the fill uses the next eligible execution close (``EXECUTION_RULE``).  Runtime
applies the study costs: ``fee_rate=0.00015`` plus ``slippage_bps=3.5`` (5 bps
one way, EX-05).

Provenance boundary
-------------------
The caller supplies an approved warm-up window.  No data is fetched, shifted,
pooled or silently shortened here.  If the approved source/price basis/period
is absent, or fewer than 105 prior eligible SMA sessions exist, or the 3LB
initialisation baseline is unspecified, the run fails closed with
:class:`CarryoverPolicyError`.

Existing run outputs and the archived ``concept_run``/``r01`` sources are not
read or rewritten.  This module only produces new, independent cases.

Persistence boundary
--------------------
Schema v3 has no typed indicator table.  SMA/3LB indicator series are exposed
in memory for analysis/reporting, but persisting them as typed series is
blocked (see :data:`TYPED_INDICATOR_STORAGE`); this module never invents DDL.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Callable, Literal, Mapping

import numpy as np
import pandas as pd

from backtest_lab.core import (
    BacktestResult,
    Runtime,
    RuntimeConfig,
    RuntimeObserver,
    StrategyContext,
)
from backtest_lab.strategies.multi_asset_weekly_sma.line_break import (
    DEFAULT_REVERSAL_LINES,
    daily_line_break_signals,
)
from backtest_lab.strategies.multi_asset_weekly_sma.r01 import (
    SMA_DAYS,
    SMARegimeStrategy,
    daily_sma_signals,
)

STRATEGY_ID = "gold_trend_research"
REVISION = "r01"
JOB_ID = "backtest-lab-mcsvr-20261130-reporting-carryover-01"

INITIAL_CASH = 1_000_000.0
FEE_RATE = 0.00015
SLIPPAGE_BPS = 3.5
STUDY_ONE_WAY_COST_BPS = 5.0
EXECUTION_RULE = "next_eligible_close"

SMA105_LONG = "SMA105_LONG"
LINEBREAK_LONG_CASH = "LINEBREAK_LONG_CASH"
CARRYOVER_CASE_IDS = (SMA105_LONG, LINEBREAK_LONG_CASH)

# Approved 3LB construction: the first reference close of the approved window is
# the untouched baseline; the first confirmed line forms on a later differing
# close.  Any other initialisation needs a new user decision.
FIRST_REFERENCE_CLOSE_BASELINE = "first_reference_close_baseline"
APPROVED_LINE_BREAK_INITIALISATIONS = (FIRST_REFERENCE_CLOSE_BASELINE,)

Visibility = Literal["public", "private", "excluded"]

POSITION_COLUMNS = (
    "timestamp",
    "price",
    "target_weight",
    "actual_weight",
    "cash",
    "quantity",
    "equity",
    "performance_index",
    "external_flow",
)
DECISION_COLUMNS = (
    "timestamp",
    "signal_date",
    "direction",
    "reference_close",
    "sma105",
    "held_etf",
    "changed_position",
    "target_weight",
    "decision_type",
    "line_formed",
    "line_break_reversal",
    "line_break_close",
)
FILL_COLUMNS = (
    "timestamp",
    "symbol",
    "side",
    "quantity",
    "reference_price",
    "fill_price",
    "notional",
    "fee",
    "slippage",
    "cost",
)


class CarryoverError(Exception):
    """Base class for carry-over contract failures."""


class CarryoverPolicyError(CarryoverError):
    """Approved warm-up/initialisation/policy input is absent or invalid."""


class CarryoverConfigError(CarryoverError):
    """Execution configuration does not match the approved study contract."""


class CarryoverLookaheadError(CarryoverError):
    """A signal would be used on or before its own close."""


class CarryoverSchemaError(CarryoverError):
    """The approved schema cannot store a requested typed series."""


@dataclass(frozen=True)
class TypedIndicatorStorage:
    supported: bool
    approved_tables: tuple[str, ...]
    detail: str


# SQL evidence on immutable 0001 schema v3: only run_metadata, cases, assets,
# case_assets, input_prices, case_state, asset_holdings, decisions,
# decision_targets, fills, case_benchmarks, source_files and verification exist.
# There is no approved typed-indicator table, so persistence is blocked.
TYPED_INDICATOR_STORAGE = TypedIndicatorStorage(
    supported=False,
    approved_tables=(),
    detail=(
        "schema v3 has no typed indicator table; SMA105/3LB series are exposed "
        "in memory only. A DDL extension needs explicit design approval."
    ),
)


def require_typed_indicator_storage() -> None:
    """Fail closed when a caller asks for typed indicator persistence."""
    raise CarryoverSchemaError(TYPED_INDICATOR_STORAGE.detail)


@dataclass(frozen=True)
class CaseDefinition:
    """Explicit identity and visibility for one study case."""

    case_id: str
    kind: str
    label: str
    visibility: Visibility
    ex_post: bool
    source_case_id: str | None
    base_case_id: str | None
    description: str
    legacy_label: str | None = None

    @property
    def is_carryover(self) -> bool:
        return self.case_id in CARRYOVER_CASE_IDS

    def metadata(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "kind": self.kind,
            "label": self.label,
            "visibility": self.visibility,
            "ex_post": self.ex_post,
            "source_case_id": self.source_case_id,
            "base_case_id": self.base_case_id,
            "legacy_label": self.legacy_label,
            "is_carryover": self.is_carryover,
        }


CASE_DEFINITIONS: tuple[CaseDefinition, ...] = (
    CaseDefinition(
        "BH",
        "BH",
        "Buy & Hold",
        "public",
        False,
        None,
        None,
        "Buy the asset at the first active close and hold to the end.",
    ),
    CaseDefinition(
        "TREND2",
        "TREND2",
        "Trend 2.0",
        "public",
        False,
        None,
        None,
        "Monthly target update with k_up=k_down=2.0 from the previous target.",
    ),
    CaseDefinition(
        "TREND25",
        "TREND25",
        "Trend 2.5",
        "public",
        False,
        None,
        None,
        "Monthly target update with k_up=2.5, k_down=2.0.",
    ),
    CaseDefinition(
        "FIX80",
        "FIX",
        "Fixed 80/20",
        "public",
        False,
        None,
        None,
        "Monthly rebalance to a fixed 80% long target.",
    ),
    CaseDefinition(
        "FIXMATCH_TREND2",
        "FIXMATCH",
        "Equal Exposure (Trend 2.0)",
        "public",
        True,
        "FIXMATCH_TREND2",
        "TREND2",
        (
            "Ex-post fixed monthly target calibrated to Trend 2.0's full-sample "
            "mean actual exposure; a descriptive comparator, not an ex-ante rule."
        ),
        legacy_label="Fixed Match Trend 2.0",
    ),
    CaseDefinition(
        SMA105_LONG,
        "SMA105",
        "SMA105 LONG",
        "public",
        False,
        None,
        None,
        (
            "Long when the completed close is above the 105-trading-day SMA of "
            "the same approved close series; next eligible close execution; cash "
            "otherwise."
        ),
    ),
    CaseDefinition(
        LINEBREAK_LONG_CASH,
        "LINEBREAK3",
        "3LB LineBreak Long/Cash",
        "public",
        False,
        None,
        None,
        (
            "Long when the confirmed 3-line-break direction is up; next eligible "
            "close execution; cash on down or neutral state; no projected lines."
        ),
    ),
    CaseDefinition(
        "CONTRA2",
        "CONTRA2",
        "Contra 2.0",
        "private",
        False,
        None,
        None,
        "Private contrarian comparison with k_up=k_down=-2.0; retained, not public.",
    ),
    CaseDefinition(
        "FIXMATCH_CONTRA2",
        "FIXMATCH",
        "Fixed Match Contra 2.0",
        "private",
        True,
        "FIXMATCH_CONTRA2",
        "CONTRA2",
        "Private ex-post fixed match for Contra 2.0; retained, not public.",
    ),
    CaseDefinition(
        "FIX60",
        "FIX",
        "Fixed 60/40",
        "excluded",
        False,
        None,
        None,
        "Dropped from future execution (not merely hidden); old outputs remain.",
    ),
    CaseDefinition(
        "FIXMATCH_TREND25",
        "FIXMATCH",
        "Fixed Match Trend 2.5",
        "excluded",
        True,
        "FIXMATCH_TREND25",
        "TREND25",
        "Dropped from future execution (not merely hidden); old outputs remain.",
    ),
)

_CASE_BY_ID = {case.case_id: case for case in CASE_DEFINITIONS}
PUBLIC_CASE_IDS = tuple(
    case.case_id for case in CASE_DEFINITIONS if case.visibility == "public"
)
PRIVATE_CASE_IDS = tuple(
    case.case_id for case in CASE_DEFINITIONS if case.visibility == "private"
)
EXCLUDED_CASE_IDS = tuple(
    case.case_id for case in CASE_DEFINITIONS if case.visibility == "excluded"
)

# Future-run scope (user decision 2026-12-01).  The registry above keeps the
# historic seven-public / nine-per-asset identity for archived Runs and their
# independent verifier.  FIXMATCH_TREND2 stays fully implemented and readable
# in those archives, but is retired from the future default execution and from
# new public/preview output.  The private Contra cases remain in the future
# default and remain private.
RETIRED_CASE_IDS = ("FIXMATCH_TREND2",)
FUTURE_PUBLIC_CASE_IDS = (
    "BH",
    "TREND2",
    "TREND25",
    "FIX80",
    SMA105_LONG,
    LINEBREAK_LONG_CASH,
)
FUTURE_CASE_EXECUTION_ORDER = (
    *FUTURE_PUBLIC_CASE_IDS,
    "CONTRA2",
    "FIXMATCH_CONTRA2",
)
FUTURE_DEFAULT_CASE_IDS = FUTURE_CASE_EXECUTION_ORDER


def validate_case_registry() -> None:
    """Raise if the approved public/private/excluded split was altered."""
    if len(_CASE_BY_ID) != len(CASE_DEFINITIONS):
        raise CarryoverConfigError("duplicate case_id in the case registry")
    expected_public = (
        "BH",
        "TREND2",
        "TREND25",
        "FIX80",
        "FIXMATCH_TREND2",
        SMA105_LONG,
        LINEBREAK_LONG_CASH,
    )
    if PUBLIC_CASE_IDS != expected_public:
        raise CarryoverConfigError(
            f"public case set changed: {PUBLIC_CASE_IDS!r} != {expected_public!r}"
        )
    if PRIVATE_CASE_IDS != ("CONTRA2", "FIXMATCH_CONTRA2"):
        raise CarryoverConfigError(f"private case set changed: {PRIVATE_CASE_IDS!r}")
    if EXCLUDED_CASE_IDS != ("FIX60", "FIXMATCH_TREND25"):
        raise CarryoverConfigError(f"excluded case set changed: {EXCLUDED_CASE_IDS!r}")
    for excluded in EXCLUDED_CASE_IDS:
        if excluded in PUBLIC_CASE_IDS:
            raise CarryoverConfigError(f"{excluded} must not be a public case")
    for carryover in CARRYOVER_CASE_IDS:
        if carryover not in PUBLIC_CASE_IDS:
            raise CarryoverConfigError(f"{carryover} must be a public case")
        if not _CASE_BY_ID[carryover].is_carryover:
            raise CarryoverConfigError(f"{carryover} is not a carry-over case")


validate_case_registry()


def validate_future_case_selection() -> None:
    """Raise if the future execution/review selection was altered."""
    if RETIRED_CASE_IDS != ("FIXMATCH_TREND2",):
        raise CarryoverConfigError(f"retired case set changed: {RETIRED_CASE_IDS!r}")
    expected_public = (
        "BH",
        "TREND2",
        "TREND25",
        "FIX80",
        SMA105_LONG,
        LINEBREAK_LONG_CASH,
    )
    if FUTURE_PUBLIC_CASE_IDS != expected_public:
        raise CarryoverConfigError(
            f"future public set changed: {FUTURE_PUBLIC_CASE_IDS!r} != "
            f"{expected_public!r}"
        )
    if set(FUTURE_PUBLIC_CASE_IDS) != set(PUBLIC_CASE_IDS) - set(RETIRED_CASE_IDS):
        raise CarryoverConfigError(
            "future public cases must equal the historic public cases minus the "
            "retired cases"
        )
    if FUTURE_DEFAULT_CASE_IDS != (*FUTURE_PUBLIC_CASE_IDS, *PRIVATE_CASE_IDS):
        raise CarryoverConfigError(
            f"future default case set changed: {FUTURE_DEFAULT_CASE_IDS!r}"
        )
    if FUTURE_DEFAULT_CASE_IDS != FUTURE_CASE_EXECUTION_ORDER:
        raise CarryoverConfigError(
            "future default list must follow the deterministic execution order"
        )
    if set(RETIRED_CASE_IDS) & set(FUTURE_DEFAULT_CASE_IDS):
        raise CarryoverConfigError("a retired case cannot be in the future default")
    if set(EXCLUDED_CASE_IDS) & set(FUTURE_DEFAULT_CASE_IDS):
        raise CarryoverConfigError("an excluded case cannot be in the future default")
    for logical in FUTURE_DEFAULT_CASE_IDS:
        if logical not in _CASE_BY_ID:
            raise CarryoverConfigError(f"unknown future default case: {logical!r}")
    for logical in FUTURE_PUBLIC_CASE_IDS:
        if _CASE_BY_ID[logical].visibility != "public":
            raise CarryoverConfigError(f"{logical} must remain a public case")
    for logical in PRIVATE_CASE_IDS:
        if _CASE_BY_ID[logical].visibility != "private":
            raise CarryoverConfigError(f"{logical} must remain a private case")


validate_future_case_selection()


def case_definition(case_id: str) -> CaseDefinition:
    try:
        return _CASE_BY_ID[case_id]
    except KeyError as exc:
        raise CarryoverConfigError(f"unknown case_id: {case_id!r}") from exc


def public_cases() -> tuple[CaseDefinition, ...]:
    return tuple(case for case in CASE_DEFINITIONS if case.visibility == "public")


def private_cases() -> tuple[CaseDefinition, ...]:
    return tuple(case for case in CASE_DEFINITIONS if case.visibility == "private")


def excluded_cases() -> tuple[CaseDefinition, ...]:
    return tuple(case for case in CASE_DEFINITIONS if case.visibility == "excluded")


def retired_cases() -> tuple[CaseDefinition, ...]:
    """Cases kept fully implemented for legacy archives but not future runs."""

    return tuple(_CASE_BY_ID[case_id] for case_id in RETIRED_CASE_IDS)


def future_public_cases() -> tuple[CaseDefinition, ...]:
    """Public cases published by the new preview/review output."""

    return tuple(_CASE_BY_ID[case_id] for case_id in FUTURE_PUBLIC_CASE_IDS)


def future_default_cases() -> tuple[CaseDefinition, ...]:
    """Cases executed by default for future Runs (six public + two private)."""

    return tuple(_CASE_BY_ID[case_id] for case_id in FUTURE_DEFAULT_CASE_IDS)


@dataclass(frozen=True)
class WarmupPolicy:
    """Explicit user-validated pre-start window for the reference close.

    ``approved`` must be true only after the user has approved this exact
    source, price basis and start period.  This module performs no fetching and
    no fallback when the policy is missing or not approved.
    """

    approved: bool
    source: str
    price_basis: str
    start: pd.Timestamp | str
    approved_by: str
    active_start: pd.Timestamp | str | None = None
    line_break_initialization: str | None = None
    note: str = ""

    @property
    def start_date(self) -> pd.Timestamp:
        stamp = pd.Timestamp(self.start)
        if pd.isna(stamp):
            raise CarryoverPolicyError("warm-up start is not a valid date")
        return stamp

    @property
    def active_start_date(self) -> pd.Timestamp:
        if self.active_start is None:
            raise CarryoverPolicyError(
                "active_start is required; the approved execution period must be explicit"
            )
        stamp = pd.Timestamp(self.active_start)
        if pd.isna(stamp):
            raise CarryoverPolicyError("active_start is not a valid date")
        return stamp

    def metadata(self) -> dict[str, Any]:
        return {
            "warmup_approved": bool(self.approved),
            "warmup_source": self.source,
            "warmup_price_basis": self.price_basis,
            "warmup_start": self.start_date.date().isoformat(),
            "active_start": self.active_start_date.date().isoformat(),
            "warmup_approved_by": self.approved_by,
            "line_break_initialization": self.line_break_initialization,
            "warmup_note": self.note,
        }


@dataclass(frozen=True)
class CarryoverConfig:
    """Approved execution configuration; never silently substituted."""

    initial_cash: float = INITIAL_CASH
    fee_rate: float = FEE_RATE
    slippage_bps: float = SLIPPAGE_BPS
    sma_days: int = SMA_DAYS
    reversal_lines: int = DEFAULT_REVERSAL_LINES
    execution_rule: str = EXECUTION_RULE

    @property
    def one_way_cost_bps(self) -> float:
        return float(self.fee_rate) * 10_000.0 + float(self.slippage_bps)

    def __post_init__(self) -> None:
        if self.execution_rule != EXECUTION_RULE:
            raise CarryoverConfigError(
                f"execution_rule must be {EXECUTION_RULE!r}, got {self.execution_rule!r}"
            )
        if not math.isfinite(float(self.initial_cash)) or self.initial_cash <= 0:
            raise CarryoverConfigError("initial_cash must be finite and positive")
        if not math.isfinite(float(self.fee_rate)) or self.fee_rate < 0:
            raise CarryoverConfigError("fee_rate must be finite and non-negative")
        if not math.isfinite(float(self.slippage_bps)) or self.slippage_bps < 0:
            raise CarryoverConfigError("slippage_bps must be finite and non-negative")
        if isinstance(self.sma_days, bool) or not isinstance(self.sma_days, int):
            raise CarryoverConfigError("sma_days must be an integer")
        if self.sma_days < 2:
            raise CarryoverConfigError("sma_days must be >= 2")
        if isinstance(self.reversal_lines, bool) or not isinstance(
            self.reversal_lines, int
        ):
            raise CarryoverConfigError("reversal_lines must be an integer")
        if self.reversal_lines < 2:
            raise CarryoverConfigError("reversal_lines must be >= 2")

    def assert_study_costs(self) -> None:
        if not math.isclose(
            self.one_way_cost_bps, STUDY_ONE_WAY_COST_BPS, rel_tol=0.0, abs_tol=1e-9
        ):
            raise CarryoverConfigError(
                "carry-over study requires 5 bps one-way costs "
                f"(fee_rate={FEE_RATE}, slippage_bps={SLIPPAGE_BPS}); got "
                f"{self.one_way_cost_bps} bps"
            )

    def runtime_config(self) -> RuntimeConfig:
        self.assert_study_costs()
        return RuntimeConfig(
            fee_rate=float(self.fee_rate),
            slippage_bps=float(self.slippage_bps),
            initial_performance=100.0,
            constrain_buys_to_cash=True,
        )

    def metadata(self) -> dict[str, Any]:
        return {
            "initial_cash": float(self.initial_cash),
            "fee_rate": float(self.fee_rate),
            "slippage_bps": float(self.slippage_bps),
            "one_way_cost_bps": self.one_way_cost_bps,
            "sma_days": int(self.sma_days),
            "reversal_lines": int(self.reversal_lines),
            "execution_rule": self.execution_rule,
        }


class _CarryoverStrategy:
    """Thin adapter that records Runtime-compatible decisions.

    All signal/order behaviour is delegated to
    :class:`multi_asset_weekly_sma.r01.SMARegimeStrategy`.  Only the decision
    record gains the fields the V3 RunWriter needs (``timestamp``, explicit
    ``targets``/``target_exposure``, decision type).
    """

    def __init__(
        self,
        signals: pd.DataFrame,
        symbol: str,
        case_id: str,
        kind: str,
        execution_rule: str,
    ) -> None:
        self.signals = signals
        self.symbol = symbol
        self.case_id = case_id
        self.kind = kind
        self.execution_rule = execution_rule
        self._inner = SMARegimeStrategy(signals, symbol)
        self.decisions: list[dict[str, Any]] = self._inner.decisions
        self.target_weight = 0.0

    def on_step(self, context: StrategyContext) -> list[Any]:
        start = len(self.decisions)
        orders = self._inner.on_step(context)
        for record in self.decisions[start:]:
            signal_date = pd.Timestamp(record["signal_date"])
            timestamp = pd.Timestamp(context.timestamp)
            if signal_date >= timestamp:
                raise CarryoverLookaheadError(
                    f"{self.case_id}: signal {signal_date} is not earlier than "
                    f"execution {timestamp}"
                )
            direction = int(record["direction"])
            held = str(record["held_etf"])
            target = 0.0 if held == "CASH" else 1.0
            changed = bool(record["changed_position"])
            if changed and target > 0:
                decision_type = "signal_entry"
            elif changed and target == 0:
                decision_type = "signal_exit"
            else:
                decision_type = "signal_hold"
            record.update(
                {
                    "timestamp": timestamp,
                    "execution_date": timestamp,
                    "decision_type": decision_type,
                    "reason": (
                        f"{self.kind} direction={direction} "
                        f"signal_close={signal_date.date().isoformat()} "
                        f"held={held}"
                    ),
                    "targets": {self.symbol: target},
                    "target_exposure": target,
                    "execution_rule": self.execution_rule,
                }
            )
            self.target_weight = target
        return orders


class _Recorder:
    """Capture the post-fill/post-flow Runtime state used by analysis."""

    def __init__(self, strategy: _CarryoverStrategy) -> None:
        self.strategy = strategy
        self.rows: list[dict[str, Any]] = []

    def __call__(
        self,
        timestamp: Any,
        prices: Mapping[str, float],
        portfolio_snapshot: Any,
        step_fills: list[Any],
        external_flow: float,
        performance_index: float,
        is_prestart: bool,
    ) -> None:
        if is_prestart:
            return
        symbol = self.strategy.symbol
        stamp = pd.Timestamp(timestamp)
        price = float(prices[symbol])
        quantity = float(portfolio_snapshot.quantity(symbol))
        equity = float(portfolio_snapshot.value(prices))
        market_value = quantity * price
        self.rows.append(
            {
                "timestamp": stamp,
                "price": price,
                "target_weight": float(self.strategy.target_weight),
                "actual_weight": market_value / equity,
                "cash": float(portfolio_snapshot.cash),
                "quantity": quantity,
                "equity": equity,
                "performance_index": float(performance_index),
                "external_flow": float(external_flow),
            }
        )


ObserverFactory = Callable[
    [str, CaseDefinition, Any], RuntimeObserver | None
]


def writer_observer_factory(writer: Any) -> ObserverFactory:
    """Adapt a V3 ``RunWriter`` to the carry-over observer contract.

    ``writer`` only needs the public ``observer(case_id, strategy)`` method.
    The per-asset case id (``<SYMBOL>__<LOGICAL_CASE>``) and its assets must
    already be registered by the pipeline owner.
    """

    def factory(
        run_case_id: str, case: CaseDefinition, strategy: Any
    ) -> RuntimeObserver:
        return writer.observer(run_case_id, strategy)

    return factory


@dataclass(frozen=True)
class CarryoverCaseResult:
    """Typed execution result for one carry-over case."""

    case: CaseDefinition
    run_case_id: str
    symbol: str
    config: CarryoverConfig
    warmup: WarmupPolicy
    reference_close: pd.Series
    execution_close: pd.Series
    sma_signals: pd.DataFrame
    line_break_signals: pd.DataFrame
    signals: pd.DataFrame
    result: BacktestResult
    positions: pd.DataFrame
    decisions: pd.DataFrame
    fills: pd.DataFrame
    metadata: Mapping[str, Any]

    @property
    def equity(self) -> pd.Series:
        return self.result.equity

    @property
    def performance(self) -> pd.Series:
        return self.result.performance

    def indicator_frames(self) -> dict[str, pd.DataFrame]:
        """In-memory indicator series; typed persistence is blocked."""
        return {
            "sma105": self.sma_signals,
            "line_break_3": self.line_break_signals,
        }


def _normalize_close(series: pd.Series, name: str) -> pd.Series:
    if not isinstance(series, pd.Series):
        raise TypeError(f"{name} must be a pandas Series")
    if not isinstance(series.index, pd.DatetimeIndex):
        raise ValueError(f"{name} requires a DatetimeIndex")
    data = series.astype(float)
    if data.index.has_duplicates:
        raise ValueError(f"{name} index must be unique")
    if not data.index.is_monotonic_increasing:
        data = data.sort_index()
    if data.empty:
        raise ValueError(f"{name} must not be empty")
    if data.isna().any():
        raise ValueError(f"{name} must not contain missing closes")
    if not np.isfinite(data.to_numpy()).all() or (data <= 0).any():
        raise ValueError(f"{name} closes must be finite and positive")
    symbol = data.name
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError(f"{name} requires a non-empty Series name (symbol)")
    return data


def _validate_warmup(
    policy: WarmupPolicy | None,
    case: CaseDefinition,
    reference: pd.Series,
    first_execution: pd.Timestamp,
    config: CarryoverConfig,
    *,
    sma_signals: pd.DataFrame | None = None,
    line_break_signals: pd.DataFrame | None = None,
) -> None:
    if policy is None:
        raise CarryoverPolicyError(
            "warm-up policy is required; no default source/basis/period is approved"
        )
    if policy.approved is not True:
        raise CarryoverPolicyError(
            "warm-up policy is not user-approved; refusing to run or shorten the window"
        )
    if not str(policy.source).strip():
        raise CarryoverPolicyError("warm-up policy requires an explicit source")
    if not str(policy.price_basis).strip():
        raise CarryoverPolicyError("warm-up policy requires an explicit price_basis")
    if not str(policy.approved_by).strip():
        raise CarryoverPolicyError("warm-up policy requires approved_by")
    start = policy.start_date
    if reference.index[0] != start:
        raise CarryoverPolicyError(
            f"approved warm-up must start exactly at {start.date()}; the supplied "
            f"reference starts at {reference.index[0].date()} "
            "(no silent extension or shortening)"
        )
    active_start = policy.active_start_date
    if start >= active_start:
        raise CarryoverPolicyError("warm-up start must precede the approved active start")
    if first_execution != active_start:
        raise CarryoverPolicyError(
            f"execution must start at the approved active_start "
            f"{active_start.date()}; got {first_execution.date()} "
            "(leading active sessions cannot be dropped)"
        )

    prior = reference.loc[reference.index < first_execution]
    if case.case_id == SMA105_LONG:
        if len(prior) < config.sma_days:
            raise CarryoverPolicyError(
                f"{case.case_id}: {len(prior)} prior eligible sessions; "
                f"{config.sma_days} are required before the first execution close"
            )
        if sma_signals is None:
            sma_signals = daily_sma_signals(reference, config.sma_days)
        prior_session = prior.index[-1]
        if prior_session not in sma_signals.index or pd.isna(
            sma_signals.loc[prior_session, "sma105"]
        ):
            raise CarryoverPolicyError(
                f"{case.case_id}: the last prior closure {prior_session.date()} "
                "does not carry a valid SMA signal"
            )
    elif case.case_id == LINEBREAK_LONG_CASH:
        if policy.line_break_initialization != FIRST_REFERENCE_CLOSE_BASELINE:
            raise CarryoverPolicyError(
                "3LB initialization policy is unspecified; expected "
                f"{FIRST_REFERENCE_CLOSE_BASELINE!r}"
            )
        if len(prior) < 1:
            raise CarryoverPolicyError(
                "3LB requires at least one approved close before the first execution"
            )
        if line_break_signals is None:
            line_break_signals = daily_line_break_signals(
                reference, config.reversal_lines
            )
        prior_session = prior.index[-1]
        if prior_session not in line_break_signals.index:
            raise CarryoverPolicyError(
                f"{case.case_id}: the last prior closure {prior_session.date()} "
                "has no confirmed 3LB state"
            )
        state = line_break_signals.loc[prior_session]
        if (
            int(state["confirmed_lines"]) < config.reversal_lines
            or int(state["direction"]) == 0
        ):
            raise CarryoverPolicyError(
                f"{case.case_id}: the last prior closure {prior_session.date()} "
                f"has {int(state['confirmed_lines'])} confirmed 3LB lines and "
                f"direction {int(state['direction'])}; at least "
                f"{config.reversal_lines} confirmed lines and a nonzero prior "
                "signal are required before the first execution close"
            )
    else:
        raise CarryoverConfigError(f"{case.case_id} is not a carry-over case")


def _validate_reference_window(
    reference: pd.Series,
    execution: pd.Series,
) -> None:
    if reference.name != execution.name:
        raise CarryoverPolicyError(
            "reference and execution series must be the same instrument; "
            f"got {reference.name!r} and {execution.name!r}"
        )
    active = reference.loc[reference.index >= execution.index[0]]
    if not active.index.equals(execution.index):
        raise CarryoverPolicyError(
            "execution calendar must exactly match the approved reference window; "
            "missing/extra sessions would change the next-eligible-close rule"
        )
    if not np.allclose(
        active.to_numpy(dtype=float),
        execution.to_numpy(dtype=float),
        rtol=0.0,
        atol=1e-9,
    ):
        raise CarryoverPolicyError(
            "reference and execution closes differ inside the active window; "
            "mixing price bases is not allowed"
        )


def _positions_frame(rows: list[dict[str, Any]]) -> pd.DataFrame:
    frame = pd.DataFrame(rows)
    if frame.empty:
        return pd.DataFrame(columns=list(POSITION_COLUMNS))
    return frame.loc[:, list(POSITION_COLUMNS)].reset_index(drop=True)


def _decisions_frame(records: list[dict[str, Any]]) -> pd.DataFrame:
    rows: list[dict[str, Any]] = []
    for record in records:
        sma = record.get("sma105")
        line_close = record.get("line_break_close")
        rows.append(
            {
                "timestamp": pd.Timestamp(record["timestamp"]),
                "signal_date": pd.Timestamp(record["signal_date"]),
                "direction": int(record["direction"]),
                "reference_close": float(record["reference_close"]),
                "sma105": float(sma) if sma is not None and pd.notna(sma) else np.nan,
                "held_etf": str(record["held_etf"]),
                "changed_position": bool(record["changed_position"]),
                "target_weight": float(record["target_exposure"]),
                "decision_type": str(record["decision_type"]),
                "line_formed": bool(record["line_formed"])
                if record.get("line_formed") is not None
                else None,
                "line_break_reversal": bool(record["line_break_reversal"])
                if record.get("line_break_reversal") is not None
                else None,
                "line_break_close": float(line_close)
                if line_close is not None and pd.notna(line_close)
                else np.nan,
            }
        )
    if not rows:
        return pd.DataFrame(columns=list(DECISION_COLUMNS))
    return pd.DataFrame(rows, columns=list(DECISION_COLUMNS))


def _fills_frame(fills: list[Any]) -> pd.DataFrame:
    rows = []
    for fill in fills:
        notional = float(fill.fill_price) * float(fill.quantity)
        slippage = abs(float(fill.fill_price) - float(fill.reference_price)) * float(
            fill.quantity
        )
        rows.append(
            {
                "timestamp": pd.Timestamp(fill.timestamp),
                "symbol": fill.symbol,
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


def run_carryover_case(
    case_id: str,
    reference_close: pd.Series,
    execution_close: pd.Series,
    *,
    warmup: WarmupPolicy | None,
    config: CarryoverConfig | None = None,
    observer_factory: ObserverFactory | None = None,
) -> CarryoverCaseResult:
    """Run one SMA105/3LB Long/Cash case through the production Runtime.

    ``reference_close`` must be the user-approved series including the warm-up
    window; ``execution_close`` must be its active-window slice.  Neither
    series is fetched, extended, shortened or blended here.
    """
    case = case_definition(case_id)
    if case.case_id not in CARRYOVER_CASE_IDS:
        raise CarryoverConfigError(
            f"{case_id} is not a carry-over case; use the concept runner for it"
        )
    settings = config or CarryoverConfig()
    settings.assert_study_costs()

    reference = _normalize_close(reference_close, "reference_close")
    execution = _normalize_close(execution_close, "execution_close")
    if execution.index[0] < reference.index[0]:
        raise CarryoverPolicyError("execution window starts before the approved reference")
    _validate_reference_window(reference, execution)
    first_execution = pd.Timestamp(execution.index[0])
    sma_signals = daily_sma_signals(reference, settings.sma_days)
    line_break = daily_line_break_signals(reference, settings.reversal_lines)
    _validate_warmup(
        warmup,
        case,
        reference,
        first_execution,
        settings,
        sma_signals=sma_signals,
        line_break_signals=line_break,
    )

    signals = sma_signals if case.case_id == SMA105_LONG else line_break

    strategy = _CarryoverStrategy(
        signals, str(execution.name), case.case_id, case.kind, settings.execution_rule
    )
    run_case_id = f"{execution.name}__{case.case_id}"
    recorder = _Recorder(strategy)
    downstream: RuntimeObserver | None = None
    if observer_factory is not None:
        downstream = observer_factory(run_case_id, case, strategy)

    if downstream is None:
        observer: RuntimeObserver = recorder
    else:

        def observer(
            timestamp: Any,
            prices: Mapping[str, float],
            portfolio_snapshot: Any,
            step_fills: list[Any],
            external_flow: float,
            performance_index: float,
            is_prestart: bool,
        ) -> None:
            recorder(
                timestamp,
                prices,
                portfolio_snapshot,
                step_fills,
                external_flow,
                performance_index,
                is_prestart,
            )
            downstream(
                timestamp,
                prices,
                portfolio_snapshot,
                step_fills,
                external_flow,
                performance_index,
                is_prestart,
            )

    prices = execution.rename(str(execution.name)).to_frame()
    runtime_result = Runtime(
        strategy, settings.initial_cash, settings.runtime_config()
    ).run(prices, observer=observer)

    positions = _positions_frame(recorder.rows)
    if positions.empty:
        raise CarryoverError(f"{case_id}: no post-start observations recorded")
    recorded_index = pd.DatetimeIndex(positions["timestamp"])
    if not recorded_index.equals(runtime_result.equity.index):
        raise CarryoverError(f"{case_id}: recorder timestamps differ from Runtime equity")
    if not np.allclose(
        positions["equity"].to_numpy(dtype=float),
        runtime_result.equity.to_numpy(dtype=float),
        rtol=1e-12,
        atol=1e-6,
    ):
        raise CarryoverError(f"{case_id}: recorder equity differs from Runtime equity")

    decisions = _decisions_frame(strategy.decisions)
    if not decisions.empty:
        if not decisions["timestamp"].isin(execution.index).all():
            raise CarryoverError(f"{case_id}: decision timestamp outside execution calendar")
        if not decisions["timestamp"].is_monotonic_increasing:
            raise CarryoverError(f"{case_id}: decisions are not ordered")
        if (decisions["signal_date"] >= decisions["timestamp"]).any():
            raise CarryoverLookaheadError(
                f"{case_id}: a signal is dated on or after its execution close"
            )
    fills = _fills_frame(runtime_result.fills)
    metadata: dict[str, Any] = {
        "job_id": JOB_ID,
        "strategy_id": STRATEGY_ID,
        "revision": REVISION,
        **case.metadata(),
        **settings.metadata(),
        **(warmup.metadata() if warmup is not None else {}),
        "run_case_id": run_case_id,
        "symbol": str(execution.name),
        "reference_start": reference.index[0].date().isoformat(),
        "reference_end": reference.index[-1].date().isoformat(),
        "execution_start": execution.index[0].date().isoformat(),
        "execution_end": execution.index[-1].date().isoformat(),
        "reference_rows": int(len(reference)),
        "execution_rows": int(len(execution)),
        "typed_indicator_storage": "blocked_schema_v3_no_typed_indicator_table",
        "indicator_detail": TYPED_INDICATOR_STORAGE.detail,
    }

    return CarryoverCaseResult(
        case=case,
        run_case_id=run_case_id,
        symbol=str(execution.name),
        config=settings,
        warmup=warmup,  # type: ignore[arg-type]  # validated non-None above
        reference_close=reference,
        execution_close=execution,
        sma_signals=sma_signals,
        line_break_signals=line_break,
        signals=signals,
        result=runtime_result,
        positions=positions,
        decisions=decisions,
        fills=fills,
        metadata=metadata,
    )


# ---------------------------------------------------------------------------
# Independent C-run (historic 9-case identity x 8 frozen assets)
# ---------------------------------------------------------------------------

STUDY_SYMBOLS = ("SPY", "QQQ", "EWJ", "EWY", "EEM", "GLD", "SLV", "USO")
# Historic identity of the archived 72-case Run.  Kept exactly as written so
# old runs, their case indices and the independent 72-case verifier keep
# reading the same contract.  New Runs execute FUTURE_DEFAULT_CASE_IDS.
STUDY_CASE_IDS = tuple(
    case.case_id for case in CASE_DEFINITIONS if case.visibility != "excluded"
)
CARRYOVER_EXPECTED_CASES_PER_ASSET = 9
CARRYOVER_EXPECTED_CASES = len(STUDY_SYMBOLS) * CARRYOVER_EXPECTED_CASES_PER_ASSET
FUTURE_EXPECTED_CASES_PER_ASSET = len(FUTURE_DEFAULT_CASE_IDS)
FUTURE_EXPECTED_CASES = len(STUDY_SYMBOLS) * FUTURE_EXPECTED_CASES_PER_ASSET

APPROVED_WARMUP_SOURCE = (
    "frozen 20261129-0005/source_snapshot (Yahoo auto-adjusted OHLC)"
)
APPROVED_WARMUP_PRICE_BASIS = "yahoo_auto_adjusted_ohlc close"
APPROVED_WARMUP_BY = "user-approved C-run warm-up decision 2026-12-01"
APPROVED_WARMUP_NOTE = (
    "Only the frozen 0005 snapshot is used; no fetch, extension, splice or "
    "source mixing. The common active start is derived after every asset has a "
    "valid SMA105 prior Close and at least three confirmed 3LB lines with a "
    "nonzero prior signal."
)

ENGINE_CASE_KINDS = {
    "BH": "BH",
    "TREND2": "TREND2",
    "TREND25": "TREND25",
    "FIX80": "FIX",
    "FIXMATCH_TREND2": "FIX",
    "CONTRA2": "CONTRA2",
    "FIXMATCH_CONTRA2": "FIX",
}
MATCH_TO_BASE = {
    "FIXMATCH_TREND2": "TREND2",
    "FIXMATCH_CONTRA2": "CONTRA2",
}
CASE_EXECUTION_ORDER = (
    "BH",
    "TREND2",
    "TREND25",
    "FIX80",
    SMA105_LONG,
    LINEBREAK_LONG_CASH,
    "FIXMATCH_TREND2",
    "CONTRA2",
    "FIXMATCH_CONTRA2",
)
TRADE_TYPES = {
    "BH": "buy_and_hold",
    "FIX80": "partial",
    "FIXMATCH_TREND2": "partial",
    "TREND2": "partial",
    "TREND25": "partial",
    "CONTRA2": "partial",
    "FIXMATCH_CONTRA2": "partial",
    SMA105_LONG: "full_rotation",
    LINEBREAK_LONG_CASH: "full_rotation",
}


def validate_study_case_set() -> None:
    """Fail closed if the historic 9-case C-run identity changed."""
    expected = (
        "BH",
        "TREND2",
        "TREND25",
        "FIX80",
        "FIXMATCH_TREND2",
        SMA105_LONG,
        LINEBREAK_LONG_CASH,
        "CONTRA2",
        "FIXMATCH_CONTRA2",
    )
    if STUDY_CASE_IDS != expected:
        raise CarryoverConfigError(
            f"C-run case set changed: {STUDY_CASE_IDS!r} != {expected!r}"
        )
    if len(STUDY_CASE_IDS) != CARRYOVER_EXPECTED_CASES_PER_ASSET:
        raise CarryoverConfigError("C-run must execute exactly nine cases per asset")
    if set(STUDY_CASE_IDS) != set(CASE_EXECUTION_ORDER):
        raise CarryoverConfigError("C-run execution order must cover the case set")
    for logical in STUDY_CASE_IDS:
        if logical in EXCLUDED_CASE_IDS:
            raise CarryoverConfigError(f"{logical} is excluded from the C-run")


validate_study_case_set()


def study_case_index(symbol: str, logical_case_id: str) -> int:
    if symbol not in STUDY_SYMBOLS:
        raise CarryoverConfigError(f"unknown C-run symbol: {symbol!r}")
    try:
        logical_index = STUDY_CASE_IDS.index(logical_case_id)
    except ValueError as exc:
        raise CarryoverConfigError(f"unknown C-run case: {logical_case_id!r}") from exc
    return STUDY_SYMBOLS.index(symbol) * CARRYOVER_EXPECTED_CASES_PER_ASSET + logical_index + 1


def future_case_index(symbol: str, logical_case_id: str) -> int:
    """Deterministic index for a future Run's 8-case-per-asset layout."""

    if symbol not in STUDY_SYMBOLS:
        raise CarryoverConfigError(f"unknown C-run symbol: {symbol!r}")
    try:
        logical_index = FUTURE_DEFAULT_CASE_IDS.index(logical_case_id)
    except ValueError as exc:
        raise CarryoverConfigError(
            f"unknown future default case: {logical_case_id!r}"
        ) from exc
    return (
        STUDY_SYMBOLS.index(symbol) * FUTURE_EXPECTED_CASES_PER_ASSET
        + logical_index
        + 1
    )


def run_case_id_for(symbol: str, logical_case_id: str) -> str:
    study_case_index(symbol, logical_case_id)
    return f"{symbol}__{logical_case_id}"


def validate_study_selection(case_ids: Sequence[str]) -> tuple[str, ...]:
    """Validate an explicit logical-case selection for :func:`execute_study`."""

    selected = tuple(str(case_id) for case_id in case_ids)
    if not selected:
        raise CarryoverConfigError("a study selection must contain at least one case")
    if len(set(selected)) != len(selected):
        raise CarryoverConfigError("a study selection contains duplicate cases")
    excluded = [case_id for case_id in selected if case_id in EXCLUDED_CASE_IDS]
    if excluded:
        raise CarryoverConfigError(f"excluded cases cannot be executed: {excluded!r}")
    unknown = [case_id for case_id in selected if case_id not in STUDY_CASE_IDS]
    if unknown:
        raise CarryoverConfigError(f"unknown C-run cases: {unknown!r}")
    for logical, base in MATCH_TO_BASE.items():
        if logical in selected and base not in selected:
            raise CarryoverConfigError(
                f"{logical} requires its base case {base} in the same selection"
            )
    return selected


def study_execution_order(case_ids: Sequence[str]) -> tuple[str, ...]:
    """Return a validated selection in the deterministic dependency order."""

    selected = set(validate_study_selection(case_ids))
    return tuple(case_id for case_id in CASE_EXECUTION_ORDER if case_id in selected)


@dataclass(frozen=True)
class CarryoverInput:
    """One frozen per-asset input: full reference close plus provenance."""

    symbol: str
    close: pd.Series
    calendar: pd.DatetimeIndex
    source: str = ""
    sha256: str = ""
    rows: int = 0
    start: pd.Timestamp | None = None
    end: pd.Timestamp | None = None

    @property
    def reference_start(self) -> pd.Timestamp:
        return pd.Timestamp(self.close.index[0])

    @property
    def reference_end(self) -> pd.Timestamp:
        return pd.Timestamp(self.close.index[-1])

    @classmethod
    def from_spec(cls, spec: Any) -> "CarryoverInput":
        close = _normalize_close(spec.close.rename(spec.symbol), "reference_close")
        calendar = pd.DatetimeIndex(spec.calendar)
        if not calendar.equals(close.index):
            raise CarryoverPolicyError(
                f"{spec.symbol}: calendar differs from the reference close index"
            )
        return cls(
            symbol=str(spec.symbol),
            close=close,
            calendar=calendar,
            source=str(getattr(spec, "relative", "") or getattr(spec, "source", "")),
            sha256=str(getattr(spec, "sha256", "") or ""),
            rows=int(getattr(spec, "rows", len(close)) or len(close)),
            start=pd.Timestamp(close.index[0]),
            end=pd.Timestamp(close.index[-1]),
        )


@dataclass(frozen=True)
class CommonStartResult:
    """Derived common active start with independent archive-function evidence."""

    active_start: pd.Timestamp
    warmup_start: pd.Timestamp
    calculation_end: pd.Timestamp
    warmup_sessions: int
    sma_first_signal: pd.Timestamp
    line_break_first_signal: pd.Timestamp
    per_asset: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    derived_metadata: Mapping[str, Any] = field(default_factory=dict)

    def metadata(self) -> dict[str, Any]:
        return {
            "active_start": self.active_start.date().isoformat(),
            "active_end": self.calculation_end.date().isoformat(),
            "warmup_start": self.warmup_start.date().isoformat(),
            "warmup_sessions": int(self.warmup_sessions),
            "sma_first_signal": self.sma_first_signal.date().isoformat(),
            "line_break_first_signal": self.line_break_first_signal.date().isoformat(),
            "per_asset": {
                symbol: {
                    key: (
                        value.date().isoformat()
                        if isinstance(value, pd.Timestamp)
                        else value
                    )
                    for key, value in evidence.items()
                }
                for symbol, evidence in self.per_asset.items()
            },
            "derived": dict(self.derived_metadata),
        }


@dataclass(frozen=True)
class IndicatorArtifact:
    """One computed indicator series and its persistence metadata."""

    symbol: str
    indicator_name: str
    fingerprint: str
    metadata: Any
    frame: pd.DataFrame

    @property
    def run_case_id(self) -> str:
        logical = (
            SMA105_LONG if self.indicator_name == "sma105" else LINEBREAK_LONG_CASH
        )
        return run_case_id_for(self.symbol, logical)

    def db_metadata(self) -> Any:
        for method in ("db_fields", "metadata"):
            candidate = getattr(self.metadata, method, None)
            if callable(candidate):
                return candidate()
        if isinstance(self.metadata, Mapping):
            return dict(self.metadata)
        raise CarryoverSchemaError(
            f"{self.symbol}/{self.indicator_name}: indicator metadata is not serialisable"
        )


@dataclass(frozen=True)
class CarryoverPlan:
    """Derived execution plan shared by the runner and the native pipeline."""

    inputs: tuple[CarryoverInput, ...]
    config: CarryoverConfig
    common: CommonStartResult
    warmup: WarmupPolicy
    price_basis: str
    indicators: tuple[IndicatorArtifact, ...] = ()
    prices_by_asset: Mapping[str, pd.Series] = field(default_factory=dict)
    indicator_dependency_versions: Mapping[str, str] = field(default_factory=dict)

    @property
    def active_start(self) -> pd.Timestamp:
        return self.common.active_start

    @property
    def active_end(self) -> pd.Timestamp:
        return self.common.calculation_end

    @property
    def active_calendar(self) -> pd.DatetimeIndex:
        return self.inputs[0].close.loc[self.active_start :].index

    def execution_close(self, symbol: str) -> pd.Series:
        for spec in self.inputs:
            if spec.symbol == symbol:
                return spec.close.loc[self.active_start :]
        raise CarryoverConfigError(f"unknown C-run symbol: {symbol!r}")

    def indicator_metadata(self) -> list[Any]:
        seen: set[str] = set()
        rows: list[Any] = []
        for artifact in self.indicators:
            if artifact.fingerprint in seen:
                continue
            seen.add(artifact.fingerprint)
            rows.append(artifact.db_metadata())
        return rows

    def indicator_links(self) -> dict[str, list[str]]:
        links: dict[str, list[str]] = {}
        for artifact in self.indicators:
            links.setdefault(artifact.run_case_id, []).append(artifact.fingerprint)
        return links

    def indicator_frames(self) -> dict[str, pd.DataFrame]:
        return {artifact.fingerprint: artifact.frame for artifact in self.indicators}


@dataclass(frozen=True)
class CarryoverCase:
    """One executed C-run case with its typed result and summary row."""

    case: CaseDefinition
    run_case_id: str
    symbol: str
    kind: str
    result: BacktestResult
    positions: pd.DataFrame
    decisions: pd.DataFrame
    fills: pd.DataFrame
    summary: Mapping[str, Any]
    calibration: Mapping[str, float] | None = None


@dataclass(frozen=True)
class CarryoverStudy:
    """Result of executing the approved C-run over already loaded inputs."""

    plan: CarryoverPlan
    cases: tuple[CarryoverCase, ...]
    calibration: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    case_ids: tuple[str, ...] = ()

    @property
    def selected_case_ids(self) -> tuple[str, ...]:
        return self.case_ids or STUDY_CASE_IDS

    @property
    def active_start(self) -> pd.Timestamp:
        return self.plan.active_start

    @property
    def active_end(self) -> pd.Timestamp:
        return self.plan.active_end

    def case(self, run_case_id: str) -> CarryoverCase:
        for item in self.cases:
            if item.run_case_id == run_case_id:
                return item
        raise CarryoverConfigError(f"unknown C-run case id: {run_case_id!r}")

    def metadata(self) -> dict[str, Any]:
        selected = self.selected_case_ids
        return {
            "study": "gold_trend_research_C",
            "symbols": list(STUDY_SYMBOLS),
            "case_ids": list(selected),
            "cases_per_asset": len(selected),
            "expected_cases": len(STUDY_SYMBOLS) * len(selected),
            "excluded_case_ids": list(EXCLUDED_CASE_IDS),
            "retired_case_ids": list(RETIRED_CASE_IDS),
            "historic_case_ids": list(STUDY_CASE_IDS),
            "historic_expected_cases": CARRYOVER_EXPECTED_CASES,
            **self.plan.common.metadata(),
            **self.plan.warmup.metadata(),
            **self.plan.config.metadata(),
            "indicator_fingerprints": {
                artifact.symbol: artifact.fingerprint
                for artifact in self.plan.indicators
            },
            "calibration": {symbol: dict(row) for symbol, row in self.calibration.items()},
        }


def _indicator_api(indicator_methods: Any | None) -> Any:
    if indicator_methods is not None:
        return indicator_methods
    try:
        from backtest_lab.strategies.gold_trend_research import indicator_methods
    except ImportError as exc:  # pragma: no cover - rollout guard
        raise CarryoverPolicyError(
            "indicator_methods API is not importable; the approved C-run common "
            "start and indicator metadata cannot be derived"
        ) from exc
    return indicator_methods


def _ordered_inputs(inputs: Sequence[CarryoverInput]) -> tuple[CarryoverInput, ...]:
    by_symbol = {spec.symbol: spec for spec in inputs}
    if len(by_symbol) != len(inputs):
        raise CarryoverPolicyError("C-run inputs contain duplicate symbols")
    if set(by_symbol) != set(STUDY_SYMBOLS):
        missing = sorted(set(STUDY_SYMBOLS) - set(by_symbol))
        extra = sorted(set(by_symbol) - set(STUDY_SYMBOLS))
        raise CarryoverPolicyError(
            f"C-run requires exactly the eight frozen assets; missing={missing}, "
            f"extra={extra}"
        )
    ordered = tuple(by_symbol[symbol] for symbol in STUDY_SYMBOLS)
    calendar = ordered[0].calendar
    if not calendar.equals(ordered[0].close.index):
        raise CarryoverPolicyError("the calendar must equal the reference close index")
    for spec in ordered[1:]:
        if not spec.calendar.equals(calendar):
            raise CarryoverPolicyError(
                f"{spec.symbol}: calendar differs from {ordered[0].symbol}; a shared "
                "session calendar is required for a common active start"
            )
    return ordered


def _archived_signal_evidence(
    spec: CarryoverInput,
    *,
    sma_days: int,
    reversal_lines: int,
    min_confirmed_blocks: int,
) -> dict[str, Any]:
    sma = daily_sma_signals(spec.close, sma_days)
    line_break = daily_line_break_signals(spec.close, reversal_lines)
    calendar = spec.calendar
    sma_first = next(
        (pd.Timestamp(date) for date in sma.index if pd.notna(sma.loc[date, "sma105"])),
        None,
    )
    line_break_first = next(
        (
            pd.Timestamp(date)
            for date, row in line_break.iterrows()
            if int(row["direction"]) != 0
            and int(row["confirmed_lines"]) >= min_confirmed_blocks
        ),
        None,
    )
    first_active = None
    for position in range(1, len(calendar)):
        prior = calendar[position - 1]
        valid_sma = pd.notna(sma.loc[prior, "sma105"])
        state = line_break.loc[prior]
        valid_line_break = (
            int(state["direction"]) != 0
            and int(state["confirmed_lines"]) >= min_confirmed_blocks
        )
        if valid_sma and valid_line_break:
            first_active = pd.Timestamp(calendar[position])
            break
    return {
        "sma_first_signal": sma_first,
        "line_break_first_signal": line_break_first,
        "first_active_session": first_active,
        "prior_confirmed_lines": int(
            line_break.loc[calendar[calendar.get_loc(first_active) - 1], "confirmed_lines"]
        )
        if first_active is not None
        else None,
    }


def verify_common_active_start(
    inputs: Sequence[CarryoverInput],
    active_start: pd.Timestamp,
    *,
    sma_days: int = SMA_DAYS,
    reversal_lines: int = DEFAULT_REVERSAL_LINES,
    min_confirmed_blocks: int = 3,
) -> CommonStartResult:
    """Independently prove the approved eligible-prior-signal condition.

    The archived SMA105 and 3LB functions are recalculated from the same frozen
    closes; no date is hardcoded and any disagreement fails closed.
    """
    ordered = _ordered_inputs(inputs)
    start = pd.Timestamp(active_start)
    calendar = ordered[0].calendar
    if start not in calendar:
        raise CarryoverPolicyError(
            f"common active start {start.date()} is not an eligible session"
        )
    position = int(calendar.get_loc(start))
    if position < 1:
        raise CarryoverPolicyError(
            "common active start requires a completed prior session"
        )
    per_asset: dict[str, Mapping[str, Any]] = {}
    sma_first_dates: list[pd.Timestamp] = []
    line_break_first_dates: list[pd.Timestamp] = []
    first_eligible: list[pd.Timestamp] = []
    for spec in ordered:
        evidence = _archived_signal_evidence(
            spec,
            sma_days=sma_days,
            reversal_lines=reversal_lines,
            min_confirmed_blocks=min_confirmed_blocks,
        )
        first = evidence["first_active_session"]
        if first is None:
            raise CarryoverPolicyError(
                f"{spec.symbol}: never reaches a valid SMA105 prior Close and "
                f"{min_confirmed_blocks} confirmed 3LB lines before a next session"
            )
        first_eligible.append(pd.Timestamp(first))
        if evidence["sma_first_signal"] is None or evidence["line_break_first_signal"] is None:
            raise CarryoverPolicyError(
                f"{spec.symbol}: the approved indicators are incomplete"
            )
        sma_first_dates.append(pd.Timestamp(evidence["sma_first_signal"]))
        line_break_first_dates.append(
            pd.Timestamp(evidence["line_break_first_signal"])
        )
        per_asset[spec.symbol] = {
            **{
                key: value
                for key, value in evidence.items()
                if key not in {"sma_first_signal", "line_break_first_signal"}
            },
            "sma_first_signal": pd.Timestamp(evidence["sma_first_signal"]),
            "line_break_first_signal": pd.Timestamp(
                evidence["line_break_first_signal"]
            ),
        }
    earliest_common = max(first_eligible)
    if start != earliest_common:
        raise CarryoverPolicyError(
            f"first common eligible session is {earliest_common.date()}, not the "
            f"supplied common active start {start.date()}"
        )
    prior_session = pd.Timestamp(calendar[position - 1])
    for spec in ordered:
        sma = daily_sma_signals(spec.close, sma_days)
        line_break = daily_line_break_signals(spec.close, reversal_lines)
        state = line_break.loc[prior_session]
        if pd.isna(sma.loc[prior_session, "sma105"]):
            raise CarryoverPolicyError(
                f"{spec.symbol}: no valid SMA105 prior signal at "
                f"{prior_session.date()}"
            )
        if (
            int(state["confirmed_lines"]) < min_confirmed_blocks
            or int(state["direction"]) == 0
        ):
            raise CarryoverPolicyError(
                f"{spec.symbol}: fewer than {min_confirmed_blocks} confirmed 3LB "
                f"lines or no prior signal at {prior_session.date()}"
            )
    return CommonStartResult(
        active_start=start,
        warmup_start=pd.Timestamp(calendar[0]),
        calculation_end=pd.Timestamp(calendar[-1]),
        warmup_sessions=position,
        sma_first_signal=max(sma_first_dates),
        line_break_first_signal=max(line_break_first_dates),
        per_asset=per_asset,
        derived_metadata={"source": "archived daily_sma_signals/daily_line_break_signals"},
    )


def derive_common_active_start(
    inputs: Sequence[CarryoverInput],
    *,
    indicator_methods: Any | None = None,
    asset_id_for: Callable[[str], str] | None = None,
    sma_days: int = SMA_DAYS,
    reversal_lines: int = DEFAULT_REVERSAL_LINES,
    min_confirmed_blocks: int = 3,
) -> tuple[CommonStartResult, Any]:
    """Ask the IndicatorMethods API, then prove the result independently."""
    ordered = _ordered_inputs(inputs)
    api = _indicator_api(indicator_methods)
    if asset_id_for is None:
        closes = {spec.symbol: spec.close for spec in ordered}
    else:
        closes = {asset_id_for(spec.symbol): spec.close for spec in ordered}
    compute = getattr(api, "methods_for_assets", None)
    methods = compute(closes) if callable(compute) else closes
    derive = getattr(api, "derive_common_active_start", None)
    if not callable(derive):  # pragma: no cover - rollout guard
        raise CarryoverPolicyError(
            "indicator_methods.derive_common_active_start is unavailable"
        )
    derived = derive(
        methods,
        min_confirmed_blocks=min_confirmed_blocks,
        expected_asset_count=len(closes),
    )
    raw_start = getattr(derived, "active_start", None)
    if raw_start is None:
        raw_start = getattr(derived, "active_start_iso", None)
    if raw_start is None:
        raise CarryoverPolicyError(
            "indicator_methods did not return a common active start"
        )
    active = pd.Timestamp(raw_start)
    evidence = verify_common_active_start(
        ordered,
        active,
        sma_days=sma_days,
        reversal_lines=reversal_lines,
        min_confirmed_blocks=min_confirmed_blocks,
    )
    reported_sessions = getattr(derived, "warmup_sessions", None)
    if reported_sessions is not None and int(reported_sessions) != evidence.warmup_sessions:
        raise CarryoverPolicyError(
            "indicator_methods warmup_sessions disagree with the archived-function "
            f"evidence: {reported_sessions} != {evidence.warmup_sessions}"
        )
    merged = CommonStartResult(
        active_start=evidence.active_start,
        warmup_start=evidence.warmup_start,
        calculation_end=evidence.calculation_end,
        warmup_sessions=evidence.warmup_sessions,
        sma_first_signal=evidence.sma_first_signal,
        line_break_first_signal=evidence.line_break_first_signal,
        per_asset=evidence.per_asset,
        derived_metadata={
            "source": "IndicatorMethods.derive_common_active_start+archived_replay",
            "api": type(api).__name__,
        },
    )
    return merged, methods


def approved_warmup_policy(common: CommonStartResult) -> WarmupPolicy:
    """Return the user-approved frozen warm-up policy for a derived start."""
    return WarmupPolicy(
        approved=True,
        source=APPROVED_WARMUP_SOURCE,
        price_basis=APPROVED_WARMUP_PRICE_BASIS,
        start=common.warmup_start,
        approved_by=APPROVED_WARMUP_BY,
        active_start=common.active_start,
        line_break_initialization=FIRST_REFERENCE_CLOSE_BASELINE,
        note=APPROVED_WARMUP_NOTE,
    )


def _indicator_frame(methods: Any, indicator_name: str) -> pd.DataFrame:
    frames = getattr(methods, "frames", None)
    if isinstance(frames, Mapping) and indicator_name in frames:
        return frames[indicator_name]
    attribute = getattr(methods, indicator_name, None)
    if isinstance(attribute, pd.DataFrame):
        return attribute
    raise CarryoverSchemaError(
        f"indicator method object has no {indicator_name!r} frame"
    )


def _build_indicator_artifacts(
    methods: Mapping[str, Any] | None,
    *,
    asset_id_for: Callable[[str], str] | None,
    active_start: pd.Timestamp,
    calculation_end: pd.Timestamp,
    config: CarryoverConfig,
    price_basis: str,
    dependency_versions: Mapping[str, str] | None,
) -> tuple[IndicatorArtifact, ...]:
    if methods is None:
        return ()
    artifacts: list[IndicatorArtifact] = []
    for symbol in STUDY_SYMBOLS:
        key = asset_id_for(symbol) if asset_id_for is not None else symbol
        if key not in methods:
            raise CarryoverPolicyError(
                f"indicator methods missing for {symbol} ({key})"
            )
        method = methods[key]
        metadata_builder = getattr(method, "series_metadata", None)
        if not callable(metadata_builder):
            raise CarryoverSchemaError(
                f"{symbol}: indicator method has no series_metadata()"
            )
        scopes = (
            ("sma105", {"days": int(config.sma_days)}),
            ("line_break_3", {"reversal_lines": int(config.reversal_lines)}),
        )
        for indicator_name, parameters in scopes:
            metadata = metadata_builder(
                indicator_name,
                price_basis=price_basis,
                calculation_start=active_start,
                calculation_end=calculation_end,
                parameters=parameters,
                dependency_versions=dependency_versions,
            )
            fingerprint = str(getattr(metadata, "fingerprint", "") or "")
            if not fingerprint:
                raise CarryoverSchemaError(
                    f"{symbol}/{indicator_name}: missing indicator fingerprint"
                )
            artifacts.append(
                IndicatorArtifact(
                    symbol=symbol,
                    indicator_name=indicator_name,
                    fingerprint=fingerprint,
                    metadata=metadata,
                    frame=_indicator_frame(method, indicator_name),
                )
            )
    return tuple(artifacts)


def plan_study(
    inputs: Sequence[CarryoverInput],
    *,
    config: CarryoverConfig | None = None,
    indicator_methods: Any | None = None,
    common_start: pd.Timestamp | str | None = None,
    price_basis: str = APPROVED_WARMUP_PRICE_BASIS,
    asset_id_for: Callable[[str], str] | None = None,
    dependency_versions: Mapping[str, str] | None = None,
    sma_days: int = SMA_DAYS,
    reversal_lines: int = DEFAULT_REVERSAL_LINES,
    min_confirmed_blocks: int = 3,
) -> CarryoverPlan:
    """Derive the common active start and indicator plan without trading."""
    settings = config or CarryoverConfig()
    settings.assert_study_costs()
    ordered = _ordered_inputs(tuple(inputs))
    if common_start is not None:
        common = verify_common_active_start(
            ordered,
            pd.Timestamp(common_start),
            sma_days=sma_days,
            reversal_lines=reversal_lines,
            min_confirmed_blocks=min_confirmed_blocks,
        )
        methods = None
        if indicator_methods is not None:
            api = _indicator_api(indicator_methods)
            compute = getattr(api, "methods_for_assets", None)
            if callable(compute):
                if asset_id_for is None:
                    closes = {spec.symbol: spec.close for spec in ordered}
                else:
                    closes = {
                        asset_id_for(spec.symbol): spec.close for spec in ordered
                    }
                methods = compute(closes)
    else:
        common, methods = derive_common_active_start(
            ordered,
            indicator_methods=indicator_methods,
            asset_id_for=asset_id_for,
            sma_days=sma_days,
            reversal_lines=reversal_lines,
            min_confirmed_blocks=min_confirmed_blocks,
        )
    artifacts = _build_indicator_artifacts(
        methods
        if isinstance(methods, Mapping)
        and all(hasattr(method, "series_metadata") for method in methods.values())
        else None,
        asset_id_for=asset_id_for,
        active_start=common.active_start,
        calculation_end=common.calculation_end,
        config=settings,
        price_basis=price_basis,
        dependency_versions=dependency_versions,
    )
    if asset_id_for is None:
        prices_by_asset = {spec.symbol: spec.close for spec in ordered}
    else:
        prices_by_asset = {
            asset_id_for(spec.symbol): spec.close for spec in ordered
        }
    return CarryoverPlan(
        inputs=ordered,
        config=settings,
        common=common,
        warmup=approved_warmup_policy(common),
        price_basis=price_basis,
        indicators=artifacts,
        prices_by_asset=prices_by_asset,
        indicator_dependency_versions=dict(dependency_versions or {}),
    )


def _summary_for_case(
    *,
    case_index: int,
    case: CaseDefinition,
    symbol: str,
    kind: str,
    fixed_target: float | None,
    base_case_id: str | None,
    calibration: Mapping[str, float] | None,
    result: BacktestResult,
    positions: pd.DataFrame,
    decisions: pd.DataFrame,
    fills: pd.DataFrame,
) -> dict[str, Any]:
    from backtest_lab.strategies.gold_trend_research import concept_run

    summary = concept_run._summary_row(
        case_index=case_index,
        case_id=run_case_id_for(symbol, case.case_id),
        symbol=symbol,
        kind=kind,
        label=case.label,
        fixed_target=fixed_target,
        base_case_id=base_case_id,
        is_calibrated_match=calibration is not None,
        calibration=dict(calibration) if calibration is not None else None,
        result=result,
        positions=positions,
        decisions=decisions,
        fills=fills,
    )
    summary.update(
        {
            "logical_case_id": case.case_id,
            "visibility": case.visibility,
            "ex_post": bool(case.ex_post),
            "source_case_id": case.source_case_id,
            "trade_type": TRADE_TYPES[case.case_id],
            "variant": "carryover_c",
        }
    )
    return summary


def _assert_active_window_only(
    run_case_id: str,
    active_start: pd.Timestamp,
    positions: pd.DataFrame,
    fills: pd.DataFrame,
) -> None:
    if positions.empty:
        raise CarryoverError(f"{run_case_id}: no active observations")
    if pd.Timestamp(positions["timestamp"].iloc[0]) != active_start:
        raise CarryoverError(
            f"{run_case_id}: first observation is not the common active start"
        )
    if pd.Timestamp(positions["timestamp"].min()) < active_start:
        raise CarryoverError(f"{run_case_id}: valuation before the active start")
    if not fills.empty and pd.Timestamp(fills["timestamp"].min()) < active_start:
        raise CarryoverError(f"{run_case_id}: trade before the active start")


def _execute_engine_case(
    symbol: str,
    logical: str,
    plan: CarryoverPlan,
    *,
    fixed_target: float | None,
    case_index: int,
    observer_factory: "StudyObserverFactory | None",
) -> tuple[dict[str, Any], dict[str, Any], float | None]:
    from backtest_lab.strategies.gold_trend_research import concept_engine

    case = case_definition(logical)
    kind = ENGINE_CASE_KINDS[logical]
    run_case_id = run_case_id_for(symbol, logical)
    execution = plan.execution_close(symbol)

    factory = None
    if observer_factory is not None:
        def factory(_symbol: str, strategy: Any) -> RuntimeObserver | None:
            return observer_factory(run_case_id, case, symbol, kind, strategy)

    payload = concept_engine.run_case(
        symbol,
        execution,
        kind,
        fixed_target=fixed_target,
        observer_factory=factory,
    )
    summary = _summary_for_case(
        case_index=case_index,
        case=case,
        symbol=symbol,
        kind=kind,
        fixed_target=fixed_target,
        base_case_id=None,
        calibration=None,
        result=payload["result"],
        positions=payload["positions"],
        decisions=payload["decisions"],
        fills=payload["fills"],
    )
    _assert_active_window_only(
        run_case_id, plan.active_start, payload["positions"], payload["fills"]
    )
    return payload, summary, fixed_target


def _execute_carryover_case(
    symbol: str,
    logical: str,
    plan: CarryoverPlan,
    *,
    case_index: int,
    observer_factory: "StudyObserverFactory | None",
) -> tuple[CarryoverCaseResult, dict[str, Any]]:
    case = case_definition(logical)
    run_case_id = run_case_id_for(symbol, logical)
    reference = next(spec.close for spec in plan.inputs if spec.symbol == symbol)
    execution = plan.execution_close(symbol)

    factory = None
    if observer_factory is not None:
        def factory(_run_case_id: str, _case: CaseDefinition, strategy: Any) -> RuntimeObserver | None:
            return observer_factory(run_case_id, case, symbol, case.kind, strategy)

    payload = run_carryover_case(
        logical,
        reference,
        execution,
        warmup=plan.warmup,
        config=plan.config,
        observer_factory=factory,
    )
    summary = _summary_for_case(
        case_index=case_index,
        case=case,
        symbol=symbol,
        kind=case.kind,
        fixed_target=None,
        base_case_id=None,
        calibration=None,
        result=payload.result,
        positions=payload.positions,
        decisions=payload.decisions,
        fills=payload.fills,
    )
    _assert_active_window_only(
        run_case_id, plan.active_start, payload.positions, payload.fills
    )
    return payload, summary


def _execute_match_case(
    symbol: str,
    logical: str,
    plan: CarryoverPlan,
    *,
    case_index: int,
    base_case: CarryoverCase,
    observer_factory: "StudyObserverFactory | None",
) -> tuple[dict[str, Any], dict[str, Any], dict[str, float]]:
    from backtest_lab.strategies.gold_trend_research import concept_engine

    desired = float(base_case.positions["actual_weight"].astype(float).mean())
    if not math.isfinite(desired) or not 0.0 <= desired <= 1.0:
        raise CarryoverError(
            f"{base_case.run_case_id}: invalid desired exposure {desired!r}"
        )
    execution = plan.execution_close(symbol)
    calibration = concept_engine.calibrate(symbol, execution, desired)
    target = float(calibration["target"])
    achieved = float(calibration["achieved"])
    if not 0.0 <= target <= 1.0:
        raise CarryoverError(f"{logical} {symbol}: calibrated target outside [0,1]")

    case = case_definition(logical)
    kind = "FIX"
    run_case_id = run_case_id_for(symbol, logical)
    factory = None
    if observer_factory is not None:
        def factory(_symbol: str, strategy: Any) -> RuntimeObserver | None:
            return observer_factory(run_case_id, case, symbol, kind, strategy)

    payload = concept_engine.run_case(
        symbol,
        execution,
        kind,
        fixed_target=target,
        observer_factory=factory,
    )
    actual = float(payload["positions"]["actual_weight"].astype(float).mean())
    reconciliation = actual - achieved
    if not math.isclose(reconciliation, 0.0, rel_tol=1e-5, abs_tol=1e-6):
        raise CarryoverError(
            f"{run_case_id}: calibrated run exposure {actual} does not match "
            f"calibrate() achieved {achieved}"
        )
    calibration_row = {
        "desired": desired,
        "desired_exposure": desired,
        "target": target,
        "achieved": achieved,
        "difference": float(calibration["difference"]),
        "difference_achieved_minus_desired": float(
            calibration.get("difference_achieved_minus_desired", achieved - desired)
        ),
        "calibration_achieved_run": actual,
        "calibration_reconciliation_error": reconciliation,
    }
    summary = _summary_for_case(
        case_index=case_index,
        case=case,
        symbol=symbol,
        kind=kind,
        fixed_target=target,
        base_case_id=base_case.run_case_id,
        calibration=calibration_row,
        result=payload["result"],
        positions=payload["positions"],
        decisions=payload["decisions"],
        fills=payload["fills"],
    )
    _assert_active_window_only(
        run_case_id, plan.active_start, payload["positions"], payload["fills"]
    )
    return payload, summary, calibration_row


StudyObserverFactory = Callable[
    [str, CaseDefinition, str, str, Any], RuntimeObserver | None
]
StudyFinishCallback = Callable[[str, BacktestResult, Mapping[str, Any]], None]


def execute_study(
    plan: CarryoverPlan,
    *,
    case_ids: Sequence[str] | None = None,
    observer_factory: StudyObserverFactory | None = None,
    finish_case: StudyFinishCallback | None = None,
) -> CarryoverStudy:
    """Execute the default future C-run from an already derived plan.

    The future default is six public plus two private Contra cases per asset;
    FIXMATCH_TREND2 is retired from new executions but remains available by
    passing ``case_ids=STUDY_CASE_IDS`` for a historic 72-case replay.  Every
    case starts with independent initial capital at the common active start.
    No trade or valuation occurs in the warm-up window; the archived signals
    read only the prior eligible Close and fills occur at the next eligible
    Close.  Costs are the study 5 bps one way for every case.
    """
    if not isinstance(plan, CarryoverPlan):
        raise TypeError("execute_study requires a CarryoverPlan from plan_study")
    requested = tuple(
        FUTURE_DEFAULT_CASE_IDS if case_ids is None else case_ids
    )
    selected = study_execution_order(requested)
    historic = set(selected) == set(STUDY_CASE_IDS)
    stored_selection = STUDY_CASE_IDS if historic else selected
    legacy_layout = any(
        case_id not in FUTURE_DEFAULT_CASE_IDS for case_id in selected
    )
    case_index_for = study_case_index if legacy_layout else future_case_index
    expected_cases = len(STUDY_SYMBOLS) * len(selected)
    active_start = plan.active_start
    cases: list[CarryoverCase] = []
    calibration: dict[str, dict[str, float]] = {}
    by_symbol: dict[str, dict[str, CarryoverCase]] = {}
    for symbol in STUDY_SYMBOLS:
        by_symbol[symbol] = {}
        for logical in selected:
            case = case_definition(logical)
            case_index = case_index_for(symbol, logical)
            if logical in MATCH_TO_BASE:
                base = by_symbol[symbol][MATCH_TO_BASE[logical]]
                payload, summary, calibration_row = _execute_match_case(
                    symbol,
                    logical,
                    plan,
                    case_index=case_index,
                    base_case=base,
                    observer_factory=observer_factory,
                )
                calibration[f"{symbol}__{logical}"] = calibration_row
                item = CarryoverCase(
                    case=case,
                    run_case_id=run_case_id_for(symbol, logical),
                    symbol=symbol,
                    kind="FIX",
                    result=payload["result"],
                    positions=payload["positions"],
                    decisions=payload["decisions"],
                    fills=payload["fills"],
                    summary=summary,
                    calibration=calibration_row,
                )
            elif logical in CARRYOVER_CASE_IDS:
                payload, summary = _execute_carryover_case(
                    symbol,
                    logical,
                    plan,
                    case_index=case_index,
                    observer_factory=observer_factory,
                )
                item = CarryoverCase(
                    case=case,
                    run_case_id=payload.run_case_id,
                    symbol=symbol,
                    kind=case.kind,
                    result=payload.result,
                    positions=payload.positions,
                    decisions=payload.decisions,
                    fills=payload.fills,
                    summary=summary,
                )
            else:
                fixed_target = 0.80 if logical == "FIX80" else None
                payload, summary, _ = _execute_engine_case(
                    symbol,
                    logical,
                    plan,
                    fixed_target=fixed_target,
                    case_index=case_index,
                    observer_factory=observer_factory,
                )
                item = CarryoverCase(
                    case=case,
                    run_case_id=run_case_id_for(symbol, logical),
                    symbol=symbol,
                    kind=ENGINE_CASE_KINDS[logical],
                    result=payload["result"],
                    positions=payload["positions"],
                    decisions=payload["decisions"],
                    fills=payload["fills"],
                    summary=summary,
                )
            by_symbol[symbol][logical] = item
            cases.append(item)
            if finish_case is not None:
                finish_case(item.run_case_id, item.result, item.summary)
    if len(cases) != expected_cases:
        raise CarryoverError(
            f"expected {expected_cases} C-run cases, executed {len(cases)}"
        )
    run_case_ids = {item.run_case_id for item in cases}
    if len(run_case_ids) != expected_cases:
        raise CarryoverError("duplicate C-run case identifiers")
    for symbol in STUDY_SYMBOLS:
        executed = {item.case.case_id for item in cases if item.symbol == symbol}
        if executed != set(selected):
            raise CarryoverError(
                f"{symbol}: executed case set differs from the approved selection"
            )
    return CarryoverStudy(
        plan=plan,
        cases=tuple(cases),
        calibration=calibration,
        case_ids=stored_selection,
    )


def execute_study_from_inputs(
    inputs: Sequence[CarryoverInput],
    *,
    config: CarryoverConfig | None = None,
    indicator_methods: Any | None = None,
    common_start: pd.Timestamp | str | None = None,
    price_basis: str = APPROVED_WARMUP_PRICE_BASIS,
    asset_id_for: Callable[[str], str] | None = None,
    dependency_versions: Mapping[str, str] | None = None,
    case_ids: Sequence[str] | None = None,
    observer_factory: StudyObserverFactory | None = None,
    finish_case: StudyFinishCallback | None = None,
) -> CarryoverStudy:
    """Plan and execute a C-run from frozen inputs loaded once.

    ``case_ids`` defaults to the future selection; pass ``STUDY_CASE_IDS`` for
    an explicit historic 72-case replay.
    """
    plan = plan_study(
        inputs,
        config=config,
        indicator_methods=indicator_methods,
        common_start=common_start,
        price_basis=price_basis,
        asset_id_for=asset_id_for,
        dependency_versions=dependency_versions,
    )
    return execute_study(
        plan,
        case_ids=case_ids,
        observer_factory=observer_factory,
        finish_case=finish_case,
    )
