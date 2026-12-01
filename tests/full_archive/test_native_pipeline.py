"""Focused unit tests for the native Baseline v2.1 pipeline (no real run)."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from backtest_lab.full_archive import native_pipeline
from backtest_lab.strategies.gold_trend_research import carryover


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_source(tmp_path: Path) -> Path:
    run_dir = tmp_path / "runs" / "gold_trend_research" / "r01" / "20261129-0005"
    snapshot = run_dir / "source_snapshot"
    snapshot.mkdir(parents=True)
    file_rows = []
    inputs = []
    for symbol in ("SPY", "QQQ", "EWJ", "EWY", "EEM", "GLD", "SLV", "USO"):
        path = snapshot / f"{symbol}.csv"
        path.write_text(
            "timestamp,Open,High,Low,Close,Volume\n"
            f"2020-01-02,1.0,1.0,1.0,1.0,{len(symbol)}\n",
            encoding="utf-8",
        )
        digest = _sha256_bytes(path.read_bytes())
        file_rows.append({"path": path.name, "sha256": digest, "bytes": path.stat().st_size})
        inputs.append(
            {
                "symbol": symbol,
                "sha256": digest,
                "rows": 1,
                "calendar_sha256": "calendar",
            }
        )
    provenance = snapshot / "provenance.json"
    provenance.write_text("{}", encoding="utf-8")
    provenance_digest = _sha256_bytes(provenance.read_bytes())
    file_rows.append(
        {
            "path": "provenance.json",
            "sha256": provenance_digest,
            "bytes": provenance.stat().st_size,
        }
    )
    manifest = {
        "strategy_id": "gold_trend_research",
        "revision": "r01",
        "run_id": "20261129-0005",
        "source_snapshot": {"files": file_rows},
        "inputs": inputs,
        "source_metadata": [
            {"path": "provenance.json", "sha256": provenance_digest, "parsed": True}
        ],
        "config": {},
        "counts": {},
    }
    (run_dir / "manifest.json").write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    return run_dir


def test_source_snapshot_hashes_and_tamper_detection(tmp_path: Path) -> None:
    run_dir = _write_source(tmp_path)
    lineage = native_pipeline.verify_source_snapshot(run_dir)
    assert lineage["snapshot_file_count"] == 9
    assert len(lineage["input_sha256"]) == 8
    assert len(lineage["snapshot_tree_sha256"]) == 64

    (run_dir / "source_snapshot" / "SPY.csv").write_text("tampered", encoding="utf-8")
    with pytest.raises(native_pipeline.NativePipelineBuildError):
        native_pipeline.verify_source_snapshot(run_dir)


def test_snapshot_tree_checksum_is_sorted_and_deterministic() -> None:
    entries = [("b.csv", "22"), ("a.csv", "11")]
    assert native_pipeline.snapshot_tree_checksum(entries) == (
        native_pipeline.snapshot_tree_checksum(list(reversed(entries)))
    )


def test_allocate_run_id_counts_local_staging_and_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "runs"
    root.mkdir()
    for name in (
        "20261129-0001",
        ".20261129-0006.staging",
        ".20261129-0007.staging-r3",
    ):
        (root / name).mkdir()
    monkeypatch.setattr(
        native_pipeline,
        "remote_run_ids",
        lambda *args, **kwargs: {"20261129-0002"},
    )
    allocated = native_pipeline.allocate_run_id(
        run_root=root,
        repo_root=tmp_path,
        today=datetime(2026, 11, 29),
    )
    assert allocated == "20261129-0008"

    with pytest.raises(native_pipeline.NativePipelineConflictError):
        native_pipeline.allocate_run_id(
            requested="20261129-0007",
            run_root=root,
            repo_root=tmp_path,
        )


def test_allocate_run_id_resets_serial_on_new_execution_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "runs"
    root.mkdir()
    (root / "20261129-0008").mkdir()
    (root / ".20261129-0007.staging").mkdir()
    monkeypatch.setattr(
        native_pipeline,
        "remote_run_ids",
        lambda *args, **kwargs: {"20261129-0002"},
    )
    assert (
        native_pipeline.allocate_run_id(
            run_root=root,
            repo_root=tmp_path,
            today=datetime(2026, 11, 30),
        )
        == "20261130-0001"
    )


def test_allocate_run_id_checks_local_staging_and_remote_collisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "runs"
    root.mkdir()
    (root / "20261130-0003").mkdir()
    (root / ".20261130-0002.staging").mkdir()
    monkeypatch.setattr(
        native_pipeline,
        "remote_run_ids",
        lambda *args, **kwargs: {"20261130-0001"},
    )
    assert (
        native_pipeline.allocate_run_id(
            run_root=root,
            repo_root=tmp_path,
            today=datetime(2026, 11, 30),
        )
        == "20261130-0004"
    )


def test_case_definition_keeps_only_non_derived_metadata() -> None:
    class Strategy:
        target = 0.37

    match = native_pipeline._case_definition(
        "SPY__FIXMATCH_TREND2", "SPY", "FIX", Strategy()
    )
    match_params = match["case"]["parameters_json"]
    assert match_params == {"case_index": 7, "fixed_target": 0.37}
    for duplicate in (
        "case_label",
        "asset_label",
        "base_case_id",
        "match_for",
        "is_calibrated_match",
        "ex_post_full_sample_match",
        "desired_exposure",
        "calibration_target",
    ):
        assert duplicate not in match_params
    assert "kind" not in match_params
    assert "case_id" not in match_params
    assert match["benchmarks"] == [
        {
            "case_id": "SPY__TREND2",
            "benchmark_case_id": "SPY__FIXMATCH_TREND2",
            "benchmark_type": "matched_exposure",
            "is_ex_post": 1,
        },
        {
            "case_id": "SPY__FIXMATCH_TREND2",
            "benchmark_case_id": "SPY__BH",
            "benchmark_type": "buy_and_hold",
            "is_ex_post": 0,
        },
    ]

    trend = native_pipeline._case_definition(
        "SPY__TREND2", "SPY", "TREND2", Strategy()
    )
    trend_params = trend["case"]["parameters_json"]
    assert trend_params["k_up"] == 2.0
    assert trend_params["k_down"] == 2.0
    assert trend_params["initial_target"] == 0.6
    assert trend_params["case_index"] == 4
    assert "desired_exposure" not in trend_params
    assert "case_label" not in trend_params
    assert trend["benchmarks"] == [
        {
            "case_id": "SPY__TREND2",
            "benchmark_case_id": "SPY__BH",
            "benchmark_type": "buy_and_hold",
            "is_ex_post": 0,
        }
    ]

    bh = native_pipeline._case_definition("SPY__BH", "SPY", "BH", Strategy())
    assert bh["benchmarks"] == []
    for edge in [*match["benchmarks"], *trend["benchmarks"]]:
        assert edge["case_id"] != edge["benchmark_case_id"]


def _fabricated_facts() -> dict[str, object]:
    return {
        "tables": list(native_pipeline.REQUIRED_TABLES),
        "views": [],
        "counts": {
            "assets": 8,
            "cases": 72,
            "case_assets": 72,
            "input_prices": 40032,
            "case_state": 360360,
            "asset_holdings": 200000,
            "decisions": 15304,
            "fills": 14314,
            "case_benchmarks": 88,
            "source_files": 10,
        },
        "holdings_columns": [
            "case_pk",
            "timestamp",
            "asset_pk",
            "quantity",
            "market_value",
            "actual_weight",
            "valuation_price_override",
        ],
        "state_columns": [
            "case_pk",
            "timestamp",
            "is_prestart",
            "nav",
            "cash",
            "performance_index",
            "external_flow",
            "actual_exposure",
            "target_exposure",
        ],
        "cases_columns": ["case_pk", "case_id"],
        "integrity_check": ["ok"],
        "foreign_key_violations": 0,
        "user_version": 3,
        "prestart_rows": 72,
        "prestart_bad_cases": 0,
        "prestart_with_target": 0,
        "nav_accounting_bad_rows": 0,
        "holding_weight_bad_rows": 0,
        "holdings_zero_rows": 0,
        "valuation_override_rows": 0,
        "valuation_override_equal_rows": 0,
        "holdings_valuation_bad_rows": 0,
        "fill_cost_bad_rows": 0,
        "nonpositive_state_rows": 0,
        "metadata_missing_keys": 0,
        "state_duplicate_timestamps": 0,
        "non_integer_key_rows": 0,
        "metadata_schema_version": "3",
        "metadata_contract_version": '"2.1"',
        "bytes": 1,
        "sha256": "0" * 64,
    }


def test_database_checks_enforce_sparse_v3_holdings() -> None:
    expected = {
        "assets": 8,
        "cases": 72,
        "case_assets": 72,
        "input_prices": 40032,
        "case_state": 360360,
        "source_files": 10,
        "asset_holdings_max": 360288,
        "decisions": 15304,
        "fills": 14314,
        "case_benchmarks": 88,
    }
    checks = native_pipeline._database_checks(
        _fabricated_facts(), expected, fingerprint="fingerprint"
    )
    assert native_pipeline._failed(checks) == []

    dense = _fabricated_facts()
    dense["holdings_columns"] = [
        "case_pk",
        "timestamp",
        "asset_pk",
        "quantity",
        "market_value",
        "actual_weight",
        "valuation_price",
        "target_weight",
    ]
    dense["holdings_zero_rows"] = 1
    failed = native_pipeline._failed(
        native_pipeline._database_checks(
            dense, expected, fingerprint="fingerprint"
        )
    )
    assert "database:holdings_columns" in failed
    assert "database:holdings_zero" in failed


def _write_export(research_dir: Path) -> None:
    research_dir.mkdir()
    (research_dir / "summary.csv").write_text("case_id\nSPY__BH\n", encoding="utf-8")
    for name in (
        "comparison.csv",
        "annual.csv",
        "regime.csv",
        "underperformance_periods.csv",
    ):
        (research_dir / name).write_text("case_id\nSPY__BH\n", encoding="utf-8")


def test_export_requires_exact_published_set(tmp_path: Path) -> None:
    research = tmp_path / "research"
    _write_export(research)
    _, checks = native_pipeline._validate_export(research, expected_cases=1)
    assert native_pipeline._failed(checks) == []

    (research / "segments.csv").write_text("case_id\nSPY__BH\n", encoding="utf-8")
    _, checks = native_pipeline._validate_export(research, expected_cases=1)
    assert "export:published_set" in native_pipeline._failed(checks)


def test_staging_never_overwrites_an_unmarked_directory(tmp_path: Path) -> None:
    base = tmp_path / ".20261129-0008.native-staging"
    base.mkdir()
    (base / "keep.txt").write_text("preserve", encoding="utf-8")
    chosen, state = native_pipeline._prepare_staging(
        tmp_path, run_id="20261129-0008", fingerprint="f"
    )
    assert state is None
    assert chosen != base
    assert (base / "keep.txt").read_text(encoding="utf-8") == "preserve"


def test_case_metrics_omits_parameter_duplicates() -> None:
    for case_id, fixed_target in (
        ("SPY__FIXMATCH_TREND2", 0.37),
        ("SPY__TREND2", None),
    ):
        metrics = native_pipeline._case_metrics(
            {
                "case_id": case_id,
                "fixed_target": fixed_target,
                "calibration_target": fixed_target,
                "calibration_achieved": 0.36,
                "sortino": 0.7,
            }
        )
        assert "fixed_target" not in metrics
        assert "calibration_target" not in metrics
        assert metrics["calibration_achieved"] == 0.36
        assert metrics["sortino"] == 0.7


def test_reverify_resolves_existing_archive_without_writes(tmp_path: Path) -> None:
    root = tmp_path / ".20261130-0001.native-staging"
    root.mkdir()
    db = root / "research.sqlite"
    db.write_bytes(b"candidate")
    resolved_root, resolved_db = native_pipeline._resolve_archive_root(root)
    assert resolved_root == root
    assert resolved_db == db
    assert db.read_bytes() == b"candidate"


def test_candidate_catalog_reuses_existing_dimensions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    from backtest_lab.full_archive import catalog

    catalog_path = tmp_path / "catalog.sqlite"
    catalog.initialize_catalog(catalog_path)
    connection = sqlite3.connect(catalog_path)
    connection.execute(
        "INSERT INTO strategies(strategy_id,name,description) VALUES (?,?,?)",
        ("gold_trend_research", "Legacy Authoritative Name", "legacy description"),
    )
    connection.execute(
        "INSERT INTO strategy_revisions(strategy_id,revision,spec_path,purpose) "
        "VALUES (?,?,?,?)",
        ("gold_trend_research", "r01", "doc/legacy-spec.md", "legacy purpose"),
    )
    connection.commit()
    connection.close()

    payload = {
        "run": {
            "run_key": "gold_trend_research/r01/20261130-0001",
            "strategy_id": "gold_trend_research",
            "revision": "r01",
            "run_id": "20261130-0001",
            "profile": "FULL",
            "status": "staging",
            "purpose": "candidate",
            "execution_kind": "native_rerun_frozen_snapshot",
            "parent_run_key": None,
            "start_date": "2007-01-03",
            "end_date": "2026-11-20",
            "git_sha": "a" * 40,
            "input_hash": "b" * 64,
            "schema_version": 3,
            "archive_path": str(tmp_path / "candidate.sqlite"),
            "manifest_hash": "c" * 64,
            "settings_json": {},
            "registration_kind": "native",
        },
        "cases": [],
        "case_assets": [],
        "artifacts": [],
    }
    monkeypatch.setattr(
        native_pipeline,
        "candidate_catalog_payload",
        lambda _bundle: payload,
    )
    native_pipeline.register_candidate_catalog(
        tmp_path / "candidate-bundle", catalog_path
    )

    connection = sqlite3.connect(catalog_path)
    try:
        assert connection.execute(
            "SELECT name,description FROM strategies WHERE strategy_id=?",
            ("gold_trend_research",),
        ).fetchone() == ("Legacy Authoritative Name", "legacy description")
        assert connection.execute(
            "SELECT spec_path,purpose FROM strategy_revisions "
            "WHERE strategy_id=? AND revision=?",
            ("gold_trend_research", "r01"),
        ).fetchone() == ("doc/legacy-spec.md", "legacy purpose")
        status, parent_run_pk = connection.execute(
            "SELECT status,parent_run_pk FROM runs WHERE run_key=?",
            ("gold_trend_research/r01/20261130-0001",),
        ).fetchone()
        assert status == "staging"
        assert parent_run_pk is None
    finally:
        connection.close()


def test_refresh_candidate_catalog_settings_removes_blocker_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    from backtest_lab.full_archive import catalog

    catalog_path = tmp_path / "catalog.sqlite"
    catalog.initialize_catalog(catalog_path)
    classification = native_pipeline.source_run_classification()
    assert classification["run_key"] == "gold_trend_research/r01/20261129-0005"
    assert classification["profile"] == "LITE"
    assert classification["registration_kind"] == "legacy_summary"
    assert classification["status"] == "unknown"
    assert classification["schema_version"] is None

    new_settings = {
        "initial_settings": {"start_date": "2007-01-03"},
        "source_lineage": {"source_run_key": None},
        "candidate_bundle": {
            "bundle_dir": str(tmp_path / "candidate-bundle"),
            "manifest_sha256": "d" * 64,
            "verification_path": str(tmp_path / "verification.json"),
        },
        "source_run_classification": classification,
    }
    old_settings = dict(new_settings)
    old_settings["legacy_0005_profile_blocker"] = (
        "0005 legacy summary profile blocker remains"
    )
    base_run = {
        "run_key": "gold_trend_research/r01/20261130-0001",
        "strategy_id": "gold_trend_research",
        "revision": "r01",
        "run_id": "20261130-0001",
        "profile": "FULL",
        "status": "staging",
        "purpose": "candidate",
        "execution_kind": "native_rerun_frozen_snapshot",
        "parent_run_key": None,
        "start_date": "2007-01-03",
        "end_date": "2026-11-20",
        "git_sha": "a" * 40,
        "input_hash": "b" * 64,
        "schema_version": 3,
        "archive_path": str(tmp_path / "candidate.sqlite"),
        "manifest_hash": "c" * 64,
        "registration_kind": "native",
    }

    def payload(settings: dict[str, object]) -> dict[str, object]:
        return {
            "run": {**base_run, "settings_json": settings},
            "cases": [],
            "case_assets": [],
            "artifacts": [],
        }

    monkeypatch.setattr(
        native_pipeline,
        "candidate_catalog_payload",
        lambda _bundle: payload(old_settings),
    )
    native_pipeline.register_candidate_catalog(
        tmp_path / "candidate-bundle", catalog_path
    )
    connection = sqlite3.connect(catalog_path)
    try:
        before_pk = connection.execute(
            "SELECT run_pk FROM runs WHERE run_key=?",
            (base_run["run_key"],),
        ).fetchone()[0]
        assert connection.execute(
            "SELECT settings_json FROM runs WHERE run_key=?",
            (base_run["run_key"],),
        ).fetchone()[0].find("legacy_0005_profile_blocker") >= 0
    finally:
        connection.close()

    monkeypatch.setattr(
        native_pipeline,
        "candidate_catalog_payload",
        lambda _bundle: payload(new_settings),
    )
    first = native_pipeline.refresh_candidate_catalog_settings(
        tmp_path / "candidate-bundle", catalog_path
    )
    assert first["changed"] is True
    assert first["blocker_removed"] is True
    assert first["run_pk"] == before_pk
    assert first["preserved_counts"] == {
        "cases": 0,
        "case_assets": 0,
        "artifacts": 0,
    }
    assert first["source_run_classification"] == classification

    connection = sqlite3.connect(catalog_path)
    try:
        stored = json.loads(
            connection.execute(
                "SELECT settings_json FROM runs WHERE run_key=?",
                (base_run["run_key"],),
            ).fetchone()[0]
        )
        assert "legacy_0005_profile_blocker" not in stored
        assert stored["source_run_classification"] == classification
        assert connection.execute(
            "SELECT run_pk,profile,status,registration_kind,schema_version "
            "FROM runs WHERE run_key=?",
            (base_run["run_key"],),
        ).fetchone() == (before_pk, "FULL", "staging", "native", 3)
    finally:
        connection.close()

    second = native_pipeline.refresh_candidate_catalog_settings(
        tmp_path / "candidate-bundle", catalog_path
    )
    assert second["changed"] is False
    assert second["blocker_removed"] is False
    assert second["settings_sha256"] == first["settings_sha256"]

    registration = native_pipeline.register_candidate_catalog(
        tmp_path / "candidate-bundle", catalog_path
    )
    assert registration.noop
    connection = sqlite3.connect(catalog_path)
    try:
        assert connection.execute(
            "SELECT COUNT(*) FROM runs WHERE run_key=?",
            (base_run["run_key"],),
        ).fetchone()[0] == 1
    finally:
        connection.close()


def test_candidate_bundle_requires_passed_evidence(tmp_path: Path) -> None:
    root = tmp_path / ".20261130-0001.native-staging"
    root.mkdir()
    (root / "research.sqlite").write_bytes(b"candidate")
    evidence = root / "reverify-test.json"
    evidence.write_text(
        json.dumps({"status": "fail", "failed": ["x"], "candidate": {}}),
        encoding="utf-8",
    )
    with pytest.raises(native_pipeline.NativePipelineVerificationError):
        native_pipeline.bundle_reverified_candidate(
            root, evidence_path=evidence
        )
    assert native_pipeline._default_candidate_bundle_dir(root).name == (
        ".20261130-0001.native-candidate"
    )


def test_promotion_refuses_existing_final_directory(tmp_path: Path) -> None:
    staging = tmp_path / ".20261129-0008.native-staging"
    staging.mkdir()
    final = tmp_path / "20261129-0008"
    final.mkdir()
    with pytest.raises(native_pipeline.NativePipelineConflictError):
        native_pipeline._finalize_archive(staging, final, {"status": "verified_for_promotion"})


def test_local_finalize_is_not_publication(tmp_path: Path) -> None:
    staging = tmp_path / ".20261130-0001.native-staging"
    staging.mkdir()
    final = tmp_path / "20261130-0001"
    native_pipeline._finalize_archive(
        staging, final, {"status": "verified_for_promotion"}
    )
    marker = json.loads((final / "staging.json").read_text(encoding="utf-8"))
    assert marker["status"] == "completed"
    assert marker["archived"] is True
    assert marker["published"] is False
    assert marker["official"] is False
    assert marker["publication"]["status"] == "withheld"


def test_external_verification_requires_opt_stale_gate() -> None:
    _, checks = native_pipeline._normalise_external_verification(
        {"status": "pass", "checks": []}
    )
    failed = native_pipeline._failed(checks)
    assert "native_verify:opt_gate" in failed
    assert "native_verify:overall" in failed


# ---------------------------------------------------------------------------
# Approved C-run pipeline helpers (synthetic, no real run)
# ---------------------------------------------------------------------------


def _carryover_plan():
    from backtest_lab.strategies.multi_asset_weekly_sma.line_break import (
        daily_line_break_signals,
    )
    from backtest_lab.strategies.multi_asset_weekly_sma.r01 import daily_sma_signals

    dates = pd.bdate_range("2024-01-02", periods=140)
    inputs = []
    for position, symbol in enumerate(carryover.STUDY_SYMBOLS):
        values = (
            100.0
            + 8.0 * np.sin(np.arange(len(dates)) / 4.0 + position * 0.5)
            + np.linspace(0.0, 12.0, len(dates))
        )
        close = pd.Series(values, index=dates, name=symbol)
        inputs.append(
            carryover.CarryoverInput(
                symbol=symbol,
                close=close,
                calendar=dates,
                sha256=f"{position + 1:02d}" * 32,
                rows=len(dates),
            )
        )
    frames = [
        (
            daily_sma_signals(spec.close, carryover.SMA_DAYS),
            daily_line_break_signals(
                spec.close, carryover.DEFAULT_REVERSAL_LINES
            ),
        )
        for spec in inputs
    ]
    start = None
    for position in range(1, len(dates)):
        prior = dates[position - 1]
        if all(
            pd.notna(sma.loc[prior, "sma105"])
            and int(line_break.loc[prior, "confirmed_lines"]) >= 3
            and int(line_break.loc[prior, "direction"]) != 0
            for sma, line_break in frames
        ):
            start = dates[position]
            break
    assert start is not None
    return carryover.plan_study(inputs, common_start=start)


def test_carryover_fingerprint_matches_the_verifier_payload() -> None:
    plan = _carryover_plan()
    lineage = {
        "source_run_key": "gold_trend_research/r01/20261129-0005",
        "source_manifest_sha256": "a" * 64,
        "snapshot_tree_sha256": "b" * 64,
    }
    specs = [
        SimpleNamespace(
            symbol=spec.symbol,
            sha256=spec.sha256,
            rows=spec.rows,
            calendar=spec.calendar,
        )
        for spec in plan.inputs
    ]
    code_hashes = {"src/x.py": {"present": True, "sha256": "c" * 64, "bytes": 1}}
    dependency_versions = {"python": "3.12", "pandas": "3.0.5"}
    fingerprint = native_pipeline._carryover_fingerprint(
        lineage, specs, code_hashes, plan, dependency_versions
    )
    input_sha256, input_rows, calendar_sha256 = (
        native_pipeline._carryover_input_maps(specs)
    )
    payload = {
        "strategy_id": native_pipeline.STRATEGY_ID,
        "revision": native_pipeline.REVISION,
        "active_start": plan.active_start.date().isoformat(),
        "active_end": plan.active_end.date().isoformat(),
        "warmup_start": plan.warmup.start_date.date().isoformat(),
        "warmup_sessions": int(plan.common.warmup_sessions),
        "case_universe": native_pipeline._carryover_case_universe(),
        "input_sha256": dict(sorted(input_sha256.items())),
        "input_rows": dict(sorted(input_rows.items())),
        "calendar_sha256": dict(sorted(calendar_sha256.items())),
        "source_run_key": lineage["source_run_key"],
        "source_manifest_sha256": lineage["source_manifest_sha256"],
        "source_snapshot_tree_sha256": lineage["snapshot_tree_sha256"],
        "code_files_sha256": code_hashes,
        "dependency_versions": dependency_versions,
        "initial_settings": native_pipeline._carryover_initial_settings(plan),
    }
    expected = native_pipeline._sha256_text(
        native_pipeline._canonical_json(payload)
    )
    assert fingerprint == expected
    assert len(fingerprint) == 64

    future_fingerprint = native_pipeline._carryover_fingerprint(
        lineage,
        specs,
        code_hashes,
        plan,
        dependency_versions,
        case_ids=carryover.FUTURE_DEFAULT_CASE_IDS,
    )
    future_payload = {
        **payload,
        "case_universe": native_pipeline._carryover_case_universe(
            carryover.FUTURE_DEFAULT_CASE_IDS
        ),
        "initial_settings": native_pipeline._carryover_initial_settings(
            plan, carryover.FUTURE_DEFAULT_CASE_IDS
        ),
    }
    assert future_fingerprint == native_pipeline._sha256_text(
        native_pipeline._canonical_json(future_payload)
    )
    assert future_fingerprint != fingerprint

    moved = native_pipeline._canonical_json(
        {**payload, "active_start": "2099-01-02"}
    )
    assert native_pipeline._sha256_text(moved) != fingerprint


def test_carryover_case_definition_keeps_universe_and_benchmarks() -> None:
    plan = _carryover_plan()
    strategy = SimpleNamespace()

    sma = native_pipeline._carryover_case_definition(
        "SPY__SMA105_LONG",
        carryover.case_definition("SMA105_LONG"),
        "SPY",
        "SMA105",
        strategy,
        plan,
    )
    assert sma["case"]["parameters_json"]["visibility"] == "public"
    assert sma["case"]["parameters_json"]["trade_type"] == "full_rotation"
    assert sma["case"]["parameters_json"]["sma_days"] == carryover.SMA_DAYS
    assert sma["case"]["start_date"] == plan.active_start.date().isoformat()
    assert {item["role"] for item in sma["case_assets"]} == {"trade", "signal"}
    assert sma["benchmarks"] == [
        {
            "case_id": "SPY__SMA105_LONG",
            "benchmark_case_id": "SPY__BH",
            "benchmark_type": "buy_and_hold",
            "is_ex_post": 0,
        }
    ]

    line_break = native_pipeline._carryover_case_definition(
        "SPY__LINEBREAK_LONG_CASH",
        carryover.case_definition("LINEBREAK_LONG_CASH"),
        "SPY",
        "LINEBREAK3",
        strategy,
        plan,
    )
    assert line_break["case"]["parameters_json"]["trade_type"] == "full_rotation"
    assert line_break["case"]["parameters_json"]["reversal_lines"] == 3

    match = native_pipeline._carryover_case_definition(
        "SPY__FIXMATCH_TREND2",
        carryover.case_definition("FIXMATCH_TREND2"),
        "SPY",
        "FIX",
        SimpleNamespace(target=0.42),
        plan,
    )
    assert match["case"]["parameters_json"]["fixed_target"] == 0.42
    assert match["case"]["parameters_json"]["ex_post"] is True
    assert match["case"]["parameters_json"]["base_case_id"] == "SPY__TREND2"
    assert match["benchmarks"] == [
        {
            "case_id": "SPY__TREND2",
            "benchmark_case_id": "SPY__FIXMATCH_TREND2",
            "benchmark_type": "matched_exposure",
            "is_ex_post": 1,
        },
        {
            "case_id": "SPY__FIXMATCH_TREND2",
            "benchmark_case_id": "SPY__BH",
            "benchmark_type": "buy_and_hold",
            "is_ex_post": 0,
        },
    ]

    future_match = native_pipeline._carryover_case_definition(
        "SPY__FIXMATCH_CONTRA2",
        carryover.case_definition("FIXMATCH_CONTRA2"),
        "SPY",
        "FIX",
        SimpleNamespace(target=0.37),
        plan,
        case_ids=carryover.FUTURE_DEFAULT_CASE_IDS,
    )
    assert future_match["case"]["parameters_json"]["case_index"] == (
        carryover.future_case_index("SPY", "FIXMATCH_CONTRA2")
    )
    assert future_match["case"]["parameters_json"]["visibility"] == "private"

    with pytest.raises(native_pipeline.NativePipelineBuildError):
        native_pipeline._carryover_case_definition(
            "SPY__FIXMATCH_TREND2",
            carryover.case_definition("FIXMATCH_TREND2"),
            "SPY",
            "FIX",
            SimpleNamespace(target=0.42),
            plan,
            case_ids=carryover.FUTURE_DEFAULT_CASE_IDS,
        )

    with pytest.raises(native_pipeline.NativePipelineBuildError):
        native_pipeline._carryover_case_definition(
            "SPY__FIX60",
            carryover.case_definition("FIX60"),
            "SPY",
            "FIX",
            strategy,
            plan,
        )


def test_carryover_expected_counts_follow_the_executed_frames() -> None:
    plan = _carryover_plan()
    sessions = len(plan.active_calendar)
    fake_cases = [
        SimpleNamespace(
            decisions=np.empty((2, 0)), fills=np.empty((1, 0))
        )
        for _ in range(carryover.CARRYOVER_EXPECTED_CASES)
    ]
    study = SimpleNamespace(plan=plan, cases=fake_cases)
    expected = native_pipeline._carryover_expected_counts(study)
    assert expected["assets"] == 8
    assert expected["cases"] == 72
    assert expected["case_assets"] == 72 + 2 * 8
    assert expected["case_state"] == 72 * (sessions + 1)
    assert expected["asset_holdings_max"] == 72 * sessions
    assert expected["decisions"] == 144
    assert expected["fills"] == 72
    assert expected["case_benchmarks"] == 80
    assert expected["input_prices"] == sum(
        int(spec.rows) for spec in plan.inputs
    )


def test_carryover_future_selection_counts_and_universe() -> None:
    plan = _carryover_plan()
    sessions = len(plan.active_calendar)
    fake_cases = [
        SimpleNamespace(
            decisions=np.empty((2, 0)), fills=np.empty((1, 0))
        )
        for _ in range(carryover.FUTURE_EXPECTED_CASES)
    ]
    study = SimpleNamespace(
        plan=plan,
        cases=fake_cases,
        selected_case_ids=carryover.FUTURE_DEFAULT_CASE_IDS,
    )
    expected = native_pipeline._carryover_expected_counts(study)
    assert expected["cases"] == 64
    assert expected["case_assets"] == 64 + 2 * 8
    assert expected["case_state"] == 64 * (sessions + 1)
    assert expected["asset_holdings_max"] == 64 * sessions
    assert expected["case_benchmarks"] == 64

    universe = native_pipeline._carryover_case_universe(
        carryover.FUTURE_DEFAULT_CASE_IDS
    )
    assert universe["cases_per_asset"] == 8
    assert universe["public"] == list(carryover.FUTURE_PUBLIC_CASE_IDS)
    assert universe["private"] == list(carryover.PRIVATE_CASE_IDS)
    assert "FIXMATCH_TREND2" not in universe["public"]
    assert universe["excluded"] == list(carryover.EXCLUDED_CASE_IDS)

    historic = native_pipeline._carryover_case_universe()
    assert historic["cases_per_asset"] == 9
    assert historic["public"] == list(carryover.PUBLIC_CASE_IDS)
    assert "FIXMATCH_TREND2" in historic["public"]


def _cli_result(
    tmp_path: Path, *, checks: tuple[dict[str, object], ...] = ()
) -> native_pipeline.NativePipelineResult:
    run_id = "20261201-0001"
    directory = tmp_path / "runs" / "gold_trend_research" / "r01" / run_id
    return native_pipeline.NativePipelineResult(
        status="completed",
        run_id=run_id,
        run_key=f"gold_trend_research/r01/{run_id}",
        run_dir=directory,
        final_dir=directory,
        staging_dir=directory,
        archived=True,
        published=False,
        official=False,
        db_path=directory / "research.sqlite",
        manifest_path=directory / "research" / "manifest.json",
        verification_path=directory / "research" / "verification.json",
        research_dir=directory / "research",
        checks=checks,
    )


def test_cli_carryover_summary_reports_the_staged_job_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    result = _cli_result(tmp_path)
    monkeypatch.setattr(
        native_pipeline, "build_carryover_run", lambda **_: result
    )
    monkeypatch.setattr(
        native_pipeline,
        "build_native_run",
        lambda **_: pytest.fail("legacy build ran for --carryover-run"),
    )

    assert native_pipeline.main(["--carryover-run"]) == 0
    payload = json.loads(capsys.readouterr().out)

    expected = result.summary()
    expected["job_id"] = carryover.JOB_ID
    expected["checks"] = {"total": 0, "failed": []}
    assert payload == expected
    assert payload["job_id"] == carryover.JOB_ID
    assert payload["job_id"] != native_pipeline.JOB_ID


def test_cli_carryover_switches_to_the_future_default_and_historic_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    result = _cli_result(tmp_path)
    seen: dict[str, object] = {}

    def fake_build(**kwargs: object) -> native_pipeline.NativePipelineResult:
        seen.update(kwargs)
        return result

    monkeypatch.setattr(native_pipeline, "build_carryover_run", fake_build)

    assert native_pipeline.main(["--carryover-run"]) == 0
    capsys.readouterr()
    assert seen["case_ids"] is None

    seen.clear()
    assert native_pipeline.main(["--carryover-run", "--carryover-historic"]) == 0
    capsys.readouterr()
    assert seen["case_ids"] == carryover.STUDY_CASE_IDS


def test_cli_carryover_failed_checks_keep_the_staged_job_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    result = _cli_result(
        tmp_path, checks=({"check_id": "native_verify:overall", "status": "fail"},)
    )
    monkeypatch.setattr(
        native_pipeline, "build_carryover_run", lambda **_: result
    )

    assert native_pipeline.main(["--carryover-run"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["job_id"] == carryover.JOB_ID
    assert payload["checks"] == {"total": 1, "failed": ["native_verify:overall"]}


def test_cli_legacy_summary_keeps_the_default_job_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    result = _cli_result(tmp_path)
    monkeypatch.setattr(
        native_pipeline, "build_native_run", lambda **_: result
    )
    monkeypatch.setattr(
        native_pipeline,
        "build_carryover_run",
        lambda **_: pytest.fail("C-run build ran for the legacy command"),
    )

    assert native_pipeline.main([]) == 0
    payload = json.loads(capsys.readouterr().out)

    expected = result.summary()
    expected["checks"] = {"total": 0, "failed": []}
    assert payload == expected
    assert payload["job_id"] == native_pipeline.JOB_ID
