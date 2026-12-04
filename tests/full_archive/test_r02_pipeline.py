"""Fixture tests for the r02 20-case FULL preparation path.

The tests never read the production stock.db, never execute the real 20-case
study and never create a Run beneath ``runs/``.  They use temporary SQLite
fixtures and the existing concept engine only to exercise the schema-v3
writer/exporter contracts.
"""

from __future__ import annotations

import dataclasses
import json
import math
import sqlite3
import time
from pathlib import Path

import pandas as pd
import pytest

from backtest_lab.full_archive import r02_pipeline
from backtest_lab.full_archive import market
from backtest_lab.full_archive import native as native_module
from backtest_lab.full_archive.native import RunWriter
from backtest_lab.strategies.gold_trend_research import concept_engine


def _make_stock_db(
    path: Path,
    *,
    all_end: str,
    inda_start: str | None = None,
    start: str = "2012-01-03",
    fixture: bool = False,
    exclude_dates: tuple[str, ...] = (),
) -> Path:
    connection = sqlite3.connect(path)
    try:
        connection.executescript(
            "CREATE TABLE global_price("
            "Date TEXT NOT NULL, High REAL, Low REAL, Open REAL, Close REAL, "
            "Volume REAL, AdjClose REAL, ticker TEXT NOT NULL, "
            "PRIMARY KEY(Date, ticker)) WITHOUT ROWID;"
            "CREATE TABLE global_ticker("
            "Name TEXT, Symbol TEXT NOT NULL, Exchange TEXT, Sector TEXT, "
            "\"Market Cap\" TEXT, country TEXT NOT NULL, date TEXT NOT NULL, "
            "PRIMARY KEY(Symbol, country)) WITHOUT ROWID;"
        )
        excluded = {pd.Timestamp(value) for value in exclude_dates}
        if fixture:
            connection.executescript(
                "CREATE TABLE r02_fixture_metadata("
                "key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;"
                "CREATE TABLE r02_fixture_calendar("
                "Date TEXT PRIMARY KEY) WITHOUT ROWID;"
            )
            connection.executemany(
                "INSERT INTO r02_fixture_metadata(key,value) VALUES (?,?)",
                [
                    ("fixture_kind", "synthetic"),
                    ("coverage_start", start),
                    ("coverage_end", all_end),
                ],
            )
            calendar = pd.bdate_range(start, all_end)
            calendar = calendar[~calendar.isin(excluded)]
            connection.executemany(
                "INSERT INTO r02_fixture_calendar(Date) VALUES (?)",
                [(stamp.strftime("%Y-%m-%d"),) for stamp in calendar],
            )
        for symbol in r02_pipeline.ASSET_SYMBOLS:
            connection.execute(
                "INSERT INTO global_ticker("
                "Name, Symbol, Exchange, Sector, \"Market Cap\", country, date"
                ") VALUES (?,?,?,?,?,?,?)",
                (symbol, symbol, "ETF/US", "ETF", None, "US", all_end),
            )
            first = inda_start if symbol == "INDA" and inda_start else start
            dates = pd.bdate_range(first, all_end)
            dates = dates[~dates.isin(excluded)]
            rows = []
            for index, stamp in enumerate(dates):
                close = 100.0 + index * 0.01
                rows.append(
                    (
                        stamp.strftime("%Y-%m-%d"),
                        close * 1.01,
                        close * 0.99,
                        close,
                        close,
                        1_000_000.0,
                        close,
                        symbol,
                    )
                )
            connection.executemany(
                "INSERT INTO global_price("
                "Date, High, Low, Open, Close, Volume, AdjClose, ticker"
                ") VALUES (?,?,?,?,?,?,?,?)",
                rows,
            )
        connection.commit()
    finally:
        connection.close()
    return path


def _fixture_db(tmp_path: Path) -> Path:
    return _make_stock_db(
        tmp_path / "stock-fixture.db",
        all_end="2019-12-31",
        start="2017-01-01",
        fixture=True,
        exclude_dates=("2018-01-01",),
    )


def _realish_fixture(tmp_path: Path) -> Path:
    return _make_stock_db(
        tmp_path / "stock-realish.db",
        all_end="2026-11-06",
        inda_start="2012-02-03",
        fixture=False,
    )


FIXTURE_WINDOW = {
    "warmup_start": "2017-01-01",
    "start_date": "2018-01-01",
    "end_date": "2019-12-31",
}


def _approved_plan(db_path: Path):
    return r02_pipeline.prepare_r02_study(
        db_path=db_path,
        price_basis="adj_close_ratio",
        share_semantics="integer_research_units",
        fixture_mode=True,
        **FIXTURE_WINDOW,
    )


def _write_calendar_artifact(
    path: Path,
    sessions: list[str],
    *,
    approved: bool = True,
    provider: str = "exchange_calendars",
    version: str = "4.13.4",
) -> Path:
    payload = {
        "calendar": "XNYS",
        "provider": provider,
        "provider_version": version,
        "approved": approved,
        "coverage_start": sessions[0],
        "coverage_end": sessions[-1],
        "sessions": list(sessions),
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _calendar_sessions(
    db_path: Path,
    *,
    start: str = "2012-01-01",
    end: str = "2026-11-06",
) -> list[str]:
    connection = sqlite3.connect(db_path)
    try:
        return [
            str(row[0])
            for row in connection.execute(
                "SELECT Date FROM global_price WHERE ticker='SPY' "
                "AND Date BETWEEN ? AND ? ORDER BY Date",
                (start, end),
            )
        ]
    finally:
        connection.close()


def _production_plan(db_path: Path, **overrides):
    end = overrides.get("end_date", r02_pipeline.REQUESTED_END)
    artifact = _write_calendar_artifact(
        db_path.with_name(db_path.stem + "-xnys.json"),
        _calendar_sessions(db_path, end=end),
    )
    return r02_pipeline.prepare_r02_study(
        db_path=db_path, calendar_path=artifact, **overrides
    )


def _write_fixture_run(tmp_path: Path, plan, cases=3) -> Path:
    db_path = tmp_path / "research.sqlite"
    asset_id = r02_pipeline._asset_id("SPY", "adj_close_ratio")
    assets = [
        {
            "asset_id": asset_id,
            "asset_key": "US:SPY",
            "symbol": "SPY",
            "market": "US",
            "currency": "USD",
            "source": "stock.db",
            "source_symbol": "SPY",
            "price_basis": "adj_close_ratio",
            "calendar": "XNYS",
        }
    ]
    dates = pd.bdate_range("2017-01-01", "2019-12-31")
    dates = dates[dates != pd.Timestamp("2018-01-01")]
    closes = pd.Series(
        [100.0 + index * 0.01 for index in range(len(dates))], index=dates
    )
    input_rows = [
        {
            "asset_id": asset_id,
            "timestamp": stamp.strftime("%Y-%m-%d"),
            "close": float(close),
            "open": float(close),
            "high": float(close) * 1.01,
            "low": float(close) * 0.99,
            "volume": 1_000_000.0,
            "adj_close": float(close),
            "dividends": None,
            "stock_splits": None,
            "capital_gains": None,
            "extras_json": None,
        }
        for stamp, close in closes.items()
    ]
    metadata = {
        "run_key": "gold_trend_research/r02/20990101-0001",
        "strategy_id": "gold_trend_research",
        "revision": "r02",
        "execution_kind": "fixture",
        "parent_run_key": None,
        "schema_version": 3,
        "contract_version": "2.1",
        "code_sha": "fixture",
        "dirty_source_hash": r02_pipeline.native_pipeline._sha256_text("{}"),
        "dependency_versions": {},
        "initial_settings": {
            "share_semantics": "integer_research_units",
            "price_basis": "adj_close_ratio",
        },
        "input_fingerprint": "a" * 64,
        "source_basis": "fixture stock.db",
        "price_basis": "adj_close_ratio",
        "calendar": "XNYS",
        "timezone": "America/New_York",
        "fee_slippage_flow_timing": {},
        "metric_definition": {},
        "execution_status": "completed",
    }
    indicator_metadata, indicator_frame = r02_pipeline.build_indicator_metadata(
        case_id="SPY__PYRAMID",
        asset_id=asset_id,
        price_basis="adj_close_ratio",
        closes=closes,
        calculation_start="2018-01-02",
        calculation_end="2019-12-31",
    )
    metadata["indicator_frame_digests"] = {
        indicator_metadata.fingerprint: r02_pipeline.frame_summary(
            indicator_frame
        )
    }
    writer = RunWriter(db_path)
    writer.initialize(metadata, assets, input_rows)
    kinds = ("BH", "TREND25", "TREND2", "SMA50")
    decision_digests: dict[str, str] = {}
    for spec, engine_kind in zip(plan.cases[:cases], kinds):
        writer.register_case(
            r02_pipeline._case_record(plan, spec),
            case_assets=r02_pipeline._case_assets(spec, plan),
            benchmarks=r02_pipeline._benchmarks(spec),
        )
        if engine_kind == "SMA50":
            from backtest_lab.strategies.gold_trend_research import r02
            payload = r02.run_case("SPY", closes, "SMA50", params=r02.DEFAULT_SMA50_PARAMS)
        else:
            payload = concept_engine.run_case(
                "SPY",
                closes,
                engine_kind,
                observer_factory=(
                    lambda symbol, strategy, case_id=spec.case_id: writer.observer(
                        case_id, strategy
                    )
                ),
            )
        decision_frame = payload.get("decisions")
        decision_digests[spec.case_id] = (
            r02_pipeline.decision_timestamp_digest(
                decision_frame["timestamp"].tolist()
                if isinstance(decision_frame, pd.DataFrame)
                and not decision_frame.empty
                else []
            )
        )
        writer.finish_case(
            spec.case_id,
            payload["result"],
            r02_pipeline._summary_metrics(payload, spec),
        )
    writer._connection.execute(
        "INSERT INTO run_metadata(key, value_json) VALUES (?,?)",
        (
            "decision_timestamp_digests",
            r02_pipeline.native_pipeline._canonical_json(decision_digests),
        ),
    )
    if cases >= 3:
        writer.register_indicator_series(
            [indicator_metadata],
            {"SPY__PYRAMID": indicator_metadata.fingerprint},
        )
    if cases >= 20:
        sma50_metadata, sma50_frame = r02_pipeline.build_indicator_metadata(
            case_id="SPY__SMA50",
            asset_id=asset_id,
            price_basis="adj_close_ratio",
            closes=closes,
            calculation_start="2018-01-02",
            calculation_end="2019-12-31",
        )
        writer.register_indicator_series(
            [sma50_metadata], {"SPY__SMA50": sma50_metadata.fingerprint}
        )
        writer._connection.execute(
            "INSERT INTO run_metadata(key, value_json) VALUES (?,?)",
            ("indicator_frame_digests", r02_pipeline.native_pipeline._canonical_json({
                indicator_metadata.fingerprint: r02_pipeline.frame_summary(indicator_frame),
                sma50_metadata.fingerprint: r02_pipeline.frame_summary(sma50_frame),
            })),
        )
    writer.finish()
    return db_path


def test_case_universe_matches_approved_scope() -> None:
    from backtest_lab.strategies.gold_trend_research import r02

    cases = r02_pipeline.build_case_specs()
    assert len(cases) == r02_pipeline.EXPECTED_CASES == 20
    assert {case.asset for case in cases} == set(r02_pipeline.ASSET_SYMBOLS)
    assert {case.token for case in cases} == set(r02_pipeline.STRATEGY_TOKENS)
    original = cases[:15]
    assert [case.case_id for case in original] == [
        f"{symbol}__{token}"
        for symbol in r02_pipeline.ASSET_SYMBOLS
        for token in ("BH", "TREND25", "PYRAMID")
    ]
    assert [case.case_index for case in original] == list(range(1, 16))
    for asset in r02_pipeline.ASSET_SYMBOLS:
        bh, trend, pyramid = [
            case for case in original if case.asset == asset
        ]
        assert bh.parameters == {"target": 1.0}
        assert trend.parameters == r02_pipeline.TREND25_PARAMS
        assert pyramid.parameters == {
            **r02_pipeline.DEFAULT_PYRAMID_PARAMS,
            "execution_rule": "next_eligible_close",
            "transaction_cost_rate": 0.0005,
        }
    assert [case.case_id for case in cases[15:]] == [
        f"{symbol}__SMA50" for symbol in r02_pipeline.ASSET_SYMBOLS
    ]
    assert [case.case_index for case in cases[15:]] == list(range(16, 21))
    sma50 = cases[15]
    assert sma50.label == "SMA50 Deviation Pyramiding"
    assert sma50.kind == "SMA50"
    assert sma50.parameters == {
        **r02.DEFAULT_SMA50_PARAMS,
        "execution_rule": "next_eligible_close",
        "transaction_cost_rate": 0.0005,
    }
    assert sma50.parameters["order_ratio"] == pytest.approx(0.1)
    assert sma50.parameters["entry_multiplier"] == pytest.approx(1.0)
    assert sma50.parameters["buy_multiplier"] == pytest.approx(1.0)
    assert sma50.parameters["sell_multiplier"] == pytest.approx(2.0)
    assert sma50.benchmark_case_id == "SPY__BH"
    pyramid = next(case for case in cases if case.token == "PYRAMID")
    assert pyramid.parameters["order_ratio"] == pytest.approx(0.10)
    assert pyramid.parameters["sell_multiplier"] == pytest.approx(2.0)
    assert pyramid.benchmark_case_id == "SPY__BH"


def test_sma50_decision_rules_and_next_close_fills() -> None:
    from backtest_lab.strategies.gold_trend_research import indicator_methods, r02

    dates = pd.bdate_range("2017-01-02", periods=180)
    prices = pd.Series(
        [100.0 + 0.05 * index + 10.0 * math.sin(index / 12.0)
         for index in range(len(dates))],
        index=dates,
        name="SPY",
    )
    asset_id = r02_pipeline._asset_id("SPY", "adj_close_ratio")
    metadata, signals = r02_pipeline.build_indicator_metadata(
        case_id="SPY__SMA50",
        asset_id=asset_id,
        price_basis="adj_close_ratio",
        closes=prices,
        calculation_start="2017-01-02",
        calculation_end=str(dates[-1].date()),
    )
    assert metadata.indicator_name == indicator_methods.INDICATOR_SMA50_DEVIATION
    assert signals.index.equals(dates)
    for column in ("reference_close", "sma50", "deviation", "previous_deviation", "delta"):
        assert column in signals
    assert signals["sma50"].iloc[:49].isna().all()
    assert pd.isna(signals["sma50"].iloc[49]) is False
    pd.testing.assert_series_equal(
        signals["reference_close"], prices.rename(asset_id), check_names=False
    )
    expected_d = 100.0 * (prices / prices.rolling(50).mean() - 1.0)
    pd.testing.assert_series_equal(signals["deviation"], expected_d, check_names=False)
    pd.testing.assert_series_equal(
        signals["delta"], expected_d - expected_d.shift(1), check_names=False
    )

    connection = sqlite3.connect(":memory:")
    try:
        connection.executescript(native_module.RUN_DDL)
        # This independent result uses the strategy contract directly, then
        # serializes only the same decision/fill evidence the pipeline writes.
        connection.execute(
            "INSERT INTO assets(asset_pk,asset_id,asset_key,symbol,market,currency,"
            "source,source_symbol,price_basis,calendar) VALUES "
            "(1,?,?,?,?,?,?,?,?,?)",
            (asset_id, "US:SPY", "SPY", "US", "USD", "fixture", "SPY",
             "adj_close_ratio", "XNYS"),
        )
        connection.execute(
            "INSERT INTO cases(case_pk,case_id,label,kind,strategy_id,revision,"
            "parameters_json,start_date,end_date,currency,initial_cash,"
            "initial_performance,metric_basis) VALUES "
            "(1,'SPY__SMA50','SMA50 Deviation Pyramiding','SMA50',"
            "'gold_trend_research','r02',?,'2017-03-10',?,'USD',1000000,100,'fixture')",
            (json.dumps(r02_pipeline.DEFAULT_SMA50_PARAMS), str(dates[-1].date())),
        )
        connection.execute(
            "INSERT INTO case_assets(case_pk,asset_pk,role) VALUES (1,1,'trade')"
        )
        connection.executemany(
            "INSERT INTO input_prices(asset_pk,timestamp,close) VALUES (1,?,?)",
            [(stamp.strftime("%Y-%m-%d"), float(close))
             for stamp, close in prices.items()],
        )
        connection.executemany(
            "INSERT INTO case_state(case_pk,timestamp,is_prestart,nav,cash,"
            "performance_index,external_flow,actual_exposure,target_exposure) "
            "VALUES (1,?,0,1000000,1000000,100,0,0,NULL)",
            [(stamp.strftime("%Y-%m-%d"),) for stamp in dates
             if stamp >= pd.Timestamp("2017-03-10")],
        )
        connection.execute(
            "INSERT INTO case_state(case_pk,timestamp,is_prestart,nav,cash,"
            "performance_index,external_flow,actual_exposure,target_exposure) "
            "VALUES (1,'2016-12-31',1,1000000,1000000,100,0,0,NULL)"
        )
        payload = r02.run_case(
            "SPY", prices, "SMA50", params=r02.DEFAULT_SMA50_PARAMS,
            config=r02.runtime_config(r02_pipeline.TRANSACTION_COST_RATE),
            start="2017-03-10", end=dates[-1],
        )
        decision_records = r02_pipeline._normalized_decision_records(
            payload["decisions"]
        )
        active_decisions = [
            record for record in decision_records
            if r02_pipeline._date_token(record["timestamp"]) >= "2017-03-10"
        ]
        for decision_id, record in enumerate(active_decisions, 1):
            details = {
                key: value for key, value in record.items()
                if key not in {
                    "timestamp", "signal_date", "execution_date",
                    "deviation", "previous_deviation", "delta",
                }
            }
            details["execution_reference_close"] = (
                None if pd.isna(record["execution_reference_close"])
                else float(record["execution_reference_close"])
            )
            # execution_date is structured by RunWriter, not details_json.
            connection.execute(
                "INSERT INTO decisions(case_pk,decision_id,timestamp,decision_type,"
                "details_json) VALUES (1,?,?,?,?)",
                (decision_id, r02_pipeline._date_token(record["timestamp"]),
                 "target_update", json.dumps(details)),
            )
        active_dates = {
            r02_pipeline._date_token(record["timestamp"])
            for record in active_decisions
        }
        for fill in payload["result"].fills:
            matching = payload["decisions"].loc[
                (payload["decisions"]["execution_date"] == fill.timestamp)
                & payload["decisions"]["timestamp"].map(r02_pipeline._date_token).isin(active_dates)
            ]
            decision = next(
                row[0] for row in connection.execute(
                    "SELECT decision_id FROM decisions WHERE timestamp=?",
                    (r02_pipeline._date_token(matching["timestamp"].iloc[0]),)
                )
            )
            fill_slippage = abs(float(fill.fill_price) - float(fill.reference_price)) * float(fill.quantity)
            connection.execute(
                "INSERT INTO fills(case_pk,fill_id,decision_id,timestamp,asset_pk,"
                "side,quantity,reference_price,fill_price,notional,fee,slippage,cost) "
                "VALUES (1,?,?,?,1,?,?,?,?,?,?,?,?)",
                (decision, decision, r02_pipeline._date_token(fill.timestamp),
                 fill.side, float(fill.quantity), float(fill.reference_price),
                 float(fill.fill_price), float(fill.quantity * fill.fill_price),
                 float(fill.fee), fill_slippage, float(fill.fee + fill_slippage)),
            )
        for row in payload["positions"].itertuples():
            if float(row.quantity) > 0.0:
                connection.execute(
                    "INSERT INTO asset_holdings(case_pk,timestamp,asset_pk,quantity,"
                    "market_value,actual_weight) VALUES (1,?,1,?,?,?)",
                    (r02_pipeline._date_token(row.timestamp), float(row.quantity),
                     float(row.quantity * row.price), float(row.actual_weight)),
                )
        result = r02_pipeline._verify_sma50_results(connection)
        assert result["failure_count"] == 0, result
        assert len(result["cases"]) == 1
        assert result["cases"][0]["linked_fills"] > 0
        order_types = {
            json.loads(row[0])["order_type"]
            for row in connection.execute("SELECT details_json FROM decisions")
        }
        assert "entry" in order_types
        assert "sell" in order_types
    finally:
        connection.close()


def test_comparison_pairs_preserve_existing_and_add_sma50(tmp_path: Path) -> None:
    db_path = tmp_path / "comparison.sqlite"
    connection = sqlite3.connect(db_path)
    try:
        connection.executescript(
            "CREATE TABLE cases(case_pk INTEGER PRIMARY KEY, case_id TEXT, kind TEXT);"
            "CREATE TABLE case_assets(case_pk INTEGER, asset_pk INTEGER, role TEXT);"
            "CREATE TABLE assets(asset_pk INTEGER PRIMARY KEY, symbol TEXT);"
        )
        for asset_index, asset in enumerate(r02_pipeline.ASSET_SYMBOLS, 1):
            connection.execute(
                "INSERT INTO assets(asset_pk,symbol) VALUES (?,?)", (asset_index, asset)
            )
            for token_index, token in enumerate(r02_pipeline.STRATEGY_TOKENS):
                case_pk = (asset_index - 1) * 4 + token_index + 1
                connection.execute(
                    "INSERT INTO cases VALUES (?,?,?)",
                    (case_pk, f"{asset}__{token}", token),
                )
                connection.execute(
                    "INSERT INTO case_assets VALUES (?,?,'trade')",
                    (case_pk, asset_index),
                )
        connection.commit()
    finally:
        connection.close()
    pairs = r02_pipeline._comparison_pairs_from_archive(db_path)
    assert len(pairs) == 30
    for pair in pairs:
        asset = pair["left_case_id"].split("__")[0]
        left = pair["left_case_id"].split("__")[1]
        right = pair["right_case_id"].split("__")[1]
        assert pair["left_case_id"] == f"{asset}__{left}"
        assert pair["right_case_id"] == f"{asset}__{right}"
        assert (left, right) in {
            ("PYRAMID", "BH"), ("TREND25", "BH"), ("PYRAMID", "TREND25"),
            ("SMA50", "BH"), ("SMA50", "TREND25"), ("SMA50", "PYRAMID"),
        }


def test_approved_scope_constants_are_frozen() -> None:
    assert r02_pipeline.REQUESTED_START == "2013-01-01"
    assert r02_pipeline.REQUESTED_END == "2026-11-06"
    assert r02_pipeline.WARMUP_START == "2012-01-01"
    assert r02_pipeline.APPROVED_PRICE_BASIS == "adj_close_ratio"
    assert r02_pipeline.APPROVED_SHARE_SEMANTICS == "integer_research_units"
    assert r02_pipeline.EXPECTED_CASES == 20


def test_production_defaults_are_ready_on_full_coverage(tmp_path: Path) -> None:
    db_path = _realish_fixture(tmp_path)
    plan = _production_plan(db_path)
    assert plan.status == "ready", plan.blockers
    assert plan.blockers == ()
    assert plan.price_basis == "adj_close_ratio"
    assert plan.share_semantics == "integer_research_units"
    assert plan.requested_start == "2013-01-01"
    assert plan.requested_end == "2026-11-06"
    assert plan.calendar_source == r02_pipeline.CALENDAR_SOURCE_APPROVED
    assert plan.calendar_provider == "exchange_calendars"
    assert plan.calendar_provider_version == "4.13.4"
    assert plan.calendar_sha256 is not None
    assert plan.coverage.union_last == "2026-11-06"
    # INDA lists later; the shared common window starts at its first session.
    assert plan.coverage.common_first == "2012-02-03"
    inda = next(
        asset for asset in plan.coverage.assets if asset.symbol == "INDA"
    )
    assert inda.warmup_rows > 0
    assert inda.warmup_direction != 0
    assert inda.warmup_confirmed_lines >= r02_pipeline.MIN_WARMUP_CONFIRMED_LINES
    marker = r02_pipeline.approved_scope_marker(plan)
    assert marker["requested_end"] == "2026-11-06"
    assert marker["price_basis"] == "adj_close_ratio"
    assert marker["share_semantics"] == "integer_research_units"
    assert marker["calendar_source"] == r02_pipeline.CALENDAR_SOURCE_APPROVED
    assert r02_pipeline._approved_scope_failures(marker) == []


def test_production_requires_approved_calendar_artifact(tmp_path: Path) -> None:
    plan = r02_pipeline.prepare_r02_study(db_path=_realish_fixture(tmp_path))
    assert plan.status == "blocked"
    codes = {blocker.code for blocker in plan.blockers}
    assert codes == {"approved_calendar_missing"}
    assert plan.calendar_source == r02_pipeline.CALENDAR_SOURCE_PRICE_DATES
    assert any("calendar artifact" in warning for warning in plan.warnings)


def test_cleared_policy_decisions_reopen_blockers(tmp_path: Path) -> None:
    plan = _production_plan(
        _realish_fixture(tmp_path),
        price_basis=None,
        share_semantics=None,
    )
    codes = {blocker.code for blocker in plan.blockers}
    assert plan.status == "blocked"
    assert {
        "price_basis_policy_unapproved",
        "share_semantics_policy_unapproved",
    } <= codes


def test_production_execution_refuses_an_unapproved_window(tmp_path: Path) -> None:
    db_path = _make_stock_db(
        tmp_path / "short-end.db",
        all_end="2026-11-05",
        start="2012-01-03",
    )
    plan = _production_plan(db_path, end_date="2026-11-05")
    assert plan.status == "ready", plan.blockers
    run_root = tmp_path / "runs"
    with pytest.raises(r02_pipeline.R02RunBlocked) as error:
        r02_pipeline.execute_r02_run(
            plan,
            run_root=run_root,
            execution_approved=True,
        )
    assert [blocker.code for blocker in error.value.blockers] == [
        "approved_scope_mismatch"
    ]
    assert not run_root.exists()


def test_fixture_marker_is_required_even_for_copied_data(tmp_path: Path) -> None:
    copied = tmp_path / "copied-real.db"
    copied.write_bytes(_realish_fixture(tmp_path).read_bytes())
    plan = r02_pipeline.prepare_r02_study(
        db_path=copied,
        price_basis="adj_close_ratio",
        share_semantics="integer_research_units",
        fixture_mode=True,
        **FIXTURE_WINDOW,
    )
    codes = {(blocker.code, blocker.subject) for blocker in plan.blockers}
    assert plan.status == "blocked"
    assert ("fixture_marker_missing", str(copied.resolve())) in codes


def test_fixture_semantics_require_explicit_fixture_mode(tmp_path: Path) -> None:
    # A synthetic DB read without fixture_mode is an ordinary price source:
    # in-file fixture tables are ignored, no fixture marker is required, but
    # the official path still needs the approved independent calendar.
    db_path = _fixture_db(tmp_path)
    plain = r02_pipeline.prepare_r02_study(
        db_path=db_path,
        price_basis="adj_close_ratio",
        share_semantics="integer_research_units",
        **FIXTURE_WINDOW,
    )
    assert plain.status == "blocked"
    assert {blocker.code for blocker in plain.blockers} == {
        "approved_calendar_missing"
    }
    assert plain.fixture_mode is False
    assert plain.calendar_source == r02_pipeline.CALENDAR_SOURCE_PRICE_DATES

    approved = _production_plan(db_path, **FIXTURE_WINDOW)
    assert approved.status == "ready", approved.blockers
    assert approved.fixture_mode is False
    assert approved.calendar_source == r02_pipeline.CALENDAR_SOURCE_APPROVED

    # The retired fixture-only unit token is not an accepted production token.
    other = _make_stock_db(
        tmp_path / "stock-fixture-2.db",
        all_end="2019-12-31",
        start="2017-01-01",
        fixture=True,
        exclude_dates=("2018-01-01",),
    )
    rejected = r02_pipeline.prepare_r02_study(
        db_path=other,
        price_basis="adj_close_ratio",
        share_semantics="research_fixture_integer_units",
        **FIXTURE_WINDOW,
    )
    assert rejected.status == "blocked"
    assert "share_semantics_unknown" in {
        blocker.code for blocker in rejected.blockers
    }


def test_fixture_declared_short_coverage_blocks_common_start(tmp_path: Path) -> None:
    db_path = _make_stock_db(
        tmp_path / "late.db",
        all_end="2020-12-31",
        start="2020-01-02",
        fixture=True,
    )
    plan = r02_pipeline.prepare_r02_study(
        db_path=db_path,
        price_basis="adj_close_ratio",
        share_semantics="integer_research_units",
        fixture_mode=True,
        warmup_start="2017-01-01",
        start_date="2017-01-01",
        end_date="2020-12-31",
    )
    codes = {(blocker.code, blocker.subject) for blocker in plan.blockers}
    assert plan.status == "blocked"
    assert plan.coverage.union_first == "2020-01-02"
    assert ("warmup_start_not_covered", "shared") in codes
    assert ("requested_start_not_covered", "shared") in codes


def test_fixture_calendar_limit_is_enforced(tmp_path: Path) -> None:
    db_path = _make_stock_db(
        tmp_path / "long.db",
        all_end="2020-12-31",
        start="2010-01-04",
        fixture=True,
    )
    plan = r02_pipeline.prepare_r02_study(
        db_path=db_path,
        price_basis="adj_close_ratio",
        share_semantics="integer_research_units",
        fixture_mode=True,
        warmup_start="2010-01-04",
        start_date="2016-01-01",
        end_date="2020-12-31",
    )
    assert any(
        blocker.code == "fixture_calendar_too_large" for blocker in plan.blockers
    )


def test_mid_calendar_gap_fails_closed(tmp_path: Path) -> None:
    db_path = _fixture_db(tmp_path)
    connection = sqlite3.connect(db_path)
    try:
        connection.execute(
            "DELETE FROM global_price WHERE ticker='SPY' AND Date='2018-06-04'"
        )
        connection.commit()
    finally:
        connection.close()
    plan = _approved_plan(db_path)
    codes = {(blocker.code, blocker.subject) for blocker in plan.blockers}
    assert plan.status == "blocked"
    assert ("calendar_gap", "SPY") in codes


def test_shared_mid_calendar_gap_fails_closed(tmp_path: Path) -> None:
    db_path = _fixture_db(tmp_path)
    connection = sqlite3.connect(db_path)
    try:
        connection.execute("DELETE FROM global_price WHERE Date='2018-06-04'")
        connection.commit()
    finally:
        connection.close()
    plan = _approved_plan(db_path)
    codes = {(blocker.code, blocker.subject) for blocker in plan.blockers}
    assert plan.status == "blocked"
    assert ("calendar_gap", "shared") in codes


def test_fixture_plan_is_ready_and_reads_its_declared_window(tmp_path: Path) -> None:
    plan = _approved_plan(_fixture_db(tmp_path))
    assert plan.status == "ready", plan.blockers
    assert plan.coverage.common_first == "2017-01-02"
    assert plan.coverage.union_last == "2019-12-31"
    assert plan.price_basis == "adj_close_ratio"
    snapshot = r02_pipeline.read_r02_market(plan)
    assert len(snapshot.series) == 5
    assert snapshot.price_basis.label == "adj_close_ratio_adjusted_ohlc"
    for series in snapshot.series:
        assert series.rows[0].timestamp == "2017-01-02"
        assert series.rows[-1].timestamp == "2019-12-31"


def test_read_only_market_connection_rejects_writes(tmp_path: Path) -> None:
    db_path = _fixture_db(tmp_path)
    connection = market.connect_readonly(db_path)
    try:
        with pytest.raises(sqlite3.OperationalError):
            connection.execute(
                "INSERT INTO global_ticker(Symbol,country,date) "
                "VALUES ('X','US','2026-11-30')"
            )
    finally:
        connection.close()


def test_ready_plan_still_requires_execution_approval(tmp_path: Path) -> None:
    plan = _approved_plan(_fixture_db(tmp_path))
    run_root = tmp_path / "runs"
    run_root.mkdir()
    with pytest.raises(r02_pipeline.R02RunBlocked) as error:
        r02_pipeline.execute_r02_run(plan, run_root=run_root)
    assert [blocker.code for blocker in error.value.blockers] == [
        "execution_not_approved"
    ]
    assert list(run_root.iterdir()) == []


def test_blocked_plan_never_creates_a_run_directory(tmp_path: Path) -> None:
    run_root = tmp_path / "runs"
    run_root.mkdir()
    plan = _production_plan(
        _realish_fixture(tmp_path),
        price_basis=None,
    )
    assert plan.status == "blocked"
    with pytest.raises(r02_pipeline.R02RunBlocked):
        r02_pipeline.execute_r02_run(plan, run_root=run_root)
    assert list(run_root.iterdir()) == []


def test_export_and_artifacts_from_fixture_run(tmp_path: Path) -> None:
    plan = _approved_plan(_fixture_db(tmp_path))
    plan = dataclasses.replace(
        plan, cases=plan.cases[:3]
    )
    db_path = _write_fixture_run(tmp_path, plan, cases=3)
    result = r02_pipeline.write_r02_artifacts(
        db_path,
        tmp_path / "research",
        run_id="20990101-0001",
        plan=plan,
        expected_cases=3,
    )
    research = tmp_path / "research"
    assert sorted(path.name for path in research.iterdir()) == sorted(
        r02_pipeline.PUBLISHED_ARTIFACTS
    )
    assert result["verification"]["status"] == "pass", result["verification"][
        "failures"
    ]
    assert result["manifest"]["published"] is False
    assert result["manifest"]["official"] is False
    assert result["manifest"]["cases"]["count"] == 3

    summary = pd.read_csv(research / "summary.csv")
    assert list(summary["case_kind"]) == ["BH", "TREND25", "PYRAMID"]
    assert list(summary["strategy_label"]) == [
        "Buy & Hold",
        "Trend 2.5",
        "3LB Pyramiding",
    ]

    comparison = pd.read_csv(research / "comparison.csv")
    assert len(comparison) == 3
    assert set(comparison["comparison"]) == {
        "PYRAMID_vs_BH",
        "TREND25_vs_BH",
        "PYRAMID_vs_TREND25",
    }
    assert (comparison["is_ex_post"] == 0).all()

    annual = pd.read_csv(research / "annual.csv")
    first = annual.loc[annual["year"] == 2018].iloc[0]
    assert str(first["start_date"]) == "2018-01-02"
    assert int(first["is_partial"]) == 0

    connection = sqlite3.connect(db_path)
    try:
        case_pk = connection.execute(
            "SELECT case_pk FROM cases WHERE case_id='SPY__BH'"
        ).fetchone()[0]
        prestart_pi = connection.execute(
            "SELECT performance_index FROM case_state "
            "WHERE case_pk=? AND is_prestart=1",
            (case_pk,),
        ).fetchone()[0]
        last_2018_pi = connection.execute(
            "SELECT performance_index FROM case_state "
            "WHERE case_pk=? AND timestamp LIKE '2018-%' "
            "ORDER BY timestamp DESC LIMIT 1",
            (case_pk,),
        ).fetchone()[0]
        assert prestart_pi == pytest.approx(100.0)
        expected = last_2018_pi / prestart_pi - 1.0
        assert float(first["return"]) == pytest.approx(expected, rel=1e-12, abs=1e-12)
    finally:
        connection.close()

    assert not (research / "relative_paths.csv").exists()
    regime = pd.read_csv(research / "regime.csv")
    periods = pd.read_csv(research / "underperformance_periods.csv")
    assert not regime.empty
    assert {"case_id", "regime_id", "rule_id"} <= set(regime.columns)
    assert {"case_id", "method", "period_id"} <= set(periods.columns)

    manifest = json.loads((research / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["run_key"] == "gold_trend_research/r02/20990101-0001"
    assert manifest["analysis_rules"]["relative_paths"] == "not_created"
    assert manifest["baseline_reuse"]["framework_run_key"] == (
        "gold_trend_research/r01/20261201-0002"
    )
    period_rules = manifest["analysis_rules"]["period_artifacts"]
    assert set(period_rules) == {"regime.csv", "underperformance_periods.csv"}
    assert "partial_rows" in period_rules["regime.csv"]["coverage"]
    assert "skipped_windows" in period_rules["regime.csv"]["coverage"]
    assert "partial" in period_rules["regime.csv"]
    assert "skipped" in period_rules["regime.csv"]
    assert "cases_without_periods" in period_rules[
        "underperformance_periods.csv"
    ]["coverage"]
    assert "skipped" in period_rules["underperformance_periods.csv"]
    artifacts = {item["path"]: item for item in manifest["artifacts"]}
    assert "coverage" in artifacts["regime.csv"]
    assert "coverage" in artifacts["underperformance_periods.csv"]
    assert artifacts["regime.csv"]["status"] == "completed"
    verification = json.loads(
        (research / "verification.json").read_text(encoding="utf-8")
    )
    assert "coverage" in verification["period_outputs"]["regime.csv"]
    assert "coverage" in verification["period_outputs"][
        "underperformance_periods.csv"
    ]
    assert verification["scope_marker"]["marker_id"] == "r02_approved_scope"
    assert verification["scope_marker"]["fixture_mode"] is True
    assert verification["archive_preservation"]["status"] == "not_checked"
    assert manifest["archive_preservation"]["status"] == "not_checked"
    checks = {check["check_id"]: check for check in verification["checks"]}
    assert checks["verification:approved_scope_marker"]["status"] == "pass"
    assert checks["preparation:warmup_indicator"]["status"] == "pass"
    assert checks["preparation:calendar_source"]["status"] == "pass"
    assert checks["run:approved_window"]["status"] == "pass"
    assert checks["run:price_basis"]["status"] == "pass"
    assert checks["run:share_semantics"]["status"] == "pass"


def test_r02_documents_use_shared_builders_and_hash_final_verification(
    tmp_path: Path, monkeypatch
) -> None:
    plan = _approved_plan(_fixture_db(tmp_path))
    plan = dataclasses.replace(plan, cases=plan.cases[:3])
    db_path = _write_fixture_run(tmp_path, plan, cases=3)
    calls = []
    for name in ("build_manifest", "build_verification"):
        original = getattr(r02_pipeline.manifest_module, name)

        def record(*args, _name=name, _original=original, **kwargs):
            calls.append(_name)
            return _original(*args, **kwargs)

        monkeypatch.setattr(r02_pipeline.manifest_module, name, record)
    result = r02_pipeline.write_r02_artifacts(
        db_path, tmp_path / "research", run_id="20990101-0001",
        plan=plan, expected_cases=3,
    )
    assert calls == ["build_verification", "build_manifest"]
    stored = json.loads((tmp_path / "research" / "manifest.json").read_text())
    assert json.loads(json.dumps(result["manifest"])) == stored
    entry = next(item for item in stored["artifacts"] if item["path"] == "verification.json")
    assert entry["sha256"] == r02_pipeline.native_pipeline._sha256_file(
        tmp_path / "research" / "verification.json"
    )


def test_r02_shared_accounting_failure_blocks_document(tmp_path: Path) -> None:
    plan = _approved_plan(_fixture_db(tmp_path))
    plan = dataclasses.replace(plan, cases=plan.cases[:3])
    db_path = _write_fixture_run(tmp_path, plan, cases=3)
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "UPDATE case_state SET nav=nav+100 WHERE case_pk="
            "(SELECT MIN(case_pk) FROM cases) AND is_prestart=0"
        )
    result = r02_pipeline.write_r02_artifacts(
        db_path, tmp_path / "research", run_id="20990101-0001",
        plan=plan, expected_cases=3,
    )
    assert result["database"]["status"] == "fail"
    assert any(
        check["check_id"].startswith("accounting:") and check["status"] == "fail"
        for check in result["verification"]["checks"]
    )
    assert result["verification"]["status"] == "fail"
    assert result["manifest"]["status"] == "blocked"


def test_decision_adapter_preserves_signal_timestamp() -> None:
    class _Strategy:
        symbol = "SPY"
        decisions = [
            {
                "timestamp": "2020-01-02",
                "execution_date": "2020-01-03",
                "signal_date": "2020-01-02",
                "block": "up",
            },
            {
                "timestamp": "2020-02-03",
                "execution_date": "2020-02-04",
                "block": "down",
            },
        ]

    adapted = r02_pipeline._DecisionAdapter(_Strategy())
    assert adapted.symbol == "SPY"
    first, second = adapted.decisions
    assert first["timestamp"] == "2020-01-02"
    assert first["signal_date"] == "2020-01-02"
    assert first["execution_date"] == "2020-01-03"
    assert second["timestamp"] == "2020-02-03"
    assert second["execution_date"] == "2020-02-04"
    # The strategy's own records are untouched.
    assert _Strategy.decisions[0]["timestamp"] == "2020-01-02"

    class _SignalOnly:
        symbol = "GLD"
        decisions = [{"signal_date": "2021-03-01", "execution_date": None}]

    fallback = r02_pipeline._DecisionAdapter(_SignalOnly()).decisions
    assert fallback[0]["timestamp"] == "2021-03-01"


def test_date_token_treats_nat_and_pending_as_absent() -> None:
    assert r02_pipeline._date_token("2020-01-02") == "2020-01-02"
    assert r02_pipeline._date_token(pd.Timestamp("2020-01-02 15:00")) == "2020-01-02"
    assert r02_pipeline._date_token(pd.NaT) is None
    assert r02_pipeline._date_token(float("nan")) is None
    assert r02_pipeline._date_token(None) is None
    assert r02_pipeline._date_token("NaT") is None


def _baseline_archive(path: Path) -> Path:
    (path / "research").mkdir(parents=True)
    (path / "research" / "manifest.json").write_text("{}", encoding="utf-8")
    (path / "research.sqlite").write_bytes(b"baseline-database")
    return path


def test_execute_ready_plan_stages_only(tmp_path: Path) -> None:
    plan = _approved_plan(_fixture_db(tmp_path))
    cases = [plan.cases[0], plan.cases[1], plan.cases[2], plan.cases[15]]
    baseline = _baseline_archive(tmp_path / "baseline-archive")
    plan = dataclasses.replace(
        plan,
        cases=cases,
        baseline_run_dir=str(baseline),
    )
    run_root = tmp_path / "runs"
    result = r02_pipeline.execute_r02_run(
        plan,
        run_root=run_root,
        requested_run_id="20990101-0001",
        engine=r02_pipeline.load_r02_engine(),
        finalize=False,
        execution_approved=True,
    )
    assert result.status == "staged"
    assert result.archived is False
    assert result.final_dir is None
    assert result.case_ids == ("SPY__BH", "SPY__TREND25", "SPY__PYRAMID", "SPY__SMA50")
    database = Path(result.database)
    assert database.is_file()
    assert not (run_root / "20990101-0001").exists()
    staging = Path(result.staging_dir)
    assert staging.is_dir()
    marker = json.loads((staging / "staging.json").read_text(encoding="utf-8"))
    assert marker["status"] == "staged"
    assert marker["published"] is False
    assert marker["official"] is False
    assert marker["scope"]["marker_id"] == "r02_approved_scope"
    assert marker["scope"]["requested_end"] == "2019-12-31"
    assert marker["archive_preservation"]["status"] == "preserved"
    assert marker["archive_preservation"]["files_before"] == 2
    research = Path(result.research_dir)
    assert sorted(path.name for path in research.iterdir()) == sorted(
        r02_pipeline.PUBLISHED_ARTIFACTS
    )
    assert result.verification["status"] == "pass", result.verification["failures"]
    checks = {check["check_id"]: check for check in result.verification["checks"]}
    assert checks["archive:baseline_preserved"]["status"] == "pass"
    assert checks["verification:approved_scope_marker"]["status"] == "pass"
    assert checks["preparation:warmup_indicator"]["status"] == "pass"
    assert checks["run:indicator_replay"]["status"] == "pass"
    manifest = json.loads(
        (research / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["archive_preservation"]["status"] == "preserved"
    assert manifest["scope_marker"]["marker_id"] == "r02_approved_scope"
    # The immutable baseline archive is byte-identical after the run.
    assert (baseline / "research.sqlite").read_bytes() == b"baseline-database"
    assert not (research / "relative_paths.csv").exists()

    connection = sqlite3.connect(database)
    try:
        series_rows = connection.execute(
            "SELECT s.fingerprint, s.indicator_name, s.algorithm_version "
            "FROM indicator_series s"
        ).fetchall()
        assert len(series_rows) == 2
        assert {row[1] for row in series_rows} == {"line_break_3", "sma50_deviation"}
        assert all(row[0] for row in series_rows)
        assert {row[2].split("|")[0] for row in series_rows} == {
            "line_break_3.v1", "sma50_deviation.v1"
        }
        link_rows = connection.execute(
            "SELECT c.case_id FROM case_indicator_series l "
            "JOIN cases c USING(case_pk)"
        ).fetchall()
        assert {row[0] for row in link_rows} == {"SPY__PYRAMID", "SPY__SMA50"}
        assert "indicator_methods" not in {
            row[0]
            for row in connection.execute(
                "SELECT key FROM run_metadata"
            )
        }
        assert "indicator" not in json.loads(
            connection.execute(
                "SELECT parameters_json FROM cases WHERE case_id='SPY__PYRAMID'"
            ).fetchone()[0]
        )
        digests = json.loads(
            connection.execute(
                "SELECT value_json FROM run_metadata "
                "WHERE key='indicator_frame_digests'"
            ).fetchone()[0]
        )
        assert set(digests) == {row[0] for row in series_rows}
        assert digests[series_rows[0][0]]["rows"] > 0
        assert digests[series_rows[0][0]]["frame_sha256"]
        pyramid_pk = connection.execute(
            "SELECT case_pk FROM cases WHERE case_id='SPY__PYRAMID'"
        ).fetchone()[0]
        linked = connection.execute(
            "SELECT COUNT(*) FROM fills WHERE case_pk=? AND decision_id IS NOT NULL",
            (pyramid_pk,),
        ).fetchone()[0]
        assert linked > 0
        backwards = connection.execute(
            "SELECT COUNT(*) FROM fills f JOIN decisions d "
            "ON d.case_pk=f.case_pk AND d.decision_id=f.decision_id "
            "WHERE f.case_pk=? AND f.timestamp < d.timestamp",
            (pyramid_pk,),
        ).fetchone()[0]
        assert backwards == 0
        next_session = connection.execute(
            "SELECT COUNT(*) FROM fills f JOIN decisions d "
            "ON d.case_pk=f.case_pk AND d.decision_id=f.decision_id "
            "WHERE f.case_pk=? AND f.timestamp > d.timestamp",
            (pyramid_pk,),
        ).fetchone()[0]
        assert next_session > 0
        sma50_pk = connection.execute(
            "SELECT case_pk FROM cases WHERE case_id='SPY__SMA50'"
        ).fetchone()[0]
        sma50_decisions = connection.execute(
            "SELECT decision_id, timestamp, details_json FROM decisions "
            "WHERE case_pk=? ORDER BY decision_id", (sma50_pk,)
        ).fetchall()
        assert sma50_decisions
        for decision_id, timestamp, details_json in sma50_decisions:
            detail = json.loads(details_json)
            assert "deviation" not in detail
            assert "previous_deviation" not in detail
            assert "delta" not in detail
            assert detail["order_unit"] == pytest.approx(100_000.0)
        sma50_fills = connection.execute(
            "SELECT f.timestamp, d.timestamp FROM fills f JOIN decisions d "
            "ON d.case_pk=f.case_pk AND d.decision_id=f.decision_id "
            "WHERE f.case_pk=? AND f.decision_id IS NOT NULL", (sma50_pk,)
        ).fetchall()
        assert len(sma50_fills) == 0
        assert checks["run:sma50_decision_rules"]["status"] == "pass"
    finally:
        connection.close()


def test_stage_resume_after_lost_export_never_recomputes_cases(
    tmp_path: Path, monkeypatch
) -> None:
    plan = _approved_plan(_fixture_db(tmp_path))
    baseline = _baseline_archive(tmp_path / "baseline")
    plan = dataclasses.replace(
        plan, cases=plan.cases[:3], baseline_run_dir=str(baseline)
    )
    run_root = tmp_path / "runs"
    first = r02_pipeline.execute_r02_run(
        plan,
        run_root=run_root,
        requested_run_id="20990103-0001",
        engine=r02_pipeline.load_r02_engine(),
        finalize=False,
        execution_approved=True,
    )
    assert first.status == "staged"
    research = Path(first.research_dir)
    assert (research / "summary.csv").is_file()

    # Simulate a lost/failed export stage: execution must be resumed from the
    # validated staging database, never re-run.
    import shutil

    shutil.rmtree(research)
    engine = r02_pipeline.load_r02_engine()

    def boom(*args, **kwargs):
        raise AssertionError("strategy execution was repeated on resume")

    monkeypatch.setattr(engine, "run_case", boom)
    resumed = r02_pipeline.execute_r02_run(
        plan,
        run_root=run_root,
        requested_run_id="20990103-0001",
        engine=engine,
        finalize=False,
        execution_approved=True,
    )
    assert resumed.status == "staged"
    assert (Path(resumed.research_dir) / "summary.csv").is_file()
    marker = json.loads(
        (Path(resumed.staging_dir or "") / "staging.json").read_text(
            encoding="utf-8"
        )
    )
    assert marker["stages"]["execute"]["status"] == "completed"
    assert marker["stages"]["export"]["status"] == "completed"


@pytest.mark.parametrize(
    "changed_source",
    ["core.py", "strategies/gold_trend_research/concept_engine.py"],
)
def test_resume_rejects_changed_execution_source_with_reproducible_evidence(
    tmp_path: Path, monkeypatch, changed_source: str
) -> None:
    import hashlib
    import shutil

    source_root = tmp_path / "sources"
    for name in r02_pipeline._SOURCE_FILES:
        target = source_root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(r02_pipeline._SOURCE_ROOT / name, target)
    monkeypatch.setattr(r02_pipeline, "_SOURCE_ROOT", source_root)

    plan = _approved_plan(_fixture_db(tmp_path))
    baseline = _baseline_archive(tmp_path / "baseline")
    plan = dataclasses.replace(plan, cases=plan.cases[:3], baseline_run_dir=str(baseline))
    run_root = tmp_path / "runs"
    kwargs = dict(
        run_root=run_root,
        requested_run_id="20990103-0002",
        finalize=False,
        execution_approved=True,
    )
    result = r02_pipeline.execute_r02_run(plan, **kwargs)
    with sqlite3.connect(result.database) as connection:
        metadata = {
            key: json.loads(value)
            for key, value in connection.execute(
                "SELECT key, value_json FROM run_metadata "
                "WHERE key IN ('code_files_sha256', 'input_fingerprint')"
            )
        }
    hashes = metadata["code_files_sha256"]
    assert set(hashes) == set(r02_pipeline._SOURCE_FILES)
    assert all(
        digest == hashlib.sha256((source_root / name).read_bytes()).hexdigest()
        for name, digest in hashes.items()
    )
    snapshot = r02_pipeline.read_r02_market(plan)
    assert metadata["input_fingerprint"] == r02_pipeline._input_fingerprint(
        plan, snapshot, hashes
    )
    source = source_root / changed_source
    source.write_bytes(source.read_bytes() + b"\n# changed execution source\n")
    changed_hashes = r02_pipeline._source_hashes()
    assert changed_hashes[changed_source] != hashes[changed_source]
    assert r02_pipeline._input_fingerprint(plan, snapshot, changed_hashes) != (
        metadata["input_fingerprint"]
    )
    from backtest_lab.full_archive.runner import RunConflictError

    with pytest.raises(RunConflictError):
        r02_pipeline.execute_r02_run(plan, **kwargs)
    assert (baseline / "research.sqlite").read_bytes() == b"baseline-database"


def test_source_hashes_fail_closed_for_missing_and_colliding_paths(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(r02_pipeline, "_SOURCE_ROOT", tmp_path)
    monkeypatch.setattr(r02_pipeline, "_SOURCE_FILES", ("missing.py",))
    with pytest.raises(r02_pipeline.R02PipelineError, match="missing.py"):
        r02_pipeline._source_hashes()

    (tmp_path / "source.py").write_text("source", encoding="utf-8")
    monkeypatch.setattr(
        r02_pipeline, "_SOURCE_FILES", ("source.py", "./source.py")
    )
    with pytest.raises(r02_pipeline.R02PipelineError, match="duplicate"):
        r02_pipeline._source_hashes()


def test_baseline_reuse_reports_no_historical_values() -> None:
    report = r02_pipeline.baseline_reuse_report()
    assert report["framework_run_key"] == "gold_trend_research/r01/20261201-0002"
    assert any("72-case" in item for item in report["not_reused"])
    assert any("schema version 3" in item for item in report["reused"])


def test_production_end_shrinking_is_blocked(tmp_path: Path) -> None:
    db_path = _make_stock_db(
        tmp_path / "short-end.db",
        all_end="2026-11-05",
        start="2012-01-03",
    )
    plan = _production_plan(db_path)
    codes = {blocker.code for blocker in plan.blockers}
    assert plan.status == "blocked"
    assert "requested_end_not_covered" in codes
    assert plan.coverage.union_last == "2026-11-05"


def test_production_asset_calendar_gap_is_blocked(tmp_path: Path) -> None:
    db_path = _realish_fixture(tmp_path)
    connection = sqlite3.connect(db_path)
    try:
        connection.execute(
            "DELETE FROM global_price WHERE ticker='EWJ' AND Date='2020-06-01'"
        )
        connection.commit()
    finally:
        connection.close()
    plan = _production_plan(db_path)
    codes = {(blocker.code, blocker.subject) for blocker in plan.blockers}
    assert plan.status == "blocked"
    assert ("calendar_gap", "EWJ") in codes


def test_production_warmup_requires_initialized_3lb(tmp_path: Path) -> None:
    db_path = _make_stock_db(
        tmp_path / "one-warmup-session.db",
        all_end="2014-12-31",
        start="2012-12-31",
    )
    plan = _production_plan(
        db_path, start_date="2013-01-01", end_date="2014-12-31"
    )
    codes = {(blocker.code, blocker.subject) for blocker in plan.blockers}
    assert plan.status == "blocked"
    assert ("warmup_indicator_uninitialized", "SPY") in codes


def test_approved_independent_calendar_artifact_is_validated(tmp_path: Path) -> None:
    db_path = _realish_fixture(tmp_path)
    sessions = _calendar_sessions(db_path)
    assert len(sessions) > 3700

    artifact = _write_calendar_artifact(tmp_path / "xnys.json", sessions)
    plan = r02_pipeline.prepare_r02_study(db_path=db_path, calendar_path=artifact)
    assert plan.status == "ready", plan.blockers
    assert plan.calendar_source == r02_pipeline.CALENDAR_SOURCE_APPROVED
    assert plan.calendar_provider == "exchange_calendars"
    assert plan.calendar_provider_version == "4.13.4"
    assert plan.calendar_coverage == (sessions[0], sessions[-1])
    assert plan.calendar_sha256 == r02_pipeline.native_pipeline._sha256_file(
        artifact
    )

    truncated = _write_calendar_artifact(
        tmp_path / "truncated.json", sessions[:-1]
    )
    blocked = r02_pipeline.prepare_r02_study(
        db_path=db_path, calendar_path=truncated
    )
    assert blocked.status == "blocked"
    assert {
        "requested_end_not_covered",
        "calendar_coverage_short",
    } <= {blocker.code for blocker in blocked.blockers}

    fabricated = sorted([*sessions, "2019-06-01"])
    extra = _write_calendar_artifact(tmp_path / "fabricated.json", fabricated)
    blocked = r02_pipeline.prepare_r02_study(db_path=db_path, calendar_path=extra)
    assert "calendar_gap" in {blocker.code for blocker in blocked.blockers}

    unapproved = _write_calendar_artifact(
        tmp_path / "candidate.json", sessions, approved=False
    )
    blocked = r02_pipeline.prepare_r02_study(
        db_path=db_path, calendar_path=unapproved
    )
    assert "calendar_not_approved" in {
        blocker.code for blocker in blocked.blockers
    }


def test_production_market_read_uses_per_asset_warmup(tmp_path: Path) -> None:
    plan = _production_plan(_realish_fixture(tmp_path))
    snapshot = r02_pipeline.read_r02_market(plan)
    assert len(snapshot.series) == 5
    first = {
        series.symbol: series.rows[0].timestamp for series in snapshot.series
    }
    assert first["SPY"] == "2012-01-03"
    assert first["INDA"] == "2012-02-03"
    assert all(
        series.rows[-1].timestamp == "2026-11-06"
        for series in snapshot.series
    )
    assert snapshot.start_date == "2012-01-03"
    assert snapshot.end_date == "2026-11-06"
    again = r02_pipeline.read_r02_market(plan)
    assert again.input_hash == snapshot.input_hash


def test_query_timeout_aborts_runaway_sql(tmp_path: Path) -> None:
    db_path = _fixture_db(tmp_path)
    connection = r02_pipeline._connect_readonly(db_path, timeout_seconds=0.05)
    try:
        # The timeout is per statement: idle Python time must not consume it.
        time.sleep(0.2)
        assert (
            connection.execute("SELECT COUNT(*) FROM global_ticker").fetchone()[0]
            == 5
        )
        with pytest.raises(sqlite3.OperationalError):
            connection.execute(
                "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c) "
                "SELECT COUNT(*) FROM c"
            ).fetchone()
        # A statement after the aborted one still runs with a fresh budget.
        assert (
            connection.execute("SELECT COUNT(*) FROM global_ticker").fetchone()[0]
            == 5
        )
    finally:
        connection.close()


def test_parameter_binding_treats_hostile_ticker_as_data(tmp_path: Path) -> None:
    db_path = _fixture_db(tmp_path)
    connection = r02_pipeline._connect_readonly(db_path)
    try:
        hostile = "SPY' OR '1'='1"
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM global_ticker WHERE Symbol=?", (hostile,)
            ).fetchone()[0]
            == 0
        )
        assert r02_pipeline._ticker_mapping(connection, hostile) == ((), ())
        assert (
            r02_pipeline._date_set(
                connection,
                hostile,
                start_date="2012-01-01",
                end_date="2019-12-31",
            )
            == set()
        )
    finally:
        connection.close()


def test_archive_preservation_digest_detects_changes(tmp_path: Path) -> None:
    archive = tmp_path / "archive"
    (archive / "research").mkdir(parents=True)
    (archive / "research" / "manifest.json").write_text("{}", encoding="utf-8")
    (archive / "research.sqlite").write_bytes(b"db")
    before = r02_pipeline.archive_tree_digest(archive)
    assert before["present"] is True
    assert before["files"] == 2
    preserved = r02_pipeline.check_archive_preserved(
        before, r02_pipeline.archive_tree_digest(archive)
    )
    assert preserved["status"] == "preserved"
    assert preserved["change_count"] == 0

    (archive / "research" / "manifest.json").write_text(
        '{"x": 1}', encoding="utf-8"
    )
    (archive / "extra.txt").write_text("x", encoding="utf-8")
    changed = r02_pipeline.check_archive_preserved(
        before, r02_pipeline.archive_tree_digest(archive)
    )
    assert changed["status"] == "changed"
    problems = {
        item["path"]: item["problem"] for item in changed["changes"]
    }
    assert problems["research/manifest.json"] == "modified"
    assert problems["extra.txt"] == "added"

    (archive / "research.sqlite").unlink()
    missing = r02_pipeline.check_archive_preserved(
        before, r02_pipeline.archive_tree_digest(archive)
    )
    problems = {item["path"]: item["problem"] for item in missing["changes"]}
    assert problems["research.sqlite"] == "missing"


def test_market_snapshot_read_is_one_transaction_with_statement_timeout(
    monkeypatch, tmp_path: Path
) -> None:
    plan = _production_plan(_realish_fixture(tmp_path))
    captured: list[dict] = []
    original = r02_pipeline.market.read_market

    def wrapper(*args, **kwargs):
        captured.append(dict(kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(r02_pipeline.market, "read_market", wrapper)
    snapshot = r02_pipeline.read_r02_market(plan)
    assert len(captured) == 1
    call = captured[0]
    assert call["timeout_seconds"] == r02_pipeline.BASE_QUERY_TIMEOUT_SECONDS
    assert len(call["start_dates"]) == 5
    assert call["start_dates"]["SPY"] == "2012-01-03"
    assert call["start_dates"]["INDA"] == "2012-02-03"
    assert snapshot.start_date == "2012-01-03"


def test_shared_market_reader_statement_timeout_hook(tmp_path: Path) -> None:
    db_path = _fixture_db(tmp_path)
    connection = market.connect_readonly(db_path, timeout_seconds=0.05)
    try:
        time.sleep(0.2)
        assert (
            connection.execute("SELECT COUNT(*) FROM global_price").fetchone()[0]
            > 0
        )
        with pytest.raises(sqlite3.OperationalError):
            connection.execute(
                "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c) "
                "SELECT COUNT(*) FROM c"
            ).fetchone()
    finally:
        connection.close()


def _registered_catalog(path: Path) -> Path:
    from backtest_lab.full_archive import catalog as catalog_module

    catalog_module.initialize_catalog(path)
    return path


def _catalog_run_count(path: Path) -> int:
    connection = sqlite3.connect(path)
    try:
        return int(connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0])
    finally:
        connection.close()


def test_finalize_archives_then_registers_with_standard_catalog(
    tmp_path: Path,
) -> None:
    plan = _approved_plan(_fixture_db(tmp_path))
    baseline = _baseline_archive(tmp_path / "baseline")
    plan = dataclasses.replace(
        plan, cases=plan.cases[:3], baseline_run_dir=str(baseline)
    )
    run_root = tmp_path / "runs"
    catalog_path = _registered_catalog(tmp_path / "catalog.sqlite")
    result = r02_pipeline.execute_r02_run(
        plan,
        run_root=run_root,
        requested_run_id="20990102-0002",
        engine=r02_pipeline.load_r02_engine(),
        finalize=True,
        execution_approved=True,
        catalog_path=catalog_path,
    )
    assert result.status == "completed"
    assert result.archived is True
    final = Path(result.final_dir or "")
    assert final.is_dir()
    # The archived manifest keeps the stable pre-registration content so its
    # hash matches the Catalog artifact exactly; the Catalog is the authority.
    manifest = json.loads(
        (final / "research" / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["status"] == "completed"
    assert manifest["archived"] is True
    assert manifest["integration"]["catalog_registration"] == "required"
    assert (final / "catalog-manifest.json").read_bytes() == (
        final / "research" / "manifest.json"
    ).read_bytes()
    evidence = json.loads(
        (final / "catalog-registration.json").read_text(encoding="utf-8")
    )
    assert evidence["status"] == "registered"
    assert evidence["verification"]["status"] == "pass"
    marker = json.loads(
        (final / "staging.json").read_text(encoding="utf-8")
    )
    assert marker["archived"] is True
    assert marker["integration"]["catalog_registration"] == "registered"
    registration = marker["catalog"]
    assert registration["schema_version"] == 2
    assert registration["run_pk"] > 0
    assert registration["cases"] == 3

    connection = sqlite3.connect(catalog_path)
    try:
        run = connection.execute(
            "SELECT run_pk,status,profile,schema_version,archive_path "
            "FROM runs WHERE run_key=?",
            ("gold_trend_research/r02/20990102-0002",),
        ).fetchone()
        assert run is not None
        assert run[1] == "completed"
        assert run[2] == "FULL"
        assert int(run[3]) == 3
        assert Path(str(run[4])) == final
        assert connection.execute(
            "SELECT COUNT(*) FROM cases WHERE run_pk=?", (int(run[0]),)
        ).fetchone()[0] == 3
        assert connection.execute(
            "SELECT COUNT(*) FROM artifacts WHERE run_pk=?", (int(run[0]),)
        ).fetchone()[0] >= 8
        artifact_hash = connection.execute(
            "SELECT sha256 FROM artifacts WHERE run_pk=? "
            "AND artifact_path='research/manifest.json'",
            (int(run[0]),),
        ).fetchone()[0]
        assert artifact_hash == r02_pipeline.native_pipeline._sha256_file(
            final / "research" / "manifest.json"
        )
        manifest_hash = connection.execute(
            "SELECT manifest_hash FROM runs WHERE run_pk=?", (int(run[0]),)
        ).fetchone()[0]
        assert manifest_hash == artifact_hash
    finally:
        connection.close()


def test_catalog_failure_after_archive_is_explicit_and_recoverable(
    tmp_path: Path, monkeypatch
) -> None:
    plan = _approved_plan(_fixture_db(tmp_path))
    baseline = _baseline_archive(tmp_path / "baseline")
    plan = dataclasses.replace(
        plan, cases=plan.cases[:3], baseline_run_dir=str(baseline)
    )
    run_root = tmp_path / "runs"
    catalog_path = tmp_path / "catalog.sqlite"
    catalog_path.mkdir()
    with pytest.raises(r02_pipeline.R02PipelineError):
        r02_pipeline.execute_r02_run(
            plan,
            run_root=run_root,
            requested_run_id="20990102-0003",
            engine=r02_pipeline.load_r02_engine(),
            finalize=True,
            execution_approved=True,
            catalog_path=catalog_path,
        )
    final = run_root / "20990102-0003"
    assert final.is_dir()
    assert catalog_path.is_dir()
    manifest_bytes = (final / "research" / "manifest.json").read_bytes()
    manifest = json.loads(manifest_bytes)
    assert manifest["status"] == "completed"
    assert manifest["archived"] is True
    assert manifest["integration"]["catalog_registration"] == "required"
    evidence = json.loads(
        (final / "catalog-registration.json").read_text(encoding="utf-8")
    )
    assert evidence["status"] == "failed"
    assert "recover_registration" in evidence["recovery"]["function"]
    marker = json.loads(
        (final / "staging.json").read_text(encoding="utf-8")
    )
    assert marker["status"] == "failed"
    assert marker["archived"] is True
    assert marker["integration"]["catalog_registration"] == "failed"

    def no_recomputation(*args, **kwargs):
        raise AssertionError("registration recovery must not execute cases")

    monkeypatch.setattr(r02_pipeline, "_execute_r02_cases", no_recomputation)

    catalog_path.rmdir()
    _registered_catalog(catalog_path)
    registration = r02_pipeline.recover_catalog_registration(
        final, catalog_path
    )
    assert registration["status"] == "registered"
    assert registration["verification"]["status"] == "pass"
    assert _catalog_run_count(catalog_path) == 1
    restored = json.loads(
        (final / "research" / "manifest.json").read_text(encoding="utf-8")
    )
    assert restored["status"] == "completed"
    assert restored["archived"] is True
    assert restored["integration"]["catalog_registration"] == "required"
    assert (final / "research" / "manifest.json").read_bytes() == manifest_bytes
    assert (final / "catalog-manifest.json").read_bytes() == (
        final / "research" / "manifest.json"
    ).read_bytes()
    recovered_evidence = json.loads(
        (final / "catalog-registration.json").read_text(encoding="utf-8")
    )
    assert recovered_evidence["status"] == "registered"

    again = r02_pipeline.recover_catalog_registration(final, catalog_path)
    assert again["run_pk"] == registration["run_pk"]
    assert again["verification"]["status"] == "pass"
    assert _catalog_run_count(catalog_path) == 1


def test_rename_failure_leaves_no_catalog_entry(
    tmp_path: Path, monkeypatch
) -> None:
    plan = _approved_plan(_fixture_db(tmp_path))
    baseline = _baseline_archive(tmp_path / "baseline")
    plan = dataclasses.replace(
        plan, cases=plan.cases[:3], baseline_run_dir=str(baseline)
    )
    run_root = tmp_path / "runs"
    catalog_path = _registered_catalog(tmp_path / "catalog.sqlite")

    def boom(*args, **kwargs):
        raise r02_pipeline.native_pipeline.NativePipelineConflictError(
            "simulated rename failure"
        )

    monkeypatch.setattr(
        r02_pipeline.native_pipeline, "_finalize_archive", boom
    )
    with pytest.raises(
        r02_pipeline.native_pipeline.NativePipelineConflictError
    ):
        r02_pipeline.execute_r02_run(
            plan,
            run_root=run_root,
            requested_run_id="20990102-0004",
            engine=r02_pipeline.load_r02_engine(),
            finalize=True,
            execution_approved=True,
            catalog_path=catalog_path,
        )
    assert not (run_root / "20990102-0004").exists()
    assert _catalog_run_count(catalog_path) == 0
    staging_dirs = [
        path for path in run_root.iterdir() if path.name.startswith(".")
    ]
    assert len(staging_dirs) == 1
    staging = staging_dirs[0]
    manifest = json.loads(
        (staging / "research" / "manifest.json").read_text(encoding="utf-8")
    )
    # The manifest describes the verified finalization candidate; the
    # lifecycle marker records that the rename did not actually complete.
    assert manifest["status"] == "completed"
    assert manifest["archived"] is True
    assert manifest["integration"]["catalog_registration"] == "required"
    marker = json.loads((staging / "staging.json").read_text(encoding="utf-8"))
    assert marker["status"] == "failed"
    assert marker["archived"] is False
    assert marker["integration"]["catalog_registration"] == "failed"
    evidence = json.loads(
        (staging / "catalog-registration.json").read_text(encoding="utf-8")
    )
    assert evidence["status"] == "failed"


def test_indicator_replay_detects_tampered_case_metadata(tmp_path: Path) -> None:
    plan = _approved_plan(_fixture_db(tmp_path))
    plan = dataclasses.replace(plan, cases=plan.cases[:3])
    db_path = _write_fixture_run(tmp_path, plan, cases=3)
    clean = r02_pipeline.verify_r02_database(db_path, expected_cases=3)
    checks = {check["check_id"]: check for check in clean["checks"]}
    assert checks["run:indicator_replay"]["status"] == "pass"

    connection = sqlite3.connect(db_path)
    try:
        connection.execute(
            "UPDATE indicator_series SET fingerprint=?",
            ("0" * 64,),
        )
        connection.commit()
    finally:
        connection.close()
    tampered = r02_pipeline.verify_r02_database(db_path, expected_cases=3)
    checks = {check["check_id"]: check for check in tampered["checks"]}
    assert checks["run:indicator_replay"]["status"] == "fail"
    assert tampered["status"] == "fail"


def test_indicator_replay_detects_signal_digest_mismatch(tmp_path: Path) -> None:
    plan = _approved_plan(_fixture_db(tmp_path))
    plan = dataclasses.replace(plan, cases=plan.cases[:3])
    db_path = _write_fixture_run(tmp_path, plan, cases=3)
    connection = sqlite3.connect(db_path)
    try:
        raw = connection.execute(
            "SELECT value_json FROM run_metadata "
            "WHERE key='indicator_frame_digests'"
        ).fetchone()[0]
        digests = json.loads(raw)
        fingerprint = next(iter(digests))
        digests[fingerprint]["frame_sha256"] = "0" * 64
        connection.execute(
            "UPDATE run_metadata SET value_json=? "
            "WHERE key='indicator_frame_digests'",
            (json.dumps(digests),),
        )
        connection.commit()
    finally:
        connection.close()
    tampered = r02_pipeline.verify_r02_database(db_path, expected_cases=3)
    checks = {check["check_id"]: check for check in tampered["checks"]}
    assert checks["run:indicator_replay"]["status"] == "fail"
    failures = checks["run:indicator_replay"]["actual"]["failures"]
    assert any(
        failure.get("problem") == "actual signals differ from replay"
        for failure in failures
    )
    assert tampered["status"] == "fail"


def test_indicator_replay_detects_sma50_signal_digest_mismatch(tmp_path: Path) -> None:
    plan = _approved_plan(_fixture_db(tmp_path))
    plan = dataclasses.replace(
        plan, cases=[plan.cases[0], plan.cases[1], plan.cases[2], plan.cases[15]]
    )
    baseline = _baseline_archive(tmp_path / "baseline")
    plan = dataclasses.replace(plan, baseline_run_dir=str(baseline))
    result = r02_pipeline.execute_r02_run(
        plan, run_root=tmp_path / "runs", requested_run_id="20990101-0100",
        engine=r02_pipeline.load_r02_engine(), finalize=False,
        execution_approved=True,
    )
    connection = sqlite3.connect(result.database)
    try:
        fingerprint = connection.execute(
            "SELECT s.fingerprint FROM indicator_series s "
            "WHERE s.indicator_name='sma50_deviation'"
        ).fetchone()[0]
        digests = json.loads(connection.execute(
            "SELECT value_json FROM run_metadata WHERE key='indicator_frame_digests'"
        ).fetchone()[0])
        digests[fingerprint]["frame_sha256"] = "0" * 64
        connection.execute(
            "UPDATE run_metadata SET value_json=? WHERE key='indicator_frame_digests'",
            (json.dumps(digests),),
        )
        connection.commit()
    finally:
        connection.close()
    verification = r02_pipeline.verify_r02_database(result.database, expected_cases=4)
    checks = {check["check_id"]: check for check in verification["checks"]}
    assert checks["run:indicator_replay"]["status"] == "fail"


def test_sma50_verifier_rejects_changed_budget_and_quantity(tmp_path: Path) -> None:
    plan = _approved_plan(_fixture_db(tmp_path))
    plan = dataclasses.replace(
        plan, cases=[plan.cases[0], plan.cases[1], plan.cases[2], plan.cases[15]]
    )
    baseline = _baseline_archive(tmp_path / "baseline")
    plan = dataclasses.replace(plan, baseline_run_dir=str(baseline))
    result = r02_pipeline.execute_r02_run(
        plan, run_root=tmp_path / "runs", requested_run_id="20990101-0101",
        engine=r02_pipeline.load_r02_engine(), finalize=False,
        execution_approved=True,
    )
    connection = sqlite3.connect(result.database)
    try:
        decision = next(
            (row[0], row[1])
            for row in connection.execute(
                "SELECT d.decision_id, d.details_json FROM decisions d "
                "JOIN cases c USING(case_pk) WHERE c.kind='SMA50'"
            )
            if json.loads(row[1]).get("requested_budget", 0.0) > 0.0
        )
        details = json.loads(decision[1])
        details["requested_budget"] += 1.0
        details["quantity"] += 1
        connection.execute(
            "UPDATE decisions SET details_json=? WHERE decision_id=?",
            (json.dumps(details), decision[0]),
        )
        connection.commit()
    finally:
        connection.close()
    verification = r02_pipeline.verify_r02_database(result.database, expected_cases=4)
    checks = {check["check_id"]: check for check in verification["checks"]}
    assert checks["run:sma50_decision_rules"]["status"] == "fail"


def test_calendar_artifact_detects_warmup_gap(tmp_path: Path) -> None:
    db_path = _realish_fixture(tmp_path)
    sessions = _calendar_sessions(db_path)
    artifact = _write_calendar_artifact(tmp_path / "xnys.json", sessions)
    connection = sqlite3.connect(db_path)
    try:
        connection.execute(
            "DELETE FROM global_price WHERE ticker='SPY' AND Date='2012-06-04'"
        )
        connection.commit()
    finally:
        connection.close()
    plan = r02_pipeline.prepare_r02_study(
        db_path=db_path, calendar_path=artifact
    )
    codes = {(blocker.code, blocker.subject) for blocker in plan.blockers}
    assert plan.status == "blocked"
    assert ("calendar_gap", "SPY") in codes


def test_calendar_provenance_records_inda_listing_boundary(
    tmp_path: Path,
) -> None:
    db_path = _realish_fixture(tmp_path)
    sessions = _calendar_sessions(db_path)
    plan = _production_plan(db_path)
    assert plan.status == "ready", plan.blockers
    by_symbol = {
        item["symbol"]: item for item in plan.coverage.calendar_provenance
    }
    assert set(by_symbol) == set(r02_pipeline.ASSET_SYMBOLS)
    inda = by_symbol["INDA"]
    assert inda["compared_from"] == "2012-02-03"
    assert inda["pre_listing_sessions"] == len(
        [value for value in sessions if value < "2012-02-03"]
    )
    assert inda["missing"] == 0
    assert inda["unexpected"] == 0
    assert inda["listing"]["first_session"] == "2012-02-03"
    assert "cboe.com" in inda["listing"]["source"]
    assert by_symbol["SPY"]["pre_listing_sessions"] == 0
    assert all(
        item["missing"] == 0 and item["unexpected"] == 0
        for item in plan.coverage.calendar_provenance
    )


def test_preserve_calendar_artifact_is_durable(tmp_path: Path) -> None:
    source = _write_calendar_artifact(
        tmp_path / "xnys.json", ["2012-01-03", "2012-01-04"]
    )
    staging = tmp_path / "staging"
    staging.mkdir()
    info = r02_pipeline.preserve_calendar_artifact(source, staging)
    assert info["status"] == "preserved"
    preserved = staging / info["preserved_path"]
    assert preserved.is_file()
    assert preserved.read_bytes() == source.read_bytes()
    assert info["sha256"] == r02_pipeline.native_pipeline._sha256_file(source)
    assert info["original_locator"] == str(source.resolve())
    assert info["bytes"] == source.stat().st_size
    with pytest.raises(r02_pipeline.R02PipelineError):
        r02_pipeline.preserve_calendar_artifact(source, staging)


def test_export_verifies_preserved_calendar(tmp_path: Path) -> None:
    plan = _approved_plan(_fixture_db(tmp_path))
    plan = dataclasses.replace(plan, cases=plan.cases[:3])
    db_path = _write_fixture_run(tmp_path, plan, cases=3)
    source = _write_calendar_artifact(
        tmp_path / "xnys.json", ["2017-01-03", "2017-01-04"]
    )
    staging = tmp_path / "staging"
    staging.mkdir()
    info = r02_pipeline.preserve_calendar_artifact(source, staging)
    result = r02_pipeline.write_r02_artifacts(
        db_path,
        staging / "research",
        run_id="20990101-0001",
        plan=plan,
        expected_cases=3,
        calendar_preservation=info,
    )
    checks = {check["check_id"]: check for check in result["verification"]["checks"]}
    assert checks["calendar:artifact_preserved"]["status"] == "pass"
    assert result["manifest"]["inputs"]["calendar_artifact"]["status"] == "preserved"
    assert result["manifest"]["status"] == "staged"

    preserved = staging / info["preserved_path"]
    preserved.write_text("{}", encoding="utf-8")
    tampered = r02_pipeline.write_r02_artifacts(
        db_path,
        staging / "research-2",
        run_id="20990101-0001",
        plan=plan,
        expected_cases=3,
        calendar_preservation=info,
    )
    checks = {
        check["check_id"]: check for check in tampered["verification"]["checks"]
    }
    assert checks["calendar:artifact_preserved"]["status"] == "fail"
    assert tampered["verification"]["status"] == "fail"
    assert tampered["manifest"]["status"] == "blocked"


def test_market_read_rejects_unknown_start_dates(tmp_path: Path) -> None:
    db_path = _fixture_db(tmp_path)
    mappings = [
        market.AssetMapping(
            asset_key="US:SPY",
            symbol="SPY",
            ticker="SPY",
            market="US",
            currency="USD",
            exchange="ETF/US",
            calendar="XNYS",
        )
    ]
    with pytest.raises(market.MarketValidationError):
        market.read_market(
            db_path,
            mappings,
            start_date="2017-01-02",
            end_date="2019-12-31",
            start_dates={"NOPE": "2018-01-02"},
        )


def test_catalog_artifact_hash_verification_detects_tampering(
    tmp_path: Path,
) -> None:
    from backtest_lab.full_archive import catalog as catalog_module

    root = tmp_path
    database = root / "research.sqlite"
    database.write_bytes(b"database-bytes")
    artifact = catalog_module.ArtifactRecord(
        run_key="gold_trend_research/r02/20990105-0001",
        artifact_path="research.sqlite",
        kind="run_database",
        bytes=database.stat().st_size,
        sha256=catalog_module._sha256_file(database),
    )
    catalog_module._verify_artifacts_on_disk(root, (artifact,))
    database.write_bytes(b"changed-bytes!")
    with pytest.raises(catalog_module.CatalogValidationError):
        catalog_module._verify_artifacts_on_disk(root, (artifact,))
    database.unlink()
    with pytest.raises(catalog_module.CatalogValidationError):
        catalog_module._verify_artifacts_on_disk(root, (artifact,))


def test_catalog_precommit_verification_rolls_back(
    tmp_path: Path, monkeypatch
) -> None:
    from backtest_lab.full_archive import catalog as catalog_module

    plan = _approved_plan(_fixture_db(tmp_path))
    baseline = _baseline_archive(tmp_path / "baseline")
    plan = dataclasses.replace(
        plan, cases=plan.cases[:3], baseline_run_dir=str(baseline)
    )
    run_root = tmp_path / "runs"
    catalog_path = _registered_catalog(tmp_path / "catalog.sqlite")

    def boom(*args, **kwargs):
        raise catalog_module.CatalogValidationError(
            "injected pre-commit artifact failure"
        )

    monkeypatch.setattr(catalog_module, "_verify_artifacts_on_disk", boom)
    with pytest.raises(r02_pipeline.R02PipelineError):
        r02_pipeline.execute_r02_run(
            plan,
            run_root=run_root,
            requested_run_id="20990105-0002",
            engine=r02_pipeline.load_r02_engine(),
            finalize=True,
            execution_approved=True,
            catalog_path=catalog_path,
        )
    final = run_root / "20990105-0002"
    assert final.is_dir()
    assert _catalog_run_count(catalog_path) == 0  # rolled back before COMMIT
    manifest_bytes = (final / "research" / "manifest.json").read_bytes()
    manifest = json.loads(manifest_bytes)
    assert manifest["status"] == "completed"
    assert manifest["archived"] is True
    assert manifest["integration"]["catalog_registration"] == "required"
    marker = json.loads((final / "staging.json").read_text(encoding="utf-8"))
    assert marker["status"] == "failed"
    assert marker["archived"] is True
    assert marker["integration"]["catalog_registration"] == "failed"
    evidence = json.loads(
        (final / "catalog-registration.json").read_text(encoding="utf-8")
    )
    assert evidence["status"] == "failed"

    monkeypatch.undo()
    registration = r02_pipeline.recover_catalog_registration(
        final, catalog_path
    )
    assert registration["status"] == "registered"
    assert _catalog_run_count(catalog_path) == 1
    restored = json.loads(
        (final / "research" / "manifest.json").read_text(encoding="utf-8")
    )
    assert restored["status"] == "completed"
    assert (final / "research" / "manifest.json").read_bytes() == manifest_bytes


def test_pyramid_warmup_decision_keeps_actual_signal_timestamp(
    tmp_path: Path,
) -> None:
    """decisions.timestamp is the judged close, never the execution state.

    The regression: a warm-up judgment (2012-12-31 in the real run) was moved
    to the first execution state (2013-01-02) because the writer incorrectly
    treated decisions.timestamp as a case_state key.
    """
    plan = _approved_plan(_fixture_db(tmp_path))
    baseline = _baseline_archive(tmp_path / "baseline")
    plan = dataclasses.replace(
        plan, cases=plan.cases[:3], baseline_run_dir=str(baseline)
    )
    result = r02_pipeline.execute_r02_run(
        plan,
        run_root=tmp_path / "runs",
        requested_run_id="20990107-0001",
        engine=r02_pipeline.load_r02_engine(),
        finalize=False,
        execution_approved=True,
    )
    dates = pd.bdate_range("2017-01-01", "2019-12-31")
    dates = dates[dates != pd.Timestamp("2018-01-01")]
    closes = pd.Series(
        [100.0 + index * 0.01 for index in range(len(dates))],
        index=dates,
        name="SPY",
    )
    engine = r02_pipeline.load_r02_engine()
    payload = engine.run_case(
        "SPY",
        closes,
        "PYRAMID",
        params=None,
        config=engine.runtime_config(r02_pipeline.TRANSACTION_COST_RATE),
        start=plan.requested_start,
        end=plan.requested_end,
    )
    expected = [
        pd.Timestamp(value).date().isoformat()
        for value in payload["decisions"]["timestamp"]
    ]
    assert expected
    assert expected[0] < "2018-01-01"

    connection = sqlite3.connect(result.database)
    try:
        case_pk = connection.execute(
            "SELECT case_pk FROM cases WHERE case_id='SPY__PYRAMID'"
        ).fetchone()[0]
        stored = [
            str(row[0])
            for row in connection.execute(
                "SELECT timestamp FROM decisions WHERE case_pk=? "
                "ORDER BY decision_id",
                (case_pk,),
            )
        ]
        assert stored == expected
        assert stored[0] != "2018-01-02"
        first_decision_id, first_timestamp, details_json = connection.execute(
            "SELECT decision_id, timestamp, details_json FROM decisions "
            "WHERE case_pk=? ORDER BY decision_id LIMIT 1",
            (case_pk,),
        ).fetchone()
        assert first_timestamp == expected[0]
        assert json.loads(details_json).get("signal_date") == expected[0]
        linked_fill = connection.execute(
            "SELECT timestamp FROM fills WHERE case_pk=? AND decision_id=? "
            "ORDER BY timestamp LIMIT 1",
            (case_pk, int(first_decision_id)),
        ).fetchone()
        assert linked_fill is not None
        assert str(linked_fill[0]) > first_timestamp
    finally:
        connection.close()


def test_decision_timestamp_guard_detects_moved_judgment(
    tmp_path: Path,
) -> None:
    """The stored decision dates must equal the execution judgments.

    Moving a warm-up judgment to its execution state (the historical defect)
    changes the stored dates without changing the execution-time digest, so
    run:decision_timestamps fails.
    """
    plan = _approved_plan(_fixture_db(tmp_path))
    plan = dataclasses.replace(plan, cases=plan.cases[:3])
    db_path = _write_fixture_run(tmp_path, plan, cases=3)
    clean = r02_pipeline.verify_r02_database(db_path, expected_cases=3)
    checks = {check["check_id"]: check for check in clean["checks"]}
    assert checks["run:decision_timestamps"]["status"] == "pass"

    connection = sqlite3.connect(db_path)
    try:
        decision = connection.execute(
            "SELECT case_pk, decision_id, timestamp FROM decisions "
            "ORDER BY case_pk, decision_id LIMIT 1"
        ).fetchone()
        assert decision is not None
        moved = "2099-12-30" if str(decision[2]) != "2099-12-30" else "2099-12-29"
        connection.execute(
            "UPDATE decisions SET timestamp=? "
            "WHERE case_pk=? AND decision_id=?",
            (moved, int(decision[0]), int(decision[1])),
        )
        connection.commit()
    finally:
        connection.close()
    tampered = r02_pipeline.verify_r02_database(db_path, expected_cases=3)
    checks = {check["check_id"]: check for check in tampered["checks"]}
    assert checks["run:decision_timestamps"]["status"] == "fail"
    failures = checks["run:decision_timestamps"]["actual"]["failures"]
    assert any(
        failure.get("problem") == "decision timestamps differ from the execution judgments"
        for failure in failures
    )
    assert tampered["status"] == "fail"


def test_invalid_judgment_refuses_same_run_and_new_run_succeeds(
    tmp_path: Path, monkeypatch
) -> None:
    from backtest_lab.full_archive import runner

    plan = _approved_plan(_fixture_db(tmp_path))
    baseline = _baseline_archive(tmp_path / "baseline")
    plan = dataclasses.replace(
        plan, cases=plan.cases[:3], baseline_run_dir=str(baseline)
    )
    root = tmp_path / "runs"
    engine = r02_pipeline.load_r02_engine()
    original_export = r02_pipeline.export_r02_research
    calls = 0

    def corrupt_judgment_then_export(db_path, research_dir):
        nonlocal calls
        calls += 1
        if calls == 1:
            with sqlite3.connect(db_path) as connection:
                decision = connection.execute(
                    "SELECT case_pk, decision_id FROM decisions "
                    "ORDER BY case_pk, decision_id LIMIT 1"
                ).fetchone()
                assert decision is not None
                connection.execute(
                    "UPDATE decisions SET timestamp=? WHERE case_pk=? AND decision_id=?",
                    ("2099-12-30", *decision),
                )
        return original_export(db_path, research_dir)

    monkeypatch.setattr(r02_pipeline, "export_r02_research", corrupt_judgment_then_export)
    kwargs = dict(plan=plan, run_root=root, engine=engine, finalize=False, execution_approved=True)
    with pytest.raises(runner.RunVerificationError, match="run:decision_timestamps"):
        r02_pipeline.execute_r02_run(requested_run_id="20990108-0001", **kwargs)

    staging = next(root.glob(".20990108-0001*"))
    marker = json.loads((staging / "staging.json").read_text(encoding="utf-8"))
    checks = {check["check_id"]: check for check in marker["stages"]["validate"]["checks"]}
    assert checks["run:decision_timestamps"]["status"] == "fail"
    original_db = (staging / "research.sqlite").read_bytes()
    with pytest.raises(runner.RunConflictError, match="use a new run id"):
        r02_pipeline.execute_r02_run(requested_run_id="20990108-0001", **kwargs)
    assert calls == 1
    assert (staging / "research.sqlite").read_bytes() == original_db

    fresh = r02_pipeline.execute_r02_run(requested_run_id="20990108-0002", **kwargs)
    assert fresh.run_id == "20990108-0002"
    assert fresh.status == "staged"
    assert fresh.verification["status"] == "pass"
    assert calls == 2
    assert (staging / "research.sqlite").read_bytes() == original_db
