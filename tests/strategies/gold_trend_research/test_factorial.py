import pandas as pd
import pytest

from backtest_lab.core import Runtime, RuntimeConfig
from backtest_lab.strategies.gold_trend_research.factorial import FactorialStrategy

DECISION_KEYS = [
    "date",
    "prior_ref_close",
    "close",
    "sampled_return",
    "applied_k",
    "previous_target",
    "new_target",
    "pretrade_weight",
    "trigger_type",
]


def _run(prices, rule, k_up=1.0, k_down=1.0, config=None, dates=None, symbol="TEST"):
    index = pd.to_datetime(dates) if dates is not None else pd.bdate_range(
        "2024-01-02", periods=len(prices)
    )
    frame = pd.DataFrame({symbol: [float(price) for price in prices]}, index=index)
    strategy = FactorialStrategy(symbol, rule, k_up, k_down)
    result = Runtime(strategy, 1_000.0, config or RuntimeConfig()).run(frame)
    return strategy, result, frame


def test_initial_decision_sentinel_and_public_surface():
    strategy, result, _ = _run([100.0, 110.0], "M", 2.0, 1.5, dates=["2024-01-02", "2024-01-03"])

    assert len(strategy.decisions) == 1
    decision = strategy.decisions[0]
    assert list(decision) == DECISION_KEYS
    assert decision["date"] == pd.Timestamp("2024-01-02")
    assert decision["prior_ref_close"] is None
    assert decision["close"] == pytest.approx(100.0)
    assert decision["sampled_return"] == pytest.approx(0.0)
    assert decision["applied_k"] == pytest.approx(0.0)
    assert decision["previous_target"] == pytest.approx(0.6)
    assert decision["new_target"] == pytest.approx(0.6)
    assert decision["pretrade_weight"] == pytest.approx(0.0)
    assert decision["trigger_type"] == "initial"
    assert strategy.target == pytest.approx(0.6)
    assert result.portfolio.quantity("TEST") == pytest.approx(6.0)


def test_weekly_calendar_uses_first_trading_close_of_monday_week():
    dates = [
        "2024-01-02",  # Tuesday, initial close of the week beginning Jan 1
        "2024-01-03",
        "2024-01-05",
        "2024-01-08",  # Monday, new week
        "2024-01-09",
        "2024-01-16",  # Monday Jan 15 is absent; Tuesday is the week's first close
        "2024-01-17",
        "2024-01-22",  # Monday, new week
        "2024-01-23",
    ]
    prices = [100.0, 101.0, 102.0, 103.0, 104.0, 105.0, 106.0, 107.0, 108.0]
    strategy, _, _ = _run(prices, "W", dates=dates)

    decision_dates = [decision["date"] for decision in strategy.decisions]
    assert decision_dates == pd.to_datetime(
        ["2024-01-02", "2024-01-08", "2024-01-16", "2024-01-22"]
    ).tolist()
    assert [decision["trigger_type"] for decision in strategy.decisions] == [
        "initial",
        "weekly",
        "weekly",
        "weekly",
    ]
    assert [decision["new_target"] for decision in strategy.decisions] == pytest.approx(
        [0.6, 0.6 + 0.03, 0.63 + (105.0 / 103.0 - 1.0), 0.6494174757 + (107.0 / 105.0 - 1.0)]
    )
    assert strategy.target == pytest.approx(
        0.6 + (103.0 / 100.0 - 1.0) + (105.0 / 103.0 - 1.0) + (107.0 / 105.0 - 1.0)
    )


def test_band_threshold_overshoot_and_negative_reference_reset():
    dates = pd.bdate_range("2024-01-02", periods=6)
    prices = [100.0, 102.9, 103.0, 113.3, 110.0, 109.901]
    strategy, _, _ = _run(prices, "B03", 1.0, 1.0)

    assert [decision["date"] for decision in strategy.decisions] == [
        dates[0],
        dates[2],
        dates[3],
        dates[5],
    ]
    assert [decision["trigger_type"] for decision in strategy.decisions] == [
        "initial",
        "band",
        "band",
        "band",
    ]
    assert [decision["sampled_return"] for decision in strategy.decisions] == pytest.approx(
        [0.0, 0.03, 0.10, -0.03]
    )
    assert [decision["applied_k"] for decision in strategy.decisions] == pytest.approx(
        [0.0, 1.0, 1.0, 1.0]
    )
    assert [decision["new_target"] for decision in strategy.decisions] == pytest.approx(
        [0.6, 0.63, 0.73, 0.70]
    )
    assert strategy.target == pytest.approx(0.70)


def test_band_boundary_decision_without_fill_still_resets_reference():
    # k_down is large enough to clip the target at zero before the no-fill
    # decision.  The last +10% decision only exists if the reference was reset
    # at the prior 89.1 close.
    prices = [100.0, 110.0, 99.0, 89.1, 98.01]
    strategy, result, _ = _run(prices, "B10", k_up=1.0, k_down=10.0)

    assert [decision["close"] for decision in strategy.decisions] == pytest.approx(
        prices
    )
    assert [decision["sampled_return"] for decision in strategy.decisions] == pytest.approx(
        [0.0, 0.1, -0.1, -0.1, 0.1]
    )
    assert [decision["previous_target"] for decision in strategy.decisions] == pytest.approx(
        [0.6, 0.6, 0.7, 0.0, 0.0]
    )
    assert [decision["new_target"] for decision in strategy.decisions] == pytest.approx(
        [0.6, 0.7, 0.0, 0.0, 0.1]
    )
    assert strategy.target == pytest.approx(0.1)

    fill_dates = [fill.timestamp for fill in result.fills]
    assert fill_dates == [
        strategy.decisions[0]["date"],
        strategy.decisions[1]["date"],
        strategy.decisions[2]["date"],
        strategy.decisions[4]["date"],
    ]
    assert result.portfolio.quantity("TEST") > 0


def test_band_full_target_decision_without_fill_still_resets_reference():
    # Once already at 100%, the 121 close clips the target with no order.  The
    # 126.5 close is +4.55% from 121 (no B10 trigger) but +15% from 110, so it
    # must not decide if the reference was correctly reset at the no-fill 121.
    prices = [100.0, 110.0, 121.0, 126.5, 133.1]
    strategy, result, _ = _run(prices, "B10", k_up=5.0, k_down=5.0)

    assert [decision["date"] for decision in strategy.decisions] == [
        pd.Timestamp("2024-01-02"),
        pd.Timestamp("2024-01-03"),
        pd.Timestamp("2024-01-04"),
        pd.Timestamp("2024-01-08"),
    ]
    assert [decision["new_target"] for decision in strategy.decisions] == pytest.approx(
        [0.6, 1.0, 1.0, 1.0]
    )
    assert [fill.timestamp for fill in result.fills] == [
        strategy.decisions[0]["date"],
        strategy.decisions[1]["date"],
    ]


def test_daily_rule_decides_at_every_active_close():
    prices = [100.0, 101.0, 100.5, 102.0]
    strategy, _, _ = _run(prices, "D", 0.5, 0.5)

    expected_targets = [0.6]
    for previous, price in zip(prices, prices[1:]):
        expected_targets.append(expected_targets[-1] + 0.5 * (price / previous - 1.0))
    assert len(strategy.decisions) == len(prices)
    assert [decision["trigger_type"] for decision in strategy.decisions] == [
        "initial",
        "daily",
        "daily",
        "daily",
    ]
    assert [decision["new_target"] for decision in strategy.decisions] == pytest.approx(
        expected_targets
    )


@pytest.mark.parametrize("rule", ["M", "W", "D", "B03", "B05", "B10"])
def test_decisions_are_causal(rule):
    dates = pd.bdate_range("2024-01-02", periods=60)
    prices = [100.0 + (index * 7) % 13 + index * 0.3 for index in range(60)]
    cutoff = dates[29]

    strategy, _, _ = _run(prices, rule, 2.0, 2.0, dates=dates)
    prefix_strategy, _, _ = _run(prices[:30], rule, 2.0, 2.0, dates=dates[:30])
    altered_strategy, _, _ = _run(
        prices[:30] + [price * 4.0 for price in prices[30:]],
        rule,
        2.0,
        2.0,
        dates=dates,
    )

    expected_prefix = [
        decision for decision in strategy.decisions if decision["date"] <= cutoff
    ]
    assert prefix_strategy.decisions == expected_prefix
    assert [
        decision for decision in altered_strategy.decisions if decision["date"] <= cutoff
    ] == expected_prefix


def test_monthly_rule_matches_legacy_monthly_strategy():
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
    frame = pd.DataFrame({"SPY": prices}, index=dates)

    legacy = MonthlyTrendWeight("SPY")
    legacy_result = Runtime(legacy, 1_000.0, RuntimeConfig()).run(frame)
    strategy = FactorialStrategy("SPY", "M", 1.0, 1.0)
    result = Runtime(strategy, 1_000.0, RuntimeConfig()).run(frame)

    assert [decision["date"] for decision in strategy.decisions] == [
        decision["timestamp"] for decision in legacy.decisions
    ]
    assert [decision["close"] for decision in strategy.decisions] == pytest.approx(
        [decision["price"] for decision in legacy.decisions]
    )
    assert [decision["sampled_return"] for decision in strategy.decisions] == pytest.approx(
        [decision["price_return"] for decision in legacy.decisions]
    )
    assert [decision["new_target"] for decision in strategy.decisions] == pytest.approx(
        [decision["target_weight"] for decision in legacy.decisions]
    )
    assert [decision["pretrade_weight"] for decision in strategy.decisions] == pytest.approx(
        [decision["pretrade_weight"] for decision in legacy.decisions]
    )
    assert [fill.side for fill in result.fills] == [
        fill.side for fill in legacy_result.fills
    ]
    assert [fill.quantity for fill in result.fills] == pytest.approx(
        [fill.quantity for fill in legacy_result.fills]
    )
    assert [fill.reference_price for fill in result.fills] == pytest.approx(
        [fill.reference_price for fill in legacy_result.fills]
    )
    assert result.portfolio.cash == pytest.approx(legacy_result.portfolio.cash)
    assert result.portfolio.quantity("SPY") == pytest.approx(
        legacy_result.portfolio.quantity("SPY")
    )


def test_orders_use_pretrade_nav_and_runtime_charges_actual_costs():
    dates = pd.to_datetime(["2024-01-15", "2024-02-01", "2024-03-01"])
    prices = [100.0, 110.0, 90.0]
    fee_rate = 0.00015
    strategy, result, _ = _run(
        prices,
        "M",
        1.0,
        1.0,
        config=RuntimeConfig(fee_rate=fee_rate),
        dates=dates,
    )

    first, second = strategy.decisions[:2]
    assert first["pretrade_weight"] == pytest.approx(0.0)
    assert result.fills[0].reference_price == pytest.approx(first["close"])
    assert result.fills[0].quantity == pytest.approx(first["new_target"] * 1_000.0 / first["close"])
    assert result.fills[0].fee == pytest.approx(
        result.fills[0].fill_price * result.fills[0].quantity * fee_rate
    )

    cash_after_first = 1_000.0 - result.fills[0].quantity * first["close"] - result.fills[0].fee
    quantity_after_first = result.fills[0].quantity
    pretrade_nav = cash_after_first + quantity_after_first * second["close"]
    assert second["pretrade_weight"] == pytest.approx(
        quantity_after_first * second["close"] / pretrade_nav
    )
    expected_second_quantity = second["new_target"] * pretrade_nav / second["close"] - quantity_after_first
    assert result.fills[1].reference_price == pytest.approx(second["close"])
    assert result.fills[1].quantity == pytest.approx(expected_second_quantity)

    decision_close = {decision["date"]: decision["close"] for decision in strategy.decisions}
    for fill in result.fills:
        assert fill.reference_price == pytest.approx(decision_close[fill.timestamp])
        assert fill.fee == pytest.approx(fill.fill_price * fill.quantity * fee_rate)
    assert result.portfolio.cash >= 0
    assert result.equity.iloc[-1] == pytest.approx(result.portfolio.value({"TEST": prices[-1]}))


def test_full_target_buy_is_cash_constrained_and_charged_fee():
    fee_rate = 0.00015
    strategy, result, _ = _run(
        [100.0, 110.0],
        "D",
        10.0,
        10.0,
        config=RuntimeConfig(fee_rate=fee_rate),
    )

    assert strategy.decisions[1]["new_target"] == pytest.approx(1.0)
    cash_after_first = 1_000.0 - 6.0 * 100.0 - 6.0 * 100.0 * fee_rate
    expected_quantity = cash_after_first / (110.0 * (1.0 + fee_rate))
    assert len(result.fills) == 2
    assert result.fills[1].quantity == pytest.approx(expected_quantity)
    assert result.portfolio.cash == pytest.approx(0.0, abs=1e-9)
    assert result.fills[1].fee > 0
    assert result.portfolio.quantity("TEST") * 100.0 < 1_000.0


def test_unknown_rule_is_rejected():
    with pytest.raises(ValueError):
        FactorialStrategy("TEST", "X", 1.0, 1.0)
