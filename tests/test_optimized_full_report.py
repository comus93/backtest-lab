from __future__ import annotations

import csv
import json
import re
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from backtest_lab.reporting.carryover_prepare import prepare_report_inputs
from backtest_lab.reporting.optimized_full_report import (
    ASSETS,
    PAGE_NAMES,
    AlternativeChart,
    CaseSpec,
    HoldingFill,
    HoldingInterval,
    IndicatorLine,
    _build_page,
    _case_specs,
    _connect,
    _derive_relative_paths,
    _event_row,
    _fill_glyph,
    _fill_records,
    _filter_event_rows,
    _holding_intervals,
    _load_page_data,
    _price_move,
    _read_events,
    _read_regimes,
    _read_relative_paths,
    _sparse_exposure_frame,
    _state_exposure_frame,
    render_pages,
)

DATES = pd.bdate_range("2024-01-02", periods=14)
PRESTART = DATES[0] - pd.offsets.BDay(1)
EXCLUDED = ("SPY__CONTRA2", "SPY__FIXMATCH_CONTRA2")

CASE_SUFFIXES = (
    "BH", "TREND2", "CONTRA2", "FIX60", "FIXMATCH_TREND2", "FIXMATCH_CONTRA2",
)
LEVELS = {
    "BH": 100.0, "TREND2": 101.0, "CONTRA2": 99.0, "FIX60": 100.5,
    "FIXMATCH_TREND2": 100.8, "FIXMATCH_CONTRA2": 99.2,
}
BENCHMARKS = {
    "FIXMATCH_TREND2": "TREND2",
    "FIXMATCH_CONTRA2": "CONTRA2",
}


def _case_id(asset: str, suffix: str) -> str:
    return f"{asset}__{suffix}"


def _write_csv(path: Path, header: list[str], rows: list[dict]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=header)
        writer.writeheader()
        writer.writerows(rows)


RUN_SCHEMA = """
PRAGMA foreign_keys=ON;
PRAGMA user_version=3;
CREATE TABLE run_metadata(
 key TEXT PRIMARY KEY, value_json TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE cases(
 case_pk INTEGER PRIMARY KEY, case_id TEXT NOT NULL UNIQUE, label TEXT NOT NULL, kind TEXT NOT NULL,
 strategy_id TEXT NOT NULL, revision TEXT NOT NULL, parameters_json TEXT NOT NULL,
 start_date TEXT NOT NULL, end_date TEXT NOT NULL CHECK(end_date>=start_date),
 currency TEXT NOT NULL, initial_cash REAL NOT NULL CHECK(initial_cash>0),
 initial_performance REAL NOT NULL CHECK(initial_performance>0),
 metric_basis TEXT NOT NULL, total_return REAL, cagr REAL, max_drawdown REAL,
 sharpe REAL, volatility REAL, calmar REAL, avg_exposure REAL, turnover REAL,
 cost_total REAL, metrics_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE assets(
 asset_pk INTEGER PRIMARY KEY, asset_id TEXT NOT NULL UNIQUE, asset_key TEXT NOT NULL, symbol TEXT NOT NULL,
 market TEXT NOT NULL, currency TEXT NOT NULL, source TEXT NOT NULL,
 source_symbol TEXT NOT NULL, price_basis TEXT NOT NULL, calendar TEXT,
 UNIQUE(asset_key,source,source_symbol,price_basis)
);
CREATE TABLE case_assets(
 case_pk INTEGER NOT NULL, asset_pk INTEGER NOT NULL, role TEXT NOT NULL
 CHECK(role IN ('signal','trade','reference')),
 PRIMARY KEY(case_pk,asset_pk,role),
 FOREIGN KEY(case_pk) REFERENCES cases(case_pk),
 FOREIGN KEY(asset_pk) REFERENCES assets(asset_pk)
) WITHOUT ROWID;
CREATE TABLE input_prices(
 asset_pk INTEGER NOT NULL, timestamp TEXT NOT NULL, close REAL NOT NULL,
 open REAL, high REAL, low REAL, volume REAL, adj_close REAL,
 dividends REAL, stock_splits REAL, capital_gains REAL, extras_json TEXT,
 PRIMARY KEY(asset_pk,timestamp), FOREIGN KEY(asset_pk) REFERENCES assets(asset_pk)
) WITHOUT ROWID;
CREATE TABLE case_state(
 case_pk INTEGER NOT NULL, timestamp TEXT NOT NULL, is_prestart INTEGER NOT NULL
 CHECK(is_prestart IN (0,1)), nav REAL NOT NULL, cash REAL NOT NULL,
 performance_index REAL NOT NULL, external_flow REAL NOT NULL DEFAULT 0,
 actual_exposure REAL NOT NULL, target_exposure REAL,
 PRIMARY KEY(case_pk,timestamp), FOREIGN KEY(case_pk) REFERENCES cases(case_pk)
) WITHOUT ROWID;
CREATE UNIQUE INDEX case_state_prestart ON case_state(case_pk) WHERE is_prestart=1;
CREATE TABLE asset_holdings(
 case_pk INTEGER NOT NULL, timestamp TEXT NOT NULL, asset_pk INTEGER NOT NULL,
 quantity REAL NOT NULL CHECK(quantity<>0), market_value REAL NOT NULL,
 actual_weight REAL NOT NULL, valuation_price_override REAL,
 PRIMARY KEY(case_pk,timestamp,asset_pk),
 FOREIGN KEY(case_pk,timestamp) REFERENCES case_state(case_pk,timestamp),
 FOREIGN KEY(asset_pk) REFERENCES assets(asset_pk)
) WITHOUT ROWID;
CREATE TABLE decisions(
 case_pk INTEGER NOT NULL, decision_id INTEGER NOT NULL, timestamp TEXT NOT NULL,
 decision_type TEXT NOT NULL, reason TEXT, target_exposure REAL,
 details_json TEXT NOT NULL DEFAULT '{}',
 PRIMARY KEY(case_pk,decision_id), FOREIGN KEY(case_pk) REFERENCES cases(case_pk)
) WITHOUT ROWID;
CREATE INDEX decisions_case_time ON decisions(case_pk,timestamp,decision_id);
CREATE TABLE decision_targets(
 case_pk INTEGER NOT NULL, decision_id INTEGER NOT NULL, asset_pk INTEGER NOT NULL,
 target_weight REAL NOT NULL,
 PRIMARY KEY(case_pk,decision_id,asset_pk),
 FOREIGN KEY(case_pk,decision_id) REFERENCES decisions(case_pk,decision_id),
 FOREIGN KEY(asset_pk) REFERENCES assets(asset_pk)
) WITHOUT ROWID;
CREATE TABLE fills(
 case_pk INTEGER NOT NULL, fill_id INTEGER NOT NULL, decision_id INTEGER,
 timestamp TEXT NOT NULL, asset_pk INTEGER NOT NULL,
 side TEXT NOT NULL CHECK(side IN ('buy','sell')),
 quantity REAL NOT NULL CHECK(quantity>0), reference_price REAL NOT NULL,
 fill_price REAL NOT NULL, notional REAL NOT NULL, fee REAL NOT NULL,
 slippage REAL NOT NULL, cost REAL NOT NULL,
 PRIMARY KEY(case_pk,fill_id),
 FOREIGN KEY(case_pk) REFERENCES cases(case_pk),
 FOREIGN KEY(case_pk,decision_id) REFERENCES decisions(case_pk,decision_id),
 FOREIGN KEY(asset_pk) REFERENCES assets(asset_pk)
) WITHOUT ROWID;
CREATE INDEX fills_case_time ON fills(case_pk,timestamp,fill_id);
CREATE TABLE case_benchmarks(
 case_pk INTEGER NOT NULL, benchmark_case_pk INTEGER NOT NULL, benchmark_type TEXT NOT NULL,
 is_ex_post INTEGER NOT NULL DEFAULT 0 CHECK(is_ex_post IN (0,1)),
 CHECK(case_pk<>benchmark_case_pk),
 PRIMARY KEY(case_pk,benchmark_case_pk,benchmark_type),
 FOREIGN KEY(case_pk) REFERENCES cases(case_pk),
 FOREIGN KEY(benchmark_case_pk) REFERENCES cases(case_pk)
) WITHOUT ROWID;
CREATE TABLE source_files(
 source_id TEXT PRIMARY KEY, locator TEXT NOT NULL, role TEXT NOT NULL,
 sha256 TEXT, bytes INTEGER CHECK(bytes>=0), rows INTEGER CHECK(rows>=0),
 details_json TEXT NOT NULL DEFAULT '{}'
) WITHOUT ROWID;
CREATE TABLE verification(
 check_id TEXT PRIMARY KEY, status TEXT NOT NULL CHECK(status IN ('pass','fail','not_applicable')),
 expected_json TEXT, actual_json TEXT, evidence TEXT
) WITHOUT ROWID;
"""


def _make_run_db(path: Path, *, ohlc: bool = True) -> None:
    connection = sqlite3.connect(path)
    connection.executescript(RUN_SCHEMA)
    connection.execute(
        "INSERT INTO run_metadata VALUES ('run_key', '\"gold_trend_research/r01/20261130-0008\"')"
    )
    asset_pk = {asset: position for position, asset in enumerate(ASSETS, start=1)}
    for asset, pk in asset_pk.items():
        connection.execute(
            "INSERT INTO assets "
            "(asset_pk,asset_id,asset_key,symbol,market,currency,source,source_symbol,"
            "price_basis,calendar) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (pk, asset, f"US:{asset}", asset, "US", "USD", "snapshot", asset,
             "close", "XNYS"),
        )
    price_start = {"SPY": 100.0, "QQQ": 300.0, "GLD": 180.0}
    for asset in ASSETS:
        for offset, stamp in enumerate(DATES):
            close = price_start[asset] + offset * 0.5
            if ohlc:
                connection.execute(
                    "INSERT INTO input_prices "
                    "(asset_pk,timestamp,close,open,high,low) VALUES (?,?,?,?,?,?)",
                    (
                        asset_pk[asset], stamp.date().isoformat(), close,
                        close - 0.25, close + 0.5, close - 0.5,
                    ),
                )
            else:
                connection.execute(
                    "INSERT INTO input_prices (asset_pk,timestamp,close) VALUES (?,?,?)",
                    (asset_pk[asset], stamp.date().isoformat(), close),
                )
    case_pk: dict[str, int] = {}
    next_pk = 1
    for asset in ASSETS:
        for suffix in CASE_SUFFIXES:
            case_id = _case_id(asset, suffix)
            case_pk[case_id] = next_pk
            next_pk += 1
    for asset in ASSETS:
        for suffix in CASE_SUFFIXES:
            case_id = _case_id(asset, suffix)
            level = LEVELS[suffix]
            connection.execute(
                "INSERT INTO cases "
                "(case_pk,case_id,label,kind,strategy_id,revision,parameters_json,"
                "start_date,end_date,currency,initial_cash,initial_performance,metric_basis) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    case_pk[case_id], case_id, suffix,
                    suffix.split("_")[0] if suffix != "BH" else "BH",
                    "gold_trend_research", "r01", "{}",
                    DATES[0].date().isoformat(), DATES[-1].date().isoformat(),
                    "USD", 1000.0, 100.0, "ffn_daily_total_return",
                ),
            )
            connection.execute(
                "INSERT INTO case_assets (case_pk,asset_pk,role) VALUES (?,?,?)",
                (case_pk[case_id], asset_pk[asset], "trade"),
            )
            if suffix != "BH":
                connection.execute(
                    "INSERT INTO case_benchmarks "
                    "(case_pk,benchmark_case_pk,benchmark_type,is_ex_post) VALUES (?,?,?,0)",
                    (case_pk[case_id], case_pk[_case_id(asset, "BH")], "buy_and_hold"),
                )
            target_suffix = BENCHMARKS.get(suffix)
            if target_suffix:
                connection.execute(
                    "INSERT INTO case_benchmarks "
                    "(case_pk,benchmark_case_pk,benchmark_type,is_ex_post) VALUES (?,?,?,1)",
                    (
                        case_pk[case_id],
                        case_pk[_case_id(asset, target_suffix)],
                        "matched_exposure",
                    ),
                )
            connection.execute(
                "INSERT INTO case_state "
                "(case_pk,timestamp,is_prestart,nav,cash,performance_index,external_flow,"
                "actual_exposure,target_exposure) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    case_pk[case_id], PRESTART.date().isoformat(), 1, 1000.0, 1000.0,
                    100.0, 0.0, 0.0, None,
                ),
            )
            for offset, stamp in enumerate(DATES):
                value = level + offset * 0.4
                exposure = 0.6 + offset * 0.001
                nav = 1000.0 * value / 100.0
                day = stamp.date().isoformat()
                connection.execute(
                    "INSERT INTO case_state "
                    "(case_pk,timestamp,is_prestart,nav,cash,performance_index,external_flow,"
                    "actual_exposure,target_exposure) VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        case_pk[case_id], day, 0, nav, nav * (1.0 - exposure), value,
                        0.0, exposure, 1.0 if suffix == "BH" else 0.6,
                    ),
                )
                connection.execute(
                    "INSERT INTO asset_holdings "
                    "(case_pk,timestamp,asset_pk,quantity,market_value,actual_weight) "
                    "VALUES (?,?,?,?,?,?)",
                    (
                        case_pk[case_id], day, asset_pk[asset], 10.0, 1000.0, exposure,
                    ),
                )
            connection.execute(
                "INSERT INTO fills "
                "(case_pk,fill_id,decision_id,timestamp,asset_pk,side,quantity,"
                "reference_price,fill_price,notional,fee,slippage,cost) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    case_pk[case_id], 1, None, DATES[2].date().isoformat(),
                    asset_pk[asset], "buy", 10.0, 100.0, 100.0, 1000.0, 1.0, 0.0, 1.0,
                ),
            )
            if suffix == "TREND2":
                connection.execute(
                    "INSERT INTO fills "
                    "(case_pk,fill_id,decision_id,timestamp,asset_pk,side,quantity,"
                    "reference_price,fill_price,notional,fee,slippage,cost) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        case_pk[case_id], 2, None, DATES[6].date().isoformat(),
                        asset_pk[asset], "sell", 5.0, 105.0, 105.0, 525.0, 1.0, 0.0, 1.0,
                    ),
                )
                # A signal/other-asset fill must not be drawn on this price panel.
                connection.execute(
                    "INSERT INTO fills "
                    "(case_pk,fill_id,decision_id,timestamp,asset_pk,side,quantity,"
                    "reference_price,fill_price,notional,fee,slippage,cost) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        case_pk[case_id], 3, None, DATES[3].date().isoformat(),
                        asset_pk["GLD"], "buy", 2.0, 180.0, 180.0, 360.0, 1.0, 0.0, 1.0,
                    ),
                )
    connection.commit()
    connection.close()


def _make_legacy_db(path: Path) -> None:
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE case_catalog (
            case_id TEXT PRIMARY KEY, strategy_id TEXT, revision TEXT, label TEXT,
            parameters_json TEXT, start_date TEXT, end_date TEXT, currency TEXT,
            asset_id TEXT, benchmark_case_id TEXT, case_kind TEXT, case_index INTEGER);
        CREATE TABLE input_prices (
            asset_id TEXT, timestamp TEXT, close REAL, PRIMARY KEY (asset_id, timestamp));
        CREATE TABLE equity_curves (
            case_id TEXT, timestamp TEXT, equity REAL, performance_index REAL,
            external_flow REAL, PRIMARY KEY (case_id, timestamp));
        CREATE TABLE position_weights (
            case_id TEXT, timestamp TEXT, equity REAL, cash REAL, target_weight REAL,
            actual_weight REAL, PRIMARY KEY (case_id, timestamp));
        CREATE TABLE holdings (
            case_id TEXT, timestamp TEXT, asset_id TEXT, quantity REAL,
            market_value REAL, actual_weight REAL, target_weight REAL, price REAL,
            PRIMARY KEY (case_id, timestamp, asset_id));
        CREATE TABLE fills (
            case_id TEXT, fill_id TEXT, timestamp TEXT, asset_id TEXT, side TEXT,
            quantity REAL, reference_price REAL, fill_price REAL, notional REAL,
            fee REAL, slippage REAL, cost REAL, PRIMARY KEY (case_id, fill_id));
        """
    )
    index = 0
    for asset in ASSETS:
        price_start = {"SPY": 100.0, "QQQ": 300.0, "GLD": 180.0}[asset]
        for offset, stamp in enumerate(DATES):
            connection.execute(
                "INSERT INTO input_prices VALUES (?,?,?)",
                (asset, stamp.date().isoformat(), price_start + offset * 0.5),
            )
        for suffix in CASE_SUFFIXES:
            case_id = _case_id(asset, suffix)
            level = LEVELS[suffix]
            benchmark = (
                _case_id(asset, BENCHMARKS[suffix])
                if suffix in BENCHMARKS
                else None
            )
            connection.execute(
                "INSERT INTO case_catalog VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (case_id, "gold_trend_research", "r01", suffix, None,
                 DATES[0].date().isoformat(), DATES[-1].date().isoformat(), "USD",
                 asset, benchmark, suffix.split("_")[0] if suffix != "BH" else "BH",
                 index),
            )
            index += 1
            for offset, stamp in enumerate(DATES):
                value = level + offset * 0.4
                day = stamp.date().isoformat()
                connection.execute(
                    "INSERT INTO equity_curves "
                    "(case_id, timestamp, equity, performance_index) VALUES (?,?,?,?)",
                    (case_id, day, 1000.0 * value / 100.0, value),
                )
                connection.execute(
                    "INSERT INTO position_weights VALUES (?,?,?,?,?,?)",
                    (case_id, day, 1000.0, 1000.0 - value,
                     1.0 if suffix == "BH" else 0.6, 0.6 + offset * 0.001),
                )
                connection.execute(
                    "INSERT INTO holdings VALUES (?,?,?,?,?,?,?,?)",
                    (case_id, day, asset, 10.0, 1000.0,
                     0.6 + offset * 0.001, 1.0 if suffix == "BH" else 0.6, 100.0),
                )
            connection.execute(
                "INSERT INTO fills VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (case_id, "f1", DATES[1].date().isoformat(), asset, "buy",
                 10.0, 100.0, 100.0, 1000.0, 1.0, 0.0, 1.0),
            )
            if suffix == "TREND2":
                connection.execute(
                    "INSERT INTO fills VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (case_id, "f2", DATES[6].date().isoformat(), asset, "sell",
                     5.0, 105.0, 105.0, 525.0, 1.0, 0.0, 1.0),
                )
    connection.commit()
    connection.close()


RELATIVE_HEADER = [
    "case_id", "benchmark_case_id", "timestamp", "strategy_drawdown",
    "benchmark_drawdown", "relative_performance", "relative_drawdown",
]
UNDERPERFORMANCE_HEADER = [
    "case_id", "benchmark_case_id", "method", "rank", "window_sessions", "period_id",
    "start_date", "trough_date", "end_date", "recovery_date", "is_open",
    "relative_return", "strategy_return", "benchmark_return", "asset_return",
    "excess_return", "max_drawdown", "benchmark_max_drawdown",
    "relative_max_drawdown", "mdd_improvement", "start_exposure", "avg_exposure",
    "end_exposure", "n_observations", "fill_count", "turnover", "cost_total",
    "cost_ratio", "is_ex_post_match",
    "min_exposure", "max_exposure", "buy_count", "sell_count",
    "episode_duration", "peak_to_trough_duration", "related_period_ids",
    "matched_comparator_case_id", "matched_return", "matched_excess",
]
REGIME_HEADER = [
    "case_id", "regime_id", "rule_id", "n_observations", "start_date", "end_date",
    "asset_return", "strategy_return", "benchmark_return", "relative_return",
    "avg_exposure", "requested_start", "requested_end", "is_partial",
    "anchor_date", "coverage_status", "excess_return", "max_drawdown",
    "benchmark_max_drawdown", "relative_max_drawdown", "start_exposure",
    "end_exposure", "fill_count", "turnover", "cost_total", "cost_ratio",
    "min_exposure", "max_exposure", "buy_count", "sell_count",
]


def _reference_paths(level: float, benchmark_level: float = 100.0):
    """Independent reference for the archived relative-path definition."""
    strategy = [level + offset * 0.4 for offset in range(len(DATES))]
    benchmark = [benchmark_level + offset * 0.4 for offset in range(len(DATES))]
    strategy_index = [value / strategy[0] * 100.0 for value in strategy]
    benchmark_index = [value / benchmark[0] * 100.0 for value in benchmark]
    relative = [left / right for left, right in zip(strategy_index, benchmark_index)]

    def drawdown(values):
        result = []
        running = float("-inf")
        for value in values:
            running = max(running, value)
            result.append(value / running - 1.0 if running > 0.0 else float("nan"))
        return result

    return (
        strategy_index,
        benchmark_index,
        relative,
        drawdown(strategy_index),
        drawdown(benchmark_index),
        drawdown(relative),
    )


def _write_research(directory: Path, *, relative_csv: bool) -> None:
    relative_rows = []
    under_rows = []
    regime_rows = []
    for asset in ASSETS:
        for suffix in CASE_SUFFIXES:
            case_id = _case_id(asset, suffix)
            _, _, relative, strategy_dd, benchmark_dd, relative_dd = _reference_paths(
                LEVELS[suffix]
            )
            for offset, stamp in enumerate(DATES):
                relative_rows.append({
                    "case_id": case_id,
                    "benchmark_case_id": _case_id(asset, "BH"),
                    "timestamp": stamp.date().isoformat(),
                    "relative_performance": relative[offset],
                    "relative_drawdown": relative_dd[offset],
                    "strategy_drawdown": strategy_dd[offset],
                    "benchmark_drawdown": benchmark_dd[offset],
                })
            if suffix == "BH":
                continue
            regime_rows.append({
                "case_id": case_id, "regime_id": "E01", "rule_id": "regime_registry_v1",
                "n_observations": 10,
                "start_date": DATES[0].date().isoformat(),
                "end_date": DATES[9].date().isoformat(),
                "asset_return": 0.05, "strategy_return": 0.02, "benchmark_return": 0.05,
                "relative_return": -0.03, "avg_exposure": 0.6,
                "requested_start": "2024-01-01",
                "requested_end": "2024-01-15", "is_partial": 0,
                "anchor_date": DATES[0].date().isoformat(),
                "coverage_status": "full", "excess_return": -0.03,
                "max_drawdown": -0.08, "benchmark_max_drawdown": -0.05,
                "relative_max_drawdown": -0.04, "start_exposure": 0.5,
                "end_exposure": 0.7, "fill_count": 2, "turnover": 0.1,
                "cost_total": 5.0, "cost_ratio": 0.005,
                "min_exposure": 0.55, "max_exposure": 0.65,
                "buy_count": 2, "sell_count": 1,
            })
            if suffix not in ("TREND2", "CONTRA2", "FIXMATCH_TREND2", "FIXMATCH_CONTRA2"):
                continue
            for method, window, rank in (("HWM_RELATIVE", "", 1),
                                         ("ROLLING_RETURN", "21", 1),
                                         ("ROLLING_RETURN", "63", 1)):
                other = (
                    "ROLLING_RETURN:63:1" if window == "21"
                    else "ROLLING_RETURN:21:1" if window == "63"
                    else ""
                )
                matched_case = (
                    _case_id(asset, "FIXMATCH_TREND2")
                    if suffix == "TREND2" else ""
                )
                under_rows.append({
                    "case_id": case_id, "benchmark_case_id": _case_id(asset, "BH"),
                    "method": method, "rank": rank, "window_sessions": window,
                    "period_id": f"{method}:{window or 'HWM'}:{rank}",
                    "start_date": DATES[1].date().isoformat(),
                    "trough_date": DATES[4].date().isoformat(),
                    "end_date": DATES[7].date().isoformat(),
                    "recovery_date": DATES[10].date().isoformat(),
                    "is_open": 0, "relative_return": -0.06,
                    "strategy_return": -0.01, "benchmark_return": 0.05,
                    "asset_return": 0.02, "excess_return": -0.06,
                    "max_drawdown": -0.01, "benchmark_max_drawdown": -0.05,
                    "relative_max_drawdown": -0.05, "mdd_improvement": 0.04,
                    "start_exposure": 0.5, "avg_exposure": 0.6,
                    "end_exposure": 0.7, "n_observations": 7, "fill_count": 2,
                    "turnover": 0.1, "cost_total": 5.0, "cost_ratio": 0.005,
                    "is_ex_post_match": 1 if matched_case else 0,
                    "min_exposure": 0.45, "max_exposure": 0.65,
                    "buy_count": 2, "sell_count": 1,
                    "episode_duration": 8 if method == "HWM_RELATIVE" else "",
                    "peak_to_trough_duration": 3 if method == "HWM_RELATIVE" else "",
                    "related_period_ids": other,
                    "matched_comparator_case_id": matched_case,
                    "matched_return": -0.005 if matched_case else "",
                    "matched_excess": -0.01 if matched_case else "",
                })
    if relative_csv:
        _write_csv(directory / "relative_paths.csv", RELATIVE_HEADER, relative_rows)
    _write_csv(directory / "underperformance_periods.csv", UNDERPERFORMANCE_HEADER, under_rows)
    _write_csv(directory / "regime.csv", REGIME_HEADER, regime_rows)
    metadata = {"cases": {}, "initial_case": "TREND2"}
    for asset in ASSETS:
        for suffix in CASE_SUFFIXES:
            metadata["cases"][_case_id(asset, suffix)] = {
                "label": suffix,
                "description": (
                    f"Recorded synthetic {suffix} case on {asset} used to verify "
                    "read-only reporting."
                ),
                "trade_type": "partial",
            }
    (directory / "case_metadata.json").write_text(
        json.dumps(metadata), encoding="utf-8"
    )


def _synthetic_analysis(case_id: str, *, trade: bool = False):
    """Deterministic host-analysis stand-in with semantic values."""
    suffix = case_id.split("__")[1]
    level = LEVELS[suffix]
    index = pd.DatetimeIndex([PRESTART, *DATES])
    performance = np.array(
        [100.0, *[level + offset * 0.4 for offset in range(len(DATES))]], dtype=float
    )
    running = np.maximum.accumulate(performance)
    daily = pd.DataFrame(
        {
            "cumulative_return_pct": performance - 100.0,
            "drawdown_pct": (performance / running - 1.0) * 100.0,
        },
        index=index,
    )
    monthly = pd.DataFrame(
        [
            {
                "period": "2024-01",
                "start_date": PRESTART,
                "end_date": DATES[-1],
                "nav_start": 1000.0,
                "nav_end": 1012.5,
                "external_flow": 0.0,
                "net_pnl": 12.5,
                "return_fraction": 0.0125,
                "partial": True,
                "observations": len(DATES),
            }
        ]
    )
    annual = pd.DataFrame(
        [
            {
                "year": 2024,
                "start_date": DATES[0],
                "end_date": DATES[-1],
                "return_fraction": 0.10,
                "partial": True,
                "observations": len(DATES),
            }
        ]
    )
    ffn = SimpleNamespace(
        total_return=0.10,
        cagr=0.10,
        max_drawdown=-0.05,
        volatility=0.12,
        daily_sharpe=1.5,
        daily_sortino=2.0,
        calmar=0.9,
        best_month=0.03,
        worst_month=-0.02,
        best_year=0.10,
        worst_year=-0.05,
        avg_drawdown=-0.03,
        avg_drawdown_days=5.0,
        winning_year_fraction=0.6,
    )
    closed_trades = ()
    if trade:
        closed_trades = (
            SimpleNamespace(
                asset_id="SPY",
                direction="long",
                start_date=DATES[0],
                end_date=DATES[6],
                quantity=10.0,
                net_pnl=25.0,
                return_fraction=0.025,
            ),
        )
    return SimpleNamespace(
        case_id=case_id,
        daily=daily,
        monthly=monthly,
        annual=annual,
        ffn=ffn,
        closed_trades=closed_trades,
        open_positions=(),
        max_drawdown=-0.05,
    )


@pytest.fixture()
def research_inputs(tmp_path):
    db = tmp_path / "research.sqlite"
    _make_run_db(db)
    research = tmp_path / "research"
    research.mkdir()
    _write_research(research, relative_csv=False)
    return db, research


@pytest.fixture()
def legacy_inputs(tmp_path):
    db = tmp_path / "legacy.sqlite"
    _make_legacy_db(db)
    research = tmp_path / "legacy-research"
    research.mkdir()
    _write_research(research, relative_csv=True)
    return db, research


def _page_data(
    db,
    research,
    asset="SPY",
    archived=None,
    *,
    analysis=None,
    real_analysis=False,
    case_metadata=None,
    indicators=None,
    alternatives=None,
):
    connection = _connect(db)
    try:
        cases, _archived_excluded = _case_specs(connection, asset)
        allowed = {case.case_id for case in cases}
        relative_path = research / "relative_paths.csv"
        use_archive = relative_path.is_file() if archived is None else archived
        relative = (
            _read_relative_paths(relative_path, allowed) if use_archive else None
        )
        events = _read_events(research / "underperformance_periods.csv", allowed)
        regimes = _read_regimes(research / "regime.csv", allowed)
        if analysis is None and not real_analysis:
            analysis = {
                case_id: _synthetic_analysis(case_id)
                for case_id in allowed
            }
        data = _load_page_data(
            connection, asset, research, relative, events, regimes,
            case_metadata=case_metadata,
            analysis=analysis if not real_analysis else None,
            indicators=indicators,
            alternatives=alternatives,
        )
    finally:
        connection.close()
    # The loader's account also includes cases omitted by recorded visibility
    # or an explicit selection, not only the archive's intrinsic exclusions.
    return data, list(data.excluded)


def test_allowed_cases_exclude_contrarian_and_its_match(research_inputs):
    db, research = research_inputs
    data, excluded = _page_data(db, research)
    assert set(excluded) == set(EXCLUDED)
    assert data.case_ids == [
        "SPY__BH", "SPY__FIX60", "SPY__FIXMATCH_TREND2", "SPY__TREND2",
    ]
    assert all("CONTRA" not in case_id for case_id in data.case_ids)
    assert data.initial_case == "SPY__TREND2"
    assert data.bh_case == "SPY__BH"
    assert data.matched_case("SPY__TREND2") == "SPY__FIXMATCH_TREND2"
    assert data.matched_case("SPY__BH") is None
    assert data.case("SPY__BH").asset_ids == ("SPY",)


def test_case_membership_uses_case_assets_and_ex_post_benchmarks(research_inputs):
    db, _research = research_inputs
    connection = _connect(db)
    try:
        cases, excluded = _case_specs(connection, "QQQ")
    finally:
        connection.close()
    assert all(case.asset_ids == ("QQQ",) for case in cases)
    assert set(excluded) == {"QQQ__CONTRA2", "QQQ__FIXMATCH_CONTRA2"}
    matched = {case.case_id: case.benchmark_case_id for case in cases}
    assert matched["QQQ__FIXMATCH_TREND2"] == "QQQ__TREND2"
    assert matched["QQQ__BH"] is None
    assert matched["QQQ__TREND2"] is None


def test_derived_relative_paths_match_archived_csv(legacy_inputs):
    db, research = legacy_inputs
    data, _ = _page_data(db, research)
    derived = _derive_relative_paths(data.equity, data.bh_case)
    for case_id in data.case_ids:
        expected = data.relative[case_id]
        actual = derived[case_id]
        common = expected.index.intersection(actual.index)
        assert len(common) == len(DATES)
        for column in (
            "relative_performance", "relative_drawdown",
            "strategy_drawdown", "benchmark_drawdown",
        ):
            assert np.allclose(
                actual.loc[common, column].to_numpy(dtype=float),
                expected.loc[common, column].to_numpy(dtype=float),
                rtol=0.0,
                atol=1e-12,
            ), (case_id, column)


def test_relative_formula_uses_global_hwm_and_alignment():
    index = DATES[:5]
    benchmark = pd.Series([100.0, 110.0, 105.0, 99.0, 108.0], index=index)
    case = pd.Series([100.0, 105.0, 100.0, 95.0, 104.0], index=index)
    derived = _derive_relative_paths({"BH": benchmark, "CASE": case}, "BH")

    relative = [1.0, 1.05 / 1.10, 1.0 / 1.05, 0.95 / 0.99, 1.04 / 1.08]
    strategy_dd = [
        0.0,
        0.0,
        100.0 / 105.0 - 1.0,
        95.0 / 105.0 - 1.0,
        104.0 / 105.0 - 1.0,
    ]
    benchmark_dd = [
        0.0,
        0.0,
        105.0 / 110.0 - 1.0,
        99.0 / 110.0 - 1.0,
        108.0 / 110.0 - 1.0,
    ]
    frame = derived["CASE"]
    assert np.allclose(frame["relative_performance"], relative, rtol=0.0, atol=1e-15)
    assert np.allclose(frame["strategy_drawdown"], strategy_dd, rtol=0.0, atol=1e-15)
    assert np.allclose(frame["benchmark_drawdown"], benchmark_dd, rtol=0.0, atol=1e-15)
    assert derived["BH"]["relative_performance"].eq(1.0).all()
    assert derived["BH"]["relative_drawdown"].eq(0.0).all()


def test_event_row_displays_archived_mdd_improvement_without_recalculation():
    row = {
        "period_id": "case::HWM_RELATIVE::1",
        "method": "HWM_RELATIVE",
        "rank": "1",
        "window_sessions": "",
        "start_date": "2024-01-02",
        "trough_date": "2024-01-05",
        "end_date": "2024-01-10",
        "recovery_date": "2024-01-12",
        "is_open": "0",
        "strategy_return": "-0.01",
        "benchmark_return": "0.02",
        "excess_return": "-0.03",
        "relative_return": "-0.0294",
        "max_drawdown": "-0.90",
        "benchmark_max_drawdown": "-0.10",
        "mdd_improvement": "0.0123",
        "avg_exposure": "0.6",
    }
    rendered = _event_row(row, set(row))
    assert rendered["mdd_display"] == "+1.23%"


def test_event_row_renders_analysis_fields_and_nullable_match():
    row = {
        "period_id": "CASE::ROLLING_RETURN::21::1",
        "method": "ROLLING_RETURN",
        "rank": "1",
        "window_sessions": "21",
        "start_date": "2024-01-02",
        "trough_date": "2024-01-05",
        "end_date": "2024-01-10",
        "recovery_date": "2024-01-12",
        "is_open": "0",
        "strategy_return": "-0.01",
        "excess_return": "-0.03",
        "relative_return": "-0.0294",
        "mdd_improvement": "0.0123",
        "avg_exposure": "0.6",
        "min_exposure": "0.45",
        "max_exposure": "0.65",
        "buy_count": "2",
        "sell_count": "1",
        "episode_duration": "",
        "peak_to_trough_duration": "",
        "related_period_ids": "CASE::ROLLING_RETURN::63::1",
        "matched_comparator_case_id": "CASE__FIXMATCH",
        "matched_return": "-0.005",
        "matched_excess": "-0.01",
    }
    rendered = _event_row(row, set(row))
    assert rendered["exposure_range_display"] == "+45.00% – +65.00%"
    assert rendered["trades_display"] == "2 / 1"
    assert rendered["related_display"] == "CASE::ROLLING_RETURN::63::1"
    assert "CASE__FIXMATCH" in rendered["matched_display"]
    assert "(ex-post)" in rendered["matched_display"]
    assert rendered["duration_display"] == "— / —"

    unmatched = {
        **row,
        "matched_comparator_case_id": "",
        "matched_return": "",
        "matched_excess": "",
    }
    assert _event_row(unmatched, set(unmatched))["matched_display"] == "—"


def test_page_structure_shared_source_and_single_date_array(research_inputs):
    from bokeh.models import (
        BooleanFilter,
        CDSView,
        CheckboxGroup,
        ColumnDataSource,
        CustomJS,
        DataRange1d,
        DataTable,
        Div,
        Range1d,
        Select,
    )
    from bokeh.plotting import figure

    db, research = research_inputs
    data, _ = _page_data(db, research)
    assert len(data.price) == len(DATES)
    assert data.ohlc is not None
    assert set(data.holding_intervals) == set(data.case_ids)
    assert all(len(rows) == 1 for rows in data.holding_intervals.values())
    trend_interval = data.holding_intervals["SPY__TREND2"][0]
    assert trend_interval.asset_id == "SPY"
    assert trend_interval.status == "OPEN"
    assert "asset_id" in data.fills["SPY__TREND2"].columns
    trend_fill_frame = data.fills["SPY__TREND2"]
    assert "GLD" not in set(trend_fill_frame["asset_id"])
    layout = _build_page(data)
    notes = [
        div.text for div in layout.select({"type": Div})
        if "MDD improvement" in div.text
    ]
    assert notes
    assert "strategy-minus-benchmark" in notes[0]
    assert "benchmark-minus-strategy" not in notes[0]
    selects = list(layout.select({"type": Select}))
    by_name = {select.name: select for select in selects}
    assert set(by_name) == {
        "optimized-strategy-select", "optimized-compare-select",
        "optimized-method-select", "optimized-window-select",
        "optimized-price-view",
    }
    strategy = by_name["optimized-strategy-select"]
    values = [value for value, _label in strategy.options]
    assert strategy.value == "SPY__TREND2"
    assert "SPY__TREND2" in values
    assert any(label == "TREND2 [SPY__TREND2]" for _value, label in strategy.options)
    assert "SPY__CONTRA2" not in values
    assert "SPY__FIXMATCH_CONTRA2" not in values
    assert len(strategy.js_property_callbacks["change:value"]) == 1
    assert "HWM_RELATIVE" in [value for value, _l in by_name["optimized-method-select"].options]
    method_labels = dict(by_name["optimized-method-select"].options)
    assert "high-water mark" in method_labels["HWM_RELATIVE"]
    assert "21" in by_name["optimized-window-select"].options
    assert by_name["optimized-window-select"].visible is False
    assert len(by_name["optimized-method-select"].js_property_callbacks["change:value"]) == 1
    assert len(by_name["optimized-window-select"].js_property_callbacks["change:value"]) == 1
    price_view = by_name["optimized-price-view"]
    assert price_view.value == "candle"
    assert [value for value, _label in price_view.options] == ["line", "candle"]
    assert price_view.disabled is False
    assert len(price_view.js_property_callbacks["change:value"]) == 1

    figures = list(layout.select({"type": type(figure())}))
    assert len(figures) == 6
    assert len({chart.x_range.id for chart in figures}) == 1
    assert len({chart.y_range.id for chart in figures}) == 6
    auto = [
        chart for chart in figures if chart.name not in {"optimized-panel-exposure", "optimized-panel-price"}
    ]
    assert all(
        isinstance(chart.y_range, DataRange1d) and chart.y_range.only_visible
        for chart in auto
    )
    exposure_figure = next(
        chart for chart in figures if chart.name == "optimized-panel-exposure"
    )
    assert isinstance(exposure_figure.y_range, Range1d)
    assert (exposure_figure.y_range.start, exposure_figure.y_range.end) == (0, 100)

    sources = {source.name: source for source in layout.select({"type": ColumnDataSource})}
    assert set(sources) == {
        "optimized-series-source", "optimized-fill-source",
        "optimized-summary-source", "optimized-annual-source",
        "optimized-ffn-source", "optimized-pnl-source",
        "optimized-event-source", "optimized-regime-source",
    }
    assert "optimized-price-ohlc-source" not in sources
    assert not any("CONTRA" in str(source.data) for source in sources.values())

    # Exactly one shared date array for each actual time-series source.
    for name in (
        "optimized-series-source", "optimized-fill-source",
    ):
        assert list(sources[name].data).count("date") == 1, name
    series_source = sources["optimized-series-source"]
    assert list(series_source.data).count("price") == 1
    grid = data.price.index.union(data.equity["SPY__TREND2"].index)
    assert len(series_source.data["date"]) == len(grid)
    assert len(series_source.data["price"]) == len(grid)
    # Candles reuse the dense shared date/price source rather than a second
    # copy of the axis and close.
    assert {"Open", "High", "Low", "top", "bottom", "color"} <= set(
        series_source.data
    )
    assert "Close" not in series_source.data
    assert len(series_source.data["Open"]) == len(grid)
    assert len(series_source.data["top"]) == len(grid)
    for case_id in data.case_ids:
        assert f"perf__{case_id}" in series_source.data
        assert f"cum__{case_id}" not in series_source.data
        assert f"ea__{case_id}" in series_source.data
        assert f"mdd__{case_id}" in series_source.data
        assert f"rel__{case_id}" in series_source.data
        assert f"ddr__{case_id}" not in series_source.data
    # Relative drawdown is absent from every payload and glyph.
    assert not any("ddr" in key for key in series_source.data)
    assert "relative_drawdown" not in str(series_source.data)
    # Exposure is expressed in percent points on a fixed 0-100 axis.
    assert all(
        value is None or pd.isna(value) or 0.0 <= value <= 100.0
        for value in series_source.data["ea__SPY__TREND2"]
    )

    fill_source = sources["optimized-fill-source"]
    trend_tags = [
        tag for tag in fill_source.data["case_glyph"]
        if tag.startswith("SPY__TREND2::")
    ]
    assert sorted(trend_tags) == ["SPY__TREND2::add", "SPY__TREND2::partial"]
    trend_kinds = [
        fill_source.data["kind"][index]
        for index, tag in enumerate(fill_source.data["case_glyph"])
        if tag.startswith("SPY__TREND2::")
    ]
    assert trend_kinds == ["ADD", "PARTIAL"]
    assert len(fill_source.data["date"]) == sum(
        len(data.fills[case_id]) for case_id in data.case_ids
    )
    # Fills for another asset of the same case are not on this price panel.
    assert "GLD" not in set(fill_source.data["asset"])
    # Display aliases equal to canonical columns are not serialised twice.
    assert "case_label" not in fill_source.data
    assert "kind_display" not in fill_source.data
    # Partial-trade metadata draws no holding source, connector or mark.
    assert "optimized-holdings-source" not in sources
    assert not any(
        str(renderer.name or "").startswith(("holdings:", "holding-marks:"))
        for chart in figures for renderer in chart.renderers
    )

    ohlc_source = series_source
    assert {"Open", "High", "Low", "top", "bottom"} <= set(ohlc_source.data)
    assert len(ohlc_source.data["date"]) == len(grid)
    for name, source in sources.items():
        if name == "optimized-series-source":
            continue
        assert source.data.get("date") != series_source.data["date"], name
        assert source.data.get("price") != series_source.data["price"], name

    # Event filtering mutates one boolean column instead of copying the rows
    # into both select callbacks.
    event_table = next(
        layout.select({"type": DataTable, "name": "optimized-event-table"})
    )
    assert isinstance(event_table.view, CDSView)
    assert isinstance(event_table.view.filter, BooleanFilter)
    event_source = sources["optimized-event-source"]
    assert len(event_table.view.filter.booleans) == len(event_source.data["case_id"])
    for select in (
        by_name["optimized-method-select"],
        by_name["optimized-window-select"],
    ):
        callback = select.js_property_callbacks["change:value"][0]
        assert any(value is event_table.view.filter for value in callback.args.values())
    for callback in layout.select({"type": CustomJS}):
        for value in callback.args.values():
            assert not (
                isinstance(value, list) and value and isinstance(value[0], dict)
            ), callback.code

    series_id = series_source.id
    for chart in figures:
        for renderer in chart.renderers:
            name = str(renderer.name or "")
            if name.startswith("fills:"):
                assert renderer.data_source.id == fill_source.id
            elif name.startswith("pnl:"):
                assert renderer.data_source.id == sources["optimized-pnl-source"].id
            else:
                assert renderer.data_source.id == series_id, name
    trend_fills = [
        renderer for chart in figures for renderer in chart.renderers
        if str(renderer.name or "").startswith("fills:SPY__TREND2")
    ]
    # One glyph per actual fill: this fixture has one add-buy and one partial
    # sell for TREND2, so exactly two small triangles and no large START/EXIT.
    assert {renderer.name for renderer in trend_fills} == {
        "fills:SPY__TREND2:add", "fills:SPY__TREND2:partial",
    }
    assert all(renderer.glyph.size == 9 for renderer in trend_fills)
    assert all(renderer.visible for renderer in trend_fills)
    assert not any(
        str(renderer.name or "").startswith("fills:SPY__TREND2:start")
        for renderer in trend_fills
    )
    other_fills = [
        renderer for chart in figures for renderer in chart.renderers
        if str(renderer.name or "").startswith("fills:SPY__BH")
    ]
    assert other_fills and not any(renderer.visible for renderer in other_fills)

    price_figure = next(
        chart for chart in figures if chart.name == "optimized-panel-price"
    )
    fill_hover = [
        tool for tool in price_figure.tools
        if type(tool).__name__ == "HoverTool"
        and any(
            str(renderer.name or "").startswith("fills:SPY__TREND2")
            for renderer in tool.renderers
        )
    ]
    assert fill_hover
    assert ("Kind", "@kind") in fill_hover[0].tooltips
    assert {renderer.name for renderer in fill_hover[0].renderers} == {
        "fills:SPY__TREND2:add", "fills:SPY__TREND2:partial",
    }
    candle_renderers = [
        renderer for renderer in price_figure.renderers
        if str(renderer.name or "").startswith("price-ohlc:")
    ]
    assert {renderer.name for renderer in candle_renderers} == {
        "price-ohlc:wick", "price-ohlc:body",
    }
    assert all(renderer.visible for renderer in candle_renderers)
    assert not next(r for r in price_figure.renderers if r.name == "SPY close").visible
    assert isinstance(price_figure.y_range, Range1d)
    for prop in ("start", "end"):
        assert any(cb.name == "optimized-price-window-fit" for cb in price_figure.x_range.js_property_callbacks["change:" + prop])

    tables = list(layout.select({"type": DataTable}))
    assert {table.name for table in tables} == {
        "optimized-summary-table", "optimized-annual-table",
        "optimized-ffn-table", "optimized-event-table",
        "optimized-regime-table",
    }
    assert not any(
        "Monthly Returns" in div.text or "Parent Run" in div.text
        for div in layout.select({"type": Div})
    )

    summary_source = sources["optimized-summary-source"]
    assert set(summary_source.data["case_id"]) == set(data.case_ids)
    summary_table = next(
        table for table in tables if table.name == "optimized-summary-table"
    )
    summary_titles = [column.title for column in summary_table.columns]
    for required in (
        "Strategy", "Start", "End", "Total return", "CAGR", "Volatility",
        "Sharpe", "Max drawdown", "Avg monthly turnover", "Avg exposure",
        "Sortino", "Calmar", "Metric basis",
    ):
        assert required in summary_titles
    trend_index = summary_source.data["case_id"].index("SPY__TREND2")
    assert summary_source.data["total_return"][trend_index] == "+10.00%"
    assert summary_source.data["cagr"][trend_index] == "+10.00%"
    assert summary_source.data["mdd"][trend_index] == "-5.00%"
    assert summary_source.data["sharpe"][trend_index] == "1.50"
    assert summary_source.data["sortino"][trend_index] == "2.00"
    assert summary_source.data["calmar"][trend_index] == "0.90"
    assert summary_source.data["turnover"][trend_index] == "—"
    assert summary_source.data["exposure"][trend_index] == "+60.65%"
    assert summary_source.data["basis"][trend_index] == "ffn_daily_total_return"
    assert len(summary_source.selected.js_property_callbacks["change:indices"]) == 1

    annual_source = sources["optimized-annual-source"]
    annual_index = annual_source.data["case_id"].index("SPY__TREND2")
    assert annual_source.data["year_2024"][annual_index] == "+10.00%*"
    assert annual_source.data["partial"][annual_index] == "2024"
    ffn_source = sources["optimized-ffn-source"]
    ffn_index = ffn_source.data["case_id"].index("SPY__TREND2")
    assert ffn_source.data["daily_sortino"][ffn_index] == "2.00"
    assert ffn_source.data["winning_year_fraction"][ffn_index] == "+60.00%"

    pnl_source = sources["optimized-pnl-source"]
    pnl_index = pnl_source.data["case"].index("SPY__TREND2")
    assert pnl_source.data["basis"][pnl_index] == "monthly"
    assert pnl_source.data["pct"][pnl_index] == pytest.approx(1.25)
    assert pnl_source.data["basis_display"][pnl_index] == "Monthly NAV return (%)"
    assert "amount" not in pnl_source.data
    assert "return_display" not in pnl_source.data
    assert pnl_source.data["date"][pnl_index] == int(DATES[-1].value // 1_000_000)

    toggles = {
        control.name: control for control in layout.select({"type": CheckboxGroup})
    }
    assert set(toggles) == {
        "optimized-toggle-cumulative", "optimized-toggle-relative",
        "optimized-toggle-pnl", "optimized-toggle-mdd",
        "optimized-toggle-exposure", "optimized-toggle-annual",
    }
    assert toggles["optimized-toggle-cumulative"].active == [0]
    assert toggles["optimized-toggle-relative"].active == []
    assert toggles["optimized-toggle-annual"].active == [0]
    assert _collapsible_named(
        layout, "optimized-collapsible-annual"
    ).visible is True
    relative_content = next(layout.select({"name": "optimized-collapsible-relative"}))
    cumulative_content = next(layout.select({"name": "optimized-collapsible-cumulative"}))
    assert relative_content.visible is False
    assert cumulative_content.visible is True
    assert all(
        len(toggle.js_property_callbacks["change:active"]) == 1
        for toggle in toggles.values()
    )

    reset = next(layout.select({"name": "optimized-reset-view"}))
    assert len(reset.js_event_callbacks["button_click"]) == 1


def test_full_rotation_connectors_require_explicit_metadata(research_inputs):
    from bokeh.models import ColumnDataSource, GlyphRenderer

    db, research = research_inputs
    data, _ = _page_data(
        db, research,
        case_metadata={"SPY__TREND2": {"trade_type": "full"}},
    )
    layout = _build_page(data)
    sources = {
        source.name: source
        for source in layout.select({"type": ColumnDataSource})
    }
    assert "optimized-holdings-source" in sources
    holdings = sources["optimized-holdings-source"]
    assert set(holdings.data["case_status"]) == {"SPY__TREND2::open"}
    assert all(value == "OPEN" for value in holdings.data["status"])
    assert all(value == "up" for value in holdings.data["direction"])
    trend_spans = [
        renderer for renderer in layout.select({"type": GlyphRenderer})
        if str(renderer.name or "").startswith("holdings:SPY__TREND2")
    ]
    assert len(trend_spans) == 1
    assert trend_spans[0].name == "holdings:SPY__TREND2:open"
    assert trend_spans[0].glyph.line_dash == "dashed"
    assert trend_spans[0].visible is True
    # No diamond/square endpoint glyph duplicates the real fills.
    assert not any(
        str(renderer.name or "").startswith("holding-marks:")
        for renderer in layout.select({"type": GlyphRenderer})
    )


def test_supplied_indicator_and_alternative_are_rendered_without_recompute(
    research_inputs,
):
    from bokeh.models import CheckboxGroup, ColumnDataSource
    from bokeh.plotting import figure

    db, research = research_inputs
    values = pd.Series(np.linspace(100.0, 110.0, len(DATES)), index=DATES)
    alternate_frame = pd.DataFrame(
        {
            "line_open": np.linspace(100.0, 110.0, len(DATES)),
            "line_close": np.linspace(100.5, 110.5, len(DATES)),
            "direction": np.ones(len(DATES), dtype=int),
            "line_formed": np.array([True] * len(DATES)),
        },
        index=DATES,
    )
    alternative = AlternativeChart(
        key="LINEBREAK_3", label="3LB LineBreak", unit="USD",
        basis="confirmed close blocks", frame=alternate_frame,
    )
    data, _ = _page_data(
        db, research,
        case_metadata={
            "SPY__TREND2": {
                "indicators": ["SMA105"],
                "alternative": "LINEBREAK_3",
                "trade_type": "partial",
            }
        },
        indicators={
            "SMA105": IndicatorLine(
                key="SMA105", label="SMA105", unit="USD",
                basis="supplied recorded series", values=values,
            )
        },
        alternatives={"LINEBREAK_3": alternative},
    )
    layout = _build_page(data)
    figures = list(layout.select({"type": type(figure())}))
    assert len(figures) == 7
    price = next(chart for chart in figures if chart.name == "optimized-panel-price")
    indicator = [
        renderer for renderer in price.renderers
        if renderer.name == "indicator:SMA105"
    ]
    assert len(indicator) == 1
    assert indicator[0].visible is True
    series_source = next(
        source for source in layout.select({"type": ColumnDataSource})
        if source.name == "optimized-series-source"
    )
    assert "ind__SMA105" in series_source.data
    aligned = [
        value for value in series_source.data["ind__SMA105"]
        if value is not None and not pd.isna(value)
    ]
    assert np.allclose(aligned, values.to_numpy(dtype=float))
    control = next(
        item for item in layout.select({"type": CheckboxGroup})
        if item.name == "optimized-indicator-control"
    )
    assert control.labels == ["SMA105"]
    assert control.active == [0]
    assert len(control.js_property_callbacks["change:active"]) == 1

    alternative_figure = next(
        chart for chart in figures
        if chart.name == "optimized-panel-alternative-LINEBREAK_3"
    )
    assert any(
        renderer.name and renderer.name.startswith("LINEBREAK_3:")
        for renderer in alternative_figure.renderers
    )
    connector = next(
        renderer for renderer in alternative_figure.renderers
        if renderer.glyph.__class__.__name__ == "Segment"
    )
    from bokeh.models import HoverTool
    hover = next(tool for tool in alternative_figure.tools if isinstance(tool, HoverTool)
                 and tool.name == "optimized-alternative-hover:LINEBREAK_3")
    assert hover.mode == "vline"
    source = hover.renderers[0].data_source
    _assert_hover_picker(hover, alternative_figure, "alternative:LINEBREAK_3", source)
    assert list(source.data["date"]) == [int(d.value // 1_000_000) for d in DATES]
    assert list(source.data["line_close"]) == list(alternate_frame.line_close)
    # A horizontal connector stores its single price on one shared column.
    assert connector.glyph.y0 == connector.glyph.y1
    assert connector.glyph.y1 in connector.data_source.data
    section = next(layout.select({"name": "optimized-collapsible-alternative-LINEBREAK_3"}))
    assert section.visible is False


def test_other_unit_indicator_gets_separate_collapsible_panel(research_inputs):
    from bokeh.models import ColumnDataSource
    from bokeh.plotting import figure

    db, research = research_inputs
    values = pd.Series(np.linspace(1.0, 2.0, len(DATES)), index=DATES)
    data, _ = _page_data(
        db, research,
        indicators={
            "RISK": IndicatorLine(
                key="RISK", label="Risk ratio", unit="ratio",
                basis="supplied recorded series", values=values,
            )
        },
    )
    layout = _build_page(data)
    figures = list(layout.select({"type": type(figure())}))
    assert len(figures) == 7
    panel = next(
        chart for chart in figures if chart.name == "optimized-panel-indicator-RISK"
    )
    assert panel.yaxis.axis_label == "ratio"
    series = next(
        source for source in layout.select({"type": ColumnDataSource})
        if source.name == "optimized-series-source"
    )
    assert "ind__RISK" in series.data
    renderer = next(
        item for item in panel.renderers if item.name == "indicator:RISK"
    )
    assert renderer.data_source.id == series.id
    section = next(layout.select({"name": "optimized-collapsible-indicator-ratio"}))
    assert section.visible is False


def test_candles_disabled_without_recorded_ohlc(tmp_path):
    from bokeh.models import ColumnDataSource, GlyphRenderer
    from bokeh.plotting import figure

    db = tmp_path / "no-ohlc.sqlite"
    _make_run_db(db, ohlc=False)
    research = tmp_path / "no-ohlc-research"
    research.mkdir()
    _write_research(research, relative_csv=False)
    data, _ = _page_data(db, research)
    assert data.ohlc is None
    layout = _build_page(data)
    sources = {source.name for source in layout.select({"type": ColumnDataSource})}
    assert "optimized-price-ohlc-source" not in sources
    price_view = next(layout.select({"name": "optimized-price-view"}))
    assert price_view.disabled is True
    assert price_view.value == "line"
    assert [value for value, _label in price_view.options] == ["line"]
    assert not price_view.js_property_callbacks.get("change:value")
    note = next(layout.select({"name": "optimized-price-note"}))
    assert note.text == (
        "<p>OHLC is not recorded for this asset, so candles are disabled; "
        "no synthetic OHLC is drawn.</p>"
    )
    assert "synthetic OHLC" in note.text
    assert "recorded asset price basis" not in note.text
    assert "Fills are drawn at their recorded fill price" not in note.text
    assert not any(
        str(renderer.name or "").startswith("price-ohlc:")
        for renderer in layout.select({"type": GlyphRenderer})
    )


def test_trade_pnl_basis_follows_explicit_full_rotation_metadata(research_inputs):
    from bokeh.models import ColumnDataSource, Plot

    db, research = research_inputs
    analysis = {"SPY__TREND2": _synthetic_analysis("SPY__TREND2", trade=True)}
    data, _ = _page_data(
        db, research,
        analysis=analysis,
        case_metadata={"SPY__TREND2": {"trade_type": "full"}},
    )
    layout = _build_page(data)
    pnl_source = next(
        source for source in layout.select({"type": ColumnDataSource})
        if source.name == "optimized-pnl-source"
    )
    assert set(pnl_source.data["case"]) == {"SPY__TREND2"}
    assert pnl_source.data["basis"] == ["trade"]
    assert pnl_source.data["pct"] == pytest.approx([2.5])
    assert "amount" not in pnl_source.data
    assert "return_display" not in pnl_source.data
    assert pnl_source.data["date"] == [int(DATES[6].value // 1_000_000)]
    pnl_figure = next(
        chart for chart in layout.select({"type": Plot})
        if chart.name == "optimized-panel-pnl"
    )
    assert "Trade net return" in pnl_figure.title.text
    assert "USD" not in pnl_figure.yaxis.axis_label
    pnl_note = next(layout.select({"name": "optimized-pnl-note"}))
    assert "open positions are excluded" in pnl_note.text


def test_event_filter_method_window_semantics():
    rows = [
        {"method": "HWM_RELATIVE", "window_label": "—"},
        {"method": "ROLLING_RETURN", "window_label": "21"},
        {"method": "ROLLING_RETURN", "window_label": "63"},
    ]
    methods = {
        "HWM_RELATIVE": {"requires_window": False},
        "ROLLING_RETURN": {"requires_window": True},
    }
    assert _filter_event_rows(rows, "HWM_RELATIVE", "63", methods) == [rows[0]]
    assert _filter_event_rows(rows, "ROLLING_RETURN", "21", methods) == [rows[1]]
    assert _filter_event_rows(rows, "ROLLING_RETURN", "63", methods) == [rows[2]]
    assert _filter_event_rows(rows, "All", "21", methods) == rows
    assert _filter_event_rows(rows, "All", "63", methods) == rows


def test_annual_table_uses_archived_partial_year_flags(research_inputs):
    from backtest_lab.reporting.optimized_full_report import _annual_rows

    db, research = research_inputs
    (research / "annual.csv").write_text(
        "case_id,year,return,is_partial\n"
        "SPY__TREND2,2007,0.12,False\n"
        "SPY__TREND2,2026,-0.03,True\n",
        encoding="utf-8",
    )
    data, _ = _page_data(db, research)
    rows, years = _annual_rows(data)
    trend = next(row for row in rows if row["case_id"] == "SPY__TREND2")
    assert years == [2007, 2026]
    assert trend["year_2007"] == "+12.00%"
    assert trend["year_2026"] == "-3.00%*"
    assert trend["partial"] == "2026"


def test_fill_glyph_maps_each_fill_to_one_shape():
    assert _fill_glyph("C", "buy", "START") == "C::start"
    assert _fill_glyph("C", "buy", "ADD") == "C::add"
    assert _fill_glyph("C", "sell", "PARTIAL") == "C::partial"
    assert _fill_glyph("C", "sell", "EXIT") == "C::exit"
    assert _fill_glyph("C", "sell", "UNKNOWN") == "C::unknown_sell"
    assert _fill_glyph("C", "buy", "UNKNOWN") == "C::unknown_buy"
    # A mismatched classification never reuses the large START/EXIT glyph.
    assert _fill_glyph("C", "sell", "START") == "C::unknown_sell"


def test_provisional_notice_and_missing_equity_are_reported(tmp_path):
    from bokeh.models import ColumnDataSource

    db = tmp_path / "legacy.sqlite"
    _make_legacy_db(db)
    connection = sqlite3.connect(db)
    connection.execute("DELETE FROM equity_curves WHERE case_id = 'SPY__FIX60'")
    connection.commit()
    connection.close()
    research = tmp_path / "legacy-research"
    research.mkdir()
    _write_research(research, relative_csv=True)
    connection = _connect(db)
    try:
        cases, _ = _case_specs(connection, "SPY")
        allowed = {case.case_id for case in cases}
        relative = _read_relative_paths(research / "relative_paths.csv", allowed)
        events = _read_events(research / "underperformance_periods.csv", allowed)
        regimes = _read_regimes(research / "regime.csv", allowed)
        analysis = {
            case_id: _synthetic_analysis(case_id)
            for case_id in allowed
            if case_id != "SPY__FIX60"
        }
        data = _load_page_data(
            connection, "SPY", research, relative, events, regimes,
            analysis=analysis,
            case_metadata={
                "status": "provisional",
                "notice": "Archived 0001 case set; provisional local preview.",
            },
        )
    finally:
        connection.close()
    assert data.provisional is True
    assert "SPY__FIX60" in data.case_ids
    assert "SPY__FIX60" not in data.equity
    assert any("no archived equity" in note for note in data.notes)
    # Preserve missing-equity / provisional warnings but suppress routine diagnostics.
    from dataclasses import replace
    data = replace(data, notes=tuple(data.notes) + (
        "SPY: 3 archived case(s) are not published by the recorded visibility/selection metadata.",
        "SPY: replayed 2 indicator series from recorded metadata once per asset/fingerprint; the recorded identity was verified host-side.",
    ))
    layout = _build_page(data)
    summary_source = next(
        source for source in layout.select({"type": ColumnDataSource})
        if source.name == "optimized-summary-source"
    )
    assert "SPY__FIX60" in summary_source.data["case_id"]
    notes_div = next(layout.select({"name": "optimized-notes"}))
    assert "Provisional local preview" in notes_div.text
    assert "no archived equity" in notes_div.text
    assert "archived case(s)" not in notes_div.text
    assert "verified host-side" not in notes_div.text




def test_render_pages_writes_three_standalone_pages(research_inputs, tmp_path):
    db, research = research_inputs
    assert not (research / "relative_paths.csv").exists()
    out = tmp_path / "out"
    metadata = render_pages(db, research, out)
    assert metadata["seconds"] >= 0
    assert set(metadata["pages"]) == set(ASSETS)
    for asset in ASSETS:
        record = metadata["pages"][asset]
        path = Path(record["path"])
        assert path.name == PAGE_NAMES[asset]
        assert path.is_file()
        assert record["bytes"] == path.stat().st_size
        assert record["cases"] == 4
        assert record["provisional"] is False
        html = path.read_text(encoding="utf-8")
        assert "Recorded archive outputs only" not in html
        assert "Strategy is the primary case" not in html
        assert "All panels share one X range" not in html
        assert "Actual fills only: START/EXIT" not in html
        assert "P&amp;amp;L is a percentage axis" not in html
        # Inline Bokeh JS embeds its own "</head>" template strings; the real
        # rendered head is the last head boundary in the document.
        head = html.rsplit("</head>", 1)[0]
        assert '<meta name="viewport" content="width=device-width, initial-scale=1">' in head
        assert "@media (max-width: 720px)" in head
        assert "html { overflow-x: clip; }" in head
        assert "body { margin: 0; padding: 0 18px 46px; box-sizing: border-box;" in head
        assert "body { padding: 0 24px 32px; }" in head
        assert (
            "body > [data-root-id] > .bk-Column { max-width: 1480px; margin: 0 auto; }"
            in head
        )
        assert ".bk-plot, .bk-plot-wrapper, .bk-canvas { max-width: 100%; }" in head
        assert ".bk-data-table { font-size: 11px; }" in head
        assert ".opt-control-row { flex-wrap: wrap;" in head
        assert ".opt-strategy-cell, .opt-compare-cell {" in head
        assert (
            "flex: 1 1 calc(22% - 8px); min-width: 160px; max-width: 22%;"
            in head
        )
        assert (
            "flex: 1 1 calc(56% - 8px); min-width: 240px; max-width: 56%;"
            in head
        )
        assert ".opt-period-cell { flex: 0 0 auto; }" in head
        assert (
            ".opt-legend-row { flex-wrap: nowrap; gap: 8px; "
            "align-items: center; }" in head
        )
        assert (
            ".opt-price-controls { flex-wrap: nowrap; gap: 10px; "
            "align-items: center; }" in head
        )
        assert "flex: 1 1 calc(50% - 3px);" in head
        assert "order: 2" in head
        assert "optimized-relative-legend" in html
        # Routine recorded-basis/fill text is gone; real warnings remain.
        assert "recorded input OHLC" not in html
        assert "Close line and candle share the same rows" not in html
        assert "recorded asset price basis" not in html
        assert "Fills are drawn at their recorded fill price" not in html
        assert "never projected onto this pane" not in html
        # The effective document path must not rely on a Bokeh Div (sanitised)
        # or the obsolete .bk-root selector.  Scope the check to the injected
        # style block because the inline Bokeh bundle is also in the head.
        css_start = head.rfind("<style>")
        css = head[css_start:head.find("</style>", css_start)]
        assert "&gt;" not in css
        assert ".bk-root" not in css
        assert "body > [data-root-id] > .bk-Column" in css
        assert html.count("/* BEGIN bokeh.min.js */") == 1
        assert html.count("/* END bokeh.min.js */") == 1
        assert html.count("<script src=") == 0
        for source_name in (
            "optimized-series-source", "optimized-fill-source",
            "optimized-summary-source", "optimized-annual-source",
            "optimized-ffn-source", "optimized-pnl-source",
            "optimized-event-source", "optimized-regime-source",
        ):
            assert source_name in html
        assert "optimized-price-ohlc-source" not in html
        # Partial-trade metadata draws no connector source; duplicate endpoint
        # glyph sources and relative-drawdown payloads are gone.
        assert "optimized-holdings-source" not in html
        assert "optimized-holding-mark-source" not in html
        assert "relative_drawdown" not in html
        assert "Holding connectors appear only for cases" not in html
        for excluded in (f"{asset}__CONTRA2", f"{asset}__FIXMATCH_CONTRA2"):
            assert excluded not in html
        assert f"{asset}__TREND2" in html
        # Standalone inline Bokeh dominates; guard against duplicated series.
        assert record["bytes"] < 10_000_000


def test_exposure_frames_use_canonical_state_and_sparse_holdings():
    state = [
        (PRESTART.date().isoformat(), 1000.0, 1000.0, 100.0, 0.0, 0.0, None, True),
        (DATES[0].date().isoformat(), 1000.0, 400.0, 100.0, 0.0, 0.6, 0.6, False),
    ]
    canonical = _state_exposure_frame(state)
    assert len(canonical) == 1
    assert canonical.iloc[0]["actual_weight"] == pytest.approx(0.6)
    assert canonical.iloc[0]["target_weight"] == pytest.approx(0.6)

    holdings = [
        ("CASE", DATES[0].date().isoformat(), "SPY", 10.0, 600.0, 0.4, 100.0, None),
        ("CASE", DATES[0].date().isoformat(), "GLD", 2.0, 300.0, 0.2, 150.0, None),
    ]
    sparse = _sparse_exposure_frame(holdings)
    assert len(sparse) == 1
    assert sparse.iloc[0]["actual_weight"] == pytest.approx(0.6)
    assert sparse.iloc[0]["target_weight"] is None or pd.isna(
        sparse.iloc[0]["target_weight"]
    )


def _holding_row(stamp, asset, quantity, *, case_id="CASE"):
    return (
        case_id,
        pd.Timestamp(stamp).strftime("%Y-%m-%d"),
        asset,
        quantity,
        0.0,
        0.0,
        None,
        None,
    )


def _fill_frame(rows):
    frame = pd.DataFrame(
        rows, columns=["date", "asset_id", "side", "quantity", "fill_price"]
    )
    frame["date"] = pd.to_datetime(frame["date"])
    frame["fee"] = 0.0
    frame["notional"] = frame["quantity"] * frame["fill_price"]
    return frame


def _reference_price(obs, values=None):
    if values is None:
        values = [100.0 + offset for offset in range(len(obs))]
    return pd.Series(values, index=pd.DatetimeIndex(obs), dtype=float)


def test_holding_interval_uses_reference_close_not_fill_prices():
    obs = DATES[:6]
    holdings = [_holding_row(DATES[index], "SPY", 10.0) for index in range(4)]
    fills = _fill_frame([
        (DATES[0], "SPY", "buy", 10.0, 250.0),
        (DATES[4], "SPY", "sell", 10.0, 300.0),
    ])
    intervals = _holding_intervals(
        holdings, fills, asset_ids=("SPY",),
        observation_index=obs, price=_reference_price(obs),
    )
    assert len(intervals) == 1
    interval = intervals[0]
    assert isinstance(interval, HoldingInterval)
    assert interval.start_date == DATES[0]
    assert interval.end_date == DATES[4]
    assert interval.status == "EXIT" and not interval.is_open
    assert interval.start_price == 100.0
    assert interval.end_price == 104.0
    assert interval.direction == "up"
    assert interval.change == pytest.approx(0.04)
    assert interval.quantity_start == 10.0
    assert interval.quantity_end == 0.0
    assert interval.start_fill == HoldingFill(DATES[0], "buy", "START", 10.0, 250.0)
    assert interval.exit_fill == HoldingFill(DATES[4], "sell", "EXIT", 10.0, 300.0)
    assert interval.add_buys == ()
    assert interval.partial_sells == ()


def test_holding_interval_add_buys_and_partial_sells_share_one_span():
    obs = DATES[:5]
    holdings = [
        _holding_row(DATES[0], "SPY", 10.0),
        _holding_row(DATES[1], "SPY", 15.0),
        _holding_row(DATES[2], "SPY", 9.0),
        _holding_row(DATES[3], "SPY", 9.0),
    ]
    fills = _fill_frame([
        (DATES[0], "SPY", "buy", 10.0, 100.0),
        (DATES[1], "SPY", "buy", 5.0, 101.0),
        (DATES[2], "SPY", "sell", 6.0, 102.0),
        (DATES[4], "SPY", "sell", 9.0, 104.0),
    ])
    intervals = _holding_intervals(
        holdings, fills, asset_ids=("SPY",),
        observation_index=obs, price=_reference_price(obs),
    )
    assert len(intervals) == 1
    interval = intervals[0]
    assert [fill.kind for fill in interval.fills] == ["START", "ADD", "PARTIAL", "EXIT"]
    assert len(interval.add_buys) == 1
    assert len(interval.partial_sells) == 1
    assert interval.end_date == DATES[4]
    assert interval.quantity_end == 0.0
    assert interval.status == "EXIT"


def test_holding_interval_reentry_creates_second_span():
    obs = DATES[:5]
    holdings = [
        _holding_row(DATES[0], "SPY", 10.0),
        _holding_row(DATES[2], "SPY", 4.0),
        _holding_row(DATES[3], "SPY", 4.0),
    ]
    fills = _fill_frame([
        (DATES[0], "SPY", "buy", 10.0, 100.0),
        (DATES[1], "SPY", "sell", 10.0, 101.0),
        (DATES[2], "SPY", "buy", 4.0, 102.0),
        (DATES[4], "SPY", "sell", 4.0, 104.0),
    ])
    intervals = _holding_intervals(
        holdings, fills, asset_ids=("SPY",),
        observation_index=obs, price=_reference_price(obs),
    )
    assert [(item.start_date, item.end_date, item.status) for item in intervals] == [
        (DATES[0], DATES[1], "EXIT"),
        (DATES[2], DATES[4], "EXIT"),
    ]
    assert intervals[0].start_fill.kind == "START"
    assert intervals[0].exit_fill.kind == "EXIT"
    assert intervals[1].start_fill.kind == "START"
    assert intervals[1].exit_fill.kind == "EXIT"


def test_holding_interval_open_clips_to_last_observation_and_flat_price():
    obs = DATES[:5]
    holdings = [_holding_row(stamp, "SPY", 3.0) for stamp in obs]
    fills = _fill_frame([(DATES[0], "SPY", "buy", 3.0, 50.0)])
    intervals = _holding_intervals(
        holdings, fills, asset_ids=("SPY",),
        observation_index=obs, price=_reference_price(obs, [50.0] * len(obs)),
    )
    assert len(intervals) == 1
    interval = intervals[0]
    assert interval.status == "OPEN" and interval.is_open
    assert interval.end_date == DATES[4]
    assert interval.direction == "flat"
    assert interval.change == 0.0
    assert interval.start_fill.kind == "START"
    assert interval.exit_fill is None

    inherited = _holding_intervals(
        holdings, None, asset_ids=("SPY",),
        observation_index=obs, price=_reference_price(obs, [50.0] * len(obs)),
    )[0]
    assert inherited.start_fill is None
    assert inherited.fills == ()
    assert inherited.status == "OPEN"


def test_holding_interval_zero_tolerance_and_sparse_gaps():
    obs = DATES[:5]
    holdings = [
        _holding_row(DATES[0], "SPY", 1e-12),
        _holding_row(DATES[1], "SPY", 5e-10),
        _holding_row(DATES[2], "SPY", 2.0),
        _holding_row(DATES[3], "SPY", 0.0),
    ]
    fills = _fill_frame([
        (DATES[2], "SPY", "buy", 2.0, 100.0),
        (DATES[3], "SPY", "sell", 2.0, 100.0),
    ])
    intervals = _holding_intervals(
        holdings, fills, asset_ids=("SPY",),
        observation_index=obs, price=_reference_price(obs),
    )
    assert [(item.start_date, item.end_date) for item in intervals] == [
        (DATES[2], DATES[3])
    ]
    assert intervals[0].quantity_start == 2.0
    assert intervals[0].status == "EXIT"
    assert _holding_intervals(
        [_holding_row(DATES[0], "SPY", 0.0)], None,
        asset_ids=("SPY",), observation_index=obs,
        price=_reference_price(obs),
    ) == ()


def test_holding_interval_same_day_entry_exit_with_zero_eod_keeps_span():
    obs = DATES[:3]
    # Only a flat end-of-day snapshot exists; without the fill evidence this
    # asset would look unheld and the real same-day interval would be lost.
    holdings = [_holding_row(DATES[0], "SPY", 0.0)]
    fills = _fill_frame([
        (DATES[0], "SPY", "buy", 5.0, 100.0),
        (DATES[0], "SPY", "sell", 5.0, 101.0),
    ])
    intervals = _holding_intervals(
        holdings, fills, asset_ids=("SPY",),
        observation_index=obs, price=_reference_price(obs),
    )
    assert len(intervals) == 1
    interval = intervals[0]
    assert interval.start_date == DATES[0]
    assert interval.end_date == DATES[0]
    assert interval.status == "EXIT"
    assert [fill.kind for fill in interval.fills] == ["START", "EXIT"]
    assert interval.quantity_start == 5.0
    assert interval.quantity_end == 0.0
    assert interval.direction == "flat"
    assert interval.change == 0.0


def test_holding_interval_fill_only_asset_derives_open_span():
    obs = DATES[:3]
    fills = _fill_frame([
        (DATES[0], "SPY", "buy", 10.0, 100.0),
        (DATES[1], "SPY", "sell", 4.0, 101.0),
    ])
    intervals = _holding_intervals(
        [], fills, asset_ids=("SPY",),
        observation_index=obs, price=_reference_price(obs),
        complete_observations=False,
    )
    assert len(intervals) == 1
    interval = intervals[0]
    assert interval.asset_id == "SPY"
    assert interval.start_date == DATES[0]
    assert interval.end_date == DATES[2]
    assert interval.status == "OPEN"
    assert [fill.kind for fill in interval.fills] == ["START", "PARTIAL"]
    assert interval.quantity_start == 10.0
    assert interval.quantity_end == 6.0
    assert interval.direction == "up"


def test_holding_interval_v3_missing_row_is_zero_not_open():
    obs = DATES[:3]
    fills = _fill_frame([(DATES[0], "SPY", "buy", 5.0, 100.0)])
    price = _reference_price(obs)
    v3 = _holding_intervals(
        [], fills, asset_ids=("SPY",), observation_index=obs, price=price,
        complete_observations=True,
    )
    assert len(v3) == 1
    interval = v3[0]
    assert interval.start_date == DATES[0]
    assert interval.end_date == DATES[0]
    assert interval.status == "EXIT"
    assert [fill.kind for fill in interval.fills] == ["START"]
    assert interval.exit_fill is None
    assert interval.quantity_start == 5.0
    assert interval.quantity_end == 0.0
    assert interval.direction == "flat"

    # The same rows in a legacy archive with no holdings coverage are not
    # authoritative observations; fills alone keep the position OPEN.
    legacy = _holding_intervals(
        [], fills, asset_ids=("SPY",), observation_index=obs, price=price,
        complete_observations=False,
    )
    assert len(legacy) == 1
    assert legacy[0].start_date == DATES[0]
    assert legacy[0].end_date == DATES[2]
    assert legacy[0].status == "OPEN"
    assert legacy[0].quantity_end == 5.0


def test_holding_interval_unexplained_sell_from_zero_is_rejected():
    obs = DATES[:3]
    price = _reference_price(obs)
    intervals = _holding_intervals(
        [], _fill_frame([(DATES[0], "SPY", "sell", 5.0, 100.0)]),
        asset_ids=("SPY",), observation_index=obs, price=price,
    )
    assert intervals == ()

    # The rejected sell creates no short span, but a later actual buy still
    # starts one at its own date.
    recovered = _holding_intervals(
        [], _fill_frame([
            (DATES[0], "SPY", "sell", 5.0, 100.0),
            (DATES[1], "SPY", "buy", 4.0, 101.0),
        ]),
        asset_ids=("SPY",), observation_index=obs, price=price,
    )
    assert [(item.start_date, item.end_date, item.status) for item in recovered] == [
        (DATES[1], DATES[2], "OPEN")
    ]
    assert [fill.kind for fill in recovered[0].fills] == ["START"]


def test_holding_interval_two_same_day_sells_partial_then_exit():
    obs = DATES[:3]
    holdings = [_holding_row(DATES[0], "SPY", 10.0)]
    fills = _fill_frame([
        (DATES[0], "SPY", "buy", 10.0, 100.0),
        (DATES[1], "SPY", "sell", 4.0, 101.0),
        (DATES[1], "SPY", "sell", 6.0, 102.0),
    ])
    intervals = _holding_intervals(
        holdings, fills, asset_ids=("SPY",),
        observation_index=obs, price=_reference_price(obs),
    )
    assert len(intervals) == 1
    interval = intervals[0]
    assert [fill.kind for fill in interval.fills] == ["START", "PARTIAL", "EXIT"]
    assert interval.status == "EXIT"
    assert interval.end_date == DATES[1]
    assert interval.quantity_end == 0.0
    assert interval.exit_fill == HoldingFill(DATES[1], "sell", "EXIT", 6.0, 102.0)


def test_holding_interval_same_day_exit_reentry_starts_second_span():
    obs = DATES[:3]
    holdings = [
        _holding_row(DATES[0], "SPY", 10.0),
        _holding_row(DATES[1], "SPY", 8.0),
        _holding_row(DATES[2], "SPY", 8.0),
    ]
    fills = _fill_frame([
        (DATES[0], "SPY", "buy", 10.0, 100.0),
        (DATES[1], "SPY", "sell", 10.0, 101.0),
        (DATES[1], "SPY", "buy", 8.0, 101.5),
    ])
    intervals = _holding_intervals(
        holdings, fills, asset_ids=("SPY",),
        observation_index=obs, price=_reference_price(obs),
    )
    assert [
        (item.start_date, item.end_date, item.status) for item in intervals
    ] == [
        (DATES[0], DATES[1], "EXIT"),
        (DATES[1], DATES[2], "OPEN"),
    ]
    first, second = intervals
    assert [fill.kind for fill in first.fills] == ["START", "EXIT"]
    assert first.quantity_start == 10.0
    assert first.quantity_end == 0.0
    assert [fill.kind for fill in second.fills] == ["START"]
    assert second.quantity_start == 8.0
    assert second.quantity_end == 8.0
    assert second.start_fill.quantity == 8.0


def test_fill_records_annotate_individual_same_day_sell_kinds():
    obs = DATES[:3]
    case = CaseSpec("CASE", "Case", "TREND2", None, None, None, 0)
    holdings = [_holding_row(DATES[0], "SPY", 10.0)]
    frame = _fill_frame([
        (DATES[0], "SPY", "buy", 10.0, 100.0),
        (DATES[1], "SPY", "sell", 4.0, 101.0),
        (DATES[1], "SPY", "sell", 6.0, 102.0),
    ])
    intervals = _holding_intervals(
        holdings, frame, asset_ids=("SPY",), observation_index=obs,
        price=_reference_price(obs), complete_observations=True,
    )
    kinds = {
        (case.case_id, interval.asset_id, fill.order): fill.kind
        for interval in intervals
        for fill in interval.fills
    }
    records = _fill_records(frame, case, kinds)
    assert [(record["side"], record["kind"]) for record in records] == [
        ("buy", "START"), ("sell", "PARTIAL"), ("sell", "EXIT"),
    ]
    assert [record["price"] for record in records] == [100.0, 101.0, 102.0]

    # A sell from zero belongs to no interval, so its fill stays UNKNOWN even
    # though the later buy is classified.
    frame2 = _fill_frame([
        (DATES[0], "SPY", "sell", 5.0, 99.0),
        (DATES[1], "SPY", "buy", 4.0, 101.0),
    ])
    intervals2 = _holding_intervals(
        [], frame2, asset_ids=("SPY",), observation_index=obs,
        price=_reference_price(obs), complete_observations=True,
    )
    kinds2 = {
        (case.case_id, interval.asset_id, fill.order): fill.kind
        for interval in intervals2
        for fill in interval.fills
    }
    records2 = _fill_records(frame2, case, kinds2)
    assert [(record["side"], record["kind"]) for record in records2] == [
        ("sell", "UNKNOWN"), ("buy", "START"),
    ]


def test_holding_interval_multiasset_uses_each_asset_price():
    obs = DATES[:3]
    holdings = [
        _holding_row(DATES[0], "SPY", 10.0),
        _holding_row(DATES[0], "GLD", 5.0),
        _holding_row(DATES[1], "SPY", 10.0),
        _holding_row(DATES[1], "GLD", 5.0),
        _holding_row(DATES[2], "SPY", 10.0),
        _holding_row(DATES[2], "GLD", 5.0),
    ]
    fills = _fill_frame([
        (DATES[0], "SPY", "buy", 10.0, 100.0),
        (DATES[0], "GLD", "buy", 5.0, 180.0),
    ])
    prices = {
        "SPY": _reference_price(obs, [100.0, 105.0, 110.0]),
        "GLD": _reference_price(obs, [200.0, 190.0, 180.0]),
    }
    all_assets = _holding_intervals(
        holdings, fills, asset_ids=None,
        observation_index=obs, price=prices,
    )
    assert {(interval.asset_id, interval.direction) for interval in all_assets} == {
        ("SPY", "up"), ("GLD", "down"),
    }
    assert {interval.start_fill.quantity for interval in all_assets} == {10.0, 5.0}

    spy_only = _holding_intervals(
        holdings, fills, asset_ids=("SPY",),
        observation_index=obs, price=prices,
    )
    assert [interval.asset_id for interval in spy_only] == ["SPY"]
    assert spy_only[0].fills == (HoldingFill(DATES[0], "buy", "START", 10.0, 100.0),)
    assert spy_only[0].direction == "up"


def test_holding_interval_state_close_without_matching_sell_keeps_partial():
    obs = DATES[:4]
    holdings = [
        _holding_row(DATES[0], "SPY", 10.0),
        _holding_row(DATES[1], "SPY", 10.0),
    ]
    fills = _fill_frame([(DATES[2], "SPY", "sell", 4.0, 101.0)])
    intervals = _holding_intervals(
        holdings, fills, asset_ids=("SPY",),
        observation_index=obs, price=_reference_price(obs),
        complete_observations=True,
    )
    assert len(intervals) == 1
    interval = intervals[0]
    assert interval.status == "EXIT"
    assert interval.end_date == DATES[2]
    assert [fill.kind for fill in interval.fills] == ["PARTIAL"]
    assert interval.exit_fill is None
    assert interval.quantity_end == 0.0


def test_holding_interval_state_close_without_any_fill_has_no_fake_sell():
    obs = DATES[:3]
    intervals = _holding_intervals(
        [_holding_row(DATES[0], "SPY", 4.0)], None,
        asset_ids=("SPY",), observation_index=obs,
        price=_reference_price(obs),
        complete_observations=True,
    )
    assert len(intervals) == 1
    interval = intervals[0]
    assert interval.start_date == DATES[0]
    assert interval.end_date == DATES[1]
    assert interval.status == "EXIT"
    assert interval.fills == ()
    assert interval.exit_fill is None
    assert interval.quantity_end == 0.0


def test_price_move_tolerance_and_zero_start():
    assert _price_move(0.0, 0.0) == ("flat", None)
    assert _price_move(10.0, 10.0) == ("flat", 0.0)
    direction, change = _price_move(10.0, 10.0 + 1e-10)
    assert direction == "flat"
    assert change == pytest.approx(1e-11)
    assert _price_move(10.0, 12.0)[0] == "up"
    assert _price_move(10.0, 8.0)[0] == "down"


def test_render_pages_legacy_0007_keeps_archived_relative_paths(legacy_inputs, tmp_path):
    db, research = legacy_inputs
    out = tmp_path / "legacy-out"
    metadata = render_pages(db, research, out)
    assert set(metadata["pages"]) == set(ASSETS)
    for asset in ASSETS:
        path = Path(metadata["pages"][asset]["path"])
        html = path.read_text(encoding="utf-8")
        assert "optimized-series-source" in html
        assert "optimized-summary-source" in html
        assert "optimized-pnl-source" in html
        assert "optimized-holdings-source" not in html
        assert f"{asset}__TREND2" in html
        assert f"{asset}__CONTRA2" not in html
        # The archived relative-growth input is still honoured for legacy
        # pages; the relative drawdown series is not published at all.
        assert "Relative index (1.0 = parity)" in html
        assert "relative_drawdown" not in html


def test_run_fixture_is_schema_v3_without_stale_columns_or_views(research_inputs):
    db, _research = research_inputs
    connection = sqlite3.connect(db)
    try:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 3
        views = connection.execute(
            "SELECT count(*) FROM sqlite_master WHERE type = 'view'"
        ).fetchone()[0]
        assert views == 0
        holding_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(asset_holdings)")
        }
        assert "valuation_price_override" in holding_columns
        assert "valuation_price" not in holding_columns
        assert "target_weight" not in holding_columns
        case_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(cases)")
        }
        assert "case_pk" in case_columns
        assert "case_id" in case_columns
        fill_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(fills)")
        }
        assert "case_pk" in fill_columns and "asset_pk" in fill_columns
        assert "case_id" not in fill_columns and "asset_id" not in fill_columns
    finally:
        connection.close()


def test_render_pages_v3_ignores_stale_relative_csv(research_inputs, tmp_path):
    db, research = research_inputs
    # A v3 run never persists a full relative-path CSV; a stale one must not
    # be parsed (its header is deliberately invalid).
    _write_csv(
        research / "relative_paths.csv",
        ["stale"],
        [{"stale": "ignored"}],
    )
    out = tmp_path / "out"
    metadata = render_pages(db, research, out)
    assert set(metadata["pages"]) == set(ASSETS)
    for asset in ASSETS:
        html = Path(metadata["pages"][asset]["path"]).read_text(encoding="utf-8")
        assert "Relative index (1.0 = parity)" in html


# ---------------------------------------------------------------------------
# Carry-over report preparation (v3 indicator metadata -> display inputs)
# ---------------------------------------------------------------------------

CARRYOVER_DATES = pd.bdate_range("2007-01-03", periods=140)
CARRYOVER_LEVELS = {"SPY": 100.0, "QQQ": 300.0, "GLD": 180.0}
CARRYOVER_PUBLIC = (
    "BH",
    "TREND2",
    "TREND25",
    "FIX80",
    "SMA105_LONG",
    "LINEBREAK_LONG_CASH",
)
CARRYOVER_RETIRED = ("FIXMATCH_TREND2",)
CARRYOVER_HIDDEN = (*CARRYOVER_RETIRED, "CONTRA2", "FIXMATCH_CONTRA2", "FIX60")
CARRYOVER_ACTIVE = CARRYOVER_DATES[128:]
CARRYOVER_PRESTART = CARRYOVER_DATES[0] - pd.offsets.BDay(1)
CARRYOVER_INDICATOR_DDL = """
CREATE TABLE indicator_series(
 series_pk INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL UNIQUE,
 asset_pk INTEGER NOT NULL, indicator_name TEXT NOT NULL,
 parameters_json TEXT NOT NULL, input_hash TEXT NOT NULL,
 warmup_start TEXT NOT NULL, calculation_start TEXT NOT NULL,
 calculation_end TEXT NOT NULL, algorithm_version TEXT NOT NULL,
 FOREIGN KEY(asset_pk) REFERENCES assets(asset_pk)
);
CREATE TABLE case_indicator_series(
 case_pk INTEGER NOT NULL, series_pk INTEGER NOT NULL,
 PRIMARY KEY(case_pk,series_pk),
 FOREIGN KEY(case_pk) REFERENCES cases(case_pk),
 FOREIGN KEY(series_pk) REFERENCES indicator_series(series_pk)
) WITHOUT ROWID;
"""


def _carryover_prices(level: float) -> pd.Series:
    """Seven 20-session ramps so 3LB forms real confirmed blocks."""
    prices: list[float] = []
    value = float(level)
    for segment in range(len(CARRYOVER_DATES) // 20):
        step = 0.01 if segment % 2 == 0 else -0.01
        for _ in range(20):
            prices.append(value)
            value *= 1.0 + step
    # The archive persists the recorded dates, not a pandas frequency; the
    # replayed closes therefore carry a plain DatetimeIndex, and the expected
    # signals must be derived from that same representation.
    recorded_dates = pd.DatetimeIndex([stamp.normalize() for stamp in CARRYOVER_DATES])
    return pd.Series(prices, index=recorded_dates, dtype=float)


def _carryover_kind(logical: str) -> str:
    return {
        "SMA105_LONG": "SMA105",
        "SMA50": "SMA50",
        "LINEBREAK_LONG_CASH": "LINEBREAK3",
        "FIXMATCH_TREND2": "FIXMATCH",
        "FIXMATCH_CONTRA2": "FIXMATCH",
        "CONTRA2": "CONTRA2",
        "FIX60": "FIX60",
        "FIX80": "FIX80",
    }.get(logical, logical)


def _make_carryover_db(path: Path, *, indicators: bool = True, sma50: bool = False) -> None:
    connection = sqlite3.connect(path)
    connection.executescript(RUN_SCHEMA)
    connection.execute(
        "INSERT INTO run_metadata VALUES ('run_key', '\"gold_trend_research/r01/20261201-0001\"')"
    )
    asset_pk = {asset: position for position, asset in enumerate(CARRYOVER_LEVELS, start=1)}
    for asset, pk in asset_pk.items():
        connection.execute(
            "INSERT INTO assets "
            "(asset_pk,asset_id,asset_key,symbol,market,currency,source,source_symbol,"
            "price_basis,calendar) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (pk, asset, f"US:{asset}", asset, "US", "USD", "snapshot", asset,
             "adjusted_close", "XNYS"),
        )
        prices = _carryover_prices(CARRYOVER_LEVELS[asset])
        prices.index = prices.index.normalize()
        for stamp, close in prices.items():
            connection.execute(
                "INSERT INTO input_prices (asset_pk,timestamp,close) VALUES (?,?,?)",
                (pk, stamp.date().isoformat(), float(close)),
            )

    logicals = (*CARRYOVER_PUBLIC, *CARRYOVER_HIDDEN, *(("SMA50",) if sma50 else ()))
    case_pk: dict[str, int] = {}
    next_pk = 1
    for asset in CARRYOVER_LEVELS:
        for logical in logicals:
            case_pk[f"{asset}__{logical}"] = next_pk
            next_pk += 1

    for asset in CARRYOVER_LEVELS:
        for logical in logicals:
            case_id = f"{asset}__{logical}"
            connection.execute(
                "INSERT INTO cases "
                "(case_pk,case_id,label,kind,strategy_id,revision,parameters_json,"
                "start_date,end_date,currency,initial_cash,initial_performance,metric_basis) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    case_pk[case_id], case_id, logical, _carryover_kind(logical),
                    "gold_trend_research", "r01", "{}",
                    CARRYOVER_ACTIVE[0].date().isoformat(),
                    CARRYOVER_ACTIVE[-1].date().isoformat(),
                    "USD", 1000.0, 100.0, "ffn_daily_total_return",
                ),
            )
            connection.execute(
                "INSERT INTO case_assets (case_pk,asset_pk,role) VALUES (?,?,?)",
                (case_pk[case_id], asset_pk[asset], "trade"),
            )
            if logical != "BH":
                connection.execute(
                    "INSERT INTO case_benchmarks "
                    "(case_pk,benchmark_case_pk,benchmark_type,is_ex_post) VALUES (?,?,?,0)",
                    (case_pk[case_id], case_pk[f"{asset}__BH"], "buy_and_hold"),
                )
            if logical == "FIXMATCH_TREND2":
                connection.execute(
                    "INSERT INTO case_benchmarks "
                    "(case_pk,benchmark_case_pk,benchmark_type,is_ex_post) VALUES (?,?,?,1)",
                    (
                        case_pk[case_id], case_pk[f"{asset}__TREND2"],
                        "matched_exposure",
                    ),
                )
            connection.execute(
                "INSERT INTO case_state "
                "(case_pk,timestamp,is_prestart,nav,cash,performance_index,external_flow,"
                "actual_exposure,target_exposure) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    case_pk[case_id], CARRYOVER_PRESTART.date().isoformat(), 1,
                    1000.0, 1000.0,
                    100.0, 0.0, 0.0, None,
                ),
            )
            target = (
                1.0 if logical == "BH"
                else 0.7 if logical == "FIXMATCH_TREND2"
                else 0.6
            )
            for offset, stamp in enumerate(CARRYOVER_ACTIVE):
                performance = 100.0 + offset * 0.5
                nav = 1000.0 * performance / 100.0
                actual = 0.4 + 0.02 * offset
                connection.execute(
                    "INSERT INTO case_state "
                    "(case_pk,timestamp,is_prestart,nav,cash,performance_index,external_flow,"
                    "actual_exposure,target_exposure) VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        case_pk[case_id], stamp.date().isoformat(), 0, nav,
                        nav * (1.0 - actual), performance, 0.0, actual, target,
                    ),
                )
                connection.execute(
                    "INSERT INTO asset_holdings "
                    "(case_pk,timestamp,asset_pk,quantity,market_value,actual_weight) "
                    "VALUES (?,?,?,?,?,?)",
                    (
                        case_pk[case_id], stamp.date().isoformat(), asset_pk[asset],
                        1.0, nav * actual, actual,
                    ),
                )

    if indicators:
        connection.executescript(CARRYOVER_INDICATOR_DDL)
        series_pk = 1
        for asset, pk in asset_pk.items():
            built = {
                "sma105": (
                    f"sma105:{asset}:v1",
                    '{"days":105}',
                    "sma105|code:" + "a" * 64 + "|deps:" + "b" * 64,
                    ("SMA105_LONG", "TREND2"),
                ),
                "line_break_3": (
                    f"line_break_3:{asset}:v1",
                    '{"reversal_lines":3}',
                    "line_break_3|code:" + "c" * 64 + "|deps:" + "d" * 64,
                    ("LINEBREAK_LONG_CASH",),
                ),
                **({"sma50_deviation": (
                    None, None, None, ("SMA50",),
                )} if sma50 else {}),
            }
            for method, (fingerprint, parameters, version, linked) in built.items():
                if method == "sma50_deviation":
                    from backtest_lab.strategies.gold_trend_research.indicator_methods import (
                        build_indicator_series, default_dependency_versions,
                    )

                    metadata = build_indicator_series(
                        method, _carryover_prices(CARRYOVER_LEVELS[asset]),
                        asset_id=asset, price_basis="adjusted_close",
                        warmup_start=CARRYOVER_DATES[0].date().isoformat(),
                        calculation_start=CARRYOVER_DATES[0].date().isoformat(),
                        calculation_end=CARRYOVER_DATES[-1].date().isoformat(),
                        parameters={"days": 50}, code_sha="e" * 64,
                        dependency_versions=default_dependency_versions(),
                    ).metadata
                    fingerprint = metadata.fingerprint
                    parameters = metadata.parameters_json
                    version = metadata.algorithm_version
                    input_hash = metadata.input_hash
                else:
                    input_hash = f"input-{asset}"
                connection.execute(
                    "INSERT INTO indicator_series "
                    "(series_pk,fingerprint,asset_pk,indicator_name,parameters_json,"
                    "input_hash,warmup_start,calculation_start,calculation_end,"
                    "algorithm_version) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        series_pk, fingerprint, pk, method, parameters,
                        input_hash, CARRYOVER_DATES[0].date().isoformat(),
                        CARRYOVER_DATES[0].date().isoformat(),
                        CARRYOVER_DATES[-1].date().isoformat(), version,
                    ),
                )
                for logical in linked:
                    connection.execute(
                        "INSERT INTO case_indicator_series VALUES (?,?)",
                        (case_pk[f"{asset}__{logical}"], series_pk),
                    )
                series_pk += 1
    connection.commit()
    connection.close()


def _write_carryover_manifest(research: Path, payload: dict) -> None:
    research.mkdir(parents=True, exist_ok=True)
    (research / "manifest.json").write_text(
        json.dumps(payload), encoding="utf-8", newline="\n"
    )


def _carryover_manifest() -> dict:
    return {
        "status": "provisional",
        "notice": "prepared from the recorded v3 run",
        "initial_case": "TREND2",
        "cases": {
            "SMA105_LONG": {
                "trade_type": "full_rotation",
                "indicators": ["SMA105"],
                "description": "Recorded SMA105 long/cash replay.",
            },
            "LINEBREAK_LONG_CASH": {
                "trade_type": "full_rotation",
                "alternative": "line_break_3",
            },
            "TREND2": {"trade_type": "partial", "indicators": ["sma105"]},
            "FIXMATCH_TREND2": {"ex_post": True},
        },
    }


def _carryover_expected() -> dict[str, dict[str, pd.DataFrame]]:
    from backtest_lab.strategies.multi_asset_weekly_sma.line_break import (
        daily_line_break_signals,
    )
    from backtest_lab.strategies.multi_asset_weekly_sma.r01 import daily_sma_signals

    expected: dict[str, dict[str, pd.DataFrame]] = {}
    for asset, level in CARRYOVER_LEVELS.items():
        closes = _carryover_prices(level)
        expected[asset] = {
            "sma105": daily_sma_signals(closes, 105),
            "line_break_3": daily_line_break_signals(closes, 3),
        }
    return expected


class _CountingReplayer:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def __call__(self, row, closes):
        asset = str(row["asset_id"])
        fingerprint = str(row["fingerprint"])
        self.calls.append((asset, fingerprint))
        assert list(closes.index) == list(CARRYOVER_DATES)
        parameters = json.loads(str(row["parameters_json"]))
        if row["indicator_name"] == "sma105":
            from backtest_lab.strategies.multi_asset_weekly_sma.r01 import daily_sma_signals

            return daily_sma_signals(closes, int(parameters["days"]))
        if row["indicator_name"] == "sma50_deviation":
            from backtest_lab.strategies.gold_trend_research.indicator_methods import (
                default_dependency_versions, replay_indicator_series,
            )

            return replay_indicator_series(
                row, closes, code_sha="e" * 64,
                dependency_versions=default_dependency_versions(),
            )
        from backtest_lab.strategies.multi_asset_weekly_sma.line_break import (
            daily_line_break_signals,
        )

        return daily_line_break_signals(closes, int(parameters["reversal_lines"]))


@pytest.fixture()
def carryover_inputs(tmp_path):
    db = tmp_path / "carryover.sqlite"
    _make_carryover_db(db)
    research = tmp_path / "carryover-research"
    _write_carryover_manifest(research, _carryover_manifest())
    return db, research


def test_prepare_replays_once_per_asset_fingerprint(carryover_inputs):
    db, research = carryover_inputs
    expected = _carryover_expected()
    replayer = _CountingReplayer()
    prepared = prepare_report_inputs(db, research, replayer=replayer)
    assert set(prepared) == set(CARRYOVER_LEVELS)
    assert len(replayer.calls) == 6
    assert len(set(replayer.calls)) == 6

    for asset in CARRYOVER_LEVELS:
        page = prepared[asset]
        assert set(page.indicators) == {"SMA105"}
        assert set(page.alternatives) == {"LINEBREAK_3"}
        pd.testing.assert_series_equal(
            page.indicators["SMA105"].values,
            expected[asset]["sma105"]["sma105"].dropna(),
        )
        pd.testing.assert_frame_equal(
            page.alternatives["LINEBREAK_3"].frame,
            expected[asset]["line_break_3"],
        )
        frame = page.alternatives["LINEBREAK_3"].frame
        formed = frame.loc[frame["line_formed"].eq(True)]
        assert len(formed) >= 3
        assert formed.index.is_monotonic_increasing
        assert set(formed.index) <= set(CARRYOVER_DATES)
        assert formed[["line_open", "line_close"]].notna().all().all()
        # No SMA value exists before the 105th completed close.
        assert expected[asset]["sma105"]["sma105"].first_valid_index() == CARRYOVER_DATES[104]
        assert page.indicators["SMA105"].values.index[0] == CARRYOVER_DATES[104]


def test_prepare_publishes_future_public_cases_and_omits_retired_match(carryover_inputs):
    db, research = carryover_inputs
    prepared = prepare_report_inputs(
        db, research, replayer=_CountingReplayer()
    )
    page = prepared["SPY"]
    cases = page.case_metadata["cases"]
    assert tuple(cases) == tuple(f"SPY__{logical}" for logical in CARRYOVER_PUBLIC)
    assert page.case_metadata["case_ids"] == [
        f"SPY__{logical}" for logical in CARRYOVER_PUBLIC
    ]
    assert page.case_metadata["status"] == "provisional"
    assert cases["SPY__SMA105_LONG"]["trade_type"] == "full"
    assert cases["SPY__SMA105_LONG"]["indicators"] == ("SMA105",)
    assert cases["SPY__LINEBREAK_LONG_CASH"]["trade_type"] == "full"
    assert cases["SPY__LINEBREAK_LONG_CASH"]["alternative"] == "LINEBREAK_3"
    assert cases["SPY__TREND2"]["indicators"] == ("SMA105",)
    assert cases["SPY__BH"]["trade_type"] == "partial"
    # The retired ex-post match is not re-published by the future-public set,
    # even though the manifest still names it and the archive stores it.
    assert "SPY__FIXMATCH_TREND2" not in cases
    assert all(item["visibility"] == "public" for item in cases.values())


def test_prepared_payload_filters_private_cases(carryover_inputs):
    db, research = carryover_inputs
    prepared = prepare_report_inputs(
        db, research, replayer=_CountingReplayer()
    )
    page = prepared["SPY"]
    data, excluded = _page_data(
        db,
        research,
        case_metadata=page.case_metadata,
        indicators=page.indicators,
        alternatives=page.alternatives,
        analysis={},
    )
    assert data.case_ids == [f"SPY__{logical}" for logical in CARRYOVER_PUBLIC]
    assert set(excluded) == {f"SPY__{logical}" for logical in CARRYOVER_HIDDEN}
    assert data.initial_case == "SPY__TREND2"
    assert data.initial_indicators == ("SMA105",)
    assert data.metadata["SPY__SMA105_LONG"].trade_type == "full"
    assert data.metadata["SPY__LINEBREAK_LONG_CASH"].alternative == "LINEBREAK_3"
    assert "SPY__FIXMATCH_TREND2" not in data.metadata
    assert set(data.indicators) == {"SMA105"}
    assert set(data.alternative) == {"LINEBREAK_3"}

    expected = _carryover_expected()["SPY"]
    pd.testing.assert_series_equal(
        data.indicators["SMA105"].values, expected["sma105"]["sma105"].dropna()
    )


def test_ex_post_exposure_description_uses_archived_state(carryover_inputs):
    """The generic renderer describes an archived ex-post comparator honestly."""
    db, research = carryover_inputs
    data, _excluded = _page_data(db, research, analysis={})
    connection = _connect(db)
    try:
        case_pk = connection.execute(
            "SELECT case_pk FROM cases WHERE case_id='SPY__FIXMATCH_TREND2'"
        ).fetchone()[0]
        rows = connection.execute(
            "SELECT actual_exposure, target_exposure FROM case_state "
            "WHERE case_pk=? AND is_prestart=0 ORDER BY timestamp",
            (case_pk,),
        ).fetchall()
    finally:
        connection.close()
    actual_mean = sum(float(row[0]) for row in rows) / len(rows)
    target_mean = sum(float(row[1]) for row in rows) / len(rows)
    description = data.metadata["SPY__FIXMATCH_TREND2"].description
    assert data.metadata["SPY__FIXMATCH_TREND2"].ex_post is True
    assert f"average actual {actual_mean:.2%}" in description
    assert f"recorded target {target_mean:.2%}" in description
    assert "Ex-post comparator exposure" in description


def test_prepared_payload_can_limit_case_selection(carryover_inputs):
    db, research = carryover_inputs
    manifest = _carryover_manifest()
    manifest["case_ids"] = ["BH", "SMA105_LONG"]
    _write_carryover_manifest(research, manifest)
    prepared = prepare_report_inputs(
        db, research, replayer=_CountingReplayer()
    )
    assert prepared["SPY"].case_metadata["case_ids"] == ["SPY__BH", "SPY__SMA105_LONG"]
    data, _excluded = _page_data(
        db,
        research,
        case_metadata=prepared["SPY"].case_metadata,
        indicators=prepared["SPY"].indicators,
        alternatives=prepared["SPY"].alternatives,
        analysis={},
    )
    assert data.case_ids == ["SPY__BH", "SPY__SMA105_LONG"]


def test_prepare_manifest_selection_cannot_readd_retired_match(carryover_inputs):
    db, research = carryover_inputs
    manifest = _carryover_manifest()
    manifest["case_ids"] = ["BH", *CARRYOVER_RETIRED]
    _write_carryover_manifest(research, manifest)
    prepared = prepare_report_inputs(db, research, replayer=_CountingReplayer())
    page = prepared["SPY"]
    assert page.case_metadata["case_ids"] == ["SPY__BH"]
    assert tuple(page.case_metadata["cases"]) == ("SPY__BH",)
    assert "SPY__FIXMATCH_TREND2" not in page.case_metadata["cases"]


def test_prepare_propagates_replay_identity_failure(carryover_inputs):
    db, research = carryover_inputs

    def broken(row, closes):
        raise RuntimeError("indicator fingerprint mismatch")

    with pytest.raises(RuntimeError, match="fingerprint mismatch"):
        prepare_report_inputs(db, research, replayer=broken)


def test_prepare_sma50_deviation_uses_recorded_replay_without_persisting_values(
    tmp_path,
):
    from bokeh.models import GlyphRenderer, Select, Span

    from backtest_lab.reporting.carryover_prepare import SMA50_DEVIATION_KEY, _prepare_page
    from backtest_lab.full_archive.direct_read import ArchiveReader
    from backtest_lab.full_archive.native import read_indicator_series

    db = tmp_path / "sma50.sqlite"
    _make_carryover_db(db, sma50=True)
    connection = sqlite3.connect(db)
    try:
        connection.execute(
            "INSERT INTO fills (case_pk,fill_id,timestamp,asset_pk,side,quantity,"
            "reference_price,fill_price,notional,fee,slippage,cost) "
            "SELECT c.case_pk,1,c.start_date,a.asset_pk,'buy',1,100,100,100,0,0,0 "
            "FROM cases c JOIN case_assets a ON a.case_pk=c.case_pk"
        )
        connection.commit()
    finally:
        connection.close()
    replayer = _CountingReplayer()
    connection = _connect(db)
    try:
        rows = read_indicator_series(connection)
        sma50_row = next(row for row in rows if row["indicator_name"] == "sma50_deviation")
        prepared = _prepare_page(
            ArchiveReader(connection), "SPY", {}, rows, replayer,
            selection_override=("BH", "SMA50"),
        )
    finally:
        connection.close()
    page = prepared
    assert replayer.calls == [("SPY", sma50_row["fingerprint"])]
    chart = page.alternatives[SMA50_DEVIATION_KEY]
    assert chart.chart_type == chart.kind == "line"
    assert chart.unit == "%"
    assert chart.basis == "50-session adjusted Close · recorded method replay"
    assert set(chart.frame) == {"values"}
    assert chart.frame["values"].first_valid_index() == CARRYOVER_DATES[49]
    assert page.case_metadata["cases"]["SPY__SMA50"]["alternative"] == SMA50_DEVIATION_KEY
    connection = _connect(db)
    try:
        tables = {
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert connection.execute(
            "SELECT count(*) FROM indicator_series"
        ).fetchone()[0] == 9
    finally:
        connection.close()
    assert "indicator_values" not in tables
    assert "sma50_deviation" not in tables

    data, _ = _page_data(
        db, tmp_path, case_metadata=page.case_metadata,
        alternatives=page.alternatives, analysis={},
    )
    layout = _build_page(data)
    panel = _panel_named(layout, "optimized-panel-alternative-SMA50_DEVIATION")
    assert panel.yaxis.axis_label == "%"
    assert panel.x_range is _panel_named(layout, "optimized-panel-price").x_range
    from bokeh.models import HoverTool
    price_panel = _panel_named(layout, "optimized-panel-price")
    for figure in (price_panel, panel):
        assert figure.xaxis[0].ticker.desired_num_ticks >= 10
        assert figure.xaxis[0].formatter.days == "%m/%d"
    hover = next(tool for tool in panel.tools if isinstance(tool, HoverTool)
                 and tool.name == "optimized-alternative-hover:SMA50_DEVIATION")
    assert hover.mode == "vline"
    _assert_hover_picker(hover, panel, "alternative:SMA50_DEVIATION",
                         hover.renderers[0].data_source)
    line = next(
        renderer for renderer in panel.renderers
        if isinstance(renderer, GlyphRenderer) and renderer.name == "SMA50_DEVIATION:0"
    )
    assert line.glyph.__class__.__name__ == "Line"
    expected_values = chart.frame["values"].dropna()
    assert list(line.data_source.data["date"]) == [
        int(stamp.value // 1_000_000) for stamp in expected_values.index
    ]
    np.testing.assert_allclose(
        line.data_source.data["value"],
        expected_values.to_numpy(dtype=float),
        equal_nan=True,
    )
    zero = next(item for item in panel.center if isinstance(item, Span))
    assert zero.location == 0 and zero.dimension == "width"
    fills = _source_named(layout, "optimized-fill-source")
    marks = [
        renderer for renderer in panel.references()
        if isinstance(renderer, GlyphRenderer)
        and str(renderer.name or "").startswith("alt-fills:SMA50_DEVIATION:")
    ]
    assert marks
    assert all(renderer.data_source is fills for renderer in marks)
    assert all(renderer.glyph.x == "date" and renderer.glyph.y == "price" for renderer in marks)
    select = next(
        item for item in layout.select({"type": Select})
        if item.name == "optimized-strategy-select"
    )
    assert [case_id for case_id, _label in select.options] == ["SPY__BH", "SPY__SMA50"]


def test_prepare_without_indicator_tables_keeps_cases(tmp_path):
    db = tmp_path / "plain.sqlite"
    _make_carryover_db(db, indicators=False)
    research = tmp_path / "plain-research"
    _write_carryover_manifest(research, _carryover_manifest())
    prepared = prepare_report_inputs(db, research)
    for asset in CARRYOVER_LEVELS:
        page = prepared[asset]
        assert page.indicators == {}
        assert page.alternatives == {}
        assert tuple(page.case_metadata["cases"]) == tuple(
            f"{asset}__{logical}" for logical in CARRYOVER_PUBLIC
        )


def test_render_pages_consumes_recorded_indicator_metadata(
    carryover_inputs, tmp_path, monkeypatch
):
    import backtest_lab.reporting.carryover_prepare as prepare_module

    replayer = _CountingReplayer()
    monkeypatch.setattr(prepare_module, "_default_replayer", replayer)
    db, research = carryover_inputs
    out = tmp_path / "prepared-report"
    metadata = render_pages(db, research, out, analysis={})
    assert metadata["pages"]["SPY"]["cases"] == len(CARRYOVER_PUBLIC)
    assert len(replayer.calls) == 6
    html = Path(metadata["pages"]["SPY"]["path"]).read_text(encoding="utf-8")
    assert "ind__SMA105" in html
    assert "optimized-panel-alternative-LINEBREAK_3" in html
    assert "SPY__SMA105_LONG" in html
    assert "SPY__LINEBREAK_LONG_CASH" in html
    for hidden in CARRYOVER_HIDDEN:
        assert f"SPY__{hidden}" not in html


# ---------------------------------------------------------------------------
# Consumer-facing layout contracts (scoped header CSS, exposure legend)
# ---------------------------------------------------------------------------


def _scoped_css(*models) -> str:
    """Join only the model-scoped stylesheets (page head CSS cannot reach them)."""
    chunks: list[str] = []
    for model in models:
        for sheet in getattr(model, "stylesheets", ()) or ():
            css = getattr(sheet, "css", sheet)
            if isinstance(css, str):
                chunks.append(css)
    return "\n".join(chunks)


def _css_rule_bodies(css: str, selector: str) -> list[str]:
    pattern = re.compile(re.escape(selector) + r"\s*[^{}]*\{([^{}]*)\}")
    return [match.group(1) for match in pattern.finditer(css)]


def _css_declarations(body: str) -> dict[str, str]:
    return {
        name.strip().lower(): value.strip()
        for name, value in re.findall(r"([a-zA-Z-]+)\s*:\s*([^;]+)", body)
    }


def _css_length(value: str, reference: float) -> float | None:
    """Resolve a px/percent/calc(+ -) flex length against a content width."""
    value = value.strip()
    match = re.fullmatch(r"(-?\d+(?:\.\d+)?)(%|px)", value)
    if match:
        number = float(match.group(1))
        return reference * number / 100.0 if match.group(2) == "%" else number
    calc = re.fullmatch(r"calc\((.*)\)", value, re.IGNORECASE)
    if not calc:
        return None
    terms = re.findall(r"([+-]?)\s*(\d+(?:\.\d+)?)(%|px)", calc.group(1))
    if not terms:
        return None
    total = 0.0
    for sign, number, unit in terms:
        amount = float(number) * (reference / 100.0 if unit == "%" else 1.0)
        total += -amount if sign == "-" else amount
    return total


def _flex_parts(body: str) -> tuple[float, float, str] | None:
    flex = _css_declarations(body).get("flex")
    if not flex:
        return None
    match = re.match(
        r"^\s*(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)\s+(.+?)\s*$", flex
    )
    if not match:
        return None
    return float(match.group(1)), float(match.group(2)), match.group(3)


def _legend_label(item) -> str:
    label = item.label
    return str(getattr(label, "value", label)).strip()


def _exposure_legend(layout):
    from bokeh.models import Legend
    from bokeh.plotting import figure

    exposure = next(
        chart for chart in layout.select({"type": type(figure())})
        if chart.name == "optimized-panel-exposure"
    )
    legends = list(layout.select({"type": Legend}))
    assert len(exposure.legend) == 1
    assert exposure.legend[0] in legends
    assert exposure.legend[0].name == "optimized-exposure-legend"
    # Performance, MDD and Relative carry their own per-strategy legends; the
    # exposure legend must not be conflated with any of them.
    names = {legend.name for legend in legends}
    assert names == {
        "optimized-exposure-legend", "optimized-performance-legend",
        "optimized-mdd-legend", "optimized-relative-legend",
    }
    return exposure, exposure.legend[0]


def test_control_header_scopes_responsive_layout_to_models(research_inputs):
    from bokeh.models import Button, Div, Row, Select

    db, research = research_inputs
    data, _ = _page_data(db, research)
    layout = _build_page(data)
    controls = next(layout.select({"name": "optimized-control-row"}))
    assert isinstance(controls, Row)
    assert controls.css_classes == ["opt-control-row"]
    assert [child.name for child in controls.children] == [
        "optimized-strategy-select",
        "optimized-compare-select",
        "optimized-case-description",
    ]
    strategy, compare, description = controls.children
    assert isinstance(strategy, Select)
    assert isinstance(compare, Select)
    assert isinstance(description, Div)
    assert controls.align == "center"
    assert controls.spacing == 8
    assert strategy.css_classes == ["opt-strategy-cell"]
    assert compare.css_classes == ["opt-compare-cell"]
    assert description.css_classes == ["opt-description-cell"]

    legend_row = next(layout.select({"name": "optimized-legend-row"}))
    assert isinstance(legend_row, Row)
    assert legend_row.css_classes == ["opt-legend-row"]
    assert legend_row.align == "center"
    assert legend_row.spacing == 8
    assert [child.name for child in legend_row.children] == [
        "optimized-legend",
        "optimized-reset-view",
    ]
    legend_div, reset = legend_row.children
    assert isinstance(legend_div, Div)
    assert isinstance(reset, Button)
    assert legend_div.css_classes == ["opt-legend-cell"]
    assert reset.css_classes == ["opt-period-cell"]

    # The page-level _STYLE block lives in <head> and is not visible inside the
    # Bokeh shadow roots, so the header contract must be model-scoped.
    header_css = _scoped_css(
        controls, strategy, compare, description, legend_row, legend_div, reset
    )
    assert header_css
    # Each responsive cell owns its scoped sheet; a row-only fallback would not
    # size Bokeh's shadow-rooted Select/Button hosts.
    assert "22%" in _scoped_css(strategy)
    assert "22%" in _scoped_css(compare)
    reset_rules = _css_rule_bodies(_scoped_css(reset), ":host")
    assert reset_rules
    assert _css_declarations(reset_rules[0])["flex"] == "0 0 auto"

    row_css = _scoped_css(controls)
    row_rules = (
        _css_rule_bodies(row_css, ".opt-control-row")
        or _css_rule_bodies(row_css, ":host")
    )
    assert any("flex-wrap" in rule and "wrap" in rule for rule in row_rules)
    row_media = row_css.find("@media (max-width: 720px)")
    assert row_media >= 0 and "gap" in row_css[row_media:]

    legend_css = _scoped_css(legend_row)
    legend_rules = _css_rule_bodies(legend_css, ":host")
    assert legend_rules and "nowrap" in legend_rules[0]
    legend_media = legend_css.find("@media (max-width: 720px)")
    assert legend_media >= 0 and "gap: 6px" in legend_css[legend_media:]

    def _model_rules(model, selector):
        css = _scoped_css(model)
        return _css_rule_bodies(css, selector) or _css_rule_bodies(css, ":host")

    strategy_rules = (
        _css_rule_bodies(header_css, ".opt-strategy-cell")
        or _model_rules(strategy, ":host")
    )
    compare_rules = (
        _css_rule_bodies(header_css, ".opt-compare-cell")
        or _model_rules(compare, ":host")
    )
    description_rules = (
        _css_rule_bodies(header_css, ".opt-description-cell")
        or _model_rules(description, ":host")
    )
    assert strategy_rules and compare_rules and description_rules and reset_rules

    strategy_flex = _flex_parts(strategy_rules[0])
    compare_flex = _flex_parts(compare_rules[0])
    description_flex = _flex_parts(description_rules[0])
    period_flex = _flex_parts(reset_rules[0])
    assert strategy_flex and compare_flex and description_flex and period_flex
    strategy_grow, _, strategy_basis = strategy_flex
    compare_grow, _, compare_basis = compare_flex
    description_grow, _, description_basis = description_flex
    assert strategy_grow == 1 and compare_grow == 1
    assert _css_length(strategy_basis, 1000.0) == pytest.approx(212.0)
    assert _css_length(compare_basis, 1000.0) == pytest.approx(212.0)
    assert _css_length(description_basis, 1000.0) == pytest.approx(552.0)
    assert description_grow >= 1
    # Each basis accounts for the 8px gutter before flex growth.
    assert (
        _css_length(strategy_basis, 1000.0)
        + _css_length(compare_basis, 1000.0)
        + _css_length(description_basis, 1000.0)
    ) == pytest.approx(976.0)
    # The button no longer claims a percentage of the upper control row; it
    # keeps its intrinsic width at the right edge of the legend row.
    assert period_flex == (0.0, 0.0, "auto")
    assert reset.width is not None and reset.width <= 140
    legend_flex = _flex_parts(
        _css_rule_bodies(_scoped_css(legend_div), ":host")[0]
    )
    assert legend_flex == (1.0, 1.0, "auto")

    # Mobile: the two selectors stay side-by-side on one line; the description
    # takes the next full-width line. The Full period button keeps its fixed
    # width inside the legend row instead of stretching.
    for model in (strategy, compare):
        model_css = _scoped_css(model)
        media_index = model_css.find("@media (max-width: 720px)")
        assert media_index >= 0
        mobile_rules = _css_rule_bodies(model_css[media_index:], ":host")
        assert mobile_rules
        assert any("50%" in rule for rule in mobile_rules)
    description_css = _scoped_css(description)
    media_index = description_css.find("@media (max-width: 720px)")
    assert media_index >= 0
    mobile_rules = _css_rule_bodies(description_css[media_index:], ":host")
    assert mobile_rules
    assert any("100%" in rule and "order: 2" in rule for rule in mobile_rules)
    reset_css = _scoped_css(reset)
    assert "@media (max-width: 720px)" not in reset_css
    assert "100%" not in reset_css


def test_exposure_legend_reuses_every_plotted_actual_and_target_renderer(
    research_inputs,
):
    from bokeh.models import ColumnDataSource, GlyphRenderer

    db, research = research_inputs
    data, _ = _page_data(db, research)
    layout = _build_page(data)
    exposure, legend = _exposure_legend(layout)
    assert [item.label.value for item in legend.items] == ["Actual", "Target"]
    assert legend.click_policy == "none"
    assert legend.location == "top_right"
    assert legend.orientation == "horizontal"

    exposure_renderers = [
        renderer for renderer in exposure.renderers
        if isinstance(renderer, GlyphRenderer)
    ]
    assert len(exposure_renderers) == 2 * len(data.case_ids)
    actual_renderers = [
        renderer for renderer in exposure_renderers
        if str(renderer.name).endswith(" actual exposure")
    ]
    target_renderers = [
        renderer for renderer in exposure_renderers
        if str(renderer.name).endswith(" target exposure")
    ]
    assert len(actual_renderers) == len(data.case_ids)
    assert len(target_renderers) == len(data.case_ids)

    items = {_legend_label(item): item for item in legend.items}
    # Every plotted line is represented once; the legend adds no glyph, source
    # or dummy renderer of its own.
    assert set(items["Actual"].renderers) == set(actual_renderers)
    assert set(items["Target"].renderers) == set(target_renderers)
    assert (
        set(items["Actual"].renderers) | set(items["Target"].renderers)
    ) == set(exposure_renderers)
    assert len(items["Actual"].renderers) == len(actual_renderers)
    assert len(items["Target"].renderers) == len(target_renderers)

    sources = {
        source.name: source
        for source in layout.select({"type": ColumnDataSource})
    }
    assert {renderer.data_source.id for renderer in exposure_renderers} == {
        sources["optimized-series-source"].id
    }

    actual = actual_renderers[0]
    target = target_renderers[0]
    assert actual.glyph.line_color == "#2563eb"
    assert actual.glyph.line_width == 1.8
    assert actual.glyph.line_dash == []
    assert target.glyph.line_color == "#94a3b8"
    assert target.glyph.line_width == 1.2
    assert target.glyph.line_dash == [6]

    initial_label = data.metadata[data.initial_case].label
    initial_actual = next(
        renderer for renderer in actual_renderers
        if renderer.name == f"{initial_label} actual exposure"
    )
    initial_target = next(
        renderer for renderer in target_renderers
        if renderer.name == f"{initial_label} target exposure"
    )
    assert initial_actual.visible and initial_target.visible
    assert all(
        not renderer.visible
        for renderer in exposure_renderers
        if renderer not in (initial_actual, initial_target)
    )

    # The legend is static; strategy switching only moves renderer.visible, so
    # each selectable case's renderers must already be inside the fixed items.
    for item in legend.items:
        assert not item.js_property_callbacks
    assert not legend.js_property_callbacks
    strategy = next(layout.select({"name": "optimized-strategy-select"}))
    callback = strategy.js_property_callbacks["change:value"][0]
    assert not any(value is legend for value in callback.args.values())
    layers = callback.args["layers"]
    assert set(layers) == set(data.case_ids)
    for case_id in data.case_ids:
        renderers = layers[case_id]["exposure"]
        assert renderers
        assert set(renderers) <= set(exposure_renderers)
        case_actual = next(
            renderer for renderer in renderers
            if str(renderer.name).endswith(" actual exposure")
        )
        case_target = next(
            renderer for renderer in renderers
            if str(renderer.name).endswith(" target exposure")
        )
        assert case_actual in items["Actual"].renderers
        assert case_target in items["Target"].renderers


def test_exposure_legend_keeps_target_item_but_omits_unrecorded_target(
    research_inputs,
):
    from bokeh.models import ColumnDataSource, GlyphRenderer

    db, research = research_inputs
    connection = sqlite3.connect(db)
    try:
        connection.execute(
            "UPDATE case_state SET target_exposure = NULL WHERE case_pk = ("
            "SELECT case_pk FROM cases WHERE case_id = ?)",
            ("SPY__FIX60",),
        )
        connection.commit()
    finally:
        connection.close()

    data, _ = _page_data(db, research)
    layout = _build_page(data)
    exposure, legend = _exposure_legend(layout)
    assert [item.label.value for item in legend.items] == ["Actual", "Target"]
    items = {_legend_label(item): item for item in legend.items}

    exposure_renderers = [
        renderer for renderer in exposure.renderers
        if isinstance(renderer, GlyphRenderer)
    ]
    actual_renderers = [
        renderer for renderer in exposure_renderers
        if str(renderer.name).endswith(" actual exposure")
    ]
    target_renderers = [
        renderer for renderer in exposure_renderers
        if str(renderer.name).endswith(" target exposure")
    ]
    assert len(exposure_renderers) == 2 * len(data.case_ids) - 1
    assert len(actual_renderers) == len(data.case_ids)
    assert len(target_renderers) == len(data.case_ids) - 1
    assert set(items["Actual"].renderers) == set(actual_renderers)
    assert set(items["Target"].renderers) == set(target_renderers)
    assert not any(
        renderer.name == "FIX60 target exposure"
        for renderer in target_renderers
    )
    fix60_actual = next(
        renderer for renderer in actual_renderers
        if renderer.name == "FIX60 actual exposure"
    )
    assert fix60_actual in items["Actual"].renderers

    sources = {
        source.name: source
        for source in layout.select({"type": ColumnDataSource})
    }
    series = sources["optimized-series-source"]
    assert "ea__SPY__FIX60" in series.data
    assert "et__SPY__FIX60" not in series.data

    strategy = next(layout.select({"name": "optimized-strategy-select"}))
    callback = strategy.js_property_callbacks["change:value"][0]
    assert not any(value is legend for value in callback.args.values())
    layers = callback.args["layers"]
    assert set(layers) == set(data.case_ids)
    fix60_renderers = layers["SPY__FIX60"]["exposure"]
    assert [renderer.name for renderer in fix60_renderers] == [
        "FIX60 actual exposure"
    ]
    assert fix60_renderers[0] is fix60_actual
    # An absent target is neither drawn as zero nor left in the target swatch.
    assert "et__SPY__FIX60" not in series.data


def test_exposure_legend_omits_target_item_when_no_target_was_recorded(
    research_inputs,
):
    from bokeh.models import ColumnDataSource, GlyphRenderer

    db, research = research_inputs
    connection = sqlite3.connect(db)
    try:
        connection.execute("UPDATE case_state SET target_exposure = NULL")
        connection.commit()
    finally:
        connection.close()

    data, _ = _page_data(db, research)
    layout = _build_page(data)
    exposure, legend = _exposure_legend(layout)
    assert [item.label.value for item in legend.items] == ["Actual"]
    exposure_renderers = [
        renderer for renderer in exposure.renderers
        if isinstance(renderer, GlyphRenderer)
    ]
    actual_renderers = [
        renderer for renderer in exposure_renderers
        if str(renderer.name).endswith(" actual exposure")
    ]
    assert len(exposure_renderers) == len(data.case_ids)
    assert set(legend.items[0].renderers) == set(actual_renderers)
    assert not any(
        str(renderer.name).endswith(" target exposure")
        for renderer in exposure_renderers
    )
    sources = {
        source.name: source
        for source in layout.select({"type": ColumnDataSource})
    }
    series = sources["optimized-series-source"]
    assert any(column.startswith("ea__") for column in series.data)
    assert not any(column.startswith("et__") for column in series.data)


# ---------------------------------------------------------------------------
# Approved primary/compare reporting contracts (static Bokeh models/data)
# ---------------------------------------------------------------------------


def _source_named(layout, name):
    from bokeh.models import ColumnDataSource

    matches = [
        source for source in layout.select({"type": ColumnDataSource})
        if source.name == name
    ]
    assert len(matches) == 1, name
    return matches[0]


def _panel_named(layout, name):
    from bokeh.plotting import figure

    matches = [
        chart for chart in layout.select({"type": type(figure())})
        if chart.name == name
    ]
    assert len(matches) == 1, name
    return matches[0]


def _renderers(panel, prefix):
    from bokeh.models import GlyphRenderer

    return [
        renderer for renderer in panel.references()
        if isinstance(renderer, GlyphRenderer)
        and str(renderer.name or "").startswith(prefix)
    ]


def _hover_for(panel, prefix):
    from bokeh.models import HoverTool

    names = {
        "performance:": "optimized-performance-hover",
        "mdd:": "optimized-mdd-hover",
        "relative:": "optimized-relative-hover",
    }
    matches = [
        tool for tool in panel.tools
        if isinstance(tool, HoverTool) and tool.name == names[prefix]
    ]
    assert len(matches) == 1, prefix
    return matches[0]


def _assert_hover_picker(hover, panel, kind, series_source):
    """The tooltip uses one transparent full-height picker, not line hits."""
    from bokeh.models import GlyphRenderer

    pickers = [
        renderer for renderer in hover.renderers
        if isinstance(renderer, GlyphRenderer)
    ]
    assert len(pickers) == 1
    picker = pickers[0]
    assert len(hover.renderers) == 1 and hover.renderers[0] is picker
    assert picker.name == f"hover-picker:{kind}"
    assert picker.data_source is series_source
    assert picker.visible is True
    left = series_source.data["hover_left"]
    right = series_source.data["hover_right"]
    dates = series_source.data["date"]
    assert len(left) == len(right) == len(dates)
    assert all(start < end for start, end in zip(left, right))
    assert all(end == next_start for end, next_start in zip(right, left[1:]))
    assert all(
        start <= date < end
        for start, date, end in zip(left, dates, right)
    )
    # The picker spans the plot, so it must not influence auto-ranging.
    assert picker not in panel.y_range.renderers
    glyph = picker.glyph
    assert type(glyph).__name__ == "Quad"
    assert glyph.left == "hover_left" and glyph.right == "hover_right"
    assert isinstance(glyph.top, (int, float))
    assert isinstance(glyph.bottom, (int, float))
    assert glyph.top > glyph.bottom
    assert glyph.fill_alpha == 0 and glyph.line_alpha == 0
    assert hover.limit == 1
    assert hover.point_policy == "none"
    assert hover.formatters == {"@date": "datetime"}
    return picker


def _tooltip_fields(tooltips):
    text = " ".join(value for _label, value in tooltips)
    return set(re.findall(r"@\{([^}]+)\}", text))


def _ms(stamp):
    return int(pd.Timestamp(stamp).value // 1_000_000)


def _collapsible_named(layout, name):
    matches = list(layout.select({"name": name}))
    assert len(matches) == 1, name
    return matches[0]


def test_annual_returns_toggle_defaults_to_shown(research_inputs):
    from bokeh.models import CheckboxGroup, CustomJS

    db, research = research_inputs
    data, _ = _page_data(db, research)
    layout = _build_page(data)

    toggle = _collapsible_named(layout, "optimized-toggle-annual")
    assert isinstance(toggle, CheckboxGroup)
    assert toggle.labels == ["Annual Returns · show/hide"]
    assert toggle.active == [0]
    content = _collapsible_named(layout, "optimized-collapsible-annual")
    assert content.visible is True
    annual_table = next(layout.select({"name": "optimized-annual-table"}))
    assert any(model is annual_table for model in content.references())

    callbacks = toggle.js_property_callbacks["change:active"]
    assert len(callbacks) == 1
    assert isinstance(callbacks[0], CustomJS)
    assert callbacks[0].args == {"content": content}
    assert callbacks[0].code == "content.visible = cb_obj.active.length > 0;"
    section = _collapsible_named(layout, "optimized-section-annual")
    assert any(model is content for model in section.references())


def _linebreak_alternative() -> AlternativeChart:
    alternate_frame = pd.DataFrame(
        {
            "line_open": np.linspace(100.0, 110.0, len(DATES)),
            "line_close": np.linspace(100.5, 110.5, len(DATES)),
            "direction": np.ones(len(DATES), dtype=int),
            "line_formed": np.array([True] * len(DATES)),
        },
        index=DATES,
    )
    return AlternativeChart(
        key="LINEBREAK_3", label="3LB LineBreak", unit="USD",
        basis="confirmed close blocks", frame=alternate_frame,
    )


def _alternative_page(db, research, *, initial_case=None):
    metadata = {
        "cases": {
            "SPY__TREND2": {
                "alternative": "LINEBREAK_3", "trade_type": "partial",
            }
        }
    }
    if initial_case is not None:
        metadata["initial_case"] = initial_case
    data, _ = _page_data(
        db,
        research,
        case_metadata=metadata,
        alternatives={"LINEBREAK_3": _linebreak_alternative()},
    )
    return _build_page(data), data


def test_alternative_chart_reuses_primary_fill_rows_with_exact_archived_values(
    research_inputs,
):
    from bokeh.models import GlyphRenderer

    db, research = research_inputs
    layout, data = _alternative_page(db, research)
    fill_source = _source_named(layout, "optimized-fill-source")
    panel = _panel_named(layout, "optimized-panel-alternative-LINEBREAK_3")

    primary_rows = [
        (
            fill_source.data["date"][index],
            fill_source.data["price"][index],
            fill_source.data["kind"][index],
            fill_source.data["side"][index],
        )
        for index, tag in enumerate(fill_source.data["case_glyph"])
        if str(tag).startswith("SPY__TREND2::")
    ]
    assert primary_rows == [
        (_ms(DATES[2]), 100.0, "ADD", "buy"),
        (_ms(DATES[6]), 105.0, "PARTIAL", "sell"),
    ]

    marks = [
        renderer for renderer in panel.references()
        if isinstance(renderer, GlyphRenderer)
        and str(renderer.name or "").startswith(
            "alt-fills:LINEBREAK_3:SPY__TREND2:"
        )
    ]
    assert {renderer.name for renderer in marks} == {
        "alt-fills:LINEBREAK_3:SPY__TREND2:add",
        "alt-fills:LINEBREAK_3:SPY__TREND2:partial",
    }
    assert all(renderer.data_source is fill_source for renderer in marks)
    assert all(renderer.visible for renderer in marks)
    assert all(renderer.glyph.x == "date" for renderer in marks)
    assert all(renderer.glyph.y == "price" for renderer in marks)
    marker = {renderer.name.rsplit(":", 1)[-1]: renderer.glyph for renderer in marks}
    assert marker["add"].marker == "triangle"
    assert marker["add"].size == 9
    assert marker["partial"].marker == "inverted_triangle"
    assert marker["partial"].size == 9

    # BH is a normal selectable case, not excluded from alternative markers.
    # With TREND2 primary its real fills stay hidden because it is not selected.
    non_primary_marks = [
        renderer for renderer in panel.references()
        if isinstance(renderer, GlyphRenderer)
        and str(renderer.name or "").startswith("alt-fills:LINEBREAK_3:SPY__BH:")
    ]
    assert non_primary_marks
    assert not any(renderer.visible for renderer in non_primary_marks)


def test_alternative_chart_shows_actual_bh_fills_when_bh_is_primary(
    research_inputs,
):
    from bokeh.models import GlyphRenderer

    db, research = research_inputs
    layout, data = _alternative_page(db, research, initial_case="BH")
    assert data.initial_case == data.bh_case == "SPY__BH"
    fill_source = _source_named(layout, "optimized-fill-source")
    panel = _panel_named(layout, "optimized-panel-alternative-LINEBREAK_3")

    bh_rows = [
        (
            fill_source.data["date"][index],
            fill_source.data["price"][index],
            fill_source.data["kind"][index],
            fill_source.data["side"][index],
        )
        for index, tag in enumerate(fill_source.data["case_glyph"])
        if str(tag).startswith("SPY__BH::")
    ]
    assert bh_rows == [(_ms(DATES[2]), 100.0, "ADD", "buy")]

    bh_marks = [
        renderer for renderer in panel.references()
        if isinstance(renderer, GlyphRenderer)
        and str(renderer.name or "").startswith("alt-fills:LINEBREAK_3:SPY__BH:")
    ]
    assert {renderer.name for renderer in bh_marks} == {
        "alt-fills:LINEBREAK_3:SPY__BH:add"
    }
    assert all(renderer.visible for renderer in bh_marks)
    assert all(renderer.data_source is fill_source for renderer in bh_marks)
    assert all(renderer.glyph.x == "date" for renderer in bh_marks)
    assert all(renderer.glyph.y == "price" for renderer in bh_marks)

    trend_marks = [
        renderer for renderer in panel.references()
        if isinstance(renderer, GlyphRenderer)
        and str(renderer.name or "").startswith(
            "alt-fills:LINEBREAK_3:SPY__TREND2:"
        )
    ]
    assert trend_marks
    assert not any(renderer.visible for renderer in trend_marks)


def test_primary_and_compare_selects_share_unique_options_and_default_none(
    research_inputs,
):
    from bokeh.models import Select

    db, research = research_inputs
    data, _ = _page_data(db, research)
    layout = _build_page(data)
    strategy = next(layout.select({"name": "optimized-strategy-select"}))
    compare = next(layout.select({"name": "optimized-compare-select"}))
    assert isinstance(strategy, Select) and isinstance(compare, Select)

    strategy_pairs = list(strategy.options)
    compare_pairs = list(compare.options)
    assert compare_pairs[0] == ("", "None")
    assert compare_pairs[1:] == strategy_pairs
    assert compare.value == ""
    expected_ids = [case.case_id for case in data.cases]
    assert [value for value, _label in strategy_pairs] == expected_ids
    assert len(expected_ids) == len(set(expected_ids))
    assert len([value for value, _label in compare_pairs]) == len(compare_pairs)
    assert len(compare.js_property_callbacks["change:value"]) == 1

    controls = _collapsible_named(layout, "optimized-control-row")
    assert [child.name for child in controls.children] == [
        "optimized-strategy-select",
        "optimized-compare-select",
        "optimized-case-description",
    ]


def test_compare_only_updates_series_while_event_and_full_period_keep_contract(
    research_inputs,
):
    db, research = research_inputs
    data, _ = _page_data(db, research)
    layout = _build_page(data)
    strategy = next(layout.select({"name": "optimized-strategy-select"}))
    compare = next(layout.select({"name": "optimized-compare-select"}))
    event_source = _source_named(layout, "optimized-event-source")
    reset = next(layout.select({"name": "optimized-reset-view"}))
    x_range = next(layout.select({"name": "optimized-shared-x-range"}))

    compare_cb = compare.js_property_callbacks["change:value"][0]
    for key in (
        "layers", "xr", "price_panel", "pnl_panel", "exposure_panel",
        "indicator_control", "pnl_note",
    ):
        assert key not in compare_cb.args
    # The description is the one non-series layer a compare change may update:
    # it must describe both selected cases.
    assert "description" in compare_cb.args
    assert "description.text" in compare_cb.code
    assert not any(
        str(getattr(value, "name", "")).startswith(
            ("optimized-collapsible-", "optimized-panel-alternative-")
        )
        for value in compare_cb.args.values()
    )
    assert "strategy.value =" not in compare_cb.code
    assert "strategy.value=" not in compare_cb.code
    assert "applySeries(strategy.value, cb_obj.value)" in compare_cb.code
    assert "legend.text" in compare_cb.code

    zoom_cb = event_source.selected.js_property_callbacks["change:indices"][0]
    assert strategy in zoom_cb.args.values()
    assert compare in zoom_cb.args.values()
    assert "compare.value = \"\"" in zoom_cb.code
    assert "strategy.value" in zoom_cb.code

    summary_cb = _source_named(
        layout, "optimized-summary-source"
    ).selected.js_property_callbacks["change:indices"][0]
    assert compare in summary_cb.args.values()
    assert "compare.value = \"\"" in summary_cb.code

    reset_cb = reset.js_event_callbacks["button_click"][0]
    assert reset_cb.args["xr"] is x_range
    assert (reset_cb.args["full_start"], reset_cb.args["full_end"]) == (
        x_range.start, x_range.end,
    )
    assert strategy not in reset_cb.args.values()
    assert compare not in reset_cb.args.values()
    assert "strategy" not in reset_cb.code and "compare" not in reset_cb.code
    assert reset_cb.code.strip() == "xr.start = full_start; xr.end = full_end;"


def test_performance_and_mdd_show_distinct_primary_compare_and_bh_series(
    research_inputs,
):
    db, research = research_inputs
    data, _ = _page_data(db, research)
    layout = _build_page(data)
    performance = _panel_named(layout, "optimized-panel-performance")
    mdd = _panel_named(layout, "optimized-panel-drawdown")

    performance_lines = _renderers(performance, "performance:")
    mdd_lines = _renderers(mdd, "mdd:")
    assert {renderer.name for renderer in performance_lines} == {
        f"performance:{case_id}" for case_id in data.case_ids
    }
    assert {renderer.name for renderer in mdd_lines} == {
        f"mdd:{case_id}" for case_id in data.case_ids
    }
    assert len({renderer.glyph.y for renderer in performance_lines}) == len(
        data.case_ids
    )
    assert len({renderer.glyph.y for renderer in mdd_lines}) == len(data.case_ids)
    assert all(
        renderer.data_source is _source_named(layout, "optimized-series-source")
        for renderer in [*performance_lines, *mdd_lines]
    )

    primary_id = data.initial_case
    bh_id = data.bh_case
    primary = next(r for r in performance_lines if r.name == f"performance:{primary_id}")
    bh = next(r for r in performance_lines if r.name == f"performance:{bh_id}")
    assert primary.visible is True and bh.visible is True
    assert all(
        renderer.visible is False
        for renderer in performance_lines
        if renderer not in (primary, bh)
    )
    assert all(
        renderer.visible is False
        for renderer in mdd_lines
        if renderer.name not in {f"mdd:{primary_id}", f"mdd:{bh_id}"}
    )
    primary_mdd = next(r for r in mdd_lines if r.name == f"mdd:{primary_id}")
    bh_mdd = next(r for r in mdd_lines if r.name == f"mdd:{bh_id}")
    assert primary_mdd.visible is True and bh_mdd.visible is True
    mdd_areas = {
        str(renderer.name): renderer for renderer in mdd.references()
        if str(getattr(renderer, "name", "")).startswith("mdd-area:")
    }
    assert set(mdd_areas) == {
        f"mdd-area:{case_id}" for case_id in data.case_ids
    }
    assert mdd_areas[f"mdd-area:{primary_id}"].visible is True
    assert mdd_areas[f"mdd-area:{bh_id}"].visible is True
    assert all(
        area.visible is False
        for name, area in mdd_areas.items()
        if name not in {f"mdd-area:{primary_id}", f"mdd-area:{bh_id}"}
    )

    # Per-strategy Performance colours stay distinct; B&H is never recoloured
    # as the primary, and each legend item mirrors its own renderer.
    colors = {renderer.glyph.line_color for renderer in performance_lines}
    assert len(colors) == len(performance_lines)
    legend = _collapsible_named(layout, "optimized-performance-legend")
    items = {_legend_label(item): item for item in legend.items}
    assert set(items) == {
        data.metadata[case_id].label for case_id in data.case_ids
    }
    assert items[data.metadata[primary_id].label].visible is True
    assert items[data.metadata[bh_id].label].visible is True
    assert all(
        item.visible is False
        for label, item in items.items()
        if label not in {
            data.metadata[primary_id].label, data.metadata[bh_id].label,
        }
    )

    mdd_legend = _collapsible_named(layout, "optimized-mdd-legend")
    mdd_items = {_legend_label(item): item for item in mdd_legend.items}
    assert mdd_items[data.metadata[bh_id].label].visible is True
    assert mdd_items[data.metadata[primary_id].label].visible is True
    assert primary_mdd.glyph.line_color != bh_mdd.glyph.line_color
    assert len({renderer.glyph.line_color for renderer in mdd_lines}) == len(
        mdd_lines
    )
    for renderer in mdd_lines:
        case_id = renderer.name.split(":", 1)[1]
        area = next(
            model for model in mdd.references()
            if str(getattr(model, "name", "")) == f"mdd-area:{case_id}"
        )
        assert area.glyph.fill_color == renderer.glyph.line_color

    assert performance.title.text.startswith("Performance")
    assert "Cumulative" not in performance.title.text
    assert "Cumulative" not in mdd.title.text


def test_performance_mdd_relative_hover_snaps_one_trading_date_two_decimals(
    research_inputs,
):
    db, research = research_inputs
    data, _ = _page_data(db, research)
    layout = _build_page(data)
    series_source = _source_named(layout, "optimized-series-source")
    primary_id = data.initial_case
    bh_id = data.bh_case

    for panel_name, prefix, suffix, field_kind, picker_kind in (
        ("optimized-panel-performance", "performance:", " (%)", "perf", "performance"),
        ("optimized-panel-drawdown", "mdd:", " (%)", "mdd", "mdd"),
    ):
        panel = _panel_named(layout, panel_name)
        hover = _hover_for(panel, prefix)
        _assert_hover_picker(hover, panel, picker_kind, series_source)
        assert hover.mode == "vline"
        assert hover.name == (
            "optimized-performance-hover"
            if prefix == "performance:" else "optimized-mdd-hover"
        )
        date_rows = [row for row in hover.tooltips if "@date" in row[1]]
        assert date_rows == [("Date", "@date{%y%m%d}")]
        fields = _tooltip_fields(hover.tooltips)
        lines = _renderers(panel, prefix)
        visible_fields = {
            renderer.glyph.y for renderer in lines if renderer.visible
        }
        assert fields == visible_fields
        assert fields == {
            f"{field_kind}__{primary_id}",
            f"{field_kind}__{bh_id}",
        }
        for label, value in hover.tooltips:
            if "@date" in value:
                continue
            assert label.endswith(suffix)
            assert value.endswith("{+0.00}")
        assert "+0.0000" not in " ".join(value for _l, value in hover.tooltips)
        # Every plotted date is a real shared-axis trading day, so vline snaps
        # to an archived date rather than an interpolated calendar day.
        from backtest_lab.reporting.optimized_full_report import _shared_grid

        assert set(series_source.data["date"]) == {
            _ms(stamp) for stamp in _shared_grid(data)
        }

    relative = _panel_named(layout, "optimized-panel-relative")
    relative_hover = _hover_for(relative, "relative:")
    _assert_hover_picker(
        relative_hover, relative, "relative", series_source
    )
    assert relative_hover.mode == "vline"
    assert [row for row in relative_hover.tooltips if "@date" in row[1]] == [
        ("Date", "@date{%y%m%d}")
    ]
    relative_fields = _tooltip_fields(relative_hover.tooltips)
    assert relative_fields == {f"rel__{primary_id}"}
    for label, value in relative_hover.tooltips:
        if "@date" in value:
            continue
        assert value.endswith("{+0.0000}")
        assert label.endswith(" (index)")


def test_pnl_uses_net_percentage_returns_for_trades_and_months(research_inputs):
    from bokeh.models import HoverTool, GlyphRenderer

    db, research = research_inputs
    analysis = {
        case_id: _synthetic_analysis(case_id)
        for case_id in ("SPY__BH", "SPY__FIX60", "SPY__FIXMATCH_TREND2")
    }
    analysis["SPY__TREND2"] = _synthetic_analysis("SPY__TREND2", trade=True)
    data, _ = _page_data(
        db,
        research,
        analysis=analysis,
        case_metadata={"SPY__TREND2": {"trade_type": "full"}},
    )
    layout = _build_page(data)
    pnl_source = _source_named(layout, "optimized-pnl-source")
    assert "amount" not in pnl_source.data
    assert "return_display" not in pnl_source.data
    assert "pct" in pnl_source.data

    def row(case_id):
        index = pnl_source.data["case"].index(case_id)
        return {key: values[index] for key, values in pnl_source.data.items()}

    trade = row("SPY__TREND2")
    assert trade["basis"] == "trade"
    assert trade["basis_display"] == "Trade net return (%)"
    assert trade["pct"] == pytest.approx(2.5)
    assert trade["date"] == _ms(DATES[6])

    monthly = row("SPY__BH")
    assert monthly["basis"] == "monthly"
    assert monthly["basis_display"] == "Monthly NAV return (%)"
    assert monthly["pct"] == pytest.approx(1.25)
    assert monthly["date"] == _ms(DATES[-1])

    panel = _panel_named(layout, "optimized-panel-pnl")
    assert panel.yaxis.axis_label == "%"
    assert "USD" not in panel.title.text and "$" not in panel.title.text
    bars = [
        renderer for renderer in panel.references()
        if isinstance(renderer, GlyphRenderer) and str(renderer.name).startswith("pnl:")
    ]
    assert bars and all(bar.glyph.top == "pct" for bar in bars)
    trade_bar = next(bar for bar in bars if bar.name == "pnl:SPY__TREND2")
    assert trade_bar.data_source is pnl_source
    hover = next(
        tool for tool in panel.tools
        if isinstance(tool, HoverTool) and trade_bar in tool.renderers
    )
    assert ("Return (%)", "@pct{+0.00}") in hover.tooltips
    assert not any(
        ("0,0.00" in value) or ("$" in value) or ("USD" in value)
        for _label, value in hover.tooltips
    )


def test_series_and_fill_sources_are_shared_without_matched_or_duplicate_series(
    research_inputs,
):
    from bokeh.models import ColumnDataSource, GlyphRenderer

    db, research = research_inputs
    data, _ = _page_data(db, research)
    layout = _build_page(data)
    sources = {
        source.name: source
        for source in layout.select({"type": ColumnDataSource})
    }
    assert set(sources) == {
        "optimized-series-source", "optimized-fill-source",
        "optimized-summary-source", "optimized-annual-source",
        "optimized-ffn-source", "optimized-pnl-source",
        "optimized-event-source", "optimized-regime-source",
    }
    assert not any("compare" in name or "matched" in name for name in sources)

    series = sources["optimized-series-source"]
    assert list(series.data).count("date") == 1
    assert list(series.data).count("price") == 1
    assert len(series.data["date"]) == len(set(series.data["date"]))
    for case_id in data.case_ids:
        assert f"perf__{case_id}" in series.data
        assert f"cum__{case_id}" not in series.data
        assert f"mdd__{case_id}" in series.data
        assert f"rel__{case_id}" in series.data
    assert len([key for key in series.data if key.startswith("perf__")]) == len(
        data.case_ids
    )
    assert len([key for key in series.data if key.startswith("mdd__")]) == len(
        data.case_ids
    )

    fill_source = sources["optimized-fill-source"]
    assert list(fill_source.data).count("date") == 1
    assert len(fill_source.data["date"]) == sum(
        len(frame) for frame in data.fills.values()
    )
    for panel_name, prefix in (
        ("optimized-panel-performance", "performance:"),
        ("optimized-panel-drawdown", "mdd:"),
        ("optimized-panel-relative", "relative:"),
    ):
        panel = _panel_named(layout, panel_name)
        for renderer in _renderers(panel, prefix):
            assert renderer.data_source is series
    for renderer in _renderers(_panel_named(layout, "optimized-panel-price"), "fills:"):
        assert renderer.data_source is fill_source

    strategy_cb = next(
        layout.select({"name": "optimized-strategy-select"})
    ).js_property_callbacks["change:value"][0]
    specs = strategy_cb.args["specs"]
    assert set(specs) == set(data.case_ids)
    assert all("matched" not in spec for spec in specs.values())
    performance = _panel_named(layout, "optimized-panel-performance")
    assert not any(
        renderer.visible
        for renderer in _renderers(performance, "performance:")
        if "FIXMATCH" in str(renderer.name)
    )


def test_private_and_excluded_cases_never_appear_in_any_page_payload(
    research_inputs,
):
    from bokeh.models import CustomJS

    db, research = research_inputs
    data, _ = _page_data(
        db,
        research,
        case_metadata={
            "cases": {
                "SPY__FIX60": {"visibility": "private"},
                "SPY__FIXMATCH_TREND2": {"visibility": "excluded"},
            }
        },
    )
    assert data.case_ids == ["SPY__BH", "SPY__TREND2"]
    layout = _build_page(data)
    tokens = {
        "SPY__FIX60", "SPY__FIXMATCH_TREND2",
        "SPY__CONTRA2", "SPY__FIXMATCH_CONTRA2",
    }

    def strings(value):
        from bokeh.models import ColumnDataSource, Div, Legend, Select

        if isinstance(value, str):
            return [value]
        if isinstance(value, Mapping):
            found = []
            for key, item in value.items():
                found.append(str(key))
                found.extend(strings(item))
            return found
        if isinstance(value, (list, tuple, set)):
            found = []
            for item in value:
                found.extend(strings(item))
            return found
        found = [str(getattr(value, "name", "") or "")]
        if isinstance(value, ColumnDataSource):
            found.extend(str(key) for key in value.data)
            for column in value.data.values():
                found.extend(str(item) for item in column)
        elif isinstance(value, Div):
            found.append(value.text)
        elif isinstance(value, Select):
            found.extend(str(item) for pair in value.options for item in pair)
            found.append(str(value.value))
        elif isinstance(value, Legend):
            found.extend(str(getattr(item.label, "value", item.label)) for item in value.items)
        return found

    payload = []
    for model in layout.references():
        payload.extend(strings(model))
    for callback in layout.select({"type": CustomJS}):
        payload.append(callback.code)
        payload.extend(strings(callback.args))

    for token in tokens:
        assert not any(token in text for text in payload), token
    assert data.excluded
    assert tokens <= set(data.excluded)


# ---------------------------------------------------------------------------
# Approved 2026-12-02 detail UI layout changes (static Bokeh/JS models)
# ---------------------------------------------------------------------------


def test_full_period_joins_actual_fills_legend_row_at_right_edge(research_inputs):
    from bokeh.models import Button, Div, Row

    db, research = research_inputs
    data, _ = _page_data(db, research)
    layout = _build_page(data)

    # The upper control row no longer owns Full period; it is now exactly the
    # two selectors and the shared description.
    controls = next(layout.select({"name": "optimized-control-row"}))
    assert isinstance(controls, Row)
    assert [child.name for child in controls.children] == [
        "optimized-strategy-select",
        "optimized-compare-select",
        "optimized-case-description",
    ]
    assert not any(
        child.name == "optimized-reset-view" for child in controls.children
    )

    legend_row = next(layout.select({"name": "optimized-legend-row"}))
    assert isinstance(legend_row, Row)
    assert legend_row.css_classes == ["opt-legend-row"]
    assert legend_row.align == "center"
    assert legend_row.spacing == 8
    assert [child.name for child in legend_row.children] == [
        "optimized-legend",
        "optimized-reset-view",
    ]
    legend, reset = legend_row.children
    assert isinstance(legend, Div)
    assert isinstance(reset, Button)
    assert reset.label == "Full period"
    assert reset.css_classes == ["opt-period-cell"]
    assert legend.css_classes == ["opt-legend-cell"]
    assert reset.width is not None and reset.width <= 140

    # The legend cell absorbs slack so the fixed-width button stays last at
    # the right edge; the row itself never wraps on desktop.
    legend_flex = _flex_parts(
        _css_rule_bodies(_scoped_css(legend), ":host")[0]
    )
    reset_flex = _flex_parts(
        _css_rule_bodies(_scoped_css(reset), ":host")[0]
    )
    assert legend_flex == (1.0, 1.0, "auto")
    assert reset_flex == (0.0, 0.0, "auto")
    legend_row_css = _scoped_css(legend_row)
    assert "nowrap" in _css_rule_bodies(legend_row_css, ":host")[0]
    media_index = legend_row_css.find("@media (max-width: 720px)")
    assert media_index >= 0 and "gap: 6px" in legend_row_css[media_index:]

    # Actual Fills placement: after the controls and immediately before the
    # price chart, with exactly one legend row and one reset button.
    root = next(layout.select({"name": "optimized-report-page"}))
    names = [str(getattr(child, "name", "") or "") for child in root.children]
    assert names.index("optimized-control-row") + 1 == names.index(
        "optimized-legend-row"
    )
    assert names.index("optimized-legend-row") + 1 == names.index(
        "optimized-panel-price"
    )
    assert len(list(layout.select({"name": "optimized-legend-row"}))) == 1
    assert len(list(layout.select({"name": "optimized-reset-view"}))) == 1

    # Reset state remains the shared full-X restore with no selection or
    # collapse side effects.
    x_range = next(layout.select({"name": "optimized-shared-x-range"}))
    callbacks = reset.js_event_callbacks["button_click"]
    assert len(callbacks) == 1
    reset_cb = callbacks[0]
    assert reset_cb.args["xr"] is x_range
    assert (reset_cb.args["full_start"], reset_cb.args["full_end"]) == (
        x_range.start, x_range.end,
    )
    assert reset_cb.code.strip() == "xr.start = full_start; xr.end = full_end;"
    assert "strategy" not in reset_cb.args and "compare" not in reset_cb.args
    assert "strategy" not in reset_cb.code and "compare" not in reset_cb.code


def test_price_view_shares_indicator_row_with_right_alignment_and_wrap(
    research_inputs,
):
    from bokeh.models import CheckboxGroup, Select, Spacer
    from bokeh.plotting import figure

    db, research = research_inputs
    data, _ = _page_data(db, research)
    layout = _build_page(data)

    # No indicators: a stretch spacer holds the left side so Price view sits
    # at the right edge of the one row below the price chart.
    row_model = next(layout.select({"name": "optimized-price-controls"}))
    assert row_model.css_classes == ["opt-price-controls"]
    assert row_model.align == "center"
    assert row_model.spacing == 10
    assert [child.name for child in row_model.children] == [
        "optimized-price-controls-spacer",
        "optimized-price-view",
    ]
    spacer, price_view = row_model.children
    assert isinstance(spacer, Spacer)
    assert spacer.sizing_mode == "stretch_width"
    assert isinstance(price_view, Select)
    assert price_view.width == 180
    assert price_view.css_classes == ["opt-price-view-cell"]

    root = next(layout.select({"name": "optimized-report-page"}))
    names = [str(getattr(child, "name", "") or "") for child in root.children]
    assert names.index("optimized-price-controls") == names.index(
        "optimized-panel-price"
    ) + 1
    assert names.index("optimized-price-note") == names.index(
        "optimized-price-controls"
    ) + 1
    assert "optimized-indicator-control" not in names

    price_css = _scoped_css(row_model)
    desktop_rules = _css_rule_bodies(price_css, ":host")
    assert desktop_rules and "nowrap" in desktop_rules[0]
    assert "gap" in desktop_rules[0] and "align-items" in desktop_rules[0]
    media_index = price_css.find("@media (max-width: 720px)")
    assert media_index >= 0
    mobile_rules = _css_rule_bodies(price_css[media_index:], ":host")
    assert mobile_rules and "wrap" in mobile_rules[0]
    assert "gap" in mobile_rules[0]

    # The selector remains fixed-width and the existing line/candle callback
    # still drives the shared source-only glyphs.
    view_css = _scoped_css(price_view)
    view_rules = _css_rule_bodies(view_css, ":host")
    assert _flex_parts(view_rules[0]) == (0.0, 0.0, "auto")
    view_media = view_css.find("@media (max-width: 720px)")
    assert view_media >= 0
    assert "margin-left: auto" in view_css[view_media:]
    assert len(price_view.js_property_callbacks["change:value"]) == 1
    view_cb = price_view.js_property_callbacks["change:value"][0]
    assert view_cb.args["line"].name == "SPY close"
    assert view_cb.args["wick"].name == "price-ohlc:wick"
    assert view_cb.args["body"].name == "price-ohlc:body"
    assert 'const candles = cb_obj.value === "candle";' in view_cb.code
    assert len(list(layout.select({"type": type(figure())}))) == 6

    # With indicators, the checkbox control occupies the left side of that
    # same row (immediately left of Price view) and is not a separate section.
    values = pd.Series(np.linspace(100.0, 110.0, len(DATES)), index=DATES)
    indicator_data, _ = _page_data(
        db,
        research,
        indicators={
            "SMA105": IndicatorLine(
                key="SMA105", label="SMA105", unit="USD",
                basis="supplied recorded series", values=values,
            )
        },
    )
    indicator_layout = _build_page(indicator_data)
    indicator_row = next(
        indicator_layout.select({"name": "optimized-price-controls"})
    )
    assert [child.name for child in indicator_row.children] == [
        "optimized-indicator-control",
        "optimized-price-view",
    ]
    indicator_control, indicator_view = indicator_row.children
    assert isinstance(indicator_control, CheckboxGroup)
    assert indicator_control.inline is True
    assert indicator_control.sizing_mode == "stretch_width"
    assert indicator_view is next(
        indicator_layout.select({"name": "optimized-price-view"})
    )
    indicator_root = next(
        indicator_layout.select({"name": "optimized-report-page"})
    )
    indicator_names = [
        str(getattr(child, "name", "") or "")
        for child in indicator_root.children
    ]
    assert "optimized-indicator-control" not in indicator_names
    assert len(indicator_control.js_property_callbacks["change:active"]) == 1
    assert len(indicator_view.js_property_callbacks["change:value"]) == 1


def test_routine_recorded_price_wording_removed_but_missing_warning_kept(
    research_inputs, tmp_path,
):
    from bokeh.models import Div

    db, research = research_inputs
    data, _ = _page_data(db, research)
    layout = _build_page(data)
    note = next(layout.select({"name": "optimized-price-note"}))
    # Recorded OHLC exists: no routine price-basis/fill boilerplate remains.
    assert note.text == ""
    joined = "\n".join(div.text for div in layout.select({"type": Div}))
    for phrase in (
        "recorded input OHLC",
        "Close line and candle share the same rows",
        "recorded asset price basis",
        "yahoo_auto_adjusted_ohlc",
        "Fills are drawn at their recorded fill price",
        "a fill of another asset is never projected onto this pane",
    ):
        assert phrase not in joined

    # Missing recorded OHLC is a real limitation, so its warning survives.
    no_db = tmp_path / "no-ohlc.sqlite"
    _make_run_db(no_db, ohlc=False)
    no_research = tmp_path / "no-ohlc-research"
    no_research.mkdir()
    _write_research(no_research, relative_csv=False)
    missing, _ = _page_data(no_db, no_research)
    missing_layout = _build_page(missing)
    missing_note = next(
        missing_layout.select({"name": "optimized-price-note"})
    )
    assert missing_note.text == (
        "<p>OHLC is not recorded for this asset, so candles are disabled; "
        "no synthetic OHLC is drawn.</p>"
    )
    assert "synthetic OHLC" in missing_note.text
    missing_joined = "\n".join(
        div.text for div in missing_layout.select({"type": Div})
    )
    assert "recorded input OHLC" not in missing_joined
    assert "recorded asset price basis" not in missing_joined
    assert "Fills are drawn at their recorded fill price" not in missing_joined


def test_relative_legend_matches_visible_series_and_updates_dynamically(
    research_inputs,
):
    from bokeh.models import ColumnDataSource, CustomJS

    db, research = research_inputs
    data, _ = _page_data(db, research)
    layout = _build_page(data)
    relative = _panel_named(layout, "optimized-panel-relative")

    assert len(relative.legend) == 1
    legend = relative.legend[0]
    assert legend.name == "optimized-relative-legend"
    assert legend.location == "top_left"
    assert legend.orientation == "horizontal"
    assert legend.click_policy == "none"

    renderers = {
        renderer.name.split(":", 1)[1]: renderer
        for renderer in _renderers(relative, "relative:")
    }
    assert len(renderers) == len(data.case_ids)
    bh_label = data.metadata[data.bh_case].label
    expected_labels = {
        case_id: f"{data.metadata[case_id].label} vs {bh_label}"
        for case_id in renderers
    }
    items = {_legend_label(item): item for item in legend.items}
    # One item per actual relative series; a case without a relative series
    # cannot leave an empty swatch because items are built from renderers.
    assert set(items) == set(expected_labels.values())
    assert len(items) == len(legend.items) == len(renderers)
    for case_id, renderer in renderers.items():
        item = items[expected_labels[case_id]]
        assert list(item.renderers) == [renderer]
        assert item.visible is (case_id == data.initial_case)
    # Initial state is exactly the primary; BH is never added implicitly.
    assert sum(item.visible for item in legend.items) == 1
    primary_item = items[expected_labels[data.initial_case]]
    assert primary_item.visible is True
    assert primary_item.renderers[0].glyph.line_color == (
        renderers[data.initial_case].glyph.line_color
    )
    colors = {renderer.glyph.line_color for renderer in renderers.values()}
    assert len(colors) == len(renderers)

    # The legend adds no data source, glyph, or figure duplication.
    sources = list(layout.select({"type": ColumnDataSource}))
    assert len({model.name for model in sources}) == 8
    assert all(
        model.name != "optimized-relative-source" for model in sources
    )
    assert len(list(layout.select({"type": type(relative)}))) == 6
    series_source = _source_named(layout, "optimized-series-source")
    assert all(
        item.renderers[0].data_source is series_source
        for item in legend.items
    )

    # The existing relative tooltip contract is retained.
    hover = _hover_for(relative, "relative:")
    _assert_hover_picker(hover, relative, "relative", series_source)
    assert hover.mode == "vline"
    assert [row for row in hover.tooltips if "@date" in row[1]] == [
        ("Date", "@date{%y%m%d}")
    ]
    assert _tooltip_fields(hover.tooltips) == {
        f"rel__{data.initial_case}"
    }
    for label, value in hover.tooltips:
        if "@date" in value:
            continue
        assert value.endswith("{+0.0000}")
        assert label.endswith(" (index)")

    # Both selectors update the same LegendItem objects and keep the tooltip
    # rows in the existing relative format. BH is never appended implicitly
    # and primary/compare are de-duplicated.
    strategy = next(layout.select({"name": "optimized-strategy-select"}))
    compare = next(layout.select({"name": "optimized-compare-select"}))
    for callback in (
        strategy.js_property_callbacks["change:value"][0],
        compare.js_property_callbacks["change:value"][0],
    ):
        assert isinstance(callback, CustomJS)
        items_arg = callback.args["relative_legend_items"]
        assert isinstance(items_arg, Mapping)
        assert set(items_arg) == set(renderers)
        assert all(item in legend.items for item in items_arg.values())
        assert "setLegend(relative_legend_items, relativeIds)" in callback.code
        assert (
            "relative_hover.tooltips = tooltipRows("
            "relativeIds, relative_fields, \"+0.0000\", \" (index)\");"
            in callback.code
        )
        assert "const relativeIds = [primary];" in callback.code
        assert (
            "if (compareId && compareId !== primary) "
            "relativeIds.push(compareId);" in callback.code
        )
        assert "bh_id" not in callback.code.split(
            "const relativeIds", 1
        )[1].split(";", 1)[0]


def test_relative_legend_deduplicates_bh_primary_and_no_compare(research_inputs):
    db, research = research_inputs
    data, _ = _page_data(
        db, research, case_metadata={"initial_case": "BH"}
    )
    assert data.initial_case == data.bh_case
    layout = _build_page(data)
    relative = _panel_named(layout, "optimized-panel-relative")
    legend = relative.legend[0]
    items = list(legend.items)
    renderers = {
        renderer.name.split(":", 1)[1]: renderer
        for renderer in _renderers(relative, "relative:")
    }
    labels = [_legend_label(item) for item in items]
    assert len(labels) == len(set(labels)) == len(renderers)
    visible = [item for item in items if item.visible]
    assert len(visible) == 1
    assert visible[0].renderers[0] is renderers[data.bh_case]
    # BH primary: no second BH item and no implicit BH duplicate at runtime.
    compare = next(layout.select({"name": "optimized-compare-select"}))
    assert compare.value == ""
    strategy = next(layout.select({"name": "optimized-strategy-select"}))
    callback = strategy.js_property_callbacks["change:value"][0]
    assert "setLegend(relative_legend_items, relativeIds)" in callback.code
    assert "if (compareId && compareId !== primary)" in callback.code


def test_relative_legend_omits_case_without_a_relative_series(research_inputs):
    from dataclasses import replace

    db, research = research_inputs
    data, _ = _page_data(db, research)
    pruned = replace(
        data,
        relative={
            case_id: frame
            for case_id, frame in data.relative.items()
            if case_id != "SPY__FIX60"
        },
    )
    layout = _build_page(pruned)
    relative = _panel_named(layout, "optimized-panel-relative")
    renderers = _renderers(relative, "relative:")
    legend = relative.legend[0]
    labels = [_legend_label(item) for item in legend.items]
    # A case with no relative series has no renderer and no empty legend
    # swatch; every remaining item still maps to one real plotted line.
    assert "relative:SPY__FIX60" not in {
        renderer.name for renderer in renderers
    }
    assert len(legend.items) == len(renderers)
    assert not any("FIX60" in label for label in labels)
    assert {_legend_label(item) for item in legend.items} == {
        f"{pruned.metadata[renderer.name.split(':', 1)[1]].label} vs "
        f"{pruned.metadata[pruned.bh_case].label}"
        for renderer in renderers
    }


def test_panel_order_places_exposure_under_relative_before_pnl(research_inputs):
    from bokeh.models import CheckboxGroup

    db, research = research_inputs
    data, _ = _page_data(db, research)
    layout = _build_page(data)
    root = next(layout.select({"name": "optimized-report-page"}))
    names = [str(getattr(child, "name", "") or "") for child in root.children]

    def index(name: str) -> int:
        assert names.count(name) == 1, name
        return names.index(name)

    assert index("optimized-section-cumulative") < index(
        "optimized-section-relative"
    )
    assert index("optimized-section-relative") + 1 == index(
        "optimized-section-exposure"
    )
    assert index("optimized-section-exposure") + 1 == index(
        "optimized-section-pnl"
    )
    assert index("optimized-section-pnl") + 1 == index(
        "optimized-section-mdd"
    )
    assert index("optimized-section-mdd") + 1 == index(
        "optimized-section-annual"
    )
    assert index("optimized-section-annual") < index("optimized-ffn-table")
    assert index("optimized-ffn-table") < index("optimized-matrices")
    assert index("optimized-matrices") == len(names) - 1

    # The same order is exact at the top of the page as well.
    assert index("optimized-control-row") + 1 == index(
        "optimized-legend-row"
    )
    assert index("optimized-legend-row") + 1 == index("optimized-panel-price")
    assert index("optimized-panel-price") + 1 == index(
        "optimized-price-controls"
    )
    assert index("optimized-price-controls") + 1 == index(
        "optimized-price-note"
    )
    assert index("optimized-price-note") < index(
        "optimized-section-cumulative"
    )

    # Only Relative starts folded; every other default is unchanged.
    expected = {
        "cumulative": True,
        "relative": False,
        "exposure": True,
        "pnl": True,
        "mdd": True,
        "annual": True,
    }
    for name, expanded in expected.items():
        toggle = next(layout.select({"name": f"optimized-toggle-{name}"}))
        assert isinstance(toggle, CheckboxGroup)
        assert toggle.active == ([0] if expanded else [])
        content = next(
            layout.select({"name": f"optimized-collapsible-{name}"})
        )
        assert content.visible is expanded
