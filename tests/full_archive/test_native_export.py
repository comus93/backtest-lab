"""Contract and parity tests for the canonical v3 native research exporter.

The fixtures are synthetic canonical Run archives (INTEGER PK/FK, sparse
holdings, exception-only valuation override).  No historical Run CSV is read
or copied.  Parity checks run the same frozen ``concept_analysis`` definitions
on equivalent frames and compare parsed values, not raw historical output.
"""

from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from backtest_lab.full_archive import native_export
from backtest_lab.full_archive.native_export import (
    ANNUAL_HEADER,
    COMPARISON_HEADER,
    EXPOSURE_CAPTURE_HEADER,
    EXPOSURE_COVARIANCE_HEADER,
    FILLS_BY_RETURN_SIGN_HEADER,
    SEGMENT_HEADER,
    SUMMARY_HEADER,
    YEARLY_PERFORMANCE_HEADER,
    NativeExportError,
    export_native_research,
)
from backtest_lab.strategies.gold_trend_research import concept_analysis

RUN_DDL = """
PRAGMA foreign_keys=ON;
PRAGMA user_version={version};
CREATE TABLE run_metadata(
    key TEXT PRIMARY KEY, value_json TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE cases(
    case_pk INTEGER PRIMARY KEY, case_id TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL, kind TEXT NOT NULL,
    strategy_id TEXT NOT NULL, revision TEXT NOT NULL,
    parameters_json TEXT NOT NULL,
    start_date TEXT NOT NULL, end_date TEXT NOT NULL CHECK(end_date>=start_date),
    currency TEXT NOT NULL, initial_cash REAL NOT NULL CHECK(initial_cash>0),
    initial_performance REAL NOT NULL CHECK(initial_performance>0),
    metric_basis TEXT NOT NULL, total_return REAL, cagr REAL, max_drawdown REAL,
    sharpe REAL, volatility REAL, calmar REAL, avg_exposure REAL, turnover REAL,
    cost_total REAL, metrics_json TEXT NOT NULL DEFAULT '{{}}'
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
    PRIMARY KEY(asset_pk,timestamp), FOREIGN KEY(asset_pk) REFERENCES assets(asset_pk)
) WITHOUT ROWID;
CREATE TABLE case_state(
    case_pk INTEGER NOT NULL, timestamp TEXT NOT NULL,
    is_prestart INTEGER NOT NULL CHECK(is_prestart IN (0,1)),
    nav REAL NOT NULL, cash REAL NOT NULL, performance_index REAL NOT NULL,
    external_flow REAL NOT NULL DEFAULT 0, actual_exposure REAL NOT NULL,
    target_exposure REAL,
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
    case_pk INTEGER NOT NULL, decision_id INTEGER NOT NULL,
    timestamp TEXT NOT NULL, decision_type TEXT NOT NULL, reason TEXT,
    target_exposure REAL, details_json TEXT NOT NULL DEFAULT '{{}}',
    PRIMARY KEY(case_pk,decision_id), FOREIGN KEY(case_pk) REFERENCES cases(case_pk)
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
    case_pk INTEGER NOT NULL, benchmark_case_pk INTEGER NOT NULL,
    benchmark_type TEXT NOT NULL,
    is_ex_post INTEGER NOT NULL DEFAULT 0 CHECK(is_ex_post IN (0,1)),
    CHECK(case_pk<>benchmark_case_pk),
    PRIMARY KEY(case_pk,benchmark_case_pk,benchmark_type),
    FOREIGN KEY(case_pk) REFERENCES cases(case_pk),
    FOREIGN KEY(benchmark_case_pk) REFERENCES cases(case_pk)
) WITHOUT ROWID;
CREATE TABLE source_files(
    source_id TEXT PRIMARY KEY, locator TEXT NOT NULL, role TEXT NOT NULL,
    sha256 TEXT, bytes INTEGER CHECK(bytes>=0), rows INTEGER CHECK(rows>=0),
    details_json TEXT NOT NULL DEFAULT '{{}}'
) WITHOUT ROWID;
CREATE TABLE verification(
    check_id TEXT PRIMARY KEY, status TEXT NOT NULL
    CHECK(status IN ('pass','fail','not_applicable')),
    expected_json TEXT, actual_json TEXT, evidence TEXT
) WITHOUT ROWID;
"""

TRADING_DATES = ("2020-01-02", "2020-12-31", "2021-01-04", "2021-12-31")
PRESTART = "2019-12-31"
INPUT_CLOSES = {
    "2020-01-02": 100.0,
    "2020-12-31": 110.0,
    "2021-01-04": 111.0,
    "2021-12-31": 120.0,
}

CASE_SPECS = (
    # case_id, label, kind, params, metrics, navs, exposures, targets, override
    (
        "SPY__BH",
        "Buy & Hold",
        "BH",
        {"case_index": 0, "asset_label": "S&P 500"},
        {"sortino": 0.8, "custom_metric": {"unit": "ratio", "value": 1}},
        (999850.0, 1070000.0, 1065000.0, 1180000.0),
        (1.0, 1.0, 1.0, 1.0),
        (1.0, 1.0, 1.0, 1.0),
        {"2020-12-31": 112.0},
    ),
    (
        "SPY__TREND2",
        "Trend 2.0",
        "TREND2",
        {"case_index": 1},
        {"sortino": 1.2, "avg_monthly_turnover": 0.02},
        (999850.0, 1000000.0, 1050000.0, 1020000.0),
        (1.0, 0.0, 0.5, 0.0),
        (1.0, 0.0, 0.5, 0.0),
        {},
    ),
    (
        "SPY__TREND25",
        "Trend 2.5",
        "TREND25",
        {"case_index": 2},
        {},
        (999850.0, 1010000.0, 1030000.0, 1040000.0),
        (1.0, 1.0, 1.0, 1.0),
        (1.0, 1.0, 1.0, 1.0),
        {},
    ),
    (
        "SPY__CONTRA2",
        "Contra 2.0",
        "CONTRA2",
        {"case_index": 3},
        {},
        (999850.0, 990000.0, 1010000.0, 1005000.0),
        (1.0, 1.0, 1.0, 1.0),
        (1.0, 1.0, 1.0, 1.0),
        {},
    ),
    (
        "SPY__FIX80",
        "Fixed 80/20",
        "FIX",
        {"case_index": 4, "fixed_target": 0.8},
        {},
        (999850.0, 1060000.0, 1062000.0, 1150000.0),
        (0.8, 0.8, 0.8, 0.8),
        (0.8, 0.8, 0.8, 0.8),
        {},
    ),
    (
        "SPY__FIXMATCH_TREND2",
        "Fixed Match Trend 2.0",
        "FIX",
        {
            "case_index": 5,
            "fixed_target": 0.7,
        },
        {},
        (999850.0, 1005000.0, 1040000.0, 1030000.0),
        (0.7, 0.7, 0.7, 0.7),
        (0.7, 0.7, 0.7, 0.7),
        {},
    ),
    (
        "SPY__FIXMATCH_TREND25",
        "Fixed Match Trend 2.5",
        "FIX",
        {
            "case_index": 6,
            "fixed_target": 0.75,
        },
        {},
        (999850.0, 1004000.0, 1035000.0, 1025000.0),
        (0.75, 0.75, 0.75, 0.75),
        (0.75, 0.75, 0.75, 0.75),
        {},
    ),
    (
        "SPY__FIXMATCH_CONTRA2",
        "Fixed Match Contra 2.0",
        "FIX",
        {
            "case_index": 7,
            "fixed_target": 0.65,
        },
        {},
        (999850.0, 1002000.0, 1020000.0, 1010000.0),
        (0.65, 0.65, 0.65, 0.65),
        (0.65, 0.65, 0.65, 0.65),
        {},
    ),
)


def _build_fixture(tmp_path: Path, *, version: int = 3, omit_table: str | None = None) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "research.sqlite"
    connection = sqlite3.connect(db_path)
    connection.executescript(RUN_DDL.format(version=version))
    if omit_table is not None:
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute(f"DROP TABLE {omit_table}")
        connection.commit()
        connection.close()
        return db_path

    connection.execute(
        "INSERT INTO assets VALUES(1,?,?,?,?,?,?,?,?,?)",
        ("SPY", "US:SPY", "SPY", "US", "USD", "snapshot", "SPY", "close", "NYSE"),
    )
    for index, spec in enumerate(CASE_SPECS, start=1):
        case_id, label, kind, params, metrics, navs, exposures, targets, _override = spec
        connection.execute(
            "INSERT INTO cases(case_pk,case_id,label,kind,strategy_id,revision,"
            "parameters_json,start_date,end_date,currency,initial_cash,"
            "initial_performance,metric_basis,total_return,cagr,max_drawdown,"
            "sharpe,volatility,calmar,avg_exposure,turnover,cost_total,metrics_json)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                index,
                case_id,
                label,
                kind,
                "gold_trend_research",
                "r01",
                json.dumps(params).replace("NaN", "null"),
                "2020-01-02",
                "2021-12-31",
                "USD",
                1_000_000.0,
                100.0,
                "daily_total_return",
                navs[-1] / 1_000_000.0 - 1.0,
                0.05 + index * 0.001,
                -0.10 - index * 0.001,
                0.5 + index * 0.01,
                0.2,
                0.6,
                float(np.mean(exposures)),
                0.25,
                150.0 + index,
                json.dumps(metrics).replace("NaN", "null"),
            ),
        )
        connection.execute(
            "INSERT INTO case_assets VALUES(? ,1, 'trade')", (index,)
        )
    for timestamp, close in INPUT_CLOSES.items():
        connection.execute(
            "INSERT INTO input_prices(asset_pk,timestamp,close) VALUES(1,?,?)",
            (timestamp, close),
        )
    for index, spec in enumerate(CASE_SPECS, start=1):
        _case_id, _label, _kind, params, _metrics, navs, exposures, targets, override = spec
        performance = [100.0] + [100.0 * nav / 1_000_000.0 for nav in navs]
        connection.execute(
            "INSERT INTO case_state VALUES(?,?,?,?,?,?,?,?,?)",
            (index, PRESTART, 1, 1_000_000.0, 1_000_000.0, 100.0, 0.0, 0.0, None),
        )
        for offset, timestamp in enumerate(TRADING_DATES):
            connection.execute(
                "INSERT INTO case_state VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    index,
                    timestamp,
                    0,
                    navs[offset],
                    navs[offset] * (1.0 - exposures[offset]),
                    performance[offset + 1],
                    0.0,
                    exposures[offset],
                    targets[offset],
                ),
            )
            weight = exposures[offset]
            if weight:
                price = override.get(timestamp, INPUT_CLOSES[timestamp])
                quantity = navs[offset] * weight / price
                connection.execute(
                    "INSERT INTO asset_holdings VALUES(?,?,?,?,?,?,?)",
                    (
                        index,
                        timestamp,
                        1,
                        quantity,
                        navs[offset] * weight,
                        weight,
                        override.get(timestamp),
                    ),
                )
            decision_id = offset + 1
            sampled = (
                0.0
                if offset == 0
                else INPUT_CLOSES[timestamp] / INPUT_CLOSES[TRADING_DATES[offset - 1]] - 1.0
            )
            connection.execute(
                "INSERT INTO decisions VALUES(?,?,?,?,?,?,?)",
                (
                    index,
                    decision_id,
                    timestamp,
                    "rebalance",
                    None,
                    targets[offset],
                    json.dumps({"sampled_return": sampled}),
                ),
            )
            connection.execute(
                "INSERT INTO decision_targets VALUES(?,?,?,?)",
                (index, decision_id, 1, targets[offset]),
            )
        first_price = INPUT_CLOSES[TRADING_DATES[0]]
        quantity = 999850.0 / first_price
        notional = quantity * first_price
        fee = notional * 0.00015
        slippage = notional * 0.00035
        connection.execute(
            "INSERT INTO fills VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                index,
                1,
                1,
                TRADING_DATES[0],
                1,
                "buy",
                quantity,
                first_price,
                first_price,
                notional,
                fee,
                slippage,
                fee + slippage,
            ),
        )
        if index == 2:
            sell_notional = 500_000.0
            connection.execute(
                "INSERT INTO fills VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    index,
                    2,
                    2,
                    TRADING_DATES[1],
                    1,
                    "sell",
                    sell_notional / INPUT_CLOSES[TRADING_DATES[1]],
                    INPUT_CLOSES[TRADING_DATES[1]],
                    INPUT_CLOSES[TRADING_DATES[1]],
                    sell_notional,
                    75.0,
                    175.0,
                    250.0,
                ),
            )
            connection.execute(
                "INSERT INTO fills VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    index,
                    3,
                    3,
                    TRADING_DATES[2],
                    1,
                    "buy",
                    400.0,
                    INPUT_CLOSES[TRADING_DATES[2]],
                    INPUT_CLOSES[TRADING_DATES[2]],
                    44400.0,
                    6.66,
                    15.54,
                    22.2,
                ),
            )
        if index != 1:
            connection.execute(
                "INSERT INTO case_benchmarks VALUES(?,?,?,?)",
                (index, 1, "BH", 0),
            )
        match_base = {6: 2, 7: 3, 8: 4}.get(index)
        if match_base is not None:
            # Pipeline orientation: base case is case_pk, FIXMATCH control is
            # benchmark_case_pk, with the ex-post match marker set.
            connection.execute(
                "INSERT INTO case_benchmarks VALUES(?,?,?,?)",
                (match_base, index, "matched_exposure", 1),
            )
    connection.commit()
    connection.close()
    return db_path


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def _header(path: Path) -> tuple[str, ...]:
    with path.open(newline="", encoding="utf-8") as handle:
        return tuple(next(csv.reader(handle)))


def _file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _expected_frames(db_path: Path) -> dict[str, pd.DataFrame]:
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    cases = {
        int(row["case_pk"]): dict(row)
        for row in connection.execute("SELECT * FROM cases")
    }
    match_edges = {
        int(row["benchmark_case_pk"]): int(row["case_pk"])
        for row in connection.execute(
            "SELECT case_pk, benchmark_case_pk FROM case_benchmarks "
            "WHERE is_ex_post=1"
        )
    }
    summary_records: list[dict[str, object]] = []
    output_records: dict[int, list[dict[str, object]]] = {}
    decision_records: list[dict[str, object]] = []
    fill_records: list[dict[str, object]] = []
    for case_pk, case in cases.items():
        parameters = json.loads(case["parameters_json"] or "{}")
        base = parameters.get("base_case_id")
        match_for = parameters.get("match_for")
        if not match_for and base:
            match_for = base.rsplit("__", 1)[-1]
        if not match_for:
            edge_base = cases.get(match_edges.get(case_pk))
            if edge_base is not None:
                match_for = edge_base["kind"]
        summary_records.append(
            {
                "case_id": case["case_id"],
                "asset": "SPY",
                "kind": case["kind"],
                "cagr": case["cagr"],
                "max_drawdown": case["max_drawdown"],
                "sharpe": case["sharpe"],
                "avg_actual_exposure": case["avg_exposure"],
                "fixed_target": parameters.get("fixed_target"),
                "match_for": match_for,
            }
        )
        for row in connection.execute(
            "SELECT s.timestamp, s.actual_exposure, h.actual_weight, "
            "COALESCE(h.valuation_price_override, p.close) AS price "
            "FROM case_state AS s "
            "LEFT JOIN asset_holdings AS h ON h.case_pk=s.case_pk "
            "AND h.timestamp=s.timestamp AND h.asset_pk=1 "
            "LEFT JOIN input_prices AS p ON p.asset_pk=1 AND p.timestamp=s.timestamp "
            "WHERE s.case_pk=? AND s.is_prestart=0 ORDER BY s.timestamp",
            (case_pk,),
        ):
            output_records.setdefault(case_pk, []).append(
                {
                    "case_id": case["case_id"],
                    "timestamp": row["timestamp"],
                    "price": float(row["price"]),
                    "actual_weight": float(row["actual_weight"] or 0.0),
                }
            )
        for row in connection.execute(
            "SELECT d.timestamp, d.details_json FROM decisions d "
            "WHERE d.case_pk=? ORDER BY d.timestamp, d.decision_id",
            (case_pk,),
        ):
            details = json.loads(row["details_json"] or "{}")
            decision_records.append(
                {
                    "case_id": case["case_id"],
                    "timestamp": row["timestamp"],
                    "sampled_return": details.get("sampled_return"),
                }
            )
        for row in connection.execute(
            "SELECT timestamp, side, notional FROM fills "
            "WHERE case_pk=? ORDER BY timestamp, fill_id",
            (case_pk,),
        ):
            fill_records.append(
                {
                    "case_id": case["case_id"],
                    "timestamp": row["timestamp"],
                    "side": row["side"],
                    "notional": row["notional"],
                }
            )
    connection.close()
    summary = pd.DataFrame(summary_records)
    positions = pd.DataFrame(
        [item for rows in output_records.values() for item in rows],
        columns=("case_id", "timestamp", "price", "actual_weight"),
    )
    decisions = pd.DataFrame(decision_records)
    fills = pd.DataFrame(fill_records)
    equity_records: dict[str, pd.Series] = {}
    for case_pk, case in cases.items():
        connection = sqlite3.connect(db_path)
        rows = connection.execute(
            "SELECT timestamp, nav FROM case_state "
            "WHERE case_pk=? AND is_prestart=0 ORDER BY timestamp",
            (case_pk,),
        ).fetchall()
        connection.close()
        equity_records[case["case_id"]] = pd.Series(
            [row[1] for row in rows],
            index=pd.DatetimeIndex([row[0] for row in rows]),
            dtype=float,
        )
    equity = pd.DataFrame(equity_records).sort_index()
    return concept_analysis.make_analysis(summary, positions, decisions, fills, equity)


def _row(rows: list[dict[str, str]], **criteria: str) -> dict[str, str]:
    for row in rows:
        if all(row.get(key) == value for key, value in criteria.items()):
            return row
    raise AssertionError(f"row not found: {criteria}")


def test_core_only_export_is_read_only_and_exact(tmp_path: Path) -> None:
    db_path = _build_fixture(tmp_path)
    before = _file_hash(db_path)
    output_dir = tmp_path / "research"
    result = export_native_research(
        db_path, output_dir, include_diagnostics=False, include_periods=False
    )
    assert result["status"] == "completed"
    assert result["cases"] == len(CASE_SPECS)
    assert set(result["artifacts"]) == {"summary.csv", "comparison.csv", "annual.csv"}
    assert sorted(path.name for path in output_dir.iterdir()) == [
        "annual.csv",
        "comparison.csv",
        "summary.csv",
    ]
    assert not (output_dir / "relative_paths.csv").exists()
    assert _file_hash(db_path) == before
    for filename, expected in (
        ("summary.csv", SUMMARY_HEADER),
        ("comparison.csv", COMPARISON_HEADER),
        ("annual.csv", ANNUAL_HEADER),
    ):
        header = _header(output_dir / filename)
        assert header[: len(expected)] == expected
        artifact = result["artifacts"][filename]
        assert artifact["rows"] == len(_read_csv(output_dir / filename))
        assert artifact["bytes"] == (output_dir / filename).stat().st_size
        assert artifact["sha256"] == _file_hash(output_dir / filename)


def test_summary_preserves_core_extensions_and_derived_counts(tmp_path: Path) -> None:
    db_path = _build_fixture(tmp_path)
    output_dir = tmp_path / "research"
    export_native_research(
        db_path, output_dir, include_diagnostics=False, include_periods=False
    )
    rows = _read_csv(output_dir / "summary.csv")
    header = _header(output_dir / "summary.csv")
    assert "custom_metric" in header
    assert header.index("custom_metric") > header.index("calibration_reconciliation_error")
    bh = _row(rows, case_id="SPY__BH")
    assert bh["asset_id"] == "SPY"
    assert bh["strategy_label"] == "Buy & Hold"
    assert bh["case_kind"] == "BH"
    assert bh["start_date"] == "2020-01-02"
    assert bh["end_date"] == "2021-12-31"
    assert float(bh["total_return"]) == pytest.approx(1180000.0 / 1_000_000.0 - 1.0)
    assert bh["symbol"] == "SPY"
    assert bh["sortino"] == "0.8"
    assert bh["trade_count"] == "1"
    assert bh["buy_count"] == "1"
    assert bh["sell_count"] == "0"
    assert bh["fill_count"] == "1"
    assert bh["decision_count"] == "4"
    assert float(bh["gross_traded_notional"]) == pytest.approx(999850.0)
    assert float(bh["initial_trade_notional"]) == pytest.approx(999850.0)
    assert float(bh["final_equity"]) == pytest.approx(1180000.0)
    assert float(bh["final_performance"]) == pytest.approx(118.0)
    assert bh["days_at_upper_bound"] == "4"
    assert bh["days_at_lower_bound"] == "0"
    assert bh["days_at_bound"] == "4"
    assert float(bh["pct_days_at_bound"]) == pytest.approx(1.0)
    assert float(bh["avg_target_exposure"]) == pytest.approx(1.0)
    assert bh["is_calibrated_match"] == "False"
    assert bh["custom_metric"] == '{"unit":"ratio","value":1}'

    trend = _row(rows, case_id="SPY__TREND2")
    assert trend["trade_count"] == "3"
    assert trend["buy_count"] == "2"
    assert trend["sell_count"] == "1"
    assert trend["days_at_lower_bound"] == "2"
    assert float(trend["avg_target_exposure"]) == pytest.approx(0.375)
    assert trend["avg_monthly_turnover"] == "0.02"

    matched = _row(rows, case_id="SPY__FIXMATCH_TREND2")
    assert matched["base_case_id"] == "SPY__TREND2"
    assert matched["match_for"] == "TREND2"
    assert matched["is_calibrated_match"] == "True"
    assert matched["ex_post_full_sample_match"] == "True"
    assert float(matched["fixed_target"]) == pytest.approx(0.7)
    # OPT05: the match target exists once in parameters_json.fixed_target;
    # metrics_json intentionally omits calibration_target.
    assert float(matched["calibration_target"]) == pytest.approx(0.7)
    base_fixed = _row(rows, case_id="SPY__FIX80")
    assert base_fixed["calibration_target"] == ""
    assert float(base_fixed["fixed_target"]) == pytest.approx(0.8)


def test_comparison_reproduces_fix80_and_ex_post_pairs(tmp_path: Path) -> None:
    db_path = _build_fixture(tmp_path)
    output_dir = tmp_path / "research"
    export_native_research(
        db_path, output_dir, include_diagnostics=False, include_periods=False
    )
    rows = _read_csv(output_dir / "comparison.csv")
    summary = {
        row["case_id"]: row
        for row in _read_csv(output_dir / "summary.csv")
    }
    assert len(rows) == 9
    row = _row(
        rows, left_case_id="SPY__TREND2", right_case_id="SPY__FIX80"
    )
    assert row["comparison_id"] == "SPY__TREND2::SPY__FIX80"
    assert row["benchmark_type"] == "FIX80"
    assert row["is_ex_post"] == "False"
    assert row["asset"] == "SPY"
    assert row["comparison"] == "TREND2_vs_FIX80"
    assert row["left_kind"] == "TREND2"
    assert float(row["cagr_diff"]) == pytest.approx(
        float(summary["SPY__TREND2"]["cagr"]) - float(summary["SPY__FIX80"]["cagr"])
    )
    assert float(row["avg_exposure_diff"]) == pytest.approx(
        float(summary["SPY__TREND2"]["avg_actual_exposure"])
        - float(summary["SPY__FIX80"]["avg_actual_exposure"])
    )
    matched = _row(
        rows,
        left_case_id="SPY__TREND2",
        right_case_id="SPY__FIXMATCH_TREND2",
    )
    assert matched["benchmark_type"] == "MATCH_TREND2"
    assert matched["is_ex_post"] == "True"
    dynamic = _row(
        rows,
        left_case_id="SPY__TREND2",
        right_case_id="SPY__CONTRA2",
    )
    assert dynamic["benchmark_type"] == "CONTRA2"
    assert dynamic["is_ex_post"] == "False"


def test_annual_uses_continuous_anchor_without_reset(tmp_path: Path) -> None:
    db_path = _build_fixture(tmp_path)
    output_dir = tmp_path / "research"
    export_native_research(
        db_path, output_dir, include_diagnostics=False, include_periods=False
    )
    rows = _read_csv(output_dir / "annual.csv")
    bh_2020 = _row(rows, case_id="SPY__BH", year="2020")
    assert bh_2020["start_date"] == "2020-01-02"
    assert bh_2020["end_date"] == "2020-12-31"
    assert float(bh_2020["return"]) == pytest.approx(0.07)
    assert float(bh_2020["max_drawdown"]) == pytest.approx(-0.00015)
    assert bh_2020["n_observations"] == "2"
    assert bh_2020["is_partial"] == "False"
    assert float(bh_2020["avg_exposure"]) == pytest.approx(1.0)
    bh_2021 = _row(rows, case_id="SPY__BH", year="2021")
    assert float(bh_2021["return"]) == pytest.approx(1_180_000.0 / 1_070_000.0 - 1.0)
    assert bh_2021["n_observations"] == "2"
    assert float(bh_2021["cagr"]) > 0.0
    assert bh_2021["asset"] == "SPY"
    assert bh_2021["kind"] == "BH"
    assert bh_2021["period_label"] == "2021"


def test_annual_uses_flow_adjusted_index_when_nav_includes_flow(
    tmp_path: Path,
) -> None:
    db_path = _build_fixture(tmp_path)
    connection = sqlite3.connect(db_path)
    connection.execute(
        "UPDATE case_state SET nav=?, external_flow=? "
        "WHERE case_pk=1 AND timestamp=?",
        (1_170_000.0, 100_000.0, "2020-12-31"),
    )
    connection.commit()
    connection.close()
    output_dir = tmp_path / "research"
    export_native_research(
        db_path, output_dir, include_diagnostics=False, include_periods=False
    )
    row = _row(_read_csv(output_dir / "annual.csv"), case_id="SPY__BH", year="2020")
    # NAV rose by 17% including the 100k contribution; the stored flow-adjusted
    # performance index rose by 7%, which is the return that must be reported.
    assert float(row["return"]) == pytest.approx(0.07)


def test_diagnostics_match_concept_analysis_parity(tmp_path: Path) -> None:
    db_path = _build_fixture(tmp_path)
    output_dir = tmp_path / "research"
    export_native_research(
        db_path, output_dir, include_diagnostics=True, include_periods=False
    )
    expected = _expected_frames(db_path)
    tolerance = 1e-12

    def compare(
        filename: str,
        frame_key: str,
        keys: tuple[str, ...],
        numeric: dict[str, float] | None = None,
    ) -> None:
        path = output_dir / filename
        assert path.exists()
        header = _header(path)
        assert header == tuple(expected[frame_key].columns)
        actual_rows = _read_csv(path)
        assert len(actual_rows) == len(expected[frame_key])
        expected_rows = {
            tuple(str(row[key]) for key in keys): row
            for _, row in expected[frame_key].iterrows()
        }
        assert len(expected_rows) == len(actual_rows)
        for actual in actual_rows:
            actual_key = tuple(actual[key] for key in keys)
            assert actual_key in expected_rows, actual_key
            wanted = expected_rows[actual_key]
            for column in expected[frame_key].columns:
                wanted_value = wanted[column]
                actual_value = actual[column]
                if numeric and column in numeric:
                    if pd.isna(wanted_value):
                        assert actual_value == ""
                    else:
                        assert float(actual_value) == pytest.approx(
                            float(wanted_value), abs=numeric[column], rel=0.0
                        )
                elif isinstance(wanted_value, (float, np.floating)):
                    if pd.isna(wanted_value):
                        assert actual_value == ""
                    else:
                        assert float(actual_value) == pytest.approx(
                            float(wanted_value), abs=tolerance, rel=0.0
                        )
                else:
                    assert actual_value == str(wanted_value)

    comparison_actual = {
        (row["left_case_id"], row["right_case_id"]): row
        for row in _read_csv(output_dir / "comparison.csv")
    }
    comparison_expected = expected["comparative.csv"]
    assert len(comparison_actual) == len(comparison_expected)
    for _, wanted in comparison_expected.iterrows():
        actual = comparison_actual[(wanted["left_case_id"], wanted["right_case_id"])]
        assert actual["benchmark_type"] == wanted["right_kind"]
        assert actual["is_ex_post"] == str(bool(wanted["matched_is_ex_post"]))
        assert actual["comparison"] == wanted["comparison"]
        assert actual["left_kind"] == wanted["left_kind"]
        assert float(actual["cagr_diff"]) == pytest.approx(
            float(wanted["cagr_diff"]), abs=tolerance, rel=0.0
        )
        assert float(actual["max_drawdown_diff"]) == pytest.approx(
            float(wanted["max_drawdown_diff"]), abs=tolerance, rel=0.0
        )
        assert float(actual["sharpe_diff"]) == pytest.approx(
            float(wanted["sharpe_diff"]), abs=tolerance, rel=0.0
        )
        assert float(actual["avg_exposure_diff"]) == pytest.approx(
            float(wanted["avg_exposure_diff"]), abs=tolerance, rel=0.0
        )

    compare("segments.csv", "segments.csv", ("case_id", "segment"))
    compare("exposure_capture.csv", "exposure_capture.csv", ("case_id",))
    compare(
        "exposure_return_covariance.csv",
        "exposure_return_covariance.csv",
        ("case_id",),
    )
    compare(
        "fills_by_return_sign.csv",
        "fills_by_return_sign.csv",
        ("case_id", "sampled_return_sign"),
    )

    annual_actual = _read_csv(output_dir / "annual.csv")
    annual_expected = expected["annual.csv"]
    assert len(annual_actual) == len(annual_expected)
    annual_index = {
        (str(row["case_id"]), str(int(row["year"]))): row
        for _, row in annual_expected.iterrows()
    }
    for actual in annual_actual:
        wanted = annual_index[(actual["case_id"], actual["year"])]
        assert int(actual["year"]) == int(wanted["year"])
        assert actual["start_date"] == str(wanted["start"])
        assert actual["end_date"] == str(wanted["end"])
        assert float(actual["return"]) == pytest.approx(float(wanted["return"]))
        assert float(actual["max_drawdown"]) == pytest.approx(
            float(wanted["max_drawdown"])
        )
        assert float(actual["sharpe"]) == pytest.approx(float(wanted["sharpe"]))
        assert float(actual["avg_exposure"]) == pytest.approx(
            float(wanted["avg_exposure"])
        )
        assert int(actual["n_observations"]) == int(wanted["n_days"])
        assert actual["is_partial"] == str(bool(wanted["is_partial"]))

    yearly = _read_csv(output_dir / "yearly_performance.csv")
    assert tuple(yearly[0]) == YEARLY_PERFORMANCE_HEADER
    bh_years = [row for row in yearly if row["case_id"] == "SPY__BH"]
    assert [int(row["year"]) for row in bh_years] == [2020, 2021]
    assert float(bh_years[0]["return"]) == pytest.approx(0.07)
    assert float(bh_years[1]["return"]) == pytest.approx(
        118.0 / 107.0 - 1.0
    )


def test_sparse_holdings_zero_days_and_override_are_used(tmp_path: Path) -> None:
    db_path = _build_fixture(tmp_path)
    connection = sqlite3.connect(db_path)
    zero_rows = connection.execute(
        "SELECT COUNT(*) FROM asset_holdings WHERE quantity = 0"
    ).fetchone()[0]
    assert zero_rows == 0
    # The fixture omits TREND2's two flat days and stores a BH override.
    assert connection.execute(
        "SELECT COUNT(*) FROM asset_holdings WHERE case_pk=2"
    ).fetchone()[0] == 2
    connection.close()
    output_dir = tmp_path / "research"
    export_native_research(
        db_path, output_dir, include_diagnostics=True, include_periods=False
    )
    capture = {
        row["case_id"]: row
        for row in _read_csv(output_dir / "exposure_capture.csv")
    }
    assert int(capture["SPY__TREND2"]["up_days"]) == 3
    assert int(capture["SPY__TREND2"]["down_days"]) == 0
    assert float(capture["SPY__TREND2"]["up_exposure_return"]) == pytest.approx(
        0.10 + 0.5 * (120.0 / 111.0 - 1.0)
    )
    # BH 2020-12-31 uses the stored override (112) instead of input close 110.
    assert int(capture["SPY__BH"]["up_days"]) == 2
    assert int(capture["SPY__BH"]["down_days"]) == 1
    assert float(capture["SPY__BH"]["up_asset_return"]) == pytest.approx(
        112.0 / 100.0 - 1.0 + 120.0 / 111.0 - 1.0
    )


def test_case_filter_limits_outputs_and_rejects_unknown_ids(tmp_path: Path) -> None:
    db_path = _build_fixture(tmp_path)
    output_dir = tmp_path / "research"
    result = export_native_research(
        db_path,
        output_dir,
        include_diagnostics=False,
        include_periods=False,
        case_ids=["SPY__BH", "SPY__FIX80"],
    )
    assert result["cases"] == 2
    summary = _read_csv(output_dir / "summary.csv")
    assert [row["case_id"] for row in summary] == ["SPY__BH", "SPY__FIX80"]
    annual = _read_csv(output_dir / "annual.csv")
    assert {row["case_id"] for row in annual} == {"SPY__BH", "SPY__FIX80"}
    comparison = _read_csv(output_dir / "comparison.csv")
    assert comparison == []
    with pytest.raises(NativeExportError):
        export_native_research(
            db_path,
            output_dir,
            include_diagnostics=False,
            include_periods=False,
            case_ids=["SPY__MISSING"],
        )
    with pytest.raises(NativeExportError):
        export_native_research(
            db_path,
            output_dir,
            include_diagnostics=False,
            include_periods=False,
            case_ids=["SPY__BH", "SPY__BH"],
        )


def test_periods_delegation_merges_artifacts_without_relative_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _build_fixture(tmp_path)
    output_dir = tmp_path / "research"
    calls: list[tuple[object, object, bool]] = []

    def fake_build(db_path_arg, research_dir_arg, *, write_relative_paths=False):
        calls.append((db_path_arg, research_dir_arg, write_relative_paths))
        research_dir = Path(research_dir_arg)
        (research_dir / "regime.csv").write_text("case_id,regime_id\n", encoding="utf-8")
        (research_dir / "underperformance_periods.csv").write_text(
            "case_id,period_id\n", encoding="utf-8"
        )
        return {
            "status": "partial",
            "artifacts": {
                "regime.csv": {
                    "path": str(research_dir / "regime.csv"),
                    "rows": 0,
                    "bytes": 24,
                    "sha256": "a" * 64,
                    "status": "partial",
                    "reason": "missing same-asset BH",
                },
                "underperformance_periods.csv": {
                    "path": str(research_dir / "underperformance_periods.csv"),
                    "rows": 0,
                    "bytes": 25,
                    "sha256": "b" * 64,
                    "status": "partial",
                    "reason": "missing same-asset BH",
                },
            },
            "limitations": ["period limitation"],
        }

    monkeypatch.setattr(native_export, "build_period_analysis", fake_build)
    result = export_native_research(
        db_path,
        output_dir,
        include_diagnostics=False,
        include_periods=True,
    )
    assert len(calls) == 1
    assert calls[0][2] is False
    assert set(result["artifacts"]) == {
        "summary.csv",
        "comparison.csv",
        "annual.csv",
        "regime.csv",
        "underperformance_periods.csv",
    }
    assert result["status"] == "partial"
    assert "period limitation" in result["limitations"]
    assert not (output_dir / "relative_paths.csv").exists()


def test_deterministic_and_schema_guard(tmp_path: Path) -> None:
    db_path = _build_fixture(tmp_path)
    first = tmp_path / "first"
    second = tmp_path / "second"
    export_native_research(
        db_path, first, include_diagnostics=True, include_periods=False
    )
    export_native_research(
        db_path, second, include_diagnostics=True, include_periods=False
    )
    assert sorted(path.name for path in first.iterdir()) == sorted(
        path.name for path in second.iterdir()
    )
    for path in first.iterdir():
        assert path.read_bytes() == (second / path.name).read_bytes()

    bad_db = _build_fixture(tmp_path / "bad", version=2)
    with pytest.raises(NativeExportError, match="schema version 3"):
        export_native_research(
            bad_db,
            tmp_path / "bad-out",
            include_diagnostics=False,
            include_periods=False,
        )
    missing = _build_fixture(tmp_path / "missing", omit_table="case_state")
    with pytest.raises(NativeExportError, match="missing required tables"):
        export_native_research(
            missing,
            tmp_path / "missing-out",
            include_diagnostics=False,
            include_periods=False,
        )
