"""Contract and accounting tests for the concept-study engine."""

from __future__ import annotations

import math

import pandas as pd
import pytest

from backtest_lab.core import Runtime, RuntimeConfig
from backtest_lab.strategies.gold_trend_research import concept_engine
from backtest_lab.strategies.gold_trend_research.concept_engine import (
    BUY_AND_HOLD_TARGET,
    DECISION_COLUMNS,
    FEE_RATE,
    FILL_COLUMNS,
    INITIAL_CASH,
    POSITION_COLUMNS,
    SLIPPAGE_BPS,
    TREND_INITIAL_TARGET,
    calibrate,
    run_case,
)


def _series(prices, dates=None, symbol="TEST"):
    index = (
        pd.to_datetime(dates)
        if dates is not None
        else pd.bdate_range("2024-01-02", periods=len(prices))
    )
    return pd.Series([float(price) for price in prices], index=index, name=symbol)


def _config():
    return RuntimeConfig(fee_rate=FEE_RATE, slippage_bps=SLIPPAGE_BPS)


@pytest.mark.parametrize(
    ("kind", "fixed_target"),
    [
        ("BH", None),
        ("FIX", 0.4),
        ("TREND2", None),
        ("CONTRA2", None),
        ("TREND25", None),
    ],
)
def test_run_case_contract_columns_and_monthly_calendar(kind, fixed_target):
    dates = [
        "2024-01-02",
        "2024-01-31",
        "2024-02-01",
        "2024-02-02",
        "2024-03-01",
    ]
    prices = [100.0, 101.0, 102.0, 103.0, 104.0]
    close = _series(prices, dates)
    out = run_case("TEST", close, kind, fixed_target=fixed_target)

    assert list(out) == ["result", "positions", "decisions", "fills"]
    assert list(out["positions"]) == list(POSITION_COLUMNS)
    assert list(out["decisions"]) == list(DECISION_COLUMNS)
    assert list(out["fills"]) == list(FILL_COLUMNS)

    positions = out["positions"]
    decisions = out["decisions"]
    assert len(positions) == len(close)
    assert positions["timestamp"].tolist() == close.index.tolist()
    assert out["result"].equity.index.equals(close.index)
    assert decisions["timestamp"].is_monotonic_increasing
    assert set(decisions["timestamp"]).issubset(set(close.index))

    expected_decisions = (
        [close.index[0]]
        if kind == "BH"
        else [
            pd.Timestamp("2024-01-02"),
            pd.Timestamp("2024-02-01"),
            pd.Timestamp("2024-03-01"),
        ]
    )
    assert decisions["timestamp"].tolist() == expected_decisions
    assert decisions["trigger_type"].tolist() == (
        ["initial"] if kind == "BH" else ["initial", "monthly", "monthly"]
    )

    initial_target = {
        "BH": BUY_AND_HOLD_TARGET,
        "FIX": 0.4,
        "TREND2": TREND_INITIAL_TARGET,
        "CONTRA2": TREND_INITIAL_TARGET,
        "TREND25": TREND_INITIAL_TARGET,
    }[kind]
    assert decisions.loc[0, "previous_target"] == pytest.approx(initial_target)
    assert decisions.loc[0, "new_target"] == pytest.approx(initial_target)
    assert positions.loc[0, "target_weight"] == pytest.approx(initial_target)

    assert positions["cash"].iloc[-1] == pytest.approx(
        out["result"].portfolio.cash
    )
    assert positions["quantity"].iloc[-1] == pytest.approx(
        out["result"].portfolio.quantity("TEST")
    )
    assert positions["equity"].tolist() == pytest.approx(
        out["result"].equity.tolist(), rel=1e-12
    )


def test_trend_and_contra_respond_with_symmetric_sign():
    dates = ["2024-01-02", "2024-02-01", "2024-03-01"]
    prices = [100.0, 110.0, 99.0]
    close = _series(prices, dates)

    trend = run_case("TEST", close, "TREND2")
    trend_decisions = trend["decisions"]
    assert trend_decisions["sampled_return"].tolist() == pytest.approx(
        [0.0, 0.1, -0.1]
    )
    assert trend_decisions["previous_target"].tolist() == pytest.approx(
        [0.6, 0.6, 0.8]
    )
    assert trend_decisions["new_target"].tolist() == pytest.approx(
        [0.6, 0.8, 0.6]
    )
    assert pd.isna(trend_decisions.loc[0, "prior_ref_close"])
    assert trend_decisions.loc[1, "prior_ref_close"] == pytest.approx(100.0)
    assert trend_decisions.loc[2, "prior_ref_close"] == pytest.approx(110.0)
    assert trend["fills"]["side"].tolist() == ["buy", "buy", "sell"]

    contra = run_case("TEST", close, "CONTRA2")
    assert contra["decisions"]["new_target"].tolist() == pytest.approx(
        [0.6, 0.4, 0.6]
    )
    assert contra["fills"]["side"].tolist() == ["buy", "sell", "buy"]

    trend25 = run_case("TEST", close, "TREND25")
    assert trend25["decisions"]["new_target"].tolist() == pytest.approx(
        [0.6, 0.85, 0.65]
    )


def test_reference_resets_after_clipped_no_fill_decision():
    dates = [
        "2024-01-02",
        "2024-02-01",
        "2024-03-01",
        "2024-04-01",
    ]
    prices = [100.0, 200.0, 300.0, 150.0]
    out = run_case("TEST", _series(prices, dates), "TREND2")
    decisions = out["decisions"]

    assert decisions["new_target"].tolist() == pytest.approx(
        [0.6, 1.0, 1.0, 0.0]
    )
    assert decisions["sampled_return"].tolist() == pytest.approx(
        [0.0, 1.0, 0.5, -0.5]
    )
    assert decisions.loc[3, "prior_ref_close"] == pytest.approx(300.0)

    # The 300 close clips at 100% with no order, but it must still become the
    # reference for the following -50% sample.
    assert out["fills"]["timestamp"].tolist() == [
        pd.Timestamp(dates[0]),
        pd.Timestamp(dates[1]),
        pd.Timestamp(dates[3]),
    ]
    assert out["result"].portfolio.quantity("TEST") == pytest.approx(0.0, abs=1e-9)
    assert out["positions"]["target_weight"].tolist() == pytest.approx(
        [0.6, 1.0, 1.0, 0.0]
    )


@pytest.mark.parametrize(
    ("kind", "up", "down"),
    [("TREND2", 2.0, 2.0), ("TREND25", 2.5, 2.0)],
)
def test_monthly_trend_matches_legacy_monthly_strategy(kind, up, down):
    from backtest_lab.strategies.gold_trend_research.r01 import MonthlyTrendWeight

    dates = pd.to_datetime(
        [
            "2024-01-15",
            "2024-01-31",
            "2024-02-01",
            "2024-03-01",
            "2024-04-01",
            "2024-05-01",
            "2024-06-03",
            "2024-07-01",
            "2024-08-01",
        ]
    )
    prices = [100.0, 110.0, 120.0, 100.0, 200.0, 220.0, 22.0, 11.0, 13.2]
    close = pd.Series(prices, index=dates, name="SPY")

    out = run_case("SPY", close, kind)
    legacy = MonthlyTrendWeight("SPY", up, down)
    legacy_result = Runtime(legacy, INITIAL_CASH, _config()).run(
        close.to_frame()
    )

    decisions = out["decisions"]
    assert len(decisions) == len(legacy.decisions)
    assert decisions["timestamp"].tolist() == [
        decision["timestamp"] for decision in legacy.decisions
    ]
    assert decisions["close"].tolist() == pytest.approx(
        [decision["price"] for decision in legacy.decisions]
    )
    assert decisions["sampled_return"].tolist() == pytest.approx(
        [decision["price_return"] for decision in legacy.decisions]
    )
    assert decisions["new_target"].tolist() == pytest.approx(
        [decision["target_weight"] for decision in legacy.decisions]
    )
    assert decisions["pretrade_weight"].tolist() == pytest.approx(
        [decision["pretrade_weight"] for decision in legacy.decisions]
    )
    assert decisions["previous_target"].tolist() == pytest.approx(
        [TREND_INITIAL_TARGET]
        + [decision["target_weight"] for decision in legacy.decisions[:-1]]
    )

    fills = out["fills"]
    assert fills["side"].tolist() == [fill.side for fill in legacy_result.fills]
    assert fills["quantity"].tolist() == pytest.approx(
        [fill.quantity for fill in legacy_result.fills]
    )
    assert fills["reference_price"].tolist() == pytest.approx(
        [fill.reference_price for fill in legacy_result.fills]
    )
    assert fills["fill_price"].tolist() == pytest.approx(
        [fill.fill_price for fill in legacy_result.fills]
    )
    assert fills["fee"].tolist() == pytest.approx(
        [fill.fee for fill in legacy_result.fills]
    )
    assert out["result"].equity.tolist() == pytest.approx(
        legacy_result.equity.tolist(), rel=1e-12
    )
    assert out["result"].portfolio.cash == pytest.approx(
        legacy_result.portfolio.cash, rel=1e-12
    )
    assert out["result"].portfolio.quantity("SPY") == pytest.approx(
        legacy_result.portfolio.quantity("SPY"), rel=1e-12
    )


def test_fixed_zero_target_produces_no_fills_and_flat_equity():
    dates = [
        "2024-01-02",
        "2024-01-31",
        "2024-02-01",
        "2024-02-02",
        "2024-03-01",
    ]
    prices = [100.0, 101.0, 105.0, 106.0, 120.0]
    out = run_case("TEST", _series(prices, dates), "FIX", fixed_target=0.0)

    assert out["fills"].empty
    assert list(out["fills"]) == list(FILL_COLUMNS)
    positions = out["positions"]
    assert positions["target_weight"].tolist() == pytest.approx([0.0] * len(dates))
    assert positions["actual_weight"].tolist() == pytest.approx([0.0] * len(dates))
    assert positions["quantity"].tolist() == pytest.approx([0.0] * len(dates))
    assert positions["cash"].tolist() == pytest.approx([INITIAL_CASH] * len(dates))
    assert positions["equity"].tolist() == pytest.approx([INITIAL_CASH] * len(dates))
    assert out["result"].equity.tolist() == pytest.approx([INITIAL_CASH] * len(dates))

    decisions = out["decisions"]
    assert decisions["new_target"].tolist() == pytest.approx([0.0, 0.0, 0.0])
    assert decisions["previous_target"].tolist() == pytest.approx([0.0, 0.0, 0.0])
    assert decisions["sampled_return"].tolist() == pytest.approx(
        [0.0, 0.05, 120.0 / 105.0 - 1.0]
    )
    assert decisions.loc[2, "prior_ref_close"] == pytest.approx(105.0)


def test_fixed_target_is_validated_and_rebalances_monthly():
    close = _series(
        [100.0, 110.0, 105.0, 106.0],
        ["2024-01-02", "2024-01-31", "2024-02-01", "2024-02-02"],
    )
    out = run_case("TEST", close, "FIX", fixed_target=0.4)
    decisions = out["decisions"]
    assert decisions["timestamp"].tolist() == [
        pd.Timestamp("2024-01-02"),
        pd.Timestamp("2024-02-01"),
    ]
    assert decisions["new_target"].tolist() == pytest.approx([0.4, 0.4])
    assert out["positions"]["target_weight"].tolist() == pytest.approx([0.4] * 4)
    assert len(out["fills"]) == 2

    for bad_target in (-0.001, 1.001, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            run_case("TEST", close, "FIX", fixed_target=bad_target)
    with pytest.raises(ValueError):
        run_case("TEST", close, "UNKNOWN")


def test_fills_and_positions_reconcile_runtime_cash_costs_and_pretrade_nav():
    dates = [
        "2024-01-02",
        "2024-02-01",
        "2024-03-01",
        "2024-04-01",
        "2024-05-01",
    ]
    prices = [100.0, 115.0, 90.0, 130.0, 80.0]
    out = run_case("TEST", _series(prices, dates), "TREND25")
    positions = out["positions"]
    decisions = out["decisions"]
    fills = out["fills"]

    assert set(fills["side"]) == {"buy", "sell"}
    assert fills["notional"].tolist() == pytest.approx(
        (fills["fill_price"] * fills["quantity"]).tolist(), rel=1e-12
    )
    assert fills["fee"].tolist() == pytest.approx(
        (fills["notional"] * FEE_RATE).tolist(), rel=1e-12
    )
    assert fills["slippage"].tolist() == pytest.approx(
        (fills["fill_price"] - fills["reference_price"]).abs().mul(fills["quantity"]).tolist(),
        rel=1e-12,
    )
    assert fills["cost"].tolist() == pytest.approx(
        (fills["fee"] + fills["slippage"]).tolist(), rel=1e-12
    )

    slip_rate = SLIPPAGE_BPS / 10_000.0
    buy_mask = fills["side"] == "buy"
    sell_mask = fills["side"] == "sell"
    assert fills.loc[buy_mask, "fill_price"].tolist() == pytest.approx(
        (fills.loc[buy_mask, "reference_price"] * (1.0 + slip_rate)).tolist(),
        rel=1e-12,
    )
    assert fills.loc[sell_mask, "fill_price"].tolist() == pytest.approx(
        (fills.loc[sell_mask, "reference_price"] * (1.0 - slip_rate)).tolist(),
        rel=1e-12,
    )

    decision_close = dict(zip(decisions["timestamp"], decisions["close"]))
    for fill in fills.itertuples(index=False):
        assert fill.reference_price == pytest.approx(decision_close[fill.timestamp])

    buys = fills.loc[buy_mask]
    sells = fills.loc[sell_mask]
    expected_cash = (
        INITIAL_CASH
        - float((buys["notional"] + buys["fee"]).sum())
        + float((sells["notional"] - sells["fee"]).sum())
    )
    expected_quantity = float(buys["quantity"].sum() - sells["quantity"].sum())

    assert positions["cash"].iloc[-1] == pytest.approx(expected_cash, rel=1e-12)
    assert positions["quantity"].iloc[-1] == pytest.approx(
        expected_quantity, abs=1e-9
    )
    assert positions["cash"].iloc[-1] == pytest.approx(
        out["result"].portfolio.cash, rel=1e-12
    )
    assert positions["quantity"].iloc[-1] == pytest.approx(
        out["result"].portfolio.quantity("TEST"), rel=1e-12, abs=1e-9
    )

    reconciled = positions["cash"] + positions["quantity"] * positions["price"]
    assert reconciled.tolist() == pytest.approx(
        positions["equity"].tolist(), rel=1e-12
    )
    assert positions["equity"].tolist() == pytest.approx(
        out["result"].equity.tolist(), rel=1e-12
    )
    assert positions["actual_weight"].tolist() == pytest.approx(
        (
            positions["quantity"] * positions["price"] / positions["equity"]
        ).tolist(),
        rel=1e-12,
    )

    target_by_timestamp = dict(zip(decisions["timestamp"], decisions["new_target"]))
    expected_targets = []
    current_target = 0.0
    for timestamp in positions["timestamp"]:
        current_target = target_by_timestamp.get(timestamp, current_target)
        expected_targets.append(current_target)
    assert positions["target_weight"].tolist() == pytest.approx(expected_targets)

    fills_by_timestamp = {}
    for fill in out["result"].fills:
        fills_by_timestamp.setdefault(pd.Timestamp(fill.timestamp), []).append(fill)
    pretrade_by_timestamp = dict(
        zip(decisions["timestamp"], decisions["pretrade_weight"])
    )
    cash = INITIAL_CASH
    quantity = 0.0
    for timestamp, price in zip(positions["timestamp"], positions["price"]):
        nav = cash + quantity * price
        if timestamp in pretrade_by_timestamp:
            assert pretrade_by_timestamp[timestamp] == pytest.approx(
                quantity * price / nav, rel=1e-12, abs=1e-12
            )
        for fill in fills_by_timestamp.get(timestamp, []):
            notional = fill.fill_price * fill.quantity
            if fill.side == "buy":
                cash -= notional + fill.fee
                quantity += fill.quantity
            else:
                cash += notional - fill.fee
                quantity -= fill.quantity

    assert cash == pytest.approx(out["result"].portfolio.cash, rel=1e-12)
    assert quantity == pytest.approx(
        out["result"].portfolio.quantity("TEST"), rel=1e-12, abs=1e-9
    )


def test_full_fixed_target_is_cash_constrained_and_charged_costs():
    close = _series([100.0, 110.0], ["2024-01-02", "2024-02-01"])
    out = run_case("TEST", close, "FIX", fixed_target=1.0)
    fills = out["fills"]
    assert len(fills) == 1
    fill = fills.iloc[0]
    slip_rate = SLIPPAGE_BPS / 10_000.0
    expected_fill_price = 100.0 * (1.0 + slip_rate)
    expected_quantity = INITIAL_CASH / (
        expected_fill_price * (1.0 + FEE_RATE)
    )

    assert fill["reference_price"] == pytest.approx(100.0)
    assert fill["fill_price"] == pytest.approx(expected_fill_price)
    assert fill["quantity"] == pytest.approx(expected_quantity, rel=1e-12)
    assert fill["quantity"] < INITIAL_CASH / 100.0
    assert fill["fee"] > 0.0
    assert fill["slippage"] > 0.0
    assert fill["cost"] == pytest.approx(fill["fee"] + fill["slippage"])
    assert out["result"].portfolio.cash == pytest.approx(0.0, abs=1e-6)
    assert out["positions"]["actual_weight"].tolist() == pytest.approx(
        [1.0, 1.0], abs=1e-12
    )


def test_calibration_matches_daily_mean_exposure_and_endpoints():
    prices = [
        100.0 + 10.0 * math.sin(index / 9.0) + 3.0 * math.cos(index / 4.0)
        for index in range(520)
    ]
    close = _series(prices)

    calibrated = calibrate("TEST", close, 0.5)
    assert 0.0 < calibrated["target"] < 1.0
    assert calibrated["achieved"] == pytest.approx(0.5, abs=1e-6)
    assert calibrated["difference"] == pytest.approx(
        calibrated["achieved"] - 0.5, abs=1e-15
    )
    verified = run_case("TEST", close, "FIX", fixed_target=calibrated["target"])
    assert verified["positions"]["actual_weight"].mean() == pytest.approx(
        calibrated["achieved"], rel=1e-12
    )
    assert calibrate("TEST", close, 0.5) == calibrated

    zero = calibrate("TEST", close, 0.0)
    assert zero["target"] == 0.0
    assert zero["achieved"] == 0.0
    assert zero["difference"] == 0.0
    assert run_case("TEST", close, "FIX", fixed_target=0.0)["fills"].empty

    upper = calibrate("TEST", close, 1.0)
    assert upper["target"] == 1.0
    assert upper["achieved"] == pytest.approx(1.0, abs=1e-12)
    assert upper["difference"] == pytest.approx(
        upper["achieved"] - 1.0, abs=1e-15
    )


def test_calibration_uses_brent_style_few_runtime_evaluations(monkeypatch):
    prices = [
        100.0 + 8.0 * math.sin(index / 7.0) + 2.0 * math.cos(index / 5.0)
        for index in range(260)
    ]
    close = _series(prices)
    calls = []
    real_run_case = concept_engine.run_case

    def counted(symbol, close_series, kind, fixed_target=None):
        calls.append(fixed_target)
        return real_run_case(
            symbol, close_series, kind, fixed_target=fixed_target
        )

    monkeypatch.setattr(concept_engine, "run_case", counted)
    first = calibrate("TEST", close, 0.45)
    assert len(calls) <= 24
    assert all(target is not None for target in calls)
    assert abs(first["achieved"] - 0.45) <= 1e-6

    calls.clear()
    second = calibrate("TEST", close, 0.45)
    assert second == first
    assert len(calls) <= 24
