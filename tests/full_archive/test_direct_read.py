"""Contract tests for the shared direct physical-table archive reader."""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Iterator

import pytest

from backtest_lab.full_archive.direct_read import (
    ArchiveReader,
    ArchiveReaderError,
    EquityRow,
    PrestartRow,
)
from backtest_lab.full_archive.optimized import _EXTENSION_DDL, _VIEW_DDL

BASE_SCHEMA = """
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
"""

LEGACY_EXTRA_SCHEMA = """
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
"""

ASSETS = (
    ("A1", "NF", "USD", "fixture", "NYSE", "adjusted_close"),
    ("F1", "FLOW", "USD", "fixture", "NYSE", "adjusted_close"),
    ("M1", "M1", "USD", "fixture", "NYSE", "adjusted_close"),
    ("M2", "M2", "USD", "fixture", "NYSE", "adjusted_close"),
    ("LA", "LA", "USD", "fixture", "NYSE", "adjusted_close"),
    ("LF", "LF", "USD", "fixture", "NYSE", "adjusted_close"),
)

OPTIMIZED_CASES = (
    ("NF", "A1", "{\"window\": 252}"),
    ("FLOW", "A1", None),
    ("MULTI", None, None),
    ("PRE", "A1", None),
    ("BROKEN", "A1", None),
)

OPTIMIZED_POSITIONS = (
    ("NF", "2020-01-02", 1_012_345.67, 250_000.0, 0.75, 0.75, 101.23, 7_500.0),
    ("NF", "2020-01-03", 987_654.32, 240_000.0, 0.72, 0.74, 99.5, 7_500.0),
    ("NF", "2020-01-06", 1_000_000.01, 250_000.01, 0.75, 0.75, 100.0, 7_500.0),
    ("FLOW", "2020-02-04", 525_000.0, 25_000.0, 0.95, 0.95, 100.0, 5_000.0),
    ("FLOW", "2020-02-05", 510_000.0, 10_000.0, 0.98, 0.98, 100.0, 5_000.0),
    ("FLOW", "2020-02-06", 512_000.0, 12_000.0, 0.97, 0.97, 100.0, 5_000.0),
    ("MULTI", "2020-03-03", 201_000.0, 1_000.0, 0.99, 0.99, None, None),
    ("MULTI", "2020-03-04", 199_000.0, 1_000.0, 0.99, 0.99, None, None),
    ("BROKEN", "2020-05-04", 100_000.0, 0.0, 1.0, 1.0, 10.0, 100.0),
)

PRESTART = (
    ("NF", "2019-12-30", 1_000_000.0, 137.13, None),
    ("FLOW", "2020-02-03", 500_000.0, 100.0, None),
    ("MULTI", "2020-03-02", 200_000.0, 100.0, None),
    ("PRE", "2020-04-01", 300_000.0, 100.0, None),
)

FLOW_ROWS = (
    ("FLOW", "2020-02-04", 525_000.0, 100.0, 25_000.0),
    ("FLOW", "2020-02-05", 510_000.0, 101.23456789012345, -10_000.0),
    ("FLOW", "2020-02-06", 512_000.0, 101.5, None),
)

HOLDINGS_MULTI = (
    ("MULTI", "2020-03-03", "M1", 100.0, 100_000.0, 0.4975124378109453, None, 1_000.0),
    ("MULTI", "2020-03-03", "M2", None, None, None, 0.2, None),
    ("MULTI", "2020-03-04", "M1", 101.0, 99_000.0, 0.49748743718592964, 0.5, 980.1980198019802),
    ("MULTI", "2020-03-04", "M2", 50.0, 99_000.0, 0.49748743718592964, 0.49, 1_980.0),
)

LEGACY_CASES = (
    ("LNF", "LA", None),
    ("LFLOW", "LF", None),
)

LEGACY_CURVES = (
    ("LNF", "2019-12-30", 1_000_000.0, 55.0, None),
    ("LNF", "2020-01-02", 1_020_000.0, 56.5, None),
    ("LNF", "2020-01-03", 995_000.0, 54.25, None),
    ("LFLOW", "2020-02-03", 500_000.0, 50.0, None),
    ("LFLOW", "2020-02-04", 525_000.0, 51.2, 1_000.0),
    ("LFLOW", "2020-02-05", 510_000.0, 49.8, -500.0),
)

LEGACY_POSITIONS = (
    ("LNF", "2020-01-02", 1_020_000.0, 102_000.0, 0.9, 0.9, 102.0, 9_000.0),
    ("LNF", "2020-01-03", 995_000.0, 95_000.0, 0.9, 0.9, 100.0, 9_000.0),
    ("LFLOW", "2020-02-04", 525_000.0, 25_000.0, 0.95, 0.95, 105.0, 5_000.0),
    ("LFLOW", "2020-02-05", 510_000.0, 10_000.0, 0.98, 0.98, 100.0, 5_000.0),
)

LEGACY_HOLDINGS = (
    ("LNF", "2020-01-02", "LA", 9_000.0, 918_000.0, 0.9, None, 102.0),
    ("LNF", "2020-01-03", "LA", 9_000.0, None, 0.9, 0.9, None),
    ("LFLOW", "2020-02-04", "LF", 5_000.0, 525_000.0, 0.95, 0.95, 105.0),
    ("LFLOW", "2020-02-05", "LF", 5_000.0, 490_000.0, 0.98, None, 98.0),
)

V3_SCHEMA = """
CREATE TABLE run_metadata (
    key TEXT PRIMARY KEY NOT NULL,
    value_json TEXT NOT NULL
);
CREATE TABLE assets (
    asset_pk INTEGER PRIMARY KEY,
    asset_id TEXT NOT NULL UNIQUE,
    asset_key TEXT NOT NULL,
    symbol TEXT NOT NULL,
    market TEXT NOT NULL,
    currency TEXT NOT NULL,
    source TEXT NOT NULL,
    source_symbol TEXT NOT NULL,
    price_basis TEXT NOT NULL,
    calendar TEXT
);
CREATE TABLE cases (
    case_pk INTEGER PRIMARY KEY,
    case_id TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL,
    kind TEXT NOT NULL,
    strategy_id TEXT NOT NULL,
    revision TEXT NOT NULL,
    parameters_json TEXT NOT NULL,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL CHECK (end_date >= start_date),
    currency TEXT NOT NULL,
    initial_cash REAL NOT NULL CHECK (initial_cash > 0),
    initial_performance REAL NOT NULL CHECK (initial_performance > 0),
    metric_basis TEXT NOT NULL,
    total_return REAL,
    cagr REAL,
    max_drawdown REAL,
    sharpe REAL,
    volatility REAL,
    calmar REAL,
    avg_exposure REAL,
    turnover REAL,
    cost_total REAL,
    metrics_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE case_assets (
    case_pk INTEGER NOT NULL,
    asset_pk INTEGER NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('signal', 'trade', 'reference')),
    PRIMARY KEY (case_pk, asset_pk, role),
    FOREIGN KEY (case_pk) REFERENCES cases(case_pk),
    FOREIGN KEY (asset_pk) REFERENCES assets(asset_pk)
) WITHOUT ROWID;
CREATE TABLE case_state (
    case_pk INTEGER NOT NULL,
    timestamp TEXT NOT NULL,
    is_prestart INTEGER NOT NULL CHECK (is_prestart IN (0, 1)),
    nav REAL NOT NULL,
    cash REAL NOT NULL,
    performance_index REAL NOT NULL,
    external_flow REAL NOT NULL DEFAULT 0,
    actual_exposure REAL NOT NULL,
    target_exposure REAL,
    PRIMARY KEY (case_pk, timestamp),
    FOREIGN KEY (case_pk) REFERENCES cases(case_pk)
) WITHOUT ROWID;
CREATE UNIQUE INDEX case_state_prestart ON case_state(case_pk)
    WHERE is_prestart = 1;
CREATE TABLE asset_holdings (
    case_pk INTEGER NOT NULL,
    timestamp TEXT NOT NULL,
    asset_pk INTEGER NOT NULL,
    quantity REAL NOT NULL CHECK (quantity <> 0),
    market_value REAL NOT NULL,
    actual_weight REAL NOT NULL,
    valuation_price_override REAL,
    PRIMARY KEY (case_pk, timestamp, asset_pk),
    FOREIGN KEY (case_pk, timestamp) REFERENCES case_state(case_pk, timestamp),
    FOREIGN KEY (asset_pk) REFERENCES assets(asset_pk)
) WITHOUT ROWID;
CREATE TABLE decisions (
    case_pk INTEGER NOT NULL,
    decision_id INTEGER NOT NULL,
    timestamp TEXT NOT NULL,
    decision_type TEXT NOT NULL,
    reason TEXT,
    target_exposure REAL,
    details_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (case_pk, decision_id),
    FOREIGN KEY (case_pk) REFERENCES cases(case_pk)
) WITHOUT ROWID;
CREATE TABLE decision_targets (
    case_pk INTEGER NOT NULL,
    decision_id INTEGER NOT NULL,
    asset_pk INTEGER NOT NULL,
    target_weight REAL NOT NULL,
    PRIMARY KEY (case_pk, decision_id, asset_pk),
    FOREIGN KEY (case_pk, decision_id) REFERENCES decisions(case_pk, decision_id),
    FOREIGN KEY (asset_pk) REFERENCES assets(asset_pk)
) WITHOUT ROWID;
CREATE TABLE fills (
    case_pk INTEGER NOT NULL,
    fill_id INTEGER NOT NULL,
    decision_id INTEGER,
    timestamp TEXT NOT NULL,
    asset_pk INTEGER NOT NULL,
    side TEXT NOT NULL CHECK (side IN ('buy', 'sell')),
    quantity REAL NOT NULL CHECK (quantity > 0),
    reference_price REAL NOT NULL,
    fill_price REAL NOT NULL,
    notional REAL NOT NULL,
    fee REAL NOT NULL,
    slippage REAL NOT NULL,
    cost REAL NOT NULL,
    PRIMARY KEY (case_pk, fill_id),
    FOREIGN KEY (case_pk) REFERENCES cases(case_pk),
    FOREIGN KEY (case_pk, decision_id) REFERENCES decisions(case_pk, decision_id),
    FOREIGN KEY (asset_pk) REFERENCES assets(asset_pk)
) WITHOUT ROWID;
CREATE TABLE case_benchmarks (
    case_pk INTEGER NOT NULL,
    benchmark_case_pk INTEGER NOT NULL,
    benchmark_type TEXT NOT NULL,
    is_ex_post INTEGER NOT NULL DEFAULT 0 CHECK (is_ex_post IN (0, 1)),
    CHECK (case_pk <> benchmark_case_pk),
    PRIMARY KEY (case_pk, benchmark_case_pk, benchmark_type),
    FOREIGN KEY (case_pk) REFERENCES cases(case_pk),
    FOREIGN KEY (benchmark_case_pk) REFERENCES cases(case_pk)
) WITHOUT ROWID;
CREATE TABLE input_prices (
    asset_pk INTEGER NOT NULL,
    timestamp TEXT NOT NULL,
    close REAL NOT NULL,
    open REAL,
    high REAL,
    low REAL,
    volume REAL,
    adj_close REAL,
    dividends REAL,
    stock_splits REAL,
    capital_gains REAL,
    extras_json TEXT,
    PRIMARY KEY (asset_pk, timestamp),
    FOREIGN KEY (asset_pk) REFERENCES assets(asset_pk)
) WITHOUT ROWID;
"""

V3_ASSETS = (
    (1, "N1", "N1", "NF", "NYSE", "USD", "fixture", "NF", "adjusted_close", "NYSE"),
    (2, "F2", "F2", "FLOW", "NYSE", "USD", "fixture", "FLOW", "adjusted_close", "NYSE"),
    (3, "M3", "M3", "M3", "NYSE", "USD", "fixture", "M3", "adjusted_close", "NYSE"),
    (4, "M4", "M4", "M4", "NYSE", "USD", "fixture", "M4", "adjusted_close", "NYSE"),
)

# (case_pk, case_id, label, parameters_json, kind)
V3_CASES = (
    (1, "V2NF", "NF", "{\"window\": 21}", "TREND"),
    (2, "V2FLOW", "FLOW", None, "TREND"),
    (3, "V2MULTI", "MULTI", None, "TREND"),
    (4, "V2PRE", "PRE", None, "BH"),
)

# (case_pk, asset_pk, role)
V3_CASE_ASSETS = (
    (1, 1, "trade"),
    (2, 2, "trade"),
    (3, 3, "trade"),
    (3, 4, "trade"),
    (4, 1, "trade"),
)

# (case_pk, timestamp, nav, cash, performance_index, external_flow,
#  actual_exposure, target_exposure, is_prestart)
# Stored performance indices are deliberately not the v1 NAV-derived values:
# v3 must return the authoritative stored series verbatim.
V3_STATE = (
    (1, "2019-12-30", 1_000_000.0, 1_000_000.0, 137.13, 0.0, 0.0, None, 1),
    (1, "2020-01-02", 1_012_345.67, 250_000.0, 140.0, 0.0, 0.75, 0.75, 0),
    (1, "2020-01-03", 987_654.32, 240_000.0, 136.4, 0.0, 0.74, 0.72, 0),
    (2, "2020-02-03", 500_000.0, 500_000.0, 100.0, 0.0, 0.0, None, 1),
    (2, "2020-02-04", 525_000.0, 25_000.0, 105.5, 25_000.0, 0.95, 0.95, 0),
    (2, "2020-02-05", 510_000.0, 10_000.0, 104.25, -10_000.0, 0.98, 0.98, 0),
    (3, "2020-03-02", 200_000.0, 200_000.0, 100.0, 0.0, 0.0, None, 1),
    (3, "2020-03-03", 201_000.0, 1_000.0, 100.5, 0.0, 0.4975, 0.6975, 0),
    (3, "2020-03-04", 199_000.0, 1_000.0, 99.5, 0.0, 0.99, 0.99, 0),
    (4, "2020-04-01", 300_000.0, 300_000.0, 100.0, 0.0, 0.0, None, 1),
)

# Sparse snapshot: only nonzero holdings. (case_pk, timestamp, asset_pk,
# quantity, market_value, actual_weight, valuation_price_override)
V3_HOLDINGS = (
    (1, "2020-01-02", 1, 7_500.0, 759_259.25, 0.75, None),
    (1, "2020-01-03", 1, 7_500.0, 740_625.0, 0.74, 98.75),
    (3, "2020-03-03", 3, 100.0, 100_000.0, 0.4975, None),
    (3, "2020-03-04", 3, 101.0, 99_000.0, 0.4975, 980.1980198019802),
    (3, "2020-03-04", 4, 50.0, 99_000.0, 0.4925, None),
)

V3_BENCHMARKS = (
    (1, 4, "BH", 0),
    (3, 4, "matched_exposure", 1),
)

V3_DECISIONS = (
    (1, 1, "2020-01-03", "rebalance", None, 0.75, "{\"sampled_return\": 0.01}"),
    (1, 2, "2020-01-06", "hold", "no change", 0.75, "{}"),
)

V3_TARGETS = (
    (1, 1, 1, 0.75),
    (1, 2, 1, 0.75),
)

V3_FILLS = (
    (1, 1, None, "2020-01-02", 1, "buy", 7_500.0, 101.2, 101.23,
     759_259.25, 1.25, 0.5, 1.75),
    (1, 2, None, "2020-01-03", 1, "sell", 100.0, 99.4, 99.5,
     9_950.0, 0.25, 0.5, 0.75),
)

V3_PRICES = (
    (1, "2020-01-02", 101.23),
    (1, "2020-01-03", 99.5),
    (3, "2020-03-03", 1_000.0),
    (4, "2020-03-04", 1_980.0),
)


def _insert_cases(conn: sqlite3.Connection, cases: tuple[tuple[Any, ...], ...]) -> None:
    for case_id, asset_id, params in cases:
        conn.execute(
            "INSERT INTO case_catalog (case_id, strategy_id, revision, label, "
            "parameters_json, start_date, end_date, currency, asset_id, "
            "benchmark_case_id, case_kind, case_index) "
            "VALUES (?, 'gold_trend_research', 'r01', ?, ?, '2019-12-30', "
            "'2020-06-30', 'USD', ?, NULL, 'single', 1)",
            (case_id, case_id, params, asset_id),
        )


def _insert_positions(conn: sqlite3.Connection) -> None:
    conn.executemany(
        "INSERT INTO position_weights (case_id, timestamp, equity, cash, "
        "target_weight, actual_weight, price, quantity) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        OPTIMIZED_POSITIONS,
    )


def _insert_assets(conn: sqlite3.Connection) -> None:
    conn.executemany("INSERT INTO assets VALUES (?, ?, ?, ?, ?, ?)", ASSETS)


def _insert_metadata(conn: sqlite3.Connection) -> None:
    conn.executemany(
        "INSERT INTO run_metadata (key, value_json) VALUES (?, ?)",
        (
            ("contract_version", json.dumps("1.2")),
            ("optimized_json", json.dumps({"equity_flow_cases": 1, "equity_no_flow_cases": 3})),
            ("raw_text", "not json"),
        ),
    )


def _build_optimized(path: Any, *, with_views: bool) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.executescript(BASE_SCHEMA)
    for statement in _EXTENSION_DDL:
        conn.execute(statement)
    if with_views:
        for statement in _VIEW_DDL:
            conn.execute(statement)
    _insert_assets(conn)
    _insert_cases(conn, OPTIMIZED_CASES)
    _insert_positions(conn)
    conn.executemany("INSERT INTO equity_prestart VALUES (?, ?, ?, ?, ?)", PRESTART)
    conn.executemany("INSERT INTO equity_flow_index VALUES (?, ?, ?, ?, ?)", FLOW_ROWS)
    conn.executemany(
        "INSERT INTO holdings_single_asset (case_id, asset_id) VALUES (?, ?)",
        (("NF", "A1"), ("FLOW", "F1")),
    )
    conn.executemany("INSERT INTO holdings_multi_asset VALUES (?, ?, ?, ?, ?, ?, ?, ?)", HOLDINGS_MULTI)
    _insert_metadata(conn)
    conn.commit()
    return conn


def _build_legacy(path: Any) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.executescript(BASE_SCHEMA)
    conn.executescript(LEGACY_EXTRA_SCHEMA)
    _insert_assets(conn)
    _insert_cases(conn, LEGACY_CASES)
    conn.executemany(
        "INSERT INTO position_weights (case_id, timestamp, equity, cash, "
        "target_weight, actual_weight, price, quantity) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        LEGACY_POSITIONS,
    )
    conn.executemany("INSERT INTO equity_curves VALUES (?, ?, ?, ?, ?)", LEGACY_CURVES)
    conn.executemany("INSERT INTO holdings VALUES (?, ?, ?, ?, ?, ?, ?, ?)", LEGACY_HOLDINGS)
    _insert_metadata(conn)
    conn.commit()
    return conn


def _build_v3(path: Any) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.executescript(V3_SCHEMA)
    conn.execute("PRAGMA user_version = 3")
    conn.executemany("INSERT INTO assets VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", V3_ASSETS)
    conn.executemany(
        "INSERT INTO cases (case_pk, case_id, label, kind, strategy_id, revision, "
        "parameters_json, start_date, end_date, currency, initial_cash, "
        "initial_performance, metric_basis) VALUES "
        "(?, ?, ?, ?, 'gold_trend_research', 'r01', ?, '2019-12-30', "
        "'2020-06-30', 'USD', 1000000.0, 100.0, 'nav')",
        [
            (case_pk, case_id, label, kind, params if params is not None else "{}")
            for case_pk, case_id, label, params, kind in V3_CASES
        ],
    )
    conn.executemany("INSERT INTO case_assets VALUES (?, ?, ?)", V3_CASE_ASSETS)
    conn.executemany(
        "INSERT INTO case_state (case_pk, timestamp, nav, cash, "
        "performance_index, external_flow, actual_exposure, target_exposure, "
        "is_prestart) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        V3_STATE,
    )
    conn.executemany(
        "INSERT INTO asset_holdings VALUES (?, ?, ?, ?, ?, ?, ?)", V3_HOLDINGS
    )
    conn.executemany(
        "INSERT INTO case_benchmarks VALUES (?, ?, ?, ?)", V3_BENCHMARKS
    )
    conn.executemany(
        "INSERT INTO decisions VALUES (?, ?, ?, ?, ?, ?, ?)", V3_DECISIONS
    )
    conn.executemany(
        "INSERT INTO decision_targets VALUES (?, ?, ?, ?)", V3_TARGETS
    )
    conn.executemany(
        "INSERT INTO fills VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        V3_FILLS,
    )
    conn.executemany(
        "INSERT INTO input_prices (asset_pk, timestamp, close) VALUES (?, ?, ?)",
        V3_PRICES,
    )
    _insert_metadata(conn)
    conn.execute(
        "INSERT INTO run_metadata (key, value_json) VALUES (?, ?)",
        ("execution_status", json.dumps("completed")),
    )
    conn.commit()
    return conn


@pytest.fixture()
def optimized_archive(tmp_path: Any) -> Iterator[sqlite3.Connection]:
    conn = _build_optimized(tmp_path / "optimized.sqlite", with_views=True)
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture()
def physical_only_archive(tmp_path: Any) -> Iterator[sqlite3.Connection]:
    conn = _build_optimized(tmp_path / "physical.sqlite", with_views=False)
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture()
def legacy_archive(tmp_path: Any) -> Iterator[sqlite3.Connection]:
    conn = _build_legacy(tmp_path / "legacy.sqlite")
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture()
def v3_archive(tmp_path: Any) -> Iterator[sqlite3.Connection]:
    conn = _build_v3(tmp_path / "v3.sqlite")
    try:
        yield conn
    finally:
        conn.close()


def _view_equity(conn: sqlite3.Connection, case_id: str) -> list[tuple[Any, ...]]:
    return [
        tuple(row)
        for row in conn.execute(
            "SELECT timestamp, equity, performance_index, external_flow "
            "FROM equity_curves WHERE case_id = ? ORDER BY timestamp",
            (case_id,),
        )
    ]


def _view_holdings(conn: sqlite3.Connection, case_id: str) -> list[tuple[Any, ...]]:
    return [
        tuple(row)
        for row in conn.execute(
            "SELECT case_id, timestamp, asset_id, quantity, market_value, "
            "actual_weight, price, NULL FROM holdings "
            "WHERE case_id = ? ORDER BY timestamp, asset_id",
            (case_id,),
        )
    ]


def _v3_state(conn: sqlite3.Connection, case_id: str) -> list[tuple[Any, ...]]:
    return [
        tuple(row)
        for row in conn.execute(
            "SELECT s.timestamp, s.nav, s.performance_index, s.external_flow "
            "FROM case_state AS s JOIN cases AS c ON c.case_pk = s.case_pk "
            "WHERE c.case_id = ? ORDER BY s.timestamp",
            (case_id,),
        )
    ]


def _v3_holdings(conn: sqlite3.Connection, case_id: str) -> list[tuple[Any, ...]]:
    return [
        tuple(row)
        for row in conn.execute(
            "SELECT c.case_id, s.timestamp, a.asset_id, s.quantity, "
            "s.market_value, s.actual_weight, "
            "COALESCE(s.valuation_price_override, p.close), "
            "s.valuation_price_override "
            "FROM asset_holdings AS s "
            "JOIN cases AS c ON c.case_pk = s.case_pk "
            "JOIN assets AS a ON a.asset_pk = s.asset_pk "
            "LEFT JOIN input_prices AS p ON p.asset_pk = s.asset_pk "
            "AND p.timestamp = s.timestamp "
            "WHERE c.case_id = ? ORDER BY s.timestamp, a.asset_id",
            (case_id,),
        )
    ]


def _as_tuples(rows: Any) -> list[tuple[Any, ...]]:
    return [tuple(row) for row in rows]


def _details(reader: ArchiveReader, sql: str, params: tuple[Any, ...]) -> list[str]:
    return [str(row[-1]) for row in reader.explain(sql, params)]


def _assert_no_temp_btree(details: list[str]) -> None:
    assert not any("TEMP B-TREE" in detail.upper() for detail in details)


def test_detects_optimized_physical_layout(optimized_archive: sqlite3.Connection) -> None:
    layout = ArchiveReader(optimized_archive).layout()
    assert layout.version == 1
    assert layout.schema == "optimized-v1"
    assert layout.equity_source == "prestart"
    assert layout.holdings_source == "split"
    assert layout.equity_prestart and layout.equity_flow_index
    assert layout.holdings_single_asset and layout.holdings_multi_asset
    assert not layout.equity_table and not layout.holdings_table


def test_equity_matches_compatibility_view(optimized_archive: sqlite3.Connection) -> None:
    reader = ArchiveReader(optimized_archive)
    for case_id in ("NF", "FLOW", "MULTI", "PRE"):
        assert _as_tuples(reader.equity(case_id)) == _view_equity(optimized_archive, case_id)


def test_no_flow_index_uses_view_operand_order(optimized_archive: sqlite3.Connection) -> None:
    reader = ArchiveReader(optimized_archive)
    rows = reader.equity("NF")
    anchor = reader.prestart("NF")
    assert anchor is not None
    assert rows[0] == EquityRow("2019-12-30", 1_000_000.0, 137.13, None)
    assert len(rows) == 4
    for row in rows[1:]:
        assert row.performance_index == (137.13 * row.nav) / 1_000_000.0
        assert row.external_flow is None


def test_flow_case_uses_authoritative_index(optimized_archive: sqlite3.Connection) -> None:
    reader = ArchiveReader(optimized_archive)
    assert reader.has_flow("FLOW") is True
    assert reader.has_flow("NF") is False
    rows = reader.equity("FLOW")
    assert rows[0] == EquityRow("2020-02-03", 500_000.0, 100.0, None)
    assert rows[1].performance_index == 100.0
    assert rows[1].external_flow == 25_000.0
    # Stored flow-adjusted values must be returned verbatim, not recomputed.
    assert rows[2].performance_index == 101.23456789012345
    assert rows[2].external_flow == -10_000.0
    assert rows[3].external_flow is None
    assert _as_tuples(rows) == _view_equity(optimized_archive, "FLOW")


def test_prestart_reference_is_shared_and_cached(optimized_archive: sqlite3.Connection) -> None:
    statements: list[str] = []
    optimized_archive.set_trace_callback(statements.append)
    try:
        reader = ArchiveReader(optimized_archive)
        reader.equity("NF")
        reader.equity("NF")
        reader.prestart("NF")
    finally:
        optimized_archive.set_trace_callback(None)
    assert sum("FROM equity_prestart" in statement for statement in statements) == 1
    assert sum("FROM equity_flow_index" in statement for statement in statements) == 1


def test_prestart_only_case_returns_anchor(optimized_archive: sqlite3.Connection) -> None:
    reader = ArchiveReader(optimized_archive)
    assert reader.prestart("PRE") == PrestartRow("2020-04-01", 300_000.0, 100.0, None)
    assert reader.equity("PRE") == [EquityRow("2020-04-01", 300_000.0, 100.0, None)]
    assert reader.holdings("PRE") == []
    assert _as_tuples(reader.equity("PRE")) == _view_equity(optimized_archive, "PRE")


def test_unknown_case_is_empty(optimized_archive: sqlite3.Connection) -> None:
    reader = ArchiveReader(optimized_archive)
    assert reader.equity("MISSING") == []
    assert reader.holdings("MISSING") == []
    assert reader.prestart("MISSING") is None
    assert reader.has_flow("MISSING") is False


def test_missing_prestart_for_position_case_raises(optimized_archive: sqlite3.Connection) -> None:
    reader = ArchiveReader(optimized_archive)
    with pytest.raises(ArchiveReaderError):
        reader.equity("BROKEN")


def test_single_asset_holdings_match_view(optimized_archive: sqlite3.Connection) -> None:
    reader = ArchiveReader(optimized_archive)
    rows = reader.holdings("NF")
    assert _as_tuples(rows) == _view_holdings(optimized_archive, "NF")
    assert all(row.case_id == "NF" and row.asset_id == "A1" for row in rows)
    assert rows[0].market_value == 101.23 * 7_500.0


def test_multi_asset_holdings_match_view_and_keep_nulls(
    optimized_archive: sqlite3.Connection,
) -> None:
    reader = ArchiveReader(optimized_archive)
    rows = reader.holdings("MULTI")
    assert _as_tuples(rows) == _view_holdings(optimized_archive, "MULTI")
    assert [row.asset_id for row in rows] == ["M1", "M2", "M1", "M2"]
    null_row = rows[1]
    assert null_row.quantity is None
    assert null_row.market_value is None
    assert null_row.actual_weight is None
    assert null_row.valuation_price is None
    assert null_row.valuation_price_override is None


def test_physical_only_archive_needs_no_views(physical_only_archive: sqlite3.Connection) -> None:
    reader = ArchiveReader(physical_only_archive)
    assert reader.layout().version == 1
    assert reader.layout().schema == "optimized-v1"
    assert reader.equity("FLOW")[2].performance_index == 101.23456789012345
    assert reader.equity("NF")[0] == EquityRow("2019-12-30", 1_000_000.0, 137.13, None)
    assert _as_tuples(reader.holdings("NF"))[0][3:] == (
        7_500.0,
        101.23 * 7_500.0,
        0.75,
        101.23,
        None,
    )
    assert _as_tuples(reader.holdings("MULTI")) == [
        (case_id, timestamp, asset_id, quantity, market_value, actual_weight, price, None)
        for case_id, timestamp, asset_id, quantity, market_value, actual_weight, _target, price in HOLDINGS_MULTI
    ]


def test_no_flow_query_plan_avoids_temp_btree(optimized_archive: sqlite3.Connection) -> None:
    reader = ArchiveReader(optimized_archive)
    equity_sql, equity_params = reader.equity_sql("NF")
    details = _details(reader, equity_sql, equity_params)
    assert any("position_weights" in detail for detail in details)
    assert any("USING INDEX" in detail.upper() for detail in details)
    _assert_no_temp_btree(details)

    holdings_sql, holdings_params = reader.holdings_sql("NF")
    holdings_details = _details(reader, holdings_sql, holdings_params)
    assert any("position_weights" in detail for detail in holdings_details)
    _assert_no_temp_btree(holdings_details)

    multi_sql, multi_params = reader.holdings_sql("MULTI")
    _assert_no_temp_btree(_details(reader, multi_sql, multi_params))


def test_row_factory_is_normalised(optimized_archive: sqlite3.Connection) -> None:
    optimized_archive.row_factory = sqlite3.Row
    try:
        reader = ArchiveReader(optimized_archive)
        assert _as_tuples(reader.equity("NF")) == _view_equity(optimized_archive, "NF")
        assert reader.case("NF") is not None
        assert reader.case("NF").get("case_id") == "NF"  # type: ignore[union-attr]
    finally:
        optimized_archive.row_factory = None


def test_metadata_and_case_helpers(optimized_archive: sqlite3.Connection) -> None:
    reader = ArchiveReader(optimized_archive)
    assert reader.metadata("contract_version") == "1.2"
    assert reader.metadata("missing", "fallback") == "fallback"
    assert reader.metadata("raw_text") == "not json"
    metadata = reader.run_metadata()
    assert metadata["contract_version"] == "1.2"
    assert metadata["optimized_json"] == {
        "equity_flow_cases": 1,
        "equity_no_flow_cases": 3,
    }
    case = reader.case("NF")
    assert case is not None
    assert case["case_id"] == "NF"
    assert case["asset_id"] == "A1"
    assert reader.case_parameters("NF") == {"window": 252}
    assert reader.case("MISSING") is None
    assert reader.case_parameters("MISSING") == {}
    assert {item["case_id"] for item in reader.cases()} == {
        "NF",
        "FLOW",
        "MULTI",
        "PRE",
        "BROKEN",
    }


def test_legacy_physical_archive_falls_back(legacy_archive: sqlite3.Connection) -> None:
    reader = ArchiveReader(legacy_archive)
    layout = reader.layout()
    assert layout.version == 1
    assert layout.schema == "physical-v1"
    assert layout.equity_source == "table"
    assert layout.holdings_source == "table"
    assert layout.equity_table and layout.holdings_table

    for case_id in ("LNF", "LFLOW"):
        assert _as_tuples(reader.equity(case_id)) == _view_equity(legacy_archive, case_id)
        assert _as_tuples(reader.holdings(case_id)) == _view_holdings(legacy_archive, case_id)

    # Stored legacy index values are authoritative and must not be recomputed.
    lnf = reader.equity("LNF")
    assert lnf[1] == EquityRow("2020-01-02", 1_020_000.0, 56.5, None)
    assert lnf[2].performance_index == 54.25
    assert reader.equity("LFLOW")[2].external_flow == -500.0

    assert reader.has_flow("LNF") is False
    assert reader.has_flow("LFLOW") is True
    assert reader.prestart("LNF") == PrestartRow("2019-12-30", 1_000_000.0, 55.0, None)
    assert reader.holdings("LNF")[1].market_value is None
    assert reader.holdings("LNF")[1].valuation_price is None
    assert reader.holdings("LNF")[1].valuation_price_override is None


def test_legacy_query_plan_avoids_temp_btree(legacy_archive: sqlite3.Connection) -> None:
    reader = ArchiveReader(legacy_archive)
    equity_sql, params = reader.equity_sql("LNF")
    details = _details(reader, equity_sql, params)
    assert any("equity_curves" in detail for detail in details)
    _assert_no_temp_btree(details)

    holdings_sql, holdings_params = reader.holdings_sql("LNF")
    _assert_no_temp_btree(_details(reader, holdings_sql, holdings_params))


def test_v3_detection_is_zero_view_and_without_rowid(v3_archive: sqlite3.Connection) -> None:
    assert v3_archive.execute("PRAGMA user_version").fetchone()[0] == 3
    views = v3_archive.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'view'"
    ).fetchone()[0]
    assert views == 0
    legacy_tables = v3_archive.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' "
        "AND name IN ('position_weights', 'equity_curves', 'holdings', "
        "'equity_prestart', 'equity_flow_index')"
    ).fetchone()[0]
    assert legacy_tables == 0

    layout = ArchiveReader(v3_archive).layout()
    assert layout.version == 3
    assert layout.schema == "physical-v3"
    assert layout.case_table == "cases"
    assert layout.integer_keys is True
    assert layout.case_state and layout.asset_holdings
    assert layout.equity_source == "case_state"
    assert layout.holdings_source == "asset_holdings"
    assert not layout.equity_prestart and not layout.equity_flow_index
    assert not layout.holdings_single_asset and not layout.holdings_multi_asset
    assert not layout.equity_table and not layout.holdings_table
    assert not layout.position_weights

    for table in ("case_state", "asset_holdings"):
        sql = v3_archive.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()[0]
        assert "WITHOUT ROWID" in sql.upper()
    holdings_columns = {
        row[1] for row in v3_archive.execute("PRAGMA table_info(asset_holdings)")
    }
    assert "target_weight" not in holdings_columns
    assert "valuation_price_override" in holdings_columns


def test_v3_equity_returns_stored_authoritative_state(
    v3_archive: sqlite3.Connection,
) -> None:
    reader = ArchiveReader(v3_archive)
    rows = reader.equity("V2NF")
    assert _as_tuples(rows) == _v3_state(v3_archive, "V2NF")
    assert rows[0] == EquityRow("2019-12-30", 1_000_000.0, 137.13, 0.0)
    # v3 must not reinterpret the stored index as a NAV-derived one.
    assert rows[1].performance_index == 140.0
    assert rows[2].performance_index == 136.4
    assert all(row.external_flow == 0.0 for row in rows)
    assert len({row.timestamp for row in rows}) == len(rows)


def test_v3_flow_case_keeps_stored_index_and_flows(v3_archive: sqlite3.Connection) -> None:
    reader = ArchiveReader(v3_archive)
    assert reader.has_flow("V2FLOW") is True
    assert reader.has_flow("V2NF") is False
    rows = reader.equity("V2FLOW")
    assert _as_tuples(rows) == _v3_state(v3_archive, "V2FLOW")
    assert rows[0] == EquityRow("2020-02-03", 500_000.0, 100.0, 0.0)
    assert (rows[1].performance_index, rows[1].external_flow) == (105.5, 25_000.0)
    assert (rows[2].performance_index, rows[2].external_flow) == (104.25, -10_000.0)


def test_v3_prestart_and_prestart_only_case(v3_archive: sqlite3.Connection) -> None:
    reader = ArchiveReader(v3_archive)
    assert reader.prestart("V2NF") == PrestartRow(
        "2019-12-30", 1_000_000.0, 137.13, 0.0
    )
    assert reader.equity("V2PRE") == [
        EquityRow("2020-04-01", 300_000.0, 100.0, 0.0)
    ]
    assert reader.holdings("V2PRE") == []
    assert reader.equity("MISSING") == []
    assert reader.holdings("MISSING") == []
    assert reader.prestart("MISSING") is None


def test_v3_state_rows_are_authoritative(v3_archive: sqlite3.Connection) -> None:
    reader = ArchiveReader(v3_archive)
    rows = reader.state("V2NF")
    assert [tuple(row) for row in rows] == [
        (
            "2019-12-30",
            1_000_000.0,
            1_000_000.0,
            137.13,
            0.0,
            0.0,
            None,
            True,
        ),
        (
            "2020-01-02",
            1_012_345.67,
            250_000.0,
            140.0,
            0.0,
            0.75,
            0.75,
            False,
        ),
        (
            "2020-01-03",
            987_654.32,
            240_000.0,
            136.4,
            0.0,
            0.74,
            0.72,
            False,
        ),
    ]


def test_v3_holdings_are_sparse_with_override(
    v3_archive: sqlite3.Connection,
) -> None:
    reader = ArchiveReader(v3_archive)
    assert _as_tuples(reader.holdings("V2NF")) == _v3_holdings(v3_archive, "V2NF")
    rows = reader.holdings("V2MULTI")
    assert _as_tuples(rows) == _v3_holdings(v3_archive, "V2MULTI")
    assert [(row.timestamp, row.asset_id) for row in rows] == [
        ("2020-03-03", "M3"),
        ("2020-03-04", "M3"),
        ("2020-03-04", "M4"),
    ]
    override_row = rows[1]
    assert override_row.quantity == 101.0
    assert override_row.market_value == 99_000.0
    assert override_row.actual_weight == 0.4975
    assert override_row.valuation_price == 980.1980198019802
    assert override_row.valuation_price_override == 980.1980198019802
    shared_price_row = rows[2]
    assert shared_price_row.valuation_price == 1_980.0
    assert shared_price_row.valuation_price_override is None
    assert not hasattr(shared_price_row, "target_weight")


def test_v3_query_plans_use_primary_keys_and_partial_indexes(
    v3_archive: sqlite3.Connection,
) -> None:
    reader = ArchiveReader(v3_archive)

    equity_sql, equity_params = reader.equity_sql("V2NF")
    details = _details(reader, equity_sql, equity_params)
    assert any("case_state" in detail for detail in details)
    _assert_no_temp_btree(details)

    holdings_sql, holdings_params = reader.holdings_sql("V2NF")
    holdings_details = _details(reader, holdings_sql, holdings_params)
    assert any("asset_holdings" in detail for detail in holdings_details)
    _assert_no_temp_btree(holdings_details)

    flow_details = _details(
        reader,
        "SELECT 1 FROM case_state "
        "WHERE case_pk = ? AND external_flow IS NOT NULL AND external_flow <> 0 "
        "LIMIT 1",
        (2,),
    )
    assert any("case_state" in detail for detail in flow_details)
    _assert_no_temp_btree(flow_details)

    prestart_details = _details(
        reader,
        "SELECT timestamp FROM case_state WHERE case_pk = ? AND is_prestart = 1",
        (1,),
    )
    assert any("case_state_prestart" in detail for detail in prestart_details)
    _assert_no_temp_btree(prestart_details)


def test_v3_fills_prices_assets_and_benchmarks(v3_archive: sqlite3.Connection) -> None:
    reader = ArchiveReader(v3_archive)

    fills = reader.fills("V2NF")
    assert [tuple(row) for row in fills] == [
        (
            "2020-01-02",
            "N1",
            "buy",
            7_500.0,
            101.23,
            1.25,
            759_259.25,
            101.2,
            0.5,
            1.75,
        ),
        (
            "2020-01-03",
            "N1",
            "sell",
            100.0,
            99.5,
            0.25,
            9_950.0,
            99.4,
            0.5,
            0.75,
        ),
    ]
    assert reader.fills("V2PRE") == []

    prices = reader.prices("N1")
    assert [tuple(row) for row in prices] == [
        ("2020-01-02", 101.23),
        ("2020-01-03", 99.5),
    ]
    assert reader.prices("MISSING") == []

    assets = reader.case_assets("V2MULTI")
    assert [row["asset_id"] for row in assets] == ["M3", "M4"]
    assert all(row["role"] == "trade" for row in assets)
    assert assets[0]["symbol"] == "M3"
    assert assets[0]["source"] == "fixture"
    assert assets[0]["price_basis"] == "adjusted_close"

    benchmarks = reader.benchmarks("V2MULTI")
    assert benchmarks == [
        {
            "benchmark_case_id": "V2PRE",
            "benchmark_type": "matched_exposure",
            "is_ex_post": 1,
        }
    ]
    assert reader.benchmarks("V2NF") == [
        {
            "benchmark_case_id": "V2PRE",
            "benchmark_type": "BH",
            "is_ex_post": 0,
        }
    ]


def test_v3_decisions_keep_targets_and_order(v3_archive: sqlite3.Connection) -> None:
    reader = ArchiveReader(v3_archive)
    decisions = reader.decisions("V2NF")
    assert [row.decision_id for row in decisions] == [1, 2]
    assert decisions[0].timestamp == "2020-01-03"
    assert decisions[0].decision_type == "rebalance"
    assert decisions[0].target_exposure == 0.75
    assert json.loads(decisions[0].details_json) == {"sampled_return": 0.01}
    assert decisions[1].reason == "no change"
    assert [tuple(row) for row in reader.decision_targets("V2NF")] == [
        ("2020-01-03", 1, "N1", 0.75),
        ("2020-01-06", 2, "N1", 0.75),
    ]
    assert reader.decisions("MISSING") == []
    assert reader.decision_targets("MISSING") == []


def test_v3_decisions_never_return_stored_sma_values(
    v3_archive: sqlite3.Connection,
) -> None:
    v3_archive.execute(
        "INSERT INTO decisions VALUES (1, 3, '2020-01-07', 'signal_entry', "
        "NULL, 1.0, ?)",
        (
            json.dumps(
                {
                    "signal_date": "2020-01-02",
                    "direction": 1,
                    "sma105": 101.5,
                    "sma": 102.5,
                    "line_break_close": 99.5,
                    "sma105_note": "method reference",
                    "nested": {
                        "sma_105": None,
                        "sma": None,
                        "keep": "value",
                    },
                }
            ),
        ),
    )
    v3_archive.execute(
        "INSERT INTO decisions VALUES (1, 4, '2020-01-08', 'signal_exit', "
        "NULL, 0.0, ?)",
        (json.dumps({"signal_date": "2020-01-03", "direction": 0, "sma": None}),),
    )
    reader = ArchiveReader(v3_archive)
    details = {
        row.decision_id: json.loads(row.details_json)
        for row in reader.decisions("V2NF")
    }
    assert details[3] == {
        "signal_date": "2020-01-02",
        "direction": 1,
        "line_break_close": 99.5,
        "sma105_note": "method reference",
        "nested": {"keep": "value"},
    }
    assert details[4] == {"signal_date": "2020-01-03", "direction": 0}


def test_v3_metadata_keeps_method_identities_without_computed_sma(
    v3_archive: sqlite3.Connection,
) -> None:
    v3_archive.execute(
        "INSERT INTO run_metadata VALUES (?, ?)",
        (
            "indicator_methods_fingerprint",
            json.dumps(
                {
                    "QQQ": {
                        "sma105": "sha256-fingerprint",
                        "sma_105": 101.5,
                        "sma_days": 105,
                        "sma_period": 105,
                        "sma_method": "sma105.v1",
                        "indicator_name": "sma105",
                    }
                }
            ),
        ),
    )
    reader = ArchiveReader(v3_archive)
    assert reader.metadata("indicator_methods_fingerprint") == {
        "QQQ": {
            "sma105": "sha256-fingerprint",
            "sma_days": 105,
            "sma_period": 105,
            "sma_method": "sma105.v1",
            "indicator_name": "sma105",
        }
    }


def test_v3_non_completed_run_is_rejected(v3_archive: sqlite3.Connection) -> None:
    v3_archive.execute(
        "UPDATE run_metadata SET value_json = ? WHERE key = 'execution_status'",
        (json.dumps("failed"),),
    )
    with pytest.raises(ArchiveReaderError, match="execution_status"):
        ArchiveReader(v3_archive)


def test_v3_metadata_and_cases(v3_archive: sqlite3.Connection) -> None:
    reader = ArchiveReader(v3_archive)
    assert reader.metadata("contract_version") == "1.2"
    assert reader.case("V2NF")["case_id"] == "V2NF"  # type: ignore[index]
    assert reader.case("V2NF")["case_pk"] == 1  # type: ignore[index]
    assert reader.case_parameters("V2NF") == {"window": 21}
    assert reader.case_parameters("V2MULTI") == {}
    assert {case["case_id"] for case in reader.cases()} == {
        "V2NF",
        "V2FLOW",
        "V2MULTI",
        "V2PRE",
    }


def test_v3_physical_keys_are_integers(v3_archive: sqlite3.Connection) -> None:
    for table, key in (
        ("cases", "case_pk"),
        ("assets", "asset_pk"),
        ("case_state", "case_pk"),
        ("asset_holdings", "asset_pk"),
        ("fills", "asset_pk"),
        ("input_prices", "asset_pk"),
    ):
        info = {
            row[1]: row[2].upper()
            for row in v3_archive.execute(f"PRAGMA table_info({table})")
        }
        assert info[key] == "INTEGER"
        assert "case_id" not in info or table == "cases"
        assert "asset_id" not in info or table == "assets"
    for table, expected in (
        ("case_state", {"case_pk"}),
        ("asset_holdings", {"case_pk", "timestamp", "asset_pk"}),
        ("case_benchmarks", {"case_pk", "benchmark_case_pk"}),
        ("fills", {"case_pk", "decision_id", "asset_pk"}),
    ):
        targets = {
            row[3]
            for row in v3_archive.execute(f"PRAGMA foreign_key_list({table})")
        }
        assert targets == expected


def test_stale_text_key_case_state_is_rejected(tmp_path: Any) -> None:
    conn = sqlite3.connect(tmp_path / "stale.sqlite")
    conn.executescript(
        """
        CREATE TABLE cases (case_id TEXT PRIMARY KEY, parameters_json TEXT);
        CREATE TABLE case_state (
            case_id TEXT NOT NULL, timestamp TEXT NOT NULL, nav REAL NOT NULL,
            performance_index REAL NOT NULL, actual_exposure REAL NOT NULL,
            is_prestart INTEGER NOT NULL, PRIMARY KEY (case_id, timestamp)
        );
        """
    )
    conn.execute("PRAGMA user_version = 2")
    conn.commit()
    try:
        with pytest.raises(ArchiveReaderError):
            ArchiveReader(conn)
    finally:
        conn.close()

