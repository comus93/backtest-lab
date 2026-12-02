"""Synthetic tests for standard FULL archive registration (FW-01).

Every fixture is a tiny temporary schematic Run archive built from the approved
schema-3 Run DDL.  No real archive, stock.db or Catalog is read or written.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from backtest_lab.full_archive import catalog as cat
from backtest_lab.full_archive import native


def _sha_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json(path: Path, payload: object) -> None:
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _write_run_database(
    path: Path,
    *,
    strategy_id: str,
    revision: str,
    run_id: str,
    run_key_override: str | None = None,
    execution_status: str = "completed",
    schema_version: int = 3,
) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.executescript(native.RUN_DDL)
        metadata = {
            "run_key": run_key_override
            or f"{strategy_id}/{revision}/{run_id}",
            "strategy_id": strategy_id,
            "revision": revision,
            "execution_kind": "python_demo",
            "parent_run_key": None,
            "schema_version": schema_version,
            "contract_version": "2.1",
            "code_sha": "a" * 40,
            "dirty_source_hash": "d" * 64,
            "dependency_versions": {"python": "3.12"},
            "initial_settings": {
                "demo": True,
                "start_date": "2020-01-02",
                "end_date": "2020-01-06",
            },
            "input_fingerprint": "b" * 64,
            "source_basis": "synthetic",
            "price_basis": "adj_close_ratio",
            "calendar": "XNYS",
            "timezone": "America/New_York",
            "fee_slippage_flow_timing": {"fee": 0.0},
            "metric_definition": {"basis": "USD"},
            "execution_status": execution_status,
        }
        connection.executemany(
            "INSERT INTO run_metadata(key,value_json) VALUES (?,?)",
            [
                (key, json.dumps(value, sort_keys=True))
                for key, value in metadata.items()
            ],
        )
        connection.executemany(
            "INSERT INTO cases("
            "case_pk,case_id,label,kind,strategy_id,revision,parameters_json,"
            "start_date,end_date,currency,initial_cash,initial_performance,"
            "metric_basis,total_return,cagr,max_drawdown,sharpe,volatility,"
            "calmar,avg_exposure,turnover,cost_total,metrics_json"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    7,
                    "A",
                    "Buy & Hold",
                    "BH",
                    strategy_id,
                    revision,
                    json.dumps({"target": 1.0}),
                    "2020-01-02",
                    "2020-01-06",
                    "USD",
                    1_000_000.0,
                    100.0,
                    "USD total return",
                    0.10,
                    0.02,
                    -0.10,
                    0.5,
                    0.2,
                    0.2,
                    1.0,
                    0.0,
                    1.5,
                    json.dumps({"sortino": 0.7}),
                ),
                (
                    2,
                    "B",
                    "Fixed 60",
                    "FIX",
                    strategy_id,
                    revision,
                    json.dumps({"target": 0.6}),
                    "2020-01-02",
                    "2020-01-06",
                    "USD",
                    1_000_000.0,
                    100.0,
                    "USD total return",
                    0.05,
                    0.01,
                    -0.08,
                    0.4,
                    0.1,
                    0.15,
                    0.6,
                    0.2,
                    0.9,
                    json.dumps({"sortino": 0.4}),
                ),
            ],
        )
        connection.execute(
            "INSERT INTO assets("
            "asset_pk,asset_id,asset_key,symbol,market,currency,source,"
            "source_symbol,price_basis,calendar"
            ") VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                1,
                "US.SPY.FIXTURE.ADJ_CLOSE_RATIO",
                "US:SPY",
                "SPY",
                "US",
                "USD",
                "fixture",
                "SPY",
                "adj_close_ratio_adjusted_ohlc",
                "XNYS",
            ),
        )
        connection.executemany(
            "INSERT INTO case_assets(case_pk,asset_pk,role) VALUES (?,?,?)",
            [(7, 1, "trade"), (2, 1, "signal"), (2, 1, "trade")],
        )
        connection.commit()
    finally:
        connection.close()


def _archive(
    directory: Path,
    *,
    strategy_id: str = "demo_strategy",
    revision: str = "r01",
    run_id: str = "20260101-0001",
    verification_status: str = "pass",
    failing_check: bool = False,
    run_key_override: str | None = None,
    execution_status: str = "completed",
    schema_version: int = 3,
    staging_marker: bool = False,
) -> Path:
    root = directory
    (root / "research").mkdir(parents=True)
    (root / "source_snapshot" / "calendar").mkdir(parents=True)
    database = root / "research.sqlite"
    _write_run_database(
        database,
        strategy_id=strategy_id,
        revision=revision,
        run_id=run_id,
        run_key_override=run_key_override,
        execution_status=execution_status,
        schema_version=schema_version,
    )
    summary = root / "research" / "summary.csv"
    summary.write_text("case_id,total_return\nA,0.10\nB,0.05\n", encoding="utf-8")
    calendar = root / "source_snapshot" / "calendar" / "calendar.json"
    _write_json(calendar, {"calendar": "XNYS"})
    verification = root / "research" / "verification.json"
    _write_json(
        verification,
        {
            "run_id": run_id,
            "contract_version": "2.1",
            "status": verification_status,
            "checks": [
                {
                    "check_id": "db:integrity_check",
                    "status": "fail" if failing_check else "pass",
                    "expected": "ok",
                    "actual": "ok",
                    "evidence": "fixture",
                },
                {
                    "check_id": "run:case_count",
                    "status": "pass",
                    "expected": 2,
                    "actual": 2,
                    "evidence": "fixture",
                },
            ],
            "limitations": [],
        },
    )
    if staging_marker:
        _write_json(
            root / "staging.json",
            {
                "status": "completed",
                "created_at_utc": "2026-01-01T00:00:00+00:00",
                "completed_at_utc": "2026-01-01T01:00:00+00:00",
                "archived": True,
            },
        )
    manifest = root / "research" / "manifest.json"
    _write_json(
        manifest,
        {
            "contract_version": "2.1",
            "profile": "FULL",
            "schema_version": 3,
            "run_id": run_id,
            "run_key": f"{strategy_id}/{revision}/{run_id}",
            "strategy_id": strategy_id,
            "revision": revision,
            "mode": "research",
            "status": "completed",
            "lineage": {},
            "execution": {
                "requested_start": "2020-01-02",
                "requested_end": "2020-01-06",
                "currency": "USD",
            },
            "inputs": {"source": "fixture"},
            "cases": {"count": 2},
            "analysis_rules": {},
            "artifacts": [
                {
                    "kind": "run_database",
                    "path": "research.sqlite",
                    "bytes": database.stat().st_size,
                    "sha256": _sha_file(database),
                },
                {
                    "kind": "summary",
                    "path": "summary.csv",
                    "bytes": summary.stat().st_size,
                    "sha256": _sha_file(summary),
                },
                {
                    "kind": "verification_document",
                    "path": "verification.json",
                    "bytes": verification.stat().st_size,
                    "sha256": _sha_file(verification),
                },
            ],
            "limitations": [],
            "scope_marker": {
                "marker_id": "fixture_scope",
                "strategy_id": strategy_id,
                "revision": revision,
            },
            "baseline_reuse": {
                "framework_run_key": f"{strategy_id}/r00/20250101-0001"
            },
        },
    )
    return root


def _catalog_counts(path: Path) -> dict[str, int]:
    with sqlite3.connect(path) as connection:
        return {
            table: int(
                connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            )
            for table in (
                "strategies",
                "strategy_revisions",
                "runs",
                "cases",
                "case_assets",
                "artifacts",
            )
        }


def test_build_standard_registration_is_deterministic_and_source_driven(
    tmp_path: Path,
) -> None:
    root = _archive(tmp_path / "archive")
    first = cat.build_standard_registration(root)
    second = cat.build_standard_registration(root)

    assert first == second
    assert first.run.run_key == "demo_strategy/r01/20260101-0001"
    assert first.run.profile == "FULL"
    assert first.run.status == "completed"
    assert first.run.registration_kind == "native"
    assert first.run.schema_version == 3
    assert first.run.execution_kind == "python_demo"
    assert first.run.git_sha == "a" * 40
    assert first.run.input_hash == "b" * 64
    assert first.run.start_date == "2020-01-02"
    assert first.run.end_date == "2020-01-06"
    assert first.run.archive_path == str(root.resolve())
    assert first.run.manifest_hash == _sha_file(
        root / "research" / "manifest.json"
    )
    assert [(case.case_id, case.case_pk) for case in first.cases] == [
        ("B", 2),
        ("A", 7),
    ]
    assert {(asset.case_id, asset.role) for asset in first.case_assets} == {
        ("A", "trade"),
        ("B", "signal"),
        ("B", "trade"),
    }

    artifacts = {artifact.artifact_path: artifact for artifact in first.artifacts}
    assert artifacts["research.sqlite"].kind == "run_database"
    assert artifacts["research/manifest.json"].kind == "manifest"
    assert artifacts["research/summary.csv"].kind == "summary"
    assert artifacts["research/verification.json"].kind == "verification_document"
    assert (
        artifacts["source_snapshot/calendar/calendar.json"].kind
        == "calendar_artifact"
    )
    assert len(artifacts) == 5
    assert artifacts["research/summary.csv"].sha256 == _sha_file(
        root / "research" / "summary.csv"
    )

    settings = first.run.settings_json
    assert settings["scope_marker"]["marker_id"] == "fixture_scope"
    assert (
        settings["framework_baseline_run_key"]
        == "demo_strategy/r00/20250101-0001"
    )
    assert settings["verification"] == {
        "status": "pass",
        "path": "research/verification.json",
        "sha256": _sha_file(root / "research" / "verification.json"),
        "run_id": "20260101-0001",
        "contract_version": "2.1",
        "checks": {"pass": 2, "fail": 0, "not_applicable": 0, "total": 2},
    }


def test_builder_does_not_write_a_catalog(tmp_path: Path) -> None:
    root = _archive(tmp_path / "archive")
    catalog_path = tmp_path / "catalog.sqlite"
    cat.build_standard_registration(root)
    assert not catalog_path.exists()


def test_register_archive_is_idempotent_and_conflict_checked(
    tmp_path: Path,
) -> None:
    root = _archive(tmp_path / "archive", staging_marker=True)
    catalog_path = tmp_path / "catalog.sqlite"

    first = cat.register_archive(
        catalog_path=catalog_path,
        archive_dir=root,
        finished_at_utc="2026-01-02T00:00:00+00:00",
    )
    assert first["status"] == "registered"
    assert first["schema_version"] == 2
    assert first["created"] is True
    assert first["noop"] is False
    assert first["run_key"] == "demo_strategy/r01/20260101-0001"
    assert first["run_pk"] > 0
    assert first["cases"] == 2
    assert first["case_assets"] == 3
    assert first["artifacts"] == 5
    assert first["verification"]["status"] == "pass"
    assert _catalog_counts(catalog_path) == {
        "strategies": 1,
        "strategy_revisions": 1,
        "runs": 1,
        "cases": 2,
        "case_assets": 3,
        "artifacts": 5,
    }

    # The registrar writes its own evidence after the transaction.  That file
    # is mutable and must not become part of the deterministic artifact set.
    _write_json(root / "catalog-registration.json", first)
    # Recovery passes a fresh "now"; the stable archive completion time must
    # keep the registration byte-for-byte identical.
    second = cat.register_archive(
        catalog_path,
        root,
        finished_at_utc="2026-01-03T00:00:00+00:00",
    )
    assert second["created"] is False
    assert second["noop"] is True
    assert second["run_pk"] == first["run_pk"]
    assert _catalog_counts(catalog_path)["runs"] == 1
    with sqlite3.connect(catalog_path) as connection:
        assert connection.execute(
            "SELECT started_at,finished_at FROM runs"
        ).fetchone() == (
            "2026-01-01T00:00:00+00:00",
            "2026-01-01T01:00:00+00:00",
        )

    with pytest.raises(cat.CatalogConflictError):
        cat.register_archive(
            catalog_path, root, settings_overrides={"extra": "different"}
        )
    with pytest.raises(cat.CatalogConflictError):
        cat.register_archive(catalog_path, root, purpose="different purpose")


def test_standard_builder_registers_independent_strategies_without_mapping(
    tmp_path: Path,
) -> None:
    first_archive = _archive(
        tmp_path / "alpha",
        strategy_id="alpha_strategy",
        revision="r03",
        run_id="20260102-0001",
    )
    second_archive = _archive(
        tmp_path / "beta",
        strategy_id="beta_strategy",
        revision="r01",
        run_id="20260103-0001",
    )
    catalog_path = tmp_path / "catalog.sqlite"

    alpha = cat.register_archive(
        catalog_path, first_archive, strategy_name="Alpha Strategy"
    )
    beta = cat.register_archive(
        catalog_path, second_archive, strategy_name="Beta Strategy"
    )
    assert alpha["created"] and beta["created"]
    assert alpha["run_pk"] != beta["run_pk"]
    assert alpha["cases"] == beta["cases"] == 2
    assert _catalog_counts(catalog_path) == {
        "strategies": 2,
        "strategy_revisions": 2,
        "runs": 2,
        "cases": 4,
        "case_assets": 6,
        "artifacts": 10,
    }
    with sqlite3.connect(catalog_path) as connection:
        assert connection.execute(
            "SELECT name FROM strategies ORDER BY strategy_id"
        ).fetchall() == [("Alpha Strategy",), ("Beta Strategy",)]
        run_case_pks = connection.execute(
            "SELECT run_pk,case_id,case_pk FROM cases ORDER BY run_pk,case_pk"
        ).fetchall()
    assert run_case_pks


def test_registration_rejects_unverified_archive(tmp_path: Path) -> None:
    failing = _archive(tmp_path / "failing", verification_status="fail")
    with pytest.raises(cat.CatalogValidationError, match="requires a passing"):
        cat.build_standard_registration(failing)

    # A pass status with a failed check is contradictory and rejected.
    contradictory = _archive(tmp_path / "contradictory", failing_check=True)
    with pytest.raises(cat.CatalogValidationError, match="failing checks"):
        cat.build_standard_registration(contradictory)

    # The gate can be relaxed for a deliberate diagnostic-only payload.
    relaxed = cat.build_standard_registration(
        failing, require_verification_passed=False
    )
    assert relaxed.run.settings_json["verification"]["status"] == "fail"


def test_registration_rejects_source_disagreement_and_tampering(
    tmp_path: Path,
) -> None:
    identity = _archive(
        tmp_path / "identity",
        strategy_id="demo_strategy",
        run_key_override="other_strategy/r01/20260101-0001",
    )
    with pytest.raises(cat.CatalogValidationError, match="run_metadata.run_key"):
        cat.build_standard_registration(identity)

    tampered = _archive(tmp_path / "tampered")
    manifest_path = tampered / "research" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["artifacts"][1]["sha256"] = "0" * 64
    _write_json(manifest_path, manifest)
    with pytest.raises(cat.CatalogValidationError, match="sha256 disagrees"):
        cat.build_standard_registration(tampered)

    missing = _archive(tmp_path / "missing")
    (missing / "research" / "summary.csv").unlink()
    with pytest.raises(cat.CatalogValidationError, match="missing from the archive"):
        cat.build_standard_registration(missing)

    no_verification = _archive(tmp_path / "no_verification")
    (no_verification / "research" / "verification.json").unlink()
    with pytest.raises(cat.CatalogValidationError, match="verification is missing"):
        cat.build_standard_registration(no_verification)

    wrong_verification = _archive(tmp_path / "wrong_verification")
    verification_path = (
        wrong_verification / "research" / "verification.json"
    )
    verification = json.loads(
        verification_path.read_text(encoding="utf-8")
    )
    verification["run_key"] = "other_strategy/r01/20260101-0001"
    _write_json(verification_path, verification)
    with pytest.raises(cat.CatalogValidationError, match="verification run_key"):
        cat.build_standard_registration(wrong_verification)

    wrong_schema = _archive(tmp_path / "wrong_schema", schema_version=2)
    with sqlite3.connect(wrong_schema / "research.sqlite") as connection:
        connection.execute("PRAGMA user_version=2")
    with pytest.raises(cat.CatalogValidationError, match="user_version"):
        cat.build_standard_registration(wrong_schema)


def test_explicit_identity_must_agree_with_the_archive(tmp_path: Path) -> None:
    root = _archive(tmp_path / "archive")
    with pytest.raises(cat.CatalogValidationError, match="disagrees"):
        cat.build_standard_registration(root, strategy_id="someone_else")
    with pytest.raises(cat.CatalogValidationError, match="disagrees"):
        cat.build_standard_registration(root, revision="r99")
    with pytest.raises(cat.CatalogValidationError, match="disagrees"):
        cat.build_standard_registration(root, execution_kind="other_runner")

    registration = cat.build_standard_registration(
        root,
        strategy_id="demo_strategy",
        revision="r01",
        execution_kind="python_demo",
        purpose="fixture run",
        spec_path="doc/strategies/demo.md",
        revision_purpose="fixture revision",
        strategy_name="Demo Strategy",
        strategy_description="synthetic",
        started_at_utc="2026-01-01T00:00:00+00:00",
        finished_at_utc="2026-01-01T01:00:00+00:00",
    )
    assert registration.run.purpose == "fixture run"
    assert registration.run.started_at == "2026-01-01T00:00:00+00:00"
    assert registration.run.finished_at == "2026-01-01T01:00:00+00:00"
    assert registration.revision.spec_path == "doc/strategies/demo.md"
    assert registration.revision.purpose == "fixture revision"
    assert registration.strategy.name == "Demo Strategy"
    assert registration.strategy.description == "synthetic"
