"""Fixture regression tests for the r02 fixed-order-unit pyramiding engine.

All prices are synthetic.  Integer quantities here are research units of an
adjusted-close series, not broker-tradable share counts; no real market data
is loaded and no live-trading interpretation is claimed.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from backtest_lab.strategies.gold_trend_research import concept_engine, indicator_methods, r02
from backtest_lab.strategies.gold_trend_research.concept_engine import (
    DECISION_COLUMNS,
    FILL_COLUMNS,
    POSITION_COLUMNS,
)
from backtest_lab.strategies.multi_asset_weekly_sma.line_break import (
    daily_line_break_signals,
)

PRICES = [100, 101, 102, 103, 99, 98, 97, 105, 106, 107, 100, 101, 102, 103, 99, 98, 97, 105, 106, 107]


def _series(prices=PRICES, symbol="TEST", start="2024-01-02"):
    values = [float(price) for price in prices]
    index = pd.bdate_range(start, periods=len(values))
    return pd.Series(values, index=index, name=symbol)


def _run(prices=PRICES, kind="PYRAMID", **kwargs):
    kwargs.setdefault("initial_cash", 10_000.0)
    return r02.run_case("TEST", _series(prices), kind, **kwargs)


def _sma50_signals(deviations, symbol="TEST"):
    values = np.asarray(deviations, dtype=float)
    index = pd.bdate_range("2024-01-02", periods=len(values))
    # Independent synthetic D fixture: execution closes are a separate path,
    # deliberately different from the 100*(1+D/100) signal reference closes.
    closes = 100.0 * (1.0 + values / 100.0)
    previous = np.concatenate(([np.nan], values[:-1]))
    return pd.DataFrame(
        {
            "reference_close": closes,
            "sma50": np.divide(closes, 1.0 + values / 100.0),
            "deviation": values,
            "previous_deviation": previous,
            "delta": values - previous,
        },
        index=index,
    )


def _run_sma50_signals(deviations, *, initial_cash=10_000.0, params=None,
                       execution_prices=None):
    signals = _sma50_signals(deviations)
    baseline = pd.DataFrame(
        {
            "reference_close": [100.0], "sma50": [np.nan], "deviation": [np.nan],
            "previous_deviation": [np.nan], "delta": [np.nan],
        },
        index=[signals.index[0] - pd.offsets.BDay()],
    )
    signals = pd.concat([baseline, signals])
    strategy = r02.Sma50DeviationPyramiding(
        "TEST", signals, initial_cash,
        r02.PyramidParams(**dict(params or r02.DEFAULT_SMA50_PARAMS)),
    )
    if execution_prices is None:
        prices = signals["reference_close"]
    else:
        prices = pd.Series([100.0, *execution_prices], index=signals.index, dtype=float)
    from backtest_lab.core import Runtime
    result = Runtime(strategy, initial_cash, r02.RUNTIME_CONFIG).run(
        prices.rename("TEST").to_frame(), start=signals.index[1]
    )
    return {
        "result": result,
        "strategy": strategy,
        "signals": signals,
        "decisions": r02._decisions_frame(strategy, "SMA50"),
        "fills": r02._fills_frame(result),
    }


def _sma50_run(deviations, *, initial_cash=10_000.0, params=None, start=None, end=None):
    values = np.asarray(deviations, dtype=float)
    closes = 100.0 * (1.0 + values / 100.0)
    series = _series(closes)
    return r02.run_case(
        "TEST", series, "SMA50", initial_cash=initial_cash,
        params=params, start=start, end=end,
    )


def test_sma50_independent_deviation_fixture_directions_budgets_and_execution():
    deviations = [-2, 1, 3, 5, 4, 2, 3, -1, -2, -1, 0, 1, 1]
    signals = _sma50_signals(deviations)
    execution_prices = [100, 101, 102, 103, 99, 98, 97, 105, 106, 107, 100, 101, 102]
    out = _run_sma50_signals(deviations, initial_cash=10_000.0,
                             execution_prices=execution_prices)
    decisions = out["decisions"]

    assert decisions["order_type"].tolist() == [
        "hold", "entry", "buy", "buy", "sell", "sell", "entry",
        "sell", "sell", "hold", "hold", "entry",
    ]
    assert decisions["requested_budget"].tolist() == [
        0.0, 1000.0, 1000.0, 1000.0, 2000.0, 2000.0, 1000.0,
        2000.0, 2000.0, 0.0, 0.0, 1000.0,
    ]
    assert decisions["deviation"].tolist() == pytest.approx(deviations[:-1])
    assert decisions["previous_deviation"].iloc[1:].tolist() == pytest.approx(deviations[:-2])
    assert decisions["delta"].iloc[1:].tolist() == pytest.approx(np.diff(deviations)[:-1])
    assert decisions["order_unit"].tolist() == pytest.approx([1000.0] * len(decisions))
    assert (decisions.loc[decisions["order_type"].isin(["none", "hold"]), "quantity"] == 0).all()
    assert (decisions.loc[decisions["order_type"].isin(["none", "hold"]), "execution_status"] == "no_fill").all()

    dates = signals.index
    prices = pd.Series(execution_prices, index=dates, dtype=float)
    for position, row in enumerate(decisions.itertuples(index=False)):
        signal_position = position
        assert row.timestamp == row.signal_date == dates[signal_position]
        assert row.reference_close == signals["reference_close"].iloc[signal_position]
        if position + 1 < len(dates):
            assert row.execution_date == dates[signal_position + 1]
            assert row.execution_reference_close == prices.iloc[signal_position + 1]
        else:
            assert pd.isna(row.execution_date)
            assert pd.isna(row.execution_reference_close)
            assert row.execution_status == "no_fill"
            assert row.quantity == 0
    assert decisions["quantity"].tolist() == [0, 9, 9, 10, 20, 8, 9, 9, 0, 0, 0, 9]
    assert len(out["fills"]) == 8
    assert out["fills"]["timestamp"].tolist() == dates[2:9].tolist() + [dates[12]]
    assert out["fills"]["side"].tolist() == ["buy", "buy", "buy", "sell", "sell", "buy", "sell", "buy"]
    # No pending liquidation is fabricated by this lower-level fixture.
    assert out["result"].portfolio.quantity("TEST") == 9.0


def test_sma50_registry_compute_metadata_replay_and_fingerprint():
    deviations = np.linspace(-3.0, 4.0, 120)
    series = _series(100.0 * (1.0 + deviations / 100.0))
    methods = indicator_methods.compute_asset_methods("TEST", series)
    frame = methods.frame("sma50_deviation")

    assert list(frame.columns) == [
        "reference_close", "sma50", "deviation", "previous_deviation", "delta"
    ]
    assert frame["sma50"].iloc[:49].isna().all()
    expected_sma50 = series.rolling(50, min_periods=50).mean()
    expected_deviation = 100.0 * (series / expected_sma50 - 1.0)
    assert frame["sma50"].iloc[49:].tolist() == pytest.approx(expected_sma50.iloc[49:])
    assert frame["deviation"].iloc[49:].tolist() == pytest.approx(expected_deviation.iloc[49:])
    assert pd.isna(frame["deviation"].iloc[48])
    assert pd.isna(frame["previous_deviation"].iloc[49])
    assert pd.isna(frame["delta"].iloc[49])
    assert frame["delta"].iloc[50:].tolist() == pytest.approx(expected_deviation.diff().iloc[50:])
    assert indicator_methods.INDICATOR_SMA50_DEVIATION in indicator_methods.INDICATOR_NAMES

    metadata = methods.series_metadata(
        "sma50_deviation", price_basis="adj_close_ratio",
        calculation_start=series.index[49],
    )
    assert metadata.parameters["days"] == 50
    assert metadata.fingerprint == metadata.canonical_fingerprint()
    assert metadata.code_sha
    assert metadata.deps_sha
    replay = indicator_methods.replay_indicator_series(
        metadata.db_fields(), series, expected_frame=frame,
        dependency_versions=metadata.dependency_versions,
    )
    pd.testing.assert_frame_equal(replay, frame)

    changed = indicator_methods.build_indicator_series(
        "sma50_deviation", series, asset_id="TEST", price_basis="adj_close_ratio",
        warmup_start=series.index[0], calculation_start=series.index[49],
        calculation_end=series.index[-1], parameters={"days": 51},
    )
    assert changed.metadata.fingerprint != metadata.fingerprint
    assert changed.metadata.parameters["days"] == 51
    with pytest.raises(indicator_methods.IndicatorParameterError):
        indicator_methods.normalize_parameters("sma50_deviation", {"days": True})
    with pytest.raises(indicator_methods.IndicatorReplayMismatch):
        indicator_methods.replay_indicator_series(
            metadata, series,
            expected_frame=frame.assign(delta=frame["delta"] + 1.0),
            dependency_versions=metadata.dependency_versions,
        )


def test_sma50_negative_residual_and_negative_recovery_never_buy():
    deviations = [-2, -1, -3, -2, -1, -2, -1, 0, -1, 0]
    out = _run_sma50_signals(deviations)
    decisions = out["decisions"]
    assert decisions["order_type"].tolist() == [
        "hold", "hold", "sell", "hold", "hold", "sell", "hold", "hold", "sell"
    ]
    assert decisions["requested_budget"].tolist() == pytest.approx(
        [0, 0, 2000, 0, 0, 2000, 0, 0, 2000]
    )
    assert decisions["quantity"].eq(0).all()
    assert decisions["execution_status"].eq("no_fill").all()
    assert out["fills"].empty
    assert out["result"].portfolio.quantity("TEST") == 0.0
    assert out["result"].portfolio.cash == 10_000.0


def test_sma50_zero_equal_and_invalid_deviations_hold():
    deviations = [-1, 0, 0, 1, 1, 2, 2, 1, 1, 0, 0, 1, 1]
    valid = _run_sma50_signals(deviations)
    signals = valid["signals"].copy()
    signals.loc[signals.index[11], ["deviation", "previous_deviation", "delta"]] = np.nan
    out = r02.Sma50DeviationPyramiding(
        "TEST", signals, 10_000.0, r02.PyramidParams(**r02.DEFAULT_SMA50_PARAMS)
    )
    from backtest_lab.core import Runtime
    runtime = Runtime(out, 10_000.0, r02.RUNTIME_CONFIG)
    prices = signals["reference_close"].rename("TEST").to_frame()
    runtime.run(prices, start=signals.index[1])
    decisions = r02._decisions_frame(out, "SMA50")
    assert decisions["order_type"].tolist() == [
        "hold", "hold", "hold", "entry", "hold", "buy", "hold", "sell", "hold",
        "sell", "entry",
    ]
    assert pd.isna(decisions.iloc[0]["previous_deviation"])
    assert decisions.iloc[0]["order_type"] == "hold"
    assert decisions.iloc[0]["quantity"] == 0
    assert decisions.iloc[0]["execution_status"] == "no_fill"
    assert len(decisions) == int(signals["deviation"].notna().sum()) - 1
    assert decisions["timestamp"].tolist() == signals.index[signals["deviation"].notna()][:-1].tolist()


def test_sma50_cash_and_holdings_caps_and_fixed_unit():
    prices = [600.0] * 12
    out = _run(prices, kind="SMA50", initial_cash=1000.0,
               params=r02.PyramidParams(order_ratio=0.8).as_dict())
    assert out["decisions"]["quantity"].eq(0).all()
    assert out["decisions"]["requested_budget"].eq(0.0).all()
    assert out["decisions"]["order_unit"].eq(800.0).all()

    deviations = [-2, 1, 3, 5, -1, -2]
    constrained = _run_sma50_signals(deviations, initial_cash=10_500.0)
    decisions = constrained["decisions"]
    assert decisions["order_type"].tolist() == ["hold", "entry", "buy", "buy", "sell"]
    assert decisions["quantity"].tolist() == [0, 10, 10, 10, 21]
    assert decisions["execution_status"].tolist() == [
        "no_fill", "filled", "filled", "filled", "filled"
    ]
    assert decisions["order_unit"].eq(1050.0).all()
    assert decisions["requested_budget"].tolist() == pytest.approx([0, 1050, 1050, 1050, 2100])
    assert constrained["result"].portfolio.cash >= -1e-9
    assert constrained["result"].portfolio.quantity("TEST") == 9.0


def test_sma50_warmup_pending_final_and_execution_window():
    warm = r02.run_case("TEST", _series([100.0] * 50), "SMA50", initial_cash=10_000.0)
    assert len(warm["decisions"]) == 1
    assert warm["decisions"].iloc[0]["order_type"] == "hold"
    assert warm["decisions"].iloc[0]["execution_status"] == "no_fill"
    assert warm["fills"].empty
    assert warm["signals"]["deviation"].iloc[:-1].isna().all()
    assert warm["signals"]["deviation"].iloc[-1] == 0.0
    assert pd.isna(warm["signals"]["delta"].iloc[-1])

    # A warmup prefix may precede start; only the active window executes.
    long_series = _series(np.linspace(98.0, 102.0, 80))
    start = long_series.index[60]
    windowed = r02.run_case(
        "TEST", long_series, "SMA50", initial_cash=10_000.0,
        start=start, end=long_series.index[62],
    )
    decisions = windowed["decisions"]
    assert decisions.iloc[0]["signal_date"] == long_series.index[59]
    assert decisions.iloc[0]["execution_date"] == start
    assert decisions.iloc[-1]["signal_date"] == long_series.index[62]
    assert decisions.iloc[-1]["execution_status"] == "pending"
    assert pd.isna(decisions.iloc[-1]["execution_date"])
    assert windowed["positions"]["timestamp"].iloc[[0, -1]].tolist() == [start, long_series.index[62]]

    series = _series([100, 101, 102, 103, 102, 101])
    full = r02.run_case("TEST", series, "SMA50", initial_cash=10_000.0)
    assert len(full["decisions"]) == 1
    assert full["decisions"].iloc[0]["order_type"] == "hold"
    assert full["fills"].empty

    signals = _sma50_signals([-2, 1, 3, 2, 4, 3])
    strategy = r02.Sma50DeviationPyramiding(
        "TEST", signals, 10_000.0, r02.PyramidParams(**r02.DEFAULT_SMA50_PARAMS)
    )
    from backtest_lab.core import Runtime
    Runtime(strategy, 10_000.0, r02.RUNTIME_CONFIG).run(
        signals["reference_close"].rename("TEST").to_frame()
    )
    strategy.finalize(signals.index[-1], 10_000.0, 10.0)
    pending = strategy.decisions[-1]
    assert pending["signal_date"] == signals.index[-1]
    assert pending["order_type"] == "sell"
    assert pending["execution_status"] == "pending"
    assert pd.isna(pending["execution_date"])
    assert pd.isna(pending["execution_reference_close"])
    assert pending["quantity"] == 0


def test_sma50_next_close_execution_and_future_isolation():
    prices = np.concatenate((np.full(50, 100.0), [101, 103, 105, 104, 102, 103, 99, 98, 99, 100, 101, 101]))
    series = _series(prices)
    full = r02.run_case("TEST", series, "SMA50", initial_cash=10_000.0)
    assert len(full["decisions"]) >= 12

    # Altering a future close cannot change an earlier executed decision.
    changed = series.copy()
    changed.iloc[57] *= 2.0
    changed.iloc[58] *= 0.5
    altered = r02.run_case("TEST", changed, "SMA50", initial_cash=10_000.0)
    executed = full["decisions"][full["decisions"]["execution_date"].notna()]
    altered_executed = altered["decisions"][altered["decisions"]["execution_date"].notna()]
    pd.testing.assert_frame_equal(executed.iloc[:6], altered_executed.iloc[:6])
    pd.testing.assert_frame_equal(full["fills"].iloc[:5], altered["fills"].iloc[:5])

    for cutoff in (52, 55, 60, 65):
        prefix = series.iloc[:cutoff]
        truncated = r02.run_case("TEST", prefix, "SMA50", initial_cash=10_000.0)
        expected = full["decisions"][full["decisions"]["execution_date"] <= prefix.index[-1]]
        actual = truncated["decisions"][truncated["decisions"]["execution_date"].notna()]
        pd.testing.assert_frame_equal(actual.reset_index(drop=True), expected.reset_index(drop=True))
        pd.testing.assert_frame_equal(
            truncated["fills"], full["fills"][full["fills"]["timestamp"] <= prefix.index[-1]].reset_index(drop=True)
        )
        pd.testing.assert_frame_equal(truncated["signals"], full["signals"].iloc[:cutoff])
        assert truncated["decisions"].iloc[-1]["execution_status"] in {"pending", "no_fill"}


def test_single_5bps_cost_maps_to_ex05_split_without_double_charge():
    config = r02.runtime_config()
    assert config.fee_rate == pytest.approx(0.00015)
    assert config.slippage_bps == pytest.approx(3.5)
    assert config.fee_rate + config.slippage_bps / 10_000.0 == pytest.approx(0.0005)
    assert config.constrain_buys_to_cash is True

    scaled = r02.runtime_config(0.001)
    assert scaled.fee_rate == pytest.approx(0.0003)
    assert scaled.slippage_bps == pytest.approx(7.0)
    assert scaled.fee_rate + scaled.slippage_bps / 10_000.0 == pytest.approx(0.001)

    free = r02.runtime_config(0.0)
    assert free.fee_rate == 0.0 and free.slippage_bps == 0.0
    with pytest.raises(ValueError):
        r02.runtime_config(-0.0001)

    fills = _run()["fills"]
    assert not fills.empty
    for fill in fills.itertuples(index=False):
        expected_fill = fill.reference_price * (
            1.0 + r02.EX05_SLIPPAGE_BPS / 10_000.0
            if fill.side == "buy"
            else 1.0 - r02.EX05_SLIPPAGE_BPS / 10_000.0
        )
        assert fill.fill_price == pytest.approx(expected_fill)
        assert fill.fee == pytest.approx(fill.notional * r02.EX05_FEE_RATE)
        # fee + slippage, each applied once on the same fill.
        assert fill.cost / fill.notional == pytest.approx(0.0005, abs=2e-7)


def test_pyramid_confirmed_blocks_use_fixed_budgets_and_next_close_execution():
    out = _run()
    decisions = out["decisions"]

    assert decisions["order_type"].tolist() == [
        "entry", "buy", "buy", "exit", "sell", "hold", "entry", "buy", "buy", "exit",
    ]
    assert decisions["requested_budget"].tolist() == [
        1000.0, 1200.0, 1200.0, 2000.0, 2000.0, 0.0, 1000.0, 1200.0, 1200.0, 2000.0,
    ]
    assert decisions["quantity"].tolist() == [9, 11, 12, 20, 12, 0, 9, 11, 12, 19]
    assert (decisions["order_unit"] == 1000.0).all()

    dates = list(_series().index)
    for row in decisions.itertuples(index=False):
        assert row.timestamp == row.signal_date
        assert row.signal_date < row.execution_date
        assert row.execution_date == dates[dates.index(row.signal_date) + 1]
        assert row.reference_close == _series().loc[row.signal_date]
        assert row.execution_reference_close == _series().loc[row.execution_date]

    # One fill per filled decision, and every quantity is an integer.
    assert len(out["fills"]) == int((decisions["execution_status"] == "filled").sum())
    assert np.allclose(out["fills"]["quantity"], out["fills"]["quantity"].round())
    assert (decisions.loc[decisions["execution_status"] == "filled", "quantity"] > 0).all()
    assert (decisions.loc[decisions["execution_status"] == "no_fill", "quantity"] == 0).all()

    # Quantities never exceed the requested notional budget or available cash
    # once the Runtime fill costs are included.  Sizing uses the execution
    # close, while the decision row's reference_close is the signal close.
    assert (
        decisions["quantity"] * decisions["execution_reference_close"]
        <= decisions["requested_budget"] + 1e-9
    ).all()
    buys = decisions[decisions["order_type"].isin(["entry", "buy"])]
    all_in = (
        buys["quantity"]
        * buys["execution_reference_close"]
        * (1.0 + r02.EX05_SLIPPAGE_BPS / 10_000.0)
        * (1.0 + r02.EX05_FEE_RATE)
    )
    assert (all_in <= buys["pretrade_cash"] + 1e-9).all()


def test_pyramid_unit_is_independent_of_nav_and_price_level():
    base = _run()
    scaled = _run([price * 2 for price in PRICES])

    assert (base["decisions"]["order_unit"] == 1000.0).all()
    assert (scaled["decisions"]["order_unit"] == 1000.0).all()
    # Same initial capital and same fixed budgets despite the 2x price level;
    # only the integer quantity that fits each budget changes.
    assert scaled["decisions"]["requested_budget"].tolist() == base["decisions"]["requested_budget"].tolist()
    assert scaled["decisions"]["quantity"].tolist() != base["decisions"]["quantity"].tolist()


def test_pyramid_integer_cash_and_holdings_constraints():
    prices = [600, 601, 602, 603, 500, 499, 498]
    out = _run(prices, params=r02.pyramid_params(order_ratio=0.8), initial_cash=1000.0)
    decisions = out["decisions"]

    assert decisions["order_type"].tolist() == ["entry", "buy", "buy", "exit", "hold", "hold"]
    assert decisions["execution_status"].tolist() == [
        "filled", "no_fill", "no_fill", "filled", "no_fill", "no_fill",
    ]
    assert decisions["quantity"].tolist() == [1, 0, 0, 1, 0, 0]
    # The final confirmed block has no next session: its judgment is preserved
    # with a null execution date instead of being dropped.
    assert pd.isna(decisions.iloc[-1]["execution_date"])
    assert decisions.iloc[-1]["timestamp"] == decisions.iloc[-1]["signal_date"]
    assert out["fills"]["side"].tolist() == ["buy", "sell"]
    assert out["fills"]["quantity"].tolist() == [1, 1]

    # The 1200 budget leg is unaffordable after the entry, so no fractional
    # Runtime cash constraint is ever allowed to create a partial share.
    assert decisions.iloc[1]["requested_budget"] == 960.0
    assert decisions.iloc[1]["pretrade_cash"] < 960.0 * 1.0
    assert decisions.iloc[3]["requested_budget"] == 1600.0
    assert decisions.iloc[3]["pretrade_quantity"] == 1.0
    assert decisions.iloc[3]["quantity"] == 1

    positions = out["positions"]
    assert positions["cash"].min() >= -1e-9
    assert positions["quantity"].min() >= 0.0
    assert positions["quantity"].iloc[-1] == 0.0
    assert np.allclose(positions["quantity"], positions["quantity"].round())


def test_pyramid_sells_only_remaining_holdings_when_budget_exceeds_position():
    decisions = _run()["decisions"]
    sell = decisions.iloc[4]
    assert sell["order_type"] == "sell"
    assert sell["pretrade_quantity"] == 12.0
    assert sell["requested_budget"] == 2000.0
    assert sell["quantity"] == 12  # floor(2000 / 97) would be 20; holdings cap it.


def test_up_reversal_while_still_holding_is_an_additional_buy():
    out = _run(params=r02.pyramid_params(exit_multiplier=0.2, sell_multiplier=0.2))
    decisions = out["decisions"]
    reversal_buys = decisions[
        (decisions["order_type"] == "buy")
        & (decisions["reversal"])
        & (decisions["pretrade_quantity"] > 0)
    ]
    assert not reversal_buys.empty
    row = reversal_buys.iloc[0]
    assert row["direction"] == 1
    assert row["requested_budget"] == 1200.0
    assert row["quantity"] > 0


def test_no_confirmed_block_leaves_the_case_in_cash():
    flat = [100.0] * 8
    out = _run(flat)
    assert out["decisions"].empty
    assert out["fills"].empty
    assert (out["positions"]["quantity"] == 0.0).all()
    assert (out["positions"]["cash"] == 10_000.0).all()
    assert np.allclose(out["positions"]["equity"], 10_000.0)


def test_pyramid_params_validation_and_strategy_contract():
    assert r02.DEFAULT_PYRAMID_PARAMS == {
        "order_ratio": 0.10,
        "entry_multiplier": 1.0,
        "buy_multiplier": 1.2,
        "exit_multiplier": 2.0,
        "sell_multiplier": 2.0,
    }
    assert r02.pyramid_params(entry_multiplier=2.0)["entry_multiplier"] == 2.0
    assert r02.DEFAULT_SMA50_PARAMS == {
        "order_ratio": 0.10,
        "entry_multiplier": 1.0,
        "buy_multiplier": 1.0,
        "exit_multiplier": 2.0,
        "sell_multiplier": 2.0,
    }
    sma50 = r02.make_strategy("TEST", _series(), "SMA50", initial_cash=10_000.0)
    assert sma50.params == r02.DEFAULT_SMA50_PARAMS
    assert sma50.order_unit == pytest.approx(1000.0)
    with pytest.raises(ValueError):
        r02.make_strategy("TEST", _series(), "TREND25", params=r02.DEFAULT_SMA50_PARAMS)
    with pytest.raises(ValueError):
        r02.pyramid_params(unknown=1.0)
    with pytest.raises(ValueError):
        r02.pyramid_params(order_ratio=0.0)
    with pytest.raises(ValueError):
        r02.PyramidParams(buy_multiplier=-0.1)

    strategy = r02.make_strategy("TEST", _series(), "PYRAMID", initial_cash=10_000.0)
    assert strategy.symbol == "TEST"
    assert strategy.params == r02.DEFAULT_PYRAMID_PARAMS
    assert strategy.order_unit == pytest.approx(1000.0)
    assert strategy.decisions == []

    with pytest.raises(ValueError):
        r02.run_case("TEST", _series(), "UNKNOWN")
    with pytest.raises(ValueError):
        r02.make_strategy("TEST", _series(), "BH", params={"order_ratio": 0.2})


def test_trend25_reuses_r01_logic_with_integer_orders():
    dates = pd.to_datetime(["2024-01-02", "2024-01-31", "2024-02-01", "2024-02-29", "2024-03-01"])
    close = pd.Series([100.0, 105.0, 110.0, 99.0, 120.0], index=dates, name="TEST")

    out = r02.run_case("TEST", close, "TREND25")
    reference = concept_engine.run_case("TEST", close, "TREND25")

    # Target-update decisions are byte-for-byte the r01 carry-over logic; only
    # the realized order quantity (and therefore pretrade_weight) is integer.
    target_columns = [
        "timestamp", "prior_ref_close", "close", "sampled_return",
        "previous_target", "new_target", "trigger_type",
    ]
    pd.testing.assert_frame_equal(
        out["decisions"][target_columns], reference["decisions"][target_columns]
    )
    assert out["decisions"]["new_target"].tolist() == pytest.approx([0.6, 0.85, 1.0])
    assert np.allclose(out["fills"]["quantity"], out["fills"]["quantity"].round())
    # The integer adaptation stays within one research unit of the fractional
    # target order it wraps (sub-unit NAV differences come from integer rounding).
    assert (
        abs(out["fills"]["quantity"].to_numpy() - reference["fills"]["quantity"].to_numpy()) <= 1.0
    ).all()
    assert out["positions"]["target_weight"].iloc[[0, 2, 4]].tolist() == pytest.approx([0.6, 0.85, 1.0])


def test_buy_and_hold_is_a_single_integer_entry():
    prices = [600, 610, 620, 630, 640]
    out = _run(prices, kind="BH", initial_cash=1000.0)
    assert out["decisions"].shape[0] == 1
    assert out["decisions"].iloc[0]["trigger_type"] == "initial"
    assert out["decisions"].iloc[0]["new_target"] == 1.0
    assert out["fills"].shape[0] == 1
    assert out["fills"].iloc[0]["side"] == "buy"
    assert out["fills"].iloc[0]["quantity"] == 1.0
    assert out["positions"]["quantity"].nunique() == 1
    assert (out["positions"]["target_weight"] == 1.0).all()


def test_pyramid_never_reads_future_prices():
    full = _run()
    for cutoff in (5, 8, 12, 16):
        prefix = _series().iloc[: cutoff + 1]
        truncated = r02.run_case("TEST", prefix, "PYRAMID", initial_cash=10_000.0)
        last = prefix.index[-1]

        expected_decisions = full["decisions"][
            full["decisions"]["execution_date"] <= last
        ].reset_index(drop=True)
        executed = truncated["decisions"][
            truncated["decisions"]["execution_date"].notna()
        ].reset_index(drop=True)
        pd.testing.assert_frame_equal(executed, expected_decisions)
        expected_fills = full["fills"][full["fills"]["timestamp"] <= last].reset_index(drop=True)
        pd.testing.assert_frame_equal(truncated["fills"], expected_fills)

        # A confirmed block on the truncated final close is preserved as a
        # pending judgment rather than dropped or executed with future data.
        pending = truncated["decisions"][
            truncated["decisions"]["execution_status"].isin(["pending", "no_fill"])
            & truncated["decisions"]["execution_date"].isna()
        ]
        last_signal = daily_line_break_signals(_series().iloc[: cutoff + 1]).iloc[-1]
        if bool(last_signal["line_formed"]) and int(last_signal["direction"]) != 0:
            assert len(pending) == 1
            assert pending.iloc[0]["timestamp"] == last
            assert pending.iloc[0]["signal_date"] == last
            assert pending.iloc[0]["quantity"] == 0
        else:
            assert pending.empty

    # The shared indicator is also causal row by row.
    full_signals = daily_line_break_signals(_series())
    for cutoff in (1, 6, 11):
        prefix_signals = daily_line_break_signals(_series().iloc[: cutoff + 1])
        pd.testing.assert_frame_equal(prefix_signals, full_signals.iloc[: cutoff + 1])


def test_execution_window_uses_full_signal_warmup_and_inclusive_end():
    series = _series()
    start = series.index[7]
    out = r02.run_case("TEST", series, "PYRAMID", initial_cash=10_000.0, start=start)
    assert out["positions"]["timestamp"].iloc[0] == start
    assert out["decisions"].iloc[0]["timestamp"] == series.index[6]
    assert out["decisions"].iloc[0]["execution_date"] == start
    assert out["decisions"].iloc[0]["signal_date"] == series.index[6]

    windowed = r02.run_case(
        "TEST", series, "PYRAMID", initial_cash=10_000.0, start=start, end=series.index[9]
    )
    assert windowed["positions"]["timestamp"].iloc[0] == start
    assert windowed["positions"]["timestamp"].iloc[-1] == series.index[9]
    executed = windowed["decisions"][windowed["decisions"]["execution_date"].notna()]
    assert (executed["timestamp"] == executed["signal_date"]).all()
    assert (executed["signal_date"] < executed["execution_date"]).all()
    pending = windowed["decisions"][windowed["decisions"]["execution_status"] == "pending"]
    assert len(pending) == 1
    assert pending.iloc[0]["timestamp"] == series.index[9]
    assert pd.isna(pending.iloc[0]["execution_date"])


@pytest.mark.parametrize("kind", r02.KINDS)
def test_frame_contract_and_position_reconciliation(kind):
    out = _run(kind=kind)
    result = out["result"]
    positions = out["positions"]
    decisions = out["decisions"]

    assert list(positions.columns) == list(POSITION_COLUMNS)
    assert list(out["fills"].columns) == list(FILL_COLUMNS)
    if kind == "PYRAMID":
        assert list(decisions.columns) == list(r02.PYRAMID_COLUMNS)
        assert positions["target_weight"].isna().all()
    elif kind == "SMA50":
        assert list(decisions.columns) == list(r02.SMA50_COLUMNS)
        assert positions["target_weight"].isna().all()
        assert out["signals"] is out["strategy"].signals
        assert list(out["signals"].columns) == [
            "reference_close", "sma50", "deviation", "previous_deviation", "delta"
        ]
    else:
        assert list(decisions.columns) == list(DECISION_COLUMNS)
    assert len(positions) == len(result.equity)
    assert positions["timestamp"].tolist() == result.equity.index.tolist()
    assert np.allclose(positions["equity"], result.equity)
    assert np.allclose(
        positions["actual_weight"],
        positions["quantity"] * positions["price"] / positions["equity"],
    )
    assert out["strategy"].symbol == "TEST"


def test_observer_factory_receives_strategy_and_cannot_combine_with_observer():
    seen = []

    def factory(symbol, strategy):
        seen.append((symbol, strategy))
        return lambda *args: None

    out = r02.run_case("TEST", _series(), "PYRAMID", observer_factory=factory)
    assert seen[0][0] == "TEST"
    assert seen[0][1] is out["strategy"]
    assert len(out["positions"]) == len(_series())

    with pytest.raises(ValueError):
        r02.run_case("TEST", _series(), "PYRAMID", observer=lambda *args: None, observer_factory=factory)
