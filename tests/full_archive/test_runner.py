"""Fixture tests for the shared FULL Runner lifecycle.

The tests use a synthetic single-asset strategy and temporary directories.
They never read ``stock.db``, the production Catalog or an existing Run.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pandas as pd
import pytest

from backtest_lab.core import Order, Runtime, RuntimeConfig
from backtest_lab.full_archive import runner


class _BuyOnce:
    """Minimal independent strategy: buy once and hold."""

    symbol = "TEST"
    decisions = pd.DataFrame()

    def __init__(self) -> None:
        self._bought = False

    def on_step(self, context):
        if self._bought:
            return []
        self._bought = True
        return [Order("TEST", "buy", 5.0)]


CASE_ID = "TEST__BH"
START = "2020-01-02"
END = "2020-01-10"


def _prices() -> pd.DataFrame:
    index = pd.bdate_range(START, END)
    return pd.DataFrame({"TEST": [100.0 + offset for offset in range(len(index))]}, index=index)


def _metadata(run_key: str) -> dict:
    return {
        "run_key": run_key,
        "strategy_id": "simple_fixture",
        "revision": "r01",
        "execution_kind": "fixture",
        "parent_run_key": None,
        "schema_version": 3,
        "contract_version": "2.1",
        "code_sha": "fixture-code",
        "dirty_source_hash": "fixture-dirty",
        "dependency_versions": {},
        "initial_settings": {"fixture": True},
        "input_fingerprint": "f" * 64,
        "source_basis": "fixture",
        "price_basis": "raw",
        "calendar": "XNYS",
        "timezone": "UTC",
        "fee_slippage_flow_timing": {},
        "metric_definition": {},
        "execution_status": "completed",
    }


def _assets() -> list[dict]:
    return [
        {
            "asset_id": "TEST",
            "asset_key": "TEST",
            "symbol": "TEST",
            "market": "US",
            "currency": "USD",
            "source": "fixture",
            "source_symbol": "TEST",
            "price_basis": "raw",
            "calendar": "XNYS",
        }
    ]


def _input_rows() -> list[dict]:
    rows = []
    for stamp, close in _prices()["TEST"].items():
        rows.append(
            {
                "asset_id": "TEST",
                "timestamp": stamp.strftime("%Y-%m-%d"),
                "close": float(close),
                "open": float(close),
                "high": float(close) * 1.01,
                "low": float(close) * 0.99,
                "volume": 1_000.0,
            }
        )
    return rows


def _execution(calls: dict) -> runner.RunExecution:
    def execute(context: runner.RunContext) -> runner.ExecutionResult:
        calls["execute"] = calls.get("execute", 0) + 1
        writer = context.writer
        writer.initialize(_metadata(context.run_key), _assets(), _input_rows())
        writer.register_case(
            {
                "case_id": CASE_ID,
                "label": "Buy Once",
                "kind": "BH",
                "strategy_id": "simple_fixture",
                "revision": "r01",
                "parameters_json": {},
                "start_date": START,
                "end_date": END,
                "currency": "USD",
                "initial_cash": 100_000.0,
                "initial_performance": 100.0,
                "metric_basis": "fixture total return",
            },
            case_assets=[{"case_id": CASE_ID, "asset_id": "TEST", "role": "trade"}],
            benchmarks=[],
        )
        strategy = _BuyOnce()
        result = Runtime(
            strategy, 100_000.0, RuntimeConfig(fee_rate=0.0, slippage_bps=0.0)
        ).run(
            _prices(),
            observer=context.writer.observer(CASE_ID, strategy),
        )
        writer.finish_case(CASE_ID, result, {"cost_total": 0.0})
        return runner.ExecutionResult(case_ids=(CASE_ID,), expected_cases=1)

    return runner.RunExecution(
        fingerprint="a" * 64,
        run=execute,
        expected_cases=1,
        documents=runner.DocumentSpec(
            execution={"requested_start": START, "requested_end": END},
            inputs={"source": "fixture"},
        ),
    )


def _request(root: Path, run_id: str = "20990101-0001") -> runner.RunRequest:
    return runner.RunRequest(
        strategy_id="simple_fixture",
        revision="r01",
        run_root=root,
        requested_run_id=run_id,
    )


@pytest.mark.parametrize(
    "run_id",
    ["../20990101-0001", r"..\20990101-0001", r"C:\outside\20990101-0001",
     "/outside/20990101-0001", "", "２０９９０１０１-０００１"],
)
def test_requested_run_id_rejected_before_path_lookup(tmp_path: Path, run_id: str) -> None:
    root = tmp_path / "runs"
    with pytest.raises(runner.RunConflictError, match="YYYYMMDD-NNNN"):
        runner.run_full(_request(root, run_id), _execution({}), register=False)
    assert not root.exists()


def test_requested_run_id_rejects_symlink_outside_root(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (root / "20990101-0001").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks unavailable")
    with pytest.raises(runner.RunConflictError, match="escapes"):
        runner.run_full(_request(root), _execution({}), register=False)


def test_legacy_blocked_manifest_recovery_fails_closed(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    catalog = tmp_path / "catalog.sqlite"
    catalog.mkdir()
    with pytest.raises(runner.RunCatalogError):
        runner.run_full(_request(root), _execution({}), catalog_path=catalog)
    final = root / "20990101-0001"
    manifest_path = final / "research" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["status"] = "blocked"
    manifest["integration"] = {"catalog_registration": "failed"}
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    marker_path = final / "staging.json"
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    marker["manifest"]["sha256"] = runner._sha256_file(manifest_path)
    marker_path.write_text(json.dumps(marker), encoding="utf-8")
    original = manifest_path.read_bytes()
    stable = (final / "catalog-manifest.json").read_bytes()
    with pytest.raises(runner.RunCatalogError):
        runner.recover_registration(
            final, catalog, strategy_id="simple_fixture", revision="r01"
        )
    assert manifest_path.read_bytes() == original
    assert (final / "catalog-manifest.json").read_bytes() == stable


def test_stage_resume_skips_completed_execution(tmp_path: Path) -> None:
    run_root = tmp_path / "runs"
    calls: dict[str, int] = {}
    first = runner.run_full(
        _request(run_root),
        _execution(calls),
        finalize=False,
        register=False,
    )
    assert first.status == "staged"
    assert first.case_ids == (CASE_ID,)
    assert calls["execute"] == 1
    research = Path(first.research_dir)
    assert sorted(path.name for path in research.iterdir()) == [
        "annual.csv",
        "manifest.json",
        "summary.csv",
        "verification.json",
    ]
    assert first.verification["status"] == "pass"

    # A damaged export is the only failed stage; execution is not repeated.
    (research / "summary.csv").write_text("tampered\n", encoding="utf-8")
    second = runner.run_full(
        _request(run_root),
        _execution(calls),
        finalize=False,
        register=False,
    )
    assert second.status == "staged"
    assert second.resumed is True
    assert calls["execute"] == 1
    summary = (research / "summary.csv").read_text(encoding="utf-8")
    assert summary.startswith("case_id")

    staging = Path(second.staging_dir or "")
    marker = json.loads((staging / "staging.json").read_text(encoding="utf-8"))
    assert marker["stages"]["execute"]["status"] == "completed"
    assert marker["stages"]["export"]["status"] == "completed"


@pytest.mark.parametrize("rerun", ["disabled_resume", "changed_database"])
def test_reexecution_invalidates_old_validation(tmp_path: Path, rerun: str) -> None:
    root = tmp_path / "runs"
    calls = {}
    execution = _execution(calls)
    first = runner.run_full(_request(root), execution, finalize=False, register=False)
    if rerun == "changed_database":
        with closing(sqlite3.connect(first.database)) as connection:
            with connection:
                connection.execute("UPDATE case_state SET nav=nav+1 WHERE is_prestart=1")

    def reject(context):
        return {"status": "fail", "checks": [{"check_id": "fixture:reject", "status": "fail"}]}

    with pytest.raises(runner.RunVerificationError, match="fixture:reject"):
        runner.run_full(
            _request(root), replace(execution, validate=reject),
            finalize=False, register=False, resume=rerun != "disabled_resume",
        )
    assert calls["execute"] == 2
    marker = runner.read_stage_state(first.staging_dir)
    assert marker["stages"]["validate"]["verification_status"] == "fail"
    assert "document" not in marker["stages"]
    assert "manifest" not in marker
    with pytest.raises(runner.RunConflictError, match="new run id"):
        runner.run_full(_request(root), execution, finalize=False, register=False)
    assert calls["execute"] == 2


def test_reexecution_discards_downstream_evidence_on_failure(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    execution = _execution({})
    first = runner.run_full(_request(root), execution, finalize=False, register=False)

    def fail(context):
        raise RuntimeError("execution interrupted")

    with pytest.raises(RuntimeError, match="interrupted"):
        runner.run_full(
            _request(root), replace(execution, run=fail),
            finalize=False, register=False, resume=False,
        )
    marker = runner.read_stage_state(first.staging_dir)
    assert set(marker["stages"]) == {"execute"}
    assert not {"database", "manifest", "verification", "catalog"} & marker.keys()




def test_custom_validator_cannot_bypass_accounting(tmp_path: Path) -> None:
    execution = _execution({})

    def corrupt_export(context):
        result = runner.default_export(context)
        with sqlite3.connect(context.db_path) as connection:
            connection.execute("UPDATE case_state SET nav=nav+1 WHERE is_prestart=1")
        return result

    def custom_validate(context):
        return {"status": "pass", "checks": [{"check_id": "custom:pass", "status": "pass"}],
                "expected_cases": 1}

    with pytest.raises(runner.RunVerificationError, match="accounting:"):
        runner.run_full(
            _request(tmp_path / "runs"),
            replace(execution, export=corrupt_export, validate=custom_validate),
            finalize=False, register=False,
        )


def test_custom_validator_checks_are_combined(tmp_path: Path) -> None:
    execution = replace(
        _execution({}),
        validate=lambda context: {
            "status": "pass", "expected_cases": 1,
            "checks": [{"check_id": "custom:pass", "status": "pass"}],
        },
    )
    result = runner.run_full(_request(tmp_path / "runs"), execution,
                             finalize=False, register=False)
    checks = {check["check_id"] for check in result.verification["checks"]}
    assert {"db:integrity", "db:foreign_keys", "db:schema", "accounting:nav",
            "custom:pass"} <= checks


def test_finalize_registers_without_recomputing_cases(tmp_path: Path) -> None:
    run_root = tmp_path / "runs"
    catalog = tmp_path / "catalog.sqlite"
    from backtest_lab.full_archive import catalog as catalog_module

    catalog_module.initialize_catalog(catalog)
    calls: dict[str, int] = {}
    staged = runner.run_full(
        _request(run_root),
        _execution(calls),
        finalize=False,
        register=False,
    )
    assert staged.status == "staged"

    completed = runner.run_full(
        _request(run_root),
        _execution(calls),
        finalize=True,
        register=True,
        catalog_path=catalog,
    )
    assert completed.status == "completed"
    assert completed.archived is True
    assert calls["execute"] == 1
    final = Path(completed.final_dir or "")
    assert final.is_dir()
    assert (final / "catalog-manifest.json").is_file()
    manifest = json.loads((final / "research" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "completed"
    assert manifest["archived"] is True
    connection = sqlite3.connect(catalog)
    try:
        assert connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM cases").fetchone()[0] == 1
    finally:
        connection.close()

    again = runner.run_full(
        _request(run_root),
        _execution(calls),
        finalize=True,
        register=True,
        catalog_path=catalog,
    )
    assert again.status == "completed"
    assert again.resumed is True
    assert calls["execute"] == 1


def test_catalog_failure_retry_does_not_recompute_cases(tmp_path: Path) -> None:
    run_root = tmp_path / "runs"
    invalid_catalog = tmp_path / "catalog.sqlite"
    invalid_catalog.mkdir()
    calls: dict[str, int] = {}
    with pytest.raises(runner.RunCatalogError):
        runner.run_full(
            _request(run_root),
            _execution(calls),
            finalize=True,
            register=True,
            catalog_path=invalid_catalog,
        )
    assert calls["execute"] == 1
    final = run_root / "20990101-0001"
    assert final.is_dir()
    marker = json.loads((final / "staging.json").read_text(encoding="utf-8"))
    assert marker["status"] == "failed"
    manifest = json.loads((final / "research" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "completed"
    original_manifest = (final / "research" / "manifest.json").read_bytes()
    assert original_manifest == (final / "catalog-manifest.json").read_bytes()
    evidence = json.loads((final / "catalog-registration.json").read_text(encoding="utf-8"))
    assert evidence["status"] == "failed"

    invalid_catalog.rmdir()
    from backtest_lab.full_archive import catalog as catalog_module

    catalog_module.initialize_catalog(invalid_catalog)
    recovered = runner.run_full(
        _request(run_root),
        _execution(calls),
        finalize=True,
        register=True,
        catalog_path=invalid_catalog,
    )
    assert recovered.status == "completed"
    assert recovered.resumed is True
    assert calls["execute"] == 1
    assert (final / "research" / "manifest.json").read_bytes() == original_manifest
    connection = sqlite3.connect(invalid_catalog)
    try:
        assert connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
    finally:
        connection.close()

    # Later resumes preserve the same completed manifest.
    stable = runner.run_full(
        _request(run_root),
        _execution(calls),
        finalize=True,
        register=True,
        catalog_path=invalid_catalog,
    )
    assert stable.status == "completed"
    assert stable.resumed is True
    assert calls["execute"] == 1


def test_recover_registration_refuses_modified_archive(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    catalog = tmp_path / "catalog.sqlite"
    catalog.mkdir()
    with pytest.raises(runner.RunCatalogError):
        runner.run_full(_request(root), _execution({}), catalog_path=catalog)
    final = root / "20990101-0001"
    manifest = final / "research" / "manifest.json"
    manifest.write_bytes(manifest.read_bytes() + b" ")
    modified = manifest.read_bytes()
    with pytest.raises(runner.RunImmutabilityError):
        runner.recover_registration(
            final, catalog, strategy_id="simple_fixture", revision="r01"
        )
    assert manifest.read_bytes() == modified


def test_recover_registration_preserves_manifest(tmp_path: Path) -> None:
    from backtest_lab.full_archive import catalog as catalog_module

    root = tmp_path / "runs"
    catalog = tmp_path / "catalog.sqlite"
    catalog.mkdir()
    calls = {}
    with pytest.raises(runner.RunCatalogError):
        runner.run_full(_request(root), _execution(calls), catalog_path=catalog)
    final = root / "20990101-0001"
    manifest = final / "research" / "manifest.json"
    original = manifest.read_bytes()
    catalog.rmdir()
    catalog_module.initialize_catalog(catalog)
    runner.recover_registration(
        final, catalog, strategy_id="simple_fixture", revision="r01"
    )
    assert manifest.read_bytes() == original
    assert calls["execute"] == 1
    assert runner.read_stage_state(final)["stages"]["register"]["status"] == "completed"


def test_completed_archive_is_immutable(tmp_path: Path) -> None:
    run_root = tmp_path / "runs"
    catalog = tmp_path / "catalog.sqlite"
    from backtest_lab.full_archive import catalog as catalog_module

    catalog_module.initialize_catalog(catalog)
    calls: dict[str, int] = {}
    completed = runner.run_full(
        _request(run_root),
        _execution(calls),
        finalize=True,
        register=True,
        catalog_path=catalog,
    )
    database = Path(completed.database)
    database.write_bytes(b"tampered")
    with pytest.raises(runner.RunImmutabilityError):
        runner.run_full(
            _request(run_root),
            _execution(calls),
            finalize=True,
            register=True,
            catalog_path=catalog,
        )
    assert calls["execute"] == 1
