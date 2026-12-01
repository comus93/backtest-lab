"""Synthetic tests for registered SMA105/3LB method metadata and replay.

No archived Run, real CSV or database dump is read.  The writer cases use a
deterministic 130-session synthetic Close so warm-up/eligibility, fingerprints,
shared computation, optional schema metadata and fail-closed replay can be
checked without touching market data.
"""

from __future__ import annotations

import dataclasses
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from backtest_lab.core import BacktestResult, Portfolio
from backtest_lab.full_archive.native import (
    CASE_INDICATOR_SERIES_COLUMNS,
    CONTRACT_VERSION,
    INDICATOR_SERIES_COLUMNS,
    INDICATOR_SERIES_TABLES,
    SCHEMA_VERSION,
    RunWriter,
    RunWriterValidationError,
    read_indicator_series,
    verify_indicator_series,
)
from backtest_lab.strategies.gold_trend_research import indicator_methods as methods


DATES = pd.bdate_range("2020-01-02", periods=130)
CLOSE = pd.Series(np.linspace(100.0, 200.0, len(DATES)), index=DATES, name="AAA")
SMA_START = DATES[105]
PRESTART = pd.Timestamp("2020-01-01")


def _series() -> pd.Series:
    return CLOSE.copy()


def _windows() -> tuple[str, str, str]:
    return (
        DATES[0].date().isoformat(),
        SMA_START.date().isoformat(),
        DATES[-1].date().isoformat(),
    )


def _build(
    indicator_name: str = methods.INDICATOR_SMA105,
    *,
    closes: pd.Series | None = None,
    price_basis: str = "adjusted_close",
    parameters: dict[str, object] | None = None,
    dependency_versions: dict[str, str] | None = None,
    code_sha: str | None = None,
    calculation_start: str | None = None,
) -> methods.IndicatorSeries:
    warmup, start, end = _windows()
    return methods.build_indicator_series(
        indicator_name,
        _series() if closes is None else closes,
        asset_id="AAA",
        price_basis=price_basis,
        warmup_start=warmup,
        calculation_start=start if calculation_start is None else calculation_start,
        calculation_end=end,
        parameters=parameters,
        dependency_versions=dependency_versions,
        code_sha=code_sha,
    )


def _assert_raises(exc_type: type[BaseException], call, match: str) -> None:
    with pytest.raises(exc_type) as error:
        call()
    assert match in str(error.value)


# ---------------------------------------------------------------------------
# registry / fingerprints
# ---------------------------------------------------------------------------


def test_registry_exposes_only_the_two_approved_names() -> None:
    assert methods.INDICATOR_NAMES == ("sma105", "line_break_3")
    assert set(methods.METHODS) == set(methods.INDICATOR_NAMES)
    assert methods.normalize_parameters("sma105")["days"] == 105
    assert methods.normalize_parameters("line_break_3")["reversal_lines"] == 3
    assert methods.normalize_parameters("line_break_3")["reversal_lines"] != 2
    _assert_raises(
        methods.UnknownIndicatorMethod,
        lambda: methods.method_definition("psar"),
        "unknown indicator_name",
    )
    _assert_raises(
        methods.IndicatorParameterError,
        lambda: methods.normalize_parameters("sma105", {"days": 104, "extra": 1}),
        "does not accept parameters",
    )


def test_fingerprint_is_stable_and_covers_every_identity_dimension() -> None:
    base = _build()
    assert json.loads(json.dumps(base.metadata.db_fields()))["fingerprint"] == (
        base.metadata.fingerprint
    )
    assert base.metadata.canonical_fingerprint() == base.metadata.fingerprint
    assert _build().metadata.fingerprint == base.metadata.fingerprint
    assert _build(code_sha="b" * 64).metadata.fingerprint != base.metadata.fingerprint
    variants = (
        _build(price_basis="close"),
        _build(parameters={"days": 104}),
        _build(dependency_versions={"python": "0", "numpy": "0", "pandas": "0"}),
        _build(calculation_start=DATES[106].date().isoformat()),
    )
    changed_close = _series()
    changed_close.iloc[0] += 1.0
    variants = variants + (_build(closes=changed_close),)
    for variant in variants:
        assert variant.metadata.fingerprint != base.metadata.fingerprint
    line = _build(methods.INDICATOR_LINE_BREAK)
    assert line.metadata.fingerprint != base.metadata.fingerprint
    assert line.metadata.indicator_name == "line_break_3"


def test_sma_frame_validation_does_not_require_3lb_columns() -> None:
    dates = pd.bdate_range("2021-01-04", periods=140)
    closes = pd.Series(np.linspace(50.0, 150.0, len(dates)), index=dates, name="SPY")
    computed = methods.compute_asset_methods("US.SPY", closes)
    assert list(computed.sma105.columns) == ["reference_close", "sma105", "direction"]
    assert list(computed.line_break_3.columns) == [
        "reference_close",
        "direction",
        "line_formed",
        "reversal",
        "line_open",
        "line_close",
        "prior_line_high",
        "prior_line_low",
        "confirmed_lines",
    ]
    metadata = computed.series_metadata(
        "sma105",
        price_basis="yahoo_auto_adjusted_ohlc close",
        calculation_start=dates[105],
        asset_id="US.SPY.YAHOO.ADJUSTED_OHLC",
    )
    assert metadata.asset_id == "US.SPY.YAHOO.ADJUSTED_OHLC"
    assert metadata.price_basis == "yahoo_auto_adjusted_ohlc"
    assert metadata.parameters == methods.normalize_parameters("sma105")
    line_meta = computed.series_metadata(
        "line_break_3",
        price_basis="yahoo_auto_adjusted_ohlc close",
        calculation_start=dates[105],
        parameters={
            "reversal_lines": 3,
            "initialization": "first_reference_close_baseline",
            "min_confirmed_blocks": 3,
        },
        asset_id="US.SPY.YAHOO.ADJUSTED_OHLC",
    )
    assert line_meta.parameters["min_confirmed_blocks"] == 3


def test_compute_once_and_share_frames_in_memory(monkeypatch) -> None:
    calls = {"sma": 0, "line": 0}
    original_sma = methods.daily_sma_signals
    original_line = methods.daily_line_break_signals

    def sma(*args, **kwargs):
        calls["sma"] += 1
        return original_sma(*args, **kwargs)

    def line(*args, **kwargs):
        calls["line"] += 1
        return original_line(*args, **kwargs)

    monkeypatch.setattr(methods, "daily_sma_signals", sma)
    monkeypatch.setattr(methods, "daily_line_break_signals", line)
    computed = methods.compute_asset_methods("AAA", _series())
    assert calls == {"sma": 1, "line": 1}
    assert computed.frame("sma105") is computed.sma105
    assert computed.frame("line_break_3") is computed.line_break_3
    warmup, start, end = _windows()
    for name in methods.INDICATOR_NAMES:
        built = methods.build_indicator_series(
            name,
            _series(),
            asset_id="AAA",
            price_basis="adjusted_close",
            warmup_start=warmup,
            calculation_start=start,
            calculation_end=end,
            computed=computed,
        )
        assert built.frame is computed.frame(name)
    assert calls == {"sma": 1, "line": 1}
    with pytest.raises(methods.IndicatorParameterError):
        methods.build_indicator_series(
            "sma105",
            _series(),
            asset_id="AAA",
            price_basis="adjusted_close",
            warmup_start=warmup,
            calculation_start=start,
            calculation_end=end,
            parameters={"days": 104},
            computed=computed,
        )


# ---------------------------------------------------------------------------
# active-start derivation / calendars
# ---------------------------------------------------------------------------


def test_common_active_start_uses_completed_sma_and_three_blocks() -> None:
    methods_by_asset = methods.methods_for_assets({"AAA": _series()})
    decision = methods.derive_common_active_start(
        methods_by_asset, expected_asset_count=1
    )
    assert decision.active_start == SMA_START
    assert decision.warmup_sessions == 105
    assert decision.sma_first_signal == DATES[104]
    assert decision.line_break_first_signal == DATES[3]
    readiness = decision.per_asset[0]
    assert readiness.confirmed_lines >= 3
    assert readiness.line_break_execution_date == DATES[4]
    assert decision.calculation_end == DATES[-1]


def test_sma_tie_is_a_valid_signal_for_eligibility() -> None:
    values: list[float] = []
    for index in range(104):
        step = index // 2 + 1
        values.append(
            100.0 - 0.5 * step if index % 2 == 0 else 100.0 + 0.5 * step
        )
    # The 105th close equals the mean of the first 104 exactly, so Close == SMA
    # with direction 0 (the existing cash rule), yet SMA is fully warm.
    values.append(float(np.mean(values)))
    # Remaining sessions keep the line-break warm-up non-degenerate while
    # leaving the completed 105-close SMA tie at DATES[104] untouched.
    for index in range(105, len(DATES)):
        step = index // 2 + 1
        values.append(
            100.0 - 0.5 * step if index % 2 == 0 else 100.0 + 0.5 * step
        )
    closes = pd.Series(values, index=DATES, name="AAA")
    assert len(values) == len(DATES)
    computed = methods.compute_asset_methods("AAA", closes)
    assert computed.sma105.iloc[104]["sma105"] == pytest.approx(closes.iloc[104])
    assert int(computed.sma105.iloc[104]["direction"]) == 0
    decision = methods.derive_common_active_start({"AAA": computed})
    assert decision.sma_first_signal == DATES[104]
    assert decision.active_start == DATES[105]


def test_calendar_gaps_fail_closed() -> None:
    other = _series().drop(DATES[10])
    with pytest.raises(methods.IndicatorCalendarError):
        methods.derive_common_active_start({"AAA": _series(), "BBB": other})
    with pytest.raises(methods.IndicatorCalendarError):
        methods.compute_asset_methods(
            "AAA", _series(), calendar=_series().drop(DATES[5]).index
        )
    insufficient = _series().iloc[:20]
    with pytest.raises(methods.IndicatorEligibilityError):
        methods.derive_common_active_start({"AAA": insufficient})


def test_compute_fails_closed_before_full_sma_window() -> None:
    with pytest.raises(methods.IndicatorEligibilityError):
        methods.compute_asset_methods("AAA", _series().iloc[:104])
    boundary = methods.compute_asset_methods("AAA", _series().iloc[:105])
    assert boundary.sma105["sma105"].first_valid_index() == DATES[104]


# ---------------------------------------------------------------------------
# replay verification
# ---------------------------------------------------------------------------


def test_replay_matches_all_values_and_blocks() -> None:
    for name in methods.INDICATOR_NAMES:
        built = _build(name)
        replayed = methods.replay_indicator_series(
            built.metadata, _series(), expected_frame=built.frame
        )
        pd.testing.assert_frame_equal(replayed, built.frame)
    line = _build(methods.INDICATOR_LINE_BREAK)
    damaged = line.frame.copy()
    damaged.loc[DATES[5], "reversal"] = not bool(damaged.loc[DATES[5], "reversal"])
    _assert_raises(
        methods.IndicatorReplayMismatch,
        lambda: methods.replay_indicator_series(
            line.metadata, _series(), expected_frame=damaged
        ),
        "reversal",
    )


def test_replay_numeric_tolerance_accepts_roundoff_and_rejects_drift() -> None:
    built = _build(methods.INDICATOR_SMA105)
    within = built.frame.copy()
    within.loc[DATES[110], "sma105"] += 5e-10
    replayed = methods.replay_indicator_series(
        built.metadata, _series(), expected_frame=within
    )
    pd.testing.assert_frame_equal(replayed, built.frame)

    drift = built.frame.copy()
    drift.loc[DATES[110], "sma105"] += 1e-6
    _assert_raises(
        methods.IndicatorReplayMismatch,
        lambda: methods.replay_indicator_series(
            built.metadata, _series(), expected_frame=drift
        ),
        "sma105",
    )


def test_replay_rejects_nan_where_a_value_was_recorded() -> None:
    built = _build(methods.INDICATOR_SMA105)
    damaged = built.frame.copy()
    damaged.loc[DATES[110], "sma105"] = np.nan
    _assert_raises(
        methods.IndicatorReplayMismatch,
        lambda: methods.replay_indicator_series(
            built.metadata, _series(), expected_frame=damaged
        ),
        "sma105",
    )


def test_replay_rejects_changed_hash_or_metadata() -> None:
    built = _build()
    changed = _series()
    changed.iloc[50] += 0.25
    _assert_raises(
        methods.IndicatorFingerprintMismatch,
        lambda: methods.replay_indicator_series(built.metadata, changed),
        "input prices differ",
    )
    tampered = dataclasses.replace(built.metadata, fingerprint="0" * 64)
    _assert_raises(
        methods.IndicatorFingerprintMismatch,
        lambda: methods.replay_indicator_series(tampered, _series()),
        "stored fingerprint",
    )
    version = str(built.metadata.algorithm_version)
    fields = version.split("|")
    fields[1] = "code:" + "c" * 64
    changed_version = dataclasses.replace(
        built.metadata, algorithm_version="|".join(fields)
    )
    changed_version = dataclasses.replace(
        changed_version, fingerprint=changed_version.canonical_fingerprint()
    )
    _assert_raises(
        methods.IndicatorFingerprintMismatch,
        lambda: methods.replay_indicator_series(changed_version, _series()),
        "implementation code hash",
    )
    _assert_raises(
        methods.IndicatorFingerprintMismatch,
        lambda: methods.replay_indicator_series(
            built.metadata,
            _series(),
            dependency_versions={"python": "0", "numpy": "0", "pandas": "0"},
        ),
        "dependency versions",
    )


# ---------------------------------------------------------------------------
# optional schema v3 metadata and host verification
# ---------------------------------------------------------------------------


def _metadata() -> dict[str, object]:
    return {
        "run_key": "gold_trend_research/r01/20990101-9999",
        "strategy_id": "gold_trend_research",
        "revision": "r01",
        "execution_kind": "native",
        "parent_run_key": None,
        "schema_version": SCHEMA_VERSION,
        "contract_version": CONTRACT_VERSION,
        "code_sha": "deadbeef",
        "dirty_source_hash": {"indicator_methods.py": "abc"},
        "dependency_versions": {"python": "3.12", "pandas": "3"},
        "initial_settings": {"fee_rate": 0.00015, "active_start": "2020-06-11"},
        "input_fingerprint": "a" * 64,
        "source_basis": "synthetic-frozen",
        "price_basis": "adjusted_close",
        "calendar": "NYSE",
        "timezone": "America/New_York",
        "fee_slippage_flow_timing": {"fee": "per-fill", "slippage": "per-fill"},
        "metric_definition": {"source": "ffn"},
        "execution_status": "completed",
    }


def _asset() -> list[dict[str, object]]:
    return [
        {
            "asset_id": "AAA",
            "asset_key": "US:AAA",
            "symbol": "AAA",
            "market": "US",
            "currency": "USD",
            "source": "synthetic",
            "source_symbol": "AAA",
            "price_basis": "adjusted_close",
            "calendar": "NYSE",
        }
    ]


def _input_prices() -> list[dict[str, object]]:
    return [
        {
            "asset_id": "AAA",
            "timestamp": stamp.date().isoformat(),
            "close": float(value),
            "adj_close": float(value),
            "extras_json": {"vendor": "synthetic"},
        }
        for stamp, value in CLOSE.items()
    ]


def _case(case_id: str) -> dict[str, object]:
    return {
        "case_id": case_id,
        "label": case_id,
        "kind": "SMA105_LONG",
        "strategy_id": "gold_trend_research",
        "revision": "r01",
        "parameters_json": {"method": "sma105"},
        "start_date": DATES[0].date().isoformat(),
        "end_date": DATES[-1].date().isoformat(),
        "currency": "USD",
        "initial_cash": 100_000.0,
        "initial_performance": 100.0,
        "metric_basis": "daily_total_return",
    }


def _finish_case(writer: RunWriter, case_id: str) -> None:
    strategy = SimpleNamespace(decisions=[], symbol="AAA")
    callback = writer.observer(case_id, strategy)
    portfolio = Portfolio(cash=100_000.0)
    callback(PRESTART, {}, portfolio.snapshot(), [], 0.0, 100.0, True)
    equity_index: list[pd.Timestamp] = []
    equity_values: list[float] = []
    for stamp in DATES:
        callback(
            stamp,
            {"AAA": float(CLOSE.loc[stamp])},
            portfolio.snapshot(),
            [],
            0.0,
            100.0,
            False,
        )
        equity_index.append(stamp)
        equity_values.append(100_000.0)
    performance = pd.Series(
        [100.0] * (len(DATES) + 1),
        index=pd.DatetimeIndex([PRESTART, *DATES]),
        name="performance",
    )
    result = BacktestResult(
        portfolio=portfolio,
        fills=[],
        performance=performance,
        equity=pd.Series(
            equity_values, index=pd.DatetimeIndex(equity_index), name="equity"
        ),
    )
    writer.finish_case(
        case_id,
        result,
        {
            "total_return": 0.0,
            "cagr": 0.0,
            "max_drawdown": 0.0,
            "sharpe": 0.0,
            "volatility": 0.0,
            "calmar": 0.0,
            "avg_exposure": 0.0,
            "turnover": 0.0,
            "cost_total": 0.0,
        },
    )


def _finished_run(tmp_path: Path) -> tuple[Path, dict[str, methods.IndicatorSeries]]:
    db_path = tmp_path / "run" / "research.sqlite"
    case_id = "AAA__SMA105_LONG"
    writer = RunWriter(db_path)
    writer.initialize(
        _metadata(), _asset(), _input_prices(), cases=[_case(case_id)]
    )
    built = {
        name: _build(name) for name in methods.INDICATOR_NAMES
    }
    writer.register_indicator_series(
        [item.metadata for item in built.values()],
        {case_id: [item.metadata.fingerprint for item in built.values()]},
    )
    _finish_case(writer, case_id)
    writer.finish()
    return db_path, built


def test_optional_schema_metadata_round_trip_and_replay(tmp_path: Path) -> None:
    db_path, built = _finished_run(tmp_path)
    with closing(sqlite3.connect(db_path)) as connection:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert set(INDICATOR_SERIES_TABLES) <= tables
        views = connection.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='view'"
        ).fetchone()[0]
        assert views == 0
        assert [
            row[1]
            for row in connection.execute("PRAGMA table_info(indicator_series)")
        ] == list(INDICATOR_SERIES_COLUMNS)
        assert [
            row[1]
            for row in connection.execute(
                "PRAGMA table_info(case_indicator_series)"
            )
        ] == list(CASE_INDICATOR_SERIES_COLUMNS)
        assert connection.execute(
            "SELECT COUNT(*) FROM indicator_series"
        ).fetchone()[0] == 2
        assert connection.execute(
            "SELECT COUNT(*) FROM case_indicator_series"
        ).fetchone()[0] == 2
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []

    rows = read_indicator_series(db_path)
    assert len(rows) == 2
    assert {row["indicator_name"] for row in rows} == set(methods.INDICATOR_NAMES)
    for row in rows:
        assert row["case_ids"] == ("AAA__SMA105_LONG",)
        assert row["price_basis"] == "adjusted_close"
        assert row["parameters_json"] == json.dumps(
            row["parameters"], sort_keys=True, separators=(",", ":")
        )
    summary = verify_indicator_series(
        db_path,
        {"AAA": _series()},
        expected_frames={
            fingerprint: item.frame for fingerprint, item in (
                (item.metadata.fingerprint, item) for item in built.values()
            )
        },
    )
    assert summary["status"] == "pass"
    assert summary["series"] == 2
    assert summary["links"] == 2
    assert summary["assets"] == 1


def test_writer_fails_closed_on_fk_and_hash_mismatches(tmp_path: Path) -> None:
    db_path = tmp_path / "bad" / "research.sqlite"
    writer = RunWriter(db_path)
    writer.initialize(
        _metadata(), _asset(), _input_prices(), cases=[_case("AAA__SMA105_LONG")]
    )
    bad = _build()
    unknown_asset = dataclasses.replace(
        bad.metadata, asset_id="ZZZ", fingerprint="0" * 64
    )
    # The FK is checked before the fingerprint; use a self-consistent unknown
    # asset row by rebuilding its canonical fingerprint.
    unknown_asset = dataclasses.replace(
        unknown_asset, fingerprint=unknown_asset.canonical_fingerprint()
    )
    with pytest.raises(RunWriterValidationError, match="unknown asset_id"):
        writer.register_indicator_series(
            [unknown_asset], {"AAA__SMA105_LONG": [unknown_asset.fingerprint]}
        )

    db_path = tmp_path / "bad-hash" / "research.sqlite"
    writer = RunWriter(db_path)
    writer.initialize(
        _metadata(), _asset(), _input_prices(), cases=[_case("AAA__SMA105_LONG")]
    )
    tampered = dataclasses.replace(bad.metadata, fingerprint="0" * 64)
    with pytest.raises(RunWriterValidationError, match="fingerprint does not match"):
        writer.register_indicator_series(
            [tampered], {"AAA__SMA105_LONG": [tampered.fingerprint]}
        )

    db_path = tmp_path / "bad-link" / "research.sqlite"
    writer = RunWriter(db_path)
    writer.initialize(
        _metadata(), _asset(), _input_prices(), cases=[_case("AAA__SMA105_LONG")]
    )
    with pytest.raises(RunWriterValidationError, match="unknown case_id"):
        writer.register_indicator_series(
            [bad.metadata], {"NOPE": [bad.metadata.fingerprint]}
        )


def test_absent_or_partial_indicator_tables_are_distinguishable() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        assert read_indicator_series(connection) == []
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.execute(
            "CREATE TABLE indicator_series(series_pk INTEGER PRIMARY KEY)"
        )
        _assert_raises(
            RunWriterValidationError,
            lambda: read_indicator_series(connection),
            "incomplete",
        )


def test_tampered_stored_fingerprint_fails_host_verification(tmp_path: Path) -> None:
    db_path, built = _finished_run(tmp_path)
    fingerprint = built[methods.INDICATOR_SMA105].metadata.fingerprint
    with closing(sqlite3.connect(db_path)) as connection:
        connection.execute(
            "UPDATE indicator_series SET fingerprint=? WHERE fingerprint=?",
            ("f" * 64, fingerprint),
        )
        connection.commit()
    _assert_raises(
        RunWriterValidationError,
        lambda: verify_indicator_series(db_path, {"AAA": _series()}),
        "fingerprint",
    )
