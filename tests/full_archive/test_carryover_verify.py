"""Synthetic tests for the independent carry-over verifier.

These tests do not read production archives or run the study.  They build tiny
deterministic calendars and exercise the derivation, canonical hashes,
in-memory 7+2 reference, schema gates, bounded evidence and indicator replay
with a stubbed method registry.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from backtest_lab.full_archive import carryover_verify as cv
from backtest_lab.full_archive import native
from backtest_lab.strategies.gold_trend_research.carryover import (
    EXCLUDED_CASE_IDS,
    EXECUTION_RULE,
    FIRST_REFERENCE_CLOSE_BASELINE,
    FUTURE_DEFAULT_CASE_IDS,
    FUTURE_PUBLIC_CASE_IDS,
    PRIVATE_CASE_IDS,
    PUBLIC_CASE_IDS,
    WarmupPolicy,
    future_case_index,
    study_case_index,
)
from backtest_lab.strategies.gold_trend_research.concept_run import InputSpec


@pytest.fixture
def historic_selection() -> cv.CaseSelection:
    """Consumer fixture: the archived 9-per-asset (72-case) selection."""

    return cv.resolve_case_selection()


@pytest.fixture
def future_selection() -> cv.CaseSelection:
    """Consumer fixture: the future 8-per-asset (64-case) selection."""

    return cv.resolve_case_selection(FUTURE_DEFAULT_CASE_IDS, FUTURE_PUBLIC_CASE_IDS)


def _calendar(periods: int = 160) -> pd.DatetimeIndex:
    return pd.bdate_range("2020-01-01", periods=periods)


def _rising_close(periods: int = 160) -> pd.Series:
    """Flat 100 for 110 sessions (SMA tie), then a clean rising trend."""

    index = _calendar(periods)
    values = [100.0] * 110 + [100.0 + offset for offset in range(1, periods - 109)]
    return pd.Series(values, index=index, name="SPY")


def _input_spec(close: pd.Series | None = None, symbol: str = "SPY") -> InputSpec:
    series = (close if close is not None else _rising_close()).rename(symbol)
    index = pd.DatetimeIndex(series.index)
    prices = pd.DataFrame(
        {
            "Open": series.to_numpy(),
            "High": series.to_numpy(),
            "Low": series.to_numpy(),
            "Close": series.to_numpy(),
            "Volume": [1_000_000.0] * len(series),
        },
        index=index,
    )
    return InputSpec(
        symbol=symbol,
        source=Path("SPY.csv"),
        relative="SPY.csv",
        sha256="a" * 64,
        bytes=123,
        rows=len(series),
        columns=tuple(prices.columns),
        start=index[0],
        end=index[-1],
        calendar=index,
        close=series,
        prices=prices,
    )


def _reference() -> cv.ReferenceStudy:
    return cv.build_reference_study([_input_spec()], include_private=True)


def test_derive_common_active_start_counts_sma_tie_and_3lb():
    close = _rising_close()
    derived = cv.derive_common_active_start({"SPY": close})

    # A Close == SMA tie is still a valid SMA105 observation (direction 0 is
    # allowed); the first valid value is the 105th session.
    assert derived.common_eligibility >= close.index[104]
    assert derived.active_start > close.index[104]
    assert derived.warmup_sessions >= 105
    assert derived.per_symbol["SPY"]["first_sma_valid"] == close.index[104].strftime(
        "%Y-%m-%d"
    )
    # The common active start is the session immediately after the latest
    # eligibility date, not a hardcoded calendar date.
    position = close.index.get_loc(derived.common_eligibility)
    assert derived.active_start == close.index[position + 1]
    cross = cv.cross_check_active_start([_input_spec(close)], derived)
    assert cross["status"] == "pass"
    assert cross["active_start"] == derived.active_start.strftime("%Y-%m-%d")


def test_calendar_and_close_hashes_are_canonical():
    close = _rising_close()
    assert cv.close_series_hash(close) == cv.close_series_hash(close.copy())
    assert cv.calendar_sha256(close.index) == cv.calendar_sha256(close.index)
    changed = close.copy()
    changed.iloc[-1] = changed.iloc[-1] + 0.5
    assert cv.close_series_hash(changed) != cv.close_series_hash(close)


def test_reference_build_has_seven_public_plus_two_private_cases():
    study = _reference()
    assert len(study.cases) == 9
    assert study.active_start > study.warmup_start
    assert set(PUBLIC_CASE_IDS) <= {
        key.split("__", 1)[1] for key in study.cases
    }
    assert set(PRIVATE_CASE_IDS) <= {
        key.split("__", 1)[1] for key in study.cases
    }
    assert not {
        key.split("__", 1)[1] for key in study.cases
    } & set(EXCLUDED_CASE_IDS)

    for logical in ("SMA105_LONG", "LINEBREAK_LONG_CASH"):
        case = study.cases[f"SPY__{logical}"]
        assert not case.positions.empty
        assert case.indicator_frames

    match = study.cases["SPY__FIXMATCH_TREND2"]
    base = study.cases["SPY__TREND2"]
    assert match.fixed_target is not None
    assert match.calibration_achieved is not None
    assert match.calibration_achieved == pytest.approx(
        float(base.positions["actual_weight"].mean()), abs=1e-9
    )
    assert match.base_case_id == base.case_id


def test_resolve_case_selection_defaults_to_historic_72(historic_selection):
    assert historic_selection.case_ids == cv.HISTORIC_CASE_IDS
    assert historic_selection.cases_per_asset == 9
    assert historic_selection.public_case_ids == PUBLIC_CASE_IDS
    assert historic_selection.private_case_ids == PRIVATE_CASE_IDS
    assert historic_selection.excluded_case_ids == EXCLUDED_CASE_IDS
    assert historic_selection.forbidden_case_ids == EXCLUDED_CASE_IDS
    assert "FIXMATCH_TREND2" in historic_selection.case_ids
    assert historic_selection.case_index("QQQ", "BH") == study_case_index(
        "QQQ", "BH"
    )
    assert len(cv.STUDY_SYMBOLS) * historic_selection.cases_per_asset == 72
    assert historic_selection.universe() == cv._normalized_case_universe()

    explicit = cv.resolve_case_selection(cv.HISTORIC_CASE_IDS)
    assert explicit.case_ids == cv.HISTORIC_CASE_IDS
    assert explicit.cases_per_asset == 9
    assert explicit.forbidden_case_ids == EXCLUDED_CASE_IDS
    assert explicit.case_index("QQQ", "BH") == study_case_index("QQQ", "BH")


def test_resolve_case_selection_future_is_six_public_plus_two_private(
    future_selection,
):
    assert future_selection.case_ids == cv.FUTURE_CASE_IDS
    assert future_selection.case_ids == FUTURE_DEFAULT_CASE_IDS
    assert future_selection.cases_per_asset == 8
    assert future_selection.public_case_ids == FUTURE_PUBLIC_CASE_IDS
    assert future_selection.private_case_ids == PRIVATE_CASE_IDS
    assert "FIXMATCH_TREND2" not in future_selection.case_ids
    assert "FIXMATCH_TREND2" in future_selection.forbidden_case_ids
    assert "FIXMATCH_CONTRA2" in future_selection.case_ids
    assert future_selection.excluded_case_ids == EXCLUDED_CASE_IDS
    assert future_selection.case_index("QQQ", "BH") == future_case_index(
        "QQQ", "BH"
    )
    assert len(cv.STUDY_SYMBOLS) * future_selection.cases_per_asset == 64
    assert future_selection.universe() == {
        "cases_per_asset": 8,
        "public": list(FUTURE_PUBLIC_CASE_IDS),
        "private": list(PRIVATE_CASE_IDS),
        "excluded": list(EXCLUDED_CASE_IDS),
    }


def test_case_selection_rejects_unknown_excluded_duplicate_and_public_mismatch():
    with pytest.raises(ValueError):
        cv.resolve_case_selection(["NOPE"])
    with pytest.raises(ValueError):
        cv.resolve_case_selection(["FIX60"])
    with pytest.raises(ValueError):
        cv.resolve_case_selection(["BH", "BH"])
    with pytest.raises(ValueError):
        cv.resolve_case_selection(FUTURE_DEFAULT_CASE_IDS, PUBLIC_CASE_IDS)
    assert (
        cv.resolve_case_selection(tuple(FUTURE_DEFAULT_CASE_IDS)).case_ids
        == cv.FUTURE_CASE_IDS
    )


def test_future_reference_build_has_six_public_plus_two_private_cases():
    study = cv.build_reference_study(
        [_input_spec()],
        case_ids=FUTURE_DEFAULT_CASE_IDS,
        public_case_ids=FUTURE_PUBLIC_CASE_IDS,
    )
    assert len(study.cases) == 8
    logicals = {key.split("__", 1)[1] for key in study.cases}
    assert logicals == set(FUTURE_DEFAULT_CASE_IDS)
    assert "FIXMATCH_TREND2" not in logicals
    assert not logicals & set(EXCLUDED_CASE_IDS)
    match = study.cases["SPY__FIXMATCH_CONTRA2"]
    base = study.cases["SPY__CONTRA2"]
    assert match.fixed_target is not None
    assert match.calibration_achieved == pytest.approx(
        float(base.positions["actual_weight"].mean()), abs=1e-9
    )
    assert match.base_case_id == base.case_id


def _single_case_study(study: cv.ReferenceStudy, case_id: str) -> cv.ReferenceStudy:
    return replace(
        study,
        cases={case_id: study.cases[case_id]},
        case_order=(case_id,),
    )


def _decision_connection(reference_case: cv.ReferenceCase) -> sqlite3.Connection:
    """Build the decisions/decision_targets rows the writer contract requires."""

    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.executescript(native.RUN_DDL)
    connection.execute(
        "INSERT INTO assets(asset_pk, asset_id, asset_key, symbol, market, currency, "
        "source, source_symbol, price_basis, calendar) VALUES "
        "(1, 'US.SPY.YAHOO.ADJUSTED_OHLC', 'SPY', 'SPY', 'US', 'USD', 'yahoo', "
        "'SPY', 'adjusted_close', 'XNYS')"
    )
    connection.execute(
        "INSERT INTO cases(case_pk, case_id, label, kind, strategy_id, revision, "
        "parameters_json, start_date, end_date, currency, initial_cash, "
        "initial_performance, metric_basis) VALUES "
        "(1, ?, ?, ?, 'gold_trend_research', 'r01', '{}', '2020-01-01', "
        "'2020-12-31', 'USD', 100000.0, 100.0, 'test basis')",
        (reference_case.case_id, reference_case.label, reference_case.kind),
    )
    expected = reference_case.decisions.reset_index(drop=True)
    for position, (_, record) in enumerate(expected.iterrows(), start=1):
        details = cv._decision_details_expected(reference_case, record)
        connection.execute(
            "INSERT INTO decisions(case_pk, decision_id, timestamp, decision_type, "
            "reason, target_exposure, details_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                1,
                position,
                pd.Timestamp(record["timestamp"]).strftime("%Y-%m-%d"),
                str(record["decision_type"]),
                None,
                float(record["target_weight"]),
                json.dumps(details, sort_keys=True),
            ),
        )
        connection.execute(
            "INSERT INTO decision_targets(case_pk, decision_id, asset_pk, "
            "target_weight) VALUES (?, ?, 1, ?)",
            (1, position, float(record["target_weight"])),
        )
    return connection


def _decision_check(connection, reference_case):
    report = cv._Report()
    cv._verify_case_decisions(
        report,
        connection,
        {reference_case.case_id: {"case_pk": 1}},
        _single_case_study(_reference(), reference_case.case_id),
        max_samples=3,
    )
    return {check["check_id"]: check for check in report.result()["checks"]}


def test_case_indexes_use_the_global_approved_allocation():
    def parameters(mode: str) -> dict[str, dict[str, object]]:
        cases: dict[str, dict[str, object]] = {}
        for symbol in cv.STUDY_SYMBOLS:
            for logical in cv.STUDY_LOGICALS:
                if mode == "global":
                    index = study_case_index(symbol, logical)
                else:
                    index = cv.STUDY_LOGICALS.index(logical) + 1
                cases[f"{symbol}__{logical}"] = {
                    "parameters": {"case_index": index}
                }
        return cases

    approved = cv._Mismatch("case_parameters_opt05", 10)
    cv._verify_case_indexes(parameters("global"), cv.STUDY_SYMBOLS, approved)
    assert approved.count == 0

    per_asset = cv._Mismatch("case_parameters_opt05", 10)
    cv._verify_case_indexes(parameters("per_asset"), cv.STUDY_SYMBOLS, per_asset)
    assert per_asset.count > 0
    assert {
        "scope": "QQQ__BH",
        "field": "case_index",
        "expected": 10,
        "actual": 1,
    } in per_asset.samples


def test_future_case_indexes_use_the_eight_case_allocation(future_selection):
    def parameters(index_for) -> dict[str, dict[str, object]]:
        return {
            f"{symbol}__{logical}": {
                "parameters": {"case_index": index_for(symbol, logical)}
            }
            for symbol in cv.STUDY_SYMBOLS
            for logical in future_selection.case_ids
        }

    approved = cv._Mismatch("case_parameters_opt05", 10)
    cv._verify_case_indexes(
        parameters(future_case_index),
        cv.STUDY_SYMBOLS,
        approved,
        selection=future_selection,
    )
    assert approved.count == 0

    historic = cv._Mismatch("case_parameters_opt05", 10)
    cv._verify_case_indexes(
        parameters(study_case_index),
        cv.STUDY_SYMBOLS,
        historic,
        selection=future_selection,
    )
    assert historic.count > 0
    assert {
        "scope": "SPY__SMA105_LONG",
        "field": "case_index",
        "expected": future_case_index("SPY", "SMA105_LONG"),
        "actual": study_case_index("SPY", "SMA105_LONG"),
    } in historic.samples


def test_future_case_set_requires_eight_and_forbids_retired(future_selection):
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.executescript(native.RUN_DDL)
    connection.execute(
        "INSERT INTO assets(asset_pk, asset_id, asset_key, symbol, market, currency, "
        "source, source_symbol, price_basis, calendar) VALUES "
        "(1, 'US.SPY.YAHOO.ADJUSTED_OHLC', 'SPY', 'SPY', 'US', 'USD', 'yahoo', "
        "'SPY', 'adjusted_close', 'XNYS')"
    )

    def insert_case(pk: int, logical: str) -> None:
        case_index = (
            future_case_index("SPY", logical)
            if logical in future_selection.case_ids
            else study_case_index("SPY", logical)
        )
        connection.execute(
            "INSERT INTO cases(case_pk, case_id, label, kind, strategy_id, revision, "
            "parameters_json, start_date, end_date, currency, initial_cash, "
            "initial_performance, metric_basis) VALUES (?, ?, ?, ?, "
            "'gold_trend_research', 'r01', ?, '2020-01-01', '2020-12-31', 'USD', "
            "100000.0, 100.0, 'basis')",
            (
                pk,
                f"SPY__{logical}",
                logical,
                cv.KIND_BY_LOGICAL.get(logical, "FIX"),
                json.dumps({"case_index": case_index}),
            ),
        )

    for pk, logical in enumerate(future_selection.case_ids, start=1):
        insert_case(pk, logical)

    def checks_for_current_rows() -> dict[str, dict[str, object]]:
        report = cv._Report()
        cv._verify_case_set(
            report,
            connection,
            {"active_start": "2020-02-01", "active_end": "2020-12-31"},
            expected_symbols=("SPY",),
            reference=None,
            max_samples=3,
            selection=future_selection,
        )
        return {
            check["check_id"]: check for check in report.result()["checks"]
        }

    checks = checks_for_current_rows()
    assert checks["case_set_exact"]["status"] == "pass"
    assert checks["excluded_cases_absent"]["status"] == "pass"

    insert_case(9, "FIXMATCH_TREND2")
    checks = checks_for_current_rows()
    assert checks["case_set_exact"]["status"] == "fail"
    assert checks["excluded_cases_absent"]["status"] == "fail"
    connection.close()


def test_carryover_decision_details_require_exact_execution_metadata():
    reference_case = _reference().cases["SPY__SMA105_LONG"]
    connection = _decision_connection(reference_case)
    checks = _decision_check(connection, reference_case)
    assert checks["case_decisions_opt03"]["status"] == "pass"
    assert checks["decision_targets_opt03"]["status"] == "pass"

    row = connection.execute(
        "SELECT details_json FROM decisions WHERE decision_id=1"
    ).fetchone()
    details = json.loads(row["details_json"])

    def update(payload):
        connection.execute(
            "UPDATE decisions SET details_json=? WHERE decision_id=1",
            (json.dumps(payload, sort_keys=True),),
        )
        return _decision_check(connection, reference_case)

    # execution_date duplicates decisions.timestamp; the writer strips it and
    # the verifier must reject it if it comes back.
    duplicated = dict(details)
    duplicated["execution_date"] = pd.Timestamp(
        details["signal_date"]
    ).strftime("%Y-%m-%d")
    checks = update(duplicated)
    assert checks["case_decisions_opt03"]["status"] == "fail"
    assert any(
        sample["field"].endswith("details_duplicate")
        and sample["actual"] == duplicated["execution_date"]
        for sample in checks["case_decisions_opt03"]["actual"]["samples"]
    )

    # signal_date must stay strictly before the structured decision timestamp.
    decision_timestamp = connection.execute(
        "SELECT timestamp FROM decisions WHERE decision_id=1"
    ).fetchone()["timestamp"]
    lookahead = dict(details)
    lookahead["signal_date"] = decision_timestamp
    checks = update(lookahead)
    assert checks["case_decisions_opt03"]["status"] == "fail"
    assert any(
        sample["field"].endswith("signal_date_order")
        for sample in checks["case_decisions_opt03"]["actual"]["samples"]
    )

    wrong_rule = dict(details)
    wrong_rule["execution_rule"] = "same_close"
    checks = update(wrong_rule)
    assert checks["case_decisions_opt03"]["status"] == "fail"
    assert any(
        sample["field"].endswith("execution_rule")
        and sample["expected"] == EXECUTION_RULE
        and sample["actual"] == "same_close"
        for sample in checks["case_decisions_opt03"]["actual"]["samples"]
    )
    connection.close()


def test_calibration_match_reads_reference_case_attributes():
    study = _reference()
    match = study.cases["SPY__FIXMATCH_TREND2"]
    report = cv._Report()
    cv._verify_calibration(
        report,
        {
            match.case_id: {
                "parameters": {
                    "fixed_target": match.fixed_target,
                    "ex_post": True,
                    "base_case_id": match.base_case_id,
                }
            }
        },
        study,
        {"calibration_basis": "ex-post full-sample mean actual exposure"},
        max_samples=2,
    )
    by_id = {check["check_id"]: check for check in report.result()["checks"]}
    assert by_id["calibration_ex_post"]["status"] == "pass"


def test_metrics_json_rejects_structured_fixed_target_duplicate():
    study = _reference()
    reference_case = study.cases["SPY__BH"]
    expected = cv._reference_metrics(reference_case)
    report = cv._Report()
    cv._verify_case_metrics(
        report,
        {
            reference_case.case_id: {
                **{field: expected[field] for field in cv.CASE_CORE_METRICS},
                "metrics": {"fixed_target": None},
                "metrics_error": None,
            }
        },
        _single_case_study(study, reference_case.case_id),
        max_samples=2,
    )
    by_id = {check["check_id"]: check for check in report.result()["checks"]}
    assert by_id["case_metrics_json_opt05"]["status"] == "fail"
    assert any(
        sample["field"] == "metrics_json.duplicates"
        and "fixed_target" in sample["actual"]
        for sample in by_id["case_metrics_json_opt05"]["actual"]["samples"]
    )


def _metadata_contract(
    spec: InputSpec, selection: cv.CaseSelection
) -> tuple[dict[str, object], cv.DerivedWarmup]:
    derived = cv.derive_common_active_start({"SPY": spec.close})
    metadata: dict[str, object] = {
        "run_key": "gold_trend_research/r01/20260101-0001",
        "strategy_id": "gold_trend_research",
        "revision": "r01",
        "execution_kind": "native_carryover",
        "schema_version": 3,
        "contract_version": "2.1",
        "code_sha": "a" * 40,
        "dirty_source_hash": "b" * 64,
        "dependency_versions": {"pandas": "3.0.5"},
        "initial_settings": {"fee_rate": 0.00015, "slippage_bps": 3.5},
        "input_fingerprint": "",
        "source_basis": "frozen source snapshot",
        "price_basis": "adjusted close",
        "calendar": "XNYS",
        "timezone": "America/New_York",
        "fee_slippage_flow_timing": {
            "fees": "fee_rate",
            "slippage": "slippage_bps",
            "external_flow": "after fills",
        },
        "metric_definition": {"library": "ffn"},
        "execution_status": "completed",
        "active_start": cv._date_text(derived.active_start),
        "active_end": cv._date_text(derived.active_end),
        "warmup_start": cv._date_text(derived.warmup_start),
        "warmup_sessions": derived.warmup_sessions,
        "input_sha256": {"SPY": spec.sha256},
        "input_rows": {"SPY": spec.rows},
        "calendar_sha256": {"SPY": cv.calendar_sha256(spec.calendar)},
        "source_run_key": "gold_trend_research/r01/20261129-0005",
        "source_manifest_sha256": "c" * 64,
        "source_snapshot_tree_sha256": "d" * 64,
        "code_files_sha256": {"carryover.py": "e" * 64},
        "one_way_cost_bps": 5.0,
        "calibration_basis": "ex-post full-sample mean actual exposure",
        "case_universe": selection.universe(),
    }
    metadata["input_fingerprint"] = cv.recompute_input_fingerprint(metadata)
    return metadata, derived


def _verify_metadata_contract(
    metadata: dict[str, object],
    derived: cv.DerivedWarmup,
    spec: InputSpec,
    selection: cv.CaseSelection,
) -> dict[str, dict[str, object]]:
    report = cv._Report()
    cv._verify_metadata(
        report,
        metadata,
        derived=derived,
        inputs=[spec],
        max_samples=5,
        selection=selection,
    )
    return {check["check_id"]: check for check in report.result()["checks"]}


def test_metadata_replay_payload_round_trips(historic_selection):
    spec = _input_spec()
    metadata, derived = _metadata_contract(spec, historic_selection)
    assert metadata["input_fingerprint"] == cv.recompute_input_fingerprint(metadata)
    by_id = _verify_metadata_contract(metadata, derived, spec, historic_selection)
    assert by_id["run_metadata_required"]["status"] == "pass"
    assert by_id["run_metadata_values"]["status"] == "pass"
    assert (
        by_id["run_metadata_values"]["expected"]["case_universe"]
        == historic_selection.universe()
    )


def test_metadata_replay_payload_round_trips_for_future_selection(future_selection):
    spec = _input_spec()
    metadata, derived = _metadata_contract(spec, future_selection)
    assert metadata["case_universe"] == future_selection.universe()
    assert metadata["case_universe"]["cases_per_asset"] == 8
    assert metadata["case_universe"]["public"] == list(FUTURE_PUBLIC_CASE_IDS)
    assert metadata["input_fingerprint"] == cv.recompute_input_fingerprint(metadata)
    by_id = _verify_metadata_contract(metadata, derived, spec, future_selection)
    assert by_id["run_metadata_values"]["status"] == "pass"
    assert (
        by_id["run_metadata_values"]["expected"]["case_universe"]
        == future_selection.universe()
    )


def test_schema_gate_accepts_v3_and_rejects_views_or_legacy_tables():
    connection = sqlite3.connect(":memory:")
    connection.executescript(native.RUN_DDL)
    report = cv._Report()
    cv._verify_schema(report, connection, max_samples=5)
    by_id = {check["check_id"]: check for check in report.result()["checks"]}
    assert by_id["zero_views"]["status"] == "pass"
    assert by_id["required_tables"]["status"] == "pass"
    assert by_id["integer_identity_opt01"]["status"] == "pass"
    assert by_id["no_legacy_schema"]["status"] == "pass"

    connection.execute("CREATE VIEW legacy_view AS SELECT 1")
    connection.execute("CREATE TABLE position_weights(x INTEGER)")
    report = cv._Report()
    cv._verify_schema(report, connection, max_samples=5)
    by_id = {check["check_id"]: check for check in report.result()["checks"]}
    assert by_id["zero_views"]["status"] == "fail"
    assert by_id["no_legacy_schema"]["status"] == "fail"
    connection.close()


def test_mismatch_evidence_is_bounded():
    mismatch = cv._Mismatch("bounded", limit=2)
    for index in range(6):
        mismatch.add("scope", f"field{index}", 1.0, 2.0)
    assert mismatch.count == 6
    assert len(mismatch.samples) == 2
    report = cv._Report()
    mismatch.finish(report, expected={"x": 1.0}, evidence="bounded")
    check = report.result()["checks"][0]
    assert check["status"] == "fail"
    assert len(check["actual"]["samples"]) == 2


def test_case_metrics_mismatch_is_reported_with_bounded_samples():
    study = _reference()
    reference_case = study.cases["SPY__BH"]
    expected = cv._reference_metrics(reference_case)
    cases = {
        reference_case.case_id: {
            **{field: expected[field] for field in cv.CASE_CORE_METRICS},
            "total_return": expected["total_return"] + 1e-6,
            "metrics": {},
            "metrics_error": None,
        }
    }
    report = cv._Report()
    cv._verify_case_metrics(
        report,
        cases,
        cv.ReferenceStudy(
            active_start=study.active_start,
            active_end=study.active_end,
            warmup_start=study.warmup_start,
            warmup_sessions=study.warmup_sessions,
            common_eligibility=study.common_eligibility,
            inputs=study.inputs,
            cases={reference_case.case_id: reference_case},
            case_order=(reference_case.case_id,),
        ),
        max_samples=2,
    )
    by_id = {check["check_id"]: check for check in report.result()["checks"]}
    assert by_id["case_metrics"]["status"] == "fail"
    assert len(by_id["case_metrics"]["actual"]["samples"]) <= 2


def test_indicator_metadata_replay_with_stub_registry(monkeypatch):
    study = _reference()
    spec = study.inputs["SPY"]

    def fingerprint(**kwargs):
        return cv.sha256_text(cv.canonical_json(kwargs))

    class StubMethods:
        @staticmethod
        def series_fingerprint(**kwargs):
            return fingerprint(**kwargs)

        @staticmethod
        def parse_algorithm_version(value):
            version, _separator, rest = str(value).partition("|code:")
            code, _separator, deps = rest.partition("|deps:")
            return version, code, deps

        @staticmethod
        def replay_indicator_series(row, closes, *, expected_frame=None, code_sha=None, dependency_versions=None):
            return expected_frame

    def fake_reader(connection):
        rows = []
        for indicator, case_id in (
            ("sma105", "SPY__SMA105_LONG"),
            ("line_break_3", "SPY__LINEBREAK_LONG_CASH"),
        ):
            payload = {
                "indicator_name": indicator,
                "asset_id": "US.SPY.YAHOO.ADJUSTED_OHLC",
                "input_hash": cv.close_series_hash(spec.close),
                "price_basis": "yahoo_auto_adjusted_ohlc",
                "parameters": {"days": 105} if indicator == "sma105" else {"lines": 3},
                "algorithm_version": "v1|code:" + "a" * 64 + "|deps:" + "b" * 64,
                "warmup_start": study.warmup_start.strftime("%Y-%m-%d"),
                "calculation_start": study.active_start.strftime("%Y-%m-%d"),
                "calculation_end": study.active_end.strftime("%Y-%m-%d"),
            }
            rows.append(
                {
                    "fingerprint": fingerprint(**payload),
                    "symbol": "SPY",
                    "case_ids": [case_id],
                    **payload,
                }
            )
        return rows

    monkeypatch.setattr(cv, "_indicator_module", lambda: StubMethods)
    monkeypatch.setattr(cv, "_read_indicator_series", fake_reader)
    connection = sqlite3.connect(":memory:")
    connection.execute(
        "CREATE TABLE indicator_series (fingerprint TEXT, asset_pk INTEGER)"
    )
    connection.execute(
        "CREATE TABLE case_indicator_series (case_pk INTEGER, series_pk INTEGER)"
    )
    report = cv._Report()
    cv._verify_indicator_metadata(
        report,
        connection,
        {},
        study,
        require_metadata=True,
        replay=StubMethods.replay_indicator_series,
        max_samples=5,
    )
    by_id = {check["check_id"]: check for check in report.result()["checks"]}
    assert by_id["indicator_metadata_present"]["status"] == "pass"
    assert by_id["opt07_fingerprint_fixture"]["status"] == "pass"
    assert by_id["indicator_rows_opt07"]["status"] == "pass"
    assert by_id["indicator_replay"]["status"] == "pass"
    assert by_id["indicator_links_opt07"]["status"] == "pass"
    connection.close()


def test_verify_reports_missing_canonical_tables_with_stale_audit(tmp_path: Path):
    db_path = tmp_path / "research.sqlite"
    sqlite3.connect(db_path).close()
    source = tmp_path / "source"
    (source / "source_snapshot").mkdir(parents=True)
    spec = _input_spec()
    result = cv.verify(
        db_path,
        source_run_dir=source,
        inputs=[spec],
        build_reference=False,
        expect_cases=cv.STUDY_CASES_PER_ASSET,
        require_indicator_metadata=False,
    )
    assert result["status"] == "fail"
    assert result["stale_path_audit"]
    assert result["stale_path_audit"]["status"] == "not_applicable"
    checks = {check["check_id"]: check for check in result["checks"]}
    assert checks["required_tables"]["status"] == "fail"
    assert checks["case_set_exact"]["status"] == "not_applicable"
    assert result["derived"]["warmup_sessions"] >= 105


def test_verify_accepts_future_selection_and_rejects_public_mismatch(tmp_path: Path):
    db_path = tmp_path / "research.sqlite"
    sqlite3.connect(db_path).close()
    source = tmp_path / "source"
    (source / "source_snapshot").mkdir(parents=True)
    result = cv.verify(
        db_path,
        source_run_dir=source,
        inputs=[_input_spec()],
        build_reference=False,
        expect_cases=8,
        case_ids=FUTURE_DEFAULT_CASE_IDS,
        public_case_ids=FUTURE_PUBLIC_CASE_IDS,
        require_indicator_metadata=False,
    )
    assert result["status"] == "fail"
    checks = {check["check_id"]: check for check in result["checks"]}
    assert checks["required_tables"]["status"] == "fail"
    assert checks["case_set_exact"]["status"] == "not_applicable"

    with pytest.raises(ValueError):
        cv.verify(
            db_path,
            source_run_dir=source,
            inputs=[_input_spec()],
            build_reference=False,
            case_ids=FUTURE_DEFAULT_CASE_IDS,
            public_case_ids=PUBLIC_CASE_IDS,
        )


def test_source_snapshot_audit_rejects_extra_file(tmp_path: Path):
    snapshot = tmp_path / "source_snapshot"
    snapshot.mkdir()
    csv = snapshot / "SPY.csv"
    csv.write_text("timestamp,Close\n2020-01-01,100\n", encoding="utf-8")
    import hashlib

    digest = hashlib.sha256(csv.read_bytes()).hexdigest()
    manifest = {
        "source_snapshot": {
            "files": [{"path": "SPY.csv", "sha256": digest, "bytes": csv.stat().st_size}]
        }
    }
    (tmp_path / "manifest.json").write_text(
        __import__("json").dumps(manifest), encoding="utf-8"
    )
    assert cv.verify_source_snapshot(tmp_path)["ok"] is True
    (snapshot / "extra.csv").write_text("x", encoding="utf-8")
    assert cv.verify_source_snapshot(tmp_path)["ok"] is False
