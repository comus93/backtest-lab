"""Synthetic end-to-end analysis → immutable EVENT output contract."""
from __future__ import annotations

import pandas as pd
import pytest

from backtest_lab.analysis.event_study import event_study
from backtest_lab.event_output import query_events, save_event_result, verify_output


def test_analysis_frames_roundtrip_without_recomputation(tmp_path):
    sessions = pd.bdate_range("2024-01-02", periods=6)
    calendar = pd.DataFrame({"session": sessions.strftime("%Y-%m-%d")})
    prices = pd.DataFrame([
        {"symbol": "AAA", "session": session.strftime("%Y-%m-%d"),
         "open": 100.0 + index, "high": 101.0 + index, "low": 99.0 + index,
         "close": 100.5 + index, "volume": 1000, "source": "synthetic",
         "price_basis": "unadjusted"}
        for index, session in enumerate(sessions)
    ])
    events = pd.DataFrame([{
        "source": "synthetic", "source_id": "evt-1", "symbol": "AAA",
        "published_date": "2024-01-02", "available_at": pd.Timestamp("2024-01-02 08:00", tz="Asia/Seoul"),
    }])
    result = event_study(events=events, prices=prices, calendar=calendar)
    assumptions = {
        "price_basis": "unadjusted", "calendar_id": "XKRX",
        "availability_policy": "conservative_next_session", "one_way_cost_bps": 5.0,
        "sell_tax_rate": 0.0,
    }
    output = tmp_path / "run"
    saved = save_event_result(
        result, input_provenance=[{"name": "synthetic", "locator": "memory://e2e", "sha256": "b" * 64}],
        assumptions=assumptions, output_dir=str(output), run_id="20261208-0001",
        strategy_id="synthetic", revision="r01",
    )
    assert saved["counts"]["event_returns"] == 6
    assert verify_output(output / "research")["status"] == "pass"
    assert query_events(output / "research", "SELECT COUNT(*) AS n FROM event_returns").rows == ((6,),)
    persisted = pd.read_parquet(output / "research" / "event_returns.parquet")
    first_day = persisted.loc[persisted["horizon"] == 1].iloc[0]
    assert str(first_day["entry_session"]) == "2024-01-03"
    assert str(first_day["target_session"]) == "2024-01-03"
    assert first_day["raw_return"] == pytest.approx(101.5 / 101.0 - 1)
    html = (output / "research" / "report.html").read_text(encoding="utf-8")
    assert "return_definition" not in html
    assert "horizon" in html
    assert "availability_before_entry_open" not in html


def test_analysis_censored_rows_persist_as_nan(tmp_path):
    sessions = pd.bdate_range("2024-01-02", periods=2)
    calendar = pd.DataFrame({"session": sessions.strftime("%Y-%m-%d")})
    prices = pd.DataFrame([
        {"symbol": "AAA", "session": session.strftime("%Y-%m-%d"),
         "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0,
         "volume": 1000, "source": "synthetic", "price_basis": "unadjusted"}
        for session in sessions
    ])
    events = pd.DataFrame([{
        "source": "synthetic", "source_id": "evt-1", "symbol": "AAA",
        "published_date": "2024-01-02", "available_at": pd.Timestamp("2024-01-02 08:00", tz="Asia/Seoul"),
    }])
    result = event_study(events=events, prices=prices, calendar=calendar)
    output = tmp_path / "run"
    save_event_result(
        result,
        input_provenance=[{"name": "synthetic", "locator": "memory://e2e", "sha256": "c" * 64}],
        assumptions={"price_basis": "unadjusted", "calendar_id": "XKRX",
                     "availability_policy": "conservative_next_session", "one_way_cost_bps": 5.0,
                     "sell_tax_rate": 0.0},
        output_dir=str(output), run_id="20261208-0001", strategy_id="synthetic", revision="r01",
    )
    persisted = pd.read_parquet(output / "research" / "event_returns.parquet")
    assert persisted.loc[persisted["status"] == "censored", ["raw_return", "net_return"]].isna().all().all()
