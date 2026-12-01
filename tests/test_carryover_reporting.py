"""Fixture tests for host-side carry-over reporting analysis.

All archives are synthetic and in-memory; no run data is read or written.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Sequence

import numpy as np
import pandas as pd
import pytest

from backtest_lab.analysis.carryover_reporting import (
    ANNUAL_COLUMNS,
    DAILY_COLUMNS,
    FFN_COMPARISON_FIELDS,
    MONTHLY_COLUMNS,
    CarryoverAnalysisError,
    analyze_case,
    analyze_cases,
    analyze_frames,
    annual_returns,
    closed_trade_pnl,
    daily_presentation,
    ffn_comparison,
    ffn_summary,
    monthly_portfolio_pnl,
)
from backtest_lab.full_archive.direct_read import ArchiveReader

V3_SCHEMA = """
CREATE TABLE assets(
    asset_pk INTEGER PRIMARY KEY,
    asset_id TEXT NOT NULL UNIQUE,
    asset_key TEXT,
    symbol TEXT,
    market TEXT,
    currency TEXT,
    source TEXT,
    source_symbol TEXT,
    price_basis TEXT,
    calendar TEXT
);
CREATE TABLE cases(
    case_pk INTEGER PRIMARY KEY,
    case_id TEXT NOT NULL UNIQUE,
    label TEXT,
    kind TEXT,
    metric_basis TEXT,
    total_return REAL,
    cagr REAL,
    max_drawdown REAL,
    sharpe REAL,
    volatility REAL,
    calmar REAL,
    avg_exposure REAL,
    turnover REAL,
    cost_total REAL,
    metrics_json TEXT NOT NULL DEFAULT '{}',
    start_date TEXT,
    end_date TEXT,
    initial_performance REAL
);
CREATE TABLE case_state(
    case_pk INTEGER NOT NULL,
    timestamp TEXT NOT NULL,
    is_prestart INTEGER NOT NULL,
    nav REAL NOT NULL,
    cash REAL NOT NULL,
    performance_index REAL NOT NULL,
    external_flow REAL NOT NULL DEFAULT 0,
    actual_exposure REAL NOT NULL,
    target_exposure REAL,
    PRIMARY KEY (case_pk, timestamp)
);
CREATE TABLE fills(
    case_pk INTEGER NOT NULL,
    fill_id INTEGER NOT NULL,
    timestamp TEXT NOT NULL,
    asset_pk INTEGER NOT NULL,
    side TEXT NOT NULL,
    quantity REAL NOT NULL,
    reference_price REAL,
    fill_price REAL NOT NULL,
    notional REAL NOT NULL,
    fee REAL NOT NULL,
    slippage REAL,
    cost REAL,
    PRIMARY KEY (case_pk, fill_id)
);
"""

LEGACY_SCHEMA = """
CREATE TABLE assets(
    asset_id TEXT PRIMARY KEY,
    symbol TEXT,
    currency TEXT,
    source TEXT,
    calendar TEXT,
    price_basis TEXT
);
CREATE TABLE case_catalog(
    case_id TEXT PRIMARY KEY,
    strategy_id TEXT,
    revision TEXT,
    label TEXT,
    parameters_json TEXT,
    start_date TEXT,
    end_date TEXT,
    currency TEXT,
    asset_id TEXT,
    benchmark_case_id TEXT,
    case_kind TEXT,
    case_index INTEGER
);
CREATE TABLE equity_curves(
    case_id TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    equity REAL NOT NULL,
    performance_index REAL NOT NULL,
    external_flow REAL,
    PRIMARY KEY (case_id, timestamp)
);
"""


def _timeline(
    stamps: Sequence[pd.Timestamp],
    returns: Sequence[float],
    flows: Sequence[float] | None = None,
    *,
    initial_nav: float = 100_000.0,
    initial_performance: float = 100.0,
) -> tuple[list[float], list[float]]:
    """Mirror Runtime's flow-adjusted return recursion exactly."""

    if flows is None:
        flows = [0.0] * len(stamps)
    assert len(stamps) == len(returns) == len(flows)
    navs = [float(initial_nav)]
    performances = [float(initial_performance)]
    for period_return, flow in zip(returns, flows):
        current = (navs[-1] + float(flow)) * (1.0 + float(period_return))
        navs.append(current)
        performances.append(performances[-1] * (1.0 + float(period_return)))
    return navs, performances


def _equity_rows(
    prestart: pd.Timestamp,
    stamps: Sequence[pd.Timestamp],
    navs: Sequence[float],
    performances: Sequence[float],
    flows: Sequence[float],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = [
        {
            "timestamp": prestart,
            "nav": navs[0],
            "performance_index": performances[0],
            "external_flow": 0.0,
            "is_prestart": True,
        }
    ]
    for position, stamp in enumerate(stamps):
        rows.append(
            {
                "timestamp": stamp,
                "nav": navs[position + 1],
                "performance_index": performances[position + 1],
                "external_flow": flows[position],
                "is_prestart": False,
            }
        )
    return rows


def _v3_connection(
    *,
    equity_rows: Sequence[dict[str, Any]],
    fills: Sequence[dict[str, Any]] = (),
    case_row: dict[str, Any] | None = None,
) -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.executescript(V3_SCHEMA)
    connection.execute(
        "INSERT INTO assets(asset_pk, asset_id, asset_key, symbol, market, "
        "currency, source, source_symbol, price_basis, calendar) "
        "VALUES(1, 'AAA', 'AAA', 'AAA', 'TEST', 'USD', 'fixture', 'AAA', "
        "'adjusted_close', 'NYSE')"
    )
    record = {
        "case_pk": 1,
        "case_id": "CASE",
        "label": "Fixture",
        "kind": "TREND2",
        "metric_basis": "fixture FFN basis",
        "total_return": None,
        "cagr": None,
        "max_drawdown": None,
        "sharpe": None,
        "volatility": None,
        "calmar": None,
        "avg_exposure": None,
        "turnover": None,
        "cost_total": None,
        "metrics_json": "{}",
        "start_date": None,
        "end_date": None,
        "initial_performance": 100.0,
    }
    if case_row:
        record.update(case_row)
    columns = ", ".join(record)
    placeholders = ", ".join("?" for _ in record)
    connection.execute(
        f"INSERT INTO cases({columns}) VALUES({placeholders})",
        tuple(record.values()),
    )
    for row in equity_rows:
        connection.execute(
            "INSERT INTO case_state(case_pk, timestamp, is_prestart, nav, cash, "
            "performance_index, external_flow, actual_exposure, target_exposure) "
            "VALUES(1, ?, ?, ?, 0, ?, ?, 1.0, 1.0)",
            (
                pd.Timestamp(row["timestamp"]).date().isoformat(),
                1 if row["is_prestart"] else 0,
                float(row["nav"]),
                float(row["performance_index"]),
                float(row["external_flow"]),
            ),
        )
    for index, row in enumerate(fills, start=1):
        connection.execute(
            "INSERT INTO fills(case_pk, fill_id, timestamp, asset_pk, side, "
            "quantity, reference_price, fill_price, notional, fee, slippage, cost) "
            "VALUES(1, ?, ?, 1, ?, ?, ?, ?, ?, ?, 0, ?)",
            (
                index,
                pd.Timestamp(row["timestamp"]).date().isoformat(),
                row["side"],
                float(row["quantity"]),
                float(row.get("reference_price", row["fill_price"])),
                float(row["fill_price"]),
                float(row["quantity"]) * float(row["fill_price"]),
                float(row.get("fee", 0.0)),
                float(row.get("fee", 0.0)),
            ),
        )
    connection.commit()
    return connection


def _legacy_connection(
    *,
    equity_rows: Sequence[dict[str, Any]],
) -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.executescript(LEGACY_SCHEMA)
    connection.execute(
        "INSERT INTO assets(asset_id, symbol, currency, source, calendar, "
        "price_basis) VALUES('AAA', 'AAA', 'USD', 'fixture', 'NYSE', "
        "'adjusted_close')"
    )
    connection.execute(
        "INSERT INTO case_catalog(case_id, strategy_id, revision, label, "
        "parameters_json, start_date, end_date, currency, asset_id, "
        "benchmark_case_id, case_kind, case_index) "
        "VALUES('LEGACY', 'r01', 'r1', 'Legacy', '{}', '2019-12-30', "
        "'2020-02-28', 'USD', 'AAA', NULL, 'TREND2', 1)"
    )
    for row in equity_rows:
        connection.execute(
            "INSERT INTO equity_curves(case_id, timestamp, equity, "
            "performance_index, external_flow) VALUES('LEGACY', ?, ?, ?, ?)",
            (
                pd.Timestamp(row["timestamp"]).date().isoformat(),
                float(row["nav"]),
                float(row["performance_index"]),
                float(row["external_flow"]),
            ),
        )
    connection.commit()
    return connection


# ---------------------------------------------------------------------------
# Monthly portfolio P&L and presentation
# ---------------------------------------------------------------------------


def test_zero_flow_monthly_pnl_reconciles_and_marks_partial_months() -> None:
    stamps = pd.date_range("2020-01-15", "2020-03-10", freq="D")
    rng = np.random.default_rng(7)
    returns = rng.normal(0.0004, 0.004, len(stamps))
    navs, performances = _timeline(stamps, returns)
    rows = _equity_rows(
        pd.Timestamp("2020-01-14"),
        stamps,
        navs,
        performances,
        [0.0] * len(stamps),
    )

    monthly = monthly_portfolio_pnl(rows, prestart_timestamp="2020-01-14")
    assert tuple(monthly.columns) == MONTHLY_COLUMNS
    assert list(monthly["period"]) == ["2020-01", "2020-02", "2020-03"]
    assert list(monthly["partial"]) == [True, False, True]
    assert monthly["external_flow"].eq(0.0).all()

    expected_total = navs[-1] - navs[0]
    assert float(monthly["net_pnl"].sum()) == pytest.approx(
        expected_total, abs=1e-6
    )
    compounded = float(
        np.prod(1.0 + monthly["return_fraction"].to_numpy(dtype=float)) - 1.0
    )
    assert compounded == pytest.approx(performances[-1] / performances[0] - 1.0)

    first = monthly.iloc[0]
    assert first["start_date"] == "2020-01-14"
    assert first["end_date"] == "2020-01-31"
    assert first["nav_start"] == pytest.approx(navs[0])
    assert first["observations"] == 17  # 2020-01-15..2020-01-31 inclusive

    daily = daily_presentation(rows, prestart_timestamp="2020-01-14")
    assert tuple(daily.columns) == DAILY_COLUMNS
    assert daily["cumulative_return_pct"].iloc[0] == pytest.approx(0.0)
    assert daily["cumulative_return_pct"].iloc[-1] == pytest.approx(
        (performances[-1] / performances[0] - 1.0) * 100.0
    )
    assert daily["drawdown_pct"].max() <= 0.0
    assert daily["drawdown_pct"].iloc[0] == pytest.approx(0.0)
    assert bool(daily["is_prestart"].iloc[0]) is True

    annual = annual_returns(rows, prestart_timestamp="2020-01-14")
    assert tuple(annual.columns) == ANNUAL_COLUMNS
    assert len(annual) == 1
    assert int(annual.iloc[0]["year"]) == 2020
    assert bool(annual.iloc[0]["partial"]) is True
    assert float(annual.iloc[0]["return_fraction"]) == pytest.approx(
        performances[-1] / performances[0] - 1.0
    )

    analysis = analyze_frames("CASE", rows)
    assert analysis.observation_count == len(stamps)
    assert analysis.prestart_date == "2020-01-14"
    assert analysis.start_date == "2020-01-15"
    assert analysis.end_date == "2020-03-10"
    trough = daily["drawdown_pct"].idxmin()
    assert analysis.max_drawdown == pytest.approx(
        float(daily["drawdown_pct"].min()) / 100.0
    )
    assert analysis.max_drawdown_date == trough.date().isoformat()
    assert any("Partial month" in note for note in analysis.notes)


def test_nonzero_flows_are_excluded_from_dollar_pnl_but_return_uses_index() -> None:
    stamps = pd.date_range("2020-01-01", "2020-02-29", freq="D")
    returns = np.full(len(stamps), 0.0005)
    # A drawdown day makes the canonical MDD measurable.
    returns[20] = -0.02
    flows = np.zeros(len(stamps))
    flows[9] = 25_000.0  # 2020-01-10
    flows[44] = -10_000.0  # 2020-02-14
    navs, performances = _timeline(stamps, returns, flows)
    rows = _equity_rows(
        pd.Timestamp("2019-12-31"),
        stamps,
        navs,
        performances,
        flows,
    )

    monthly = monthly_portfolio_pnl(rows, prestart_timestamp="2019-12-31")
    assert list(monthly["period"]) == ["2020-01", "2020-02"]
    assert list(monthly["partial"]) == [False, False]
    january = monthly[monthly["period"] == "2020-01"].iloc[0]
    assert january["external_flow"] == pytest.approx(25_000.0)
    assert january["net_pnl"] == pytest.approx(
        float(navs[31]) - float(navs[0]) - 25_000.0
    )
    # The deposit does not create return: the January return is the product of
    # the daily Runtime period returns regardless of the flow.
    assert january["return_fraction"] == pytest.approx(
        performances[31] / performances[0] - 1.0
    )
    assert january["return_fraction"] == pytest.approx(
        np.prod(1.0 + returns[:31]) - 1.0
    )
    assert float(monthly["net_pnl"].sum()) == pytest.approx(
        float(navs[-1]) - float(navs[0]) - 15_000.0, abs=1e-6
    )

    daily = daily_presentation(rows, prestart_timestamp="2019-12-31")
    cumulative = daily["cumulative_return_pct"]
    assert cumulative.iloc[-1] == pytest.approx(
        (performances[-1] / performances[0] - 1.0) * 100.0
    )
    # The deposit day has a large NAV move but no return jump.
    assert daily["nav"].iloc[10] > daily["nav"].iloc[9] * 1.2
    assert cumulative.iloc[10] == pytest.approx(
        (performances[10] / performances[0] - 1.0) * 100.0
    )

    analysis = analyze_frames("CASE", rows)
    assert analysis.max_drawdown == pytest.approx(
        float(daily["drawdown_pct"].min()) / 100.0
    )
    assert analysis.max_drawdown < 0.0
    assert not any("does not reconcile" in note for note in analysis.notes)
    assert not any("do not compound" in note for note in analysis.notes)


def test_boundary_partial_month_and_year_labeling() -> None:
    stamps = pd.date_range("2019-12-15", "2021-02-10", freq="D")
    returns = np.full(len(stamps), 0.0)
    navs, performances = _timeline(stamps, returns)
    rows = _equity_rows(
        pd.Timestamp("2019-12-14"),
        stamps,
        navs,
        performances,
        [0.0] * len(stamps),
    )
    monthly = monthly_portfolio_pnl(rows, prestart_timestamp="2019-12-14")
    assert list(monthly["period"]) == [
        "2019-12",
        "2020-01",
        "2020-02",
        "2020-03",
        "2020-04",
        "2020-05",
        "2020-06",
        "2020-07",
        "2020-08",
        "2020-09",
        "2020-10",
        "2020-11",
        "2020-12",
        "2021-01",
        "2021-02",
    ]
    partial = dict(zip(monthly["period"], monthly["partial"]))
    assert partial["2019-12"] is True
    assert partial["2020-01"] is False
    assert partial["2021-02"] is True

    annual = annual_returns(rows, prestart_timestamp="2019-12-14")
    assert list(annual["year"]) == [2019, 2020, 2021]
    assert list(annual["partial"]) == [True, False, True]
    assert annual["return_fraction"].eq(0.0).all()


# ---------------------------------------------------------------------------
# Trade P&L
# ---------------------------------------------------------------------------


def _fills_frame(rows: Sequence[dict[str, Any]]) -> pd.DataFrame:
    return pd.DataFrame(list(rows))


def test_open_and_partial_positions_never_create_realized_pnl() -> None:
    fills = _fills_frame(
        [
            {"timestamp": "2020-01-02", "asset_id": "AAA", "side": "buy",
             "quantity": 10.0, "fill_price": 100.0, "fee": 0.10},
            {"timestamp": "2020-01-03", "asset_id": "AAA", "side": "buy",
             "quantity": 5.0, "fill_price": 110.0, "fee": 0.20},
            {"timestamp": "2020-01-06", "asset_id": "AAA", "side": "sell",
             "quantity": 4.0, "fill_price": 120.0, "fee": 0.10},
        ]
    )
    result = closed_trade_pnl(fills, case_id="CASE")
    assert result.trades == ()
    assert result.unpaired_fill_count == 0
    assert len(result.open_positions) == 1
    position = result.open_positions[0]
    assert position.asset_id == "AAA"
    assert position.start_date == "2020-01-02"
    assert position.last_fill_date == "2020-01-06"
    assert position.quantity == pytest.approx(11.0)
    assert position.cost_basis == pytest.approx(1000.0 + 550.0 + 0.30)
    assert not hasattr(position, "net_pnl")


def test_closed_trade_uses_actual_fill_prices_fees_and_dates() -> None:
    fills = _fills_frame(
        [
            {"timestamp": "2020-01-02", "symbol": "AAA", "side": "buy",
             "quantity": 10.0, "reference_price": 100.0,
             "fill_price": 100.05, "fee": 0.15},
            {"timestamp": "2020-01-03", "symbol": "AAA", "side": "sell",
             "quantity": 10.0, "reference_price": 110.0,
             "fill_price": 109.95, "fee": 0.165},
        ]
    )
    result = closed_trade_pnl(fills, case_id="CASE")
    assert result.unpaired_fill_count == 0
    assert result.open_positions == ()
    assert len(result.trades) == 1
    trade = result.trades[0]
    cost_basis = 10.0 * 100.05 + 0.15
    proceeds = 10.0 * 109.95 - 0.165
    assert trade.start_date == "2020-01-02"
    assert trade.end_date == "2020-01-03"
    assert trade.quantity == pytest.approx(10.0)
    assert trade.average_buy_price == pytest.approx(100.05)
    assert trade.average_sell_price == pytest.approx(109.95)
    assert trade.buy_notional == pytest.approx(1000.5)
    assert trade.sell_notional == pytest.approx(1099.5)
    assert trade.fees == pytest.approx(0.315)
    assert trade.cost_basis == pytest.approx(cost_basis)
    assert trade.proceeds == pytest.approx(proceeds)
    assert trade.net_pnl == pytest.approx(proceeds - cost_basis)
    assert trade.return_fraction == pytest.approx(
        (proceeds - cost_basis) / cost_basis
    )
    assert trade.holding_days == 1
    assert trade.fill_count == 2


def test_same_day_fill_order_is_preserved_for_partial_and_reentry() -> None:
    same_day = "2020-02-05"
    fills = _fills_frame(
        [
            {"timestamp": same_day, "asset_id": "AAA", "side": "buy",
             "quantity": 10.0, "fill_price": 100.0, "fee": 0.0},
            {"timestamp": same_day, "asset_id": "AAA", "side": "sell",
             "quantity": 5.0, "fill_price": 110.0, "fee": 0.0},
            {"timestamp": same_day, "asset_id": "AAA", "side": "buy",
             "quantity": 5.0, "fill_price": 120.0, "fee": 0.0},
            {"timestamp": same_day, "asset_id": "AAA", "side": "sell",
             "quantity": 10.0, "fill_price": 130.0, "fee": 0.0},
        ]
    )
    result = closed_trade_pnl(fills, case_id="CASE")
    assert result.unpaired_fill_count == 0
    assert result.open_positions == ()
    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.quantity == pytest.approx(15.0)
    assert trade.buy_notional == pytest.approx(1000.0 + 600.0)
    assert trade.sell_notional == pytest.approx(550.0 + 1300.0)
    assert trade.net_pnl == pytest.approx(250.0)
    assert trade.start_date == same_day
    assert trade.end_date == same_day
    assert trade.holding_days == 0
    assert trade.fill_count == 4


def test_same_day_close_then_reentry_produces_two_ordered_trades() -> None:
    fills = _fills_frame(
        [
            {"timestamp": "2020-01-02", "asset_id": "AAA", "side": "buy",
             "quantity": 10.0, "fill_price": 100.0, "fee": 0.10},
            {"timestamp": "2020-01-03", "asset_id": "AAA", "side": "sell",
             "quantity": 10.0, "fill_price": 110.0, "fee": 0.10},
            {"timestamp": "2020-01-03", "asset_id": "AAA", "side": "buy",
             "quantity": 5.0, "fill_price": 105.0, "fee": 0.05},
            {"timestamp": "2020-01-03", "asset_id": "AAA", "side": "sell",
             "quantity": 5.0, "fill_price": 106.0, "fee": 0.05},
        ]
    )
    result = closed_trade_pnl(fills, case_id="CASE")
    assert len(result.trades) == 2
    first, second = result.trades
    assert first.net_pnl == pytest.approx(1100.0 - 0.10 - (1000.0 + 0.10))
    assert second.net_pnl == pytest.approx(530.0 - 0.05 - (525.0 + 0.05))
    assert first.start_date == "2020-01-02"
    assert first.end_date == "2020-01-03"
    assert second.start_date == "2020-01-03"
    assert second.end_date == "2020-01-03"


def test_quantity_tolerance_closes_tiny_residual() -> None:
    fills = _fills_frame(
        [
            {"timestamp": "2020-01-02", "asset_id": "AAA", "side": "buy",
             "quantity": 10.0, "fill_price": 100.0, "fee": 0.0},
            {"timestamp": "2020-01-03", "asset_id": "AAA", "side": "sell",
             "quantity": 10.0 + 1e-10, "fill_price": 101.0, "fee": 0.0},
        ]
    )
    result = closed_trade_pnl(fills)
    assert len(result.trades) == 1
    assert result.open_positions == ()


def test_unpaired_or_oversold_fills_are_not_invented() -> None:
    unpaired = closed_trade_pnl(
        _fills_frame(
            [
                {"timestamp": "2020-01-02", "asset_id": "AAA", "side": "sell",
                 "quantity": 5.0, "fill_price": 100.0, "fee": 0.0},
            ]
        )
    )
    assert unpaired.trades == ()
    assert unpaired.unpaired_fill_count == 1
    assert unpaired.notes

    oversold = closed_trade_pnl(
        _fills_frame(
            [
                {"timestamp": "2020-01-02", "asset_id": "AAA", "side": "buy",
                 "quantity": 10.0, "fill_price": 100.0, "fee": 0.0},
                {"timestamp": "2020-01-03", "asset_id": "AAA", "side": "sell",
                 "quantity": 11.0, "fill_price": 100.0, "fee": 0.0},
            ]
        )
    )
    assert oversold.trades == ()
    assert oversold.unpaired_fill_count == 1
    assert oversold.open_positions == ()


def test_closed_trade_pnl_reconciles_to_flow_adjusted_nav() -> None:
    # Buy 10 @100 (fee 0.10) and sell 10 @110 (fee 0.10): fee-net P&L 99.80.
    # A 5,000 deposit on the buy date must not change the trade P&L or the
    # monthly flow-adjusted dollar P&L.
    navs = [100_000.0, 104_999.90, 105_099.80]
    flows = [0.0, 5_000.0, 0.0]
    performances = [100.0, 100.0 * (navs[1] / (navs[0] + flows[1]))]
    performances.append(performances[-1] * (navs[2] / navs[1]))
    rows = _equity_rows(
        pd.Timestamp("2020-01-31"),
        [pd.Timestamp("2020-02-03"), pd.Timestamp("2020-02-04")],
        navs,
        performances,
        flows[1:],
    )
    fills = _fills_frame(
        [
            {"timestamp": "2020-02-03", "asset_id": "AAA", "side": "buy",
             "quantity": 10.0, "fill_price": 100.0, "fee": 0.10},
            {"timestamp": "2020-02-04", "asset_id": "AAA", "side": "sell",
             "quantity": 10.0, "fill_price": 110.0, "fee": 0.10},
        ]
    )
    analysis = analyze_frames("CASE", rows, fills)
    assert len(analysis.closed_trades) == 1
    assert analysis.open_positions == ()
    trade = analysis.closed_trades[0]
    assert trade.net_pnl == pytest.approx(99.80)
    assert analysis.monthly["net_pnl"].sum() == pytest.approx(99.80)
    assert analysis.monthly["net_pnl"].sum() == pytest.approx(
        navs[-1] - navs[0] - 5_000.0
    )
    assert analysis.monthly.iloc[0]["external_flow"] == pytest.approx(5_000.0)
    assert analysis.monthly.iloc[0]["end_date"] == "2020-02-04"
    assert not any("does not reconcile" in note for note in analysis.notes)


# ---------------------------------------------------------------------------
# FFN summary
# ---------------------------------------------------------------------------


def _long_timeline() -> list[dict[str, Any]]:
    stamps = pd.date_range("2020-01-01", "2022-12-31", freq="B")
    rng = np.random.default_rng(11)
    returns = rng.normal(0.0003, 0.006, len(stamps))
    navs, performances = _timeline(stamps, returns)
    return _equity_rows(
        pd.Timestamp("2019-12-31"),
        stamps,
        navs,
        performances,
        [0.0] * len(stamps),
    )


def test_ffn_summary_prefers_stored_values_and_derives_only_gaps() -> None:
    rows = _long_timeline()
    metrics = {
        "sortino": 1.25,
        "best_month": 0.031,
        "worst_month": -0.024,
    }
    case_row = {
        "total_return": 0.5,
        "cagr": 0.11,
        "max_drawdown": -0.22,
        "sharpe": 0.88,
        "volatility": 0.16,
        "calmar": 0.5,
        "metrics_json": json.dumps(metrics),
        "metric_basis": "stored fixture basis",
    }
    analysis = analyze_frames("CASE", rows, case_row=case_row)
    summary = analysis.ffn
    assert summary.total_return == pytest.approx(0.5)
    assert summary.cagr == pytest.approx(0.11)
    assert summary.max_drawdown == pytest.approx(-0.22)
    assert summary.daily_sharpe == pytest.approx(0.88)
    assert summary.volatility == pytest.approx(0.16)
    assert summary.daily_sortino == pytest.approx(1.25)
    assert summary.best_month == pytest.approx(0.031)
    assert summary.worst_month == pytest.approx(-0.024)
    assert summary.metric_basis == "stored fixture basis"
    assert "total_return" not in summary.derived_fields
    assert "daily_sortino" not in summary.derived_fields
    assert "best_year" in summary.derived_fields
    assert any("derived host-side" in note for note in analysis.notes)

    comparison = ffn_comparison({"CASE": analysis})
    assert tuple(comparison.columns) == ("case_id", *FFN_COMPARISON_FIELDS)
    assert comparison.iloc[0]["case_id"] == "CASE"
    assert comparison.iloc[0]["total_return"] == pytest.approx(0.5)


def test_missing_stored_metrics_fall_back_to_host_ffn() -> None:
    rows = _long_timeline()
    analysis = analyze_frames("CASE", rows)
    summary = analysis.ffn
    assert summary.total_return is not None
    assert summary.cagr is not None
    assert summary.max_drawdown is not None
    assert summary.daily_sharpe is not None
    assert summary.daily_sortino is not None
    assert summary.best_month is not None
    assert summary.best_year is not None
    assert summary.winning_year_fraction is not None
    assert "total_return" in summary.derived_fields
    assert "max_drawdown" in summary.derived_fields


def test_public_ffn_summary_requires_positive_unique_series() -> None:
    with pytest.raises(CarryoverAnalysisError):
        ffn_summary(pd.Series([], dtype=float))
    duplicated = pd.Series(
        [100.0, 101.0],
        index=pd.DatetimeIndex(["2020-01-02", "2020-01-02"]),
    )
    with pytest.raises(CarryoverAnalysisError):
        ffn_summary(duplicated)
    nonpositive = pd.Series(
        [100.0, 0.0],
        index=pd.DatetimeIndex(["2020-01-02", "2020-01-03"]),
    )
    with pytest.raises(CarryoverAnalysisError):
        ffn_summary(nonpositive)


# ---------------------------------------------------------------------------
# Canonical v3 archive integration
# ---------------------------------------------------------------------------


def test_analyze_case_reads_v3_direct_tables_and_reconciles() -> None:
    stamps = pd.date_range("2020-01-01", "2020-04-30", freq="B")
    returns = np.full(len(stamps), 0.001)
    flows = np.zeros(len(stamps))
    flows[15] = 5_000.0
    navs, performances = _timeline(stamps, returns, flows)
    equity_rows = _equity_rows(
        pd.Timestamp("2019-12-31"),
        stamps,
        navs,
        performances,
        flows,
    )
    fills = [
        {"timestamp": "2020-01-02", "side": "buy", "quantity": 10.0,
         "fill_price": 100.0, "fee": 0.10},
        {"timestamp": "2020-03-02", "side": "sell", "quantity": 10.0,
         "fill_price": 120.0, "fee": 0.12},
        {"timestamp": "2020-03-03", "side": "buy", "quantity": 5.0,
         "fill_price": 121.0, "fee": 0.06},
    ]
    connection = _v3_connection(
        equity_rows=equity_rows,
        fills=fills,
        case_row={
            "total_return": 0.42,
            "cagr": 0.2,
            "max_drawdown": -0.1,
            "sharpe": 0.7,
            "metrics_json": json.dumps({"sortino": 0.9}),
        },
    )
    try:
        reader = ArchiveReader(connection)
        assert reader.layout().version == 3
        analysis = analyze_case(reader, "CASE")
        assert analysis.case_id == "CASE"
        assert analysis.observation_count == len(stamps)
        assert analysis.start_date == stamps[0].date().isoformat()
        assert analysis.end_date == stamps[-1].date().isoformat()
        assert len(analysis.closed_trades) == 1
        trade = analysis.closed_trades[0]
        assert trade.net_pnl == pytest.approx(1200.0 - 0.12 - (1000.0 + 0.10))
        assert len(analysis.open_positions) == 1
        assert analysis.open_positions[0].quantity == pytest.approx(5.0)
        assert float(analysis.monthly["net_pnl"].sum()) == pytest.approx(
            float(navs[-1]) - float(navs[0]) - 5_000.0, abs=1e-6
        )
        assert analysis.ffn.total_return == pytest.approx(0.42)
        assert analysis.ffn.daily_sortino == pytest.approx(0.9)
        assert any("Open positions" in note for note in analysis.notes)

        collected = analyze_cases(reader, ["CASE"])
        assert list(collected) == ["CASE"]
        assert collected["CASE"].observation_count == len(stamps)

        direct = analyze_case(connection, "CASE")
        assert direct.case_id == "CASE"
        assert direct.observation_count == len(stamps)
    finally:
        connection.close()


def test_analyze_case_supports_legacy_equity_curves() -> None:
    stamps = pd.date_range("2020-01-02", "2020-02-28", freq="B")
    returns = np.full(len(stamps), 0.0005)
    navs, performances = _timeline(stamps, returns)
    equity_rows = _equity_rows(
        pd.Timestamp("2019-12-30"),
        stamps,
        navs,
        performances,
        [0.0] * len(stamps),
    )
    connection = _legacy_connection(equity_rows=equity_rows)
    try:
        reader = ArchiveReader(connection)
        assert reader.layout().version == 1
        analysis = analyze_case(reader, "LEGACY")
        assert analysis.prestart_date == "2019-12-30"
        assert analysis.start_date == "2020-01-02"
        assert analysis.end_date == stamps[-1].date().isoformat()
        assert analysis.closed_trades == ()
        assert analysis.open_positions == ()
        assert list(analysis.monthly["period"]) == ["2020-01", "2020-02"]
        assert analysis.monthly.iloc[0]["start_date"] == "2019-12-30"
        assert analysis.ffn.total_return == pytest.approx(
            performances[-1] / performances[0] - 1.0
        )
    finally:
        connection.close()


def test_legacy_stored_performance_metrics_are_preferred() -> None:
    stamps = pd.date_range("2020-01-02", "2020-02-28", freq="B")
    returns = np.full(len(stamps), 0.0005)
    navs, performances = _timeline(stamps, returns)
    equity_rows = _equity_rows(
        pd.Timestamp("2019-12-30"),
        stamps,
        navs,
        performances,
        [0.0] * len(stamps),
    )
    connection = _legacy_connection(equity_rows=equity_rows)
    connection.execute(
        "CREATE TABLE performance_metrics(case_id TEXT PRIMARY KEY, "
        "total_return REAL, cagr REAL, max_drawdown REAL, sharpe REAL, "
        "volatility REAL, calmar REAL, sortino REAL)"
    )
    connection.execute(
        "INSERT INTO performance_metrics VALUES("
        "'LEGACY', 0.123, 0.045, -0.067, 0.81, 0.13, 0.44, 1.17)"
    )
    connection.commit()
    try:
        analysis = analyze_case(connection, "LEGACY")
        summary = analysis.ffn
        assert summary.total_return == pytest.approx(0.123)
        assert summary.cagr == pytest.approx(0.045)
        assert summary.max_drawdown == pytest.approx(-0.067)
        assert summary.daily_sharpe == pytest.approx(0.81)
        assert summary.volatility == pytest.approx(0.13)
        assert summary.calmar == pytest.approx(0.44)
        assert summary.daily_sortino == pytest.approx(1.17)
        assert "total_return" not in summary.derived_fields
        assert "daily_sortino" not in summary.derived_fields
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# In-memory Runtime-frame support
# ---------------------------------------------------------------------------


def test_analyze_frames_accepts_runtime_equity_and_fills_frames() -> None:
    stamps = pd.date_range("2020-01-01", "2020-02-28", freq="B")
    returns = np.full(len(stamps), 0.001)
    navs, performances = _timeline(stamps, returns)
    equity = pd.DataFrame(
        {
            "timestamp": [pd.Timestamp("2019-12-31"), *stamps],
            "equity": navs,
            "performance_index": performances,
            "external_flow": [0.0] * len(navs),
            "is_prestart": [True, *([False] * len(stamps))],
        }
    )
    fills = pd.DataFrame(
        [
            {"timestamp": "2020-01-02", "symbol": "AAA", "side": "buy",
             "quantity": 10.0, "fill_price": 100.0, "fee": 0.1},
            {"timestamp": "2020-02-03", "symbol": "AAA", "side": "sell",
             "quantity": 10.0, "fill_price": 105.0, "fee": 0.1},
        ]
    )
    analysis = analyze_frames("CASE", equity, fills)
    assert analysis.observation_count == len(stamps)
    assert len(analysis.closed_trades) == 1
    assert analysis.closed_trades[0].net_pnl == pytest.approx(
        1050.0 - 0.1 - (1000.0 + 0.1)
    )
    assert analysis.start_date == "2020-01-01"
    assert analysis.end_date == stamps[-1].date().isoformat()
