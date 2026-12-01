import pandas as pd
import pytest

from backtest_lab.core import Order, Runtime, RuntimeConfig


class ScriptedStrategy:
    def __init__(self, plans: list[list[Order]]) -> None:
        self._plans = plans
        self._step = 0

    def on_step(self, context):
        orders = self._plans[self._step] if self._step < len(self._plans) else []
        self._step += 1
        return list(orders)


class FlowOnlyStrategy:
    def on_step(self, context):
        return []


def _capture(events: list[dict]):
    def observer(timestamp, prices, portfolio, step_fills, flow, performance_index, is_prestart):
        events.append(
            {
                "timestamp": timestamp,
                "prices": dict(prices),
                "portfolio": portfolio,
                "fills": list(step_fills),
                "flow": flow,
                "performance": performance_index,
                "is_prestart": is_prestart,
            }
        )

    return observer


def test_prestart_event_uses_synthetic_timestamp_and_initial_state() -> None:
    index = pd.to_datetime(["2024-01-01", "2024-01-02", "2024-01-03"])
    prices = pd.DataFrame({"AAA": [100.0, 100.0, 100.0]}, index=index)
    events: list[dict] = []

    result = Runtime(
        FlowOnlyStrategy(),
        initial_cash=1_000,
        config=RuntimeConfig(initial_performance=50.0),
    ).run(prices, start="2024-01-02", observer=_capture(events))

    prestart = events[0]
    assert prestart["is_prestart"] is True
    assert prestart["timestamp"] == pd.Timestamp("2024-01-01")
    assert prestart["timestamp"] == result.performance.index[0]
    assert prestart["prices"] == {}
    assert prestart["portfolio"].cash == pytest.approx(1_000)
    assert prestart["portfolio"].positions == {}
    assert prestart["fills"] == []
    assert prestart["flow"] == 0.0
    assert prestart["performance"] == pytest.approx(50.0)


def test_events_are_post_fill_post_flow_for_multiple_assets() -> None:
    index = pd.to_datetime(["2024-01-01", "2024-01-02", "2024-01-03"])
    prices = pd.DataFrame(
        {"AAA": [100.0, 110.0, 121.0], "BBB": [50.0, 55.0, 60.0]},
        index=index,
    )
    plans = [
        [Order("AAA", "buy", 5), Order("BBB", "buy", 2)],
        [Order("AAA", "sell", 1), Order("BBB", "buy", 1)],
        [],
    ]
    events: list[dict] = []

    result = Runtime(ScriptedStrategy(plans), initial_cash=1_000).run(
        prices, observer=_capture(events)
    )

    assert len(events) == 1 + len(index)
    active = events[1:]
    expected_state = [
        (400.0, {"AAA": 5.0, "BBB": 2.0}),
        (455.0, {"AAA": 4.0, "BBB": 3.0}),
        (455.0, {"AAA": 4.0, "BBB": 3.0}),
    ]
    for event, timestamp, (cash, positions) in zip(active, index, expected_state):
        assert event["is_prestart"] is False
        assert event["timestamp"] == timestamp
        assert event["prices"] == prices.loc[timestamp].to_dict()
        assert event["portfolio"].cash == pytest.approx(cash)
        assert event["portfolio"].positions == pytest.approx(positions)
        assert event["portfolio"].value(event["prices"]) == pytest.approx(result.equity.loc[timestamp])
        assert event["performance"] == pytest.approx(result.performance.loc[timestamp])
        assert event["flow"] == 0.0

    assert [
        (fill.symbol, fill.side, fill.quantity) for fill in active[0]["fills"]
    ] == [("AAA", "buy", 5.0), ("BBB", "buy", 2.0)]
    assert [
        (fill.symbol, fill.side, fill.quantity) for fill in active[1]["fills"]
    ] == [("AAA", "sell", 1.0), ("BBB", "buy", 1.0)]
    assert active[2]["fills"] == []

    observed_fills = [fill for event in active for fill in event["fills"]]
    assert observed_fills == result.fills


def test_cash_flow_is_visible_in_same_step_event_without_performance_jump() -> None:
    index = pd.to_datetime(["2024-01-01", "2024-01-02"])
    prices = pd.DataFrame({"AAA": [100.0, 100.0]}, index=index)
    events: list[dict] = []

    result = Runtime(FlowOnlyStrategy(), initial_cash=1_000).run(
        prices,
        external_cash_flows={index[1]: 500.0},
        observer=_capture(events),
    )

    active = events[1:]
    assert active[0]["flow"] == 0.0
    assert active[0]["portfolio"].cash == pytest.approx(1_000)
    assert active[0]["performance"] == pytest.approx(100.0)

    assert active[1]["timestamp"] == index[1]
    assert active[1]["flow"] == pytest.approx(500.0)
    assert active[1]["portfolio"].cash == pytest.approx(1_500)
    assert active[1]["portfolio"].value(active[1]["prices"]) == pytest.approx(1_500)
    assert active[1]["fills"] == []
    assert active[1]["performance"] == pytest.approx(100.0)
    assert active[1]["performance"] == pytest.approx(result.performance.iloc[-1])


def test_events_never_expose_future_fills_or_prices() -> None:
    index = pd.to_datetime(["2024-01-01", "2024-01-02", "2024-01-03"])
    prices = pd.DataFrame({"AAA": [100.0, 200.0, 300.0]}, index=index)
    plans = [
        [Order("AAA", "buy", 1)],
        [Order("AAA", "sell", 1)],
        [Order("AAA", "buy", 2)],
    ]
    events: list[dict] = []

    Runtime(ScriptedStrategy(plans), initial_cash=1_000).run(
        prices, observer=_capture(events)
    )

    seen_fills = []
    previous_prices: dict[str, float] = {}
    for event, timestamp in zip(events[1:], index):
        assert event["timestamp"] == timestamp
        assert event["prices"] == {"AAA": prices.loc[timestamp, "AAA"]}
        assert event["prices"] != previous_prices
        previous_prices = event["prices"]
        assert all(fill.timestamp == timestamp for fill in event["fills"])
        seen_fills.extend(event["fills"])
        net_quantity = sum(
            fill.quantity if fill.side == "buy" else -fill.quantity for fill in seen_fills
        )
        assert event["portfolio"].quantity("AAA") == pytest.approx(net_quantity)

    assert len(seen_fills) == 3
    assert events[1]["portfolio"].quantity("AAA") == pytest.approx(1.0)
    assert events[2]["portfolio"].quantity("AAA") == pytest.approx(0.0)
    assert events[3]["portfolio"].quantity("AAA") == pytest.approx(2.0)


def test_observer_snapshot_is_sparse_and_prices_cover_signal_and_trade_assets() -> None:
    index = pd.to_datetime(["2024-01-01", "2024-01-02"])
    prices = pd.DataFrame(
        {"SIGNAL": [200.0, 210.0], "TRADE": [50.0, 55.0]},
        index=index,
    )
    plans = [
        [Order("TRADE", "buy", 4)],
        [Order("TRADE", "sell", 4)],
    ]
    events: list[dict] = []

    result = Runtime(ScriptedStrategy(plans), initial_cash=1_000).run(
        prices, observer=_capture(events)
    )

    active = events[1:]
    assert active[0]["portfolio"].positions == {"TRADE": 4.0}
    assert "SIGNAL" not in active[0]["portfolio"].positions
    assert set(active[0]["prices"]) == {"SIGNAL", "TRADE"}

    assert active[1]["portfolio"].positions == {}
    assert "TRADE" not in active[1]["portfolio"].positions
    assert active[1]["portfolio"].cash == pytest.approx(1_020)
    assert active[1]["prices"] == prices.loc[index[1]].to_dict()

    for event, timestamp in zip(active, index):
        assert event["portfolio"].value(event["prices"]) == pytest.approx(
            result.equity.loc[timestamp]
        )


def test_observer_does_not_change_legacy_results() -> None:
    index = pd.to_datetime(["2024-01-01", "2024-01-02", "2024-01-03"])
    prices = pd.DataFrame(
        {"AAA": [100.0, 102.0, 101.0], "BBB": [50.0, 49.0, 52.0]},
        index=index,
    )
    plans = [
        [Order("AAA", "buy", 10), Order("BBB", "buy", 20)],
        [Order("AAA", "sell", 5), Order("BBB", "buy", 3)],
    ]
    config = RuntimeConfig(fee_rate=0.001, slippage_bps=5, initial_performance=12.5)
    cash_flows = {index[2]: 250.0}

    def run(observer):
        return Runtime(ScriptedStrategy(plans), initial_cash=10_000, config=config).run(
            prices,
            external_cash_flows=cash_flows,
            start="2024-01-02",
            observer=observer,
        )

    legacy = run(None)
    events: list[dict] = []
    observed = run(_capture(events))

    assert observed.portfolio.cash == legacy.portfolio.cash
    assert observed.portfolio.positions == legacy.portfolio.positions
    assert observed.fills == legacy.fills
    pd.testing.assert_series_equal(observed.performance, legacy.performance)
    pd.testing.assert_series_equal(observed.equity, legacy.equity)
    assert len(events) == len(legacy.performance)
