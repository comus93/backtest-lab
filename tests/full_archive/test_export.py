"""Contract tests for the FULL research exporter (no real archive access)."""

from __future__ import annotations

import csv
import hashlib
import sqlite3
from pathlib import Path

import pytest

from backtest_lab.full_archive.export import (
    ANNUAL_HEADER,
    COMPARISON_HEADER,
    EXPORTER_VERSION,
    REGIME_HEADER,
    SUMMARY_HEADER,
    WEAKNESS_HEADER,
    ExportError,
    export_research,
)

SUMMARY_SOURCE_HEADER = (
    "case_index",
    "case_id",
    "asset",
    "strategy",
    "kind",
    "start_date",
    "end_date",
    "total_return",
    "cagr",
    "volatility",
    "sharpe",
    "max_drawdown",
    "calmar",
    "avg_actual_exposure",
    "annualized_turnover",
    "cost_total",
    "note",
)

COMPARATIVE_SOURCE_HEADER = (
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
    "note",
)

ANNUAL_SOURCE_HEADER = (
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
)

SEGMENTS_SOURCE_HEADER = (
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
)

EXPOSURE_CAPTURE_HEADER = (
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
)

COVARIANCE_HEADER = (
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
)

FILLS_BY_SIGN_HEADER = (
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
)

YEARLY_SOURCE_HEADER = (
    "case_id",
    "asset",
    "symbol",
    "kind",
    "case_label",
    "year",
    "return",
)

EXPECTED_FILES = {
    "summary.csv",
    "comparison.csv",
    "annual.csv",
    "segments.csv",
    "exposure_capture.csv",
    "exposure_return_covariance.csv",
    "fills_by_return_sign.csv",
    "yearly_performance.csv",
    "regime.csv",
    "weakness_events.csv",
}


def _create_table(
    connection: sqlite3.Connection,
    table: str,
    header: tuple[str, ...],
    rows: list[tuple[object, ...]],
) -> None:
    columns = ", ".join(f'"{name}" TEXT' for name in header)
    placeholders = ", ".join("?" for _ in header)
    connection.execute(f'CREATE TABLE "{table}" ({columns})')
    connection.executemany(
        f'INSERT INTO "{table}" VALUES ({placeholders})', rows
    )


def _summary_rows() -> list[tuple[object, ...]]:
    common = ("2020-01-02", "2020-12-31")
    return [
        (
            "2",
            "A__TREND",
            "A",
            "Trend",
            "TREND",
            *common,
            "0.30",
            "0.12",
            "0.18",
            "0.70",
            "-0.25",
            "0.48",
            "0.80",
            "0.03",
            None,
            "second",
        ),
        (
            "1",
            "A__BH",
            "A",
            "Buy & Hold",
            "BH",
            *common,
            "0.10",
            "0.05",
            "0.15",
            "0.60",
            "-0.20",
            "0.25",
            "1.00",
            "0.01",
            "12.5",
            "first",
        ),
        (
            "3",
            "B__BH",
            "B",
            "Buy & Hold",
            "BH",
            *common,
            "0.08",
            "0.04",
            "0.14",
            "0.55",
            "-0.22",
            "0.18",
            "1.00",
            "0.00",
            "0.0",
            "third",
        ),
    ]


def _comparative_rows() -> list[tuple[object, ...]]:
    def row(asset: str, comparison: str) -> tuple[object, ...]:
        return (
            asset,
            comparison,
            "BH",
            "FIX80",
            f"{asset}__BH",
            f"{asset}__FIX80",
            "0.10",
            "0.08",
            "0.02",
            "-0.20",
            "-0.46",
            "0.26",
            "0.60",
            "0.59",
            "0.01",
            "1.00",
            "0.80",
            "0.20",
            "False",
            "comparison-note",
        )

    return [row("B", "BH_vs_FIX80"), row("A", "BH_vs_FIX80")]


def _annual_rows() -> list[tuple[object, ...]]:
    def row(asset: str, year: str, is_partial: str) -> tuple[object, ...]:
        return (
            f"{asset}__BH",
            asset,
            "BH",
            year,
            year,
            f"{year}-01-02",
            f"{year}-12-31",
            "0.10",
            "0.10",
            "-0.12",
            "0.65",
            "0.95",
            "250",
            "12",
            is_partial,
        )

    return [row("A", "2021", "False"), row("B", "2020", "False"), row("A", "2020", "False")]


def _segments_rows() -> list[tuple[object, ...]]:
    def row(asset: str, segment: str, start: str, end: str) -> tuple[object, ...]:
        return (
            f"{asset}__BH",
            asset,
            "BH",
            segment,
            segment,
            start,
            end,
            "0.05",
            "0.02",
            "-0.10",
            "0.50",
            "0.95",
            "100",
            "5",
            "False",
        )

    return [
        row("A", "2021-2022", "2021-01-04", "2022-12-30"),
        row("B", "2020-2021", "2020-01-02", "2021-12-31"),
        row("A", "2020", "2020-01-02", "2020-12-31"),
    ]


def _build_archive(path: Path) -> Path:
    database = path / "research.sqlite"
    connection = sqlite3.connect(database)
    try:
        _create_table(
            connection,
            "source_performance_summary",
            SUMMARY_SOURCE_HEADER,
            _summary_rows(),
        )
        _create_table(
            connection,
            "source_comparative",
            COMPARATIVE_SOURCE_HEADER,
            _comparative_rows(),
        )
        _create_table(
            connection, "source_annual", ANNUAL_SOURCE_HEADER, _annual_rows()
        )
        _create_table(
            connection, "source_segments", SEGMENTS_SOURCE_HEADER, _segments_rows()
        )
        _create_table(
            connection,
            "source_exposure_capture",
            EXPOSURE_CAPTURE_HEADER,
            [
                ("B__BH", "B", "BH", "5", "5", "0.01", "0.02", "0.5", "-0.01", "-0.02", "0.5"),
                ("A__BH", "A", "BH", "6", "4", "0.02", "0.03", "0.7", "-0.02", "-0.03", "0.7"),
            ],
        )
        _create_table(
            connection,
            "source_exposure_return_covariance",
            COVARIANCE_HEADER,
            [
                ("A__BH", "A", "BH", "10", "0.5", "0.001", "0.1", "0.02", "0.0001", "0.02", "0.4"),
                ("B__BH", "B", "BH", "12", "0.6", "0.002", "0.11", "0.03", "0.0002", "0.05", "0.5"),
            ],
        )
        _create_table(
            connection,
            "source_fills_by_return_sign",
            FILLS_BY_SIGN_HEADER,
            [
                ("A__BH", "A", "BH", "zero", "1", "0", "1", "0", "100", "100"),
                ("A__BH", "A", "BH", "positive", "2", "2", "0", "200", "0", "200"),
                ("B__BH", "B", "BH", "negative", "1", "1", "0", "50", "0", "50"),
            ],
        )
        _create_table(
            connection,
            "source_yearly_performance",
            YEARLY_SOURCE_HEADER,
            [
                ("A__BH", "A", "A", "BH", "Buy & Hold", "2021", "0.10"),
                ("A__BH", "A", "A", "BH", "Buy & Hold", "2020", "0.05"),
                ("B__BH", "B", "B", "BH", "Buy & Hold", "2020", "0.04"),
            ],
        )
        connection.commit()
    finally:
        connection.close()
    return database


def _read_csv(path: Path) -> tuple[list[str], list[list[str]]]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    return rows[0], rows[1:]


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _regime_row(regime_id: str, note: str = "note") -> dict[str, object]:
    return {
        "case_id": "A__BH",
        "regime_id": regime_id,
        "rule_id": "drawdown_v1",
        "n_observations": "10",
        "start_date": "2020-02-01",
        "end_date": "2020-03-31",
        "asset_return": "-0.10",
        "strategy_return": "-0.05",
        "benchmark_return": "-0.10",
        "relative_return": "0.05",
        "avg_exposure": "0.5",
        "note": note,
    }


def _weakness_row() -> dict[str, object]:
    return {
        "event_id": "A__BH:drawdown:1",
        "case_id": "A__BH",
        "benchmark_case_id": "",
        "event_type": "DRAWDOWN",
        "rule_id": "weak_v1",
        "start_date": "2020-02-01",
        "trough_date": "2020-03-01",
        "end_date": "2020-04-01",
        "is_open": "False",
        "asset_return": "-0.10",
        "strategy_return": "-0.15",
        "benchmark_return": "-0.10",
        "relative_return": "-0.05",
        "start_exposure": "0.8",
        "end_exposure": "0.4",
    }


def test_exports_contract_headers_order_and_metadata(tmp_path: Path) -> None:
    database = _build_archive(tmp_path)
    original_digest = _digest(database)
    output = tmp_path / "research"

    result = export_research(database, output)

    assert set(result["artifacts"]) == EXPECTED_FILES
    assert result["exporter_version"] == EXPORTER_VERSION
    assert result["status"] == "blocked"
    assert result["analysis_rules"]["regime"]["status"] == "blocked"
    assert result["analysis_rules"]["regime"]["reason"] == "rules_not_defined"
    assert result["analysis_rules"]["weakness"]["status"] == "blocked"
    assert any("regime analysis blocked" in item for item in result["limitations"])
    assert not (output / "manifest.json").exists()
    assert not (output / "verification.json").exists()
    assert _digest(database) == original_digest

    summary_header, summary = _read_csv(output / "summary.csv")
    assert summary_header == list(SUMMARY_HEADER) + ["case_index", "note"]
    assert [row[0] for row in summary] == ["A__BH", "A__TREND", "B__BH"]
    assert summary[1][summary_header.index("cost_total")] == ""
    assert summary[0][summary_header.index("asset_id")] == "A"
    assert summary[0][summary_header.index("turnover")] == "0.01"
    assert summary[0][summary_header.index("note")] == "first"

    comparison_header, comparison = _read_csv(output / "comparison.csv")
    assert comparison_header == list(COMPARISON_HEADER) + [
        "asset",
        "comparison",
        "left_kind",
        "note",
    ]
    assert [row[0] for row in comparison] == [
        "A__BH::A__FIX80",
        "B__BH::B__FIX80",
    ]
    assert comparison[0][comparison_header.index("benchmark_type")] == "FIX80"
    assert comparison[0][comparison_header.index("is_ex_post")] == "False"

    annual_header, annual = _read_csv(output / "annual.csv")
    assert annual_header == list(ANNUAL_HEADER) + [
        "asset",
        "kind",
        "period_label",
        "cagr",
        "n_months",
    ]
    assert [(row[0], row[1]) for row in annual] == [
        ("A__BH", "2020"),
        ("A__BH", "2021"),
        ("B__BH", "2020"),
    ]
    assert annual[0][annual_header.index("n_observations")] == "250"

    segments_header, segments = _read_csv(output / "segments.csv")
    assert segments_header == list(SEGMENTS_SOURCE_HEADER)
    assert [(row[0], row[5]) for row in segments] == [
        ("A__BH", "2020-01-02"),
        ("A__BH", "2021-01-04"),
        ("B__BH", "2020-01-02"),
    ]

    for filename, expected_header in (
        ("exposure_capture.csv", EXPOSURE_CAPTURE_HEADER),
        ("exposure_return_covariance.csv", COVARIANCE_HEADER),
        ("fills_by_return_sign.csv", FILLS_BY_SIGN_HEADER),
        ("yearly_performance.csv", YEARLY_SOURCE_HEADER),
    ):
        header, _ = _read_csv(output / filename)
        assert header == list(expected_header)

    regime_header, regime_rows = _read_csv(output / "regime.csv")
    assert regime_header == list(REGIME_HEADER)
    assert regime_rows == []
    weakness_header, weakness_rows = _read_csv(output / "weakness_events.csv")
    assert weakness_header == list(WEAKNESS_HEADER)
    assert weakness_rows == []

    for filename, metadata in result["artifacts"].items():
        path = output / filename
        assert metadata["path"] == str(path)
        assert metadata["bytes"] == path.stat().st_size
        assert metadata["sha256"] == _digest(path)
        header, rows = _read_csv(path)
        assert metadata["rows"] == len(rows)
        expected_status = (
            "blocked"
            if filename in {"regime.csv", "weakness_events.csv"}
            else "completed"
        )
        assert metadata["status"] == expected_status


def test_blocked_pending_and_completed_zero_event_distinction(
    tmp_path: Path,
) -> None:
    database = _build_archive(tmp_path)

    default = export_research(database, tmp_path / "default")
    assert default["analysis_rules"]["regime"]["status"] == "blocked"
    assert default["analysis_rules"]["regime"]["reason"] == "rules_not_defined"
    assert default["artifacts"]["regime.csv"]["rows"] == 0
    assert default["artifacts"]["regime.csv"]["status"] == "blocked"

    explicit_none = export_research(
        database, tmp_path / "explicit-none", regime_rules=[]
    )
    assert explicit_none["analysis_rules"]["regime"]["status"] == "blocked"
    assert (
        explicit_none["analysis_rules"]["regime"]["reason"]
        == "no_approved_rules"
    )
    header, rows = _read_csv(tmp_path / "explicit-none" / "regime.csv")
    assert header == list(REGIME_HEADER)
    assert rows == []

    pending = export_research(
        database,
        tmp_path / "pending",
        regime_rules=["drawdown_v1"],
        weakness_rules=["weak_v1"],
    )
    assert pending["status"] == "pending"
    assert pending["analysis_rules"]["regime"]["status"] == "pending"
    assert (
        pending["analysis_rules"]["regime"]["reason"]
        == "approved_rules_without_results"
    )
    assert pending["analysis_rules"]["regime"]["rule_ids"] == ["drawdown_v1"]
    assert pending["artifacts"]["regime.csv"]["rows"] == 0
    assert pending["artifacts"]["weakness_events.csv"]["status"] == "pending"

    zero_events = export_research(
        database,
        tmp_path / "zero-events",
        regime_rules=["drawdown_v1"],
        regime_rows=[],
        weakness_rules=["weak_v1"],
        weakness_rows=[],
    )
    assert zero_events["status"] == "completed"
    assert zero_events["analysis_rules"]["regime"]["status"] == "completed"
    assert zero_events["analysis_rules"]["regime"]["reason"] == "no_events"
    assert zero_events["analysis_rules"]["weakness"]["reason"] == "no_events"
    assert zero_events["artifacts"]["regime.csv"]["rows"] == 0
    assert zero_events["artifacts"]["regime.csv"]["status"] == "completed"


def test_approved_conditional_rows_are_written_and_sorted(tmp_path: Path) -> None:
    database = _build_archive(tmp_path)
    output = tmp_path / "research"

    result = export_research(
        database,
        output,
        regime_rules=[{"rule_id": "drawdown_v1", "parameters": {"window": 126}}],
        regime_rows=[_regime_row("r2", "second"), _regime_row("r1", "first")],
        weakness_rules={"weak_v1": {"min_observations": 5}},
        weakness_rows=[_weakness_row()],
    )

    regime_header, regime_rows = _read_csv(output / "regime.csv")
    assert regime_header == list(REGIME_HEADER) + ["note"]
    assert [row[1] for row in regime_rows] == ["r1", "r2"]
    assert regime_rows[0][-1] == "first"
    assert result["analysis_rules"]["regime"]["status"] == "completed"
    assert result["analysis_rules"]["regime"]["rules"] == [
        {"rule_id": "drawdown_v1", "parameters": {"window": 126}}
    ]
    assert result["artifacts"]["regime.csv"]["rows"] == 2

    weakness_header, weakness_rows = _read_csv(output / "weakness_events.csv")
    assert weakness_header == list(WEAKNESS_HEADER)
    assert len(weakness_rows) == 1
    assert weakness_header[0] == "event_id"
    assert weakness_rows[0][0] == "A__BH:drawdown:1"
    assert result["analysis_rules"]["weakness"]["status"] == "completed"
    assert result["analysis_rules"]["weakness"]["rules"] == [
        {"rule_id": "weak_v1", "parameters": {"min_observations": 5}}
    ]


def test_rejects_unapproved_or_malformed_conditional_rows(tmp_path: Path) -> None:
    database = _build_archive(tmp_path)
    unapproved = _regime_row("r1")
    unapproved["rule_id"] = "unknown_v1"

    with pytest.raises(ExportError, match="unapproved rule_id"):
        export_research(
            database,
            tmp_path / "unapproved",
            regime_rules=["drawdown_v1"],
            regime_rows=[unapproved],
        )

    with pytest.raises(ExportError, match="without approved"):
        export_research(
            database,
            tmp_path / "no-rules",
            regime_rows=[_regime_row("r1")],
        )

    missing_column = _regime_row("r1")
    del missing_column["avg_exposure"]
    with pytest.raises(ExportError, match="missing columns"):
        export_research(
            database,
            tmp_path / "missing-column",
            regime_rules=["drawdown_v1"],
            regime_rows=[missing_column],
        )

    inconsistent = _regime_row("r1")
    inconsistent.pop("note")
    with pytest.raises(ExportError, match="columns inconsistent"):
        export_research(
            database,
            tmp_path / "inconsistent",
            regime_rules=["drawdown_v1"],
            regime_rows=[_regime_row("r2"), inconsistent],
        )

    for name in ("unapproved", "no-rules", "missing-column", "inconsistent"):
        assert not (tmp_path / name / "regime.csv").exists()


def test_missing_source_table_fails_before_writing_output(tmp_path: Path) -> None:
    database = _build_archive(tmp_path)
    connection = sqlite3.connect(database)
    try:
        connection.execute("DROP TABLE source_fills_by_return_sign")
        connection.commit()
    finally:
        connection.close()

    output = tmp_path / "research"
    with pytest.raises(ExportError, match="source_fills_by_return_sign"):
        export_research(database, output)
    assert not output.exists()


def test_duplicate_canonical_key_is_rejected(tmp_path: Path) -> None:
    database = _build_archive(tmp_path)
    connection = sqlite3.connect(database)
    try:
        duplicate = list(_summary_rows()[0])
        duplicate[1] = "A__BH"
        placeholders = ", ".join("?" for _ in duplicate)
        connection.execute(
            f"INSERT INTO source_performance_summary VALUES ({placeholders})",
            tuple(duplicate),
        )
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(ExportError, match="duplicate stable key"):
        export_research(database, tmp_path / "research")
