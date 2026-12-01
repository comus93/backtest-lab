"""Tests for the independent optimized FULL SQLite archive.

All fixtures are synthetic and tiny.  They exercise exactly the two features
that make the optimized layout non-trivial: verified single-asset holdings
derived from position weights, a physical multi-asset fallback, external cash
flows with a genuine flow-adjusted performance index, and the pre-start anchor.
No strategy is executed and no real Run is read.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from backtest_lab.full_archive.optimized import (
    OptimizedArchiveConflictError,
    OptimizedArchiveError,
    build_optimized,
    validate_optimized,
)

INITIAL_NAV = 1_000_000.0
PRESTART = "2019-12-31"
DATES = ("2020-01-02", "2020-01-03", "2020-01-06", "2020-01-07")
SOURCE_RUN_ID = "20261129-0005"
SOURCE_ARCHIVE_RUN_ID = "20261129-0006"

SCHEMA = """
CREATE TABLE run_metadata (
    key TEXT PRIMARY KEY NOT NULL,
    value_json TEXT NOT NULL
);
CREATE TABLE assets (
    asset_id TEXT PRIMARY KEY NOT NULL,
    symbol TEXT NOT NULL,
    currency TEXT NOT NULL,
    source TEXT NOT NULL,
    calendar TEXT NOT NULL,
    price_basis TEXT NOT NULL
);
CREATE TABLE input_prices (
    asset_id TEXT NOT NULL REFERENCES assets(asset_id),
    timestamp TEXT NOT NULL,
    close REAL NOT NULL,
    open REAL,
    high REAL,
    low REAL,
    volume REAL,
    dividends REAL,
    stock_splits REAL,
    capital_gains REAL,
    PRIMARY KEY (asset_id, timestamp)
);
CREATE TABLE case_catalog (
    case_id TEXT PRIMARY KEY NOT NULL,
    strategy_id TEXT NOT NULL,
    revision TEXT NOT NULL,
    label TEXT,
    parameters_json TEXT,
    start_date TEXT,
    end_date TEXT,
    currency TEXT NOT NULL,
    asset_id TEXT REFERENCES assets(asset_id),
    benchmark_case_id TEXT REFERENCES case_catalog(case_id),
    case_kind TEXT,
    case_index INTEGER
);
CREATE TABLE position_weights (
    case_id TEXT NOT NULL REFERENCES case_catalog(case_id),
    timestamp TEXT NOT NULL,
    equity REAL,
    cash REAL,
    target_weight REAL,
    actual_weight REAL,
    price REAL,
    quantity REAL,
    PRIMARY KEY (case_id, timestamp)
);
CREATE TABLE holdings (
    case_id TEXT NOT NULL REFERENCES case_catalog(case_id),
    timestamp TEXT NOT NULL,
    asset_id TEXT NOT NULL REFERENCES assets(asset_id),
    quantity REAL,
    market_value REAL,
    actual_weight REAL,
    target_weight REAL,
    price REAL,
    PRIMARY KEY (case_id, timestamp, asset_id)
);
CREATE TABLE equity_curves (
    case_id TEXT NOT NULL REFERENCES case_catalog(case_id),
    timestamp TEXT NOT NULL,
    equity REAL NOT NULL,
    performance_index REAL NOT NULL,
    external_flow REAL,
    PRIMARY KEY (case_id, timestamp)
);
CREATE TABLE rebalance_targets (
    case_id TEXT NOT NULL REFERENCES case_catalog(case_id),
    decision_id TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    prior_ref_close REAL,
    close REAL,
    sampled_return REAL,
    previous_target REAL,
    new_target REAL,
    pretrade_weight REAL,
    trigger_type TEXT,
    target_change REAL,
    PRIMARY KEY (case_id, decision_id)
);
CREATE TABLE fills (
    case_id TEXT NOT NULL REFERENCES case_catalog(case_id),
    fill_id TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    asset_id TEXT NOT NULL REFERENCES assets(asset_id),
    side TEXT,
    quantity REAL,
    reference_price REAL,
    fill_price REAL,
    notional REAL,
    fee REAL,
    slippage REAL,
    cost REAL,
    PRIMARY KEY (case_id, fill_id)
);
CREATE TABLE performance_metrics (
    case_id TEXT PRIMARY KEY NOT NULL REFERENCES case_catalog(case_id),
    total_return REAL,
    cagr REAL,
    max_drawdown REAL,
    sharpe REAL,
    volatility REAL,
    calmar REAL,
    avg_actual_exposure REAL,
    turnover REAL,
    cost_total REAL
);
CREATE TABLE verification (
    check_id TEXT PRIMARY KEY NOT NULL,
    status TEXT NOT NULL,
    expected_json TEXT,
    actual_json TEXT,
    evidence TEXT
);
CREATE INDEX idx_position_weights_timestamp ON position_weights(timestamp);
CREATE INDEX idx_equity_curves_timestamp ON equity_curves(timestamp);
CREATE INDEX idx_fills_timestamp ON fills(timestamp);
"""

CASE_ROWS = (
    ("AAA__BH", "AAA", "BH", 0),
    ("AAA__FLOW", "AAA", "TREND", 1),
    ("MULTI", None, "PORTFOLIO", 2),
)

EQUITY_PATHS = {
    "AAA__BH": (1_010_000.0, 1_020_000.0, 1_005_000.0, 1_030_000.0),
    "AAA__FLOW": (1_010_000.0, 1_020_000.0, 1_080_200.0, 1_069_398.0),
    "MULTI": (1_005_000.0, 1_015_000.0, 1_010_000.0, 1_020_000.0),
}

FLOWS = {"AAA__FLOW": (None, None, 50_000.0, None)}

SINGLE_PRICES = {
    "AAA__BH": (100.0, 101.0, 100.5, 102.0),
    "AAA__FLOW": (100.0, 100.5, 101.0, 99.0),
}
MULTI_HOLDINGS = {
    "AAA": (10.0, (100.0, 101.0, 100.5, 102.0)),
    "BBB": (5.0, (90.0, 91.0, 92.0, 93.0)),
}


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _flow_index(equities, flows):
    index = 100.0
    previous_equity = INITIAL_NAV
    result = []
    for equity, flow in zip(equities, flows):
        net_flow = 0.0 if flow is None else flow
        index = index * (equity - net_flow) / previous_equity
        result.append(index)
        previous_equity = equity
    return result


def _nav_index(equities):
    return [100.0 * equity / INITIAL_NAV for equity in equities]


def _make_source_files(root: Path) -> dict[str, dict]:
    root.mkdir(parents=True, exist_ok=True)
    specs = {
        "annual.csv": (
            ["case_id", "year", "return"],
            [["AAA__BH", "2020", "0.01"], ["MULTI", "2020", "0.02"]],
            "raw_csv",
        ),
        "source_snapshot/AAA.csv": (
            ["timestamp", "Close", "Open", "High", "Low", "Volume"],
            [[date, "100.0", "100.0", "101.0", "99.0", "1000"] for date in DATES],
            "snapshot_price",
        ),
        "source_snapshot/BBB.csv": (
            ["timestamp", "Close", "Open", "High", "Low", "Volume"],
            [[date, "90.0", "90.0", "91.0", "89.0", "1000"] for date in DATES],
            "snapshot_price",
        ),
    }
    entries = {}
    for relative, (header, rows, role) in specs.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [",".join(header)] + [",".join(map(str, row)) for row in rows]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        entries[relative] = {
            "role": role,
            "format": "csv",
            "sha256": _sha256(path),
            "bytes": path.stat().st_size,
            "rows": len(rows),
            "columns": len(header),
            "header": header,
        }
    return entries


def _make_source(
    tmp_path: Path,
    *,
    flow_mode: str = "adjusted",
    extra_source_file: bool = False,
) -> tuple[Path, Path]:
    root = tmp_path / "source_run"
    entries = _make_source_files(root)
    if extra_source_file:
        (root / "annual.csv").write_text("tampered\n", encoding="utf-8")

    db_path = tmp_path / "source" / "research.sqlite"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(SCHEMA)
        conn.executemany(
            "INSERT INTO assets VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("AAA", "AAA", "USD", "synthetic", "US sessions", "adjusted"),
                ("BBB", "BBB", "USD", "synthetic", "US sessions", "adjusted"),
            ],
        )
        conn.executemany(
            "INSERT INTO input_prices "
            "(asset_id, timestamp, close, open, high, low, volume) "
            "VALUES (?, ?, ?, NULL, NULL, NULL, NULL)",
            [("AAA", date, 100.0 + offset) for offset, date in enumerate(DATES)]
            + [("BBB", date, 90.0 + offset) for offset, date in enumerate(DATES)],
        )
        for case_id, asset_id, kind, index in CASE_ROWS:
            conn.execute(
                "INSERT INTO case_catalog "
                "(case_id, strategy_id, revision, label, parameters_json, "
                " start_date, end_date, currency, asset_id, benchmark_case_id, "
                " case_kind, case_index) "
                "VALUES (?, 'synthetic', 'r01', ?, '{}', ?, ?, 'USD', ?, NULL, ?, ?)",
                (
                    case_id,
                    case_id,
                    DATES[0],
                    DATES[-1],
                    asset_id,
                    kind,
                    index,
                ),
            )
            conn.execute(
                "INSERT INTO performance_metrics (case_id) VALUES (?)", (case_id,)
            )
            conn.execute(
                "INSERT INTO rebalance_targets "
                "(case_id, decision_id, timestamp, prior_ref_close, close, "
                " sampled_return, previous_target, new_target, pretrade_weight, "
                " trigger_type, target_change) "
                "VALUES (?, ?, ?, 100.0, 100.0, 0.0, 0.5, 0.5, 0.5, 'rebalance', 0.0)",
                (case_id, f"{case_id}:D00001", DATES[0]),
            )
            conn.execute(
                "INSERT INTO fills "
                "(case_id, fill_id, timestamp, asset_id, side, quantity, "
                " reference_price, fill_price, notional, fee, slippage, cost) "
                "VALUES (?, ?, ?, 'AAA', 'BUY', 1.0, 100.0, 100.0, 100.0, "
                " 0.01, 0.02, 0.03)",
                (case_id, f"{case_id}:F000001", DATES[0]),
            )
            equities = EQUITY_PATHS[case_id]
            flows = FLOWS.get(case_id, (None,) * len(DATES))
            if case_id == "AAA__FLOW":
                indices = (
                    _flow_index(equities, flows)
                    if flow_mode == "adjusted"
                    else _nav_index(equities)
                )
            else:
                indices = _nav_index(equities)

            conn.execute(
                "INSERT INTO equity_curves VALUES (?, ?, ?, 100.0, NULL)",
                (case_id, PRESTART, INITIAL_NAV),
            )
            for date, equity, index, flow in zip(DATES, equities, indices, flows):
                conn.execute(
                    "INSERT INTO equity_curves VALUES (?, ?, ?, ?, ?)",
                    (case_id, date, equity, index, flow),
                )
                if case_id == "MULTI":
                    for symbol, (quantity, prices) in MULTI_HOLDINGS.items():
                        price = prices[DATES.index(date)]
                        conn.execute(
                            "INSERT INTO holdings VALUES (?, ?, ?, ?, ?, 0.4, 0.4, ?)",
                            (case_id, date, symbol, quantity, quantity * price, price),
                        )
                    market_value = sum(
                        quantity * prices[DATES.index(date)]
                        for quantity, prices in MULTI_HOLDINGS.values()
                    )
                    conn.execute(
                        "INSERT INTO position_weights VALUES (?, ?, ?, ?, 0.9, 0.9, NULL, NULL)",
                        (case_id, date, equity, equity - market_value),
                    )
                else:
                    price = SINGLE_PRICES[case_id][DATES.index(date)]
                    quantity = 10.0
                    market_value = quantity * price
                    conn.execute(
                        "INSERT INTO holdings VALUES (?, ?, 'AAA', ?, ?, 0.5, 0.5, ?)",
                        (case_id, date, quantity, market_value, price),
                    )
                    conn.execute(
                        "INSERT INTO position_weights VALUES (?, ?, ?, ?, 0.5, 0.5, ?, ?)",
                        (case_id, date, equity, equity - market_value, price, quantity),
                    )
        conn.executemany(
            "INSERT INTO verification VALUES (?, ?, ?, ?, ?)",
            [
                ("synthetic:case_count", "pass", "3", "3", "synthetic fixture"),
                ("synthetic:dates", "pass", "4", "4", "synthetic fixture"),
            ],
        )
        counts = {
            "assets": 2,
            "case_catalog": 3,
            "input_prices": 8,
            "position_weights": 12,
            "holdings": 16,
            "equity_curves": 15,
            "rebalance_targets": 3,
            "fills": 3,
            "performance_metrics": 3,
        }
        metadata = {
            "contract_version": "1.1",
            "profile": "FULL",
            "schema_version": 1,
            "run_id": SOURCE_ARCHIVE_RUN_ID,
            "status": "blocked",
            "official": False,
            "mode": "migration",
            "builder": "synthetic",
            "builder_version": 1,
            "fingerprint": "f" * 64,
            "strategy_id": "synthetic",
            "revision": "r01",
            "currency": "USD",
            "initial_nav": INITIAL_NAV,
            "source_run_id": SOURCE_RUN_ID,
            "source_run_directory": "runs/synthetic/20261129-0005",
            "exchange_timezone": "America/New_York",
            "valuation_calendar": "US sessions",
            "external_flow_value": None,
            "external_flow_semantics": "null_not_applicable",
            "counts_json": counts,
            "cases_json": {"count": 3},
            "execution_json": {"initial_nav": INITIAL_NAV},
            "blocked_rules_json": {"regime": {"approved": False}},
            "prestart_reference_json": {
                "equity": INITIAL_NAV,
                "performance_index": 100.0,
            },
            "source_manifest_json": {"run_id": SOURCE_RUN_ID},
            "source_provenance_json": {"assets": {}},
            "source_verification_json": {"checks": []},
            "dirty_code_sha256_json": {},
            "lineage_json": {"kind": "migration", "source_run_id": SOURCE_RUN_ID},
            "source_files_json": entries,
            "source_tables_json": {
                relative: {"table": "source_" + Path(relative).stem}
                for relative in entries
            },
        }
        conn.executemany(
            "INSERT INTO run_metadata VALUES (?, ?)",
            [(key, _json(value)) for key, value in sorted(metadata.items())],
        )
        conn.commit()
    finally:
        conn.close()
    return db_path, root


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _table_type(path: Path, name: str) -> str | None:
    conn = _connect(path)
    try:
        row = conn.execute(
            "SELECT type FROM sqlite_master WHERE name = ?", (name,)
        ).fetchone()
        return None if row is None else str(row["type"])
    finally:
        conn.close()


def test_build_and_validate_preserve_rows(tmp_path: Path) -> None:
    source_db, source_dir = _make_source(tmp_path)
    dest = tmp_path / "stage" / "research.sqlite"

    metadata = build_optimized(source_db, dest, source_dir)

    assert metadata["status"] == "pass"
    assert metadata["counts"] == {
        "assets": 2,
        "input_prices": 8,
        "case_catalog": 3,
        "position_weights": 12,
        "holdings": 16,
        "equity_curves": 15,
        "rebalance_targets": 3,
        "fills": 3,
        "performance_metrics": 3,
    }
    assert metadata["derived"]["holdings_single_asset_cases"] == 2
    assert metadata["derived"]["holdings_multi_asset_cases"] == 1
    assert metadata["derived"]["equity_flow_cases"] == 1
    assert metadata["source_files"]["count"] == 3
    assert metadata["timings"]["total_seconds"] >= 0.0
    assert metadata["dbstat"]["dbstat_total_bytes"] > 0
    assert "holdings" not in metadata["dbstat"]["objects"]

    conn = _connect(dest)
    try:
        assert _table_type(dest, "holdings") == "view"
        assert _table_type(dest, "equity_curves") == "view"
        assert (
            conn.execute("SELECT COUNT(*) FROM holdings_multi_asset").fetchone()[0]
            == 8
        )
        assert (
            conn.execute("SELECT COUNT(*) FROM holdings_single_asset").fetchone()[0]
            == 2
        )
        assert (
            conn.execute("SELECT COUNT(*) FROM equity_flow_index").fetchone()[0] == 4
        )
        assert conn.execute("SELECT COUNT(*) FROM source_files").fetchone()[0] == 3
        copies = [
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name LIKE 'source_%' AND name <> 'source_files'"
            )
        ]
        assert copies == []
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

        anchor = conn.execute(
            "SELECT equity, performance_index FROM equity_curves "
            "WHERE case_id = 'AAA__BH' AND timestamp = ?",
            (PRESTART,),
        ).fetchone()
        assert tuple(anchor) == (INITIAL_NAV, 100.0)

        flow_row = conn.execute(
            "SELECT equity, performance_index FROM equity_curves "
            "WHERE case_id = 'AAA__FLOW' AND timestamp = ?",
            (DATES[2],),
        ).fetchone()
        naive_ratio = flow_row["equity"] * 100.0 / INITIAL_NAV
        assert abs(flow_row["performance_index"] - 103.02) < 1e-9
        assert abs(naive_ratio - 108.02) < 1e-9
        assert abs(flow_row["performance_index"] - naive_ratio) > 1.0

        multi_rows = conn.execute(
            "SELECT COUNT(*) FROM holdings WHERE case_id = 'MULTI'"
        ).fetchone()[0]
        assert multi_rows == 8
    finally:
        conn.close()

    report = validate_optimized(source_db, dest, source_dir)
    assert report["status"] == "pass"
    failed = [check for check in report["checks"] if check["status"] != "pass"]
    assert failed == []
    assert report["timings"]["total_seconds"] >= 0.0
    assert report["counts"]["source"] == report["counts"]["optimized"]


def test_metadata_points_at_immutable_0005_files(tmp_path: Path) -> None:
    source_db, source_dir = _make_source(tmp_path)
    dest = tmp_path / "stage" / "research.sqlite"
    metadata = build_optimized(source_db, dest, source_dir)

    conn = _connect(dest)
    try:
        raw = conn.execute(
            "SELECT value_json FROM run_metadata WHERE key = 'source_files_json'"
        ).fetchone()[0]
        entries = json.loads(raw)
        assert set(entries) == {
            "annual.csv",
            "source_snapshot/AAA.csv",
            "source_snapshot/BBB.csv",
        }
        for relative, entry in entries.items():
            path = Path(entry["locator"])
            assert path.is_file()
            assert path == (source_dir / relative).resolve()
            assert path.stat().st_size == entry["bytes"]
            assert _sha256(path) == entry["sha256"]
            assert entry["present"] == 1

        optimized = json.loads(
            conn.execute(
                "SELECT value_json FROM run_metadata WHERE key = 'optimized_json'"
            ).fetchone()[0]
        )
        assert optimized["layout"]["holdings"] == "view"
        assert optimized["layout"]["equity_curves"] == "view"
        assert optimized["layout"]["source_tables"] == "locator_only"
        assert optimized["dbstat"]["objects"]
        assert optimized["timings_seconds"]["validate_in_place"] >= 0.0

        source_tables = conn.execute(
            "SELECT COUNT(*) FROM run_metadata WHERE key = 'source_tables_json'"
        ).fetchone()[0]
        assert source_tables == 0
    finally:
        conn.close()
    assert metadata["dest_db"]["sha256"] == _sha256(dest)


def test_no_overwrite(tmp_path: Path) -> None:
    source_db, source_dir = _make_source(tmp_path)
    dest = tmp_path / "stage" / "research.sqlite"
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"sentinel")

    with pytest.raises(OptimizedArchiveConflictError):
        build_optimized(source_db, dest, source_dir)

    assert dest.read_bytes() == b"sentinel"


def test_naive_nav_index_with_flows_is_rejected(tmp_path: Path) -> None:
    source_db, source_dir = _make_source(tmp_path, flow_mode="naive")
    dest = tmp_path / "stage" / "research.sqlite"

    with pytest.raises(OptimizedArchiveError, match="flow-adjusted"):
        build_optimized(source_db, dest, source_dir)

    assert not dest.exists()
    assert not list(dest.parent.glob(".research.sqlite.tmp-*"))


def test_validate_detects_destination_tampering(tmp_path: Path) -> None:
    source_db, source_dir = _make_source(tmp_path)
    dest = tmp_path / "stage" / "research.sqlite"
    build_optimized(source_db, dest, source_dir)

    writer = sqlite3.connect(str(dest))
    try:
        writer.execute(
            "UPDATE position_weights SET equity = equity + 1.0 "
            "WHERE case_id = 'AAA__BH' AND timestamp = ?",
            (DATES[0],),
        )
        writer.commit()
    finally:
        writer.close()

    report = validate_optimized(source_db, dest, source_dir)
    assert report["status"] == "fail"
    failed = {check["check_id"] for check in report["checks"] if check["status"] == "fail"}
    assert "rows:position_weights" in failed
    assert "rows:equity_curves" in failed


def test_validate_detects_multi_asset_tampering(tmp_path: Path) -> None:
    source_db, source_dir = _make_source(tmp_path)
    dest = tmp_path / "stage" / "research.sqlite"
    build_optimized(source_db, dest, source_dir)

    writer = sqlite3.connect(str(dest))
    try:
        writer.execute(
            "UPDATE holdings_multi_asset SET quantity = quantity + 1.0 "
            "WHERE case_id = 'MULTI' AND asset_id = 'BBB' AND timestamp = ?",
            (DATES[0],),
        )
        writer.commit()
    finally:
        writer.close()

    report = validate_optimized(source_db, dest, source_dir)
    assert report["status"] == "fail"
    assert "rows:holdings" in {
        check["check_id"] for check in report["checks"] if check["status"] == "fail"
    }


def test_validate_detects_source_mutation(tmp_path: Path) -> None:
    source_db, source_dir = _make_source(tmp_path)
    dest = tmp_path / "stage" / "research.sqlite"
    build_optimized(source_db, dest, source_dir)

    (source_dir / "annual.csv").write_text("mutated\n", encoding="utf-8")

    report = validate_optimized(source_db, dest, source_dir)
    assert report["status"] == "fail"
    assert "source_files:immutable" in {
        check["check_id"] for check in report["checks"] if check["status"] == "fail"
    }


def test_build_rejects_mutated_source_before_writing(tmp_path: Path) -> None:
    source_db, source_dir = _make_source(tmp_path, extra_source_file=True)
    dest = tmp_path / "stage" / "research.sqlite"

    with pytest.raises(OptimizedArchiveError):
        build_optimized(source_db, dest, source_dir)

    assert not dest.exists()


def test_source_database_is_not_modified(tmp_path: Path) -> None:
    source_db, source_dir = _make_source(tmp_path)
    before = _sha256(source_db)
    dest = tmp_path / "stage" / "research.sqlite"
    build_optimized(source_db, dest, source_dir)
    validate_optimized(source_db, dest, source_dir)
    assert _sha256(source_db) == before
