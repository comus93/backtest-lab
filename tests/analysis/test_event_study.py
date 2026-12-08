"""Independent deterministic fixtures for the provider-neutral event study."""

from __future__ import annotations

import json
import sqlite3
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from backtest_lab.analysis.event_study import EventStudyResult, event_study


SESSIONS = pd.bdate_range("2024-01-02", periods=38).strftime("%Y-%m-%d").tolist()
ENTRY = SESSIONS[1]
AVAILABLE = pd.Timestamp(f"{SESSIONS[0]} 16:00:00", tz="Asia/Seoul")


def make_event(event_id: str = "e1", symbol: str = "A", published: str = SESSIONS[0], **extra) -> dict:
    return {
        "source": "fixture",
        "source_id": event_id,
        "symbol": symbol,
        "published_date": published,
        "available_at": AVAILABLE,
        **extra,
    }


def make_prices(symbol: str = "A", opens: dict[str, float] | None = None, closes: dict[str, float] | None = None, highs: dict[str, float] | None = None, lows: dict[str, float] | None = None, *, missing: set[str] | None = None, suspended: set[str] | None = None, lock_open: set[str] | None = None, lock_close: set[str] | None = None) -> pd.DataFrame:
    opens, closes = opens or {}, closes or {}
    highs, lows = highs or {}, lows or {}
    missing, suspended = missing or set(), suspended or set()
    lock_open, lock_close = lock_open or set(), lock_close or set()
    rows = []
    for session in SESSIONS:
        if session in missing:
            continue
        open_ = opens.get(session, 100.0)
        close = closes.get(session, open_)
        rows.append({
            "symbol": symbol,
            "session": session,
            "interval": "1d",
            "open": np.nan if session in suspended else open_,
            "high": np.nan if session in suspended else highs.get(session, max(open_, close) + 5),
            "low": np.nan if session in suspended else lows.get(session, min(open_, close) - 5),
            "close": np.nan if session in suspended else close,
            "volume": np.nan if session in suspended else 1000.0,
            "status": "suspended" if session in suspended else "trading",
            "limit_lock_open": session in lock_open,
            "limit_lock_close": session in lock_close,
            "source": "independent_fixture",
            "price_basis": "unadjusted",
        })
    return pd.DataFrame(rows)


def run(events: list[dict], prices: pd.DataFrame | None = None, calendar: pd.DataFrame | None = None, **kwargs) -> EventStudyResult:
    return event_study(
        events=pd.DataFrame(events, columns=["source", "source_id", "symbol", "published_date", "available_at"]) if not events else pd.DataFrame(events),
        prices=make_prices() if prices is None else prices,
        calendar=pd.DataFrame({"session": SESSIONS}) if calendar is None else calendar,
        **kwargs,
    )


def return_row(result: EventStudyResult, horizon: int, event_id: str = "fixture|e1") -> pd.Series:
    return result.event_returns[
        result.event_returns["event_id"].eq(event_id) & result.event_returns["horizon"].eq(horizon)
    ].iloc[0]


def test_named_horizons_costs_tax_and_excursions_match_independent_values() -> None:
    closes = {session: 100.0 + 10.0 * i for i, session in enumerate(SESSIONS)}
    highs = {session: max(150.0, closes[session] + 5.0) for session in SESSIONS}
    lows = {session: min(80.0, closes[session] - 5.0) for session in SESSIONS}
    result = run([make_event()], make_prices(closes=closes, highs=highs, lows=lows), sell_tax_rate=0.003)
    expected_targets = {1: SESSIONS[1], 2: SESSIONS[2], 3: SESSIONS[3], 5: SESSIONS[5], 10: SESSIONS[10], 20: SESSIONS[20]}
    expected_closes = {1: 110.0, 2: 120.0, 3: 130.0, 5: 150.0, 10: 200.0, 20: 300.0}
    assert list(result.horizon_summary["horizon"]) == [1, 2, 3, 5, 10, 20]
    for horizon, target in expected_targets.items():
        row = return_row(result, horizon)
        raw = expected_closes[horizon] / 100.0 - 1.0
        cost = raw - 0.0005
        net = (1.0 + cost) * (1.0 - 0.003) - 1.0
        assert row["target_session"] == target
        assert row["raw_return"] == pytest.approx(raw)
        assert row["cost_return"] == pytest.approx(cost)
        assert row["net_return"] == pytest.approx(net)
        assert row["tax_return"] == pytest.approx(net - cost)
        assert row["mfe"] == pytest.approx(max(150.0, expected_closes[horizon] + 5.0) / 100.0 - 1.0)
        assert row["mae"] == pytest.approx(-0.20)
        assert row["mfe_session"] == (SESSIONS[10] if horizon == 10 else SESSIONS[20] if horizon == 20 else SESSIONS[5] if horizon == 5 else ENTRY)
        assert row["mae_session"] == ENTRY
    assert not result.event_returns["horizon"].eq(0).any()
    assert result.events.iloc[0]["entry_session"] == SESSIONS[1]
    assert result.events.iloc[0]["entry_open"] == 100.0
    assert "n_reference" not in result.horizon_summary.columns
    assert result.summary.iloc[0]["one_way_cost_bps"] == 5.0
    assert result.summary.iloc[0]["sell_tax_rate"] == 0.003


def test_mfe_mae_use_entry_session_and_first_reached_extreme_dates() -> None:
    prices = make_prices(
        opens={ENTRY: 100.0, SESSIONS[2]: 110.0, SESSIONS[3]: 120.0, SESSIONS[4]: 90.0},
        closes={ENTRY: 105.0, SESSIONS[2]: 108.0, SESSIONS[3]: 115.0, SESSIONS[4]: 95.0},
        highs={ENTRY: 130.0, SESSIONS[2]: 135.0, SESSIONS[3]: 125.0, SESSIONS[4]: 110.0},
        lows={ENTRY: 92.0, SESSIONS[2]: 90.0, SESSIONS[3]: 88.0, SESSIONS[4]: 89.0},
    )
    row_result = run([make_event()], prices)
    row = return_row(row_result, 1)
    assert row["mfe"] == pytest.approx(0.30)
    assert row["mfe_session"] == ENTRY
    assert row["mae"] == pytest.approx(-0.08)
    assert row["mae_session"] == ENTRY
    assert "daily OHLC sequence unverified" in row_result.summary.iloc[0]["mfe_mae_definition"]
    later = return_row(run([make_event()], prices), 2)
    assert later["mfe"] == pytest.approx(0.35)
    assert later["mfe_session"] == SESSIONS[2]
    assert later["mae"] == pytest.approx(-0.10)
    assert later["mae_session"] == SESSIONS[2]


def test_explicit_calendar_not_weekdays_or_symbol_rows_defines_horizons() -> None:
    # A weekend plus a market holiday are excluded from the actual exchange calendar.
    actual = pd.DataFrame({"session": ["2024-01-02", "2024-01-03", "2024-01-05", "2024-01-08"]})
    events = [make_event()]
    prices = make_prices(closes={"2024-01-03": 110.0, "2024-01-05": 120.0, "2024-01-08": 130.0})
    prices = prices[prices["session"].isin(actual["session"])]
    row = return_row(run(events, prices, actual), 2)
    assert row["entry_session"] == "2024-01-03"
    assert row["target_session"] == "2024-01-05"
    assert row["raw_return"] == pytest.approx(0.20)
    assert return_row(run(events, prices, actual), 5)["status"] == "censored"


def test_custom_calendar_instants_control_conservative_availability() -> None:
    calendar = pd.DataFrame({
        "session": SESSIONS[:3],
        "open_at": [pd.Timestamp(f"{s} 10:00:00", tz="Asia/Seoul") for s in SESSIONS[:3]],
        "close_at": [pd.Timestamp(f"{s} 16:00:00", tz="Asia/Seoul") for s in SESSIONS[:3]],
    })
    event = make_event(available_at=pd.Timestamp(f"{ENTRY} 09:30:00", tz="Asia/Seoul"))
    calendar = calendar.iloc[:2].copy()
    calendar.loc[1, "open_at"] = pd.Timestamp(f"{ENTRY} 09:45:00", tz="Asia/Seoul")
    result = run([event], calendar=calendar)
    assert result.events.iloc[0]["entry_status"] == "eligible"
    assert result.events.iloc[0]["entry_reason"] == "availability_before_entry_open"
    assert "supplied open_at/close_at" in result.summary.iloc[0]["calendar_assumption"]


def test_availability_at_or_after_entry_open_never_uses_same_session_open() -> None:
    event = make_event(available_at=pd.Timestamp(f"{ENTRY} 09:00:00", tz="Asia/Seoul"))
    result = run([event])
    assert result.events.iloc[0]["entry_status"] == "unavailable"
    assert result.events.iloc[0]["entry_reason"] == "availability_not_before_entry_open"
    assert not result.events.iloc[0]["analysis_eligible"]
    assert np.isnan(result.events.iloc[0]["entry_open"])
    assert result.event_returns["net_return"].isna().all()


@pytest.mark.parametrize("bad_available", [None, "not-a-time", "2024-01-02 16:00:00"])
def test_missing_invalid_or_naive_availability_is_unavailable(bad_available) -> None:
    result = run([make_event(available_at=bad_available)])
    assert result.events.iloc[0]["entry_reason"] == "missing_or_invalid_availability"
    assert result.events.iloc[0]["entry_status"] == "unavailable"
    assert result.event_returns["net_return"].isna().all()


def test_availability_alias_and_next_after_available_policy_are_explicit() -> None:
    event = make_event(available_at=None)
    event["availability"] = pd.Timestamp(f"{ENTRY} 10:00:00", tz="Asia/Seoul")
    result = run([event], availability_policy="next_after_available")
    assert result.events.iloc[0]["entry_session"] == SESSIONS[2]
    assert result.events.iloc[0]["entry_reason"] == "first_open_after_availability"
    assert return_row(result, 1)["target_session"] == SESSIONS[2]


def test_date_published_off_calendar_uses_first_later_actual_session() -> None:
    event = make_event(published="2024-01-06", available_at=pd.Timestamp("2024-01-06 12:00:00", tz="Asia/Seoul"))
    result = run([event])
    assert result.events.iloc[0]["entry_session"] == "2024-01-08"
    assert result.events.iloc[0]["entry_status"] == "eligible"


def test_missing_entry_missing_intervening_and_later_close_are_not_fabricated() -> None:
    entry_missing = run([make_event()], make_prices(missing={ENTRY}))
    assert entry_missing.events.iloc[0]["entry_status"] == "missing"
    assert entry_missing.events.iloc[0]["entry_reason"] == f"price_missing:{ENTRY}"
    assert np.isnan(entry_missing.events.iloc[0]["entry_open"])
    assert entry_missing.event_returns["net_return"].isna().all()

    missing_close = run([make_event()], make_prices(missing={SESSIONS[3]}))
    one = return_row(missing_close, 1)
    three = return_row(missing_close, 3)
    assert one["status"] == "valid"
    assert one["raw_return"] == pytest.approx(0.0)
    assert three["status"] == "missing"
    assert three["reason"] == f"price_missing:{SESSIONS[3]}"
    assert np.isnan(three["raw_return"])
    assert np.isnan(three["net_return"])
    assert np.isnan(three["mfe"])
    assert np.isnan(three["mae"])

    closed = run([make_event()], make_prices(lock_close={SESSIONS[3]}))
    closed_row = return_row(closed, 3)
    assert closed_row["target_close"] == 100.0
    assert np.isnan(closed_row["net_return"])


def test_explicit_suspension_is_distinct_from_missing_and_propagates() -> None:
    suspended = run([make_event()], make_prices(suspended={SESSIONS[3]}))
    one = return_row(suspended, 1)
    three = return_row(suspended, 3)
    assert one["status"] == "valid"
    assert three["status"] == "suspended"
    assert three["reason"] == f"suspension:{SESSIONS[3]}"
    assert np.isnan(three["net_return"])
    assert np.isnan(three["mfe"])
    assert np.isnan(three["mae"])

    suspended_entry = run([make_event()], make_prices(suspended={ENTRY}))
    assert suspended_entry.events.iloc[0]["entry_status"] == "suspended"
    assert suspended_entry.events.iloc[0]["entry_reason"] == f"suspension:{ENTRY}"
    assert suspended_entry.event_returns["net_return"].isna().all()


def test_limit_lock_entry_and_close_are_uncertain_not_executable() -> None:
    entry_lock = run([make_event()], make_prices(lock_open={ENTRY}))
    assert entry_lock.events.iloc[0]["entry_status"] == "uncertain"
    assert entry_lock.events.iloc[0]["entry_reason"] == f"limit_lock_open:{ENTRY}"
    assert not entry_lock.events.iloc[0]["analysis_eligible"]
    assert entry_lock.event_returns["net_return"].isna().all()

    close_lock = run([make_event()], make_prices(lock_close={SESSIONS[3]}))
    row = return_row(close_lock, 3)
    assert row["status"] == "uncertain"
    assert row["reason"] == f"limit_lock_close:{SESSIONS[3]}"
    assert np.isnan(row["raw_return"])
    assert np.isnan(row["net_return"])
    assert row["mfe"] == pytest.approx(0.05)
    assert row["mae"] == pytest.approx(-0.05)
    assert return_row(close_lock, 1)["status"] == "valid"


def test_zero_target_volume_is_uncertain_even_with_a_close() -> None:
    prices = make_prices()
    prices.loc[prices["session"].eq(SESSIONS[2]), "volume"] = 0.0
    row = return_row(run([make_event()], prices), 2)
    assert row["status"] == "uncertain"
    assert row["reason"] == f"no_traded_volume:{SESSIONS[2]}"
    assert np.isnan(row["net_return"])


def test_censoring_preserves_short_horizons_and_blank_unobserved_targets() -> None:
    calendar = pd.DataFrame({"session": SESSIONS[:3]})
    result = run([make_event()], calendar=calendar)
    valid = return_row(result, 1)
    censored = return_row(result, 3)
    assert valid["status"] == "valid"
    assert valid["target_session"] == SESSIONS[1]
    assert valid["net_return"] == pytest.approx(-0.0005)
    assert censored["status"] == "censored"
    assert censored["reason"] == "calendar_ends_before_horizon"
    assert censored["target_session"] == ""
    assert np.isnan(censored["raw_return"])
    assert np.isnan(censored["net_return"])
    assert censored["mfe"] == pytest.approx(0.05)
    assert censored["mfe_session"] == SESSIONS[1]


def test_duplicate_events_first_wins_and_later_rows_remain_visible() -> None:
    result = run([make_event(), make_event(title="duplicate")])
    assert result.events["event_id"].tolist() == ["fixture|e1", "fixture|e1"]
    assert result.events["duplicate"].tolist() == [False, True]
    assert result.events["duplicate_of"].tolist() == ["", "fixture|e1"]
    assert result.events["analysis_eligible"].tolist() == [True, False]
    assert result.events.iloc[1]["entry_reason"] == "duplicate_source_id"
    assert result.event_returns.groupby("event_id").size().eq(12).all()
    assert result.events["event_row_id"].tolist() == [0, 1]
    assert result.event_returns.groupby("event_row_id").size().eq(6).all()
    assert not result.event_returns.duplicated(["event_id", "horizon", "event_row_id"]).any()
    assert result.summary.iloc[0]["n_duplicate"] == 1


def test_same_source_id_other_source_is_not_duplicate() -> None:
    result = run([make_event(), make_event(source="another")])
    assert not result.events["duplicate"].any()
    assert result.events["event_id"].nunique() == 2


def test_overlapping_same_symbol_events_are_flagged_but_independent() -> None:
    event_two = make_event("e2", published=SESSIONS[2], available_at=pd.Timestamp(f"{SESSIONS[2]} 16:00:00", tz="Asia/Seoul"))
    result = run([make_event(), event_two])
    flagged = result.events[result.events["overlap"]]
    assert set(flagged["event_id"]) == {"fixture|e1", "fixture|e2"}
    assert flagged.iloc[0]["overlap_event_ids"] == "fixture|e2"
    assert flagged.iloc[1]["overlap_event_ids"] == "fixture|e1"
    assert flagged["analysis_eligible"].all()
    assert "no overlap or clustering correction" in result.summary.iloc[0]["interval_method"]


def test_nonoverlapping_events_are_not_flagged() -> None:
    event_two = make_event("e2", published=SESSIONS[30], available_at=pd.Timestamp(f"{SESSIONS[30]} 16:00:00", tz="Asia/Seoul"))
    result = run([make_event(), event_two])
    assert not result.events["overlap"].any()


def test_missing_symbol_and_no_next_session_are_honest_invalid_rows() -> None:
    missing_symbol = run([make_event(symbol=None)])
    assert missing_symbol.events.iloc[0]["entry_reason"] == "missing_symbol"
    assert missing_symbol.events.iloc[0]["entry_status"] == "invalid"
    assert missing_symbol.event_returns["net_return"].isna().all()

    no_next = run([make_event(published=SESSIONS[-1], available_at=pd.Timestamp(f"{SESSIONS[-1]} 16:00:00", tz="Asia/Seoul"))])
    assert no_next.events.iloc[0]["entry_status"] == "unavailable"
    assert no_next.events.iloc[0]["entry_reason"] == "no_next_calendar_session"
    assert no_next.event_returns["net_return"].isna().all()


def test_summary_statistics_and_coverage_reconcile_with_valid_returns() -> None:
    result = run([make_event(), make_event("e2")], pd.concat([make_prices("A"), make_prices("B")], ignore_index=True))
    values = result.event_returns[result.event_returns["horizon"].eq(1) & result.event_returns["status"].eq("valid")]["net_return"]
    summary = result.horizon_summary[result.horizon_summary["horizon"].eq(1)].iloc[0]
    assert summary["n_events"] == 2
    assert summary["n_valid"] == 2
    assert summary["mean_return"] == pytest.approx(values.mean())
    assert summary["median_return"] == pytest.approx(values.median())
    assert summary["win_rate"] == pytest.approx(values.gt(0).mean())
    assert summary["std_return"] == pytest.approx(values.std(ddof=1))
    assert summary["ci95_low"] <= summary["ci95_high"]
    assert summary["n_events"] == summary["n_valid"] + summary["n_invalid"]
    coverage = result.coverage[result.coverage["horizon"].eq(1)]
    assert coverage["count"].sum() == 2
    assert set(coverage["status"]) == {"valid"}
    entry_coverage = result.coverage[result.coverage["horizon"].eq(-1)]
    assert entry_coverage["count"].sum() == 2
    assert set(entry_coverage["status"]) == {"eligible"}


def test_single_observation_ci_is_missing_and_zero_cost_scenario_is_supported() -> None:
    result = run([make_event()], one_way_cost_bps=0.0, sell_tax_rate=0.0)
    horizon = result.horizon_summary[result.horizon_summary["horizon"].eq(1)].iloc[0]
    assert horizon["n_valid"] == 1
    assert np.isnan(horizon["std_return"])
    assert np.isnan(horizon["ci95_low"])
    assert horizon["ci_method"] == "insufficient_observations"
    assert return_row(result, 1)["net_return"] == pytest.approx(0.0)


def test_empty_inputs_have_complete_frame_contract() -> None:
    result = run([])
    assert list(result.events.columns) >= list(result.event_returns.columns)[:3]
    assert result.events.empty
    assert result.event_returns.empty
    assert len(result.horizon_summary) == 6
    assert (result.horizon_summary["n_valid"] == 0).all()
    assert result.coverage.empty
    assert len(result.summary) == 1
    assert result.summary.iloc[0]["n_input_events"] == 0


def test_inputs_are_not_mutated_and_repeated_calls_are_deterministic() -> None:
    events = pd.DataFrame([make_event()])
    prices = make_prices()
    calendar = pd.DataFrame({"session": SESSIONS})
    snapshots = [frame.copy(deep=True) for frame in (events, prices, calendar)]
    first = event_study(events=events, prices=prices, calendar=calendar)
    second = event_study(events=events, prices=prices, calendar=calendar)
    for frame, original in zip((events, prices, calendar), snapshots, strict=True):
        pd.testing.assert_frame_equal(frame, original)
    for name in ("events", "event_returns", "horizon_summary", "coverage", "summary"):
        pd.testing.assert_frame_equal(getattr(first, name), getattr(second, name))


@pytest.mark.parametrize(
    "mutate, match",
    [
        (lambda p: p.drop(columns="close"), "missing required columns"),
        (lambda p: pd.concat([p, p.iloc[[0]]], ignore_index=True), "duplicate symbol/session"),
        (lambda p: p.assign(interval="1m"), "daily prices"),
        (lambda p: p.assign(status="unknown"), "status must be trading or suspended"),
        (lambda p: p.assign(open=-1.0), "must be positive"),
    ],
)
def test_invalid_price_inputs_are_rejected(mutate, match) -> None:
    prices = mutate(make_prices())
    with pytest.raises(ValueError, match=match):
        run([make_event()], prices)


def test_invalid_calendar_order_duplicates_and_costs_are_rejected() -> None:
    with pytest.raises(ValueError, match="unique"):
        run([make_event()], calendar=pd.DataFrame({"session": [SESSIONS[0], SESSIONS[0]]}))
    with pytest.raises(ValueError, match="strictly ordered"):
        run([make_event()], calendar=pd.DataFrame({"session": [SESSIONS[1], SESSIONS[0]]}))
    with pytest.raises(ValueError, match="calendar must contain"):
        run([make_event()], calendar=pd.DataFrame({"session": []}))
    with pytest.raises(ValueError, match="one_way_cost_bps"):
        run([make_event()], one_way_cost_bps=-1)
    with pytest.raises(ValueError, match="sell_tax_rate"):
        run([make_event()], sell_tax_rate=1)


def test_optional_bounded_real_evidence_smoke_uses_calendar_and_no_raw_rows() -> None:
    evidence_path = Path("C:/Users/comus/.agentdock/tmp/p0-03-toss-poc/evidence.json")
    coverage_path = evidence_path.with_name("coverage.json")
    if not evidence_path.exists() or not coverage_path.exists():
        pytest.skip("optional local P0 evidence is unavailable")
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    coverage = json.loads(coverage_path.read_text(encoding="utf-8"))
    sample = evidence["samples"][0]
    sample_coverage = next(row for row in coverage if row["symbol"] == sample["symbol"])
    bars = [bar for page in sample["pages"] for bar in page["bars"]]
    sessions = sample_coverage["calendar_expected_dates"]
    assert sessions is not None, "P0 evidence must explicitly supply actual exchange sessions"
    with tempfile.TemporaryDirectory(prefix="event-study-smoke-") as temp_dir:
        connection = sqlite3.connect(str(Path(temp_dir) / "evidence.sqlite"))
        try:
            connection.executescript(
                """
                CREATE TABLE samples (symbol TEXT, event_date TEXT);
                CREATE TABLE prices (
                    symbol TEXT, session TEXT, open REAL, high REAL,
                    low REAL, close REAL, volume REAL
                );
                CREATE TABLE calendar (symbol TEXT, session TEXT);
                """
            )
            connection.execute(
                "INSERT INTO samples (symbol, event_date) VALUES (?, ?)",
                (sample["symbol"], sample["event_date"]),
            )
            connection.executemany(
                "INSERT INTO prices (symbol, session, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        sample["symbol"], pd.Timestamp(bar["date"]).date().isoformat(),
                        bar["open"], bar["high"], bar["low"], bar["close"], bar["volume"],
                    )
                    for bar in bars
                ],
            )
            connection.executemany(
                "INSERT INTO calendar (symbol, session) VALUES (?, ?)",
                [(sample["symbol"], session) for session in sessions],
            )
            symbol, published_date = connection.execute(
                "SELECT symbol, event_date FROM samples ORDER BY symbol, event_date LIMIT 1"
            ).fetchone()
            price_rows = connection.execute(
                """
                SELECT p.symbol, p.session, p.open, p.high, p.low, p.close, p.volume
                FROM prices AS p
                JOIN samples AS e ON e.symbol = p.symbol
                WHERE p.symbol = ?
                ORDER BY p.session
                LIMIT 100
                """,
                (symbol,),
            ).fetchall()
            session_rows = connection.execute(
                "SELECT session FROM calendar WHERE symbol = ? ORDER BY session LIMIT 100",
                (symbol,),
            ).fetchall()
        finally:
            connection.close()
    prices = pd.DataFrame(price_rows, columns=["symbol", "session", "open", "high", "low", "close", "volume"])
    prices["source"] = "toss_p0_smoke"
    prices["price_basis"] = "unadjusted"
    calendar = pd.DataFrame(session_rows, columns=["session"])
    event = pd.DataFrame([{
        "source": "toss_p0_smoke", "source_id": "local-evidence", "symbol": symbol,
        "published_date": published_date, "available_at": pd.Timestamp(f"{published_date} 23:59:59", tz="Asia/Seoul"),
    }])
    result = event_study(events=event, prices=prices, calendar=calendar)
    assert len(result.event_returns) == 6
    assert result.event_returns["event_id"].eq("toss_p0_smoke|local-evidence").all()
    assert result.events.iloc[0]["analysis_eligible"]
    assert result.summary.iloc[0]["scope"].endswith("no fabricated returns")
