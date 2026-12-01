"""Contract tests for the SMA105 / 3LB carry-over execution adapter.

All fixtures are synthetic.  No pre-2007 file, real CSV row or existing run
output is read, and no production run is executed here.
"""
from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from backtest_lab.core import Runtime, RuntimeConfig
from backtest_lab.full_archive.native import CONTRACT_VERSION, SCHEMA_VERSION, RunWriter
from backtest_lab.strategies.gold_trend_research import carryover
from backtest_lab.strategies.gold_trend_research.carryover import (
    CARRYOVER_CASE_IDS,
    CARRYOVER_EXPECTED_CASES,
    EXCLUDED_CASE_IDS,
    FIRST_REFERENCE_CLOSE_BASELINE,
    FUTURE_DEFAULT_CASE_IDS,
    FUTURE_EXPECTED_CASES,
    FUTURE_PUBLIC_CASE_IDS,
    LINEBREAK_LONG_CASH,
    PRIVATE_CASE_IDS,
    PUBLIC_CASE_IDS,
    RETIRED_CASE_IDS,
    SMA105_LONG,
    STUDY_CASE_IDS,
    STUDY_SYMBOLS,
    CarryoverConfig,
    CarryoverConfigError,
    CarryoverInput,
    CarryoverPolicyError,
    CarryoverSchemaError,
    WarmupPolicy,
    execute_study,
    future_case_index,
    plan_study,
    run_case_id_for,
    run_carryover_case,
    study_case_index,
    study_execution_order,
    validate_future_case_selection,
    verify_common_active_start,
    writer_observer_factory,
)
from backtest_lab.strategies.multi_asset_weekly_sma.line_break import (
    daily_line_break_signals,
)
from backtest_lab.strategies.multi_asset_weekly_sma.r01 import (
    SMARegimeStrategy,
    daily_sma_signals,
)

N = 150
WARMUP_DAYS = 125  # index of the first active close
SYMBOL = "TEST"


def _prices() -> pd.Series:
    dates = pd.bdate_range("2024-01-02", periods=N)
    values = 100.0 + 12.0 * np.sin(np.arange(N) / 6.0) + np.linspace(0.0, 18.0, N)
    return pd.Series(values, index=dates, name=SYMBOL)


def _execution(reference: pd.Series) -> pd.Series:
    return reference.iloc[WARMUP_DAYS:]


def _policy(reference: pd.Series, *, active_start=None, **overrides) -> WarmupPolicy:
    values = {
        "approved": True,
        "source": "synthetic approved fixture",
        "price_basis": "adjusted close",
        "start": reference.index[0],
        "active_start": (
            reference.index[WARMUP_DAYS] if active_start is None else active_start
        ),
        "approved_by": "unit test",
        "line_break_initialization": FIRST_REFERENCE_CLOSE_BASELINE,
    }
    values.update(overrides)
    return WarmupPolicy(**values)


def _source_signals(reference: pd.Series, case_id: str) -> pd.DataFrame:
    if case_id == SMA105_LONG:
        return daily_sma_signals(reference, carryover.SMA_DAYS)
    return daily_line_break_signals(reference, carryover.DEFAULT_REVERSAL_LINES)


def test_case_registry_keeps_historic_seven_and_defines_future_six() -> None:
    assert PUBLIC_CASE_IDS == (
        "BH",
        "TREND2",
        "TREND25",
        "FIX80",
        "FIXMATCH_TREND2",
        SMA105_LONG,
        LINEBREAK_LONG_CASH,
    )
    assert PRIVATE_CASE_IDS == ("CONTRA2", "FIXMATCH_CONTRA2")
    assert EXCLUDED_CASE_IDS == ("FIX60", "FIXMATCH_TREND25")
    assert RETIRED_CASE_IDS == ("FIXMATCH_TREND2",)
    assert not set(EXCLUDED_CASE_IDS) & set(PUBLIC_CASE_IDS)
    assert set(PRIVATE_CASE_IDS).isdisjoint(PUBLIC_CASE_IDS)
    assert len(PUBLIC_CASE_IDS) == 7
    assert carryover.validate_case_registry() is None

    assert FUTURE_PUBLIC_CASE_IDS == (
        "BH",
        "TREND2",
        "TREND25",
        "FIX80",
        SMA105_LONG,
        LINEBREAK_LONG_CASH,
    )
    assert FUTURE_DEFAULT_CASE_IDS == (
        *FUTURE_PUBLIC_CASE_IDS,
        "CONTRA2",
        "FIXMATCH_CONTRA2",
    )
    assert len(FUTURE_PUBLIC_CASE_IDS) == 6
    assert len(FUTURE_DEFAULT_CASE_IDS) == 8
    assert "FIXMATCH_TREND2" not in FUTURE_PUBLIC_CASE_IDS
    assert "FIXMATCH_TREND2" not in FUTURE_DEFAULT_CASE_IDS
    assert set(FUTURE_PUBLIC_CASE_IDS) == set(PUBLIC_CASE_IDS) - set(
        RETIRED_CASE_IDS
    )
    assert set(PRIVATE_CASE_IDS) <= set(FUTURE_DEFAULT_CASE_IDS)
    assert validate_future_case_selection() is None
    assert [case.case_id for case in carryover.retired_cases()] == [
        "FIXMATCH_TREND2"
    ]
    assert [case.case_id for case in carryover.future_public_cases()] == list(
        FUTURE_PUBLIC_CASE_IDS
    )
    assert [case.case_id for case in carryover.future_default_cases()] == list(
        FUTURE_DEFAULT_CASE_IDS
    )

    equal_exposure = carryover.case_definition("FIXMATCH_TREND2")
    assert equal_exposure.label == "Equal Exposure (Trend 2.0)"
    assert equal_exposure.legacy_label == "Fixed Match Trend 2.0"
    assert equal_exposure.ex_post is True
    assert equal_exposure.visibility == "public"
    assert equal_exposure.is_carryover is False
    assert carryover.case_definition("SMA105_LONG").is_carryover is True


@pytest.mark.parametrize("case_id", CARRYOVER_CASE_IDS)
def test_signals_and_fills_match_the_archived_source_strategy(case_id: str) -> None:
    reference = _prices()
    execution = _execution(reference)

    result = run_carryover_case(
        case_id, reference, execution, warmup=_policy(reference)
    )
    expected_signals = _source_signals(reference, case_id)
    expected = Runtime(
        SMARegimeStrategy(expected_signals, SYMBOL),
        carryover.INITIAL_CASH,
        CarryoverConfig().runtime_config(),
    ).run(execution.to_frame())

    assert result.signals.equals(expected_signals)
    assert [
        (fill.timestamp, fill.symbol, fill.side, fill.quantity, fill.fill_price, fill.fee)
        for fill in result.result.fills
    ] == [
        (fill.timestamp, fill.symbol, fill.side, fill.quantity, fill.fill_price, fill.fee)
        for fill in expected.fills
    ]
    assert result.result.equity.equals(expected.equity)
    assert result.result.performance.equals(expected.performance)
    assert len(result.decisions) == len(execution)
    assert result.decisions["timestamp"].tolist() == execution.index.tolist()
    assert result.positions["timestamp"].tolist() == execution.index.tolist()
    assert result.positions["equity"].to_numpy() == pytest.approx(
        result.result.equity.to_numpy(), rel=1e-12
    )
    assert set(result.positions["target_weight"].unique()) <= {0.0, 1.0}


@pytest.mark.parametrize("case_id", CARRYOVER_CASE_IDS)
def test_first_execution_uses_the_last_completed_warmup_close(case_id: str) -> None:
    reference = _prices()
    execution = _execution(reference)
    result = run_carryover_case(
        case_id, reference, execution, warmup=_policy(reference)
    )

    first = result.decisions.iloc[0]
    assert first["timestamp"] == execution.index[0]
    assert first["signal_date"] == reference.index[WARMUP_DAYS - 1]
    assert (result.decisions["signal_date"] < result.decisions["timestamp"]).all()


@pytest.mark.parametrize("case_id", CARRYOVER_CASE_IDS)
def test_prefix_results_are_invariant_to_future_closes(case_id: str) -> None:
    reference = _prices()
    execution = _execution(reference)
    full = run_carryover_case(
        case_id, reference, execution, warmup=_policy(reference)
    )

    cutoff = reference.index[WARMUP_DAYS + 15]
    prefix_reference = reference.loc[:cutoff]
    prefix_execution = execution.loc[:cutoff]
    prefix = run_carryover_case(
        case_id, prefix_reference, prefix_execution, warmup=_policy(prefix_reference)
    )

    def _fill_keys(frame: pd.DataFrame):
        return [
            (row.timestamp, row.side, round(float(row.quantity), 9))
            for row in frame.itertuples()
        ]

    assert _fill_keys(prefix.fills) == [
        row for row in _fill_keys(full.fills) if row[0] <= cutoff
    ]
    assert prefix.decisions["direction"].tolist() == full.decisions.loc[
        full.decisions["timestamp"] <= cutoff, "direction"
    ].tolist()


@pytest.mark.parametrize("case_id", CARRYOVER_CASE_IDS)
def test_runtime_costs_are_five_basis_points_one_way(case_id: str) -> None:
    reference = _prices()
    result = run_carryover_case(
        case_id, reference, _execution(reference), warmup=_policy(reference)
    )
    fills = result.fills
    assert not fills.empty
    assert set(fills["side"]) == {"buy", "sell"}
    assert result.config.one_way_cost_bps == pytest.approx(
        carryover.STUDY_ONE_WAY_COST_BPS
    )

    for row in fills.itertuples():
        notional_at_reference = row.reference_price * row.quantity
        expected_slippage = notional_at_reference * (carryover.SLIPPAGE_BPS / 10_000.0)
        expected_fee = row.fill_price * row.quantity * carryover.FEE_RATE
        assert row.slippage == pytest.approx(expected_slippage, rel=1e-12)
        assert row.fee == pytest.approx(expected_fee, rel=1e-12)
        assert row.cost == pytest.approx(row.fee + row.slippage, rel=1e-12)
        assert row.cost / notional_at_reference == pytest.approx(
            carryover.STUDY_ONE_WAY_COST_BPS / 10_000.0, abs=1e-7
        )
        slip = carryover.SLIPPAGE_BPS / 10_000.0
        if row.side == "buy":
            assert row.fill_price == pytest.approx(row.reference_price * (1.0 + slip))
        else:
            assert row.fill_price == pytest.approx(row.reference_price * (1.0 - slip))


def test_missing_or_unapproved_warmup_fails_closed() -> None:
    reference = _prices()
    execution = _execution(reference)

    with pytest.raises(CarryoverPolicyError, match="required"):
        run_carryover_case(SMA105_LONG, reference, execution, warmup=None)

    for overrides in (
        {"approved": False},
        {"source": ""},
        {"price_basis": " "},
        {"approved_by": ""},
        {"start": reference.index[5]},
        {"start": reference.index[0] - pd.Timedelta(days=1)},
    ):
        with pytest.raises(CarryoverPolicyError):
            run_carryover_case(
                SMA105_LONG,
                reference,
                execution,
                warmup=_policy(reference, **overrides),
            )


def test_sma_requires_105_prior_sessions_and_does_not_shorten() -> None:
    short_reference = _prices().iloc[30:]
    execution = short_reference.iloc[60:]
    with pytest.raises(CarryoverPolicyError, match="prior eligible"):
        run_carryover_case(
            SMA105_LONG,
            short_reference,
            execution,
            warmup=_policy(short_reference, active_start=short_reference.index[60]),
        )


def test_line_break_requires_an_explicit_approved_initialisation() -> None:
    reference = _prices()
    execution = _execution(reference)
    for value in (None, "", "vendor_default"):
        with pytest.raises(CarryoverPolicyError, match="initialization"):
            run_carryover_case(
                LINEBREAK_LONG_CASH,
                reference,
                execution,
                warmup=_policy(reference, line_break_initialization=value),
            )


def test_reference_and_execution_source_mixing_fails_closed() -> None:
    reference = _prices()
    execution = _execution(reference)

    renamed = execution.rename("OTHER")
    with pytest.raises(CarryoverPolicyError, match="same instrument"):
        run_carryover_case(SMA105_LONG, reference, renamed, warmup=_policy(reference))

    altered = execution.copy()
    altered.iloc[3] *= 1.001
    with pytest.raises(CarryoverPolicyError, match="price bases"):
        run_carryover_case(SMA105_LONG, reference, altered, warmup=_policy(reference))

    missing_leading = execution.iloc[1:]
    with pytest.raises(CarryoverPolicyError, match="active_start"):
        run_carryover_case(
            SMA105_LONG, reference, missing_leading, warmup=_policy(reference)
        )

    missing_middle = execution.drop(execution.index[3])
    with pytest.raises(CarryoverPolicyError, match="calendar"):
        run_carryover_case(
            SMA105_LONG, reference, missing_middle, warmup=_policy(reference)
        )


def test_unapproved_cost_and_case_inputs_are_rejected() -> None:
    reference = _prices()
    execution = _execution(reference)

    with pytest.raises(CarryoverConfigError, match="execution_rule"):
        CarryoverConfig(execution_rule="same_close")
    with pytest.raises(CarryoverConfigError, match="5 bps"):
        run_carryover_case(
            SMA105_LONG,
            reference,
            execution,
            warmup=_policy(reference),
            config=CarryoverConfig(fee_rate=0.0, slippage_bps=0.0),
        )
    with pytest.raises(CarryoverConfigError, match="not a carry-over"):
        run_carryover_case("TREND2", reference, execution, warmup=_policy(reference))


def test_typed_indicator_storage_reports_the_schema_blocker() -> None:
    assert carryover.TYPED_INDICATOR_STORAGE.supported is False
    assert carryover.TYPED_INDICATOR_STORAGE.approved_tables == ()
    with pytest.raises(CarryoverSchemaError, match="no typed indicator table"):
        carryover.require_typed_indicator_storage()

    reference = _prices()
    result = run_carryover_case(
        SMA105_LONG, reference, _execution(reference), warmup=_policy(reference)
    )
    frames = result.indicator_frames()
    assert set(frames) == {"sma105", "line_break_3"}
    assert frames["sma105"].equals(result.sma_signals)
    assert frames["line_break_3"].equals(result.line_break_signals)


def _metadata() -> dict[str, object]:
    return {
        "run_key": "gold_trend_research/r01/20990101-9999",
        "strategy_id": carryover.STRATEGY_ID,
        "revision": carryover.REVISION,
        "execution_kind": "native",
        "parent_run_key": None,
        "schema_version": SCHEMA_VERSION,
        "contract_version": CONTRACT_VERSION,
        "code_sha": "deadbeef",
        "dirty_source_hash": {},
        "dependency_versions": {},
        "initial_settings": {"costs": "5bps"},
        "input_fingerprint": "sha256:" + "a" * 64,
        "source_basis": "synthetic",
        "price_basis": "adjusted close",
        "calendar": "NYSE",
        "timezone": "America/New_York",
        "fee_slippage_flow_timing": {},
        "metric_definition": {},
        "execution_status": "completed",
    }


def test_carryover_case_streams_into_a_v3_run_writer(tmp_path) -> None:
    reference = _prices()
    execution = _execution(reference)
    run_case_id = f"{SYMBOL}__{SMA105_LONG}"
    writer = RunWriter(tmp_path / "run" / "research.sqlite")
    writer.initialize(
        _metadata(),
        [
            {
                "asset_id": SYMBOL,
                "asset_key": f"US:{SYMBOL}",
                "symbol": SYMBOL,
                "market": "US",
                "currency": "USD",
                "source": "synthetic",
                "source_symbol": SYMBOL,
                "price_basis": "close",
                "calendar": "NYSE",
            }
        ],
        [
            {
                "asset_id": SYMBOL,
                "timestamp": timestamp.date().isoformat(),
                "close": float(close),
            }
            for timestamp, close in reference.items()
        ],
    )
    writer.register_cases(
        [
            {
                "case_id": run_case_id,
                "label": "SMA105 LONG",
                "kind": "SMA105",
                "strategy_id": carryover.STRATEGY_ID,
                "revision": carryover.REVISION,
                "parameters_json": {
                    "variant": "carryover",
                    "logical_case_id": SMA105_LONG,
                },
                "start_date": execution.index[0].date().isoformat(),
                "end_date": execution.index[-1].date().isoformat(),
                "currency": "USD",
                "initial_cash": carryover.INITIAL_CASH,
                "initial_performance": 100.0,
                "metric_basis": "daily_total_return",
            }
        ],
        case_assets=[
            {"case_id": run_case_id, "asset_id": SYMBOL, "role": "trade"},
            {"case_id": run_case_id, "asset_id": SYMBOL, "role": "signal"},
        ],
    )

    result = run_carryover_case(
        SMA105_LONG,
        reference,
        execution,
        warmup=_policy(reference),
        observer_factory=writer_observer_factory(writer),
    )
    assert result.run_case_id == run_case_id
    assert result.metadata["run_case_id"] == run_case_id
    writer.finish_case(
        run_case_id,
        result.result,
        {
            "cost_total": float(result.fills["cost"].sum()),
            "avg_exposure": float(result.positions["actual_weight"].mean()),
        },
    )
    db_path = writer.finish()

    with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as connection:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert "indicator" not in " ".join(tables)
        assert connection.execute("SELECT COUNT(*) FROM case_state").fetchone()[0] == (
            len(execution) + 1
        )
        assert connection.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == len(
            result.decisions
        )
        decision_rows = list(
            connection.execute(
                "SELECT timestamp, details_json FROM decisions ORDER BY decision_id"
            )
        )
        assert decision_rows
        for (timestamp, details_json), decision in zip(
            decision_rows, result.decisions.itertuples(index=False)
        ):
            details = json.loads(details_json)
            assert timestamp == pd.Timestamp(decision.timestamp).date().isoformat()
            assert "execution_date" not in details
            assert details["execution_rule"] == carryover.EXECUTION_RULE
            assert details["signal_date"] < timestamp
        assert connection.execute(
            "SELECT COUNT(*) FROM decision_targets"
        ).fetchone()[0] == len(result.decisions)
        assert connection.execute("SELECT COUNT(*) FROM fills").fetchone()[0] == len(
            result.fills
        )
        assert connection.execute(
            "SELECT COUNT(*) FROM cases WHERE case_id=? AND label=?",
            (run_case_id, "SMA105 LONG"),
        ).fetchone()[0] == 1


# ---------------------------------------------------------------------------
# Approved independent C-run (synthetic frozen-style inputs, no real data)
# ---------------------------------------------------------------------------

STUDY_N = 170


def _study_dates() -> pd.DatetimeIndex:
    return pd.bdate_range("2024-01-02", periods=STUDY_N)


def _study_inputs() -> list[CarryoverInput]:
    dates = _study_dates()
    inputs: list[CarryoverInput] = []
    for position, symbol in enumerate(STUDY_SYMBOLS):
        phase = position * 0.37
        values = (
            100.0
            + 9.0 * np.sin(np.arange(STUDY_N) / 5.0 + phase)
            + np.linspace(0.0, 22.0, STUDY_N)
        )
        close = pd.Series(values, index=dates, name=symbol)
        inputs.append(
            CarryoverInput(
                symbol=symbol,
                close=close,
                calendar=dates,
                source=f"synthetic:{symbol}",
                sha256=f"{position + 1:02d}" * 32,
                rows=STUDY_N,
            )
        )
    return inputs


def _expected_study_start(inputs: list[CarryoverInput]) -> pd.Timestamp:
    dates = inputs[0].calendar
    frames = []
    for spec in inputs:
        frames.append(
            (
                daily_sma_signals(spec.close, carryover.SMA_DAYS),
                daily_line_break_signals(spec.close, carryover.DEFAULT_REVERSAL_LINES),
            )
        )
    for position in range(1, len(dates)):
        prior = dates[position - 1]
        if all(
            pd.notna(sma.loc[prior, "sma105"])
            and int(line_break.loc[prior, "confirmed_lines"]) >= 3
            and int(line_break.loc[prior, "direction"]) != 0
            for sma, line_break in frames
        ):
            return pd.Timestamp(dates[position])
    raise AssertionError("synthetic inputs never reach a common eligible start")


class _FakeIndicatorMetadata:
    def __init__(self, symbol: str, indicator_name: str) -> None:
        self.asset_id = symbol
        self.indicator_name = indicator_name
        self.fingerprint = f"fp:{symbol}:{indicator_name}"

    def db_fields(self) -> dict[str, str]:
        return {
            "asset_id": self.asset_id,
            "indicator_name": self.indicator_name,
            "fingerprint": self.fingerprint,
        }


class _FakeAssetMethods:
    def __init__(self, symbol: str, close: pd.Series) -> None:
        self.symbol = symbol
        self.frames = {
            "sma105": daily_sma_signals(close, carryover.SMA_DAYS),
            "line_break_3": daily_line_break_signals(
                close, carryover.DEFAULT_REVERSAL_LINES
            ),
        }

    def series_metadata(self, indicator_name: str, **_kwargs) -> _FakeIndicatorMetadata:
        return _FakeIndicatorMetadata(self.symbol, indicator_name)


class _FakeIndicatorApi:
    """Minimal stand-in for the IndicatorMethods API contract."""

    def methods_for_assets(self, closes):
        return {
            symbol: _FakeAssetMethods(symbol, close)
            for symbol, close in closes.items()
        }

    def derive_common_active_start(self, methods, **_kwargs):
        dates = next(iter(methods.values())).frames["sma105"].index
        for position in range(1, len(dates)):
            prior = dates[position - 1]
            if all(
                pd.notna(method.frames["sma105"].loc[prior, "sma105"])
                and int(method.frames["line_break_3"].loc[prior, "confirmed_lines"]) >= 3
                and int(method.frames["line_break_3"].loc[prior, "direction"]) != 0
                for method in methods.values()
            ):
                return SimpleNamespace(
                    active_start=pd.Timestamp(dates[position]),
                    warmup_sessions=position,
                )
        raise AssertionError("fake indicator API found no common start")


def test_study_case_universes_keep_historic_nine_and_future_eight() -> None:
    assert len(STUDY_SYMBOLS) == 8
    assert len(STUDY_CASE_IDS) == 9
    assert CARRYOVER_EXPECTED_CASES == 72
    assert set(STUDY_CASE_IDS) == set(PUBLIC_CASE_IDS) | set(PRIVATE_CASE_IDS)
    assert not set(EXCLUDED_CASE_IDS) & set(STUDY_CASE_IDS)
    assert set(RETIRED_CASE_IDS) <= set(STUDY_CASE_IDS)
    assert study_case_index("SPY", "BH") == 1
    assert study_case_index("USO", "FIXMATCH_CONTRA2") == 72
    assert run_case_id_for("SPY", SMA105_LONG) == "SPY__SMA105_LONG"
    with pytest.raises(CarryoverConfigError):
        run_case_id_for("SPY", "FIX60")

    assert len(FUTURE_DEFAULT_CASE_IDS) == 8
    assert FUTURE_EXPECTED_CASES == 64
    assert set(FUTURE_DEFAULT_CASE_IDS) == set(STUDY_CASE_IDS) - set(
        RETIRED_CASE_IDS
    )
    assert study_execution_order(FUTURE_DEFAULT_CASE_IDS) == FUTURE_DEFAULT_CASE_IDS
    assert study_execution_order(STUDY_CASE_IDS) == carryover.CASE_EXECUTION_ORDER
    assert future_case_index("SPY", "BH") == 1
    assert future_case_index("USO", "FIXMATCH_CONTRA2") == 64
    with pytest.raises(CarryoverConfigError, match="unknown future default"):
        future_case_index("SPY", "FIXMATCH_TREND2")
    with pytest.raises(CarryoverConfigError, match="requires its base case"):
        study_execution_order(("FIXMATCH_CONTRA2",))
    with pytest.raises(CarryoverConfigError, match="excluded"):
        study_execution_order(("BH", "FIX60"))


def test_plan_study_derives_the_common_start_from_the_indicator_api() -> None:
    inputs = _study_inputs()
    expected = _expected_study_start(inputs)
    plan = plan_study(inputs, indicator_methods=_FakeIndicatorApi())

    assert plan.active_start == expected
    assert plan.common.warmup_sessions == inputs[0].calendar.get_loc(expected)
    assert plan.warmup.approved is True
    assert plan.warmup.start_date == inputs[0].calendar[0]
    assert plan.warmup.active_start_date == expected
    assert plan.warmup.line_break_initialization == FIRST_REFERENCE_CLOSE_BASELINE
    assert len(plan.indicators) == 16
    assert plan.indicator_links()["SPY__SMA105_LONG"] == ["fp:SPY:sma105"]
    assert plan.indicator_links()["SPY__LINEBREAK_LONG_CASH"] == [
        "fp:SPY:line_break_3"
    ]
    assert plan.indicator_metadata()
    assert [spec.symbol for spec in plan.inputs] == list(STUDY_SYMBOLS)


def test_common_start_rejects_an_early_or_late_start() -> None:
    inputs = _study_inputs()
    expected = _expected_study_start(inputs)
    verified = verify_common_active_start(inputs, expected)
    assert verified.active_start == expected
    assert verified.warmup_sessions == inputs[0].calendar.get_loc(expected)

    dates = inputs[0].calendar
    position = int(dates.get_loc(expected))
    with pytest.raises(CarryoverPolicyError, match="first common eligible"):
        verify_common_active_start(inputs, dates[position - 1])
    with pytest.raises(CarryoverPolicyError, match="first common eligible"):
        verify_common_active_start(inputs, dates[position + 1])


def test_indicator_api_disagreement_fails_closed() -> None:
    class WrongApi(_FakeIndicatorApi):
        def derive_common_active_start(self, methods, **kwargs):
            dates = next(iter(methods.values())).frames["sma105"].index
            return SimpleNamespace(active_start=dates[5], warmup_sessions=5)

    with pytest.raises(CarryoverPolicyError):
        plan_study(_study_inputs(), indicator_methods=WrongApi())


@pytest.fixture(scope="module")
def study_result():
    inputs = _study_inputs()
    plan = plan_study(inputs, indicator_methods=_FakeIndicatorApi())
    return execute_study(plan)


def test_execute_study_continuity_universe_and_reference_costs(study_result) -> None:
    study = study_result
    assert study.selected_case_ids == FUTURE_DEFAULT_CASE_IDS
    assert len(study.cases) == FUTURE_EXPECTED_CASES
    assert {item.run_case_id for item in study.cases} == {
        f"{symbol}__{logical}"
        for symbol in STUDY_SYMBOLS
        for logical in FUTURE_DEFAULT_CASE_IDS
    }
    active_calendar = study.plan.active_calendar
    for item in study.cases:
        assert pd.Timestamp(item.positions["timestamp"].min()) == study.active_start
        assert item.positions["timestamp"].tolist() == active_calendar.tolist()
        if not item.fills.empty:
            assert pd.Timestamp(item.fills["timestamp"].min()) >= study.active_start
        for row in item.fills.itertuples():
            notional_at_reference = float(row.reference_price) * float(row.quantity)
            assert row.cost / notional_at_reference == pytest.approx(
                carryover.STUDY_ONE_WAY_COST_BPS / 10_000.0, abs=1e-7
            )
        assert item.summary["visibility"] in {"public", "private"}
        assert item.summary["trade_type"] in {
            "buy_and_hold",
            "partial",
            "full_rotation",
        }

    excluded = set(EXCLUDED_CASE_IDS)
    assert not any(item.case.case_id in excluded for item in study.cases)
    assert not any(
        item.case.case_id in RETIRED_CASE_IDS for item in study.cases
    )
    assert len(study.calibration) == 8
    for row in study.calibration.values():
        assert 0.0 <= row["target"] <= 1.0
        assert abs(row["calibration_reconciliation_error"]) <= 1e-6


def test_explicit_historic_selection_keeps_the_retired_match() -> None:
    inputs = _study_inputs()
    plan = plan_study(inputs, indicator_methods=_FakeIndicatorApi())
    selection = ("BH", "TREND2", "FIXMATCH_TREND2")
    study = execute_study(plan, case_ids=selection)

    assert study.selected_case_ids == selection
    assert len(study.cases) == len(STUDY_SYMBOLS) * len(selection)
    assert {
        item.case.case_id for item in study.cases
    } == set(selection)
    match = study.case("SPY__FIXMATCH_TREND2")
    assert match.kind == "FIX"
    assert match.calibration is not None
    assert match.summary["base_case_id"] == "SPY__TREND2"
    assert match.summary["case_index"] == study_case_index(
        "SPY", "FIXMATCH_TREND2"
    )
    assert len(study.calibration) == len(STUDY_SYMBOLS)


def test_study_carryover_signals_use_only_the_prior_close(study_result) -> None:
    for item in study_result.cases:
        if item.case.case_id not in CARRYOVER_CASE_IDS:
            continue
        decisions = item.decisions
        assert not decisions.empty
        assert (decisions["signal_date"] < decisions["timestamp"]).all()
        assert decisions["timestamp"].min() == study_result.active_start


def test_line_break_warmup_requires_confirmed_lines_and_prior_signal() -> None:
    dates = pd.bdate_range("2024-01-02", periods=140)
    reference = pd.Series(100.0, index=dates, name="FLAT")
    execution = reference.iloc[120:]
    policy = WarmupPolicy(
        approved=True,
        source="synthetic",
        price_basis="adjusted close",
        start=dates[0],
        active_start=dates[120],
        approved_by="unit test",
        line_break_initialization=FIRST_REFERENCE_CLOSE_BASELINE,
    )
    with pytest.raises(CarryoverPolicyError, match="confirmed 3LB lines"):
        run_carryover_case(
            LINEBREAK_LONG_CASH, reference, execution, warmup=policy
        )
