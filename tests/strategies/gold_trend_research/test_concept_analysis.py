"""Deterministic toy tests for the Concept study comparative analysis."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from backtest_lab.strategies.gold_trend_research.concept_analysis import make_analysis


def _summary(
    case_id: str,
    asset: str,
    kind: str,
    *,
    cagr: float = 0.05,
    max_drawdown: float = -0.2,
    sharpe: float = 0.5,
    avg_actual_exposure: float = 0.6,
    fixed_target: float | None = None,
) -> dict[str, object]:
    row: dict[str, object] = {
        "case_id": case_id,
        "asset": asset,
        "kind": kind,
        "cagr": cagr,
        "max_drawdown": max_drawdown,
        "sharpe": sharpe,
        "avg_actual_exposure": avg_actual_exposure,
    }
    if fixed_target is not None:
        row["fixed_target"] = fixed_target
    return row


def _empty_decisions() -> pd.DataFrame:
    return pd.DataFrame(columns=["case_id", "timestamp", "sampled_return"])


def _empty_fills() -> pd.DataFrame:
    return pd.DataFrame(columns=["case_id", "timestamp", "side", "notional"])


def _equity_from(positions: pd.DataFrame, values: list[float]) -> pd.DataFrame:
    case_id = str(positions["case_id"].iloc[0])
    return pd.DataFrame(
        {case_id: values}, index=pd.DatetimeIndex(positions["timestamp"])
    )


def test_capture_and_covariance_are_exact_on_a_toy_path():
    dates = pd.to_datetime(
        ["2020-01-01", "2020-01-02", "2020-01-03", "2020-01-04"]
    )
    positions = pd.DataFrame(
        {
            "case_id": "AAA__TREND2",
            "asset": "AAA",
            "timestamp": dates,
            "price": [100.0, 110.0, 99.0, 108.9],
            "actual_weight": [0.5, 0.5, 1.0, 0.0],
        }
    )
    summary = pd.DataFrame(
        [_summary("AAA__TREND2", "AAA", "TREND2", avg_actual_exposure=0.5)]
    )
    equity = _equity_from(positions, [100.0, 105.0, 102.0, 108.0])

    result = make_analysis(
        summary, positions, _empty_decisions(), _empty_fills(), equity
    )
    capture = result["exposure_capture.csv"].iloc[0]

    # Returns: +10%, -10%, +10%. Prior exposure: 0.5, 0.5, 1.0.
    assert capture["up_days"] == 2
    assert capture["down_days"] == 1
    assert capture["up_asset_return"] == pytest.approx(0.20)
    assert capture["up_exposure_return"] == pytest.approx(0.15)
    assert capture["up_capture"] == pytest.approx(0.75)
    assert capture["down_asset_return"] == pytest.approx(-0.10)
    assert capture["down_exposure_return"] == pytest.approx(-0.05)
    assert capture["down_capture"] == pytest.approx(0.5)

    covariance = result["exposure_return_covariance.csv"].iloc[0]
    assert covariance["observations"] == 3
    assert covariance["covariance_daily_pop"] == pytest.approx(1.0 / 90.0)
    assert covariance["covariance_252_pop"] == pytest.approx(2.8)
    assert covariance["correlation"] == pytest.approx(0.5)


def test_capture_zero_denominator_is_nan_and_short_samples_are_nan():
    dates = pd.to_datetime(["2021-01-01", "2021-01-02", "2021-01-03"])
    positions = pd.DataFrame(
        {
            "case_id": "BBB__CONTRA2",
            "asset": "BBB",
            "timestamp": dates,
            "price": [100.0, 90.0, 81.0],
            "actual_weight": [0.5, 0.5, 0.0],
        }
    )
    summary = pd.DataFrame([_summary("BBB__CONTRA2", "BBB", "CONTRA2")])
    equity = pd.DataFrame(
        {"BBB__CONTRA2": [100.0, 95.0, 90.0]}, index=dates
    )

    result = make_analysis(
        summary, positions, _empty_decisions(), _empty_fills(), equity
    )
    capture = result["exposure_capture.csv"].iloc[0]
    assert capture["up_days"] == 0
    assert np.isnan(capture["up_capture"])
    assert capture["down_capture"] == pytest.approx(0.5)

    single = positions.iloc[[0]].copy()
    single_equity = pd.DataFrame({"BBB__CONTRA2": [100.0]}, index=dates[:1])
    short = make_analysis(
        summary, single, _empty_decisions(), _empty_fills(), single_equity
    )["exposure_return_covariance.csv"].iloc[0]
    assert short["observations"] == 0
    assert np.isnan(short["covariance_daily_pop"])
    assert np.isnan(short["covariance_252_pop"])


def test_comparative_has_nine_pairs_with_left_minus_right_differences():
    rows = [
        _summary("AAA__FIX80", "AAA", "FIX", cagr=0.05, max_drawdown=-0.30, sharpe=0.4, avg_actual_exposure=0.80, fixed_target=0.80),
        _summary("AAA__TREND2", "AAA", "TREND2", cagr=0.10, max_drawdown=-0.20, sharpe=0.6, avg_actual_exposure=0.60),
        _summary("AAA__CONTRA2", "AAA", "CONTRA2", cagr=0.02, max_drawdown=-0.40, sharpe=0.2, avg_actual_exposure=0.50),
        _summary("AAA__TREND25", "AAA", "TREND25", cagr=0.12, max_drawdown=-0.25, sharpe=0.7, avg_actual_exposure=0.65),
        _summary("AAA__MATCH_TREND2", "AAA", "MATCH_TREND2", cagr=0.06, max_drawdown=-0.25, sharpe=0.45, avg_actual_exposure=0.60),
        _summary("AAA__MATCH_CONTRA2", "AAA", "MATCH_CONTRA2", cagr=0.03, max_drawdown=-0.35, sharpe=0.3, avg_actual_exposure=0.50),
        _summary("AAA__MATCH_TREND25", "AAA", "MATCH_TREND25", cagr=0.07, max_drawdown=-0.28, sharpe=0.5, avg_actual_exposure=0.65),
    ]
    summary = pd.DataFrame(rows)
    positions = pd.DataFrame(
        {
            "case_id": ["AAA__TREND2"],
            "asset": ["AAA"],
            "timestamp": pd.to_datetime(["2020-01-02"]),
            "price": [100.0],
            "actual_weight": [0.6],
        }
    )
    equity = pd.DataFrame({"AAA__TREND2": [100.0]}, index=positions["timestamp"])

    result = make_analysis(
        summary, positions, _empty_decisions(), _empty_fills(), equity
    )
    comparative = result["comparative.csv"]

    assert comparative["comparison"].tolist() == [
        "TREND2_vs_FIX80",
        "CONTRA2_vs_FIX80",
        "TREND25_vs_FIX80",
        "TREND2_vs_MATCH_TREND2",
        "CONTRA2_vs_MATCH_CONTRA2",
        "TREND25_vs_MATCH_TREND25",
        "TREND2_vs_CONTRA2",
        "TREND2_vs_TREND25",
        "CONTRA2_vs_TREND25",
    ]
    indexed = comparative.set_index("comparison")
    first = indexed.loc["TREND2_vs_FIX80"]
    assert first["cagr_diff"] == pytest.approx(0.05)
    assert first["max_drawdown_diff"] == pytest.approx(0.10)
    assert first["sharpe_diff"] == pytest.approx(0.2)
    assert first["avg_exposure_diff"] == pytest.approx(-0.20)
    assert not bool(first["matched_is_ex_post"])

    matched = indexed.loc["TREND2_vs_MATCH_TREND2"]
    assert matched["cagr_diff"] == pytest.approx(0.04)
    assert bool(matched["matched_is_ex_post"])

    trend_pair = indexed.loc["TREND2_vs_CONTRA2"]
    assert trend_pair["sharpe_diff"] == pytest.approx(0.4)
    assert trend_pair["avg_exposure_diff"] == pytest.approx(0.10)


def test_comparative_misses_matched_pairs_cleanly_and_falls_back_to_targets():
    summary = pd.DataFrame(
        [
            _summary("AAA__FIX80", "AAA", "FIX", avg_actual_exposure=0.80, fixed_target=0.80),
            _summary("AAA__CALIBRATED", "AAA", "FIX", avg_actual_exposure=0.613, fixed_target=0.613),
            _summary("AAA__TREND2", "AAA", "TREND2", avg_actual_exposure=0.613),
        ]
    )
    positions = pd.DataFrame(
        {
            "case_id": ["AAA__TREND2"],
            "asset": ["AAA"],
            "timestamp": pd.to_datetime(["2020-01-02"]),
            "price": [100.0],
            "actual_weight": [0.613],
        }
    )
    equity = pd.DataFrame({"AAA__TREND2": [100.0]}, index=positions["timestamp"])
    comparative = make_analysis(
        summary, positions, _empty_decisions(), _empty_fills(), equity
    )["comparative.csv"].set_index("comparison")

    assert comparative.loc["TREND2_vs_FIX80", "right_case_id"] == "AAA__FIX80"
    assert (
        comparative.loc["TREND2_vs_MATCH_TREND2", "right_case_id"]
        == "AAA__CALIBRATED"
    )
    assert comparative.loc["TREND2_vs_MATCH_TREND2", "cagr_left"] == pytest.approx(0.05)

    no_matches = make_analysis(
        pd.DataFrame([_summary("AAA__TREND2", "AAA", "TREND2")]),
        positions,
        _empty_decisions(),
        _empty_fills(),
        equity,
    )["comparative.csv"]
    assert len(no_matches) == 0
    assert "AAA:TREND2_vs_FIX80" in no_matches.attrs["missing_pairs"]


def test_fills_group_by_sampled_return_sign_with_buy_sell_notional():
    case_id = "AAA__TREND2"
    dates = pd.to_datetime(
        ["2020-01-02", "2020-02-03", "2020-03-02", "2020-04-01"]
    )
    decisions = pd.DataFrame(
        {
            "case_id": case_id,
            "asset": "AAA",
            "timestamp": dates[:3],
            "sampled_return": [0.0, 0.05, -0.03],
        }
    )
    fills = pd.DataFrame(
        {
            "case_id": case_id,
            "asset": "AAA",
            "timestamp": [dates[0], dates[1], dates[2], dates[2], dates[3]],
            "side": ["buy", "buy", "sell", "sell", "buy"],
            "notional": [1000.0, 550.0, 600.0, 400.0, 250.0],
        }
    )
    summary = pd.DataFrame([_summary(case_id, "AAA", "TREND2")])
    positions = pd.DataFrame(
        {
            "case_id": [case_id],
            "asset": ["AAA"],
            "timestamp": [dates[0]],
            "price": [100.0],
            "actual_weight": [0.6],
        }
    )
    equity = pd.DataFrame({case_id: [100.0]}, index=dates[:1])

    result = make_analysis(summary, positions, decisions, fills, equity)
    regimes = result["fills_by_return_sign.csv"].set_index("sampled_return_sign")
    assert regimes.index.tolist() == ["positive", "negative", "zero", "unclassified"]

    assert regimes.loc["positive", "fill_count"] == 1
    assert regimes.loc["positive", "buys"] == 1
    assert regimes.loc["positive", "buy_notional"] == pytest.approx(550.0)
    assert regimes.loc["negative", "sells"] == 2
    assert regimes.loc["negative", "sell_notional"] == pytest.approx(1000.0)
    assert regimes.loc["zero", "buys"] == 1
    assert regimes.loc["zero", "buy_notional"] == pytest.approx(1000.0)
    assert regimes.loc["unclassified", "fill_count"] == 1
    assert regimes.loc["unclassified", "buy_notional"] == pytest.approx(250.0)


def test_annual_and_segment_paths_anchor_prior_nav_without_reset():
    dates = pd.to_datetime(
        [
            "2007-01-02",
            "2007-06-29",
            "2007-12-31",
            "2008-01-02",
            "2008-12-31",
            "2009-12-31",
            "2010-12-31",
            "2011-12-31",
            "2012-12-31",
            "2013-12-31",
            "2014-12-31",
            "2015-12-31",
            "2016-12-31",
            "2017-12-31",
            "2018-12-31",
            "2019-12-31",
            "2020-12-31",
            "2021-12-31",
            "2022-12-31",
            "2023-12-31",
            "2024-12-31",
            "2025-12-31",
            "2026-11-20",
        ]
    )
    values = [
        100.0,
        90.0,
        120.0,
        130.0,
        80.0,
        90.0,
        100.0,
        110.0,
        120.0,
        130.0,
        125.0,
        135.0,
        140.0,
        150.0,
        145.0,
        160.0,
        155.0,
        170.0,
        160.0,
        175.0,
        180.0,
        190.0,
        200.0,
    ]
    case_id = "AAA__TREND2"
    positions = pd.DataFrame(
        {
            "case_id": case_id,
            "asset": "AAA",
            "timestamp": dates,
            "price": values,
            "actual_weight": 0.6,
            "equity": values,
        }
    )
    summary = pd.DataFrame([_summary(case_id, "AAA", "TREND2")])
    equity = pd.DataFrame({case_id: values}, index=dates)

    result = make_analysis(
        summary,
        positions,
        _empty_decisions(),
        _empty_fills(),
        equity,
        initial_nav=100.0,
    )
    annual = result["annual.csv"]
    segments = result["segments.csv"]

    year_2007 = annual.loc[annual["year"] == 2007].iloc[0]
    assert year_2007["return"] == pytest.approx(0.20)
    assert year_2007["max_drawdown"] == pytest.approx(-0.10)
    assert year_2007["n_days"] == 3
    assert year_2007["n_months"] == 3
    assert not bool(year_2007["is_partial"])
    assert year_2007["period_label"] == "2007"

    year_2008 = annual.loc[annual["year"] == 2008].iloc[0]
    assert year_2008["return"] == pytest.approx(80.0 / 120.0 - 1.0)
    assert year_2008["max_drawdown"] == pytest.approx(80.0 / 130.0 - 1.0)

    year_2026 = annual.loc[annual["year"] == 2026].iloc[0]
    assert year_2026["return"] == pytest.approx(200.0 / 190.0 - 1.0)
    assert year_2026["period_label"] == "2026 (partial)"
    assert bool(year_2026["is_partial"])

    first_segment = segments.loc[segments["segment"] == "2007-2011"].iloc[0]
    assert first_segment["return"] == pytest.approx(110.0 / 100.0 - 1.0)
    assert first_segment["max_drawdown"] == pytest.approx(80.0 / 130.0 - 1.0)
    assert first_segment["n_days"] == 8
    assert first_segment["period_label"] == "2007-2011"
    assert not bool(first_segment["is_partial"])

    last_segment = segments.loc[segments["segment"] == "2022-2026"].iloc[0]
    assert last_segment["return"] == pytest.approx(200.0 / 170.0 - 1.0)
    assert last_segment["n_days"] == 5
    assert last_segment["period_label"] == "2022-2026 (partial)"
    assert bool(last_segment["is_partial"])


def test_first_period_anchors_pretrade_initial_capital_not_first_post_trade_nav():
    case_id = "AAA__TREND2"
    dates = pd.to_datetime(["2007-01-03", "2007-12-31", "2008-12-31"])
    values = [990_000.0, 1_188_000.0, 1_000_000.0]
    positions = pd.DataFrame(
        {
            "case_id": case_id,
            "asset": "AAA",
            "timestamp": dates,
            "price": [100.0, 120.0, 110.0],
            "actual_weight": 0.6,
            "equity": values,
        }
    )
    summary = pd.DataFrame([_summary(case_id, "AAA", "TREND2")])
    equity = pd.DataFrame({case_id: values}, index=dates)

    result = make_analysis(
        summary, positions, _empty_decisions(), _empty_fills(), equity
    )
    annual = result["annual.csv"]
    segments = result["segments.csv"]

    year_2007 = annual.loc[annual["year"] == 2007].iloc[0]
    assert year_2007["return"] == pytest.approx(1_188_000.0 / 1_000_000.0 - 1.0)
    assert year_2007["max_drawdown"] == pytest.approx(990_000.0 / 1_000_000.0 - 1.0)
    assert year_2007["n_days"] == 2
    assert year_2007["n_months"] == 2
    assert year_2007["start"] == pd.Timestamp("2007-01-03").date()

    # Later periods keep anchoring on the previous actual NAV, not start cash.
    year_2008 = annual.loc[annual["year"] == 2008].iloc[0]
    assert year_2008["return"] == pytest.approx(
        1_000_000.0 / 1_188_000.0 - 1.0
    )

    first_segment = segments.loc[segments["segment"] == "2007-2011"].iloc[0]
    assert first_segment["return"] == pytest.approx(
        1_000_000.0 / 1_000_000.0 - 1.0
    )
    assert first_segment["max_drawdown"] == pytest.approx(
        1_000_000.0 / 1_188_000.0 - 1.0
    )
    assert first_segment["n_days"] == 3
    assert first_segment["n_months"] == 3


def test_outputs_are_keyed_by_filename_and_carry_definitions():
    case_id = "AAA__BH"
    dates = pd.to_datetime(["2020-01-02", "2020-01-03"])
    positions = pd.DataFrame(
        {
            "case_id": case_id,
            "asset": "AAA",
            "timestamp": dates,
            "price": [100.0, 101.0],
            "actual_weight": [1.0, 1.0],
        }
    )
    summary = pd.DataFrame([_summary(case_id, "AAA", "BH")])
    equity = pd.DataFrame({case_id: [100.0, 101.0]}, index=dates)

    result = make_analysis(
        summary, positions, _empty_decisions(), _empty_fills(), equity
    )
    assert set(result) == {
        "comparative.csv",
        "exposure_capture.csv",
        "exposure_return_covariance.csv",
        "fills_by_return_sign.csv",
        "annual.csv",
        "segments.csv",
    }
    for frame in result.values():
        assert isinstance(frame, pd.DataFrame)
        assert "definition" in frame.attrs
    assert "prior actual exposure" in result["exposure_capture.csv"].attrs["definition"]
