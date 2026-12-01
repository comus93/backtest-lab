"""Mechanical tests for the FULL SQLite migration builder.

All fixtures are synthetic and tiny.  The tests never execute a strategy, never
read the real 71 MB source Run, and never touch the real staging archive.
"""

from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from backtest_lab.full_archive.migrate import ArchiveConflictError, build_archive

INITIAL_NAV = 1_000_000.0
DATES = ("2020-01-03", "2020-01-06", "2020-01-07", "2020-01-08")
PRICES = (100.5, 101.25, 100.75, 102.0)


def _cell(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, float):
        return repr(value)
    return str(value)


def _write_csv(path: Path, header, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(list(header))
        for row in rows:
            writer.writerow([_cell(value) for value in row])


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    digest.update(path.read_bytes())
    return digest.hexdigest()


CASE_HEADER = [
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

PERFORMANCE_HEADER = [
    "case_index",
    "case_id",
    "asset",
    "asset_label",
    "symbol",
    "kind",
    "strategy",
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


def _case_specs():
    return [
        {
            "index": 1,
            "case_id": "AAA__BH",
            "kind": "BH",
            "case_label": "Buy & Hold",
            "target": 1.0,
            "quantity": 1000.0,
            "cash": 899_500.0 - 65.0825,
        },
        {
            "index": 2,
            "case_id": "AAA__FIX60",
            "kind": "FIX",
            "case_label": "Fixed 60/40",
            "target": 0.6,
            "quantity": 600.0,
            "cash": 939_700.0 - 39.0495,
        },
    ]


def _make_source(tmp_path: Path) -> Path:
    source = tmp_path / "runs" / "gold_trend_research" / "r01" / "20261129-0005"
    snapshot = source / "source_snapshot"
    snapshot.mkdir(parents=True)

    snapshot_rows = []
    for timestamp, price in zip(DATES, PRICES):
        snapshot_rows.append(
            [timestamp, 0, price, 0, price + 1, price - 1, price - 0.5, 0, 1000]
        )
    _write_csv(snapshot / "AAA.csv", SNAPSHOT_HEADER, snapshot_rows)
    # provenance.json is a JSON document; it is not a source CSV table.
    (snapshot / "provenance.json").write_text(
        json.dumps({"source": "synthetic", "assets": {"AAA": {}}}, indent=2) + "\n",
        encoding="utf-8",
    )

    specs = _case_specs()
    equity_by_case = {spec["case_id"]: [] for spec in specs}
    positions = []
    for spec in specs:
        for day, (timestamp, price) in enumerate(zip(DATES, PRICES)):
            market = spec["quantity"] * price
            equity = spec["cash"] + market
            equity_by_case[spec["case_id"]].append(equity)
            target = "" if (spec["case_id"] == "AAA__FIX60" and day == 3) else spec["target"]
            positions.append(
                [
                    spec["case_id"],
                    "AAA",
                    "AAA",
                    spec["kind"],
                    spec["case_label"],
                    timestamp,
                    price,
                    target,
                    market / equity,
                    spec["cash"],
                    spec["quantity"],
                    equity,
                ]
            )
    _write_csv(source / "position_weights.csv", POSITION_HEADER, positions)

    equity_rows = []
    for day, timestamp in enumerate(DATES):
        equity_rows.append(
            [timestamp, equity_by_case["AAA__BH"][day], equity_by_case["AAA__FIX60"][day]]
        )
    _write_csv(
        source / "equity_curves.csv",
        ["timestamp", "AAA__BH", "AAA__FIX60"],
        equity_rows,
    )

    fills = []
    costs = {}
    for spec in specs:
        reference = PRICES[0]
        fill_price = reference * 1.0005
        notional = spec["quantity"] * fill_price
        fee = notional * 0.00015
        slippage = abs(fill_price - reference) * spec["quantity"]
        cost = fee + slippage
        costs[spec["case_id"]] = (fee, slippage, cost)
        fills.append(
            [
                spec["case_id"],
                "AAA",
                "AAA",
                spec["kind"],
                spec["case_label"],
                DATES[0],
                "buy",
                spec["quantity"],
                reference,
                fill_price,
                notional,
                fee,
                slippage,
                cost,
            ]
        )
    _write_csv(source / "fills.csv", FILL_HEADER, fills)

    rebalances = []
    for spec in specs:
        rebalances.append(
            [
                spec["case_id"],
                "AAA",
                "AAA",
                spec["kind"],
                spec["case_label"],
                DATES[0],
                "",
                PRICES[0],
                0.0,
                0.0,
                spec["target"],
                0.0,
                "initial",
                spec["target"],
            ]
        )
    _write_csv(source / "rebalance_targets.csv", REBALANCE_HEADER, rebalances)

    catalog = []
    performance = []
    for spec in specs:
        catalog.append(
            [
                spec["index"],
                spec["case_id"],
                "AAA",
                "Alpha",
                "AAA",
                spec["kind"],
                spec["case_label"],
                spec["target"],
                "",
                "",
                False,
                False,
                "",
                "",
                "",
                "",
                "",
                "",
            ]
        )
        fee, slippage, cost = costs[spec["case_id"]]
        performance.append(
            [
                spec["index"],
                spec["case_id"],
                "AAA",
                "Alpha",
                "AAA",
                spec["kind"],
                spec["case_label"],
                DATES[0],
                DATES[-1],
                0.001,
                0.01,
                0.02,
                0.5,
                0.1,
                -0.05,
                0.2,
                spec["target"],
                spec["target"],
                0.01,
                0.01,
                0.0,
                True,
                100.0,
                100.0,
                0.0,
                1,
                1,
                0,
                fee,
                slippage,
                cost,
                100.0,
                0.0,
                0.0,
                0,
            ]
        )
    _write_csv(source / "case_catalog.csv", CASE_HEADER, catalog)
    _write_csv(source / "performance_summary.csv", PERFORMANCE_HEADER, performance)

    _write_csv(
        source / "annual.csv",
        [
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
        ],
        [["AAA__BH", "AAA", "BH", 2020, "FY", DATES[0], DATES[-1], 0.001, 0.01, -0.05, 0.5, 1.0, 4, 1, True]],
    )
    _write_csv(
        source / "comparative.csv",
        [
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
        ],
        [["AAA", "BH_vs_FIX60", "BH", "FIX", "AAA__BH", "AAA__FIX60", 0.01, 0.01, 0.0, -0.05, -0.05, 0.0, 0.5, 0.5, 0.0, 1.0, 0.6, -0.4, False]],
    )
    _write_csv(
        source / "segments.csv",
        [
            "case_id",
            "asset",
            "kind",
            "segment",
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
        ],
        [["AAA__BH", "AAA", "BH", "full", "Full", DATES[0], DATES[-1], 0.001, 0.01, -0.05, 0.5, 1.0, 4, 1, True]],
    )
    _write_csv(
        source / "yearly_performance.csv",
        ["case_id", "asset", "symbol", "kind", "case_label", "year", "return"],
        [["AAA__BH", "AAA", "AAA", "BH", "Buy & Hold", 2020, 0.001]],
    )
    _write_csv(
        source / "exposure_capture.csv",
        [
            "case_id",
            "asset",
            "kind",
            "up_days",
            "down_days",
            "up_exposure_return",
            "up_asset_return",
            "up_capture",
            "down_exposure_return",
            "down_asset_return",
            "down_capture",
        ],
        [["AAA__BH", "AAA", "BH", 2, 1, 0.001, 0.001, 1.0, -0.001, -0.001, 1.0]],
    )
    _write_csv(
        source / "exposure_return_covariance.csv",
        [
            "case_id",
            "asset",
            "kind",
            "observations",
            "prior_exposure_mean",
            "asset_return_mean",
            "prior_exposure_std_pop",
            "asset_return_std_pop",
            "covariance_daily_pop",
            "covariance_252_pop",
            "correlation",
        ],
        [["AAA__BH", "AAA", "BH", 4, 1.0, 0.0, 0.0, 0.01, 0.0, 0.0, 0.0]],
    )
    _write_csv(
        source / "fills_by_return_sign.csv",
        [
            "case_id",
            "asset",
            "kind",
            "sampled_return_sign",
            "fill_count",
            "buys",
            "sells",
            "buy_notional",
            "sell_notional",
            "total_notional",
        ],
        [["AAA__BH", "AAA", "BH", "positive", 1, 1, 0, 100.0, 0.0, 100.0]],
    )

    snapshot_sha = _sha256(snapshot / "AAA.csv")
    provenance_sha = _sha256(snapshot / "provenance.json")
    snapshot_bytes = (snapshot / "AAA.csv").stat().st_size
    provenance_bytes = (snapshot / "provenance.json").stat().st_size

    manifest = {
        "schema_version": 1,
        "run_id": "20261129-0005",
        "strategy_id": "gold_trend_research",
        "revision": "r01",
        "run_directory": "runs/gold_trend_research/r01/20261129-0005",
        "created_at_utc": "2026-11-29T00:00:00+00:00",
        "git": {
            "git_sha": "deadbeef",
            "git_branch": "main",
            "git_dirty": True,
            "dirty_code_sha256": {"concept_engine.py": "abc123"},
        },
        "config": {
            "initial_cash_usd": INITIAL_NAV,
            "start_date": DATES[0],
            "end_date": DATES[-1],
            "dates_inclusive": True,
            "active_dates": len(DATES),
            "declared_costs": {
                "fee_rate_per_side": 0.00015,
                "slippage_price_rate_per_side": 0.0005,
            },
            "assets": [{"asset": "AAA", "symbol": "AAA", "label": "Alpha"}],
            "cash_yield": 0.0,
            "external_cash_flows": None,
            "leverage": False,
            "next_open_execution": False,
            "decision_calendar": "first active Close of each calendar month",
            "target_nav": "pretrade NAV",
        },
        "environment": {"platform": "synthetic", "versions": {"python": "3.12"}},
        "inputs": [
            {
                "symbol": "AAA",
                "asset": "AAA",
                "label": "Alpha",
                "source_path": "synthetic/AAA.csv",
                "sha256": snapshot_sha,
                "bytes": snapshot_bytes,
                "rows": len(DATES),
                "columns": SNAPSHOT_HEADER,
                "coverage_start": DATES[0],
                "coverage_end": DATES[-1],
            }
        ],
        "source_snapshot": {
            "snapshot_directory": "runs/gold_trend_research/r01/20261129-0005/source_snapshot",
            "input_directory": "synthetic",
            "file_count": 2,
            "files": [
                {
                    "path": "AAA.csv",
                    "archived_path": "runs/gold_trend_research/r01/20261129-0005/source_snapshot/AAA.csv",
                    "sha256": snapshot_sha,
                    "bytes": snapshot_bytes,
                },
                {
                    "path": "provenance.json",
                    "archived_path": "runs/gold_trend_research/r01/20261129-0005/source_snapshot/provenance.json",
                    "sha256": provenance_sha,
                    "bytes": provenance_bytes,
                },
            ],
            "byte_for_byte": True,
        },
        "conventions": {
            "ffn": "synthetic FFN basis",
            "exposure": "synthetic exposure basis",
            "equity": "Runtime equity in USD",
            "cost_total": "fee + slippage",
        },
        "caveats": ["Synthetic fixture; no external cash flows."],
        "counts": {"cases_total": len(specs), "assets": 1},
        "validation": {"executed_cases": len(specs)},
    }
    (source / "manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    (source / "verification.json").write_text(
        json.dumps({"status": "passed", "checks": ["synthetic"]}, indent=2) + "\n",
        encoding="utf-8",
    )
    return source


def _table_rows(conn: sqlite3.Connection, table: str):
    cursor = conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid')
    names = [description[0] for description in cursor.description]
    return names, [tuple(row) for row in cursor.fetchall()]


def _csv_content(path: Path):
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        header = next(reader)
        rows = [tuple(row) for row in reader]
    return header, rows


def test_source_tables_are_lossless(tmp_path: Path) -> None:
    source = _make_source(tmp_path)
    staging = tmp_path / "stage" / ".20261129-0006.staging"
    result = build_archive(source, staging, orchestrate=False)
    assert result.status == "db_built"

    root_tables = {
        "annual.csv": "source_annual",
        "case_catalog.csv": "source_case_catalog",
        "comparative.csv": "source_comparative",
        "equity_curves.csv": "source_equity_curves",
        "exposure_capture.csv": "source_exposure_capture",
        "exposure_return_covariance.csv": "source_exposure_return_covariance",
        "fills.csv": "source_fills",
        "fills_by_return_sign.csv": "source_fills_by_return_sign",
        "performance_summary.csv": "source_performance_summary",
        "position_weights.csv": "source_position_weights",
        "rebalance_targets.csv": "source_rebalance_targets",
        "segments.csv": "source_segments",
        "yearly_performance.csv": "source_yearly_performance",
    }
    conn = sqlite3.connect(result.db_path)
    try:
        for relative, table in root_tables.items():
            expected_header, expected_rows = _csv_content(source / relative)
            names, rows = _table_rows(conn, table)
            assert names == expected_header, relative
            assert rows == expected_rows, relative

        expected_header, expected_rows = _csv_content(
            source / "source_snapshot" / "AAA.csv"
        )
        names, rows = _table_rows(conn, "source_snapshot_AAA")
        assert names == expected_header
        assert rows == expected_rows
        assert "Capital Gains" in names
        assert "Dividends" in names
        assert "Stock Splits" in names
    finally:
        conn.close()


def test_case_catalog_and_canonical_rows(tmp_path: Path) -> None:
    source = _make_source(tmp_path)
    staging = tmp_path / "stage" / ".20261129-0006.staging"
    result = build_archive(source, staging, orchestrate=False)
    conn = sqlite3.connect(result.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM case_catalog").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM position_weights").fetchone()[0] == 8
        assert conn.execute("SELECT COUNT(*) FROM holdings").fetchone()[0] == 8
        assert conn.execute("SELECT COUNT(*) FROM equity_curves").fetchone()[0] == 10
        assert conn.execute("SELECT COUNT(*) FROM rebalance_targets").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM performance_metrics").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM input_prices").fetchone()[0] == 4
        assert conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM verification WHERE status = 'fail'").fetchone()[0] == 0
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

        # Empty source cells become NULL in typed canonical fields.
        assert (
            conn.execute(
                "SELECT target_weight FROM position_weights "
                "WHERE case_id='AAA__FIX60' AND timestamp=?",
                (DATES[3],),
            ).fetchone()[0]
            is None
        )
        # External flows were not explicitly zero: no zero filling.
        assert conn.execute(
            "SELECT COUNT(*) FROM equity_curves WHERE external_flow IS NOT NULL"
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_prestart_reference_and_nav_basis(tmp_path: Path) -> None:
    source = _make_source(tmp_path)
    staging = tmp_path / "stage" / ".20261129-0006.staging"
    result = build_archive(source, staging, orchestrate=False)
    conn = sqlite3.connect(result.db_path)
    try:
        prestart = conn.execute(
            "SELECT timestamp, equity, performance_index, external_flow FROM equity_curves "
            "WHERE case_id='AAA__BH' AND performance_index=100.0"
        ).fetchone()
        assert prestart == ("2019-12-31", INITIAL_NAV, 100.0, None)
        first_daily = conn.execute(
            "SELECT timestamp, equity, performance_index FROM equity_curves "
            "WHERE case_id='AAA__BH' ORDER BY timestamp LIMIT 2"
        ).fetchall()
        assert first_daily[0][0] == "2019-12-31"
        assert first_daily[1][0] == DATES[0]
        assert first_daily[1][2] == pytest.approx(first_daily[1][1] * 100.0 / INITIAL_NAV)
        assert conn.execute(
            "SELECT COUNT(*) FROM equity_curves WHERE timestamp = '2019-12-31'"
        ).fetchone()[0] == 2
    finally:
        conn.close()


def test_foreign_keys_and_indexes(tmp_path: Path) -> None:
    source = _make_source(tmp_path)
    staging = tmp_path / "stage" / ".20261129-0006.staging"
    result = build_archive(source, staging, orchestrate=False)
    conn = sqlite3.connect(result.db_path)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO fills (case_id, fill_id, timestamp, asset_id, side) "
                "VALUES ('missing-case', 'F1', '2020-01-02', 'AAA', 'buy')"
            )
        conn.rollback()
        index_names = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'idx_%'"
            )
        }
        assert {
            "idx_position_weights_timestamp",
            "idx_equity_curves_timestamp",
            "idx_fills_timestamp",
            "idx_rebalance_targets_timestamp",
        }.issubset(index_names)
    finally:
        conn.close()


def test_metadata_keeps_sources_and_hashes(tmp_path: Path) -> None:
    source = _make_source(tmp_path)
    staging = tmp_path / "stage" / ".20261129-0006.staging"
    result = build_archive(source, staging, orchestrate=False)
    conn = sqlite3.connect(result.db_path)
    try:
        metadata = dict(conn.execute("SELECT key, value_json FROM run_metadata"))
        assert json.loads(metadata["run_id"]) == "20261129-0006"
        assert json.loads(metadata["profile"]) == "FULL"
        assert json.loads(metadata["contract_version"]) == "1.1"
        assert json.loads(metadata["schema_version"]) == 1
        assert json.loads(metadata["source_run_id"]) == "20261129-0005"
        files = json.loads(metadata["source_files_json"])
        assert files["source_snapshot/AAA.csv"]["sha256"] == _sha256(
            source / "source_snapshot" / "AAA.csv"
        )
        assert files["case_catalog.csv"]["rows"] == 2
        assert files["source_snapshot/AAA.csv"]["header"] == SNAPSHOT_HEADER
        dirty = json.loads(metadata["dirty_code_sha256_json"])
        assert dirty == {"concept_engine.py": "abc123"}
        manifest_text = metadata["source_manifest_json"]
        assert json.loads(manifest_text)["run_id"] == "20261129-0005"
        assert json.loads(metadata["source_provenance_json"])["source"] == "synthetic"
    finally:
        conn.close()


def test_no_overwrite_and_deterministic_reuse(tmp_path: Path) -> None:
    source = _make_source(tmp_path)
    staging = tmp_path / "stage" / ".20261129-0006.staging"
    first = build_archive(source, staging, orchestrate=False)
    first_hash = _sha256(first.db_path)
    first_mtime = first.db_path.stat().st_mtime_ns

    second = build_archive(source, staging, orchestrate=False)
    assert second.reused is True
    assert _sha256(second.db_path) == first_hash
    assert second.db_path.stat().st_mtime_ns == first_mtime

    catalog = source / "case_catalog.csv"
    catalog.write_text(catalog.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    with pytest.raises(ArchiveConflictError):
        build_archive(source, staging, orchestrate=False)
    assert _sha256(first.db_path) == first_hash
