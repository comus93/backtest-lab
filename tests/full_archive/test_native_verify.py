"""Synthetic tests for the independent native v3 verifier.

The fixture is deliberately tiny but keeps the real physical contracts:

* an immutable 0007-style comparator with its dense position/holdings view;
* a v3 candidate with INTEGER case_pk/asset_pk keys, sparse nonzero holdings,
  exception-only valuation override, as-of decision targets and one explicit
  zero release that is reconstructed rather than stored;
* a frozen 0005-style source snapshot, case catalog and performance summary.

No test prints raw rows; assertions inspect only bounded verification results.
"""

from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from backtest_lab.full_archive.native_verify import (
    DENSE_HOLDINGS_EXPECTED,
    _Report,
    _verify_benchmarks,
    indicator_fingerprint,
    verify,
)

CASE_ID = "AAA__TREND"
ASSET = "AAA"


def _quote(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _legacy_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        PRAGMA foreign_keys=ON;
        CREATE TABLE assets(
            asset_id TEXT PRIMARY KEY NOT NULL,
            symbol TEXT NOT NULL, currency TEXT NOT NULL, source TEXT NOT NULL,
            calendar TEXT NOT NULL, price_basis TEXT NOT NULL
        );
        CREATE TABLE case_catalog(
            case_id TEXT PRIMARY KEY NOT NULL,
            strategy_id TEXT NOT NULL, revision TEXT NOT NULL,
            label TEXT, parameters_json TEXT, start_date TEXT, end_date TEXT,
            currency TEXT NOT NULL, asset_id TEXT REFERENCES assets(asset_id),
            benchmark_case_id TEXT, case_kind TEXT, case_index INTEGER
        );
        CREATE TABLE position_weights(
            case_id TEXT NOT NULL REFERENCES case_catalog(case_id),
            timestamp TEXT NOT NULL, equity REAL, cash REAL,
            target_weight REAL, actual_weight REAL, price REAL, quantity REAL,
            PRIMARY KEY(case_id,timestamp)
        );
        CREATE TABLE equity_prestart(
            case_id TEXT PRIMARY KEY NOT NULL REFERENCES case_catalog(case_id),
            timestamp TEXT NOT NULL, equity REAL NOT NULL,
            performance_index REAL NOT NULL, external_flow REAL
        );
        CREATE TABLE equity_flow_index(
            case_id TEXT NOT NULL, timestamp TEXT NOT NULL,
            equity REAL NOT NULL, performance_index REAL NOT NULL,
            external_flow REAL, PRIMARY KEY(case_id,timestamp)
        );
        CREATE VIEW equity_curves AS
            SELECT case_id,timestamp,equity,performance_index,external_flow
            FROM equity_prestart
            UNION ALL
            SELECT p.case_id,p.timestamp,p.equity,
                   a.performance_index*p.equity/a.equity,NULL
            FROM position_weights p JOIN equity_prestart a USING(case_id)
            WHERE NOT EXISTS (SELECT 1 FROM equity_flow_index f WHERE f.case_id=p.case_id)
            UNION ALL
            SELECT case_id,timestamp,equity,performance_index,external_flow
            FROM equity_flow_index;
        CREATE TABLE holdings_single_asset(
            case_id TEXT PRIMARY KEY NOT NULL REFERENCES case_catalog(case_id),
            asset_id TEXT NOT NULL REFERENCES assets(asset_id)
        );
        CREATE TABLE holdings_multi_asset(
            case_id TEXT NOT NULL, timestamp TEXT NOT NULL,
            asset_id TEXT NOT NULL, quantity REAL, market_value REAL,
            actual_weight REAL, target_weight REAL, price REAL,
            PRIMARY KEY(case_id,timestamp,asset_id)
        );
        CREATE VIEW holdings AS
            SELECT p.case_id,p.timestamp,s.asset_id,p.quantity,
                   p.quantity*p.price AS market_value,p.actual_weight,
                   p.target_weight,p.price
            FROM position_weights p JOIN holdings_single_asset s USING(case_id)
            UNION ALL
            SELECT case_id,timestamp,asset_id,quantity,market_value,
                   actual_weight,target_weight,price FROM holdings_multi_asset;
        CREATE TABLE input_prices(
            asset_id TEXT NOT NULL REFERENCES assets(asset_id),
            timestamp TEXT NOT NULL, close REAL NOT NULL,
            open REAL, high REAL, low REAL, volume REAL,
            dividends REAL, stock_splits REAL, capital_gains REAL,
            PRIMARY KEY(asset_id,timestamp)
        );
        CREATE TABLE rebalance_targets(
            case_id TEXT NOT NULL REFERENCES case_catalog(case_id),
            decision_id TEXT NOT NULL, timestamp TEXT NOT NULL,
            prior_ref_close REAL, close REAL, sampled_return REAL,
            previous_target REAL, new_target REAL, pretrade_weight REAL,
            trigger_type TEXT, target_change REAL,
            PRIMARY KEY(case_id,decision_id)
        );
        CREATE TABLE fills(
            case_id TEXT NOT NULL REFERENCES case_catalog(case_id),
            fill_id TEXT NOT NULL, timestamp TEXT NOT NULL,
            asset_id TEXT NOT NULL REFERENCES assets(asset_id),
            side TEXT, quantity REAL, reference_price REAL, fill_price REAL,
            notional REAL, fee REAL, slippage REAL, cost REAL,
            PRIMARY KEY(case_id,fill_id)
        );
        CREATE TABLE performance_metrics(
            case_id TEXT PRIMARY KEY NOT NULL REFERENCES case_catalog(case_id),
            total_return REAL, cagr REAL, max_drawdown REAL, sharpe REAL,
            volatility REAL, calmar REAL, avg_actual_exposure REAL,
            turnover REAL, cost_total REAL, sortino REAL,
            avg_target_exposure REAL, annualized_turnover REAL,
            annualized_turnover_ex_initial REAL, avg_monthly_turnover REAL,
            gross_traded_notional REAL, buy_notional REAL, sell_notional REAL,
            fee_total REAL, slippage_total REAL, initial_trade_notional REAL,
            annualized_cost_drag REAL, cost_bps_of_traded_notional REAL,
            days_at_lower_bound REAL, trade_count INTEGER, buy_count INTEGER,
            sell_count INTEGER, turnover_includes_initial_trade INTEGER
        );
        CREATE TABLE run_metadata(key TEXT PRIMARY KEY, value_json TEXT);
        """
    )


def _legacy(conn: sqlite3.Connection, metrics: dict[str, object], params: dict[str, object]) -> None:
    conn.execute(
        "INSERT INTO assets VALUES(?,?,?,?,?,?)",
        (
            ASSET,
            ASSET,
            "USD",
            "Yahoo Finance via yfinance",
            "US equity regular trading sessions",
            "adjusted OHLC; total-return basis",
        ),
    )
    conn.execute(
        "INSERT INTO case_catalog VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            CASE_ID,
            "gold_trend_research",
            "r01",
            "Trend",
            json.dumps(params),
            "2024-01-02",
            "2024-01-04",
            "USD",
            ASSET,
            None,
            "TREND",
            1,
        ),
    )
    conn.execute(
        "INSERT INTO holdings_single_asset VALUES(?,?)", (CASE_ID, ASSET)
    )
    conn.execute(
        "INSERT INTO equity_prestart VALUES(?,?,?,?,?)",
        (CASE_ID, "2024-01-01", 1_000_000.0, 100.0, None),
    )
    rows = [
        ("2024-01-02", 1_000_000.0, 500_000.0, 0.5, 0.5, 100.0, 5000.0),
        ("2024-01-03", 1_050_000.0, 500_000.0, 0.5, 550_000.0 / 1_050_000.0, 110.0, 5000.0),
        ("2024-01-04", 1_025_000.0, 1_025_000.0, 0.0, 0.0, 105.0, 0.0),
    ]
    conn.executemany(
        "INSERT INTO position_weights VALUES(?,?,?,?,?,?,?,?)",
        [(CASE_ID, *row) for row in rows],
    )
    conn.executemany(
        "INSERT INTO input_prices VALUES(?,?,?,?,?,?,?,?,?,?)",
        [
            (ASSET, "2024-01-02", 100.0, 100.0, 100.0, 100.0, 1_000_000.0, 0.0, 0.0, 0.0),
            (ASSET, "2024-01-03", 110.0, 110.0, 110.0, 110.0, 1_000_000.0, 0.0, 0.0, 0.0),
            (ASSET, "2024-01-04", 105.0, 105.0, 105.0, 105.0, 1_000_000.0, 0.0, 0.0, 0.0),
        ],
    )
    decisions = [
        (
            CASE_ID,
            "D00001",
            "2024-01-02",
            None,
            100.0,
            0.0,
            0.5,
            0.5,
            0.0,
            "initial",
            0.0,
        ),
        (
            CASE_ID,
            "D00002",
            "2024-01-04",
            100.0,
            105.0,
            0.05,
            0.5,
            0.0,
            550_000.0 / 1_025_000.0,
            "monthly",
            -0.5,
        ),
    ]
    conn.executemany(
        "INSERT INTO rebalance_targets VALUES(?,?,?,?,?,?,?,?,?,?,?)", decisions
    )
    fills = [
        (CASE_ID, "F000001", "2024-01-02", ASSET, "buy", 5000.0, 100.0, 100.0, 500_000.0, 0.0, 0.0, 0.0),
        (CASE_ID, "F000002", "2024-01-04", ASSET, "sell", 5000.0, 105.0, 105.0, 525_000.0, 0.0, 0.0, 0.0),
    ]
    conn.executemany("INSERT INTO fills VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", fills)
    columns = [
        "total_return",
        "cagr",
        "max_drawdown",
        "sharpe",
        "volatility",
        "calmar",
        "avg_actual_exposure",
        "turnover",
        "cost_total",
        "sortino",
        "avg_target_exposure",
        "annualized_turnover",
        "annualized_turnover_ex_initial",
        "avg_monthly_turnover",
        "gross_traded_notional",
        "buy_notional",
        "sell_notional",
        "fee_total",
        "slippage_total",
        "initial_trade_notional",
        "annualized_cost_drag",
        "cost_bps_of_traded_notional",
        "days_at_lower_bound",
        "trade_count",
        "buy_count",
        "sell_count",
        "turnover_includes_initial_trade",
    ]
    conn.execute(
        f"INSERT INTO performance_metrics(case_id,{','.join(columns)}) "
        f"VALUES({','.join('?' for _ in range(len(columns) + 1))})",
        (CASE_ID, *[metrics[column] for column in columns]),
    )
    conn.commit()


def _v3_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        PRAGMA foreign_keys=ON;
        PRAGMA user_version=3;
        CREATE TABLE run_metadata(key TEXT PRIMARY KEY, value_json TEXT NOT NULL) WITHOUT ROWID;
        CREATE TABLE cases(
            case_pk INTEGER PRIMARY KEY, case_id TEXT NOT NULL UNIQUE,
            label TEXT NOT NULL, kind TEXT NOT NULL, strategy_id TEXT NOT NULL,
            revision TEXT NOT NULL, parameters_json TEXT NOT NULL,
            start_date TEXT NOT NULL, end_date TEXT NOT NULL CHECK(end_date>=start_date),
            currency TEXT NOT NULL, initial_cash REAL NOT NULL CHECK(initial_cash>0),
            initial_performance REAL NOT NULL CHECK(initial_performance>0),
            metric_basis TEXT NOT NULL, total_return REAL, cagr REAL,
            max_drawdown REAL, sharpe REAL, volatility REAL, calmar REAL,
            avg_exposure REAL, turnover REAL, cost_total REAL,
            metrics_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE assets(
            asset_pk INTEGER PRIMARY KEY, asset_id TEXT NOT NULL UNIQUE,
            asset_key TEXT NOT NULL, symbol TEXT NOT NULL, market TEXT NOT NULL,
            currency TEXT NOT NULL, source TEXT NOT NULL, source_symbol TEXT NOT NULL,
            price_basis TEXT NOT NULL, calendar TEXT,
            UNIQUE(asset_key,source,source_symbol,price_basis)
        );
        CREATE TABLE case_assets(
            case_pk INTEGER NOT NULL, asset_pk INTEGER NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('signal','trade','reference')),
            PRIMARY KEY(case_pk,asset_pk,role),
            FOREIGN KEY(case_pk) REFERENCES cases(case_pk),
            FOREIGN KEY(asset_pk) REFERENCES assets(asset_pk)
        ) WITHOUT ROWID;
        CREATE TABLE input_prices(
            asset_pk INTEGER NOT NULL, timestamp TEXT NOT NULL, close REAL NOT NULL,
            open REAL, high REAL, low REAL, volume REAL, adj_close REAL,
            dividends REAL, stock_splits REAL, capital_gains REAL, extras_json TEXT,
            PRIMARY KEY(asset_pk,timestamp),
            FOREIGN KEY(asset_pk) REFERENCES assets(asset_pk)
        ) WITHOUT ROWID;
        CREATE TABLE case_state(
            case_pk INTEGER NOT NULL, timestamp TEXT NOT NULL,
            is_prestart INTEGER NOT NULL CHECK(is_prestart IN (0,1)),
            nav REAL NOT NULL, cash REAL NOT NULL, performance_index REAL NOT NULL,
            external_flow REAL NOT NULL DEFAULT 0, actual_exposure REAL NOT NULL,
            target_exposure REAL,
            PRIMARY KEY(case_pk,timestamp),
            FOREIGN KEY(case_pk) REFERENCES cases(case_pk)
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
            case_pk INTEGER NOT NULL, decision_id INTEGER NOT NULL,
            timestamp TEXT NOT NULL, decision_type TEXT NOT NULL, reason TEXT,
            target_exposure REAL, details_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY(case_pk,decision_id),
            FOREIGN KEY(case_pk) REFERENCES cases(case_pk)
        ) WITHOUT ROWID;
        CREATE INDEX decisions_case_time ON decisions(case_pk,timestamp,decision_id);
        CREATE TABLE decision_targets(
            case_pk INTEGER NOT NULL, decision_id INTEGER NOT NULL,
            asset_pk INTEGER NOT NULL, target_weight REAL NOT NULL,
            PRIMARY KEY(case_pk,decision_id,asset_pk),
            FOREIGN KEY(case_pk,decision_id) REFERENCES decisions(case_pk,decision_id),
            FOREIGN KEY(asset_pk) REFERENCES assets(asset_pk)
        ) WITHOUT ROWID;
        CREATE TABLE fills(
            case_pk INTEGER NOT NULL, fill_id INTEGER NOT NULL, decision_id INTEGER,
            timestamp TEXT NOT NULL, asset_pk INTEGER NOT NULL, side TEXT NOT NULL
            CHECK(side IN ('buy','sell')), quantity REAL NOT NULL CHECK(quantity>0),
            reference_price REAL NOT NULL, fill_price REAL NOT NULL,
            notional REAL NOT NULL, fee REAL NOT NULL, slippage REAL NOT NULL,
            cost REAL NOT NULL, PRIMARY KEY(case_pk,fill_id),
            FOREIGN KEY(case_pk) REFERENCES cases(case_pk),
            FOREIGN KEY(case_pk,decision_id) REFERENCES decisions(case_pk,decision_id),
            FOREIGN KEY(asset_pk) REFERENCES assets(asset_pk)
        ) WITHOUT ROWID;
        CREATE INDEX fills_case_time ON fills(case_pk,timestamp,fill_id);
        CREATE TABLE case_benchmarks(
            case_pk INTEGER NOT NULL, benchmark_case_pk INTEGER NOT NULL,
            benchmark_type TEXT NOT NULL, is_ex_post INTEGER NOT NULL DEFAULT 0
            CHECK(is_ex_post IN (0,1)), CHECK(case_pk<>benchmark_case_pk),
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
            check_id TEXT PRIMARY KEY, status TEXT NOT NULL
            CHECK(status IN ('pass','fail','not_applicable')),
            expected_json TEXT, actual_json TEXT, evidence TEXT
        ) WITHOUT ROWID;
        """
    )


def _v3(conn: sqlite3.Connection, metrics: dict[str, object], params: dict[str, object]) -> None:
    metadata = {
        "run_key": "gold_trend_research/r01/20261231-0001",
        "strategy_id": "gold_trend_research",
        "revision": "r01",
        "execution_kind": "native",
        "parent_run_key": None,
        "schema_version": 3,
        "contract_version": "2.1",
        "code_sha": "a" * 40,
        "dirty_source_hash": {"native.py": "b" * 64},
        "dependency_versions": {"python": "3.13"},
        "initial_settings": {"initial_cash": 1_000_000.0},
        "input_fingerprint": "c" * 64,
        "source_basis": "0005 frozen source_snapshot",
        "price_basis": "adjusted_close_total_return",
        "calendar": "US equity regular trading sessions",
        "timezone": "America/New_York",
        "fee_slippage_flow_timing": {"flow": "post_trade"},
        "metric_definition": {"return": "daily"},
        "execution_status": "completed",
        "source_run_id": "20261129-0005",
    }
    for key, value in metadata.items():
        conn.execute(
            "INSERT INTO run_metadata VALUES(?,?)", (key, json.dumps(value))
        )
    conn.execute(
        "INSERT INTO cases VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            1,
            CASE_ID,
            "Trend",
            "TREND",
            "gold_trend_research",
            "r01",
            json.dumps(params),
            "2024-01-02",
            "2024-01-04",
            "USD",
            1_000_000.0,
            100.0,
            "daily total return; FFN daily_vol/daily_sharpe",
            metrics["total_return"],
            metrics["cagr"],
            metrics["max_drawdown"],
            metrics["sharpe"],
            metrics["volatility"],
            metrics["calmar"],
            metrics["avg_actual_exposure"],
            metrics["annualized_turnover"],
            metrics["cost_total"],
            json.dumps(
                {
                    "sortino": metrics["sortino"],
                    "avg_target_exposure": metrics["avg_target_exposure"],
                    "annualized_turnover_ex_initial": metrics["annualized_turnover_ex_initial"],
                    "avg_monthly_turnover": metrics["avg_monthly_turnover"],
                    "gross_traded_notional": metrics["gross_traded_notional"],
                    "buy_notional": metrics["buy_notional"],
                    "sell_notional": metrics["sell_notional"],
                    "fee_total": metrics["fee_total"],
                    "slippage_total": metrics["slippage_total"],
                    "initial_trade_notional": metrics["initial_trade_notional"],
                    "annualized_cost_drag": metrics["annualized_cost_drag"],
                    "cost_bps_of_traded_notional": metrics["cost_bps_of_traded_notional"],
                    "days_at_lower_bound": metrics["days_at_lower_bound"],
                    "trade_count": metrics["trade_count"],
                    "buy_count": metrics["buy_count"],
                    "sell_count": metrics["sell_count"],
                    "turnover_includes_initial_trade": metrics["turnover_includes_initial_trade"],
                    "final_equity": metrics["final_equity"],
                    "final_performance": metrics["final_performance"],
                    "decision_count": metrics["decision_count"],
                    "fill_count": metrics["fill_count"],
                    "days_at_upper_bound": metrics["days_at_upper_bound"],
                    "days_at_bound": metrics["days_at_bound"],
                    "pct_days_at_bound": metrics["pct_days_at_bound"],
                }
            ),
        ),
    )
    conn.execute(
        "INSERT INTO assets VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            1,
            ASSET,
            "US:" + ASSET,
            ASSET,
            "US",
            "USD",
            "Yahoo Finance via yfinance",
            ASSET,
            "adjusted OHLC; total-return basis",
            "US equity regular trading sessions",
        ),
    )
    conn.execute("INSERT INTO case_assets VALUES(?,?,?)", (1, 1, "trade"))
    conn.executemany(
        "INSERT INTO input_prices VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (1, "2024-01-02", 100.0, 100.0, 100.0, 100.0, 1_000_000.0, None, 0.0, 0.0, 0.0, None),
            (1, "2024-01-03", 110.0, 110.0, 110.0, 110.0, 1_000_000.0, None, 0.0, 0.0, 0.0, None),
            (1, "2024-01-04", 105.0, 105.0, 105.0, 105.0, 1_000_000.0, None, 0.0, 0.0, 0.0, None),
        ],
    )
    conn.executemany(
        "INSERT INTO case_state VALUES(?,?,?,?,?,?,?,?,?)",
        [
            (1, "2024-01-01", 1, 1_000_000.0, 1_000_000.0, 100.0, 0.0, 0.0, None),
            (1, "2024-01-02", 0, 1_000_000.0, 500_000.0, 100.0, 0.0, 0.5, 0.5),
            (1, "2024-01-03", 0, 1_050_000.0, 500_000.0, 105.0, 0.0, 550_000.0 / 1_050_000.0, 0.5),
            (1, "2024-01-04", 0, 1_025_000.0, 1_025_000.0, 102.5, 0.0, 0.0, 0.0),
        ],
    )
    conn.executemany(
        "INSERT INTO asset_holdings VALUES(?,?,?,?,?,?,?)",
        [
            (1, "2024-01-02", 1, 5000.0, 500_000.0, 0.5, None),
            (1, "2024-01-03", 1, 5000.0, 550_000.0, 550_000.0 / 1_050_000.0, None),
        ],
    )
    conn.executemany(
        "INSERT INTO decisions VALUES(?,?,?,?,?,?,?)",
        [
            (1, 1, "2024-01-02", "initial", None, 0.5,
             json.dumps({"prior_ref_close": None, "sampled_return": 0.0,
                         "previous_target": 0.5, "pretrade_weight": 0.0,
                         "trigger_type": "initial", "target_change": 0.0})),
            (1, 2, "2024-01-04", "monthly", None, 0.0,
             json.dumps({"prior_ref_close": 100.0, "sampled_return": 0.05,
                         "previous_target": 0.5, "pretrade_weight": 550_000.0 / 1_025_000.0,
                         "trigger_type": "monthly", "target_change": -0.5})),
        ],
    )
    conn.executemany(
        "INSERT INTO decision_targets VALUES(?,?,?,?)",
        [(1, 1, 1, 0.5), (1, 2, 1, 0.0)],
    )
    conn.executemany(
        "INSERT INTO fills VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (1, 1, 1, "2024-01-02", 1, "buy", 5000.0, 100.0, 100.0, 500_000.0, 0.0, 0.0, 0.0),
            (1, 2, 2, "2024-01-04", 1, "sell", 5000.0, 105.0, 105.0, 525_000.0, 0.0, 0.0, 0.0),
        ],
    )


def _write_source(source: Path, price_rows: list[tuple[str, float]]) -> Path:
    snapshot = source / "source_snapshot"
    snapshot.mkdir(parents=True)
    price = snapshot / f"{ASSET}.csv"
    with price.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["timestamp", "Capital Gains", "Close", "Dividends", "High", "Low", "Open", "Stock Splits", "Volume"]
        )
        for timestamp, close in price_rows:
            writer.writerow([timestamp, 0.0, close, 0.0, close, close, close, 0.0, 1_000_000.0])
    catalog = source / "case_catalog.csv"
    with catalog.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "case_index",
                "case_id",
                "asset",
                "asset_label",
                "symbol",
                "kind",
                "case_label",
                "fixed_target",
                "base_case_id",
                "match_for",
                "is_calibrated_match",
                "ex_post_full_sample_match",
                "desired_exposure",
                "calibration_target",
                "calibration_achieved",
                "calibration_difference",
                "calibration_achieved_run",
                "achieved_exposure_gap_vs_desired",
            ]
        )
        writer.writerow(
            [
                1,
                CASE_ID,
                ASSET,
                "AAA Asset",
                ASSET,
                "TREND",
                "Trend",
                "",
                "",
                "",
                "False",
                "False",
                "",
                "",
                "",
                "",
                "",
                "",
            ]
        )
    summary = source / "performance_summary.csv"
    fields = [
        "case_index",
        "case_id",
        "asset",
        "asset_label",
        "symbol",
        "kind",
        "strategy",
        "fixed_target",
        "base_case_id",
        "match_for",
        "is_calibrated_match",
        "ex_post_full_sample_match",
        "start_date",
        "end_date",
        "total_return",
        "cagr",
        "volatility",
        "sharpe",
        "sortino",
        "max_drawdown",
        "calmar",
        "avg_actual_exposure",
        "avg_target_exposure",
        "annualized_turnover",
        "annualized_turnover_ex_initial",
        "avg_monthly_turnover",
        "turnover_includes_initial_trade",
        "gross_traded_notional",
        "buy_notional",
        "sell_notional",
        "trade_count",
        "buy_count",
        "sell_count",
        "fee_total",
        "slippage_total",
        "cost_total",
        "initial_trade_notional",
        "annualized_cost_drag",
        "cost_bps_of_traded_notional",
        "days_at_lower_bound",
        "days_at_upper_bound",
        "days_at_bound",
        "pct_days_at_bound",
        "decision_count",
        "fill_count",
        "final_equity",
        "final_performance",
        "desired_exposure",
        "calibration_target",
        "calibration_achieved",
        "calibration_difference",
        "achieved_exposure_gap_vs_desired",
        "calibration_difference_achieved_minus_desired",
        "calibration_achieved_run",
        "calibration_reconciliation_error",
    ]
    row = {
        "case_index": 1,
        "case_id": CASE_ID,
        "asset": ASSET,
        "asset_label": "AAA Asset",
        "symbol": ASSET,
        "kind": "TREND",
        "strategy": "Trend",
        "fixed_target": "",
        "base_case_id": "",
        "match_for": "",
        "is_calibrated_match": "False",
        "ex_post_full_sample_match": "False",
        "start_date": "2024-01-02",
        "end_date": "2024-01-04",
        "total_return": 0.025,
        "cagr": 0.05,
        "volatility": 0.1,
        "sharpe": 0.5,
        "sortino": 0.7,
        "max_drawdown": -0.02,
        "calmar": 0.4,
        "avg_actual_exposure": 0.3412698412698413,
        "avg_target_exposure": 1.0 / 3.0,
        "annualized_turnover": 1.0,
        "annualized_turnover_ex_initial": 0.5,
        "avg_monthly_turnover": 0.5,
        "turnover_includes_initial_trade": "True",
        "gross_traded_notional": 1_025_000.0,
        "buy_notional": 500_000.0,
        "sell_notional": 525_000.0,
        "trade_count": 2,
        "buy_count": 1,
        "sell_count": 1,
        "fee_total": 0.0,
        "slippage_total": 0.0,
        "cost_total": 0.0,
        "initial_trade_notional": 500_000.0,
        "annualized_cost_drag": 0.0,
        "cost_bps_of_traded_notional": 0.0,
        "days_at_lower_bound": 1,
        "days_at_upper_bound": 0,
        "days_at_bound": 1,
        "pct_days_at_bound": 1.0 / 3.0,
        "decision_count": 2,
        "fill_count": 2,
        "final_equity": 1_025_000.0,
        "final_performance": 102.5,
        "desired_exposure": "",
        "calibration_target": "",
        "calibration_achieved": "",
        "calibration_difference": "",
        "achieved_exposure_gap_vs_desired": "",
        "calibration_difference_achieved_minus_desired": "",
        "calibration_achieved_run": "",
        "calibration_reconciliation_error": "",
    }
    with summary.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerow(row)
    return price


def _metrics() -> dict[str, object]:
    return {
        "total_return": 0.025,
        "cagr": 0.05,
        "max_drawdown": -0.02,
        "sharpe": 0.5,
        "volatility": 0.1,
        "calmar": 0.4,
        "avg_actual_exposure": 0.3412698412698413,
        "turnover": 1.0,
        "annualized_turnover": 1.0,
        "cost_total": 0.0,
        "sortino": 0.7,
        "avg_target_exposure": 1.0 / 3.0,
        "annualized_turnover_ex_initial": 0.5,
        "avg_monthly_turnover": 0.5,
        "gross_traded_notional": 1_025_000.0,
        "buy_notional": 500_000.0,
        "sell_notional": 525_000.0,
        "fee_total": 0.0,
        "slippage_total": 0.0,
        "initial_trade_notional": 500_000.0,
        "annualized_cost_drag": 0.0,
        "cost_bps_of_traded_notional": 0.0,
        "days_at_lower_bound": 1,
        "trade_count": 2,
        "buy_count": 1,
        "sell_count": 1,
        "turnover_includes_initial_trade": 1,
        "final_equity": 1_025_000.0,
        "final_performance": 102.5,
        "decision_count": 2,
        "fill_count": 2,
        "days_at_upper_bound": 0,
        "days_at_bound": 1,
        "pct_days_at_bound": 1.0 / 3.0,
    }


def _params() -> dict[str, object]:
    return {
        "case_index": 1,
        "asset": ASSET,
        "asset_label": "AAA Asset",
        "symbol": ASSET,
        "case_label": "Trend",
        "fixed_target": None,
        "base_case_id": None,
        "match_for": None,
        "is_calibrated_match": False,
        "ex_post_full_sample_match": False,
        "desired_exposure": None,
        "calibration_target": None,
        "calibration_achieved": None,
        "calibration_difference": None,
        "calibration_achieved_run": None,
        "achieved_exposure_gap_vs_desired": None,
        "calibration_difference_achieved_minus_desired": None,
        "calibration_reconciliation_error": None,
    }


def _fixture(tmp_path: Path) -> tuple[Path, Path, Path]:
    source = tmp_path / "runs" / "gold_trend_research" / "r01" / "20261129-0005"
    source.mkdir(parents=True)
    _write_source(source, [("2024-01-02", 100.0), ("2024-01-03", 110.0), ("2024-01-04", 105.0)])
    legacy_path = tmp_path / "legacy" / "legacy.sqlite"
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy = sqlite3.connect(legacy_path)
    legacy.execute("PRAGMA foreign_keys=ON")
    _legacy_schema(legacy)
    _legacy(legacy, _metrics(), {**_params(), "kind": "TREND"})
    legacy.close()
    candidate_path = tmp_path / "candidate.sqlite"
    candidate = sqlite3.connect(candidate_path)
    candidate.execute("PRAGMA foreign_keys=ON")
    _v3_schema(candidate)
    _v3(candidate, _metrics(), _params())
    price = source / "source_snapshot" / f"{ASSET}.csv"
    candidate.execute(
        "INSERT INTO source_files VALUES(?,?,?,?,?,?,?)",
        (
            "price:" + ASSET,
            str(price),
            "input_price",
            _sha(price),
            price.stat().st_size,
            3,
            json.dumps({}),
        ),
    )
    candidate.commit()
    candidate.close()
    return candidate_path, source, legacy_path


def _call(candidate: Path, source: Path, legacy: Path, **kwargs):
    options = {
        "source_0005": source,
        "comparator_0007": legacy,
        "expected_counts": {
            "cases": 1,
            "assets": 1,
            "case_assets": 1,
            "case_benchmarks": 0,
            "input_prices": 3,
            "case_state": 4,
            "decisions": 2,
            "decision_targets": 2,
            "fills": 2,
            "source_files": 1,
        },
        "expected_dense_holdings": 3,
        "run_benchmarks": False,
        "run_backup": False,
        "run_stale_audit": False,
    }
    options.update(kwargs)
    return verify(candidate, **options)


def test_matching_v3_fixture_passes_with_sparse_zero_restoration(tmp_path: Path) -> None:
    candidate, source, legacy = _fixture(tmp_path)
    result = _call(candidate, source, legacy)
    assert result["status"] == "pass", result["failed_checks"]
    reconstruction = result["counts"]["holdings_reconstruction"]
    assert reconstruction["sparse_rows"] == 2
    assert reconstruction["zero_rows_restored"] == 1
    assert reconstruction["dense_reconstructed"] == 3
    assert reconstruction["zero_quantity_rows"] == 0
    assert reconstruction["override_rows"] == 0
    assert result["opt_status"]["opt02"]["status"] == "pass"
    assert result["opt_status"]["opt03"]["status"] == "pass"
    assert result["opt_status"]["opt06"]["status"] == "pass"


def test_abs_rel_tolerance_is_one_e_minus_nine(tmp_path: Path) -> None:
    candidate, source, legacy = _fixture(tmp_path)
    with sqlite3.connect(candidate) as conn:
        conn.execute("UPDATE cases SET cagr = cagr + 5e-10")
    accepted = _call(candidate, source, legacy)
    assert accepted["status"] == "pass", accepted["failed_checks"]
    with sqlite3.connect(candidate) as conn:
        conn.execute("UPDATE cases SET cagr = 0.05 + 2e-9")
    rejected = _call(candidate, source, legacy)
    assert rejected["status"] == "fail"


def test_fill_mismatch_is_bounded_not_raw(tmp_path: Path) -> None:
    candidate, source, legacy = _fixture(tmp_path)
    with sqlite3.connect(candidate) as conn:
        conn.execute("UPDATE fills SET fee = 1.0 WHERE fill_id = 1")
    result = _call(candidate, source, legacy)
    assert result["status"] == "fail"
    fills_checks = [check for check in result["checks"] if check["check_id"] == "fills"]
    assert fills_checks and fills_checks[0]["status"] == "fail"
    samples = fills_checks[0]["actual"]["samples"]
    assert 0 < len(samples) <= 8
    assert all(len(json.dumps(sample)) < 2_000 for sample in samples)


def test_zero_quantity_holding_is_rejected(tmp_path: Path) -> None:
    candidate, source, legacy = _fixture(tmp_path)
    with sqlite3.connect(candidate) as conn:
        conn.execute(
            "INSERT INTO asset_holdings VALUES(?,?,?,?,?,?,?)",
            (1, "2024-01-04", 1, 1e-12, 0.0, 0.0, None),
        )
    result = _call(candidate, source, legacy)
    assert result["status"] == "fail"
    assert any(
        check["check_id"] == "opt06_sparse_completeness" and check["status"] == "fail"
        for check in result["checks"]
    )


def test_override_is_exception_only(tmp_path: Path) -> None:
    candidate, source, legacy = _fixture(tmp_path)
    with sqlite3.connect(candidate) as conn:
        conn.execute(
            "UPDATE asset_holdings SET valuation_price_override = 100.0 "
            "WHERE timestamp = '2024-01-02'"
        )
    result = _call(candidate, source, legacy)
    assert result["status"] == "fail"
    assert any(
        check["check_id"] == "opt02_override_count" and check["status"] == "fail"
        for check in result["checks"]
    )


def test_view_and_foreign_key_are_rejected(tmp_path: Path) -> None:
    candidate, source, legacy = _fixture(tmp_path)
    with sqlite3.connect(candidate) as conn:
        conn.execute("CREATE VIEW legacy_holdings AS SELECT * FROM asset_holdings")
    result = _call(candidate, source, legacy)
    assert result["status"] == "fail"
    assert any(check["check_id"] == "schema_zero_views" for check in result["checks"])


def test_missing_metadata_key_is_rejected(tmp_path: Path) -> None:
    candidate, source, legacy = _fixture(tmp_path)
    with sqlite3.connect(candidate) as conn:
        conn.execute("DELETE FROM run_metadata WHERE key='code_sha'")
    result = _call(candidate, source, legacy)
    assert result["status"] == "fail"
    assert any(
        check["check_id"] == "run_metadata_contract" and check["status"] == "fail"
        for check in result["checks"]
    )


def test_opt07_fingerprint_fixture_dimensions() -> None:
    base = {
        "input_hash": "a" * 64,
        "price_basis": "adjusted_close_total_return",
        "parameters": {"period": 14},
        "algorithm_version": "psar_v1",
        "warmup_start": "2007-01-03",
        "calculation_start": "2008-01-02",
        "calculation_end": "2026-11-20",
    }
    fingerprint = indicator_fingerprint(**base)
    assert indicator_fingerprint(**base) == fingerprint
    for field, value in (
        ("input_hash", "b" * 64),
        ("price_basis", "close"),
        ("parameters", {"period": 20}),
        ("algorithm_version", "psar_v2"),
        ("warmup_start", "2006-12-01"),
        ("calculation_start", "2007-12-31"),
        ("calculation_end", "2026-11-19"),
    ):
        changed = dict(base)
        changed[field] = value
        assert indicator_fingerprint(**changed) != fingerprint


def test_stale_gate_rejects_eager_legacy_package_import(tmp_path: Path) -> None:
    candidate, source, legacy = _fixture(tmp_path)
    repo = tmp_path / "repo"
    package = repo / "src" / "backtest_lab" / "full_archive"
    package.mkdir(parents=True)
    (repo / "src" / "backtest_lab" / "__init__.py").write_text("", encoding="utf-8")
    (package / "__init__.py").write_text(
        "from .migrate import build_archive\n", encoding="utf-8"
    )
    (package / "native.py").write_text("", encoding="utf-8")
    (package / "native_pipeline.py").write_text(
        "from .native import RunWriter\n", encoding="utf-8"
    )
    (package / "migrate.py").write_text("def build_archive():\n    return None\n", encoding="utf-8")
    result = _call(candidate, source, legacy, run_stale_audit=True, repo_root=repo)
    assert result["status"] == "fail"
    assert any(
        check["check_id"] == "stale_package_init" and check["status"] == "fail"
        for check in result["checks"]
    )


def _benchmark_conn(edges: list[tuple[int, int, str, int]]) -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE case_benchmarks(case_pk INTEGER, benchmark_case_pk INTEGER, "
        "benchmark_type TEXT, is_ex_post INTEGER)"
    )
    conn.executemany(
        "INSERT INTO case_benchmarks VALUES(?,?,?,?)",
        edges,
    )
    return conn


def test_case_benchmark_edges_are_base_to_matched_and_bh() -> None:
    old_cases = {
        "AAA__BH": {"_params": {"kind": "BH", "symbol": "AAA"}},
        "AAA__TREND": {
            "_params": {"kind": "TREND", "symbol": "AAA"},
            "benchmark_case_id": None,
        },
        "AAA__FIXMATCH_TREND": {
            "_params": {
                "kind": "FIX",
                "symbol": "AAA",
                "ex_post_full_sample_match": 1,
            },
            "benchmark_case_id": "AAA__TREND",
        },
    }
    v3_cases = {
        "AAA__BH": {"kind": "BH"},
        "AAA__TREND": {"kind": "TREND"},
        "AAA__FIXMATCH_TREND": {"kind": "FIX"},
    }
    case_pk_to_id = {"1": "AAA__BH", "2": "AAA__TREND", "3": "AAA__FIXMATCH_TREND"}
    conn = _benchmark_conn(
        [
            (2, 1, "buy_and_hold", 0),
            (3, 1, "buy_and_hold", 0),
            (2, 3, "matched_exposure", 1),
        ]
    )
    report = _Report()
    _verify_benchmarks(
        report,
        conn,
        old_cases,
        v3_cases,
        case_pk_to_id,
        max_samples=5,
    )
    check = next(item for item in report.checks if item["check_id"] == "case_benchmarks")
    assert check["status"] == "pass", check
    assert v3_cases["AAA__FIXMATCH_TREND"]["_benchmarks"][0]["benchmark_case_id"] == "AAA__TREND"

    reversed_conn = _benchmark_conn(
        [
            (2, 1, "buy_and_hold", 0),
            (3, 1, "buy_and_hold", 0),
            (3, 2, "matched_exposure", 1),
        ]
    )
    reversed_report = _Report()
    _verify_benchmarks(
        reversed_report,
        reversed_conn,
        old_cases,
        {"AAA__BH": {"kind": "BH"}, "AAA__TREND": {"kind": "TREND"}, "AAA__FIXMATCH_TREND": {"kind": "FIX"}},
        case_pk_to_id,
        max_samples=5,
    )
    reversed_check = next(
        item for item in reversed_report.checks if item["check_id"] == "case_benchmarks"
    )
    assert reversed_check["status"] == "fail"
