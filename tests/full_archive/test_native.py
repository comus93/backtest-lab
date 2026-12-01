"""Contract tests for the native v3 Run writer.

These tests exercise the writer directly with a deterministic synthetic
Runtime-equivalent driver: prestart, post-fill/post-flow valuations, sparse
holdings, valuation overrides, integer PK/FK schema, as-of decision targets,
explicit zero targets, no-fill decisions, metadata, and stale-schema absence.
They do not touch 0005/0006/0007, real CSVs or the Catalog.
"""

from __future__ import annotations

import json
import math
import sqlite3
from contextlib import closing
from pathlib import Path

import pandas as pd
import pytest

from backtest_lab.core import BacktestResult, Fill, Portfolio
from backtest_lab.full_archive.native import (
    CONTRACT_VERSION,
    REQUIRED_METADATA_KEYS,
    SCHEMA_VERSION,
    RunWriter,
    RunWriterConflictError,
    RunWriterValidationError,
)
from backtest_lab.strategies.gold_trend_research import concept_engine, concept_run

DATES = ("2020-01-02", "2020-01-03", "2020-01-06")
PRESTART = "2020-01-01"
ASSETS = (
    ("QQQ", "US:QQQ", "QQQ"),
    ("QLD", "US:QLD", "QLD"),
    ("PSQ", "US:PSQ", "PSQ"),
    ("SPY", "US:SPY", "SPY"),
    ("GLD", "US:GLD", "GLD"),
)
PRICES = {
    "QQQ": (100.0, 101.0, 102.0),
    "QLD": (50.0, 51.0, 52.0),
    "PSQ": (20.0, 19.8, 19.6),
    "SPY": (300.0, 302.0, 303.0),
    "GLD": (150.0, 151.0, 152.0),
}
ALLOWED_TABLES = {
    "run_metadata",
    "cases",
    "assets",
    "case_assets",
    "input_prices",
    "case_state",
    "asset_holdings",
    "decisions",
    "decision_targets",
    "fills",
    "case_benchmarks",
    "source_files",
    "verification",
}
FORBIDDEN_TABLES = {
    "runs",
    "case_catalog",
    "performance_metrics",
    "position_weights",
    "equity_curves",
    "equity_prestart",
    "equity_flow_index",
    "holdings",
    "holdings_single_asset",
    "holdings_multi_asset",
    "rebalance_targets",
    "wide_equity_ref",
    "prestart_ref",
}


def _metadata() -> dict[str, object]:
    return {
        "run_key": "gold_trend_research/r01/20990101-9999",
        "strategy_id": "gold_trend_research",
        "revision": "r01",
        "execution_kind": "native",
        "parent_run_key": None,
        "schema_version": SCHEMA_VERSION,
        "contract_version": CONTRACT_VERSION,
        "code_sha": "deadbeef",
        "dirty_source_hash": {"src/backtest_lab/core.py": "abc"},
        "dependency_versions": {"python": "3.11", "pandas": "2.2"},
        "initial_settings": {"fee_rate": 0.0, "warmup": "2019-12-01"},
        "input_fingerprint": "sha256:" + "a" * 64,
        "source_basis": "frozen-20261129-0005",
        "price_basis": "close",
        "calendar": "NYSE",
        "timezone": "America/New_York",
        "fee_slippage_flow_timing": {
            "fee": "per-fill",
            "slippage": "per-fill",
            "flow": "post-fill",
        },
        "metric_definition": {"source": "ffn", "performance_index": "authoritative"},
        "indicator_methods_fingerprint": {
            "QQQ": {
                "sma105": "a" * 64,
                "sma_days": 105,
                "line_break_3": "b" * 64,
            }
        },
        "execution_status": "completed",
    }


def _assets() -> list[dict[str, object]]:
    return [
        {
            "asset_id": asset_id,
            "asset_key": asset_key,
            "symbol": symbol,
            "market": "US",
            "currency": "USD",
            "source": "synthetic",
            "source_symbol": symbol,
            "price_basis": "close",
            "calendar": "NYSE",
        }
        for asset_id, asset_key, symbol in ASSETS
    ]


def _input_prices() -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for asset_id, _, symbol in ASSETS:
        for timestamp, close in zip(DATES, PRICES[symbol]):
            rows.append(
                {
                    "asset_id": asset_id,
                    "timestamp": timestamp,
                    "close": close,
                    "open": close - 1.0,
                    "high": close + 1.0,
                    "low": close - 2.0,
                    "volume": 1000.0,
                    "adj_close": None,
                    "dividends": None,
                    "stock_splits": None,
                    "capital_gains": None,
                    "extras_json": {"vendor": "synthetic"},
                }
            )
    return rows


def _case(case_id: str, label: str, kind: str, initial_cash: float,
          parameters: dict[str, object], *, start_date: str = DATES[0],
          end_date: str = DATES[-1]) -> dict[str, object]:
    return {
        "case_id": case_id,
        "label": label,
        "kind": kind,
        "strategy_id": "gold_trend_research",
        "revision": "r01",
        "parameters_json": parameters,
        "start_date": start_date,
        "end_date": end_date,
        "currency": "USD",
        "initial_cash": initial_cash,
        "initial_performance": 100.0,
        "metric_basis": "daily_total_return",
    }


class _Strategy:
    def __init__(self, symbol: str | None) -> None:
        self.symbol = symbol
        self.decisions: list[dict[str, object]] = []


def _metrics(
    *,
    case_id: str,
    label: str,
    kind: str,
    parameters: dict[str, object],
    fills: list[Fill],
    performance: pd.Series,
) -> dict[str, object]:
    fee_total = sum(float(fill.fee) for fill in fills)
    slippage_total = sum(
        abs(float(fill.fill_price) - float(fill.reference_price)) * float(fill.quantity)
        for fill in fills
    )
    total_return = float(performance.iloc[-1]) / float(performance.iloc[0]) - 1.0
    metrics: dict[str, object] = {
        "case_id": case_id,
        "label": label,
        "kind": kind,
        "total_return": total_return,
        "cagr": 0.123,
        "max_drawdown": -0.02,
        "sharpe": 0.5,
        "volatility": 0.1,
        "calmar": 0.2,
        "avg_exposure": 0.4,
        "turnover": 0.3,
        "cost_total": fee_total + slippage_total,
        "fee_total": fee_total,
        "slippage_total": slippage_total,
        "sortino": 0.8,
        "custom_metric": 7.5,
    }
    metrics.update(parameters)
    return metrics


def _run_case(
    writer: RunWriter,
    *,
    case_id: str,
    initial_cash: float,
    initial_performance: float,
    label: str,
    kind: str,
    parameters: dict[str, object],
    strategy: _Strategy,
    steps: list[dict[str, object]],
) -> tuple[BacktestResult, dict[str, object]]:
    callback = writer.observer(case_id, strategy)
    portfolio = Portfolio(cash=float(initial_cash))
    fills: list[Fill] = []
    performance_values = [float(initial_performance)]
    performance_index = [pd.Timestamp(PRESTART)]
    equity_values: list[float] = []
    equity_index: list[pd.Timestamp] = []
    previous_value = float(initial_cash)

    callback(
        pd.Timestamp(PRESTART),
        {},
        portfolio.snapshot(),
        [],
        0.0,
        float(initial_performance),
        True,
    )

    for step in steps:
        timestamp = pd.Timestamp(step["timestamp"])
        prices = {symbol: float(value) for symbol, value in step["prices"].items()}
        step_fills = list(step.get("fills", []))
        for fill in step_fills:
            portfolio.apply_fill(fill)
            fills.append(fill)
        flow = float(step.get("flow", 0.0))
        if flow:
            portfolio.apply_cash_flow(flow)
        value = portfolio.value(prices)
        denominator = previous_value + flow
        period_return = value / denominator - 1.0
        performance_values.append(performance_values[-1] * (1.0 + period_return))
        performance_index.append(timestamp)
        equity_values.append(value)
        equity_index.append(timestamp)
        for decision in step.get("decisions", []):
            strategy.decisions.append(decision)
        callback(
            timestamp,
            prices,
            portfolio.snapshot(),
            step_fills,
            flow,
            performance_values[-1],
            False,
        )
        previous_value = value

    result = BacktestResult(
        portfolio=portfolio,
        fills=fills,
        performance=pd.Series(
            performance_values,
            index=pd.DatetimeIndex(performance_index),
            name="performance",
        ),
        equity=pd.Series(
            equity_values,
            index=pd.DatetimeIndex(equity_index),
            name="equity",
        ),
    )
    metrics = _metrics(
        case_id=case_id,
        label=label,
        kind=kind,
        parameters=parameters,
        fills=fills,
        performance=result.performance,
    )
    writer.finish_case(case_id, result, metrics)
    return result, metrics


def _fill(timestamp: str, symbol: str, side: str, quantity: float,
          price: float, fee: float) -> Fill:
    return Fill(
        timestamp=pd.Timestamp(timestamp),
        symbol=symbol,
        side=side,
        quantity=quantity,
        reference_price=price,
        fill_price=price,
        fee=fee,
    )


def _build_run(tmp_path: Path) -> tuple[Path, RunWriter, dict[str, BacktestResult]]:
    db_path = tmp_path / "run" / "research.sqlite"
    writer = RunWriter(db_path)
    writer.initialize(
        _metadata(),
        _assets(),
        _input_prices(),
        source_files=[
            {
                "source_id": "frozen-0005",
                "locator": "runs/gold_trend_research/r01/20261129-0005/input",
                "role": "input_prices",
                "sha256": "b" * 64,
                "bytes": 4096,
                "rows": len(_input_prices()),
                "details_json": {"assets": [row[0] for row in ASSETS]},
            }
        ],
    )
    assert writer.asset_pk_by_id == {
        "QQQ": 1,
        "QLD": 2,
        "PSQ": 3,
        "SPY": 4,
        "GLD": 5,
    }

    psar_case = _case(
        "PSAR__QQQ_QLD_PSQ",
        "PSAR QQQ signal to QLD/PSQ",
        "PSAR",
        100_000.0,
        {
            "variant": "psar",
            "fixed_target": 0.6,
            "warmup_start": "2019-12-01",
            "sma_days": 105,
        },
    )
    multi_case = _case(
        "MULTI__SPY_GLD",
        "Multi asset SPY and GLD",
        "MULTI",
        200_000.0,
        {"variant": "multi", "symbols": ["SPY", "GLD"]},
    )
    benchmark_case = _case(
        "BH__SPY",
        "Buy and hold SPY",
        "BH",
        50_000.0,
        {"variant": "bh"},
    )
    writer.register_cases(
        [psar_case, multi_case, benchmark_case],
        case_assets=[
            {"case_id": "PSAR__QQQ_QLD_PSQ", "asset_id": "QQQ", "role": "signal"},
            {"case_id": "PSAR__QQQ_QLD_PSQ", "asset_id": "QLD", "role": "trade"},
            {"case_id": "PSAR__QQQ_QLD_PSQ", "asset_id": "PSQ", "role": "trade"},
            {"case_id": "MULTI__SPY_GLD", "asset_id": "SPY", "role": "trade"},
            {"case_id": "MULTI__SPY_GLD", "asset_id": "GLD", "role": "trade"},
            {"case_id": "BH__SPY", "asset_id": "SPY", "role": "trade"},
        ],
    )
    assert writer.case_pk_by_id == {
        "PSAR__QQQ_QLD_PSQ": 1,
        "MULTI__SPY_GLD": 2,
        "BH__SPY": 3,
    }
    writer.register_benchmark("MULTI__SPY_GLD", "BH__SPY", "Buy & Hold", False)

    psar_strategy = _Strategy("QLD")
    psar_result, _ = _run_case(
        writer,
        case_id="PSAR__QQQ_QLD_PSQ",
        initial_cash=100_000.0,
        initial_performance=100.0,
        label="PSAR QQQ signal to QLD/PSQ",
        kind="PSAR",
        parameters={
            "variant": "psar",
            "fixed_target": 0.6,
            "warmup_start": "2019-12-01",
            "sma_days": 105,
        },
        strategy=psar_strategy,
        steps=[
            {
                "timestamp": DATES[0],
                "prices": {"QQQ": 100.0, "QLD": 50.0, "PSQ": 20.0},
                "fills": [_fill(DATES[0], "QLD", "buy", 1200.0, 50.0, 10.0)],
                "decisions": [
                    {
                        "timestamp": pd.Timestamp(DATES[0]),
                        "prior_ref_close": None,
                        "close": 50.0,
                        "sampled_return": 0.0,
                        "previous_target": 0.0,
                        "new_target": 0.6,
                        "pretrade_weight": 0.0,
                        "trigger_type": "initial",
                        "signal_date": "2019-12-31",
                        "direction": 1,
                        "sma105": 101.5,
                        "sma105_note": "method reference",
                        "diagnostics": {
                            "sma105": 101.5,
                            "line_break_close": 99.5,
                            "keep": 3,
                        },
                        "targets": {"QLD": 0.6, "PSQ": 0.0},
                    }
                ],
            },
            {
                "timestamp": DATES[1],
                "prices": {"QQQ": 101.0, "QLD": 51.5, "PSQ": 19.8},
                "flow": 1000.0,
                "decisions": [
                    {
                        "timestamp": pd.Timestamp(DATES[1]),
                        "prior_ref_close": 50.0,
                        "close": 51.5,
                        "sampled_return": 0.03,
                        "previous_target": 0.6,
                        "new_target": 0.6,
                        "pretrade_weight": 0.6,
                        "trigger_type": "monthly",
                        "signal_date": "2020-01-02",
                        "direction": 1,
                        "sma105": None,
                        "targets": {"QLD": 0.6, "PSQ": 0.0},
                    }
                ],
            },
            {
                "timestamp": DATES[2],
                "prices": {"QQQ": 102.0, "QLD": 52.0, "PSQ": 19.6},
            },
        ],
    )

    multi_strategy = _Strategy(None)
    multi_result, _ = _run_case(
        writer,
        case_id="MULTI__SPY_GLD",
        initial_cash=200_000.0,
        initial_performance=100.0,
        label="Multi asset SPY and GLD",
        kind="MULTI",
        parameters={"variant": "multi", "symbols": ["SPY", "GLD"]},
        strategy=multi_strategy,
        steps=[
            {
                "timestamp": DATES[0],
                "prices": {"SPY": 300.0, "GLD": 150.0},
                "fills": [
                    _fill(DATES[0], "SPY", "buy", 100.0, 300.0, 5.0),
                    _fill(DATES[0], "GLD", "buy", 100.0, 150.0, 5.0),
                ],
                "decisions": [
                    {
                        "timestamp": pd.Timestamp(DATES[0]),
                        "previous_target": 0.0,
                        "new_target": 0.8,
                        "pretrade_weight": 0.0,
                        "trigger_type": "initial",
                        "targets": {"SPY": 0.5, "GLD": 0.3},
                    }
                ],
            },
            {
                "timestamp": DATES[1],
                "prices": {"SPY": 302.0, "GLD": 151.0},
                "fills": [_fill(DATES[1], "GLD", "sell", 100.0, 151.0, 5.0)],
                "flow": -500.0,
                "decisions": [
                    {
                        "timestamp": pd.Timestamp(DATES[1]),
                        "previous_target": 0.8,
                        "new_target": 0.5,
                        "pretrade_weight": 0.3,
                        "trigger_type": "monthly",
                        "targets": {"SPY": 0.5, "GLD": 0.0},
                    }
                ],
            },
            {
                "timestamp": DATES[2],
                "prices": {"SPY": 303.0, "GLD": 152.0},
            },
        ],
    )

    benchmark_strategy = _Strategy(None)
    benchmark_result, _ = _run_case(
        writer,
        case_id="BH__SPY",
        initial_cash=50_000.0,
        initial_performance=100.0,
        label="Buy and hold SPY",
        kind="BH",
        parameters={"variant": "bh"},
        strategy=benchmark_strategy,
        steps=[
            {
                "timestamp": DATES[0],
                "prices": {"SPY": 300.0},
                "fills": [_fill(DATES[0], "SPY", "buy", 100.0, 300.0, 5.0)],
                "decisions": [
                    {
                        "timestamp": pd.Timestamp(DATES[0]),
                        "previous_target": 0.0,
                        "new_target": 1.0,
                        "pretrade_weight": 0.0,
                        "trigger_type": "initial",
                        "targets": {"SPY": 1.0},
                    }
                ],
            },
            {"timestamp": DATES[1], "prices": {"SPY": 302.0}},
            {"timestamp": DATES[2], "prices": {"SPY": 303.0}},
        ],
    )

    final_path = writer.finish()
    assert final_path == db_path
    assert writer.finished is True
    assert writer.closed is True
    assert writer.finish() == db_path
    return db_path, writer, {
        "PSAR__QQQ_QLD_PSQ": psar_result,
        "MULTI__SPY_GLD": multi_result,
        "BH__SPY": benchmark_result,
    }


def _connect(db_path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(db_path)
    connection.execute("PRAGMA foreign_keys=ON")
    return connection


def _pk(connection: sqlite3.Connection, table: str) -> list[tuple[str, str]]:
    return [
        (row[1], row[2])
        for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
        if row[5]
    ]


def test_native_writer_end_to_end_v3(tmp_path: Path) -> None:
    db_path, writer, results = _build_run(tmp_path)
    with closing(_connect(db_path)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []

        views = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='view'"
        ).fetchall()
        assert views == []
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert ALLOWED_TABLES <= tables
        assert not (tables & FORBIDDEN_TABLES)

        assert _pk(connection, "cases") == [("case_pk", "INTEGER")]
        assert _pk(connection, "assets") == [("asset_pk", "INTEGER")]
        holding_columns = {
            row[1]
            for row in connection.execute(
                "PRAGMA table_info(asset_holdings)"
            ).fetchall()
        }
        assert holding_columns == {
            "case_pk",
            "timestamp",
            "asset_pk",
            "quantity",
            "market_value",
            "actual_weight",
            "valuation_price_override",
        }
        assert "target_weight" not in holding_columns
        assert "valuation_price" not in holding_columns

        for table, column in (
            ("cases", "case_pk"),
            ("assets", "asset_pk"),
            ("case_assets", "case_pk"),
            ("case_assets", "asset_pk"),
            ("input_prices", "asset_pk"),
            ("case_state", "case_pk"),
            ("asset_holdings", "case_pk"),
            ("asset_holdings", "asset_pk"),
            ("decisions", "case_pk"),
            ("decision_targets", "case_pk"),
            ("decision_targets", "asset_pk"),
            ("fills", "case_pk"),
            ("fills", "asset_pk"),
        ):
            assert connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE typeof({column})<>'integer'"
            ).fetchone()[0] == 0

        holding_fks = {
            row[2]
            for row in connection.execute(
                "PRAGMA foreign_key_list(asset_holdings)"
            ).fetchall()
        }
        assert holding_fks == {"assets", "case_state"}
        case_asset_fks = {
            row[2]
            for row in connection.execute(
                "PRAGMA foreign_key_list(case_assets)"
            ).fetchall()
        }
        assert case_asset_fks == {"assets", "cases"}

        index_names = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='index' "
                "AND name NOT LIKE 'sqlite_autoindex%'"
            ).fetchall()
        }
        assert index_names == {
            "case_state_prestart",
            "decisions_case_time",
            "fills_case_time",
        }
        assert "runs_strategy_date" not in index_names

        metadata_keys = {
            row[0] for row in connection.execute("SELECT key FROM run_metadata")
        }
        assert set(REQUIRED_METADATA_KEYS) <= metadata_keys
        metadata = {
            row[0]: json.loads(row[1])
            for row in connection.execute("SELECT key,value_json FROM run_metadata")
        }
        assert metadata["schema_version"] == 3
        assert metadata["contract_version"] == "2.1"
        assert metadata["run_key"] == "gold_trend_research/r01/20990101-9999"
        assert metadata["indicator_methods_fingerprint"] == {
            "QQQ": {
                "sma105": "a" * 64,
                "sma_days": 105,
                "line_break_3": "b" * 64,
            }
        }

        assert connection.execute(
            "SELECT COUNT(*) FROM input_prices"
        ).fetchone()[0] == len(_input_prices())
        qld_day2 = connection.execute(
            "SELECT p.close,p.adj_close,p.extras_json FROM input_prices p "
            "JOIN assets a ON a.asset_pk=p.asset_pk "
            "WHERE a.asset_id='QLD' AND p.timestamp=?",
            (DATES[1],),
        ).fetchone()
        assert qld_day2[0] == 51.0
        assert qld_day2[1] is None
        assert json.loads(qld_day2[2]) == {"vendor": "synthetic"}

        assert connection.execute(
            "SELECT COUNT(*) FROM source_files"
        ).fetchone()[0] == 1
        source_details = json.loads(
            connection.execute(
                "SELECT details_json FROM source_files WHERE source_id='frozen-0005'"
            ).fetchone()[0]
        )
        assert source_details["assets"] == ["QQQ", "QLD", "PSQ", "SPY", "GLD"]

        # Every case has exactly one prestart row with no holdings.
        prestart_counts = dict(
            connection.execute(
                "SELECT case_pk,COUNT(*) FROM case_state "
                "WHERE is_prestart=1 GROUP BY case_pk"
            ).fetchall()
        )
        assert prestart_counts == {1: 1, 2: 1, 3: 1}
        assert connection.execute(
            "SELECT COUNT(*) FROM asset_holdings h JOIN case_state s "
            "ON s.case_pk=h.case_pk AND s.timestamp=h.timestamp "
            "WHERE s.is_prestart=1"
        ).fetchone()[0] == 0

        for case_id, initial_cash in (
            ("PSAR__QQQ_QLD_PSQ", 100_000.0),
            ("MULTI__SPY_GLD", 200_000.0),
            ("BH__SPY", 50_000.0),
        ):
            case_pk = writer.case_pk(case_id)
            prestart = connection.execute(
                "SELECT timestamp,nav,cash,performance_index,external_flow,"
                "actual_exposure,target_exposure FROM case_state "
                "WHERE case_pk=? AND is_prestart=1",
                (case_pk,),
            ).fetchone()
            assert prestart == (PRESTART, initial_cash, initial_cash, 100.0, 0.0, 0.0, None)
            assert connection.execute(
                "SELECT COUNT(*) FROM case_state WHERE case_pk=?",
                (case_pk,),
            ).fetchone()[0] == len(DATES) + 1

        # Sparse holdings: no zero rows and no signal-only asset rows.
        assert connection.execute(
            "SELECT COUNT(*) FROM asset_holdings WHERE quantity=0"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM asset_holdings h JOIN assets a ON a.asset_pk=h.asset_pk "
            "WHERE a.symbol IN ('QQQ','PSQ')"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM asset_holdings h JOIN assets a ON a.asset_pk=h.asset_pk "
            "WHERE a.symbol='GLD' AND h.case_pk=2"
        ).fetchone()[0] == 1
        assert connection.execute(
            "SELECT timestamp FROM asset_holdings h JOIN assets a ON a.asset_pk=h.asset_pk "
            "WHERE a.symbol='GLD' AND h.case_pk=2"
        ).fetchone()[0] == DATES[0]

        qld_holdings = connection.execute(
            "SELECT s.timestamp,h.quantity,h.market_value,h.actual_weight,"
            "h.valuation_price_override FROM asset_holdings h "
            "JOIN assets a ON a.asset_pk=h.asset_pk "
            "JOIN case_state s ON s.case_pk=h.case_pk AND s.timestamp=h.timestamp "
            "WHERE h.case_pk=1 AND a.asset_id='QLD' ORDER BY s.timestamp"
        ).fetchall()
        assert [row[0] for row in qld_holdings] == list(DATES)
        assert [row[1] for row in qld_holdings] == [1200.0, 1200.0, 1200.0]
        assert qld_holdings[0][4] is None
        assert qld_holdings[1][4] == pytest.approx(51.5)
        assert qld_holdings[2][4] is None
        assert qld_holdings[1][2] == pytest.approx(1200.0 * 51.5)

        # NAV, exposure and weight accounting for every state.
        states = connection.execute(
            "SELECT s.case_pk,s.timestamp,s.nav,s.cash,s.actual_exposure,"
            "COALESCE(SUM(h.market_value),0),COALESCE(SUM(h.actual_weight),0) "
            "FROM case_state s LEFT JOIN asset_holdings h "
            "ON h.case_pk=s.case_pk AND h.timestamp=s.timestamp "
            "GROUP BY s.case_pk,s.timestamp ORDER BY s.case_pk,s.timestamp"
        ).fetchall()
        for case_pk, timestamp, nav, cash, exposure, market_value, weight_sum in states:
            assert math.isclose(float(nav), float(cash) + float(market_value),
                                rel_tol=1e-12, abs_tol=1e-6), (case_pk, timestamp)
            assert math.isclose(float(exposure), float(weight_sum),
                                rel_tol=1e-12, abs_tol=1e-12), (case_pk, timestamp)

        # Performance index and NAV are the Runtime-authoritative values.
        for case_id, result in results.items():
            case_pk = writer.case_pk(case_id)
            for timestamp, performance_index, nav in connection.execute(
                "SELECT timestamp,performance_index,nav FROM case_state "
                "WHERE case_pk=? AND is_prestart=0 ORDER BY timestamp",
                (case_pk,),
            ):
                assert float(performance_index) == pytest.approx(
                    float(result.performance.loc[pd.Timestamp(timestamp)])
                )
                assert float(nav) == pytest.approx(
                    float(result.equity.loc[pd.Timestamp(timestamp)])
                )
            final_cash = connection.execute(
                "SELECT cash FROM case_state WHERE case_pk=? "
                "AND timestamp=(SELECT MAX(timestamp) FROM case_state WHERE case_pk=?)",
                (case_pk, case_pk),
            ).fetchone()[0]
            assert float(final_cash) == pytest.approx(float(result.portfolio.cash))

        # Flow is stored exactly and performance remains authoritative.
        flow_rows = connection.execute(
            "SELECT timestamp,external_flow FROM case_state "
            "WHERE case_pk=1 AND external_flow<>0"
        ).fetchall()
        assert flow_rows == [(DATES[1], 1000.0)]
        flow_rows = connection.execute(
            "SELECT timestamp,external_flow FROM case_state "
            "WHERE case_pk=2 AND external_flow<>0"
        ).fetchall()
        assert flow_rows == [(DATES[1], -500.0)]

        # As-of target exposure: prestart NULL, then carried decision targets.
        psar_states = [
            row[0] for row in connection.execute(
                "SELECT target_exposure FROM case_state WHERE case_pk=1 "
                "ORDER BY timestamp"
            )
        ]
        assert psar_states[0] is None
        assert psar_states[1:] == pytest.approx([0.6, 0.6, 0.6])
        multi_states = [
            row[0] for row in connection.execute(
                "SELECT target_exposure FROM case_state WHERE case_pk=2 "
                "ORDER BY timestamp"
            )
        ]
        assert multi_states[0] is None
        assert multi_states[1:] == pytest.approx([0.8, 0.5, 0.5])
        benchmark_states = [
            row[0] for row in connection.execute(
                "SELECT target_exposure FROM case_state WHERE case_pk=3 "
                "ORDER BY timestamp"
            )
        ]
        assert benchmark_states[0] is None
        assert benchmark_states[1:] == pytest.approx([1.0, 1.0, 1.0])

        # Decisions: initial + no-fill monthly decision survives; details keep
        # Momentum diagnostics but not duplicated structured/target fields.
        psar_decisions = connection.execute(
            "SELECT decision_id,decision_type,target_exposure,details_json "
            "FROM decisions WHERE case_pk=1 ORDER BY decision_id"
        ).fetchall()
        assert len(psar_decisions) == 2
        assert [row[1] for row in psar_decisions] == ["initial", "monthly"]
        assert [row[2] for row in psar_decisions] == [
            pytest.approx(0.6), pytest.approx(0.6)
        ]
        for _, _, _, details_json in psar_decisions:
            details = json.loads(details_json)
            assert "sma105" not in details
            assert "close" not in details
            assert "new_target" not in details
            assert "targets" not in details
            assert "trigger_type" not in details
        first_details = json.loads(psar_decisions[0][3])
        second_details = json.loads(psar_decisions[1][3])
        assert first_details["signal_date"] == "2019-12-31"
        assert first_details["direction"] == 1
        assert first_details["sma105_note"] == "method reference"
        assert first_details["diagnostics"] == {
            "line_break_close": 99.5,
            "keep": 3,
        }
        assert second_details["signal_date"] == "2020-01-02"
        assert first_details["target_change"] == pytest.approx(0.6)
        assert second_details["target_change"] == pytest.approx(0.0)
        assert connection.execute(
            "SELECT COUNT(*) FROM fills WHERE case_pk=1 AND decision_id=2"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM fills WHERE case_pk=1"
        ).fetchone()[0] == 1

        # Explicit decision_targets zeros, including the PSQ release.
        psar_targets = connection.execute(
            "SELECT d.decision_id,a.asset_id,t.target_weight FROM decision_targets t "
            "JOIN decisions d ON d.case_pk=t.case_pk AND d.decision_id=t.decision_id "
            "JOIN assets a ON a.asset_pk=t.asset_pk "
            "WHERE t.case_pk=1 ORDER BY d.decision_id,a.asset_id"
        ).fetchall()
        assert psar_targets == [
            (1, "PSQ", 0.0),
            (1, "QLD", 0.6),
            (2, "PSQ", 0.0),
            (2, "QLD", 0.6),
        ]

        multi_targets = connection.execute(
            "SELECT d.decision_id,a.asset_id,t.target_weight FROM decision_targets t "
            "JOIN decisions d ON d.case_pk=t.case_pk AND d.decision_id=t.decision_id "
            "JOIN assets a ON a.asset_pk=t.asset_pk "
            "WHERE t.case_pk=2 ORDER BY d.decision_id,a.asset_id"
        ).fetchall()
        assert multi_targets == [
            (1, "GLD", 0.3),
            (1, "SPY", 0.5),
            (2, "GLD", 0.0),
            (2, "SPY", 0.5),
        ]
        multi_decisions = connection.execute(
            "SELECT target_exposure FROM decisions WHERE case_pk=2 ORDER BY decision_id"
        ).fetchall()
        assert [row[0] for row in multi_decisions] == pytest.approx([0.8, 0.5])


        # Fill sequence, costs and decision linkage.
        psar_fills = connection.execute(
            "SELECT fill_id,decision_id,side,quantity,reference_price,fill_price,"
            "notional,fee,slippage,cost FROM fills WHERE case_pk=1 ORDER BY fill_id"
        ).fetchall()
        assert len(psar_fills) == 1
        assert psar_fills[0][0] == 1
        assert psar_fills[0][1] == 1
        assert psar_fills[0][2] == "buy"
        assert psar_fills[0][3] == pytest.approx(1200.0)
        assert psar_fills[0][6] == pytest.approx(1200.0 * 50.0)
        assert psar_fills[0][7] == pytest.approx(10.0)
        assert psar_fills[0][8] == pytest.approx(0.0)
        assert psar_fills[0][9] == pytest.approx(10.0)

        multi_fills = connection.execute(
            "SELECT fill_id,decision_id,side FROM fills WHERE case_pk=2 "
            "ORDER BY fill_id"
        ).fetchall()
        assert multi_fills == [(1, 1, "buy"), (2, 1, "buy"), (3, 2, "sell")]

        benchmark = connection.execute(
            "SELECT c.case_id,b.case_id,cb.benchmark_type,cb.is_ex_post "
            "FROM case_benchmarks cb JOIN cases c ON c.case_pk=cb.case_pk "
            "JOIN cases b ON b.case_pk=cb.benchmark_case_pk"
        ).fetchone()
        assert benchmark == ("MULTI__SPY_GLD", "BH__SPY", "Buy & Hold", 0)

        # Core metrics in columns; only non-duplicated extras remain in JSON.
        for case_id, result in results.items():
            case_pk = writer.case_pk(case_id)
            row = connection.execute(
                "SELECT total_return,cagr,max_drawdown,sharpe,volatility,calmar,"
                "avg_exposure,turnover,cost_total,metrics_json,parameters_json "
                "FROM cases WHERE case_pk=?",
                (case_pk,),
            ).fetchone()
            assert float(row[0]) == pytest.approx(
                float(result.performance.iloc[-1]) / float(result.performance.iloc[0]) - 1.0
            )
            assert row[1] == pytest.approx(0.123)
            assert row[2] == pytest.approx(-0.02)
            assert row[3] == pytest.approx(0.5)
            assert row[4] == pytest.approx(0.1)
            assert row[5] == pytest.approx(0.2)
            assert row[6] == pytest.approx(0.4)
            assert row[7] == pytest.approx(0.3)
            assert row[8] == pytest.approx(sum(fill.fee for fill in result.fills))
            extra_metrics = json.loads(row[9])
            assert set(extra_metrics) == {
                "fee_total",
                "slippage_total",
                "sortino",
                "custom_metric",
            }
            assert "total_return" not in extra_metrics
            assert "cost_total" not in extra_metrics
            assert "case_id" not in extra_metrics
            assert "variant" not in extra_metrics
            assert "fixed_target" not in extra_metrics
            assert extra_metrics["custom_metric"] == 7.5
            parameters = json.loads(row[10])
            expected_variant = (
                "psar"
                if case_id == "PSAR__QQQ_QLD_PSQ"
                else "multi"
                if case_id == "MULTI__SPY_GLD"
                else "bh"
            )
            assert parameters["variant"] == expected_variant
            if case_id == "PSAR__QQQ_QLD_PSQ":
                assert parameters["fixed_target"] == pytest.approx(0.6)
                assert parameters["warmup_start"] == "2019-12-01"
                # Indicator method parameters are metadata, never SMA values.
                assert parameters["sma_days"] == 105
            elif case_id == "MULTI__SPY_GLD":
                assert parameters["symbols"] == ["SPY", "GLD"]


def test_writer_consumes_real_concept_run(tmp_path: Path) -> None:
    """Real concept_engine -> Runtime observer -> RunWriter integration."""
    dates = pd.DatetimeIndex(
        [
            "2020-01-02",
            "2020-01-03",
            "2020-02-03",
            "2020-02-04",
            "2020-03-02",
            "2020-03-03",
        ]
    )
    closes = pd.Series([100.0, 100.0, 70.0, 70.0, 70.0, 70.0], index=dates, name="QQQ")
    case_id = "QQQ__TREND2"
    db_path = tmp_path / "concept-run" / "research.sqlite"
    writer = RunWriter(db_path)
    writer.initialize(
        _metadata(),
        [
            {
                "asset_id": "QQQ",
                "asset_key": "US:QQQ",
                "symbol": "QQQ",
                "market": "US",
                "currency": "USD",
                "source": "synthetic",
                "source_symbol": "QQQ",
                "price_basis": "close",
                "calendar": "NYSE",
            }
        ],
        [
            {
                "asset_id": "QQQ",
                "timestamp": pd.Timestamp(timestamp).date().isoformat(),
                "close": float(close),
                "open": float(close),
                "high": float(close),
                "low": float(close),
                "volume": 1000.0,
                "adj_close": None,
                "dividends": None,
                "stock_splits": None,
                "capital_gains": None,
                "extras_json": {"vendor": "concept-engine"},
            }
            for timestamp, close in closes.items()
        ],
    )
    case = _case(
        case_id,
        "QQQ Trend2",
        "TREND2",
        concept_engine.INITIAL_CASH,
        {"variant": "trend2", "k_up": 2.0, "k_down": 2.0},
        start_date=dates[0].date().isoformat(),
        end_date=dates[-1].date().isoformat(),
    )
    writer.register_case(
        case,
        [{"case_id": case_id, "asset_id": "QQQ", "role": "trade"}],
    )

    def observer_factory(
        observed_case_id: str,
        runtime_symbol: str,
        kind: str,
        strategy: object,
    ):
        assert observed_case_id == case_id
        assert runtime_symbol == "QQQ"
        assert kind == "TREND2"
        return writer.observer(observed_case_id, strategy)

    case_run = concept_run._exercise_case(
        case_index=1,
        case_id=case_id,
        symbol="QQQ",
        kind="TREND2",
        label="QQQ Trend2",
        close=closes,
        calendar=dates,
        fixed_target=None,
        base_case_id=None,
        is_calibrated_match=False,
        calibration=None,
        observer_factory=observer_factory,
    )
    assert case_run.case_id == case_id
    assert len(case_run.positions) == len(dates)
    assert len(case_run.decisions) == 3
    assert list(case_run.decisions["trigger_type"]) == [
        "initial",
        "monthly",
        "monthly",
    ]
    assert list(case_run.decisions["new_target"].astype(float)) == pytest.approx(
        [0.6, 0.0, 0.0]
    )
    assert len(case_run.fills) == 2

    writer.finish_case(case_run.case_id, case_run.result, case_run.summary)
    final_path = writer.finish()
    assert final_path == db_path
    case_pk = writer.case_pk(case_id)

    with closing(_connect(db_path)) as connection:
        assert connection.execute(
            "PRAGMA foreign_key_check"
        ).fetchall() == []
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"

        prestart = connection.execute(
            "SELECT timestamp,nav,cash,performance_index,external_flow,"
            "actual_exposure,target_exposure FROM case_state "
            "WHERE case_pk=? AND is_prestart=1",
            (case_pk,),
        ).fetchone()
        assert prestart is not None
        assert prestart[1] == pytest.approx(concept_engine.INITIAL_CASH)
        assert prestart[2] == pytest.approx(concept_engine.INITIAL_CASH)
        assert prestart[3] == pytest.approx(100.0)
        assert prestart[4] == 0.0
        assert prestart[5] == 0.0
        assert prestart[6] is None
        assert connection.execute(
            "SELECT COUNT(*) FROM asset_holdings h JOIN case_state s "
            "ON s.case_pk=h.case_pk AND s.timestamp=h.timestamp "
            "WHERE s.is_prestart=1"
        ).fetchone()[0] == 0

        states = {
            row[0]: {
                "nav": float(row[1]),
                "cash": float(row[2]),
                "actual_exposure": float(row[3]),
                "target_exposure": None if row[4] is None else float(row[4]),
                "performance_index": float(row[5]),
            }
            for row in connection.execute(
                "SELECT timestamp,nav,cash,actual_exposure,target_exposure,"
                "performance_index FROM case_state WHERE case_pk=?",
                (case_pk,),
            )
        }
        assert len(states) == len(dates) + 1
        assert connection.execute(
            "SELECT COUNT(*) FROM asset_holdings WHERE case_pk=? AND quantity=0",
            (case_pk,),
        ).fetchone()[0] == 0

        for position in case_run.positions.itertuples(index=False):
            timestamp = pd.Timestamp(position.timestamp).date().isoformat()
            state = states[timestamp]
            assert state["nav"] == pytest.approx(float(position.equity))
            assert state["cash"] == pytest.approx(float(position.cash))
            assert state["actual_exposure"] == pytest.approx(
                float(position.actual_weight)
            )
            assert state["target_exposure"] == pytest.approx(
                float(position.target_weight)
            )
            assert state["performance_index"] == pytest.approx(
                float(case_run.result.performance.loc[pd.Timestamp(position.timestamp)])
            )
            holdings = connection.execute(
                "SELECT a.asset_id,h.quantity,h.market_value,h.actual_weight,"
                "h.valuation_price_override FROM asset_holdings h "
                "JOIN assets a ON a.asset_pk=h.asset_pk "
                "WHERE h.case_pk=? AND h.timestamp=?",
                (case_pk, timestamp),
            ).fetchall()
            if float(position.quantity) == 0.0:
                assert holdings == []
            else:
                assert len(holdings) == 1
                asset_id, quantity, market_value, actual_weight, override = holdings[0]
                assert asset_id == "QQQ"
                assert float(quantity) == pytest.approx(float(position.quantity))
                assert float(market_value) == pytest.approx(
                    float(position.quantity) * float(position.price)
                )
                assert float(actual_weight) == pytest.approx(
                    float(position.actual_weight)
                )
                assert override is None

        db_decisions = connection.execute(
            "SELECT decision_id,timestamp,decision_type,target_exposure,details_json "
            "FROM decisions WHERE case_pk=? ORDER BY decision_id",
            (case_pk,),
        ).fetchall()
        assert len(db_decisions) == len(case_run.decisions) == 3
        for decision_row, decision in zip(
            db_decisions, case_run.decisions.itertuples(index=False)
        ):
            decision_id, timestamp, decision_type, target_exposure, details_json = (
                decision_row
            )
            expected_timestamp = pd.Timestamp(decision.timestamp).date().isoformat()
            assert timestamp == expected_timestamp
            assert decision_type == decision.trigger_type
            assert float(target_exposure) == pytest.approx(
                float(decision.new_target)
            )
            targets = connection.execute(
                "SELECT a.asset_id,t.target_weight FROM decision_targets t "
                "JOIN assets a ON a.asset_pk=t.asset_pk "
                "WHERE t.case_pk=? AND t.decision_id=?",
                (case_pk, decision_id),
            ).fetchall()
            assert len(targets) == 1
            assert targets[0][0] == "QQQ"
            assert float(targets[0][1]) == pytest.approx(
                float(decision.new_target)
            )
            details = json.loads(details_json)
            assert "close" not in details
            assert "new_target" not in details
            assert "targets" not in details
            assert "trigger_type" not in details
            assert details["previous_target"] == pytest.approx(
                float(decision.previous_target)
            )
            assert details["pretrade_weight"] == pytest.approx(
                float(decision.pretrade_weight)
            )
            assert details["sampled_return"] == pytest.approx(
                float(decision.sampled_return)
            )
            assert details["target_change"] == pytest.approx(
                float(decision.new_target) - float(decision.previous_target)
            )
            prior = decision.prior_ref_close
            if pd.isna(prior):
                assert details["prior_ref_close"] is None
            else:
                assert details["prior_ref_close"] == pytest.approx(float(prior))

        db_fills = connection.execute(
            "SELECT fill_id,decision_id,timestamp,side,quantity,reference_price,"
            "fill_price,notional,fee,slippage,cost FROM fills "
            "WHERE case_pk=? ORDER BY fill_id",
            (case_pk,),
        ).fetchall()
        assert len(db_fills) == len(case_run.fills) == 2
        for fill_row, fill in zip(db_fills, case_run.fills.itertuples(index=False)):
            (
                fill_id,
                decision_id,
                timestamp,
                side,
                quantity,
                reference_price,
                fill_price,
                notional,
                fee,
                slippage,
                cost,
            ) = fill_row
            expected_timestamp = pd.Timestamp(fill.timestamp).date().isoformat()
            assert timestamp == expected_timestamp
            assert side == fill.side
            assert float(quantity) == pytest.approx(float(fill.quantity))
            assert float(reference_price) == pytest.approx(float(fill.reference_price))
            assert float(fill_price) == pytest.approx(float(fill.fill_price))
            assert float(notional) == pytest.approx(float(fill.notional))
            assert float(fee) == pytest.approx(float(fill.fee))
            assert float(slippage) == pytest.approx(float(fill.slippage))
            assert float(cost) == pytest.approx(float(fill.cost))
            expected_decision_id = next(
                row[0]
                for row in db_decisions
                if row[1] == expected_timestamp
            )
            assert decision_id == expected_decision_id
        assert connection.execute(
            "SELECT COUNT(*) FROM fills WHERE case_pk=? AND timestamp=?",
            (case_pk, dates[-2].date().isoformat()),
        ).fetchone()[0] == 0

        summary = case_run.summary
        cases_row = connection.execute(
            "SELECT total_return,max_drawdown,avg_exposure,turnover,cost_total,"
            "metrics_json FROM cases WHERE case_pk=?",
            (case_pk,),
        ).fetchone()
        for key, index in (
            ("total_return", 0),
            ("max_drawdown", 1),
            ("avg_actual_exposure", 2),
            ("annualized_turnover", 3),
            ("cost_total", 4),
        ):
            raw_expected = summary[key]
            expected = (
                None
                if raw_expected is None or not math.isfinite(float(raw_expected))
                else float(raw_expected)
            )
            if expected is None:
                assert cases_row[index] is None
            else:
                assert float(cases_row[index]) == pytest.approx(expected)
        metrics = json.loads(cases_row[5])
        assert "total_return" not in metrics
        assert "cost_total" not in metrics
        assert "avg_actual_exposure" not in metrics
        assert "annualized_turnover" not in metrics
        assert "fee_total" in metrics
        assert "slippage_total" in metrics


def test_writer_rejects_duplicate_asset_and_missing_parameters(tmp_path: Path) -> None:
    duplicate_path = tmp_path / "duplicate-asset" / "research.sqlite"
    writer = RunWriter(duplicate_path)
    with pytest.raises(RunWriterValidationError):
        writer.initialize(
            _metadata(),
            [*_assets(), _assets()[0]],
            _input_prices(),
        )
    assert not duplicate_path.exists()
    assert writer.closed is True

    parameters_path = tmp_path / "missing-parameters" / "research.sqlite"
    writer = RunWriter(parameters_path)
    writer.initialize(_metadata(), _assets(), _input_prices())
    case = _case(
        "NO__PARAMETERS",
        "No parameters",
        "TEST",
        10_000.0,
        {},
    )
    case.pop("parameters_json")
    with pytest.raises(RunWriterValidationError):
        writer.register_case(case)
    assert not parameters_path.exists()
    assert writer.closed is True


def test_writer_conflict_abort_and_invalid_role(tmp_path: Path) -> None:
    existing = tmp_path / "conflict" / "research.sqlite"
    existing.parent.mkdir(parents=True)
    existing.write_text("occupied", encoding="utf-8")
    with pytest.raises(RunWriterConflictError):
        RunWriter(existing)

    aborted_path = tmp_path / "aborted" / "research.sqlite"
    writer = RunWriter(aborted_path)
    writer.close()
    assert not aborted_path.exists()
    assert writer.closed is True
    assert writer.finished is False
    assert not list(aborted_path.parent.glob(".research.sqlite.tmp-*"))

    missing_metadata_path = tmp_path / "missing-metadata" / "research.sqlite"
    writer = RunWriter(missing_metadata_path)
    with pytest.raises(RunWriterValidationError):
        writer.initialize({}, [], [])
    assert not missing_metadata_path.exists()
    assert writer.closed is True

    invalid_role_path = tmp_path / "invalid-role" / "research.sqlite"
    writer = RunWriter(invalid_role_path)
    writer.initialize(_metadata(), _assets(), _input_prices())
    case = _case(
        "BAD__ROLE",
        "Bad role",
        "TEST",
        10_000.0,
        {"variant": "bad"},
    )
    with pytest.raises(RunWriterValidationError):
        writer.register_case(
            case,
            [{"case_id": "BAD__ROLE", "asset_id": "QLD", "role": "signal-only"}],
        )
    assert not invalid_role_path.exists()
    assert writer.closed is True
