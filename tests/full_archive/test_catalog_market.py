"""Synthetic contract tests for Catalog schema 2 and Market inputs.

These tests create tiny temporary databases/CSVs only.  They never read a real
research archive, ``stock.db`` or any raw Run output and never dump rows.
"""

from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from backtest_lab.full_archive import catalog as cat
from backtest_lab.full_archive import market as mkt


# ---------------------------------------------------------------------------
# Catalog helpers


RUN_KEY = "demo_strategy/r01/20260101-0001"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _catalog_registration(
    *,
    run_id: str = "20260101-0001",
    strategy_name: str = "Demo Strategy",
    case_return: float = 0.10,
    parent_run_key: str | None = None,
) -> cat.CatalogRegistration:
    run_key = f"demo_strategy/r01/{run_id}"
    cases = (
        cat.CaseRecord(
            case_id="A",
            label="Buy & Hold",
            case_pk=7,
            kind="BH",
            parameters_json={"fixed_target": None},
            start_date="2020-01-02",
            end_date="2020-01-06",
            currency="USD",
            metric_basis="FFN calc_stats(); USD; daily",
            initial_cash=1_000_000.0,
            total_return=case_return,
            cagr=0.02,
            max_drawdown=-0.10,
            sharpe=0.5,
            volatility=0.2,
            calmar=0.2,
            avg_exposure=1.0,
            turnover=0.0,
            cost_total=1.0,
            metrics_json={"sortino": 0.7},
        ),
        cat.CaseRecord(
            case_id="B",
            label="Fixed 60",
            case_pk=2,
            kind="FIX",
            parameters_json={"fixed_target": 0.6},
            start_date="2020-01-02",
            end_date="2020-01-06",
            currency="USD",
            metric_basis="FFN calc_stats(); USD; daily",
            initial_cash=1_000_000.0,
            total_return=0.05,
            max_drawdown=-0.08,
            metrics_json={"sortino": 0.4},
        ),
    )
    assets = (
        cat.CaseAssetRecord(
            run_key=run_key,
            case_id="A",
            asset_key="US:SPY",
            symbol="SPY",
            role="trade",
            market="US",
            case_pk=7,
        ),
        cat.CaseAssetRecord(
            run_key=run_key,
            case_id="B",
            asset_key="US:SPY",
            symbol="SPY",
            role="trade",
            market="US",
            case_pk=2,
        ),
    )
    artifacts = (
        cat.ArtifactRecord(
            run_key=run_key,
            artifact_path="summary.csv",
            kind="case_summary",
            bytes=10,
            sha256=_sha("summary"),
        ),
    )
    return cat.CatalogRegistration(
        strategy=cat.StrategyRecord(
            strategy_id="demo_strategy",
            name=strategy_name,
            description="synthetic",
        ),
        revision=cat.RevisionRecord(
            strategy_id="demo_strategy",
            revision="r01",
            spec_path="doc/demo.md",
            purpose=None,
        ),
        run=cat.RunRecord(
            run_key=run_key,
            strategy_id="demo_strategy",
            revision="r01",
            run_id=run_id,
            profile="FULL",
            status="completed",
            execution_kind="python",
            registration_kind="native",
            purpose="synthetic",
            parent_run_key=parent_run_key,
            started_at="2026-01-01T00:00:00+00:00",
            finished_at="2026-01-01T01:00:00+00:00",
            start_date="2020-01-02",
            end_date="2020-01-06",
            git_sha="a" * 40,
            input_hash="b" * 64,
            schema_version=3,
            archive_path=f"runs/demo/r01/{run_id}",
            manifest_hash="c" * 64,
            settings_json={"inputs": [{"symbol": "SPY", "sha256": "d" * 64}]},
        ),
        cases=cases,
        case_assets=assets,
        artifacts=artifacts,
    )


def _counts(path: Path) -> dict[str, int]:
    with sqlite3.connect(path) as conn:
        return {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("strategies", "strategy_revisions", "runs", "cases", "case_assets", "artifacts")
        }


# ---------------------------------------------------------------------------
# Catalog physical schema / registration


def test_catalog_schema_v2_integer_pks_fks_single_index(tmp_path: Path) -> None:
    path = tmp_path / "catalog.sqlite"
    assert cat.initialize_catalog(path) is True
    assert cat.initialize_catalog(path) is False

    with cat.CatalogStore(path) as store:
        conn = store.connection
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        assert tables == {
            "strategies",
            "strategy_revisions",
            "runs",
            "cases",
            "case_assets",
            "artifacts",
        }
        views = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='view'").fetchone()[0]
        assert views == 0

        run_info = {row[1]: row for row in conn.execute("PRAGMA table_info(runs)")}
        assert run_info["run_pk"][2] == "INTEGER"
        assert run_info["run_pk"][5] == 1
        assert run_info["run_key"][5] == 0
        case_info = {row[1]: row for row in conn.execute("PRAGMA table_info(cases)")}
        assert case_info["run_pk"][2] == "INTEGER" and case_info["run_pk"][5] == 1
        assert case_info["case_pk"][2] == "INTEGER" and case_info["case_pk"][5] == 2

        fk = {
            (row[2], row[3], row[4])
            for row in conn.execute("PRAGMA foreign_key_list(case_assets)")
        }
        assert ("cases", "run_pk", "run_pk") in fk
        assert ("cases", "case_pk", "case_pk") in fk

        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'"
            )
        }
        assert indexes == {"case_assets_lookup"}
        xinfo = [
            row[2]
            for row in conn.execute("PRAGMA index_xinfo(case_assets_lookup)")
            if row[5] == 1
        ]
        assert xinfo == ["symbol", "role"]
        assert conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='index' AND name='runs_strategy_date'"
        ).fetchone()[0] == 0
        sql = {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT name,sql FROM sqlite_master WHERE type='table'"
            )
        }
        assert "WITHOUT ROWID" not in sql["runs"]
        assert "WITHOUT ROWID" in sql["cases"]


def test_catalog_registration_is_transactional_idempotent_and_conflict_checked(
    tmp_path: Path,
) -> None:
    path = tmp_path / "catalog.sqlite"
    registration = _catalog_registration()
    first = cat.register_run(path, registration)
    assert first.created and not first.noop
    assert first.run_pk > 0
    assert first.case_pks == {"A": 7, "B": 2}
    with sqlite3.connect(path) as conn:
        assert dict(conn.execute("SELECT case_id,case_pk FROM cases")) == {
            "A": 7,
            "B": 2,
        }
        assert dict(
            conn.execute(
                "SELECT c.case_id,ca.case_pk FROM case_assets ca "
                "JOIN cases c ON c.run_pk=ca.run_pk AND c.case_pk=ca.case_pk"
            )
        ) == {"A": 7, "B": 2}
    before = _counts(path)

    second = cat.register_run(path, registration)
    assert second.noop and not second.created
    assert second.run_pk == first.run_pk
    assert second.case_pks == first.case_pks
    assert _counts(path) == before

    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT typeof(run_pk) FROM runs").fetchone()[0] == "integer"
        assert conn.execute("SELECT typeof(case_pk) FROM cases ORDER BY case_pk").fetchall() == [
            ("integer",),
            ("integer",),
        ]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

    changed_case = replace(
        registration.cases[0],
        total_return=0.11,
    )
    conflicting = replace(registration, cases=(changed_case, registration.cases[1]))
    with pytest.raises(cat.CatalogConflictError):
        cat.register_run(path, conflicting)
    assert _counts(path) == before

    conflicting_strategy = replace(
        registration,
        strategy=replace(registration.strategy, name="Changed"),
    )
    with pytest.raises(cat.CatalogConflictError):
        cat.register_run(path, conflicting_strategy)
    assert _counts(path) == before


def test_catalog_rolls_back_all_rows_when_an_insert_fails(tmp_path: Path) -> None:
    path = tmp_path / "catalog.sqlite"
    cat.initialize_catalog(path)
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TRIGGER fail_artifacts BEFORE INSERT ON artifacts "
            "BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END"
        )
    with pytest.raises(cat.CatalogConflictError):
        cat.register_run(path, _catalog_registration())
    assert _counts(path) == {
        "strategies": 0,
        "strategy_revisions": 0,
        "runs": 0,
        "cases": 0,
        "case_assets": 0,
        "artifacts": 0,
    }


def test_catalog_pk_assignment_is_deterministic_and_order_independent(tmp_path: Path) -> None:
    registration = _catalog_registration()
    reversed_registration = replace(
        registration,
        cases=tuple(reversed(registration.cases)),
        case_assets=tuple(reversed(registration.case_assets)),
    )
    first = cat.register_run(tmp_path / "one.sqlite", registration)
    second = cat.register_run(tmp_path / "two.sqlite", reversed_registration)
    assert first.run_pk == second.run_pk
    assert first.case_pks == second.case_pks == {"A": 7, "B": 2}


def test_catalog_missing_parent_is_rejected_without_partial_rows(tmp_path: Path) -> None:
    path = tmp_path / "catalog.sqlite"
    registration = _catalog_registration(parent_run_key="demo_strategy/r01/20250101-0001")
    with pytest.raises(cat.CatalogValidationError):
        cat.register_run(path, registration)
    assert _counts(path)["runs"] == 0


def test_native_case_pk_must_be_supplied_and_unique(tmp_path: Path) -> None:
    registration = _catalog_registration()
    missing = replace(
        registration,
        cases=(replace(registration.cases[0], case_pk=None), registration.cases[1]),
    )
    with pytest.raises(cat.CatalogValidationError):
        cat.register_run(tmp_path / "missing.sqlite", missing)

    duplicate = replace(
        registration,
        cases=(registration.cases[0], replace(registration.cases[1], case_pk=7)),
    )
    with pytest.raises(cat.CatalogValidationError):
        cat.register_run(tmp_path / "duplicate.sqlite", duplicate)


def test_native_case_pk_is_preserved_out_of_order_and_repair_is_atomic(
    tmp_path: Path,
) -> None:
    path = tmp_path / "catalog.sqlite"
    base = _catalog_registration()
    wrong = replace(
        base,
        run=replace(base.run, status="staging"),
        cases=(
            replace(base.cases[0], case_pk=1),
            replace(base.cases[1], case_pk=2),
        ),
        case_assets=(
            replace(base.case_assets[0], case_pk=1),
            replace(base.case_assets[1], case_pk=2),
        ),
    )
    other = _catalog_registration(run_id="20260101-0009")
    other = replace(other, run=replace(other.run, status="staging"))
    cat.register_run(path, wrong)
    cat.register_run(path, other)
    other_before = _counts(path)

    corrected = replace(
        base,
        run=replace(base.run, status="staging"),
        cases=(
            replace(base.cases[0], case_pk=7),
            replace(base.cases[1], case_pk=2),
        ),
    )
    payload = {
        "run_key": corrected.run.run_key,
        "run": {"run_key": corrected.run.run_key, "status": "staging"},
        "case_pk_by_id": corrected_cases_by_id(corrected),
        "cases": [
            {"case_id": case.case_id, "case_pk": case.case_pk}
            for case in corrected.cases
        ],
        "case_assets": [
            {
                "run_key": asset.run_key,
                "case_id": asset.case_id,
                "case_pk": asset.case_pk,
                "asset_key": asset.asset_key,
                "symbol": asset.symbol,
                "role": asset.role,
                "market": asset.market,
            }
            for asset in corrected.case_assets
        ],
        "artifacts": [
            {
                "run_key": artifact.run_key,
                "path": artifact.artifact_path,
                "kind": artifact.kind,
                "bytes": artifact.bytes,
                "sha256": artifact.sha256,
            }
            for artifact in corrected.artifacts
        ],
    }
    result = cat.repair_native_case_pks(path, payload)
    assert result["run_key"] == corrected.run.run_key
    assert result["case_count"] == 2
    assert result["changed"] is True
    assert result["pks_match"] is True

    with sqlite3.connect(path) as conn:
        run_pk = conn.execute(
            "SELECT run_pk FROM runs WHERE run_key=?", (corrected.run.run_key,)
        ).fetchone()[0]
        assert dict(
            conn.execute(
                "SELECT case_id,case_pk FROM cases WHERE run_pk=?", (run_pk,)
            )
        ) == {"A": 7, "B": 2}
        assert dict(
            conn.execute(
                "SELECT c.case_id,ca.case_pk FROM case_assets ca "
                "JOIN cases c ON c.run_pk=ca.run_pk AND c.case_pk=ca.case_pk "
                "WHERE ca.run_pk=?",
                (run_pk,),
            )
        ) == {"A": 7, "B": 2}
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        other_pk = conn.execute(
            "SELECT run_pk FROM runs WHERE run_key=?", (other.run.run_key,)
        ).fetchone()[0]
        assert dict(
            conn.execute(
                "SELECT case_id,case_pk FROM cases WHERE run_pk=?", (other_pk,)
            )
        ) == {"A": 7, "B": 2}
        assert _counts(path) == other_before

    again = cat.repair_native_case_pks(path, payload)
    assert again["changed"] is False
    assert again["pks_match"] is True


def corrected_cases_by_id(registration: cat.CatalogRegistration) -> dict[str, int]:
    return {case.case_id: int(case.case_pk) for case in registration.cases}


def test_repair_refuses_missing_or_non_staging_run(tmp_path: Path) -> None:
    path = tmp_path / "catalog.sqlite"
    completed = _catalog_registration()
    cat.register_run(path, completed)
    payload = {
        "run_key": completed.run.run_key,
        "run": {"run_key": completed.run.run_key, "status": "staging"},
        "cases": [
            {"case_id": case.case_id, "case_pk": case.case_pk}
            for case in completed.cases
        ],
        "case_assets": [],
        "artifacts": [],
        "case_pk_by_id": corrected_cases_by_id(completed),
    }
    with pytest.raises(cat.CatalogConflictError):
        cat.repair_native_case_pks(path, payload)
    missing = dict(payload, run_key="demo_strategy/r01/20250101-0001")
    with pytest.raises(cat.CatalogConflictError):
        cat.repair_native_case_pks(path, missing)


# ---------------------------------------------------------------------------
# Legacy summary registration


def _write_csv(path: Path, header: list[str], rows: list[list[object]]) -> tuple[int, str, int]:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)
    payload = path.read_bytes()
    return len(payload), hashlib.sha256(payload).hexdigest(), len(rows)


def _legacy_run(
    tmp_path: Path,
    *,
    profile: str | None = "FULL",
    status: str | None = "completed",
    run_id: str = "20260101-0002",
) -> tuple[Path, Path]:
    summary = tmp_path / "performance_summary.csv"
    header = [
        "case_id",
        "asset",
        "symbol",
        "kind",
        "case_label",
        "start_date",
        "end_date",
        "total_return",
        "cagr",
        "max_drawdown",
        "sharpe",
        "volatility",
        "calmar",
        "avg_actual_exposure",
        "annualized_turnover",
        "cost_total",
        "sortino",
        "fixed_target",
        "base_case_id",
        "match_for",
        "is_calibrated_match",
        "ex_post_full_sample_match",
    ]
    rows = [
        [
            "SPY__BH",
            "SPY",
            "SPY",
            "BH",
            "Buy & Hold",
            "2020-01-02",
            "2020-01-06",
            "0.10",
            "0.02",
            "-0.10",
            "0.5",
            "0.2",
            "0.2",
            "1.0",
            "0.0",
            "1.0",
            "0.7",
            "",
            "",
            "",
            "False",
            "False",
        ],
        [
            "SPY__FIX60",
            "SPY",
            "SPY",
            "FIX",
            "Fixed 60",
            "2020-01-02",
            "2020-01-06",
            "0.05",
            "0.01",
            "-0.08",
            "0.3",
            "0.2",
            "0.1",
            "0.6",
            "0.1",
            "2.0",
            "0.4",
            "0.6",
            "",
            "",
            "False",
            "False",
        ],
    ]
    summary_bytes, summary_sha, summary_rows = _write_csv(summary, header, rows)
    verification = tmp_path / "verification.json"
    verification.write_text(json.dumps({"status": "passed"}), encoding="utf-8")
    provenance = tmp_path / "provenance.json"
    provenance.write_text(json.dumps({"source": "synthetic"}), encoding="utf-8")
    manifest = {
        "schema_version": 1,
        "strategy_id": "gold_trend_research",
        "revision": "r01",
        "run_id": run_id,
        "created_at_utc": "2026-01-01T00:00:00+00:00",
        "verification_record": "verification.json",
        "config": {
            "initial_cash_usd": 1000000.0,
            "start_date": "2020-01-02",
            "end_date": "2020-01-06",
        },
        "conventions": {"ffn": "FFN calc_stats(); USD; daily"},
        "inputs": [
            {
                "symbol": "SPY",
                "sha256": "e" * 64,
                "bytes": 100,
                "rows": 3,
                "coverage_start": "2020-01-02",
                "coverage_end": "2020-01-06",
            }
        ],
        "outputs": [
            {
                "path": "performance_summary.csv",
                "bytes": summary_bytes,
                "sha256": summary_sha,
            }
        ],
        "artifacts": [
            {
                "path": "performance_summary.csv",
                "role": "research_output",
                "bytes": summary_bytes,
                "sha256": summary_sha,
            }
        ],
        "source_snapshot": {
            "snapshot_directory": "source_snapshot",
            "file_count": 1,
            "byte_for_byte": True,
            "files": [
                {
                    "path": "SPY.csv",
                    "sha256": "f" * 64,
                    "bytes": 10,
                }
            ],
        },
    }
    if profile is not None:
        manifest["profile"] = profile
    if status is not None:
        manifest["status"] = status
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return manifest_path, summary


def test_legacy_summary_only_registration_and_idempotence(tmp_path: Path) -> None:
    manifest_path, _summary = _legacy_run(tmp_path)
    registration = cat.build_legacy_summary_registration(
        manifest_path, market="US", currency="USD"
    )
    assert registration.run.registration_kind == "legacy_summary"
    assert registration.run.status == "completed"
    assert registration.run.profile == "FULL"
    assert registration.run.schema_version is None
    assert registration.run.input_hash is None
    assert {case.case_id for case in registration.cases} == {"SPY__BH", "SPY__FIX60"}
    bh = next(case for case in registration.cases if case.case_id == "SPY__BH")
    assert bh.total_return == pytest.approx(0.10)
    assert bh.max_drawdown == pytest.approx(-0.10)
    assert bh.currency == "USD"
    assert bh.metric_basis == "FFN calc_stats(); USD; daily"
    parameters = json.loads(bh.parameters_json or "{}")
    metrics = json.loads(bh.metrics_json or "{}")
    assert parameters["fixed_target"] is None
    assert "total_return" not in metrics and "cagr" not in metrics
    assert metrics["sortino"] == pytest.approx(0.7)
    assert "symbol" not in parameters
    assert {(asset.asset_key, asset.role) for asset in registration.case_assets} == {
        ("US:SPY", "trade")
    }
    settings = json.loads(registration.run.settings_json or "{}")
    assert "profile" not in settings and "start_date" not in settings
    assert settings["inputs"][0]["coverage_start"] == "2020-01-02"

    path = tmp_path / "catalog.sqlite"
    first = cat.register_run(path, registration)
    assert first.created
    assert first.case_pks == {"SPY__BH": 1, "SPY__FIX60": 2}
    with sqlite3.connect(path) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        assert tables == {
            "strategies",
            "strategy_revisions",
            "runs",
            "cases",
            "case_assets",
            "artifacts",
        }
        assert conn.execute("SELECT typeof(run_pk) FROM runs").fetchone()[0] == "integer"
        assert conn.execute("SELECT registration_kind,status FROM runs").fetchone() == (
            "legacy_summary",
            "completed",
        )
        artifact_kinds = {
            row[0]: row[1]
            for row in conn.execute("SELECT artifact_path,kind FROM artifacts")
        }
        assert artifact_kinds["performance_summary.csv"] == "case_summary"
        assert artifact_kinds["verification.json"] == "verification"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

    rebuilt = cat.build_legacy_summary_registration(
        manifest_path, market="US", currency="USD"
    )
    assert rebuilt.run.schema_version is None
    with_schema = cat.build_legacy_summary_registration(
        manifest_path, market="US", currency="USD", run_schema_version=1
    )
    assert with_schema.run.schema_version == 1
    assert cat.register_run(path, rebuilt).noop
    before = _counts(path)

    changed = replace(
        registration,
        cases=tuple(
            replace(case, total_return=0.99) if case.case_id == "SPY__BH" else case
            for case in registration.cases
        ),
    )
    with pytest.raises(cat.CatalogConflictError):
        cat.register_run(path, changed)
    assert _counts(path) == before


def test_legacy_missing_profile_blocks_and_missing_status_stays_unknown(
    tmp_path: Path,
) -> None:
    missing_both = tmp_path / "missing_both"
    missing_both.mkdir()
    manifest, _summary = _legacy_run(missing_both, profile=None, status=None)
    with pytest.raises(cat.CatalogClassificationError):
        cat.build_legacy_summary_registration(
            manifest, market="US", currency="USD"
        )

    no_status_root = tmp_path / "no_status"
    no_status_root.mkdir()
    manifest, _summary = _legacy_run(
        no_status_root, profile="FULL", status=None
    )
    registration = cat.build_legacy_summary_registration(
        manifest, market="US", currency="USD"
    )
    assert registration.run.status == "unknown"
    assert registration.run.schema_version is None


def test_retroactive_classification_is_authorized_per_run(tmp_path: Path) -> None:
    manifest_path, _summary = _legacy_run(
        tmp_path, profile=None, status=None, run_id="20261129-0005"
    )
    registration = cat.build_legacy_summary_registration(
        manifest_path, market="US", currency="USD"
    )
    run = registration.run
    assert run.run_key == "gold_trend_research/r01/20261129-0005"
    assert run.profile == "LITE"
    assert run.registration_kind == "legacy_summary"
    assert run.status == "unknown"
    assert run.schema_version is None

    settings = json.loads(run.settings_json or "{}")
    provenance = settings["retroactive_classification"]
    assert provenance["decision"] == "retroactive_profile_classification"
    assert provenance["scope"] == "this_run_only"
    assert provenance["authorized_by"] == "user"
    assert provenance["profile"] == "LITE"
    assert provenance["basis"] == "standard_run_db_management_compliance"
    assert provenance["not_based_on"] == [
        "host",
        "machine",
        "research_size",
        "data_volume",
    ]
    assert provenance["historical_profile"] is None
    assert provenance["resolved"] == {
        "status": "unknown",
        "schema_version": None,
    }

    path = tmp_path / "catalog.sqlite"
    assert cat.register_run(path, registration).created
    assert cat.register_run(path, registration).noop

    with pytest.raises(cat.CatalogValidationError):
        cat.build_legacy_summary_registration(
            manifest_path, profile="FULL", market="US", currency="USD"
        )
    with pytest.raises(cat.CatalogValidationError):
        cat.build_legacy_summary_registration(
            manifest_path, status="completed", market="US", currency="USD"
        )
    with pytest.raises(cat.CatalogValidationError):
        cat.build_legacy_summary_registration(
            manifest_path,
            market="US",
            currency="USD",
            run_schema_version=1,
        )

    conflicting_root = tmp_path / "conflicting"
    conflicting_root.mkdir()
    conflicting, _summary = _legacy_run(
        conflicting_root,
        profile="FULL",
        status=None,
        run_id="20261129-0005",
    )
    with pytest.raises(cat.CatalogConflictError):
        cat.build_legacy_summary_registration(
            conflicting, market="US", currency="USD"
        )

    other_root = tmp_path / "other"
    other_root.mkdir()
    other, _summary = _legacy_run(
        other_root, profile=None, status=None, run_id="20260101-0003"
    )
    with pytest.raises(cat.CatalogClassificationError):
        cat.build_legacy_summary_registration(
            other, market="US", currency="USD"
        )


def test_legacy_case_roles_override_adds_signal_role(tmp_path: Path) -> None:
    manifest_path, _summary = _legacy_run(tmp_path)
    registration = cat.build_legacy_summary_registration(
        manifest_path,
        market="US",
        currency="USD",
        case_roles={"SPY__BH": ("signal", "trade")},
    )
    roles = {(asset.case_id, asset.role) for asset in registration.case_assets}
    assert ("SPY__BH", "signal") in roles
    assert ("SPY__BH", "trade") in roles


# ---------------------------------------------------------------------------
# Market stock.db read path


def _market_db(path: Path, *, duplicate: bool = False) -> Path:
    with sqlite3.connect(path) as conn:
        if duplicate:
            conn.execute(
                "CREATE TABLE global_price("
                "Date TEXT NOT NULL,ticker TEXT NOT NULL,Open REAL,High REAL,Low REAL,"
                "Close REAL,AdjClose REAL,Volume REAL)"
            )
        else:
            conn.execute(
                "CREATE TABLE global_price("
                "Date TEXT NOT NULL,ticker TEXT NOT NULL,Open REAL,High REAL,Low REAL,"
                "Close REAL,AdjClose REAL,Volume REAL,PRIMARY KEY(Date,ticker))"
            )
        conn.execute(
            "CREATE TABLE global_ticker("
            "Symbol TEXT PRIMARY KEY,country TEXT NOT NULL,Exchange TEXT,Name TEXT)"
        )
        conn.executemany(
            "INSERT INTO global_ticker(Symbol,country,Exchange,Name) VALUES (?,?,?,?)",
            [
                ("SPY", "US", "ETF/US", "SPDR S&P 500"),
                ("QQQ", "US", "ETF/US", "Invesco QQQ"),
            ],
        )
        rows = [
            ("2020-01-02", "SPY", 100.0, 102.0, 99.0, 101.0, 101.0, 1000.0),
            ("2020-01-03", "SPY", 101.0, 103.0, 100.0, 102.0, 102.0, 1100.0),
            ("2020-01-06", "SPY", 102.0, 104.0, 101.0, 103.0, 103.0, 1200.0),
            ("2020-01-02", "QQQ", 200.0, 203.0, 198.0, 202.0, 202.0, 2000.0),
            ("2020-01-03", "QQQ", 202.0, 205.0, 201.0, 204.0, 204.0, 2100.0),
            ("2020-01-06", "QQQ", 204.0, 207.0, 203.0, 206.0, 206.0, 2200.0),
        ]
        if duplicate:
            rows.append(("2020-01-03", "SPY", 101.0, 103.0, 100.0, 102.0, 102.0, 1100.0))
        conn.executemany(
            "INSERT INTO global_price VALUES (?,?,?,?,?,?,?,?)",
            rows,
        )
    return path


def _mapping(
    key: str = "US:SPY",
    symbol: str = "SPY",
    ticker: str = "SPY",
    market: str = "US",
    exchange: str | None = "ETF/US",
) -> mkt.AssetMapping:
    return mkt.AssetMapping(
        asset_key=key,
        symbol=symbol,
        ticker=ticker,
        market=market,
        currency="USD",
        exchange=exchange,
        calendar="XNYS",
    )


def _file_digest(path: Path) -> tuple[int, str]:
    payload = path.read_bytes()
    return len(payload), hashlib.sha256(payload).hexdigest()


def test_market_read_only_snapshot_and_no_write(tmp_path: Path) -> None:
    path = _market_db(tmp_path / "stock.db")
    before = _file_digest(path)
    snapshot = mkt.read_market(
        path,
        [_mapping()],
        start_date="2020-01-02",
        end_date="2020-01-06",
        expected_calendar=("2020-01-02", "2020-01-03", "2020-01-06"),
    )
    assert snapshot.source == "stock.db"
    assert snapshot.series[0].rows[0].close == pytest.approx(101.0)
    assert snapshot.series[0].rows[0].adj_close == pytest.approx(101.0)
    assert snapshot.series[0].rows[0].extras_json is None
    assert snapshot.source_files[0].details_json is not None
    details = json.loads(snapshot.source_files[0].details_json or "{}")
    assert details["read_transaction"] is True
    assert details["read_only"] is True
    assert _file_digest(path) == before

    with mkt.connect_readonly(path) as conn:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM global_price")
    assert _file_digest(path) == before

def test_market_adjusted_basis_preserves_raw_ohlc_and_rejects_basis_mixing(
    tmp_path: Path,
) -> None:
    path = _market_db(tmp_path / "stock.db")
    with sqlite3.connect(path) as conn:
        conn.execute(
            "UPDATE global_price SET AdjClose=? WHERE Date=? AND ticker=?",
            (90.0, "2020-01-02", "SPY"),
        )
    snapshot = mkt.read_market(
        path,
        [_mapping()],
        start_date="2020-01-02",
        end_date="2020-01-06",
        price_basis=mkt.ADJUSTED_RATIO_PRICE_BASIS,
    )
    bar = snapshot.series[0].rows[0]
    assert bar.close == pytest.approx(90.0)
    assert bar.adj_close == pytest.approx(90.0)
    assert bar.open == pytest.approx(100.0 * 90.0 / 101.0)
    extras = json.loads(bar.extras_json or "{}")
    assert extras["raw_close"] == pytest.approx(101.0)
    assert "raw_adj_close" not in extras

    with pytest.raises(mkt.MarketBasisError):
        mkt.PriceBasis("raw", "adjusted", "none", "mixed")
    with pytest.raises(mkt.MarketBasisError):
        mkt.read_market(
            path,
            [_mapping()],
            start_date="2020-01-02",
            end_date="2020-01-06",
            price_basis=mkt.FROZEN_PRICE_BASIS,
        )


def test_market_rejects_mapping_null_coverage_duplicate_and_geometry(
    tmp_path: Path,
) -> None:
    path = _market_db(tmp_path / "stock.db")
    with pytest.raises(mkt.MarketMappingError):
        mkt.read_market(
            path,
            [_mapping(ticker="MISSING")],
            start_date="2020-01-02",
            end_date="2020-01-06",
        )
    with pytest.raises(mkt.MarketMappingError):
        mkt.read_market(
            path,
            [_mapping(market="KR", exchange="KRX")],
            start_date="2020-01-02",
            end_date="2020-01-06",
        )
    with pytest.raises(mkt.MarketCoverageError):
        mkt.read_market(
            path,
            [_mapping()],
            start_date="2019-12-31",
            end_date="2020-01-06",
        )
    with pytest.raises(mkt.MarketMappingError):
        mkt.read_market(
            path,
            [_mapping(), _mapping(key="US:SPY2", symbol="SPY")],
            start_date="2020-01-02",
            end_date="2020-01-06",
        )

    with sqlite3.connect(path) as conn:
        conn.execute(
            "UPDATE global_price SET Close=NULL WHERE Date=? AND ticker=?",
            ("2020-01-03", "SPY"),
        )
    with pytest.raises(mkt.MarketValidationError):
        mkt.read_market(
            path, [_mapping()], start_date="2020-01-02", end_date="2020-01-06"
        )

    duplicate_path = _market_db(tmp_path / "duplicates.db", duplicate=True)
    with pytest.raises(mkt.MarketValidationError):
        mkt.read_market(
            duplicate_path, [_mapping()], start_date="2020-01-02", end_date="2020-01-06"
        )

    geometry_path = _market_db(tmp_path / "geometry.db")
    with sqlite3.connect(geometry_path) as conn:
        conn.execute(
            "UPDATE global_price SET High=90 WHERE Date=? AND ticker=?",
            ("2020-01-03", "SPY"),
        )
    with pytest.raises(mkt.MarketValidationError):
        mkt.read_market(
            geometry_path, [_mapping()], start_date="2020-01-02", end_date="2020-01-06"
        )


def test_market_hash_is_stable_and_mapping_order_independent(tmp_path: Path) -> None:
    path = _market_db(tmp_path / "stock.db")
    spy = _mapping()
    qqq = _mapping(key="US:QQQ", symbol="QQQ", ticker="QQQ")
    first = mkt.read_market(
        path, [spy, qqq], start_date="2020-01-02", end_date="2020-01-06"
    )
    second = mkt.read_market(
        path, [qqq, spy], start_date="2020-01-02", end_date="2020-01-06"
    )
    assert first.input_hash == second.input_hash
    assert mkt.read_market(
        path, [spy, qqq], start_date="2020-01-02", end_date="2020-01-06"
    ).input_hash == first.input_hash


# ---------------------------------------------------------------------------
# Frozen Run snapshot path


def _frozen_row(
    date: str,
    close: float,
    *,
    open_value: float | None = None,
    high: float | None = None,
    low: float | None = None,
    dividends: float = 0.0,
    splits: float = 0.0,
    capital_gains: float = 0.0,
    volume: float = 1000.0,
) -> list[object]:
    open_value = close - 1.0 if open_value is None else open_value
    high = close + 2.0 if high is None else high
    low = close - 2.0 if low is None else low
    return [date, capital_gains, close, dividends, high, low, open_value, splits, volume]


def _write_frozen(
    root: Path,
    *,
    rows: list[list[object]] | None = None,
    byte_for_byte: bool = True,
    declared_coverage: tuple[str, str] | None = None,
) -> Path:
    snapshot = root / "source_snapshot"
    snapshot.mkdir(parents=True, exist_ok=True)
    rows = rows or [
        _frozen_row("2020-01-02", 101.0, dividends=0.5),
        _frozen_row("2020-01-03", 102.0, splits=2.0),
        _frozen_row("2020-01-06", 103.0, capital_gains=1.0),
    ]
    header = [
        "timestamp",
        "Capital Gains",
        "Close",
        "Dividends",
        "High",
        "Low",
        "Open",
        "Stock Splits",
        "Volume",
    ]
    csv_path = snapshot / "SPY.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)
    payload = csv_path.read_bytes()
    sha = hashlib.sha256(payload).hexdigest()
    provenance = snapshot / "provenance.json"
    provenance.write_text(json.dumps({"source": "synthetic"}), encoding="utf-8")
    provenance_payload = provenance.read_bytes()
    start, end = declared_coverage or ("2020-01-02", "2020-01-06")
    manifest = {
        "schema_version": 1,
        "strategy_id": "gold_trend_research",
        "revision": "r01",
        "run_id": "20260101-0003",
        "inputs": [
            {
                "symbol": "SPY",
                "source_path": "source_snapshot/SPY.csv",
                "sha256": sha,
                "bytes": len(payload),
                "rows": len(rows),
                "coverage_start": start,
                "coverage_end": end,
            }
        ],
        "source_snapshot": {
            "snapshot_directory": "source_snapshot",
            "file_count": 2,
            "byte_for_byte": byte_for_byte,
            "files": [
                {
                    "path": "SPY.csv",
                    "archived_path": "source_snapshot/SPY.csv",
                    "sha256": sha,
                    "bytes": len(payload),
                },
                {
                    "path": "provenance.json",
                    "archived_path": "source_snapshot/provenance.json",
                    "sha256": hashlib.sha256(provenance_payload).hexdigest(),
                    "bytes": len(provenance_payload),
                },
            ],
        },
    }
    manifest_path = root / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return manifest_path


def test_frozen_snapshot_maps_all_input_columns_without_fabricating_adj_close(
    tmp_path: Path,
) -> None:
    manifest = _write_frozen(tmp_path)
    snapshot = mkt.load_frozen_snapshot(
        manifest, market="US", currency="USD", calendar="XNYS"
    )
    assert snapshot.source == "frozen_snapshot"
    assert snapshot.manifest_hash == hashlib.sha256(manifest.read_bytes()).hexdigest()
    series = snapshot.series[0]
    assert series.asset_key == "US:SPY"
    assert "asset_pk" not in series.asset_record("SPY")
    first = series.rows[0]
    assert first.close == pytest.approx(101.0)
    assert first.adj_close is None
    assert first.dividends == pytest.approx(0.5)
    assert series.rows[1].stock_splits == pytest.approx(2.0)
    assert series.rows[2].capital_gains == pytest.approx(1.0)
    assert first.extras_json is None
    assert any(record.role == "provenance" for record in snapshot.source_files)

    inputs = snapshot.as_writer_inputs()
    assert [asset["asset_key"] for asset in inputs["assets"]] == ["US:SPY"]
    assert "asset_pk" not in inputs["assets"][0]
    assert inputs["input_prices"][0]["asset_id"] == "US:SPY"
    assert inputs["input_prices"][0]["adj_close"] is None
    for record in inputs["source_files"]:
        assert isinstance(json.loads(record["details_json"]), dict)

    again = mkt.load_frozen_snapshot(
        manifest, market="US", currency="USD", calendar="XNYS"
    )
    assert again.input_hash == snapshot.input_hash
    subset = mkt.load_frozen_snapshot(
        manifest,
        market="US",
        currency="USD",
        calendar="XNYS",
        start_date="2020-01-03",
        end_date="2020-01-06",
    )
    assert [bar.timestamp for bar in subset.series[0].rows] == [
        "2020-01-03",
        "2020-01-06",
    ]
    assert subset.input_hash != snapshot.input_hash


@pytest.mark.parametrize(
    "mutator, error",
    [
        (lambda rows: rows[0].__setitem__(2, ""), mkt.MarketValidationError),
        (
            lambda rows: rows.append(_frozen_row("2020-01-03", 102.0)),
            mkt.MarketValidationError,
        ),
        (lambda rows: rows[0].__setitem__(4, 90.0), mkt.MarketValidationError),
    ],
)
def test_frozen_snapshot_rejects_null_duplicate_and_bad_geometry(
    tmp_path: Path, mutator, error
) -> None:
    rows = [
        _frozen_row("2020-01-02", 101.0),
        _frozen_row("2020-01-03", 102.0),
        _frozen_row("2020-01-06", 103.0),
    ]
    mutator(rows)
    manifest = _write_frozen(tmp_path, rows=rows)
    with pytest.raises(error):
        mkt.load_frozen_snapshot(manifest, market="US", currency="USD")


def test_frozen_snapshot_rejects_hash_coverage_byte_flag_and_basis_mismatch(
    tmp_path: Path,
) -> None:
    manifest = _write_frozen(tmp_path / "fresh")
    with pytest.raises(mkt.MarketCoverageError):
        mkt.load_frozen_snapshot(
            manifest,
            market="US",
            currency="USD",
            start_date="2019-12-31",
        )
    with pytest.raises(mkt.MarketBasisError):
        mkt.load_frozen_snapshot(
            manifest,
            market="US",
            currency="USD",
            price_basis=mkt.RAW_PRICE_BASIS,
        )

    csv_path = tmp_path / "fresh" / "source_snapshot" / "SPY.csv"
    payload = csv_path.read_text(encoding="utf-8")
    csv_path.write_text(payload.replace("101.0", "111.0"), encoding="utf-8")
    with pytest.raises(mkt.MarketValidationError):
        mkt.load_frozen_snapshot(manifest, market="US", currency="USD")

    declared = _write_frozen(tmp_path / "coverage", declared_coverage=("2020-01-03", "2020-01-06"))
    with pytest.raises(mkt.MarketValidationError):
        mkt.load_frozen_snapshot(declared, market="US", currency="USD")

    not_byte_for_byte = _write_frozen(tmp_path / "not_byte", byte_for_byte=False)
    with pytest.raises(mkt.MarketValidationError):
        mkt.load_frozen_snapshot(not_byte_for_byte, market="US", currency="USD")
