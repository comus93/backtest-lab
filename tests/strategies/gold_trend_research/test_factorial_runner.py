"""Focused isolated tests for the factorial runner's audit helpers."""

from __future__ import annotations

from dataclasses import replace

import pandas as pd
import pytest

from backtest_lab.core import Runtime
from backtest_lab.strategies.gold_trend_research import factorial_run as runner
from backtest_lab.strategies.gold_trend_research.factorial_run import (
    ASSETS,
    FEE_RATE,
    FIXED_BENCHMARK_TARGET,
    INITIAL_CASH,
    INITIAL_TARGET,
    RUNTIME_CONFIG,
    SLIPPAGE_BPS,
    BuyAndHold,
    CaseSpec,
    FixedWeightMonthly,
    _daily_positions,
    _fills_frame,
    _make_strategy,
    _normalize_decisions,
    _summary_row,
)


def _factorial_case(rule: str = "D") -> CaseSpec:
    return CaseSpec(
        case_index=1,
        case_id=f"gold__{rule}__kup2__kdown1.5",
        case_kind="factorial",
        asset=ASSETS[0],
        rule=rule,
        k_up=2.0,
        k_down=1.5,
        initial_target=INITIAL_TARGET,
        display_name=f"Gold Momentum {rule}",
        rule_label=f"{rule} label",
    )


def _benchmark_case(rule: str, initial_target: float) -> CaseSpec:
    return CaseSpec(
        case_index=2,
        case_id=f"gold__{rule}",
        case_kind="benchmark",
        asset=ASSETS[0],
        rule=rule,
        k_up=None,
        k_down=None,
        initial_target=initial_target,
        display_name=f"Gold {rule}",
        rule_label=rule,
    )


def _trace(case, strategy, prices, dates=None):
    index = (
        pd.to_datetime(dates)
        if dates is not None
        else pd.bdate_range("2024-01-02", periods=len(prices))
    )
    active = pd.DataFrame(
        {case.asset.symbol: [float(price) for price in prices]}, index=index
    )
    result = Runtime(strategy, INITIAL_CASH, RUNTIME_CONFIG).run(active)
    decision_frame = _normalize_decisions(case, strategy.decisions)
    positions, pretrade = _daily_positions(case, active, result, decision_frame)
    fills = _fills_frame(case, result)
    return active, result, decision_frame, positions, fills, pretrade


def test_fills_and_positions_reconcile_consumer_visible_cash_and_costs():
    case = _factorial_case("D")
    strategy = _make_strategy(case)
    active, result, decision_frame, positions, fills, pretrade = _trace(
        case, strategy, [100.0, 110.0, 100.0, 105.0]
    )

    assert len(fills) == len(decision_frame) == len(active)
    assert fills["timestamp"].tolist() == decision_frame["timestamp"].tolist()
    assert set(fills["side"]) == {"buy", "sell"}

    slip_rate = SLIPPAGE_BPS / 10_000.0
    assert fills["notional"].tolist() == pytest.approx(
        (fills["fill_price"] * fills["quantity"]).tolist(), rel=1e-12
    )
    assert fills["reference_notional"].tolist() == pytest.approx(
        (fills["reference_price"] * fills["quantity"]).tolist(), rel=1e-12
    )
    assert fills["fee"].tolist() == pytest.approx(
        (fills["notional"] * FEE_RATE).tolist(), rel=1e-12
    )
    assert fills["slippage"].tolist() == pytest.approx(
        (fills["reference_notional"] * slip_rate).tolist(), rel=1e-12
    )
    assert fills["cost"].tolist() == pytest.approx(
        (fills["fee"] + fills["slippage"]).tolist(), rel=1e-12
    )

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

    buys = fills.loc[buy_mask]
    sells = fills.loc[sell_mask]
    expected_cash = (
        INITIAL_CASH
        - float((buys["notional"] + buys["fee"]).sum())
        + float((sells["notional"] - sells["fee"]).sum())
    )
    expected_quantity = float(buys["quantity"].sum()) - float(sells["quantity"].sum())

    assert positions["cash"].iloc[-1] == pytest.approx(expected_cash, rel=1e-12)
    assert positions["quantity"].iloc[-1] == pytest.approx(
        expected_quantity, rel=1e-12
    )
    assert positions["cash"].iloc[-1] == pytest.approx(
        result.portfolio.cash, rel=1e-12
    )
    assert positions["quantity"].iloc[-1] == pytest.approx(
        result.portfolio.quantity(case.asset.symbol), rel=1e-12
    )

    reconciled = positions["cash"] + positions["quantity"] * positions["price"]
    assert reconciled.tolist() == pytest.approx(
        positions["equity"].tolist(), rel=1e-12
    )
    assert positions["equity"].tolist() == pytest.approx(
        result.equity.tolist(), rel=1e-12
    )
    assert (
        positions["actual_weight"] + positions["cash_weight"]
    ).tolist() == pytest.approx([1.0] * len(positions), rel=1e-12)

    target_by_date = dict(
        zip(decision_frame["timestamp"], decision_frame["new_target"])
    )
    expected_targets: list[float] = []
    current_target = case.initial_target
    for timestamp in positions["timestamp"]:
        current_target = target_by_date.get(timestamp, current_target)
        expected_targets.append(current_target)
    assert positions["target_weight"].tolist() == pytest.approx(
        expected_targets, rel=1e-12
    )
    assert positions["decision_flag"].tolist() == [
        timestamp in target_by_date for timestamp in positions["timestamp"]
    ]

    for decision in strategy.decisions:
        assert pretrade[pd.Timestamp(decision["date"])] == pytest.approx(
            decision["pretrade_weight"], rel=1e-12, abs=1e-12
        )


def test_daily_positions_rejects_runtime_equity_mismatch():
    case = _factorial_case("M")
    strategy = _make_strategy(case)
    active, result, decision_frame, *_ = _trace(
        case, strategy, [100.0, 110.0, 105.0]
    )
    broken = replace(result, equity=result.equity + 1.0)

    with pytest.raises(RuntimeError, match="does not reconcile to Runtime equity"):
        _daily_positions(case, active, broken, decision_frame)


def test_buy_and_hold_control_buys_once_at_full_target():
    case = _benchmark_case("BH", 1.0)
    strategy = _make_strategy(case)
    assert isinstance(strategy, BuyAndHold)

    active, result, decision_frame, positions, fills, _ = _trace(
        case, strategy, [100.0, 110.0, 105.0]
    )

    assert len(strategy.decisions) == 1
    assert decision_frame["timestamp"].tolist() == [active.index[0]]
    assert decision_frame["trigger_type"].tolist() == ["initial"]
    assert decision_frame["new_target"].tolist() == pytest.approx([1.0])
    assert decision_frame["pretrade_weight"].tolist() == pytest.approx([0.0])

    assert len(fills) == 1
    assert fills["timestamp"].tolist() == [active.index[0]]
    assert fills["side"].tolist() == ["buy"]
    assert fills["reference_price"].tolist() == pytest.approx([100.0])

    slip_rate = SLIPPAGE_BPS / 10_000.0
    expected_quantity = INITIAL_CASH / (
        100.0 * (1.0 + slip_rate) * (1.0 + FEE_RATE)
    )
    assert fills["quantity"].iloc[0] == pytest.approx(expected_quantity, rel=1e-12)
    assert fills["quantity"].iloc[0] < INITIAL_CASH / 100.0
    assert result.portfolio.cash == pytest.approx(0.0, abs=1e-6)
    assert result.portfolio.quantity(case.asset.symbol) == pytest.approx(
        fills["quantity"].iloc[0]
    )
    assert positions["target_weight"].tolist() == pytest.approx([1.0, 1.0, 1.0])


def test_fixed_weight_monthly_control_rebalances_only_on_first_close_of_new_month():
    case = _benchmark_case("FIX80M", FIXED_BENCHMARK_TARGET)
    strategy = _make_strategy(case)
    assert isinstance(strategy, FixedWeightMonthly)

    active, result, decision_frame, positions, fills, _ = _trace(
        case,
        strategy,
        [100.0, 110.0, 105.0, 106.0],
        dates=["2024-01-02", "2024-01-31", "2024-02-01", "2024-02-02"],
    )

    assert decision_frame["timestamp"].tolist() == [
        pd.Timestamp("2024-01-02"),
        pd.Timestamp("2024-02-01"),
    ]
    assert decision_frame["trigger_type"].tolist() == ["initial", "monthly"]
    assert decision_frame["new_target"].tolist() == pytest.approx([0.8, 0.8])

    assert len(fills) == 2
    assert fills["timestamp"].tolist() == decision_frame["timestamp"].tolist()
    assert fills["side"].tolist() == ["buy", "sell"]
    assert fills["reference_price"].tolist() == pytest.approx([100.0, 105.0])
    assert fills["quantity"].iloc[0] == pytest.approx(
        FIXED_BENCHMARK_TARGET * INITIAL_CASH / 100.0
    )
    assert fills["quantity"].iloc[1] > 0.0

    assert positions["target_weight"].tolist() == pytest.approx([0.8] * len(active))
    assert positions["decision_flag"].tolist() == [True, False, True, False]
    assert result.portfolio.cash >= 0.0


def test_summary_turnover_for_buy_and_hold_separates_initial_fill(monkeypatch):
    monkeypatch.setattr(
        runner, "raw_ffn_stats", lambda _series: pd.Series(dtype=float)
    )
    case = _benchmark_case("BH", 1.0)
    strategy = _make_strategy(case)
    _, result, decision_frame, positions, fills, _ = _trace(
        case, strategy, [100.0, 110.0, 105.0]
    )
    decision_frame = decision_frame.assign(traded=True)
    summary = _summary_row(
        case, result, strategy, positions, fills, decision_frame
    )

    equity = result.equity
    elapsed_days = max(1, int((equity.index[-1] - equity.index[0]).days))
    annualization = 365.25 / elapsed_days
    average_nav = float(equity.mean())
    gross = float(fills["notional"].sum())
    cost = float(fills["cost"].sum())

    assert summary["case_kind"] == "benchmark"
    assert summary["rule"] == "BH"
    assert summary["initial_target"] == 1.0
    assert summary["start_date"] == "2024-01-02"
    assert summary["end_date"] == "2024-01-04"

    assert summary["gross_traded_notional"] == pytest.approx(gross)
    assert summary["annualized_turnover"] == pytest.approx(
        gross / average_nav * annualization
    )
    assert summary["annualized_turnover_ex_initial"] == pytest.approx(
        0.0, abs=1e-12
    )
    assert summary["turnover_includes_initial_trade"] is True

    assert summary["initial_trade_notional"] == pytest.approx(gross)
    assert summary["initial_trade_fee"] == pytest.approx(
        float(fills["fee"].sum())
    )
    assert summary["initial_trade_slippage"] == pytest.approx(
        float(fills["slippage"].sum())
    )

    assert summary["buy_notional"] == pytest.approx(gross)
    assert summary["sell_notional"] == pytest.approx(0.0)
    assert summary["trade_count"] == 1
    assert summary["buy_count"] == 1
    assert summary["sell_count"] == 0
    assert summary["fee_total"] == pytest.approx(float(fills["fee"].sum()))
    assert summary["slippage_total"] == pytest.approx(
        float(fills["slippage"].sum())
    )
    assert summary["cost_total"] == pytest.approx(cost)
    assert summary["annualized_cost_drag"] == pytest.approx(
        cost / average_nav * annualization
    )
    assert summary["cost_bps_of_traded_notional"] == pytest.approx(
        10_000.0 * cost / gross
    )

    assert summary["avg_target_exposure"] == pytest.approx(1.0)
    assert summary["avg_actual_exposure"] == pytest.approx(1.0)
    assert summary["avg_monthly_turnover"] == pytest.approx(0.0)
    assert summary["days_at_lower_bound"] == 0
    assert summary["days_at_upper_bound"] == len(positions)
    assert summary["days_at_bound"] == len(positions)
    assert summary["pct_days_at_bound"] == pytest.approx(1.0)
    assert summary["decision_count"] == 1
    assert summary["no_fill_decision_count"] == 0
    assert summary["final_equity"] == pytest.approx(float(equity.iloc[-1]))
    assert summary["final_performance"] == pytest.approx(
        float(result.performance.iloc[-1])
    )


def test_summary_turnover_for_monthly_control_attributes_initial_and_rebalance(
    monkeypatch,
):
    monkeypatch.setattr(
        runner, "raw_ffn_stats", lambda _series: pd.Series(dtype=float)
    )
    case = _benchmark_case("FIX80M", FIXED_BENCHMARK_TARGET)
    strategy = _make_strategy(case)
    _, result, decision_frame, positions, fills, _ = _trace(
        case,
        strategy,
        [100.0, 110.0, 105.0, 106.0],
        dates=["2024-01-02", "2024-01-31", "2024-02-01", "2024-02-02"],
    )
    decision_frame = decision_frame.assign(
        traded=decision_frame["timestamp"].isin(fills["timestamp"].tolist())
    )
    summary = _summary_row(
        case, result, strategy, positions, fills, decision_frame
    )

    equity = result.equity
    elapsed_days = max(1, int((equity.index[-1] - equity.index[0]).days))
    annualization = 365.25 / elapsed_days
    average_nav = float(equity.mean())
    gross = float(fills["notional"].sum())
    first_timestamp = equity.index[0]
    initial = float(
        fills.loc[fills["timestamp"] == first_timestamp, "notional"].sum()
    )
    cost = float(fills["cost"].sum())
    buy_fills = fills.loc[fills["side"] == "buy"]
    sell_fills = fills.loc[fills["side"] == "sell"]

    assert summary["case_kind"] == "benchmark"
    assert summary["rule"] == "FIX80M"
    assert summary["initial_target"] == FIXED_BENCHMARK_TARGET
    assert summary["gross_traded_notional"] == pytest.approx(gross)
    assert summary["annualized_turnover"] == pytest.approx(
        gross / average_nav * annualization
    )
    assert summary["annualized_turnover_ex_initial"] == pytest.approx(
        (gross - initial) / average_nav * annualization
    )
    assert summary["annualized_turnover_ex_initial"] > 0.0
    assert summary["annualized_turnover"] > summary["annualized_turnover_ex_initial"]
    assert summary["initial_trade_notional"] == pytest.approx(initial)
    assert summary["gross_traded_notional"] > summary["initial_trade_notional"]

    assert summary["buy_notional"] == pytest.approx(
        float(buy_fills["notional"].sum())
    )
    assert summary["sell_notional"] == pytest.approx(
        float(sell_fills["notional"].sum())
    )
    assert summary["trade_count"] == len(fills) == 2
    assert summary["buy_count"] == 1
    assert summary["sell_count"] == 1
    assert summary["fee_total"] == pytest.approx(float(fills["fee"].sum()))
    assert summary["slippage_total"] == pytest.approx(
        float(fills["slippage"].sum())
    )
    assert summary["cost_total"] == pytest.approx(cost)
    assert summary["annualized_cost_drag"] == pytest.approx(
        cost / average_nav * annualization
    )
    assert summary["cost_bps_of_traded_notional"] == pytest.approx(
        10_000.0 * cost / gross
    )

    assert summary["avg_target_exposure"] == pytest.approx(
        FIXED_BENCHMARK_TARGET
    )
    assert summary["avg_monthly_turnover"] > 0.0
    assert summary["days_at_lower_bound"] == 0
    assert summary["days_at_upper_bound"] == 0
    assert summary["days_at_bound"] == 0
    assert summary["pct_days_at_bound"] == pytest.approx(0.0)
    assert summary["decision_count"] == 2
    assert summary["no_fill_decision_count"] == 0
    assert summary["final_equity"] == pytest.approx(float(equity.iloc[-1]))
    assert summary["final_performance"] == pytest.approx(
        float(result.performance.iloc[-1])
    )
