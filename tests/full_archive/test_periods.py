"""Contract tests for FULL v1.3 regime/underperformance analysis."""

from __future__ import annotations

import csv
import sqlite3
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pytest

from backtest_lab.full_archive.periods import (
    EVENT_REGISTRY,
    METHOD_A,
    METHOD_B,
    PERIOD_COLUMNS,
    REGIME_COLUMNS,
    REGIME_RULE_ID,
    RELATED_PERIOD_LIMIT,
    RELATIVE_PATH_COLUMNS,
    WINDOW_SESSIONS,
    _AlignedSeries,
    _flow_adjusted_index,
    _fixmatch_partner,
    _greedy_select_windows,
    _scan_method_a,
    _scan_method_b,
    build_analysis,
    derive_relative_paths,
)

PRESTART = "2020-02-19"


def _business_days(start: str, count: int) -> list[str]:
    current = date.fromisoformat(start)
    days: list[str] = []
    while len(days) < count:
        if current.weekday() < 5:
            days.append(current.isoformat())
        current += timedelta(days=1)
    return days


def _create_database(
    path: Path,
    cases: list[dict[str, object]],
    curves: dict[str, list[tuple[str, float, float, float | None]]],
    weights: dict[str, list[tuple[str, float]]],
    fills: dict[str, list[tuple]],
    prices: dict[str, list[tuple[str, float]]],
    initial_nav: float = 1_000_000.0,
) -> None:
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE case_catalog (
            case_id TEXT PRIMARY KEY,
            asset_id TEXT,
            case_kind TEXT,
            start_date TEXT,
            end_date TEXT,
            benchmark_case_id TEXT,
            case_index INTEGER
        );
        CREATE TABLE equity_curves (
            case_id TEXT,
            timestamp TEXT,
            equity REAL,
            performance_index REAL,
            external_flow REAL,
            PRIMARY KEY (case_id, timestamp)
        );
        CREATE TABLE position_weights (
            case_id TEXT,
            timestamp TEXT,
            actual_weight REAL,
            PRIMARY KEY (case_id, timestamp)
        );
        CREATE TABLE holdings (
            case_id TEXT,
            timestamp TEXT,
            asset_id TEXT,
            quantity REAL,
            market_value REAL,
            actual_weight REAL,
            target_weight REAL,
            price REAL
        );
        CREATE TABLE fills (
            case_id TEXT,
            fill_id TEXT,
            timestamp TEXT,
            notional REAL,
            fee REAL,
            slippage REAL,
            cost REAL,
            side TEXT,
            PRIMARY KEY (case_id, fill_id)
        );
        CREATE TABLE input_prices (
            asset_id TEXT,
            timestamp TEXT,
            close REAL,
            PRIMARY KEY (asset_id, timestamp)
        );
        CREATE TABLE run_metadata (key TEXT PRIMARY KEY, value_json TEXT);
        """
    )
    connection.executemany(
        "INSERT INTO case_catalog VALUES (?,?,?,?,?,?,?)",
        [
            (
                item["case_id"],
                item["asset_id"],
                item["case_kind"],
                item["start_date"],
                item["end_date"],
                item.get("benchmark_case_id"),
                item["case_index"],
            )
            for item in cases
        ],
    )
    for case_id, rows in curves.items():
        connection.executemany(
            "INSERT INTO equity_curves VALUES (?,?,?,?,?)",
            [(case_id, *row) for row in rows],
        )
    asset_by_case = {str(item["case_id"]): item["asset_id"] for item in cases}
    holding_rows = []
    for case_id, rows in weights.items():
        for row in rows:
            stamp, weight = row[0], row[1]
            asset = row[2] if len(row) > 2 else asset_by_case[case_id]
            holding_rows.append((case_id, stamp, asset, None, None, weight, None, None))
    connection.executemany(
        "INSERT INTO holdings VALUES (?,?,?,?,?,?,?,?)", holding_rows
    )
    fill_rows = []
    for case_id, rows in fills.items():
        for index, row in enumerate(rows):
            stamp, notional, fee, slippage, cost = row[:5]
            side = row[5] if len(row) > 5 else None
            fill_rows.append(
                (case_id, f"f{index:04d}", stamp, notional, fee, slippage, cost, side)
            )
    connection.executemany(
        "INSERT INTO fills VALUES (?,?,?,?,?,?,?,?)", fill_rows
    )
    for asset_id, rows in prices.items():
        connection.executemany(
            "INSERT INTO input_prices VALUES (?,?,?)",
            [(asset_id, *row) for row in rows],
        )
    connection.execute(
        "INSERT INTO run_metadata VALUES ('initial_nav', ?)", (str(initial_nav),)
    )
    connection.commit()
    connection.close()


A_DATES = _business_days("2020-02-20", 13)
A_PI = [100, 100, 90, 95, 100, 100, 95, 90, 90, 100, 100, 85, 85]
A_BH = 100.0
A_PRICES = [101 + index for index in range(len(A_DATES))]


def _a_series_database(path: Path) -> None:
    active_equity = [value * 10_000.0 for value in A_PI]
    _create_database(
        path,
        cases=[
            {
                "case_id": "A__BH",
                "asset_id": "A",
                "case_kind": "BH",
                "start_date": A_DATES[0],
                "end_date": A_DATES[-1],
                "benchmark_case_id": None,
                "case_index": 1,
            },
            {
                "case_id": "A__TREND",
                "asset_id": "A",
                "case_kind": "TREND2",
                "start_date": A_DATES[0],
                "end_date": A_DATES[-1],
                "benchmark_case_id": None,
                "case_index": 2,
            },
            {
                "case_id": "A__CONTRA",
                "asset_id": "A",
                "case_kind": "CONTRA2",
                "start_date": A_DATES[0],
                "end_date": A_DATES[-1],
                "benchmark_case_id": None,
                "case_index": 3,
            },
            {
                "case_id": "A__FIXMATCH_TREND",
                "asset_id": "A",
                "case_kind": "FIX",
                "start_date": A_DATES[0],
                "end_date": A_DATES[-1],
                "benchmark_case_id": "A__TREND",
                "case_index": 4,
            },
            {
                "case_id": "A__FLAT",
                "asset_id": "A",
                "case_kind": "FIX",
                "start_date": A_DATES[0],
                "end_date": A_DATES[-1],
                "benchmark_case_id": None,
                "case_index": 5,
            },
        ],
        curves={
            "A__BH": [(PRESTART, 1_000_000.0, A_BH, None)]
            + [
                (stamp, 1_000_000.0, A_BH, None)
                for stamp in A_DATES
            ],
            "A__TREND": [(PRESTART, 1_000_000.0, 100.0, None)]
            + [
                (stamp, equity, pi, None)
                for stamp, equity, pi in zip(A_DATES, active_equity, A_PI)
            ],
            "A__CONTRA": [(PRESTART, 1_000_000.0, 100.0, None)]
            + [
                (stamp, equity, pi, None)
                for stamp, equity, pi in zip(A_DATES, active_equity, A_PI)
            ],
            "A__FIXMATCH_TREND": [(PRESTART, 1_000_000.0, 100.0, None)]
            + [
                (stamp, equity, pi, None)
                for stamp, equity, pi in zip(A_DATES, active_equity, A_PI)
            ],
            "A__FLAT": [(PRESTART, 1_000_000.0, 100.0, None)]
            + [
                (stamp, 1_000_000.0, 100.0, None)
                for stamp in A_DATES
            ],
        },
        weights={
            case_id: [(PRESTART, 0.5)]
            + [(stamp, 0.5) for stamp in A_DATES]
            for case_id in (
                "A__BH",
                "A__TREND",
                "A__CONTRA",
                "A__FIXMATCH_TREND",
                "A__FLAT",
            )
        },
        fills={
            "A__TREND": [
                (PRESTART, 5.0, 0.05, 0.0, 0.05, "BUY"),
                (A_DATES[0], 10.0, 0.1, 0.05, 0.15, "BUY"),
                (A_DATES[5], 20.0, 0.2, 0.1, 0.3, "SELL"),
                (A_DATES[12], 30.0, 0.3, 0.15, 0.45, "BUY"),
            ]
        },
        prices={
            "A": [(PRESTART, 100.0)]
            + list(zip(A_DATES, [float(value) for value in A_PRICES]))
        },
    )


DAYS_B = _business_days("2020-02-20", 70)


def _b_series_database(path: Path) -> None:
    bh_pi = [100.0 * (1.01**index) for index in range(1, len(DAYS_B) + 1)]
    _create_database(
        path,
        cases=[
            {
                "case_id": "A__BH",
                "asset_id": "A",
                "case_kind": "BH",
                "start_date": DAYS_B[0],
                "end_date": DAYS_B[-1],
                "benchmark_case_id": None,
                "case_index": 1,
            },
            {
                "case_id": "A__TREND",
                "asset_id": "A",
                "case_kind": "TREND2",
                "start_date": DAYS_B[0],
                "end_date": DAYS_B[-1],
                "benchmark_case_id": None,
                "case_index": 2,
            },
        ],
        curves={
            "A__BH": [(PRESTART, 1_000_000.0, 100.0, None)]
            + [
                (stamp, value * 10_000.0, value, None)
                for stamp, value in zip(DAYS_B, bh_pi)
            ],
            "A__TREND": [(PRESTART, 1_000_000.0, 100.0, None)]
            + [(stamp, 1_000_000.0, 100.0, None) for stamp in DAYS_B],
        },
        weights={
            case_id: [(PRESTART, 0.5)] + [(stamp, 0.5) for stamp in DAYS_B]
            for case_id in ("A__BH", "A__TREND")
        },
        fills={},
        prices={
            "A": [(PRESTART, 100.0)]
            + [
                (stamp, 100.0 + index)
                for index, stamp in enumerate(DAYS_B, start=1)
            ]
        },
    )


def _read(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def _header(path: Path) -> list[str]:
    with path.open(encoding="utf-8", newline="") as handle:
        return next(csv.reader(handle))


def _float(value: str) -> float:
    return float(value)


def _expected_mdd(values: list[float]) -> float:
    running = -1e300
    worst = 0.0
    for value in values:
        running = max(running, value)
        worst = min(worst, value / running - 1.0)
    return worst


def test_regime_numeric_metrics_anchor_clip_and_fills(tmp_path: Path) -> None:
    database = tmp_path / "research.sqlite"
    _a_series_database(database)
    metadata = build_analysis(database, tmp_path / "research")

    assert _header(tmp_path / "research" / "regime.csv") == list(REGIME_COLUMNS)
    rows = _read(tmp_path / "research" / "regime.csv")
    trend = [row for row in rows if row["case_id"] == "A__TREND"]
    e07 = next(row for row in trend if row["regime_id"] == "E07")
    assert not [row for row in trend if row["regime_id"] == "E01"]

    assert e07["rule_id"] == REGIME_RULE_ID
    assert e07["n_observations"] == str(len(A_DATES))
    assert e07["start_date"] == A_DATES[0]
    assert e07["end_date"] == A_DATES[-1]
    assert e07["requested_start"] == "2020-02-20"
    assert e07["requested_end"] == "2020-03-23"
    assert e07["is_partial"] == "1"
    assert e07["coverage_status"] == "clipped_end"
    assert e07["anchor_date"] == PRESTART

    assert _float(e07["strategy_return"]) == pytest.approx(A_PI[-1] / 100.0 - 1.0)
    assert _float(e07["benchmark_return"]) == pytest.approx(0.0)
    assert _float(e07["relative_return"]) == pytest.approx(A_PI[-1] / 100.0 - 1.0)
    assert _float(e07["excess_return"]) == pytest.approx(A_PI[-1] / 100.0 - 1.0)
    assert _float(e07["asset_return"]) == pytest.approx(
        A_PRICES[-1] / 100.0 - 1.0
    )
    assert _float(e07["avg_exposure"]) == pytest.approx(0.5)
    assert _float(e07["min_exposure"]) == pytest.approx(0.5)
    assert _float(e07["max_exposure"]) == pytest.approx(0.5)
    assert _float(e07["start_exposure"]) == pytest.approx(0.5)
    assert _float(e07["end_exposure"]) == pytest.approx(0.5)
    assert e07["buy_count"] == "2"
    assert e07["sell_count"] == "1"

    strategy_path = [100.0] + [float(value) for value in A_PI]
    assert _float(e07["max_drawdown"]) == pytest.approx(_expected_mdd(strategy_path))
    assert _float(e07["benchmark_max_drawdown"]) == pytest.approx(0.0)
    assert _float(e07["relative_max_drawdown"]) == pytest.approx(
        _expected_mdd(strategy_path)
    )

    # Fills strictly after the prior anchor and through the clipped end; the
    # event-observation mean NAV is [actual_start, end] by user specification.
    assert e07["fill_count"] == "3"
    assert _float(e07["cost_total"]) == pytest.approx(0.15 + 0.30 + 0.45)
    mean_nav = np.mean([value * 10_000.0 for value in A_PI])
    assert _float(e07["turnover"]) == pytest.approx(60.0 / mean_nav)
    assert _float(e07["cost_ratio"]) == pytest.approx(0.9 / mean_nav)

    bh = next(
        row for row in rows if row["case_id"] == "A__BH" and row["regime_id"] == "E07"
    )
    assert _float(bh["strategy_return"]) == pytest.approx(0.0)
    assert _float(bh["benchmark_return"]) == pytest.approx(0.0)
    assert _float(bh["relative_return"]) == pytest.approx(0.0)
    assert _float(bh["relative_max_drawdown"]) == pytest.approx(0.0)
    assert bh["rule_id"] == REGIME_RULE_ID

    coverage = metadata["artifacts"]["regime.csv"]["coverage"]
    assert coverage["skipped_windows"] > 0
    assert metadata["rule_ids"]["regime"] == REGIME_RULE_ID


def test_method_a_flat_peak_earliest_trough_open_and_rank(tmp_path: Path) -> None:
    database = tmp_path / "research.sqlite"
    _a_series_database(database)
    metadata = build_analysis(database, tmp_path / "research")

    rows = _read(tmp_path / "research" / "underperformance_periods.csv")
    selected = [
        row
        for row in rows
        if row["case_id"] == "A__TREND" and row["method"] == METHOD_A
    ]
    assert [row["rank"] for row in selected] == ["1", "2", "3"]
    first, second, third = selected

    # Deepest episode: flat peak d10, earliest trough d11, never recovered.
    assert first["start_date"] == A_DATES[10]
    assert first["trough_date"] == A_DATES[11]
    assert first["end_date"] == ""
    assert first["recovery_date"] == ""
    assert first["is_open"] == "1"
    assert _float(first["relative_return"]) == pytest.approx(-0.15)
    assert _float(first["max_drawdown"]) == pytest.approx(-0.15)
    assert _float(first["benchmark_max_drawdown"]) == pytest.approx(0.0)
    assert _float(first["relative_max_drawdown"]) == pytest.approx(-0.15)
    assert _float(first["mdd_improvement"]) == pytest.approx(-0.15)
    assert first["period_id"] == f"A__TREND::HWM_RELATIVE::1"
    assert first["window_sessions"] == ""
    assert first["n_observations"] == "3"
    assert first["episode_duration"] == "3"
    assert first["peak_to_trough_duration"] == "2"
    assert first["fill_count"] == "1"
    assert first["buy_count"] == "1"
    assert first["sell_count"] == "0"
    assert _float(first["min_exposure"]) == pytest.approx(0.5)
    assert _float(first["max_exposure"]) == pytest.approx(0.5)
    assert _float(first["cost_total"]) == pytest.approx(0.45)
    assert _float(first["turnover"]) == pytest.approx(30.0 / 850_000.0)
    assert _float(first["cost_ratio"]) == pytest.approx(0.45 / 850_000.0)

    # Equal -10% episodes: earlier trough chronology wins; flat peak is last.
    assert second["start_date"] == A_DATES[1]
    assert second["trough_date"] == A_DATES[2]
    assert second["end_date"] == A_DATES[4]
    assert second["recovery_date"] == A_DATES[4]
    assert second["is_open"] == "0"
    assert _float(second["relative_return"]) == pytest.approx(-0.10)
    assert second["episode_duration"] == "4"
    assert second["peak_to_trough_duration"] == "2"

    assert third["start_date"] == A_DATES[5]
    assert third["trough_date"] == A_DATES[7]  # d8 equals d7: earliest trough
    assert third["recovery_date"] == A_DATES[9]
    assert _float(third["relative_return"]) == pytest.approx(-0.10)
    assert third["episode_duration"] == "5"
    assert third["peak_to_trough_duration"] == "3"

    # Ex-post match uses the approved FIXMATCH case-id sibling, never the
    # primary same-asset BH benchmark.
    assert all(row["is_ex_post_match"] == "1" for row in selected)
    assert all(
        row["matched_comparator_case_id"] == "A__FIXMATCH_TREND"
        for row in selected
    )
    assert all(
        _float(row["matched_return"]) == pytest.approx(_float(row["strategy_return"]))
        for row in selected
    )
    assert all(
        _float(row["matched_excess"]) == pytest.approx(0.0) for row in selected
    )
    assert all(row["related_period_ids"] == "" for row in selected)
    match_rows = [
        row
        for row in rows
        if row["case_id"] == "A__FIXMATCH_TREND" and row["method"] == METHOD_A
    ]
    assert match_rows
    assert all(row["benchmark_case_id"] == "A__BH" for row in match_rows)
    assert all(row["is_ex_post_match"] == "1" for row in match_rows)
    assert all(
        row["matched_comparator_case_id"] == "A__TREND" for row in match_rows
    )
    assert all(
        row["benchmark_case_id"] != "A__TREND" for row in match_rows
    )
    assert metadata["artifacts"]["underperformance_periods.csv"]["coverage"][
        "comparison_cases"
    ] == 4
    assert metadata["artifacts"]["underperformance_periods.csv"]["coverage"][
        "cases_without_periods"
    ] == 1
    assert metadata["artifacts"]["underperformance_periods.csv"]["coverage"][
        "cases_without_periods_sample"
    ] == ["A__FLAT"]


def test_method_b_negative_intervals_nonoverlap_and_cross_window(
    tmp_path: Path,
) -> None:
    database = tmp_path / "research.sqlite"
    _b_series_database(database)
    build_analysis(database, tmp_path / "research")

    rows = _read(tmp_path / "research" / "underperformance_periods.csv")
    selected = [row for row in rows if row["method"] == METHOD_B]
    assert selected
    assert all(_float(row["relative_return"]) < 0.0 for row in selected)
    assert {int(row["window_sessions"]) for row in selected} <= set(WINDOW_SESSIONS)
    assert [row["period_id"] for row in selected] == [
        row["period_id"] for row in selected
    ]  # unique below
    assert len({row["period_id"] for row in selected}) == len(selected)
    for row in selected:
        assert row["n_observations"] == str(int(row["window_sessions"]) + 1)
        assert row["recovery_date"] == ""
        assert row["is_open"] == "0"
        assert row["is_ex_post_match"] == "0"
        assert row["episode_duration"] == ""
        assert row["peak_to_trough_duration"] == ""
        assert row["matched_comparator_case_id"] == ""
        assert row["matched_return"] == ""
        assert row["matched_excess"] == ""
        assert row["buy_count"] == "0"
        assert row["sell_count"] == "0"
        assert row["period_id"] == (
            f"{row['case_id']}::ROLLING_RETURN::{row['window_sessions']}::"
            f"{row['rank']}"
        )

    positions = {
        stamp: index for index, stamp in enumerate([PRESTART, *DAYS_B])
    }
    by_window: dict[int, list[dict[str, str]]] = {}
    for row in selected:
        by_window.setdefault(int(row["window_sessions"]), []).append(row)
    for window_rows in by_window.values():
        for left_index, left in enumerate(window_rows):
            for right in window_rows[left_index + 1 :]:
                left_start = positions[left["start_date"]]
                left_end = positions[left["end_date"]]
                right_start = positions[right["start_date"]]
                right_end = positions[right["end_date"]]
                assert not (
                    left_start < right_end and right_start < left_end
                ), (left, right)

    windows = sorted(by_window)
    assert len(windows) >= 2
    overlaps_across_windows = False
    for first_window in windows:
        for second_window in windows:
            if first_window >= second_window:
                continue
            for left in by_window[first_window]:
                for right in by_window[second_window]:
                    left_start = positions[left["start_date"]]
                    left_end = positions[left["end_date"]]
                    right_start = positions[right["start_date"]]
                    right_end = positions[right["end_date"]]
                    if left_start < right_end and right_start < left_end:
                        overlaps_across_windows = True
    assert overlaps_across_windows

    by_id = {row["period_id"]: row for row in selected}
    for row in selected:
        expected: list[tuple[int, int, str]] = []
        row_start = positions[row["start_date"]]
        row_end = positions[row["end_date"]]
        row_window = int(row["window_sessions"])
        for other in selected:
            other_window = int(other["window_sessions"])
            if other is row or other_window == row_window:
                continue
            if (
                row_start < positions[other["end_date"]]
                and positions[other["start_date"]] < row_end
            ):
                expected.append((other_window, int(other["rank"]), other["period_id"]))
        expected.sort()
        joined = ";".join(item[2] for item in expected[:RELATED_PERIOD_LIMIT])
        assert row["related_period_ids"] == joined
        for period_id in row["related_period_ids"].split(";"):
            if not period_id:
                continue
            assert by_id[period_id]["window_sessions"] != row["window_sessions"]
    assert any(row["related_period_ids"] for row in selected)
    assert not any(
        row["period_id"] in row["related_period_ids"].split(";")
        for row in selected
    )


def test_min_max_exposure_and_buy_sell_counts(tmp_path: Path) -> None:
    dates = _business_days("2020-02-20", 5)
    prestart = "2020-02-19"
    database = tmp_path / "research.sqlite"
    _create_database(
        database,
        cases=[
            {
                "case_id": "A__BH",
                "asset_id": "A",
                "case_kind": "BH",
                "start_date": dates[0],
                "end_date": dates[-1],
                "benchmark_case_id": None,
                "case_index": 1,
            },
            {
                "case_id": "A__TREND",
                "asset_id": "A",
                "case_kind": "TREND2",
                "start_date": dates[0],
                "end_date": dates[-1],
                "benchmark_case_id": None,
                "case_index": 2,
            },
        ],
        curves={
            "A__BH": [(prestart, 1_000_000.0, 100.0, None)]
            + [(stamp, 1_000_000.0, 100.0, None) for stamp in dates],
            "A__TREND": [(prestart, 1_000_000.0, 100.0, None)]
            + [
                (stamp, value * 10_000.0, value, None)
                for stamp, value in zip(dates, [100.0, 100.0, 95.0, 90.0, 100.0])
            ],
        },
        weights={
            "A__BH": [(prestart, 0.5)] + [(stamp, 0.5) for stamp in dates],
            "A__TREND": [
                (prestart, 0.2),
                (dates[0], 0.3),
                (dates[1], 0.8),
                (dates[2], 0.4),
                (dates[3], 0.6),
                (dates[4], 0.5),
            ],
        },
        fills={
            "A__TREND": [
                (prestart, 5.0, 0.05, 0.0, 0.05, "BUY"),
                (dates[0], 10.0, 0.1, 0.0, 0.1, "BUY"),
                (dates[1], 20.0, 0.2, 0.0, 0.2, "SELL"),
                (dates[2], 5.0, 0.05, 0.0, 0.05, "BUY"),
                (dates[3], 7.0, 0.07, 0.0, 0.07, "SELL"),
                (dates[4], 1.0, 0.01, 0.0, 0.01, "BUY"),
            ]
        },
        prices={
            "A": [(prestart, 100.0)]
            + [(stamp, 100.0 + index) for index, stamp in enumerate(dates, 1)]
        },
    )
    build_analysis(database, tmp_path / "research")

    regime = _read(tmp_path / "research" / "regime.csv")
    event = next(
        row
        for row in regime
        if row["case_id"] == "A__TREND" and row["regime_id"] == "E07"
    )
    assert _float(event["avg_exposure"]) == pytest.approx(0.52)
    assert _float(event["min_exposure"]) == pytest.approx(0.3)
    assert _float(event["max_exposure"]) == pytest.approx(0.8)
    assert event["fill_count"] == "5"
    assert event["buy_count"] == "3"
    assert event["sell_count"] == "2"

    periods = _read(tmp_path / "research" / "underperformance_periods.csv")
    episode = next(
        row
        for row in periods
        if row["case_id"] == "A__TREND"
        and row["method"] == METHOD_A
        and row["rank"] == "1"
    )
    assert episode["start_date"] == dates[1]
    assert episode["trough_date"] == dates[3]
    assert episode["end_date"] == dates[4]
    assert _float(episode["min_exposure"]) == pytest.approx(0.4)
    assert _float(episode["max_exposure"]) == pytest.approx(0.8)
    assert episode["fill_count"] == "3"
    assert episode["buy_count"] == "2"
    assert episode["sell_count"] == "1"


def _matched_database(path: Path, sibling_dates: list[str]) -> None:
    dates = _business_days("2020-02-20", 6)
    prestart = "2020-02-19"
    sibling_pi = {
        dates[0]: 100.0,
        dates[1]: 100.0,
        dates[2]: 95.0,
        dates[3]: 96.0,
        dates[4]: 100.0,
        dates[5]: 100.0,
    }
    _create_database(
        path,
        cases=[
            {
                "case_id": "A__BH",
                "asset_id": "A",
                "case_kind": "BH",
                "start_date": dates[0],
                "end_date": dates[-1],
                "benchmark_case_id": None,
                "case_index": 1,
            },
            {
                "case_id": "A__TREND",
                "asset_id": "A",
                "case_kind": "TREND2",
                "start_date": dates[0],
                "end_date": dates[-1],
                "benchmark_case_id": None,
                "case_index": 2,
            },
            {
                "case_id": "A__FIXMATCH_TREND",
                "asset_id": "A",
                "case_kind": "FIX",
                "start_date": dates[0],
                "end_date": dates[-1],
                "benchmark_case_id": "A__BH",
                "case_index": 3,
            },
        ],
        curves={
            "A__BH": [(prestart, 1_000_000.0, 100.0, None)]
            + [(stamp, 1_000_000.0, 100.0, None) for stamp in dates],
            "A__TREND": [(prestart, 1_000_000.0, 100.0, None)]
            + [
                (stamp, value * 10_000.0, value, None)
                for stamp, value in zip(dates, [100.0, 100.0, 90.0, 95.0, 100.0, 100.0])
            ],
            "A__FIXMATCH_TREND": [(prestart, 1_000_000.0, 100.0, None)]
            + [
                (stamp, sibling_pi[stamp] * 10_000.0, sibling_pi[stamp], None)
                for stamp in sibling_dates
            ],
        },
        weights={
            case_id: [(prestart, 0.5)]
            + [(stamp, 0.5) for stamp in dates]
            for case_id in ("A__BH", "A__TREND", "A__FIXMATCH_TREND")
        },
        fills={},
        prices={
            "A": [(prestart, 100.0)]
            + [(stamp, 100.0 + index) for index, stamp in enumerate(dates, 1)]
        },
    )


def test_matched_comparator_exact_interval_and_null(tmp_path: Path) -> None:
    dates = _business_days("2020-02-20", 6)
    complete = tmp_path / "complete.sqlite"
    _matched_database(complete, dates)
    build_analysis(complete, tmp_path / "research")
    rows = _read(tmp_path / "research" / "underperformance_periods.csv")
    episode = next(
        row
        for row in rows
        if row["case_id"] == "A__TREND"
        and row["method"] == METHOD_A
        and row["rank"] == "1"
    )
    assert episode["start_date"] == dates[1]
    assert episode["trough_date"] == dates[2]
    assert episode["is_ex_post_match"] == "1"
    assert episode["matched_comparator_case_id"] == "A__FIXMATCH_TREND"
    # Peak->trough only: 95/100-1, not the later recovery path.
    assert _float(episode["matched_return"]) == pytest.approx(-0.05)
    assert _float(episode["matched_excess"]) == pytest.approx(-0.05)

    incomplete = tmp_path / "incomplete.sqlite"
    _matched_database(incomplete, [stamp for stamp in dates if stamp != dates[2]])
    build_analysis(incomplete, tmp_path / "research-null")
    null_rows = _read(tmp_path / "research-null" / "underperformance_periods.csv")
    null_episode = next(
        row
        for row in null_rows
        if row["case_id"] == "A__TREND"
        and row["method"] == METHOD_A
        and row["rank"] == "1"
    )
    assert null_episode["is_ex_post_match"] == "1"
    assert null_episode["matched_comparator_case_id"] == "A__FIXMATCH_TREND"
    assert null_episode["matched_return"] == ""
    assert null_episode["matched_excess"] == ""


def test_fixmatch_partner_uses_case_id_mapping_only() -> None:
    case_ids = {
        "A__TREND": object(),
        "A__FIXMATCH_TREND": object(),
        "A__CONTRA": object(),
        "A__FLAT": object(),
    }
    assert _fixmatch_partner("A__TREND", case_ids) == "A__FIXMATCH_TREND"
    assert _fixmatch_partner("A__FIXMATCH_TREND", case_ids) == "A__TREND"
    assert _fixmatch_partner("A__CONTRA", case_ids) is None
    assert _fixmatch_partner("A__BH", case_ids) is None


def test_greedy_shared_anchor_allowed_and_internal_overlap_rejected() -> None:
    candidates = [
        {"start_index": 0, "end_index": 21, "rank": 1},
        {"start_index": 21, "end_index": 42, "rank": 2},
        {"start_index": 42, "end_index": 63, "rank": 3},
    ]
    selected = _greedy_select_windows(candidates)
    assert [item["start_index"] for item in selected] == [0, 21, 42]

    overlapping = [
        {"start_index": 0, "end_index": 21, "rank": 1},
        {"start_index": 10, "end_index": 31, "rank": 2},
        {"start_index": 21, "end_index": 42, "rank": 3},
    ]
    selected = _greedy_select_windows(overlapping)
    assert [item["start_index"] for item in selected] == [0, 21]


def test_method_b_window_boundaries() -> None:
    for window in WINDOW_SESSIONS:
        count = window
        dates = tuple(_business_days("2021-01-04", count))
        s_raw = np.linspace(100.0, 90.0, count)
        b_raw = np.full(count, 100.0)
        aligned = _AlignedSeries(
            dates=dates,
            s_raw=s_raw,
            b_raw=b_raw,
            s_index=s_raw,
            b_index=b_raw,
            relative=s_raw / b_raw,
            equity=np.full(count, 1_000_000.0),
            exposure=np.full(count, 0.5),
            index_by_date={stamp: index for index, stamp in enumerate(dates)},
        )
        assert _scan_method_b(aligned, window) == []
        bigger_dates = tuple(_business_days("2021-01-04", count + 1))
        bigger = _AlignedSeries(
            dates=bigger_dates,
            s_raw=np.linspace(100.0, 90.0, count + 1),
            b_raw=np.full(count + 1, 100.0),
            s_index=np.linspace(100.0, 90.0, count + 1),
            b_index=np.full(count + 1, 100.0),
            relative=np.linspace(100.0, 90.0, count + 1) / 100.0,
            equity=np.full(count + 1, 1_000_000.0),
            exposure=np.full(count + 1, 0.5),
            index_by_date={
                stamp: index for index, stamp in enumerate(bigger_dates)
            },
        )
        selected = _scan_method_b(bigger, window)
        assert selected
        assert all(item["window_sessions"] == window for item in selected)


def test_relative_paths_absolute_and_relative_drawdowns(tmp_path: Path) -> None:
    database = tmp_path / "research.sqlite"
    _a_series_database(database)
    build_analysis(database, tmp_path / "research", write_relative_paths=True)

    path = tmp_path / "research" / "relative_paths.csv"
    assert _header(path) == list(RELATIVE_PATH_COLUMNS)
    rows = _read(path)
    trend = [row for row in rows if row["case_id"] == "A__TREND"]
    assert trend[0]["timestamp"] == PRESTART
    assert _float(trend[0]["relative_performance"]) == pytest.approx(1.0)
    assert _float(trend[0]["relative_drawdown"]) == pytest.approx(0.0)
    assert _float(trend[0]["strategy_drawdown"]) == pytest.approx(0.0)
    assert _float(trend[0]["benchmark_drawdown"]) == pytest.approx(0.0)

    assert _float(trend[-1]["relative_performance"]) == pytest.approx(0.85)
    assert _float(trend[-1]["relative_drawdown"]) == pytest.approx(-0.15)
    assert _float(trend[-1]["strategy_drawdown"]) == pytest.approx(-0.15)
    assert _float(trend[-1]["benchmark_drawdown"]) == pytest.approx(0.0)

    bh = [row for row in rows if row["case_id"] == "A__BH"]
    assert len(bh) == len(A_DATES) + 1
    assert all(_float(row["relative_performance"]) == pytest.approx(1.0) for row in bh)
    assert all(_float(row["relative_drawdown"]) == pytest.approx(0.0) for row in bh)


def test_zero_fills_partial_skip_and_metadata(tmp_path: Path) -> None:
    database = tmp_path / "research.sqlite"
    _a_series_database(database)
    metadata = build_analysis(database, tmp_path / "research")

    regime = _read(tmp_path / "research" / "regime.csv")
    contra_regime = [
        row
        for row in regime
        if row["case_id"] == "A__CONTRA" and row["regime_id"] == "E07"
    ][0]
    assert contra_regime["fill_count"] == "0"
    assert _float(contra_regime["turnover"]) == pytest.approx(0.0)
    assert _float(contra_regime["cost_total"]) == pytest.approx(0.0)
    assert _float(contra_regime["cost_ratio"]) == pytest.approx(0.0)

    periods = _read(tmp_path / "research" / "underperformance_periods.csv")
    contra_periods = [row for row in periods if row["case_id"] == "A__CONTRA"]
    assert contra_periods
    assert all(row["fill_count"] == "0" for row in contra_periods)
    assert all(_float(row["turnover"]) == pytest.approx(0.0) for row in contra_periods)
    assert all(_float(row["cost_total"]) == pytest.approx(0.0) for row in contra_periods)

    assert set(metadata["artifacts"]) == {
        "regime.csv",
        "underperformance_periods.csv",
    }
    assert not (tmp_path / "research" / "relative_paths.csv").exists()
    for artifact in metadata["artifacts"].values():
        assert artifact["rows"] > 0
        assert artifact["bytes"] > 0
        assert len(artifact["sha256"]) == 64
        assert artifact["status"] == "completed"
    assert metadata["status"] == "completed"
    assert metadata["artifacts"]["regime.csv"]["coverage"]["partial_rows"] > 0
    assert metadata["artifacts"]["regime.csv"]["coverage"]["skipped_windows"] > 0
    assert metadata["timing"]["phases"]["full_export_seconds"] >= 0.0
    assert metadata["timing"]["baseline"]["comparable"] is False
    assert metadata["timing"]["workload"]["case_curves"] == 5


def test_legacy_relative_paths_flag_writes_third_csv(tmp_path: Path) -> None:
    database = tmp_path / "research.sqlite"
    _a_series_database(database)
    metadata = build_analysis(database, tmp_path / "research", write_relative_paths=True)
    assert set(metadata["artifacts"]) == {
        "regime.csv",
        "underperformance_periods.csv",
        "relative_paths.csv",
    }
    assert (tmp_path / "research" / "relative_paths.csv").is_file()
    assert metadata["rule_ids"]["relative_paths_persisted"] is True


def test_derive_relative_paths_in_memory_matches_csv(tmp_path: Path) -> None:
    database = tmp_path / "research.sqlite"
    _a_series_database(database)
    in_memory = derive_relative_paths(database)
    build_analysis(database, tmp_path / "research", write_relative_paths=True)
    csv_rows = _read(tmp_path / "research" / "relative_paths.csv")
    assert len(in_memory) == len(csv_rows)
    assert [row["timestamp"] for row in in_memory] == [
        row["timestamp"] for row in csv_rows
    ]
    assert in_memory[0]["case_id"] == csv_rows[0]["case_id"]


def test_flow_membership_uses_authoritative_stored_index() -> None:
    adjusted = _flow_adjusted_index(
        np.asarray([1000.0, 1100.0, 1100.0]),
        np.asarray([100.0, 110.0, 110.0]),
        np.asarray([np.nan, 100.0, 0.0]),
    )
    # Any non-zero flow makes the stored equity_flow_index authoritative.
    assert adjusted.tolist() == pytest.approx([100.0, 110.0, 110.0])


def test_no_flow_index_uses_prestart_anchor_formula() -> None:
    adjusted = _flow_adjusted_index(
        np.asarray([1_000_000.0, 1_100_000.0, 990_000.0]),
        np.asarray([100.0, 100.0, 100.0]),
        np.asarray([np.nan, 0.0, 0.0]),
    )
    assert adjusted.tolist() == pytest.approx([100.0, 110.0, 99.0])


def test_event_fill_boundary_inclusive_nav_and_period_start_exclusion(
    tmp_path: Path,
) -> None:
    """Event windows include the first session fill; A/B exclude start fills."""

    dates = _business_days("2020-02-20", 5)
    prestart = "2020-02-19"
    pi = [100.0, 100.0, 90.0, 95.0, 100.0]
    database = tmp_path / "research.sqlite"
    _create_database(
        database,
        cases=[
            {
                "case_id": "A__BH",
                "asset_id": "A",
                "case_kind": "BH",
                "start_date": dates[0],
                "end_date": dates[-1],
                "benchmark_case_id": None,
                "case_index": 1,
            },
            {
                "case_id": "A__TREND",
                "asset_id": "A",
                "case_kind": "TREND2",
                "start_date": dates[0],
                "end_date": dates[-1],
                "benchmark_case_id": None,
                "case_index": 2,
            },
        ],
        curves={
            "A__BH": [(prestart, 1_000_000.0, 100.0, None)]
            + [(stamp, 1_000_000.0, 100.0, None) for stamp in dates],
            "A__TREND": [(prestart, 1_000_000.0, 100.0, None)]
            + [
                (stamp, value * 10_000.0, value, None)
                for stamp, value in zip(dates, pi)
            ],
        },
        weights={
            case_id: [(prestart, 0.5)] + [(stamp, 0.5) for stamp in dates]
            for case_id in ("A__BH", "A__TREND")
        },
        fills={
            "A__TREND": [
                # Anchor-day fill is excluded from the event window.
                (prestart, 5.0, 0.05, 0.0, 0.05),
                # Actual first event observation: included by anchor rule.
                (dates[0], 10.0, 0.10, 0.05, 0.15),
                # Episode start (flat peak): excluded by period (start,end].
                (dates[1], 20.0, 0.20, 0.10, 0.30),
                # Episode end/recovery: included.
                (dates[4], 30.0, 0.30, 0.15, 0.45),
            ]
        },
        prices={
            "A": [(prestart, 100.0)]
            + [(stamp, 100.0 + index) for index, stamp in enumerate(dates, 1)]
        },
    )
    build_analysis(database, tmp_path / "research")

    regime_rows = _read(tmp_path / "research" / "regime.csv")
    event = next(
        row
        for row in regime_rows
        if row["case_id"] == "A__TREND" and row["regime_id"] == "E07"
    )
    assert event["start_date"] == dates[0]
    assert event["end_date"] == dates[-1]
    assert event["anchor_date"] == prestart
    # Anchor-day fill excluded; first-session and later fills included.
    assert event["fill_count"] == "3"
    assert _float(event["cost_total"]) == pytest.approx(0.15 + 0.30 + 0.45)
    event_mean_nav = np.mean(pi) * 10_000.0  # inclusive [start, end]
    assert _float(event["turnover"]) == pytest.approx(60.0 / event_mean_nav)
    assert _float(event["cost_ratio"]) == pytest.approx(0.90 / event_mean_nav)

    period_rows = _read(tmp_path / "research" / "underperformance_periods.csv")
    episode = next(
        row
        for row in period_rows
        if row["case_id"] == "A__TREND"
        and row["method"] == METHOD_A
        and row["rank"] == "1"
    )
    assert episode["start_date"] == dates[1]  # last flat peak
    assert episode["trough_date"] == dates[2]
    assert episode["end_date"] == dates[4]
    assert episode["recovery_date"] == dates[4]
    # Start-date (peak) fill excluded; end-date fill included.
    assert episode["fill_count"] == "1"
    assert _float(episode["cost_total"]) == pytest.approx(0.45)
    period_mean_nav = np.mean(pi[2:]) * 10_000.0  # (start, end]
    assert _float(episode["turnover"]) == pytest.approx(30.0 / period_mean_nav)
    assert _float(episode["cost_ratio"]) == pytest.approx(0.45 / period_mean_nav)
    assert _float(episode["max_drawdown"]) == pytest.approx(-0.10)


def test_hwm_flat_peak_tolerance_non_bit_identical() -> None:
    """A plateau within 1e-12 must still select its last date as the peak."""

    dates = tuple(_business_days("2021-01-04", 8))
    ratio = np.asarray(
        [
            1.0,
            1.0 + 2e-15,
            1.0 - 1e-15,
            1.0 + 5e-16,
            0.9,
            0.9 + 5e-16,
            0.95,
            1.0 - 4e-16,
        ],
        dtype=float,
    )
    aligned = _AlignedSeries(
        dates=dates,
        s_raw=ratio.copy(),
        b_raw=np.ones(len(dates)),
        s_index=ratio * 100.0,
        b_index=np.full(len(dates), 100.0),
        relative=ratio,
        equity=np.full(len(dates), 1_000_000.0),
        exposure=np.full(len(dates), 0.5),
        index_by_date={stamp: index for index, stamp in enumerate(dates)},
    )
    selected = _scan_method_a(aligned)
    assert len(selected) == 1
    episode = selected[0]
    assert dates[episode["peak_index"]] == dates[3]  # last plateau date
    assert dates[episode["trough_index"]] == dates[4]  # earliest equal trough
    assert dates[episode["recovery_index"]] == dates[7]
    assert episode["is_open"] == 0
    assert episode["relative_return"] == pytest.approx(
        0.9 / (1.0 + 2e-15) - 1.0
    )


def test_event_registry_is_fixed_and_inclusive() -> None:
    assert [item["regime_id"] for item in EVENT_REGISTRY] == [
        f"E{index:02d}" for index in range(1, 11)
    ]
    assert EVENT_REGISTRY[0]["requested_start"] == "2007-01-01"
    assert EVENT_REGISTRY[0]["requested_end"] == "2009-12-31"
    assert EVENT_REGISTRY[6]["requested_start"] == "2020-02-20"
    assert EVENT_REGISTRY[7]["requested_end"] == "2020-08-18"
    assert EVENT_REGISTRY[9]["requested_end"] == "2026-11-20"


V3_SCHEMA = """
CREATE TABLE run_metadata (key TEXT PRIMARY KEY, value_json TEXT NOT NULL);
CREATE TABLE assets (
    asset_pk INTEGER PRIMARY KEY, asset_id TEXT NOT NULL UNIQUE,
    asset_key TEXT NOT NULL, symbol TEXT NOT NULL,
    market TEXT NOT NULL, currency TEXT NOT NULL, source TEXT NOT NULL,
    source_symbol TEXT NOT NULL, price_basis TEXT NOT NULL, calendar TEXT
);
CREATE TABLE cases (
    case_pk INTEGER PRIMARY KEY, case_id TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL, kind TEXT NOT NULL,
    strategy_id TEXT NOT NULL, revision TEXT NOT NULL,
    parameters_json TEXT NOT NULL, start_date TEXT NOT NULL,
    end_date TEXT NOT NULL CHECK (end_date >= start_date),
    currency TEXT NOT NULL, initial_cash REAL NOT NULL CHECK (initial_cash > 0),
    initial_performance REAL NOT NULL CHECK (initial_performance > 0),
    metric_basis TEXT NOT NULL, total_return REAL, cagr REAL,
    max_drawdown REAL, sharpe REAL, volatility REAL, calmar REAL,
    avg_exposure REAL, turnover REAL, cost_total REAL,
    metrics_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE case_assets (
    case_pk INTEGER NOT NULL, asset_pk INTEGER NOT NULL, role TEXT NOT NULL,
    PRIMARY KEY (case_pk, asset_pk, role),
    FOREIGN KEY (case_pk) REFERENCES cases(case_pk),
    FOREIGN KEY (asset_pk) REFERENCES assets(asset_pk)
) WITHOUT ROWID;
CREATE TABLE case_benchmarks (
    case_pk INTEGER NOT NULL, benchmark_case_pk INTEGER NOT NULL,
    benchmark_type TEXT NOT NULL,
    is_ex_post INTEGER NOT NULL DEFAULT 0 CHECK (is_ex_post IN (0, 1)),
    CHECK (case_pk <> benchmark_case_pk),
    PRIMARY KEY (case_pk, benchmark_case_pk, benchmark_type)
) WITHOUT ROWID;
CREATE TABLE case_state (
    case_pk INTEGER NOT NULL, timestamp TEXT NOT NULL,
    is_prestart INTEGER NOT NULL CHECK (is_prestart IN (0, 1)),
    nav REAL NOT NULL, cash REAL NOT NULL,
    performance_index REAL NOT NULL,
    external_flow REAL NOT NULL DEFAULT 0,
    actual_exposure REAL NOT NULL, target_exposure REAL,
    PRIMARY KEY (case_pk, timestamp),
    FOREIGN KEY (case_pk) REFERENCES cases(case_pk)
) WITHOUT ROWID;
CREATE UNIQUE INDEX case_state_prestart ON case_state(case_pk)
    WHERE is_prestart = 1;
CREATE TABLE asset_holdings (
    case_pk INTEGER NOT NULL, timestamp TEXT NOT NULL, asset_pk INTEGER NOT NULL,
    quantity REAL NOT NULL CHECK (quantity <> 0), market_value REAL NOT NULL,
    actual_weight REAL NOT NULL, valuation_price_override REAL,
    PRIMARY KEY (case_pk, timestamp, asset_pk)
) WITHOUT ROWID;
CREATE TABLE fills (
    case_pk INTEGER NOT NULL, fill_id INTEGER NOT NULL, decision_id INTEGER,
    timestamp TEXT NOT NULL, asset_pk INTEGER NOT NULL, side TEXT NOT NULL,
    quantity REAL NOT NULL, reference_price REAL NOT NULL,
    fill_price REAL NOT NULL, notional REAL NOT NULL, fee REAL NOT NULL,
    slippage REAL NOT NULL, cost REAL NOT NULL,
    PRIMARY KEY (case_pk, fill_id)
) WITHOUT ROWID;
CREATE TABLE input_prices (
    asset_pk INTEGER NOT NULL, timestamp TEXT NOT NULL, close REAL NOT NULL,
    PRIMARY KEY (asset_pk, timestamp)
) WITHOUT ROWID;
"""


def _create_v3_database(path: Path) -> None:
    """Approved v3 fixture: stored index authoritative, exposure from state."""

    connection = sqlite3.connect(path)
    connection.executescript(V3_SCHEMA)
    connection.execute("PRAGMA user_version = 3")
    connection.execute(
        "INSERT INTO assets VALUES (1, 'A', 'A', 'A', 'NYSE', 'USD', "
        "'fixture', 'A', 'adjusted_close', 'NYSE')"
    )
    for case_pk, (case_id, kind) in enumerate(
        (("A__BH", "BH"), ("A__TREND", "TREND2")), start=1
    ):
        connection.execute(
            "INSERT INTO cases VALUES (?, ?, ?, ?, 'gold_trend_research', "
            "'r01', '{}', ?, ?, 'USD', 1000000.0, 100.0, 'nav', NULL, NULL, "
            "NULL, NULL, NULL, NULL, NULL, NULL, NULL, '{}')",
            (case_pk, case_id, case_id, kind, PRESTART, A_DATES[-1]),
        )
        connection.execute(
            "INSERT INTO case_assets VALUES (?, 1, 'trade')", (case_pk,)
        )
    connection.execute(
        "INSERT INTO case_benchmarks VALUES (2, 1, 'BH', 0)"
    )
    # Stored indices deliberately differ from any NAV ratio; periods must use
    # them verbatim for v3.  BH stays flat; TREND rises 100 -> 112.
    connection.executemany(
        "INSERT INTO case_state VALUES (?, ?, ?, ?, ?, ?, 0, ?, NULL)",
        [
            (1, PRESTART, 1, 1_000_000.0, 1_000_000.0, 100.0, 0.0),
            *[
                (1, stamp, 0, 1_000_000.0, 1_000_000.0, 100.0, 0.0)
                for stamp in A_DATES
            ],
            (2, PRESTART, 1, 1_000_000.0, 1_000_000.0, 100.0, 0.0),
            *[
                (
                    2,
                    stamp,
                    0,
                    1_000_000.0,
                    750_000.0,
                    100.0 + index,
                    0.25,
                )
                for index, stamp in enumerate(A_DATES, start=1)
            ],
        ],
    )
    # Sparse holding rows are irrelevant to exposure here: the aggregate
    # case_state.actual_exposure (0.25) deliberately disagrees with them.
    connection.execute(
        "INSERT INTO asset_holdings VALUES (2, ?, 1, 1.0, 100.0, 0.75, NULL)",
        (A_DATES[0],),
    )
    connection.executemany(
        "INSERT INTO fills VALUES (2, ?, NULL, ?, 1, ?, 1.0, 100.0, 101.0, "
        "100.0, 0.5, 0.25, 0.75)",
        [
            (1, A_DATES[0], "buy"),
            (2, A_DATES[5], "sell"),
            (3, A_DATES[12], "buy"),
        ],
    )
    connection.executemany(
        "INSERT INTO input_prices VALUES (1, ?, ?)",
        [(PRESTART, 100.0)]
        + [
            (stamp, 100.0 + index)
            for index, stamp in enumerate(A_DATES, start=1)
        ],
    )
    connection.execute(
        "INSERT INTO run_metadata VALUES ('initial_nav', '1000000.0')"
    )
    connection.commit()
    connection.close()


def test_v3_analysis_uses_cases_state_and_authoritative_index(
    tmp_path: Path,
) -> None:
    database = tmp_path / "research.sqlite"
    _create_v3_database(database)
    metadata = build_analysis(database, tmp_path / "research")

    regime = _read(tmp_path / "research" / "regime.csv")
    trend = next(
        row
        for row in regime
        if row["case_id"] == "A__TREND" and row["regime_id"] == "E07"
    )
    assert _float(trend["strategy_return"]) == pytest.approx(
        (100.0 + len(A_DATES)) / 100.0 - 1.0
    )
    assert _float(trend["avg_exposure"]) == pytest.approx(0.25)
    assert _float(trend["min_exposure"]) == pytest.approx(0.25)
    assert _float(trend["max_exposure"]) == pytest.approx(0.25)
    assert trend["buy_count"] == "2"
    assert trend["sell_count"] == "1"
    assert _float(trend["benchmark_return"]) == pytest.approx(0.0)
    assert _float(trend["relative_return"]) == pytest.approx(
        (100.0 + len(A_DATES)) / 100.0 - 1.0
    )

    periods = _read(tmp_path / "research" / "underperformance_periods.csv")
    assert all(row["benchmark_case_id"] == "A__BH" for row in periods)
    assert metadata["artifacts"]["underperformance_periods.csv"]["coverage"][
        "comparison_cases"
    ] == 1
    assert metadata["rule_ids"]["relative_paths_persisted"] is False
    assert not (tmp_path / "research" / "relative_paths.csv").exists()
