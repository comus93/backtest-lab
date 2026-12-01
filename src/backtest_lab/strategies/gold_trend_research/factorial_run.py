"""Isolated Momentum Trend factorial runner.

This module executes the 3 x 2 x 4 x 6 factorial experiment requested for
gold_trend_research/r01 plus six per-asset controls. It does not modify the
existing strategy revision, archived runs, automation registry or reporting.

Design conventions
------------------
* Inputs are the frozen expanded-run snapshots under
  ``runs/gold_trend_research/r01/20261128-0002/assets/<asset>/input_prices.csv``.
  Each file is copied byte-for-byte into the new run and its original SHA256 is
  recorded in the manifest.
* Active dates are inclusive: 2016-11-21 through 2026-11-20.
* Every case starts with USD 1,000,000 and fractional shares. Runtime applies
  a 0.015% fee and 3.5 bps adverse slippage (0.00035 price rate) to actual
  traded notional. Reference and executed prices are both archived.
* Strategy decisions use the same active Close for signal and execution. This
  is an explicit modeling assumption, not an intraday claim.
* Primary annualized turnover includes every executed fill, including the
  initial portfolio construction fill. It is two-way notional (buy + sell)
  divided by time-weighted average daily NAV and annualized with calendar time
  (365.25 days/year). A secondary ex-initial figure is also reported because
  the canonical monthly turnover helper excludes the first active fill.
* No report is generated. The CSV layout is intended to feed a later
  ChartComposer adapter without re-running the backtests.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import platform
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from backtest_lab.analysis import average_monthly_turnover, raw_ffn_stats, stat_value
from backtest_lab.core import Order, Runtime, RuntimeConfig, StrategyContext
from backtest_lab.strategies.gold_trend_research.factorial import FactorialStrategy

REPO_ROOT = Path(__file__).resolve().parents[4]
STRATEGY_ID = "gold_trend_research"
REVISION = "r01"
JOB_ID = "backtest-lab-mcsvr-20261129-momentum-factorial-01"

DEFAULT_SNAPSHOT_ROOT = REPO_ROOT / "runs" / STRATEGY_ID / REVISION / "20261128-0002" / "assets"
DEFAULT_OUTPUT_DIR = REPO_ROOT / "runs" / STRATEGY_ID / REVISION / "20261129-0004"

START = pd.Timestamp("2016-11-21")
END = pd.Timestamp("2026-11-20")
INITIAL_CASH = 1_000_000.0
INITIAL_TARGET = 0.60
FIXED_BENCHMARK_TARGET = 0.80

FEE_RATE = 0.00015
SLIPPAGE_BPS = 3.5          # 3.5 bps == 0.00035 price rate
SLIPPAGE_RATE = SLIPPAGE_BPS / 10_000.0
RUNTIME_CONFIG = RuntimeConfig(
    fee_rate=FEE_RATE,
    slippage_bps=SLIPPAGE_BPS,
    initial_performance=100.0,
    constrain_buys_to_cash=True,
)

RULES = ("M", "W", "D", "B03", "B05", "B10")
RULE_LABELS = {
    "M": "Monthly first session",
    "W": "Weekly first session (Monday-start week)",
    "D": "Every session",
    "B03": "Symmetric +/-3% band",
    "B05": "Symmetric +/-5% band",
    "B10": "Symmetric +/-10% band",
}
BAND_THRESHOLDS = {"B03": 0.03, "B05": 0.05, "B10": 0.10}
K_UP_VALUES = (2.0, 2.5)
K_DOWN_VALUES = (1.5, 2.0, 2.5, 3.0)
FACTORIAL_CASES_PER_ASSET = len(RULES) * len(K_UP_VALUES) * len(K_DOWN_VALUES)
EXPECTED_STRATEGY_CASES = 3 * FACTORIAL_CASES_PER_ASSET
EXPECTED_BENCHMARK_CASES = 6
EXPECTED_TOTAL_CASES = EXPECTED_STRATEGY_CASES + EXPECTED_BENCHMARK_CASES


@dataclass(frozen=True)
class AssetSpec:
    asset_id: str
    label: str
    symbol: str


@dataclass(frozen=True)
class CaseSpec:
    case_index: int
    case_id: str
    case_kind: str
    asset: AssetSpec
    rule: str | None
    k_up: float | None
    k_down: float | None
    initial_target: float
    display_name: str
    rule_label: str


@dataclass(frozen=True)
class LoadedInput:
    asset: AssetSpec
    close: pd.Series
    metadata: dict[str, object]


ASSETS = (
    AssetSpec("gold", "Gold", "GLD"),
    AssetSpec("sp500", "S&P 500", "SPY"),
    AssetSpec("silver", "Silver", "SLV"),
)


class BuyAndHold:
    """Small local benchmark; buys once at the first active Close."""

    def __init__(self, symbol: str) -> None:
        self.symbol = symbol
        self.target = 1.0
        self.decisions: list[dict[str, object]] = []
        self._done = False

    def on_step(self, context: StrategyContext) -> list[Order]:
        if self._done:
            return []
        self._done = True
        price = float(context.prices[self.symbol])
        nav = float(context.portfolio.value(context.prices))
        held = float(context.portfolio.quantity(self.symbol))
        self.decisions.append(
            {
                "date": pd.Timestamp(context.timestamp),
                "prior_ref_close": None,
                "close": price,
                "sampled_return": 0.0,
                "applied_k": 0.0,
                "previous_target": 1.0,
                "new_target": 1.0,
                "pretrade_weight": 0.0 if nav == 0 else held * price / nav,
                "trigger_type": "initial",
            }
        )
        self.target = 1.0
        quantity = nav / price - held
        if abs(quantity) <= 1e-9:
            return []
        return [Order(self.symbol, "buy" if quantity > 0 else "sell", abs(quantity))]


class FixedWeightMonthly:
    """Local 80/20 control: target on the first active Close and each new month."""

    def __init__(self, symbol: str, target: float = FIXED_BENCHMARK_TARGET) -> None:
        self.symbol = symbol
        self.target = float(target)
        self.decisions: list[dict[str, object]] = []
        self._last_month: pd.Period | None = None
        self._last_price: float | None = None

    def on_step(self, context: StrategyContext) -> list[Order]:
        timestamp = pd.Timestamp(context.timestamp)
        month = timestamp.to_period("M")
        if self._last_month == month:
            return []
        is_initial = self._last_month is None
        self._last_month = month
        price = float(context.prices[self.symbol])
        nav = float(context.portfolio.value(context.prices))
        held = float(context.portfolio.quantity(self.symbol))
        prior_ref = self._last_price
        sampled_return = 0.0 if prior_ref is None else price / prior_ref - 1.0
        self._last_price = price
        self.decisions.append(
            {
                "date": timestamp,
                "prior_ref_close": prior_ref,
                "close": price,
                "sampled_return": sampled_return,
                "applied_k": 0.0,
                "previous_target": self.target,
                "new_target": self.target,
                "pretrade_weight": 0.0 if nav == 0 else held * price / nav,
                "trigger_type": "initial" if is_initial else "monthly",
            }
        )
        quantity = self.target * nav / price - held
        if abs(quantity) <= 1e-9:
            return []
        return [Order(self.symbol, "buy" if quantity > 0 else "sell", abs(quantity))]


def _slug_k(value: float) -> str:
    return f"{value:g}"


def build_case_specs() -> list[CaseSpec]:
    """Build the deterministic 150-case catalog: 144 factorial + 6 controls."""
    cases: list[CaseSpec] = []
    index = 0
    for asset in ASSETS:
        for rule in RULES:
            for k_up in K_UP_VALUES:
                for k_down in K_DOWN_VALUES:
                    index += 1
                    case_id = f"{asset.asset_id}__{rule}__kup{_slug_k(k_up)}__kdown{_slug_k(k_down)}"
                    display = (
                        f"{asset.label} Momentum {rule} "
                        f"k_up={_slug_k(k_up)} k_down={_slug_k(k_down)}"
                    )
                    cases.append(
                        CaseSpec(
                            case_index=index,
                            case_id=case_id,
                            case_kind="factorial",
                            asset=asset,
                            rule=rule,
                            k_up=float(k_up),
                            k_down=float(k_down),
                            initial_target=INITIAL_TARGET,
                            display_name=display,
                            rule_label=RULE_LABELS[rule],
                        )
                    )
        index += 1
        cases.append(
            CaseSpec(
                case_index=index,
                case_id=f"{asset.asset_id}__BH",
                case_kind="benchmark",
                asset=asset,
                rule="BH",
                k_up=None,
                k_down=None,
                initial_target=1.0,
                display_name=f"{asset.label} Buy & Hold",
                rule_label="Buy & Hold",
            )
        )
        index += 1
        cases.append(
            CaseSpec(
                case_index=index,
                case_id=f"{asset.asset_id}__FIX80M",
                case_kind="benchmark",
                asset=asset,
                rule="FIX80M",
                k_up=None,
                k_down=None,
                initial_target=FIXED_BENCHMARK_TARGET,
                display_name=f"{asset.label} Fixed 80/20 Monthly",
                rule_label="Fixed 80/20 Monthly",
            )
        )

    ids = [case.case_id for case in cases]
    if len(cases) != EXPECTED_TOTAL_CASES:
        raise RuntimeError(f"Expected {EXPECTED_TOTAL_CASES} cases, built {len(cases)}")
    if len(ids) != len(set(ids)):
        raise RuntimeError("Duplicate case ids in catalog")
    strategy_count = sum(case.case_kind == "factorial" for case in cases)
    benchmark_count = sum(case.case_kind == "benchmark" for case in cases)
    if strategy_count != EXPECTED_STRATEGY_CASES or benchmark_count != EXPECTED_BENCHMARK_CASES:
        raise RuntimeError(
            f"Expected {EXPECTED_STRATEGY_CASES} strategies and "
            f"{EXPECTED_BENCHMARK_CASES} benchmarks, got {strategy_count}/{benchmark_count}"
        )
    return cases


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _relative_path(path: Path) -> str:
    resolved = path.resolve()
    try:
        return resolved.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return resolved.as_posix()


def _load_asset_inputs(snapshot_root: Path, output_dir: Path) -> list[LoadedInput]:
    loaded: list[LoadedInput] = []
    for asset in ASSETS:
        source = snapshot_root / asset.asset_id / "input_prices.csv"
        if not source.is_file():
            raise FileNotFoundError(f"Missing frozen input snapshot: {source}")

        original_sha = _sha256(source)
        archived = output_dir / "assets" / asset.asset_id / "input_prices.csv"
        archived.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, archived)
        archived_sha = _sha256(archived)
        if archived_sha != original_sha:
            raise RuntimeError(f"Archived input copy differs from source: {source}")

        frame = pd.read_csv(
            archived,
            parse_dates=["timestamp"],
            float_precision="round_trip",
        )
        required = {"timestamp", "Close"}
        missing = sorted(required - set(frame.columns))
        if missing:
            raise ValueError(f"{source} missing columns: {missing}")
        if frame.empty or frame["timestamp"].duplicated().any():
            raise ValueError(f"{source} has no rows or duplicate timestamps")
        frame = frame.sort_values("timestamp").set_index("timestamp")
        close_all = frame["Close"].astype(float)
        if close_all.isna().any() or not np.isfinite(close_all.to_numpy()).all():
            raise ValueError(f"{source} Close contains missing/non-finite values")
        if (close_all <= 0).any():
            raise ValueError(f"{source} Close must be positive")

        active = close_all.loc[(close_all.index >= START) & (close_all.index <= END)]
        if active.empty:
            raise ValueError(f"{source} has no rows inside {START.date()}..{END.date()}")
        if active.index.has_duplicates:
            raise ValueError(f"{source} active calendar has duplicate timestamps")
        if active.index.min() > START or active.index.max() < END:
            raise ValueError(
                f"{source} coverage does not include the full active range: "
                f"{active.index.min().date()}..{active.index.max().date()}"
            )
        if active.isna().any() or not np.isfinite(active.to_numpy()).all():
            raise ValueError(f"{source} active Close contains missing/non-finite values")

        metadata = {
            "asset": asset.asset_id,
            "label": asset.label,
            "symbol": asset.symbol,
            "original_path": _relative_path(source),
            "archived_path": _relative_path(archived),
            "original_sha256": original_sha,
            "archived_sha256": archived_sha,
            "bytes": archived.stat().st_size,
            "rows": int(len(frame)),
            "columns": list(frame.columns),
            "coverage_start": str(frame.index.min().date()),
            "coverage_end": str(frame.index.max().date()),
            "active_rows": int(len(active)),
            "active_start": str(active.index.min().date()),
            "active_end": str(active.index.max().date()),
        }
        loaded.append(
            LoadedInput(
                asset=asset,
                close=active.rename(asset.symbol).astype(float),
                metadata=metadata,
            )
        )
    return loaded


def _make_strategy(case: CaseSpec):
    if case.case_kind == "factorial":
        if case.rule not in RULES or case.k_up is None or case.k_down is None:
            raise ValueError(f"Invalid factorial case: {case.case_id}")
        return FactorialStrategy(case.asset.symbol, case.rule, case.k_up, case.k_down)
    if case.rule == "BH":
        return BuyAndHold(case.asset.symbol)
    if case.rule == "FIX80M":
        return FixedWeightMonthly(case.asset.symbol, FIXED_BENCHMARK_TARGET)
    raise ValueError(f"Invalid benchmark case: {case.case_id}")


def _clip(value: float) -> float:
    return min(1.0, max(0.0, value))


def _validate_case(
    case: CaseSpec,
    active: pd.DataFrame,
    result,
    strategy,
) -> None:
    """Fail fast on chronology, target math, bounds and reference-reset errors."""
    if len(result.equity) != len(active):
        raise RuntimeError(
            f"{case.case_id}: equity rows {len(result.equity)} != active rows {len(active)}"
        )
    if not result.equity.index.equals(active.index):
        raise RuntimeError(f"{case.case_id}: equity index differs from active calendar")
    if not result.performance.index[-1] == active.index[-1]:
        raise RuntimeError(f"{case.case_id}: performance does not end on last active date")

    decisions = list(strategy.decisions)
    if not decisions:
        raise RuntimeError(f"{case.case_id}: strategy produced no decisions")
    if not math.isclose(float(strategy.target), float(decisions[-1]["new_target"]), rel_tol=1e-12, abs_tol=1e-12):
        raise RuntimeError(f"{case.case_id}: strategy.target differs from last decision target")

    previous_decision_close: float | None = None
    previous_decision_target: float | None = None
    seen: set[pd.Timestamp] = set()
    for position, decision in enumerate(decisions):
        timestamp = pd.Timestamp(decision["date"])
        if timestamp not in active.index:
            raise RuntimeError(f"{case.case_id}: decision outside active calendar: {timestamp}")
        if timestamp in seen:
            raise RuntimeError(f"{case.case_id}: duplicate decision timestamp: {timestamp}")
        seen.add(timestamp)
        if position and timestamp <= pd.Timestamp(decisions[position - 1]["date"]):
            raise RuntimeError(f"{case.case_id}: decisions are not strictly chronological")

        prior_ref = decision["prior_ref_close"]
        close = float(decision["close"])
        sampled_return = float(decision["sampled_return"])
        applied_k = float(decision["applied_k"])
        previous_target = float(decision["previous_target"])
        new_target = float(decision["new_target"])
        pretrade_weight = float(decision["pretrade_weight"])

        if not 0.0 <= new_target <= 1.0:
            raise RuntimeError(f"{case.case_id}: target outside [0,1] at {timestamp}")
        if not 0.0 <= previous_target <= 1.0:
            raise RuntimeError(f"{case.case_id}: previous target outside [0,1] at {timestamp}")
        if not math.isfinite(pretrade_weight):
            raise RuntimeError(f"{case.case_id}: non-finite pretrade weight at {timestamp}")

        if prior_ref is None:
            if position != 0 or decision["trigger_type"] != "initial":
                raise RuntimeError(f"{case.case_id}: only the initial decision may have no reference")
        else:
            if previous_decision_close is None:
                raise RuntimeError(f"{case.case_id}: non-initial decision without prior decision close")
            if not math.isclose(float(prior_ref), previous_decision_close, rel_tol=1e-12, abs_tol=1e-12):
                raise RuntimeError(
                    f"{case.case_id}: reference did not reset to prior decision close at {timestamp}"
                )
            expected_return = close / float(prior_ref) - 1.0
            if not math.isclose(sampled_return, expected_return, rel_tol=1e-9, abs_tol=1e-12):
                raise RuntimeError(f"{case.case_id}: sampled return does not match closes at {timestamp}")

        if position == 0:
            if not math.isclose(previous_target, new_target, rel_tol=1e-12, abs_tol=1e-12):
                raise RuntimeError(f"{case.case_id}: initial target changed unexpectedly")
        else:
            if previous_decision_target is None or not math.isclose(
                previous_target, previous_decision_target, rel_tol=1e-12, abs_tol=1e-12
            ):
                raise RuntimeError(
                    f"{case.case_id}: previous target does not chain at {timestamp}"
                )

        expected_target = _clip(previous_target + applied_k * sampled_return)
        if not math.isclose(new_target, expected_target, rel_tol=1e-9, abs_tol=1e-12):
            raise RuntimeError(
                f"{case.case_id}: target update mismatch at {timestamp}: "
                f"{new_target} != clip({previous_target} + {applied_k}*{sampled_return})"
            )

        if case.case_kind == "factorial" and position > 0:
            expected_k = float(case.k_up if sampled_return >= 0 else case.k_down)
            if not math.isclose(applied_k, expected_k, rel_tol=1e-12, abs_tol=1e-12):
                raise RuntimeError(f"{case.case_id}: applied k mismatch at {timestamp}")

        threshold = BAND_THRESHOLDS.get(case.rule or "")
        if threshold is not None and position > 0:
            if abs(sampled_return) + 1e-12 < threshold:
                raise RuntimeError(
                    f"{case.case_id}: band decision below threshold at {timestamp}"
                )

        previous_decision_close = close
        previous_decision_target = new_target

    if case.rule == "D" and len(decisions) != len(active):
        raise RuntimeError(
            f"{case.case_id}: daily rule should decide every session "
            f"({len(decisions)} != {len(active)})"
        )

    for fill in result.fills:
        if pd.Timestamp(fill.timestamp) not in active.index:
            raise RuntimeError(f"{case.case_id}: fill outside active calendar")
        if fill.side not in {"buy", "sell"} or fill.quantity <= 0:
            raise RuntimeError(f"{case.case_id}: invalid fill: {fill}")


def _normalize_decisions(
    case: CaseSpec,
    decisions: list[dict[str, object]],
) -> pd.DataFrame:
    rows: list[dict[str, object]] = []
    for index, decision in enumerate(decisions, start=1):
        timestamp = pd.Timestamp(decision["date"])
        prior_ref = decision["prior_ref_close"]
        trigger = str(decision["trigger_type"])
        sampled_return = float(decision["sampled_return"])
        threshold = BAND_THRESHOLDS.get(case.rule or "")
        is_initial = trigger == "initial" or prior_ref is None
        rows.append(
            {
                "case_index": case.case_index,
                "case_id": case.case_id,
                "asset": case.asset.asset_id,
                "symbol": case.asset.symbol,
                "rule": case.rule,
                "k_up": case.k_up,
                "k_down": case.k_down,
                "decision_index": index,
                "timestamp": timestamp,
                "prior_ref_close": None if prior_ref is None else float(prior_ref),
                "close": float(decision["close"]),
                "sampled_return": sampled_return,
                "applied_k": float(decision["applied_k"]),
                "previous_target": float(decision["previous_target"]),
                "new_target": float(decision["new_target"]),
                "target_change": float(decision["new_target"]) - float(decision["previous_target"]),
                "pretrade_weight": float(decision["pretrade_weight"]),
                "trigger_type": trigger,
                "band_threshold": None if is_initial else threshold,
                "band_overshoot": (
                    None
                    if is_initial or threshold is None
                    else abs(sampled_return) - threshold
                ),
                "reference_reset": True,
                "is_initial_decision": is_initial,
            }
        )
    return pd.DataFrame(rows)


def _daily_positions(
    case: CaseSpec,
    active: pd.DataFrame,
    result,
    decision_frame: pd.DataFrame,
) -> tuple[pd.DataFrame, dict[pd.Timestamp, float]]:
    """Trace daily cash, quantity, NAV and target/actual weights from fills."""
    fills_by_date: dict[pd.Timestamp, list] = {}
    for fill in result.fills:
        fills_by_date.setdefault(pd.Timestamp(fill.timestamp), []).append(fill)

    decision_targets = {
        pd.Timestamp(row.timestamp): float(row.new_target)
        for row in decision_frame.itertuples(index=False)
    }
    decision_triggers = {
        pd.Timestamp(row.timestamp): str(row.trigger_type)
        for row in decision_frame.itertuples(index=False)
    }

    quantity = 0.0
    cash = INITIAL_CASH
    last_target = case.initial_target
    last_trigger = "initial"
    pretrade_weights: dict[pd.Timestamp, float] = {}
    rows: list[dict[str, object]] = []

    for timestamp, price_value in active[case.asset.symbol].items():
        timestamp = pd.Timestamp(timestamp)
        price = float(price_value)
        pretrade_nav = cash + quantity * price
        if pretrade_nav <= 0:
            raise RuntimeError(f"{case.case_id}: non-positive pretrade NAV at {timestamp}")
        pretrade_weights[timestamp] = quantity * price / pretrade_nav

        for fill in fills_by_date.get(timestamp, []):
            notional = float(fill.fill_price) * float(fill.quantity)
            if fill.side == "buy":
                cash -= notional + float(fill.fee)
                quantity += float(fill.quantity)
            else:
                cash += notional - float(fill.fee)
                quantity -= float(fill.quantity)

        if timestamp in decision_targets:
            last_target = decision_targets[timestamp]
            last_trigger = decision_triggers[timestamp]
        nav = float(result.equity.loc[timestamp])
        asset_value = quantity * price
        reconciled = cash + asset_value
        if not math.isclose(reconciled, nav, rel_tol=1e-8, abs_tol=1e-4):
            raise RuntimeError(
                f"{case.case_id}: cash+position does not reconcile to Runtime equity "
                f"at {timestamp}: {reconciled} != {nav}"
            )
        rows.append(
            {
                "case_index": case.case_index,
                "case_id": case.case_id,
                "asset": case.asset.asset_id,
                "symbol": case.asset.symbol,
                "rule": case.rule,
                "k_up": case.k_up,
                "k_down": case.k_down,
                "timestamp": timestamp,
                "price": price,
                "target_weight": last_target,
                "actual_weight": asset_value / nav,
                "cash": cash,
                "cash_weight": cash / nav,
                "quantity": quantity,
                "asset_value": asset_value,
                "equity": nav,
                "decision_flag": timestamp in decision_targets,
                "last_trigger_type": last_trigger,
            }
        )
    return pd.DataFrame(rows), pretrade_weights


def _fills_frame(case: CaseSpec, result) -> pd.DataFrame:
    rows = []
    for fill in result.fills:
        notional = float(fill.fill_price) * float(fill.quantity)
        reference_notional = float(fill.reference_price) * float(fill.quantity)
        slippage = abs(float(fill.fill_price) - float(fill.reference_price)) * float(fill.quantity)
        rows.append(
            {
                "case_index": case.case_index,
                "case_id": case.case_id,
                "asset": case.asset.asset_id,
                "symbol": case.asset.symbol,
                "rule": case.rule,
                "k_up": case.k_up,
                "k_down": case.k_down,
                "timestamp": pd.Timestamp(fill.timestamp),
                "side": fill.side,
                "quantity": float(fill.quantity),
                "reference_price": float(fill.reference_price),
                "fill_price": float(fill.fill_price),
                "notional": notional,
                "reference_notional": reference_notional,
                "fee": float(fill.fee),
                "slippage": slippage,
                "cost": float(fill.fee) + slippage,
            }
        )
    return pd.DataFrame(rows)


def _yearly_frame(case: CaseSpec, result) -> pd.DataFrame:
    returns = result.performance.pct_change().dropna()
    rows = []
    for year, group in returns.groupby(returns.index.year):
        rows.append(
            {
                "case_index": case.case_index,
                "case_id": case.case_id,
                "asset": case.asset.asset_id,
                "symbol": case.asset.symbol,
                "rule": case.rule,
                "k_up": case.k_up,
                "k_down": case.k_down,
                "year": int(year),
                "return": float((1.0 + group).prod() - 1.0),
            }
        )
    return pd.DataFrame(rows)


def _summary_row(
    case: CaseSpec,
    result,
    strategy,
    position_frame: pd.DataFrame,
    fills_frame: pd.DataFrame,
    decision_frame: pd.DataFrame,
) -> dict[str, object]:
    stats = raw_ffn_stats(result.performance)
    equity = result.equity
    elapsed_days = max(1, int((equity.index[-1] - equity.index[0]).days))
    annualization = 365.25 / elapsed_days
    average_nav = float(equity.mean())
    first_timestamp = pd.Timestamp(equity.index[0])

    fill_notional = (
        float(fills_frame["notional"].sum()) if not fills_frame.empty else 0.0
    )
    if fills_frame.empty:
        initial_notional = 0.0
        initial_fee = 0.0
        initial_slippage = 0.0
        buy_notional = 0.0
        sell_notional = 0.0
        buy_count = 0
        sell_count = 0
    else:
        first_fills = fills_frame.loc[
            pd.to_datetime(fills_frame["timestamp"]) == first_timestamp
        ]
        initial_notional = float(first_fills["notional"].sum())
        initial_fee = float(first_fills["fee"].sum())
        initial_slippage = float(first_fills["slippage"].sum())
        buy_mask = fills_frame["side"] == "buy"
        sell_mask = fills_frame["side"] == "sell"
        buy_notional = float(fills_frame.loc[buy_mask, "notional"].sum())
        sell_notional = float(fills_frame.loc[sell_mask, "notional"].sum())
        buy_count = int(buy_mask.sum())
        sell_count = int(sell_mask.sum())

    fee_total = float(fills_frame["fee"].sum()) if not fills_frame.empty else 0.0
    slippage_total = (
        float(fills_frame["slippage"].sum()) if not fills_frame.empty else 0.0
    )
    cost_total = fee_total + slippage_total

    target = position_frame["target_weight"].to_numpy()
    lower = int((target <= 1e-12).sum())
    upper = int((target >= 1.0 - 1e-12).sum())
    decision_no_fill = int(
        (~decision_frame["traded"].astype(bool)).sum()
    ) if "traded" in decision_frame else 0

    return {
        "case_index": case.case_index,
        "case_id": case.case_id,
        "case_kind": case.case_kind,
        "asset": case.asset.asset_id,
        "asset_label": case.asset.label,
        "symbol": case.asset.symbol,
        "strategy": case.display_name,
        "rule": case.rule,
        "rule_label": case.rule_label,
        "k_up": case.k_up,
        "k_down": case.k_down,
        "initial_target": case.initial_target,
        "start_date": str(equity.index[0].date()),
        "end_date": str(equity.index[-1].date()),
        "total_return": stat_value(stats, "total_return"),
        "cagr": stat_value(stats, "cagr"),
        "volatility": stat_value(stats, "daily_vol"),
        "sharpe": stat_value(stats, "daily_sharpe"),
        "sortino": stat_value(stats, "daily_sortino"),
        "max_drawdown": stat_value(stats, "max_drawdown"),
        "calmar": stat_value(stats, "calmar"),
        "avg_actual_exposure": float(position_frame["actual_weight"].mean()),
        "avg_target_exposure": float(position_frame["target_weight"].mean()),
        "annualized_turnover": (
            fill_notional / average_nav * annualization if average_nav else float("nan")
        ),
        "annualized_turnover_ex_initial": (
            (fill_notional - initial_notional) / average_nav * annualization
            if average_nav
            else float("nan")
        ),
        "avg_monthly_turnover": average_monthly_turnover(result),
        "turnover_includes_initial_trade": True,
        "gross_traded_notional": fill_notional,
        "buy_notional": buy_notional,
        "sell_notional": sell_notional,
        "trade_count": int(len(fills_frame)),
        "buy_count": buy_count,
        "sell_count": sell_count,
        "fee_total": fee_total,
        "slippage_total": slippage_total,
        "cost_total": cost_total,
        "initial_trade_notional": initial_notional,
        "initial_trade_fee": initial_fee,
        "initial_trade_slippage": initial_slippage,
        "annualized_cost_drag": (
            cost_total / average_nav * annualization if average_nav else float("nan")
        ),
        "cost_bps_of_traded_notional": (
            10_000.0 * cost_total / fill_notional if fill_notional else float("nan")
        ),
        "days_at_lower_bound": lower,
        "days_at_upper_bound": upper,
        "days_at_bound": lower + upper,
        "pct_days_at_bound": (lower + upper) / len(position_frame),
        "decision_count": int(len(decision_frame)),
        "no_fill_decision_count": decision_no_fill,
        "final_equity": float(equity.iloc[-1]),
        "final_performance": float(result.performance.iloc[-1]),
    }


def _write_csv(path: Path, frame: pd.DataFrame) -> dict[str, object]:
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_csv(path, index=False)
    return {
        "path": _relative_path(path),
        "rows": int(len(frame)),
        "bytes": path.stat().st_size,
        "sha256": _sha256(path),
    }


def _git_metadata() -> dict[str, object]:
    def run(*args: str) -> str | None:
        try:
            completed = subprocess.run(
                ["git", *args],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError:
            return None
        if completed.returncode != 0:
            return None
        return completed.stdout.strip()

    sha = run("rev-parse", "HEAD")
    branch = run("rev-parse", "--abbrev-ref", "HEAD")
    status = run("status", "--porcelain")
    return {
        "git_sha": sha or "unknown",
        "git_branch": branch or "unknown",
        "git_dirty": bool(status) if status is not None else None,
        "worktree_status": status or "",
    }


def _versions() -> dict[str, str]:
    versions = {
        "python": platform.python_version(),
        "pandas": pd.__version__,
        "numpy": np.__version__,
    }
    try:
        import ffn  # noqa: F401

        versions["ffn"] = str(getattr(ffn, "__version__", "unknown"))
    except Exception:  # pragma: no cover - only for manifest diagnostics
        versions["ffn"] = "unavailable"
    return versions


def _write_manifest(
    output_dir: Path,
    input_metadata: list[dict[str, object]],
    case_count_by_asset: dict[str, dict[str, int]],
    output_metadata: list[dict[str, object]],
    run_counts: dict[str, int],
    validation: dict[str, object],
) -> Path:
    manifest = {
        "schema_version": 1,
        "job_id": JOB_ID,
        "strategy_id": STRATEGY_ID,
        "revision": REVISION,
        "run_id": output_dir.name,
        "run_directory": _relative_path(output_dir),
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "git": _git_metadata(),
        "environment": {
            "platform": platform.platform(),
            "versions": _versions(),
            "executable": sys.executable,
            "command_argv": sys.argv,
            "command_text": " ".join([sys.executable, *sys.argv]),
            "cwd": str(Path.cwd()),
        },
        "config": {
            "initial_cash_usd": INITIAL_CASH,
            "fractional_shares": True,
            "start_date": str(START.date()),
            "end_date": str(END.date()),
            "dates_inclusive": True,
            "fee_rate_per_side": FEE_RATE,
            "slippage_bps_per_side": SLIPPAGE_BPS,
            "slippage_price_rate_per_side": SLIPPAGE_RATE,
            "nominal_total_cost_rate_per_side": FEE_RATE + SLIPPAGE_RATE,
            "runtime_config": {
                "fee_rate": RUNTIME_CONFIG.fee_rate,
                "slippage_bps": RUNTIME_CONFIG.slippage_bps,
                "initial_performance": RUNTIME_CONFIG.initial_performance,
                "constrain_buys_to_cash": RUNTIME_CONFIG.constrain_buys_to_cash,
            },
            "assets": [
                {
                    "asset": asset.asset_id,
                    "label": asset.label,
                    "symbol": asset.symbol,
                    "independent_case_set": True,
                }
                for asset in ASSETS
            ],
            "rules": {
                rule: {
                    "label": RULE_LABELS[rule],
                    "band_threshold": BAND_THRESHOLDS.get(rule),
                }
                for rule in RULES
            },
            "k_up_values": list(K_UP_VALUES),
            "k_down_values": list(K_DOWN_VALUES),
            "initial_target": INITIAL_TARGET,
            "fixed_benchmark_target": FIXED_BENCHMARK_TARGET,
            "buy_and_hold_target": 1.0,
            "buy_and_hold_initial_order_cash_constrained_by_runtime": True,
            "benchmarks_per_asset": ["Buy & Hold", "Fixed 80/20 Monthly"],
            "daily_position_weights_for_every_active_date": True,
            "same_close_signal_execution": True,
            "cash_yield": 0.0,
            "external_cash_flows": None,
            "leverage": False,
            "forced_liquidation": False,
            "reference_reset_on_every_decision": True,
            "target_rule": "clip(previous_target + (k_up if r >= 0 else k_down) * r, 0, 1)",
            "target_quantity_rule": "new_target * pretrade_NAV / close - held_quantity",
            "weekly_calendar": "pandas W-SUN Monday-start week; Tuesday after a Monday holiday",
            "monthly_calendar": "first trading close of each calendar month",
            "daily_calendar": "every active Close after the initial decision",
            "band_calendar": "any Close whose absolute return from the last reset reference reaches/crosses the threshold",
        },
        "inputs": input_metadata,
        "counts": {
            "cases_total": EXPECTED_TOTAL_CASES,
            "strategy_cases": EXPECTED_STRATEGY_CASES,
            "benchmark_cases": EXPECTED_BENCHMARK_CASES,
            "factorial_cases_per_asset": FACTORIAL_CASES_PER_ASSET,
            "cases_by_asset": case_count_by_asset,
            **run_counts,
        },
        "outputs": output_metadata,
        "conventions": {
            "annualized_turnover": (
                "sum(abs(executed fill_price * quantity)) for all buys and sells, "
                "divided by time-weighted average daily NAV (mean of active daily "
                "Runtime equity observations), multiplied by 365.25 / elapsed calendar days."
            ),
            "annualized_turnover_includes_initial_trade": True,
            "annualized_turnover_ex_initial": (
                "Same numerator excluding fills on the first active timestamp; "
                "reported as a secondary comparability column."
            ),
            "avg_monthly_turnover": (
                "Canonical backtest_lab.analysis helper: 0.5 * monthly buy+sell "
                "notional / mean active NAV per calendar month, averaged over all "
                "active months including zero months; initial active-date fills excluded."
            ),
            "fee": (
                "Actual Runtime fee per fill: abs(fill_price * quantity) * 0.00015. "
                "Archived in fills.csv as fee."
            ),
            "slippage": (
                "Adverse 3.5 bps execution convention: buy fill_price = reference * 1.00035, "
                "sell fill_price = reference * 0.99965. Archived slippage = "
                "abs(fill_price - reference_price) * quantity; not double counted in fee."
            ),
            "cost_total": "fee + slippage on actual traded notional only.",
            "annualized_cost_drag": (
                "total fee+slippage divided by time-weighted average daily NAV, "
                "annualized with 365.25 / elapsed calendar days. It is a cost-drag "
                "estimate, not a no-cost counterfactual."
            ),
            "gross_results": (
                "No genuine gross/no-cost counterfactual was computed. Net results "
                "and explicit fee/slippage attribution are reported instead."
            ),
            "gross_counterfactual_computed": False,
            "lookahead_assumption": (
                "Each decision uses only the current and prior active Closes, but "
                "signal and execution share the same Close. This same-close fill is "
                "an explicit look-ahead-sensitive modeling assumption for comparability; "
                "no next-open fill was modeled."
            ),
            "target_nav": "Target quantity uses pretrade portfolio NAV at the same Close.",
            "bounds": "Targets are clipped to [0, 1] before sizing.",
            "reference_reset": (
                "The strategy reference Close resets on every decision, including "
                "band decisions where no order is emitted at a clipped boundary."
            ),
            "initial_decision_sentinel": (
                "prior_ref_close is empty/null and sampled_return/applied_k are 0 "
                "on the initial decision; previous_target equals the initial target."
            ),
            "same_close_assumption": (
                "Signals and executions occur at the same active Close for all cases. "
                "This is a comparability modeling assumption, not a next-open fill claim."
            ),
            "ffn": "FFN calc_stats() supplies total_return, cagr, daily_vol, daily_sharpe, daily_sortino, max_drawdown and calmar.",
        },
        "reporting_assumption": (
            "No report or dashboard was generated. CSV outputs are intentionally "
            "read-only inputs for a later ChartComposer adapter. Every case is an "
            "independent single-asset portfolio; no combined multi-asset portfolio "
            "is implied. The same-Close signal/execution convention must be shown "
            "to report readers."
        ),
        "limitations": [
            "Same-Close signal and execution is a modeling assumption; no next-open realism check was run.",
            "Results are in-sample for the frozen 2016-11-21..2026-11-20 history and do not establish out-of-sample skill.",
            "The three assets trade independently; no portfolio interaction, leverage, cash yield or risk overlay.",
            "Band rules are path dependent because the reference resets on every triggered decision.",
            "Annualized cost drag is descriptive and is not a recomputed no-cost counterfactual.",
        ],
        "validation": validation,
    }
    path = output_dir / "manifest.json"
    path.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    return path


def run_factorial_grid(
    output_dir: str | Path = DEFAULT_OUTPUT_DIR,
    snapshot_root: str | Path = DEFAULT_SNAPSHOT_ROOT,
) -> dict[str, Path]:
    """Run all 144 factorial cases and 6 controls into a new durable directory."""
    output_dir = Path(output_dir)
    snapshot_root = Path(snapshot_root)
    if output_dir.exists():
        raise FileExistsError(f"Refusing to overwrite existing run directory: {output_dir}")
    output_dir.mkdir(parents=True, exist_ok=False)

    cases = build_case_specs()
    loaded_inputs = _load_asset_inputs(snapshot_root, output_dir)
    active_by_asset = {loaded.asset.asset_id: loaded.close for loaded in loaded_inputs}

    case_count_by_asset: dict[str, dict[str, int]] = {
        asset.asset_id: {
            "factorial": FACTORIAL_CASES_PER_ASSET,
            "benchmark": 2,
            "total": FACTORIAL_CASES_PER_ASSET + 2,
        }
        for asset in ASSETS
    }

    summary_rows: list[dict[str, object]] = []
    position_parts: list[pd.DataFrame] = []
    target_parts: list[pd.DataFrame] = []
    fill_parts: list[pd.DataFrame] = []
    yearly_parts: list[pd.DataFrame] = []
    performance_curves: dict[str, pd.Series] = {}

    decisions_total = 0
    no_fill_decisions_total = 0
    fills_total = 0
    validation = {
        "all_cases_validated": True,
        "chronology_checked": True,
        "target_math_checked": True,
        "target_bounds_checked": True,
        "reference_reset_chain_checked": True,
        "cash_position_nav_reconciled": True,
        "fill_calendar_checked": True,
        "pretrade_weight_checked": True,
        "unique_case_ids_checked": True,
    }

    for case in cases:
        active = active_by_asset[case.asset.asset_id].to_frame()
        strategy = _make_strategy(case)
        result = Runtime(strategy, INITIAL_CASH, RUNTIME_CONFIG).run(active)
        _validate_case(case, active, result, strategy)

        decision_frame = _normalize_decisions(case, strategy.decisions)
        positions, runtime_pretrade = _daily_positions(case, active, result, decision_frame)
        fills = _fills_frame(case, result)

        # Merge actual fills onto decision rows before deriving no-fill counts.
        fill_by_date = {}
        if not fills.empty:
            for fill in fills.itertuples(index=False):
                fill_by_date[pd.Timestamp(fill.timestamp)] = fill
        traded: list[bool] = []
        posttrade: list[float | None] = []
        fill_quantity: list[float | None] = []
        fill_reference: list[float | None] = []
        fill_price: list[float | None] = []
        fill_notional: list[float | None] = []
        fill_fee: list[float | None] = []
        fill_slippage: list[float | None] = []
        actual_weight_by_date = positions.set_index("timestamp")["actual_weight"]
        for row in decision_frame.itertuples(index=False):
            timestamp = pd.Timestamp(row.timestamp)
            fill = fill_by_date.get(timestamp)
            traded.append(fill is not None)
            posttrade.append(float(actual_weight_by_date.loc[timestamp]))
            if fill is None:
                fill_quantity.append(None)
                fill_reference.append(None)
                fill_price.append(None)
                fill_notional.append(None)
                fill_fee.append(None)
                fill_slippage.append(None)
            else:
                fill_quantity.append(float(fill.quantity))
                fill_reference.append(float(fill.reference_price))
                fill_price.append(float(fill.fill_price))
                fill_notional.append(float(fill.notional))
                fill_fee.append(float(fill.fee))
                fill_slippage.append(float(fill.slippage))

            expected_pretrade = runtime_pretrade[timestamp]
            if not math.isclose(
                float(row.pretrade_weight), expected_pretrade, rel_tol=1e-8, abs_tol=1e-10
            ):
                validation["pretrade_weight_checked"] = False
                raise RuntimeError(
                    f"{case.case_id}: strategy pretrade weight {row.pretrade_weight} "
                    f"does not match Runtime trace {expected_pretrade} at {timestamp}"
                )

        decision_frame = decision_frame.assign(
            traded=traded,
            posttrade_weight=posttrade,
            fill_quantity=fill_quantity,
            fill_reference_price=fill_reference,
            fill_price=fill_price,
            fill_notional=fill_notional,
            fill_fee=fill_fee,
            fill_slippage=fill_slippage,
        )

        summary_rows.append(
            _summary_row(case, result, strategy, positions, fills, decision_frame)
        )
        position_parts.append(positions)
        target_parts.append(decision_frame)
        if not fills.empty:
            fill_parts.append(fills)
        yearly_parts.append(_yearly_frame(case, result))
        performance_curves[case.case_id] = result.performance.rename(case.case_id)

        decisions_total += len(decision_frame)
        no_fill_decisions_total += int((~decision_frame["traded"]).sum())
        fills_total += len(fills)

    summary = pd.DataFrame(summary_rows).sort_values("case_index", kind="stable")
    positions = pd.concat(position_parts, ignore_index=True)
    targets = pd.concat(target_parts, ignore_index=True)
    fills = (
        pd.concat(fill_parts, ignore_index=True)
        if fill_parts
        else pd.DataFrame(
            columns=[
                "case_index", "case_id", "asset", "symbol", "rule", "k_up", "k_down",
                "timestamp", "side", "quantity", "reference_price", "fill_price",
                "notional", "reference_notional", "fee", "slippage", "cost",
            ]
        )
    )
    yearly = pd.concat(yearly_parts, ignore_index=True)
    curves = pd.concat(performance_curves, axis=1).sort_index()
    curves = curves.reindex(columns=[case.case_id for case in cases])
    curves.index.name = "timestamp"

    catalog = pd.DataFrame(
        [
            {
                "case_index": case.case_index,
                "case_id": case.case_id,
                "case_kind": case.case_kind,
                "asset": case.asset.asset_id,
                "asset_label": case.asset.label,
                "symbol": case.asset.symbol,
                "rule": case.rule,
                "rule_label": case.rule_label,
                "k_up": case.k_up,
                "k_down": case.k_down,
                "initial_target": case.initial_target,
                "strategy": case.display_name,
            }
            for case in cases
        ]
    )

    outputs: list[dict[str, object]] = []
    outputs.append(_write_csv(output_dir / "performance_summary.csv", summary))
    outputs.append(_write_csv(output_dir / "position_weights.csv", positions))
    outputs.append(_write_csv(output_dir / "rebalance_targets.csv", targets))
    outputs.append(_write_csv(output_dir / "fills.csv", fills))
    outputs.append(_write_csv(output_dir / "yearly_performance.csv", yearly))
    outputs.append(
        _write_csv(
            output_dir / "equity_curves.csv",
            curves.reset_index(),
        )
    )
    outputs.append(_write_csv(output_dir / "case_catalog.csv", catalog))

    run_counts = {
        "unique_case_ids": int(len({case.case_id for case in cases})),
        "decisions": int(decisions_total),
        "no_fill_decisions": int(no_fill_decisions_total),
        "fills": int(fills_total),
        "position_weight_rows": int(len(positions)),
        "rebalance_target_rows": int(len(targets)),
        "yearly_performance_rows": int(len(yearly)),
        "equity_curve_rows": int(len(curves)),
        "equity_curve_columns": int(len(curves.columns)),
    }

    manifest_path = _write_manifest(
        output_dir,
        [loaded.metadata for loaded in loaded_inputs],
        case_count_by_asset,
        outputs,
        run_counts,
        validation,
    )

    output_paths: dict[str, Path] = {}
    for item in outputs:
        item_path = Path(str(item["path"]))
        resolved = item_path.resolve() if item_path.is_absolute() else (REPO_ROOT / item_path).resolve()
        output_paths[item_path.name] = resolved
    return {
        "run_directory": output_dir.resolve(),
        "manifest": manifest_path.resolve(),
        **output_paths,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run the isolated Momentum Trend factorial grid and controls."
    )
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help="New durable run directory; must not already exist.",
    )
    parser.add_argument(
        "--snapshot-root",
        default=str(DEFAULT_SNAPSHOT_ROOT),
        help="Directory containing <asset>/input_prices.csv frozen snapshots.",
    )
    args = parser.parse_args()
    paths = run_factorial_grid(args.output_dir, args.snapshot_root)
    summary = {
        "run_directory": str(paths["run_directory"]),
        "manifest": str(paths["manifest"]),
        "cases": EXPECTED_TOTAL_CASES,
        "strategy_cases": EXPECTED_STRATEGY_CASES,
        "benchmark_cases": EXPECTED_BENCHMARK_CASES,
    }
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
