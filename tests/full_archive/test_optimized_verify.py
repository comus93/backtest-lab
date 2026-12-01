"""Synthetic regression tests for the optimized FULL archive verifier.

The fixture is intentionally independent of the real 0005/0006/0007 data: it
builds a small but contract-shaped optimized archive (canonical tables, the
holdings/equity views, the locator table, the seven research outputs) and then
corrupts one contract surface per test.  No real run data is read.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import shutil
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Iterable, Sequence

import pytest

from backtest_lab.full_archive import optimized_verify as ov

CONTRACT_VERSION = "1.2"
SOURCE_RUN_ID = "TEST-SOURCE"
DEST_RUN_ID = "TEST-DEST"
INITIAL_NAV = 1_000_000.0
PRE_DATE = "2007-01-02"
EVENT_IDS = [item["regime_id"] for item in ov.EVENT_REGISTRY]
WINDOWS = (21, 63, 126, 252)
SYMBOLS = ("EEM", "EWJ", "EWY", "GLD", "QQQ", "SLV", "SPY", "USO")
CASES = (
    {
        "case_id": "SPY__BH",
        "asset": "SPY",
        "kind": "BH",
        "label": "Buy & Hold",
        "benchmark": None,
        "case_index": 1,
    },
    {
        "case_id": "SPY__TREND",
        "asset": "SPY",
        "kind": "TREND2",
        "label": "Trend 2",
        "benchmark": "SPY__BH",
        "case_index": 2,
    },
)
CASE_BY_ID = {case["case_id"]: case for case in CASES}
PERF_FIELDS = (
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
)


def _business_days(start: date, count: int) -> list[str]:
    result: list[str] = []
    current = start
    while len(result) < count:
        if current.weekday() < 5:
            result.append(current.isoformat())
        current += timedelta(days=1)
    return result


DATES = _business_days(date(2007, 1, 3), 5004)
ALL_DATES = [PRE_DATE, *DATES]


def _pi(curve: float, index: int) -> float:
    return 100.0 * (1.0 + curve) ** index


BH_PI = [_pi(0.0004, index) for index in range(len(DATES))]
# A slowly varying underperformance path keeps interval returns distinct, so
# deterministic ranking is not dominated by exact floating-point ties.
TREND_PI = [
    100.0
    * (1.0001 ** index)
    * (1.0 + 0.004 * math.sin(index / 11.0))
    for index in range(len(DATES))
]
PRICE = {symbol: [_pi(0.0002 if symbol != "SPY" else 0.0003, index) for index in range(len(DATES))] for symbol in SYMBOLS}
PI_BY_CASE = {"SPY__BH": BH_PI, "SPY__TREND": TREND_PI}


def _close(symbol: str, index: int) -> float:
    return 100.0 if symbol == "SPY" else 50.0


def _equity(pi: float) -> float:
    return pi / 100.0 * INITIAL_NAV


def _write_csv(path: Path, header: Sequence[str], rows: Iterable[Sequence[Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(list(header))
        for row in rows:
            writer.writerow(["" if value is None else value for value in row])


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _rows(path: Path) -> int:
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.reader(handle)
        next(reader, None)
        return sum(1 for _ in reader)


def _header(path: Path) -> list[str]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        return next(csv.reader(handle))


def _parameters(case: dict[str, Any]) -> dict[str, Any]:
    return {
        "asset": case["asset"],
        "asset_label": "S&P 500" if case["asset"] == "SPY" else case["asset"],
        "symbol": case["asset"],
        "kind": case["kind"],
        "case_label": case["label"],
        "fixed_target": 0.6 if case["kind"] == "TREND2" else None,
        "base_case_id": "SPY__BH" if case["kind"] == "TREND2" else None,
        "match_for": None,
        "is_calibrated_match": 0,
        "ex_post_full_sample_match": 0,
        "desired_exposure": None,
        "calibration_target": None,
        "calibration_achieved": None,
        "calibration_difference": None,
        "calibration_achieved_run": None,
        "achieved_exposure_gap_vs_desired": None,
    }


def _positions(case: dict[str, Any]) -> list[tuple[Any, ...]]:
    rows = []
    for index, date_text in enumerate(DATES):
        equity = _equity(PI_BY_CASE[case["case_id"]][index])
        price = PRICE[case["asset"]][index]
        weight = 0.6
        quantity = equity * weight / price
        rows.append(
            (
                case["case_id"],
                case["asset"],
                case["asset"],
                case["kind"],
                case["label"],
                date_text,
                price,
                weight,
                weight,
                equity * (1.0 - weight),
                quantity,
                equity,
            )
        )
    return rows


def _fills(case: dict[str, Any]) -> list[tuple[Any, ...]]:
    rows = []
    indexes = (1, 1000, 3000) if case["kind"] == "TREND2" else (1,)
    for index in indexes:
        date_text = DATES[index]
        price = PRICE[case["asset"]][index]
        quantity = 10.0
        notional = quantity * price
        fee = notional * 0.00015
        slippage = notional * 0.00035
        rows.append(
            (
                case["case_id"],
                case["asset"],
                case["asset"],
                case["kind"],
                case["label"],
                date_text,
                "buy" if index % 2000 else "sell",
                quantity,
                price,
                price,
                notional,
                fee,
                slippage,
                fee + slippage,
            )
        )
    return rows


def _decisions(case: dict[str, Any]) -> list[tuple[Any, ...]]:
    rows = []
    for index in (1, 1000, 3000) if case["kind"] == "TREND2" else (1,):
        rows.append(
            (
                case["case_id"],
                case["asset"],
                case["asset"],
                case["kind"],
                case["label"],
                DATES[index],
                PRICE[case["asset"]][index - 1] if index else PRICE[case["asset"]][index],
                PRICE[case["asset"]][index],
                0.001,
                0.6,
                0.6,
                0.6,
                "monthly",
                0.0,
            )
        )
    return rows


def _metrics(case: dict[str, Any]) -> dict[str, Any]:
    pi = PI_BY_CASE[case["case_id"]]
    fills = _fills(case)
    total_return = pi[-1] / pi[0] - 1.0
    years = len(DATES) / 252.0
    cagr = (1.0 + total_return) ** (1.0 / years) - 1.0 if total_return > -1 else -1.0
    cost = sum(row[13] for row in fills)
    notional = sum(row[10] for row in fills)
    return {
        "total_return": total_return,
        "cagr": cagr,
        "max_drawdown": 0.0,
        "sharpe": 0.0,
        "volatility": 0.0,
        "calmar": 0.0,
        "avg_actual_exposure": 0.6,
        "turnover": notional / INITIAL_NAV,
        "cost_total": cost,
        "sortino": 0.0,
        "avg_target_exposure": 0.6,
        "annualized_turnover": notional / INITIAL_NAV,
        "annualized_turnover_ex_initial": notional / INITIAL_NAV,
        "avg_monthly_turnover": notional / INITIAL_NAV,
        "gross_traded_notional": notional,
        "buy_notional": notional,
        "sell_notional": 0.0,
        "fee_total": sum(row[11] for row in fills),
        "slippage_total": sum(row[12] for row in fills),
        "initial_trade_notional": 0.0,
        "annualized_cost_drag": 0.0,
        "cost_bps_of_traded_notional": 0.0,
        "days_at_lower_bound": 0.0,
        "trade_count": len(fills),
        "buy_count": len(fills),
        "sell_count": 0,
        "turnover_includes_initial_trade": 0,
    }


def _summary_row(case: dict[str, Any]) -> list[Any]:
    metric = _metrics(case)
    return [
        case["case_index"],
        case["case_id"],
        case["asset"],
        "S&P 500" if case["asset"] == "SPY" else case["asset"],
        case["asset"],
        case["kind"],
        case["label"],
        0.6 if case["kind"] == "TREND2" else None,
        "SPY__BH" if case["kind"] == "TREND2" else None,
        None,
        0,
        0,
        DATES[0],
        DATES[-1],
        metric["total_return"],
        metric["cagr"],
        metric["volatility"],
        metric["sharpe"],
        metric["sortino"],
        metric["max_drawdown"],
        metric["calmar"],
        metric["avg_actual_exposure"],
        metric["avg_target_exposure"],
        metric["annualized_turnover"],
        metric["annualized_turnover_ex_initial"],
        metric["avg_monthly_turnover"],
        metric["turnover_includes_initial_trade"],
        metric["gross_traded_notional"],
        metric["buy_notional"],
        metric["sell_notional"],
        metric["trade_count"],
        metric["buy_count"],
        metric["sell_count"],
        metric["fee_total"],
        metric["slippage_total"],
        metric["cost_total"],
        metric["initial_trade_notional"],
        metric["annualized_cost_drag"],
        metric["cost_bps_of_traded_notional"],
        metric["days_at_lower_bound"],
        0,
        0,
        0.0,
        len(_decisions(case)),
        len(_fills(case)),
        _equity(PI_BY_CASE[case["case_id"]][-1]),
        PI_BY_CASE[case["case_id"]][-1],
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
    ]


def _event_rows(case: dict[str, Any]) -> list[list[Any]]:
    rows: list[list[Any]] = []
    benchmark_id = case["benchmark"] or case["case_id"]
    strategy = [100.0, *PI_BY_CASE[case["case_id"]]]
    benchmark = [100.0, *PI_BY_CASE[benchmark_id]]
    equity = [_equity(value) for value in strategy]
    price = [PRICE[case["asset"]][0] * 0.999, *PRICE[case["asset"]]]
    price_map = dict(zip(ALL_DATES, price))
    coverage_start = DATES[0]
    coverage_end = DATES[-1]
    for definition in ov.EVENT_REGISTRY:
        requested_start = definition["requested_start"]
        requested_end = definition["requested_end"]
        clip_start = max(requested_start, coverage_start)
        clip_end = min(requested_end, coverage_end)
        indexes = [
            index for index, date_text in enumerate(ALL_DATES) if clip_start <= date_text <= clip_end
        ]
        if not indexes:
            continue
        start_index, end_index = indexes[0], indexes[-1]
        anchor_index = start_index - 1
        start = ALL_DATES[start_index]
        end = ALL_DATES[end_index]
        anchor = ALL_DATES[anchor_index]
        strategy_return = strategy[end_index] / strategy[anchor_index] - 1.0
        benchmark_return = benchmark[end_index] / benchmark[anchor_index] - 1.0
        relative = (1.0 + strategy_return) / (1.0 + benchmark_return) - 1.0
        if anchor == PRE_DATE:
            asset_return = None  # no adjusted close before the first valuation date
        else:
            asset_anchor = price_map[anchor]
            asset_return = price_map[end] / asset_anchor - 1.0
        strategy_mdd = ov._mdd(strategy[anchor_index : end_index + 1])
        benchmark_mdd = ov._mdd(benchmark[anchor_index : end_index + 1])
        ratio = [strategy[index] / benchmark[index] for index in range(anchor_index, end_index + 1)]
        relative_mdd = ov._mdd(ratio)
        fills = [item for item in _fills(case) if anchor < item[5] <= end]
        notional = sum(item[10] for item in fills)
        cost = sum(item[13] for item in fills)
        nav = [equity[index] for index in range(start_index, end_index + 1)]
        mean_nav = sum(nav) / len(nav) if nav else 0.0
        clipped_start = requested_start < coverage_start
        clipped_end = requested_end > coverage_end
        if clipped_start and clipped_end:
            coverage = "clipped_both"
        elif clipped_start:
            coverage = "clipped_start"
        elif clipped_end:
            coverage = "clipped_end"
        else:
            coverage = "full"
        rows.append(
            [
                case["case_id"],
                definition["regime_id"],
                ov.REGIME_RULE_ID,
                len(indexes),
                start,
                end,
                asset_return,
                strategy_return,
                benchmark_return,
                relative,
                0.6,
                requested_start,
                requested_end,
                int(clipped_start or clipped_end),
                anchor,
                coverage,
                strategy_return - benchmark_return,
                strategy_mdd,
                benchmark_mdd,
                relative_mdd,
                0.6,
                0.6,
                len(fills),
                notional / mean_nav if mean_nav else 0.0,
                cost,
                cost / mean_nav if mean_nav else 0.0,
            ]
        )
    return rows


def _period_rows(case: dict[str, Any]) -> list[list[Any]]:
    benchmark_id = case["benchmark"] or case["case_id"]
    strategy = [100.0, *PI_BY_CASE[case["case_id"]]]
    benchmark = [100.0, *PI_BY_CASE[benchmark_id]]
    equity = [_equity(value) for value in strategy]
    rows: list[list[Any]] = []

    def common(start_index: int, end_index: int, trough_index: int, method: str, rank: int, window: int) -> list[Any]:
        start = ALL_DATES[start_index]
        trough = ALL_DATES[trough_index]
        end = ALL_DATES[end_index]
        result_index = trough_index if method == ov.METHOD_HWM else end_index
        strategy_return = strategy[result_index] / strategy[start_index] - 1.0
        benchmark_return = benchmark[result_index] / benchmark[start_index] - 1.0
        relative = (1.0 + strategy_return) / (1.0 + benchmark_return) - 1.0
        asset_start = PRICE[case["asset"]][max(0, start_index - 1)]
        asset_result = PRICE[case["asset"]][max(0, result_index - 1)]
        strategy_mdd = ov._mdd(strategy[start_index : result_index + 1])
        benchmark_mdd = ov._mdd(benchmark[start_index : result_index + 1])
        relative_mdd = ov._mdd(
            [strategy[index] / benchmark[index] for index in range(start_index, result_index + 1)]
        )
        fills = [item for item in _fills(case) if start < item[5] <= end]
        notional = sum(item[10] for item in fills)
        cost = sum(item[13] for item in fills)
        nav = [equity[index] for index in range(start_index + 1, end_index + 1)]
        mean_nav = sum(nav) / len(nav) if nav else 0.0
        return [
            case["case_id"],
            benchmark_id,
            method,
            rank,
            window if method == ov.METHOD_ROLLING else "",
            (
                f"{case['case_id']}::{method}::{rank}"
                if method == ov.METHOD_HWM
                else f"{case['case_id']}::{method}::{window}::{rank}"
            ),
            start,
            trough,
            end,
            "",
            "0",
            relative,
            strategy_return,
            benchmark_return,
            asset_result / asset_start - 1.0,
            strategy_return - benchmark_return,
            strategy_mdd,
            benchmark_mdd,
            relative_mdd,
            strategy_mdd - benchmark_mdd,
            0.6,
            0.6,
            0.6,
            len(nav),
            len(fills),
            notional / mean_nav if mean_nav else 0.0,
            cost,
            cost / mean_nav if mean_nav else 0.0,
            "0",
        ]

    episodes = ov._hwm_episodes(ALL_DATES, strategy, benchmark)
    episodes.sort(key=lambda item: ov._episode_sort_key(case["case_id"], ALL_DATES, item))
    for rank, episode in enumerate(episodes[:3], start=1):
        peak_index = episode["peak_index"]
        trough_index = episode["trough_index"]
        if episode["recovery_index"] is None:
            end_index = len(ALL_DATES) - 1
            row = common(peak_index, end_index, trough_index, ov.METHOD_HWM, rank, 0)
            row[8] = ""
            row[9] = ""
            row[10] = "1"
        else:
            end_index = episode["recovery_index"]
            row = common(peak_index, end_index, trough_index, ov.METHOD_HWM, rank, 0)
            row[9] = ALL_DATES[end_index]
        rows.append(row)
    for window in WINDOWS:
        selected = ov._interval_episodes(ALL_DATES, strategy, benchmark, window)
        for rank, (start_index, end_index, _relative) in enumerate(selected, start=1):
            ratio = [strategy[index] / benchmark[index] for index in range(start_index, end_index + 1)]
            trough_index = start_index + ratio.index(min(ratio))
            rows.append(common(start_index, end_index, trough_index, ov.METHOD_ROLLING, rank, window))
    rows.sort(
        key=lambda row: (
            row[0],
            row[2],
            0 if row[2] == ov.METHOD_HWM else int(row[4]),
            row[3],
        )
    )
    return rows


def _relative_rows(case: dict[str, Any]) -> list[list[Any]]:
    benchmark_id = case["benchmark"] or case["case_id"]
    strategy = [100.0, *PI_BY_CASE[case["case_id"]]]
    benchmark = [100.0, *PI_BY_CASE[benchmark_id]]
    rows: list[list[Any]] = []
    strategy_peak = None
    benchmark_peak = None
    relative_peak = None
    for index, date_text in enumerate(ALL_DATES):
        strategy_value = strategy[index]
        benchmark_value = benchmark[index]
        relative = strategy_value / benchmark_value
        strategy_peak = strategy_value if strategy_peak is None else max(strategy_peak, strategy_value)
        benchmark_peak = benchmark_value if benchmark_peak is None else max(benchmark_peak, benchmark_value)
        relative_peak = relative if relative_peak is None else max(relative_peak, relative)
        rows.append(
            [
                case["case_id"],
                benchmark_id,
                date_text,
                strategy_value / strategy_peak - 1.0,
                benchmark_value / benchmark_peak - 1.0,
                relative,
                relative / relative_peak - 1.0,
            ]
        )
    return rows


def _annual_rows(case: dict[str, Any]) -> list[list[Any]]:
    rows: list[list[Any]] = []
    strategy = [100.0, *PI_BY_CASE[case["case_id"]]]
    for year in range(2007, 2027):
        indexes = [index for index, date_text in enumerate(DATES) if int(date_text[:4]) == year]
        if not indexes:
            continue
        start_index, end_index = indexes[0], indexes[-1]
        anchor_index = start_index  # ALL_DATES[0] is the pre-start anchor
        start = DATES[start_index]
        end = DATES[end_index]
        value = strategy[end_index + 1] / strategy[anchor_index] - 1.0
        is_partial = int(start != f"{year}-01-01" or end != f"{year}-12-31")
        rows.append(
            [
                case["case_id"],
                case["asset"],
                case["kind"],
                year,
                str(year),
                start,
                end,
                value,
                value,
                0.0,
                0.0,
                0.6,
                len(indexes),
                12,
                is_partial,
            ]
        )
    return rows


def _comparative_rows() -> list[list[Any]]:
    trend = CASE_BY_ID["SPY__TREND"]
    bh = CASE_BY_ID["SPY__BH"]
    left = _metrics(trend)
    right = _metrics(bh)
    return [
        [
            "SPY",
            "TREND2 vs BH",
            "TREND2",
            "BH",
            trend["case_id"],
            bh["case_id"],
            left["cagr"],
            right["cagr"],
            left["cagr"] - right["cagr"],
            left["max_drawdown"],
            right["max_drawdown"],
            left["max_drawdown"] - right["max_drawdown"],
            left["sharpe"],
            right["sharpe"],
            left["sharpe"] - right["sharpe"],
            left["avg_actual_exposure"],
            right["avg_actual_exposure"],
            left["avg_actual_exposure"] - right["avg_actual_exposure"],
            "False",
        ]
    ]


def _build_source_files(source: Path) -> dict[str, Any]:
    _write_csv(
        source / "case_catalog.csv",
        (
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
        ),
        [
            [
                case["case_index"],
                case["case_id"],
                case["asset"],
                "S&P 500",
                case["asset"],
                case["kind"],
                case["label"],
                0.6 if case["kind"] == "TREND2" else "",
                "SPY__BH" if case["kind"] == "TREND2" else "",
                "",
                0,
                0,
                "",
                "",
                "",
                "",
                "",
                "",
            ]
            for case in CASES
        ],
    )
    _write_csv(source / "performance_summary.csv", PERF_FIELDS, [_summary_row(case) for case in CASES])
    position_header = (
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
    )
    _write_csv(source / "position_weights.csv", position_header, (row for case in CASES for row in _positions(case)))
    fill_header = (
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
    )
    _write_csv(source / "fills.csv", fill_header, (row for case in CASES for row in _fills(case)))
    decision_header = (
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
    )
    _write_csv(source / "rebalance_targets.csv", decision_header, (row for case in CASES for row in _decisions(case)))
    equity_header = ["timestamp", *[case["case_id"] for case in CASES]]
    equity_rows = []
    for index, date_text in enumerate(DATES):
        equity_rows.append(
            [date_text]
            + [_equity(PI_BY_CASE[case["case_id"]][index]) for case in CASES]
        )
    _write_csv(source / "equity_curves.csv", equity_header, equity_rows)
    _write_csv(
        source / "annual.csv",
        (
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
        ),
        (row for case in CASES for row in _annual_rows(case)),
    )
    comparative_header = (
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
    )
    _write_csv(source / "comparative.csv", comparative_header, _comparative_rows())
    _write_csv(source / "segments.csv", ("case_id", "asset", "kind", "segment", "period_label", "start", "end", "return", "cagr", "max_drawdown", "sharpe", "avg_exposure", "n_days", "n_months", "is_partial"), [])
    _write_csv(source / "exposure_capture.csv", ("case_id", "asset", "kind", "up_days", "down_days", "up_exposure_return", "up_asset_return", "up_capture", "down_exposure_return", "down_asset_return", "down_capture"), [])
    _write_csv(source / "exposure_return_covariance.csv", ("case_id", "asset", "kind", "observations", "prior_exposure_mean", "asset_return_mean", "prior_exposure_std_pop", "asset_return_std_pop", "covariance_daily_pop", "covariance_252_pop", "correlation"), [])
    _write_csv(source / "fills_by_return_sign.csv", ("case_id", "asset", "kind", "sampled_return_sign", "fill_count", "buys", "sells", "buy_notional", "sell_notional", "total_notional"), [])
    _write_csv(source / "yearly_performance.csv", ("case_id", "asset", "symbol", "kind", "case_label", "year", "return"), [])
    snapshot_header = ("timestamp", "Capital Gains", "Close", "Dividends", "High", "Low", "Open", "Stock Splits", "Volume")
    for symbol in SYMBOLS:
        rows = []
        for index, date_text in enumerate(DATES):
            close = PRICE[symbol][index]
            rows.append([date_text, 0.0, close, 0.0, close * 1.01, close * 0.99, close, 0.0, 1000.0])
        _write_csv(source / "source_snapshot" / f"{symbol}.csv", snapshot_header, rows)
    files = {}
    for path in sorted((item for item in source.rglob("*") if item.is_file()), key=lambda item: item.as_posix()):
        relative = path.relative_to(source).as_posix()
        files[relative] = {
            "bytes": path.stat().st_size,
            "rows": _rows(path),
            "columns": len(_header(path)),
            "header": _header(path),
            "sha256": _sha(path),
            "format": "csv",
            "role": "raw_csv",
        }
    return files


def _connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def _create_canonical(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE run_metadata (key TEXT PRIMARY KEY NOT NULL, value_json TEXT NOT NULL);
        CREATE TABLE assets (asset_id TEXT PRIMARY KEY NOT NULL, symbol TEXT NOT NULL, currency TEXT NOT NULL, source TEXT NOT NULL, calendar TEXT NOT NULL, price_basis TEXT NOT NULL);
        CREATE TABLE input_prices (asset_id TEXT NOT NULL REFERENCES assets(asset_id), timestamp TEXT NOT NULL, close REAL NOT NULL, open REAL, high REAL, low REAL, volume REAL, dividends REAL, stock_splits REAL, capital_gains REAL, PRIMARY KEY (asset_id, timestamp));
        CREATE TABLE case_catalog (case_id TEXT PRIMARY KEY NOT NULL, strategy_id TEXT NOT NULL, revision TEXT NOT NULL, label TEXT, parameters_json TEXT, start_date TEXT, end_date TEXT, currency TEXT NOT NULL, asset_id TEXT REFERENCES assets(asset_id), benchmark_case_id TEXT REFERENCES case_catalog(case_id), case_kind TEXT, case_index INTEGER);
        CREATE TABLE position_weights (case_id TEXT NOT NULL REFERENCES case_catalog(case_id), timestamp TEXT NOT NULL, equity REAL, cash REAL, target_weight REAL, actual_weight REAL, price REAL, quantity REAL, PRIMARY KEY (case_id, timestamp));
        CREATE TABLE rebalance_targets (case_id TEXT NOT NULL REFERENCES case_catalog(case_id), decision_id TEXT NOT NULL, timestamp TEXT NOT NULL, prior_ref_close REAL, close REAL, sampled_return REAL, previous_target REAL, new_target REAL, pretrade_weight REAL, trigger_type TEXT, target_change REAL, PRIMARY KEY (case_id, decision_id));
        CREATE TABLE fills (case_id TEXT NOT NULL REFERENCES case_catalog(case_id), fill_id TEXT NOT NULL, timestamp TEXT NOT NULL, asset_id TEXT NOT NULL REFERENCES assets(asset_id), side TEXT, quantity REAL, reference_price REAL, fill_price REAL, notional REAL, fee REAL, slippage REAL, cost REAL, PRIMARY KEY (case_id, fill_id));
        CREATE TABLE performance_metrics (case_id TEXT PRIMARY KEY NOT NULL REFERENCES case_catalog(case_id), total_return REAL, cagr REAL, max_drawdown REAL, sharpe REAL, volatility REAL, calmar REAL, avg_actual_exposure REAL, turnover REAL, cost_total REAL, sortino REAL, avg_target_exposure REAL, annualized_turnover REAL, annualized_turnover_ex_initial REAL, avg_monthly_turnover REAL, gross_traded_notional REAL, buy_notional REAL, sell_notional REAL, fee_total REAL, slippage_total REAL, initial_trade_notional REAL, annualized_cost_drag REAL, cost_bps_of_traded_notional REAL, days_at_lower_bound REAL, trade_count INTEGER, buy_count INTEGER, sell_count INTEGER, turnover_includes_initial_trade INTEGER);
        CREATE TABLE verification (check_id TEXT PRIMARY KEY NOT NULL, status TEXT NOT NULL, expected_json TEXT, actual_json TEXT, evidence TEXT);
        CREATE INDEX idx_position_weights_timestamp ON position_weights(timestamp);
        CREATE INDEX idx_fills_timestamp ON fills(timestamp);
        CREATE INDEX idx_rebalance_targets_timestamp ON rebalance_targets(timestamp);
        CREATE INDEX idx_input_prices_timestamp ON input_prices(timestamp);
        """
    )


def _populate_canonical(connection: sqlite3.Connection, *, with_prestart: bool) -> None:
    for symbol in SYMBOLS:
        connection.execute(
            "INSERT INTO assets VALUES (?, ?, 'USD', 'synthetic', 'weekday', 'adjusted')",
            (symbol, symbol),
        )
        for index, date_text in enumerate(DATES):
            close = PRICE[symbol][index]
            connection.execute(
                "INSERT INTO input_prices VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (symbol, date_text, close, close, close * 1.01, close * 0.99, 1000.0, 0.0, 0.0, 0.0),
            )
    for case in CASES:
        connection.execute(
            "INSERT INTO case_catalog (case_id, strategy_id, revision, label, parameters_json, start_date, end_date, currency, asset_id, benchmark_case_id, case_kind, case_index) "
            "VALUES (?, 'synthetic', 'r01', ?, ?, ?, ?, 'USD', ?, ?, ?, ?)",
            (
                case["case_id"],
                case["label"],
                json.dumps(_parameters(case), sort_keys=True),
                DATES[0],
                DATES[-1],
                case["asset"],
                case["benchmark"],
                case["kind"],
                case["case_index"],
            ),
        )
        for row in _positions(case):
            connection.execute(
                "INSERT INTO position_weights VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (row[0], row[5], row[11], row[9], row[7], row[8], row[6], row[10]),
            )
        for index, row in enumerate(_decisions(case), start=1):
            connection.execute(
                "INSERT INTO rebalance_targets VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row[0],
                    f"{row[0]}:D{index:05d}",
                    row[5],
                    row[6],
                    row[7],
                    row[8],
                    row[9],
                    row[10],
                    row[11],
                    row[12],
                    row[13],
                ),
            )
        for index, row in enumerate(_fills(case), start=1):
            connection.execute(
                "INSERT INTO fills VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row[0],
                    f"{row[0]}:F{index:06d}",
                    row[5],
                    row[1],
                    row[6],
                    row[7],
                    row[8],
                    row[9],
                    row[10],
                    row[11],
                    row[12],
                    row[13],
                ),
            )
        metric = _metrics(case)
        connection.execute(
            "INSERT INTO performance_metrics VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                case["case_id"],
                metric["total_return"],
                metric["cagr"],
                metric["max_drawdown"],
                metric["sharpe"],
                metric["volatility"],
                metric["calmar"],
                metric["avg_actual_exposure"],
                metric["turnover"],
                metric["cost_total"],
                metric["sortino"],
                metric["avg_target_exposure"],
                metric["annualized_turnover"],
                metric["annualized_turnover_ex_initial"],
                metric["avg_monthly_turnover"],
                metric["gross_traded_notional"],
                metric["buy_notional"],
                metric["sell_notional"],
                metric["fee_total"],
                metric["slippage_total"],
                metric["initial_trade_notional"],
                metric["annualized_cost_drag"],
                metric["cost_bps_of_traded_notional"],
                metric["days_at_lower_bound"],
                metric["trade_count"],
                metric["buy_count"],
                metric["sell_count"],
                metric["turnover_includes_initial_trade"],
            ),
        )
        if with_prestart:
            connection.execute(
                "INSERT INTO equity_curves VALUES (?, ?, ?, ?, ?)",
                (case["case_id"], PRE_DATE, INITIAL_NAV, 100.0, None),
            )


def _create_source_db(path: Path, source_files: dict[str, Any]) -> None:
    connection = _connect(path)
    _create_canonical(connection)
    connection.execute(
        "CREATE TABLE holdings (case_id TEXT NOT NULL REFERENCES case_catalog(case_id), timestamp TEXT NOT NULL, asset_id TEXT NOT NULL REFERENCES assets(asset_id), quantity REAL, market_value REAL, actual_weight REAL, target_weight REAL, price REAL, PRIMARY KEY (case_id, timestamp, asset_id))"
    )
    connection.execute(
        "CREATE TABLE equity_curves (case_id TEXT NOT NULL REFERENCES case_catalog(case_id), timestamp TEXT NOT NULL, equity REAL NOT NULL, performance_index REAL NOT NULL, external_flow REAL, PRIMARY KEY (case_id, timestamp))"
    )
    _populate_canonical(connection, with_prestart=True)
    for case in CASES:
        for row in _positions(case):
            connection.execute(
                "INSERT INTO holdings VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (row[0], row[5], row[1], row[10], row[10] * row[6], row[8], row[7], row[6]),
            )
        for index, date_text in enumerate(DATES):
            pi = PI_BY_CASE[case["case_id"]][index]
            connection.execute(
                "INSERT INTO equity_curves VALUES (?, ?, ?, ?, NULL)",
                (case["case_id"], date_text, _equity(pi), pi),
            )
    connection.execute(
        "INSERT INTO verification VALUES ('v1', 'pass', '{}', '{}', 'synthetic source verification')"
    )
    connection.execute(
        "INSERT INTO verification VALUES ('v2', 'pass', '{}', '{}', 'synthetic reconciliation')"
    )
    connection.execute(
        "INSERT INTO run_metadata VALUES ('run_id', ?)",
        (json.dumps(SOURCE_RUN_ID),),
    )
    connection.execute(
        "INSERT INTO run_metadata VALUES ('source_files_json', ?)",
        (json.dumps(source_files, sort_keys=True),),
    )
    connection.commit()
    connection.close()


def _create_dest_db(path: Path, source_files: dict[str, Any], source_db: Path, source_root: Path) -> None:
    connection = _connect(path)
    _create_canonical(connection)
    connection.execute(
        "CREATE TABLE holdings_single_asset (case_id TEXT PRIMARY KEY NOT NULL REFERENCES case_catalog(case_id), asset_id TEXT NOT NULL REFERENCES assets(asset_id))"
    )
    connection.execute(
        "CREATE TABLE equity_prestart (case_id TEXT PRIMARY KEY NOT NULL REFERENCES case_catalog(case_id), timestamp TEXT NOT NULL, equity REAL NOT NULL, performance_index REAL NOT NULL, external_flow REAL)"
    )
    connection.execute(
        "CREATE TABLE source_files (relative_path TEXT PRIMARY KEY NOT NULL, role TEXT, format TEXT, sha256 TEXT NOT NULL, bytes INTEGER, rows INTEGER, columns INTEGER, header_json TEXT, locator TEXT, present INTEGER)"
    )
    _populate_canonical(connection, with_prestart=False)
    for case in CASES:
        connection.execute(
            "INSERT INTO holdings_single_asset VALUES (?, ?)",
            (case["case_id"], case["asset"]),
        )
        connection.execute(
            "INSERT INTO equity_prestart VALUES (?, ?, ?, ?, NULL)",
            (case["case_id"], PRE_DATE, INITIAL_NAV, 100.0),
        )
    connection.execute(
        "CREATE VIEW holdings AS "
        "SELECT p.case_id, p.timestamp, c.asset_id, p.quantity, p.quantity * p.price AS market_value, "
        "p.actual_weight, p.target_weight, p.price "
        "FROM position_weights p JOIN case_catalog c ON c.case_id = p.case_id"
    )
    connection.execute(
        "CREATE VIEW equity_curves AS "
        "SELECT case_id, timestamp, equity, performance_index, external_flow FROM equity_prestart "
        "UNION ALL "
        "SELECT p.case_id, p.timestamp, p.equity, 100.0 * p.equity / ("
        "SELECT q.equity FROM equity_prestart q WHERE q.case_id = p.case_id), NULL "
        "FROM position_weights p"
    )
    for relative, entry in source_files.items():
        connection.execute(
            "INSERT INTO source_files VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
            (
                relative,
                entry["role"],
                entry["format"],
                entry["sha256"],
                entry["bytes"],
                entry["rows"],
                entry["columns"],
                json.dumps(entry["header"]),
                relative,
            ),
        )
    connection.execute(
        "INSERT INTO verification VALUES ('source_0006:v1', 'pass', '{}', '{}', 'synthetic source verification')"
    )
    connection.execute(
        "INSERT INTO verification VALUES ('source_0006:v2', 'pass', '{}', '{}', 'synthetic reconciliation')"
    )
    connection.execute(
        "INSERT INTO verification VALUES ('optimized:integrity', 'pass', '{}', '{}', 'integrity_check ok')"
    )
    connection.execute(
        "INSERT INTO verification VALUES ('optimized:foreign_keys', 'pass', '{}', '{}', 'foreign_key_check clean')"
    )
    metadata = {
        "run_id": DEST_RUN_ID,
        "source_run_id": SOURCE_RUN_ID,
        "profile": "FULL",
        "schema_version": 1,
        "contract_version": CONTRACT_VERSION,
        "source_run_directory": str(source_root.resolve()),
        "comparator_sha256": _sha(source_db),
        "initial_nav": INITIAL_NAV,
    }
    for key, value in metadata.items():
        connection.execute("INSERT INTO run_metadata VALUES (?, ?)", (key, json.dumps(value)))
    connection.commit()
    connection.close()


def _artifact_entry(path: Path) -> dict[str, Any]:
    return {
        "path": path.name,
        "bytes": path.stat().st_size,
        "sha256": _sha(path),
        "rows": _rows(path),
        "status": "completed",
    }


def _write_research(research: Path) -> None:
    research.mkdir(parents=True, exist_ok=True)
    summary_header = ov.SUMMARY_HEADER
    summary_rows = []
    for case in CASES:
        metric = _metrics(case)
        summary_rows.append(
            [
                case["case_id"],
                case["asset"],
                case["label"],
                case["kind"],
                DATES[0],
                DATES[-1],
                metric["total_return"],
                metric["cagr"],
                metric["max_drawdown"],
                metric["sharpe"],
                metric["volatility"],
                metric["calmar"],
                metric["avg_actual_exposure"],
                metric["annualized_turnover"],
                metric["cost_total"],
            ]
        )
    _write_csv(research / "summary.csv", summary_header, summary_rows)
    comparative = _comparative_rows()
    comparison_rows = []
    for row in comparative:
        comparison_rows.append(
            [
                f"{row[4]}::{row[5]}",
                row[4],
                row[5],
                row[3],
                row[18],
                row[6],
                row[7],
                row[8],
                row[9],
                row[10],
                row[11],
                row[12],
                row[13],
                row[14],
                row[15],
                row[16],
                row[17],
            ]
        )
    _write_csv(research / "comparison.csv", ov.COMPARISON_HEADER, comparison_rows)
    annual_rows = []
    for case in CASES:
        for row in _annual_rows(case):
            annual_rows.append(
                [
                    row[0],
                    row[3],
                    row[5],
                    row[6],
                    row[7],
                    row[9],
                    row[10],
                    row[11],
                    row[12],
                    row[14],
                ]
            )
    _write_csv(research / "annual.csv", ov.ANNUAL_HEADER, annual_rows)
    _write_csv(research / "regime.csv", ov.REGIME_HEADER, (row for case in CASES for row in _event_rows(case)))
    _write_csv(
        research / "underperformance_periods.csv",
        ov.UNDERPERFORMANCE_HEADER,
        (row for case in CASES if case["kind"] != "BH" for row in _period_rows(case)),
    )
    _write_csv(
        research / "relative_paths.csv",
        ov.RELATIVE_PATHS_HEADER,
        (row for case in CASES for row in _relative_rows(case)),
    )
    verification = {
        "run_id": DEST_RUN_ID,
        "contract_version": CONTRACT_VERSION,
        "status": "pass",
        "checks": [
            {"check_id": "db.integrity", "status": "pass", "expected": "ok", "actual": "ok", "evidence": "synthetic"},
            {
                "check_id": "db.foreign_key",
                "status": "pass",
                "expected": "clean",
                "actual": "clean",
                "evidence": "synthetic",
            },
        ],
        "limitations": [],
    }
    (research / "verification.json").write_text(
        json.dumps(verification, indent=2, sort_keys=True), encoding="utf-8"
    )
    artifacts = [
        _artifact_entry(research / name)
        for name in (
            "summary.csv",
            "comparison.csv",
            "annual.csv",
            "regime.csv",
            "underperformance_periods.csv",
            "relative_paths.csv",
        )
    ]
    verification_entry = _artifact_entry(research / "verification.json")
    verification_entry["rows"] = None
    artifacts.append(verification_entry)
    manifest = {
        "contract_version": CONTRACT_VERSION,
        "profile": "FULL",
        "schema_version": 1,
        "run_id": DEST_RUN_ID,
        "strategy_id": "synthetic",
        "revision": "r01",
        "mode": "migration",
        "status": "completed",
        "lineage": {"source_run_id": None},
        "execution": {},
        "inputs": {},
        "cases": {"count": len(CASES)},
        "analysis_rules": {
            "regime": {"rule_id": ov.REGIME_RULE_ID},
            "underperformance": {"methods": [ov.METHOD_HWM, ov.METHOD_ROLLING]},
        },
        "artifacts": artifacts,
        "limitations": [],
    }
    (research / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")


def _repoint(dest_db: Path, source_root: Path) -> None:
    connection = _connect(dest_db)
    connection.execute(
        "UPDATE run_metadata SET value_json=? WHERE key='source_run_directory'",
        (json.dumps(str(source_root.resolve())),),
    )
    connection.commit()
    connection.close()


def build_fixture(root: Path) -> dict[str, Path]:
    source = root / "source"
    source.mkdir(parents=True, exist_ok=True)
    source_files = _build_source_files(source)
    source_db = root / "source.sqlite"
    dest_db = root / "destination.sqlite"
    research = root / "research"
    _create_source_db(source_db, source_files)
    _create_dest_db(dest_db, source_files, source_db, source)
    _write_research(research)
    return {
        "source": source,
        "source_db": source_db,
        "dest_db": dest_db,
        "research": research,
    }


@pytest.fixture(scope="session")
def fixture_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("optimized-verify-fixture")
    build_fixture(root)
    return root


@pytest.fixture()
def fixture_copy(fixture_root: Path, tmp_path: Path) -> dict[str, Path]:
    target = tmp_path / "fixture"
    shutil.copytree(fixture_root, target)
    paths = {
        "source": target / "source",
        "source_db": target / "source.sqlite",
        "dest_db": target / "destination.sqlite",
        "research": target / "research",
    }
    _repoint(paths["dest_db"], paths["source"])
    return paths


def _verify(paths: dict[str, Path]) -> dict[str, Any]:
    return ov.verify(
        paths["source_db"],
        paths["dest_db"],
        paths["source"],
        paths["research"],
    )


def _assert_failed(report: dict[str, Any], check_id: str) -> None:
    assert report["status"] == "failed", report["summary"]
    assert check_id in report["failed_checks"], report["failed_checks"]


def test_consistent_fixture_passes(fixture_copy: dict[str, Path]) -> None:
    report = _verify(fixture_copy)
    assert report["status"] == "passed", report["failed_checks"]
    assert report["summary"]["pass"] > 0


def test_detects_canonical_cell_corruption(fixture_copy: dict[str, Path]) -> None:
    connection = _connect(fixture_copy["dest_db"])
    connection.execute("UPDATE performance_metrics SET cagr = cagr + 1e-6 WHERE case_id='SPY__TREND'")
    connection.commit()
    connection.close()
    report = _verify(fixture_copy)
    _assert_failed(report, "rows:performance_metrics")


def test_detects_source_extra_field_corruption(fixture_copy: dict[str, Path]) -> None:
    path = fixture_copy["source"] / "case_catalog.csv"
    with path.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    rows[1][13] = "0.77"  # calibration_target is locator-only for the DB
    _write_csv(path, rows[0], rows[1:])
    report = _verify(fixture_copy)
    _assert_failed(report, "source_csv:case_catalog")


def test_detects_locator_hash_corruption(fixture_copy: dict[str, Path]) -> None:
    connection = _connect(fixture_copy["dest_db"])
    connection.execute("UPDATE source_files SET sha256='0' * 64 WHERE relative_path='annual.csv'")
    connection.commit()
    connection.close()
    report = _verify(fixture_copy)
    _assert_failed(report, "source_locator_hashes")


def test_detects_view_regression(fixture_copy: dict[str, Path]) -> None:
    connection = _connect(fixture_copy["dest_db"])
    connection.executescript(
        """
        DROP VIEW holdings;
        CREATE TABLE holdings (case_id TEXT, timestamp TEXT, asset_id TEXT, quantity REAL, market_value REAL, actual_weight REAL, target_weight REAL, price REAL);
        INSERT INTO holdings SELECT case_id, timestamp, asset_id, quantity, market_value * 2.0, actual_weight, target_weight, price FROM (
            SELECT p.case_id, p.timestamp, c.asset_id, p.quantity, p.quantity * p.price AS market_value,
                   p.actual_weight, p.target_weight, p.price
            FROM position_weights p JOIN case_catalog c ON c.case_id = p.case_id
        );
        """
    )
    connection.commit()
    connection.close()
    report = _verify(fixture_copy)
    _assert_failed(report, "rows:holdings")


def test_detects_annual_and_comparison_parity_corruption(fixture_copy: dict[str, Path]) -> None:
    annual = fixture_copy["research"] / "annual.csv"
    with annual.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    rows[1][4] = str(float(rows[1][4]) + 0.5)
    _write_csv(annual, rows[0], rows[1:])
    comparison = fixture_copy["research"] / "comparison.csv"
    with comparison.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    rows[1][5] = str(float(rows[1][5]) + 0.25)
    _write_csv(comparison, rows[0], rows[1:])
    report = _verify(fixture_copy)
    assert report["status"] == "failed"
    assert any(check.startswith("research:annual") for check in report["failed_checks"])
    assert any(check.startswith("research:comparison") for check in report["failed_checks"])


def test_detects_regime_nan_and_coverage(fixture_copy: dict[str, Path]) -> None:
    path = fixture_copy["research"] / "regime.csv"
    with path.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    rows[1][7] = "nan"
    _write_csv(path, rows[0], rows[1:])
    report = _verify(fixture_copy)
    assert report["status"] == "failed"
    assert "research:no_nan" in report["failed_checks"]
    assert "research:regime" in report["failed_checks"]


def test_plateau_tolerance_selects_last_flat_peak() -> None:
    dates = [f"2020-01-0{index}" for index in range(1, 7)]
    # A non-bit-identical plateau must still be treated as one flat peak.
    benchmark = [1.0] * len(dates)
    strategy = [1.0, 1.0 + 5e-14, 1.0 - 5e-14, 0.9, 0.8, 0.95]
    episodes = ov._hwm_episodes(dates, strategy, benchmark)
    assert episodes, "expected a drawdown episode"
    assert episodes[0]["peak_index"] == 2, episodes[0]
    assert episodes[0]["trough_index"] == 4, episodes[0]
    assert ov._plateau_ge(1.0 + 5e-14, 1.0)
    assert not ov._plateau_lt(1.0 + 5e-14, 1.0)


def test_detects_underperformance_overlap_and_rank(fixture_copy: dict[str, Path]) -> None:
    path = fixture_copy["research"] / "underperformance_periods.csv"
    with path.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    header, data = rows[0], rows[1:]
    b_rows = [index for index, row in enumerate(data) if row[2] == ov.METHOD_ROLLING and row[4] == "21"]
    assert len(b_rows) >= 2
    first = list(data[b_rows[0]])
    second = list(data[b_rows[1]])
    second[6], second[8] = first[6], first[8]
    second[3] = first[3]
    data[b_rows[1]] = second
    _write_csv(path, header, data)
    report = _verify(fixture_copy)
    assert report["status"] == "failed"
    assert "research:underperformance" in report["failed_checks"]
