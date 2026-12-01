"""Synthetic fixtures and corruption tests for the FULL archive validator."""

from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from backtest_lab.full_archive.validate import validate_archive

CASE_A = "SPY__BH"
CASE_B = "SPY__FIX80"
DATES = ["2020-01-02", "2020-01-03", "2020-01-06"]
PRESTART = "2020-01-01"
INITIAL_NAV = 1_000_000.0
PRICES = [100.0, 101.0, 102.0]
QTY_A = 9999.7
CASH_A = 30.0
QTY_B = 8000.0
CASH_B = 200_000.0

ANNUAL_HEADER = [
    "case_id",
    "asset",
    "kind",
    "year",
    "period_label",
    "start",
    "end",
    "return",
    "cagr",
    "max_drawdown",
    "sharpe",
    "avg_exposure",
    "n_days",
    "n_months",
    "is_partial",
]
CASE_CATALOG_HEADER = [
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
COMPARATIVE_HEADER = [
    "asset",
    "comparison",
    "left_kind",
    "right_kind",
    "left_case_id",
    "right_case_id",
    "cagr_left",
    "cagr_right",
    "cagr_diff",
    "max_drawdown_left",
    "max_drawdown_right",
    "max_drawdown_diff",
    "sharpe_left",
    "sharpe_right",
    "sharpe_diff",
    "avg_exposure_left",
    "avg_exposure_right",
    "avg_exposure_diff",
    "matched_is_ex_post",
]
POSITION_HEADER = [
    "case_id",
    "asset",
    "symbol",
    "kind",
    "case_label",
    "timestamp",
    "price",
    "target_weight",
    "actual_weight",
    "cash",
    "quantity",
    "equity",
]
REBALANCE_HEADER = [
    "case_id",
    "asset",
    "symbol",
    "kind",
    "case_label",
    "timestamp",
    "prior_ref_close",
    "close",
    "sampled_return",
    "previous_target",
    "new_target",
    "pretrade_weight",
    "trigger_type",
    "target_change",
]
FILL_HEADER = [
    "case_id",
    "asset",
    "symbol",
    "kind",
    "case_label",
    "timestamp",
    "side",
    "quantity",
    "reference_price",
    "fill_price",
    "notional",
    "fee",
    "slippage",
    "cost",
]
SNAPSHOT_HEADER = [
    "timestamp",
    "Capital Gains",
    "Close",
    "Dividends",
    "High",
    "Low",
    "Open",
    "Stock Splits",
    "Volume",
]
SUMMARY_HEADER = [
    "case_id",
    "total_return",
    "cagr",
    "volatility",
    "sharpe",
    "max_drawdown",
    "calmar",
    "avg_actual_exposure",
    "annualized_turnover",
    "cost_total",
    "fee_total",
    "slippage_total",
]


def _s(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, float):
        return repr(value)
    return str(value)


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    digest.update(path.read_bytes())
    return digest.hexdigest()


def _write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2), encoding="utf-8")


def _fill(case_id: str, kind: str, side: str, quantity: float, price: float) -> dict:
    reference = price
    fill_price = reference * (1.00035 if side == "buy" else 0.99965)
    notional = abs(quantity * fill_price)
    fee = notional * 0.00015
    slippage = abs(fill_price - reference) * quantity
    return {
        "case_id": case_id,
        "asset": "SPY",
        "symbol": "SPY",
        "kind": kind,
        "case_label": "Synthetic",
        "timestamp": DATES[0],
        "side": side,
        "quantity": quantity,
        "reference_price": reference,
        "fill_price": fill_price,
        "notional": notional,
        "fee": fee,
        "slippage": slippage,
        "cost": fee + slippage,
    }


def _equity_values() -> dict[str, list[float]]:
    return {
        CASE_A: [CASH_A + QTY_A * price for price in PRICES],
        CASE_B: [CASH_B + QTY_B * price for price in PRICES],
    }


def _build_source(source: Path) -> tuple[dict[str, list[str]], dict[str, list[list[str]]], dict, dict, dict]:
    equities = _equity_values()
    fills = (
        _fill(CASE_A, "BH", "buy", QTY_A, PRICES[0]),
        _fill(CASE_B, "FIX80", "sell", QTY_B, PRICES[0]),
    )
    cost_by_case = {CASE_A: fills[0]["cost"], CASE_B: fills[1]["cost"]}

    rows: dict[str, list[list[str]]] = {}
    headers: dict[str, list[str]] = {}

    headers["case_catalog.csv"] = CASE_CATALOG_HEADER
    rows["case_catalog.csv"] = [
        ["1", CASE_A, "SPY", "S&P 500", "SPY", "BH", "Buy & Hold", "", "", "", "False", "False", "", "", "", "", "", ""],
        ["2", CASE_B, "SPY", "S&P 500", "SPY", "FIX80", "Fixed 80%", "0.8", "", "", "False", "False", "0.8", "", "", "", "", ""],
    ]

    headers["performance_summary.csv"] = SUMMARY_HEADER
    rows["performance_summary.csv"] = [
        [
            CASE_A,
            _s(equities[CASE_A][-1] / INITIAL_NAV - 1.0),
            "0.02",
            "0.2",
            "1.0",
            "-0.5",
            "0.04",
            "1.0",
            "0.01",
            _s(cost_by_case[CASE_A]),
            _s(fills[0]["fee"]),
            _s(fills[0]["slippage"]),
        ],
        [
            CASE_B,
            _s(equities[CASE_B][-1] / INITIAL_NAV - 1.0),
            "0.016",
            "0.1",
            "0.5",
            "-0.4",
            "0.04",
            "0.8",
            "0.02",
            _s(cost_by_case[CASE_B]),
            _s(fills[1]["fee"]),
            _s(fills[1]["slippage"]),
        ],
    ]

    headers["annual.csv"] = ANNUAL_HEADER
    rows["annual.csv"] = [
        [
            CASE_A,
            "SPY",
            "BH",
            "2020",
            "2020",
            DATES[0],
            DATES[-1],
            _s(equities[CASE_A][-1] / INITIAL_NAV - 1.0),
            "0.02",
            "-0.5",
            "1.0",
            "1.0",
            "3",
            "1",
            "False",
        ],
        [
            CASE_B,
            "SPY",
            "FIX80",
            "2020",
            "2020",
            DATES[0],
            DATES[-1],
            _s(equities[CASE_B][-1] / INITIAL_NAV - 1.0),
            "0.016",
            "-0.4",
            "0.5",
            "0.8",
            "3",
            "1",
            "False",
        ],
    ]

    headers["comparative.csv"] = COMPARATIVE_HEADER
    rows["comparative.csv"] = [
        [
            "SPY",
            "TREND_vs_FIX80",
            "BH",
            "FIX80",
            CASE_A,
            CASE_B,
            "0.02",
            "0.016",
            "0.004",
            "-0.5",
            "-0.4",
            "-0.1",
            "1.0",
            "0.5",
            "0.5",
            "1.0",
            "0.8",
            "0.2",
            "False",
        ]
    ]

    headers["equity_curves.csv"] = ["timestamp", CASE_A, CASE_B]
    rows["equity_curves.csv"] = [
        [DATES[i], _s(equities[CASE_A][i]), _s(equities[CASE_B][i])] for i in range(len(DATES))
    ]

    headers["position_weights.csv"] = POSITION_HEADER
    position_rows: list[list[str]] = []
    for case_id, kind, label, qty, cash, target in (
        (CASE_A, "BH", "Buy & Hold", QTY_A, CASH_A, 1.0),
        (CASE_B, "FIX80", "Fixed 80%", QTY_B, CASH_B, 0.8),
    ):
        for index, price in enumerate(PRICES):
            equity = cash + qty * price
            position_rows.append(
                [
                    case_id,
                    "SPY",
                    "SPY",
                    kind,
                    label,
                    DATES[index],
                    _s(price),
                    _s(target),
                    _s(qty * price / equity),
                    _s(cash),
                    _s(qty),
                    _s(equity),
                ]
            )
    rows["position_weights.csv"] = position_rows

    headers["rebalance_targets.csv"] = REBALANCE_HEADER
    rebalance_rows: list[list[str]] = []
    for case_id, kind, label, target in (
        (CASE_A, "BH", "Buy & Hold", 1.0),
        (CASE_B, "FIX80", "Fixed 80%", 0.8),
    ):
        for index, price in enumerate(PRICES):
            prior = "" if index == 0 else _s(PRICES[index - 1])
            sampled = "0.0" if index == 0 else _s(price / PRICES[index - 1] - 1.0)
            rebalance_rows.append(
                [
                    case_id,
                    "SPY",
                    "SPY",
                    kind,
                    label,
                    DATES[index],
                    prior,
                    _s(price),
                    sampled,
                    _s(target),
                    _s(target),
                    "0.0",
                    "initial" if index == 0 else "monthly",
                    "0.0",
                ]
            )
    rows["rebalance_targets.csv"] = rebalance_rows

    headers["fills.csv"] = FILL_HEADER
    rows["fills.csv"] = [
        [_s(fill[name]) for name in FILL_HEADER] for fill in fills
    ]

    headers["segments.csv"] = [
        "case_id", "asset", "kind", "segment", "period_label", "start", "end",
        "return", "cagr", "max_drawdown", "sharpe", "avg_exposure", "n_days", "n_months", "is_partial",
    ]
    rows["segments.csv"] = [
        [CASE_A, "SPY", "BH", "2020", "2020", DATES[0], DATES[-1], "0.0", "0.0", "-0.5", "1.0", "1.0", "3", "1", "False"],
        [CASE_B, "SPY", "FIX80", "2020", "2020", DATES[0], DATES[-1], "0.0", "0.0", "-0.4", "0.5", "0.8", "3", "1", "False"],
    ]

    headers["yearly_performance.csv"] = ["case_id", "asset", "symbol", "kind", "case_label", "year", "return"]
    rows["yearly_performance.csv"] = [
        [CASE_A, "SPY", "SPY", "BH", "Buy & Hold", "2020", _s(equities[CASE_A][-1] / INITIAL_NAV - 1.0)],
        [CASE_B, "SPY", "SPY", "FIX80", "Fixed 80%", "2020", _s(equities[CASE_B][-1] / INITIAL_NAV - 1.0)],
    ]

    headers["exposure_capture.csv"] = [
        "case_id", "asset", "kind", "up_days", "down_days", "up_exposure_return",
        "up_asset_return", "up_capture", "down_exposure_return", "down_asset_return", "down_capture",
    ]
    rows["exposure_capture.csv"] = [
        [CASE_A, "SPY", "BH", "2", "1", "1.0", "1.0", "1.0", "-0.5", "-0.5", "1.0"],
        [CASE_B, "SPY", "FIX80", "2", "1", "0.8", "1.0", "0.8", "-0.4", "-0.5", "0.8"],
    ]

    headers["exposure_return_covariance.csv"] = [
        "case_id", "asset", "kind", "observations", "prior_exposure_mean", "asset_return_mean",
        "prior_exposure_std_pop", "asset_return_std_pop", "covariance_daily_pop",
        "covariance_252_pop", "correlation",
    ]
    rows["exposure_return_covariance.csv"] = [
        [CASE_A, "SPY", "BH", "3", "1.0", "0.01", "0.0", "0.01", "0.0", "0.0", "1.0"],
        [CASE_B, "SPY", "FIX80", "3", "0.8", "0.01", "0.0", "0.01", "0.0", "0.0", "1.0"],
    ]

    headers["fills_by_return_sign.csv"] = [
        "case_id", "asset", "kind", "sampled_return_sign", "fill_count", "buys",
        "sells", "buy_notional", "sell_notional", "total_notional",
    ]
    rows["fills_by_return_sign.csv"] = [
        [CASE_A, "SPY", "BH", "positive", "1", "1", "0", _s(fills[0]["notional"]), "0.0", _s(fills[0]["notional"])],
        [CASE_B, "SPY", "FIX80", "positive", "1", "0", "1", "0.0", _s(fills[1]["notional"]), _s(fills[1]["notional"])],
    ]

    headers["source_snapshot/SPY.csv"] = SNAPSHOT_HEADER
    rows["source_snapshot/SPY.csv"] = [
        [
            DATES[index],
            "0",
            _s(price),
            "0",
            _s(price + 1.0),
            _s(price - 1.0),
            _s(price + 0.5),
            "0",
            "1000000",
        ]
        for index, price in enumerate(PRICES)
    ]

    for name, header in headers.items():
        _write_csv(source / name, header, rows[name])

    manifest = {
        "run_id": "20261129-0005",
        "run_directory": "runs/gold_trend_research/r01/20261129-0005",
        "strategy_id": "gold_trend_research",
        "revision": "r01",
        "config": {"initial_cash_usd": INITIAL_NAV, "start_date": DATES[0], "end_date": DATES[-1]},
        "git": {
            "git_sha": "b" * 40,
            "git_branch": "main",
            "git_dirty": True,
            "dirty_code_sha256": {"src/example.py": "a" * 64},
        },
    }
    verification = {"run_id": "20261129-0005", "status": "passed", "checks": []}
    provenance = {"source": "synthetic", "retrieved_utc": "2026-11-29T00:00:00+00:00"}
    _write_json(source / "manifest.json", manifest)
    _write_json(source / "verification.json", verification)
    _write_json(source / "source_snapshot" / "provenance.json", provenance)
    return headers, rows, manifest, verification, provenance


def _source_files_payload(source: Path) -> dict:
    payload = {}
    for path in sorted(source.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(source).as_posix()
        entry = {
            "sha256": _sha(path),
            "bytes": path.stat().st_size,
            "format": "csv" if path.suffix.lower() == ".csv" else "json",
            "role": "source",
            "table": None,
        }
        if path.suffix.lower() == ".csv":
            with path.open("r", encoding="utf-8", newline="") as handle:
                reader = csv.reader(handle)
                header = next(reader)
                count = sum(1 for _ in reader)
            table = "source_snapshot_" + path.stem if path.parent.name == "source_snapshot" else "source_" + path.stem
            entry.update({"table": table, "rows": count, "columns": len(header), "header": header})
        payload[rel] = entry
    return payload


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE run_metadata (key TEXT PRIMARY KEY NOT NULL, value_json TEXT NOT NULL);
        CREATE TABLE assets (
            asset_id TEXT PRIMARY KEY NOT NULL, symbol TEXT NOT NULL, currency TEXT NOT NULL,
            source TEXT NOT NULL, calendar TEXT NOT NULL, price_basis TEXT NOT NULL
        );
        CREATE TABLE input_prices (
            asset_id TEXT NOT NULL REFERENCES assets(asset_id), timestamp TEXT NOT NULL,
            close REAL NOT NULL, open REAL, high REAL, low REAL, volume REAL,
            dividends REAL, stock_splits REAL, capital_gains REAL,
            PRIMARY KEY (asset_id, timestamp)
        );
        CREATE TABLE case_catalog (
            case_id TEXT PRIMARY KEY NOT NULL, strategy_id TEXT NOT NULL, revision TEXT NOT NULL,
            label TEXT, parameters_json TEXT, start_date TEXT, end_date TEXT, currency TEXT NOT NULL,
            asset_id TEXT REFERENCES assets(asset_id),
            benchmark_case_id TEXT REFERENCES case_catalog(case_id),
            case_kind TEXT, case_index INTEGER
        );
        CREATE TABLE position_weights (
            case_id TEXT NOT NULL REFERENCES case_catalog(case_id), timestamp TEXT NOT NULL,
            equity REAL, cash REAL, target_weight REAL, actual_weight REAL, price REAL, quantity REAL,
            PRIMARY KEY (case_id, timestamp)
        );
        CREATE TABLE holdings (
            case_id TEXT NOT NULL REFERENCES case_catalog(case_id), timestamp TEXT NOT NULL,
            asset_id TEXT NOT NULL REFERENCES assets(asset_id), quantity REAL, market_value REAL,
            actual_weight REAL, target_weight REAL, price REAL,
            PRIMARY KEY (case_id, timestamp, asset_id)
        );
        CREATE TABLE equity_curves (
            case_id TEXT NOT NULL REFERENCES case_catalog(case_id), timestamp TEXT NOT NULL,
            equity REAL NOT NULL, performance_index REAL NOT NULL, external_flow REAL,
            PRIMARY KEY (case_id, timestamp)
        );
        CREATE TABLE rebalance_targets (
            case_id TEXT NOT NULL REFERENCES case_catalog(case_id), decision_id TEXT NOT NULL,
            timestamp TEXT NOT NULL, prior_ref_close REAL, close REAL, sampled_return REAL,
            previous_target REAL, new_target REAL, pretrade_weight REAL, trigger_type TEXT,
            target_change REAL,
            PRIMARY KEY (case_id, decision_id)
        );
        CREATE TABLE fills (
            case_id TEXT NOT NULL REFERENCES case_catalog(case_id), fill_id TEXT NOT NULL,
            timestamp TEXT NOT NULL, asset_id TEXT NOT NULL REFERENCES assets(asset_id), side TEXT,
            quantity REAL, reference_price REAL, fill_price REAL, notional REAL, fee REAL,
            slippage REAL, cost REAL,
            PRIMARY KEY (case_id, fill_id)
        );
        CREATE TABLE performance_metrics (
            case_id TEXT PRIMARY KEY NOT NULL REFERENCES case_catalog(case_id),
            total_return REAL, cagr REAL, max_drawdown REAL, sharpe REAL, volatility REAL,
            calmar REAL, avg_actual_exposure REAL, turnover REAL, cost_total REAL,
            fee_total REAL, slippage_total REAL
        );
        CREATE TABLE verification (
            check_id TEXT PRIMARY KEY NOT NULL, status TEXT NOT NULL, expected_json TEXT,
            actual_json TEXT, evidence TEXT
        );
        """
    )


def _create_source_tables(
    conn: sqlite3.Connection,
    headers: dict[str, list[str]],
    rows: dict[str, list[list[str]]],
) -> None:
    for name, header in headers.items():
        if name.startswith("source_snapshot/"):
            table = "source_snapshot_" + Path(name).stem
        else:
            table = "source_" + Path(name).stem
        columns = ", ".join('"' + column.replace('"', '""') + '" TEXT' for column in header)
        conn.execute(f'CREATE TABLE "{table}" ({columns})')
        placeholders = ", ".join("?" for _ in header)
        conn.executemany(f'INSERT INTO "{table}" VALUES ({placeholders})', rows[name])


def _build_archive(tmp_path: Path) -> tuple[Path, Path]:
    source = tmp_path / "20261129-0005"
    source.mkdir()
    headers, rows, manifest, verification, provenance = _build_source(source)
    files_payload = _source_files_payload(source)

    db_path = tmp_path / "research.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        _create_schema(conn)
        conn.execute(
            "INSERT INTO assets VALUES ('SPY','SPY','USD','synthetic','XNYS','close')"
        )
        for case_id, kind, label, target in (
            (CASE_A, "BH", "Buy & Hold", 1.0),
            (CASE_B, "FIX80", "Fixed 80%", 0.8),
        ):
            conn.execute(
                "INSERT INTO case_catalog VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    case_id,
                    "gold_trend_research",
                    "r01",
                    label,
                    json.dumps({"target": target}),
                    DATES[0],
                    DATES[-1],
                    "USD",
                    "SPY",
                    None,
                    kind,
                    1 if case_id == CASE_A else 2,
                ),
            )

        snapshot_rows = rows["source_snapshot/SPY.csv"]
        for row in snapshot_rows:
            conn.execute(
                "INSERT INTO input_prices VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    "SPY",
                    row[0],
                    float(row[2]),
                    float(row[6]),
                    float(row[4]),
                    float(row[5]),
                    float(row[8]),
                    float(row[3]),
                    float(row[7]),
                    float(row[1]),
                ),
            )

        for case_id, kind, label, qty, cash, target in (
            (CASE_A, "BH", "Buy & Hold", QTY_A, CASH_A, 1.0),
            (CASE_B, "FIX80", "Fixed 80%", QTY_B, CASH_B, 0.8),
        ):
            for index, price in enumerate(PRICES):
                equity = cash + qty * price
                actual = qty * price / equity
                conn.execute(
                    "INSERT INTO position_weights VALUES (?,?,?,?,?,?,?,?)",
                    (case_id, DATES[index], equity, cash, target, actual, price, qty),
                )
                conn.execute(
                    "INSERT INTO holdings VALUES (?,?,?,?,?,?,?,?)",
                    (case_id, DATES[index], "SPY", qty, qty * price, actual, target, price),
                )

        for case_id in (CASE_A, CASE_B):
            conn.execute(
                "INSERT INTO equity_curves VALUES (?,?,?,?,?)",
                (case_id, PRESTART, INITIAL_NAV, 100.0, None),
            )
            for index, price in enumerate(PRICES):
                equity = _equity_values()[case_id][index]
                conn.execute(
                    "INSERT INTO equity_curves VALUES (?,?,?,?,?)",
                    (case_id, DATES[index], equity, equity * 100.0 / INITIAL_NAV, None),
                )

        for case_id, kind, label, target in (
            (CASE_A, "BH", "Buy & Hold", 1.0),
            (CASE_B, "FIX80", "Fixed 80%", 0.8),
        ):
            for index, price in enumerate(PRICES):
                conn.execute(
                    "INSERT INTO rebalance_targets VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        case_id,
                        str(index + 1),
                        DATES[index],
                        None if index == 0 else PRICES[index - 1],
                        price,
                        0.0 if index == 0 else price / PRICES[index - 1] - 1.0,
                        target,
                        target,
                        0.0,
                        "initial" if index == 0 else "monthly",
                        0.0,
                    ),
                )

        fills = (
            _fill(CASE_A, "BH", "buy", QTY_A, PRICES[0]),
            _fill(CASE_B, "FIX80", "sell", QTY_B, PRICES[0]),
        )
        for fill in fills:
            conn.execute(
                "INSERT INTO fills VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    fill["case_id"],
                    "1",
                    fill["timestamp"],
                    "SPY",
                    fill["side"],
                    fill["quantity"],
                    fill["reference_price"],
                    fill["fill_price"],
                    fill["notional"],
                    fill["fee"],
                    fill["slippage"],
                    fill["cost"],
                ),
            )

        equities = _equity_values()
        conn.execute(
            "INSERT INTO performance_metrics VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                CASE_A,
                equities[CASE_A][-1] / INITIAL_NAV - 1.0,
                0.02,
                -0.5,
                1.0,
                0.2,
                0.04,
                1.0,
                0.01,
                fills[0]["cost"],
                fills[0]["fee"],
                fills[0]["slippage"],
            ),
        )
        conn.execute(
            "INSERT INTO performance_metrics VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                CASE_B,
                equities[CASE_B][-1] / INITIAL_NAV - 1.0,
                0.016,
                -0.4,
                0.5,
                0.1,
                0.04,
                0.8,
                0.02,
                fills[1]["cost"],
                fills[1]["fee"],
                fills[1]["slippage"],
            ),
        )

        _create_source_tables(conn, headers, rows)

        metadata = {
            "run_id": "20261129-0006",
            "strategy_id": "gold_trend_research",
            "revision": "r01",
            "profile": "FULL",
            "contract_version": "1.1",
            "schema_version": 1,
            "mode": "migration",
            "status": "blocked",
            "official": False,
            "source_run_id": "20261129-0005",
            "source_run_directory": "runs/gold_trend_research/r01/20261129-0005",
            "initial_nav": INITIAL_NAV,
            "currency": "USD",
            "source_files_json": files_payload,
            "dirty_code_sha256_json": manifest["git"]["dirty_code_sha256"],
            "source_manifest_json": manifest,
            "source_verification_json": verification,
            "source_provenance_json": provenance,
        }
        for key, value in metadata.items():
            conn.execute("INSERT INTO run_metadata VALUES (?,?)", (key, json.dumps(value, sort_keys=True)))
        conn.commit()
    finally:
        conn.close()
    return source, db_path


def _execute(db_path: Path, sql: str, params: tuple = ()) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _failed(report: dict) -> set[str]:
    return {check["check_id"] for check in report["checks"] if check["status"] == "fail"}


def _assert_bounded(report: dict) -> None:
    for check in report["checks"]:
        assert len(str(check["evidence"])) <= 900
        assert len(json.dumps(check["expected"])) <= 2500
        assert len(json.dumps(check["actual"])) <= 2500
    assert len(report["failed_checks"]) <= 40


def test_valid_synthetic_archive_passes(tmp_path: Path) -> None:
    source, db_path = _build_archive(tmp_path)
    report = validate_archive(source, db_path)
    assert report["status"] == "passed", [
        (check["check_id"], check["evidence"])
        for check in report["checks"]
        if check["status"] == "fail"
    ]
    assert report["summary"]["fail"] == 0
    assert report["summary"]["pass"] >= 30
    assert report["contract_version"] == "1.1"
    _assert_bounded(report)


def test_validation_keeps_database_bytes_unchanged(tmp_path: Path) -> None:
    source, db_path = _build_archive(tmp_path)
    before = _sha(db_path)
    report = validate_archive(source, db_path)
    assert report["status"] == "passed"
    assert _sha(db_path) == before


def test_missing_database_returns_failed_report(tmp_path: Path) -> None:
    source, _ = _build_archive(tmp_path)
    report = validate_archive(source, tmp_path / "absent.sqlite")
    assert report["status"] == "failed"
    assert "database_open" in _failed(report)


def test_source_cell_corruption_detected(tmp_path: Path) -> None:
    source, db_path = _build_archive(tmp_path)
    _execute(db_path, "UPDATE source_fills SET cost = '999.0' WHERE rowid = 1")
    report = validate_archive(source, db_path)
    failed = _failed(report)
    assert report["status"] == "failed"
    assert "source_table_fills" in failed
    assert any(check["check_id"] == "source_table_fills" and "mismatched_cells" in json.dumps(check["actual"]) for check in report["checks"])


def test_missing_source_row_detected(tmp_path: Path) -> None:
    source, db_path = _build_archive(tmp_path)
    _execute(db_path, "DELETE FROM source_position_weights WHERE rowid = 1")
    report = validate_archive(source, db_path)
    assert "source_table_position_weights" in _failed(report)


def test_missing_source_table_detected(tmp_path: Path) -> None:
    source, db_path = _build_archive(tmp_path)
    _execute(db_path, "DROP TABLE source_yearly_performance")
    report = validate_archive(source, db_path)
    assert "source_table_yearly_performance" in _failed(report)


def test_source_header_change_detected(tmp_path: Path) -> None:
    source, db_path = _build_archive(tmp_path)
    _execute(db_path, 'ALTER TABLE source_segments RENAME COLUMN "return" TO "ret"')
    report = validate_archive(source, db_path)
    assert "source_table_segments" in _failed(report)


def test_foreign_key_violation_detected(tmp_path: Path) -> None:
    source, db_path = _build_archive(tmp_path)
    _execute(
        db_path,
        "INSERT INTO fills (case_id, fill_id, timestamp, asset_id, side) "
        "VALUES ('ORPHAN', '1', ?, 'SPY', 'buy')",
        (DATES[0],),
    )
    report = validate_archive(source, db_path)
    assert "db_foreign_keys" in _failed(report)


def test_source_hash_mismatch_detected(tmp_path: Path) -> None:
    source, db_path = _build_archive(tmp_path)
    with (source / "segments.csv").open("ab") as handle:
        handle.write(b"\n")
    report = validate_archive(source, db_path)
    failed = _failed(report)
    assert "source_hashes" in failed
    assert "source_table_segments" in failed


def test_source_metadata_missing_detected(tmp_path: Path) -> None:
    source, db_path = _build_archive(tmp_path)
    _execute(db_path, "DELETE FROM run_metadata WHERE key = 'source_files_json'")
    report = validate_archive(source, db_path)
    assert "source_hashes" in _failed(report)


def test_code_hash_metadata_mismatch_detected(tmp_path: Path) -> None:
    source, db_path = _build_archive(tmp_path)
    _execute(
        db_path,
        "UPDATE run_metadata SET value_json = ? WHERE key = 'dirty_code_sha256_json'",
        (json.dumps({"other.py": "0" * 64}),),
    )
    report = validate_archive(source, db_path)
    assert "code_hashes" in _failed(report)


def test_lineage_metadata_missing_detected(tmp_path: Path) -> None:
    source, db_path = _build_archive(tmp_path)
    _execute(db_path, "DELETE FROM run_metadata WHERE key = 'source_run_id'")
    report = validate_archive(source, db_path)
    assert "db_metadata" in _failed(report)


def test_equity_wide_mismatch_detected(tmp_path: Path) -> None:
    source, db_path = _build_archive(tmp_path)
    _execute(
        db_path,
        "UPDATE equity_curves SET equity = 1.0 WHERE case_id = ? AND timestamp = ?",
        (CASE_A, DATES[1]),
    )
    report = validate_archive(source, db_path)
    failed = _failed(report)
    assert "equity_curves_wide" in failed
    assert "nav_reconciliation" in failed


def test_prestart_reference_corruption_detected(tmp_path: Path) -> None:
    source, db_path = _build_archive(tmp_path)
    _execute(
        db_path,
        "UPDATE equity_curves SET equity = 999.0 WHERE case_id = ? AND timestamp = ?",
        (CASE_A, PRESTART),
    )
    report = validate_archive(source, db_path)
    assert "equity_curves_wide" in _failed(report)


def test_metric_parity_corruption_detected(tmp_path: Path) -> None:
    source, db_path = _build_archive(tmp_path)
    _execute(db_path, "UPDATE performance_metrics SET sharpe = 99.0 WHERE case_id = ?", (CASE_A,))
    report = validate_archive(source, db_path)
    assert "metrics_parity" in _failed(report)


def test_annual_parity_corruption_detected(tmp_path: Path) -> None:
    source, db_path = _build_archive(tmp_path)
    _execute(
        db_path,
        "UPDATE equity_curves SET equity = equity + 1000.0 WHERE case_id = ? AND timestamp = ?",
        (CASE_A, DATES[-1]),
    )
    report = validate_archive(source, db_path)
    assert "annual_parity" in _failed(report)


def test_comparative_parity_corruption_detected(tmp_path: Path) -> None:
    source, db_path = _build_archive(tmp_path)
    _execute(db_path, "UPDATE performance_metrics SET cagr = 0.5 WHERE case_id = ?", (CASE_A,))
    report = validate_archive(source, db_path)
    assert "comparative_parity" in _failed(report)


def test_dropped_no_fill_decision_detected(tmp_path: Path) -> None:
    source, db_path = _build_archive(tmp_path)
    _execute(
        db_path,
        "DELETE FROM rebalance_targets WHERE case_id = ? AND timestamp = ?",
        (CASE_A, DATES[1]),
    )
    report = validate_archive(source, db_path)
    assert "decisions_parity" in _failed(report)


def test_position_and_nav_corruption_detected(tmp_path: Path) -> None:
    source, db_path = _build_archive(tmp_path)
    _execute(
        db_path,
        "UPDATE holdings SET market_value = market_value + 1.0 WHERE case_id = ? AND timestamp = ?",
        (CASE_A, DATES[1]),
    )
    report = validate_archive(source, db_path)
    failed = _failed(report)
    assert "position_weights_parity" in failed
    assert "holdings_pricing" in failed


def test_cost_reconciliation_corruption_detected(tmp_path: Path) -> None:
    source, db_path = _build_archive(tmp_path)
    _execute(db_path, "UPDATE fills SET cost = cost + 1.0 WHERE case_id = ?", (CASE_A,))
    report = validate_archive(source, db_path)
    failed = _failed(report)
    assert "cost_reconciliation" in failed


def test_input_price_corruption_detected(tmp_path: Path) -> None:
    source, db_path = _build_archive(tmp_path)
    _execute(
        db_path,
        "UPDATE input_prices SET close = 999.0 WHERE asset_id = 'SPY' AND timestamp = ?",
        (DATES[1],),
    )
    report = validate_archive(source, db_path)
    assert "input_prices_SPY" in _failed(report)


def test_snapshot_lossless_table_missing_detected(tmp_path: Path) -> None:
    source, db_path = _build_archive(tmp_path)
    _execute(db_path, "DROP TABLE source_snapshot_SPY")
    report = validate_archive(source, db_path)
    assert "snapshot_raw_SPY" in _failed(report)


def test_report_output_is_bounded(tmp_path: Path) -> None:
    source, db_path = _build_archive(tmp_path)
    _execute(db_path, "UPDATE source_position_weights SET cash = 'BROKEN'")
    report = validate_archive(source, db_path)
    assert report["status"] == "failed"
    assert "source_table_position_weights" in _failed(report)
    _assert_bounded(report)
    evidence = next(
        check["evidence"]
        for check in report["checks"]
        if check["check_id"] == "source_table_position_weights"
    )
    assert "row " in evidence
    assert evidence.count("row ") <= 10


@pytest.mark.parametrize("max_mismatches", [1, 5])
def test_mismatch_sample_cap_respected(tmp_path: Path, max_mismatches: int) -> None:
    source, db_path = _build_archive(tmp_path)
    _execute(db_path, "UPDATE source_fills SET fee = '0.0', slippage = '0.0'")
    report = validate_archive(source, db_path, max_mismatches=max_mismatches)
    check = next(
        item for item in report["checks"] if item["check_id"] == "source_table_fills"
    )
    assert check["status"] == "fail"
    assert len(check["evidence"]) <= 900
