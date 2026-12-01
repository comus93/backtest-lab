"""Synthetic contract and safety tests for the optimized 0007 orchestrator.

Every fixture is tiny and local.  The tests never touch the real 20261129-0005
archive, the blocked 20261129-0006 staging database, the network, a strategy or
the reporting modules.  Shared stages are injected through ``PipelineDependencies``.
"""

from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
from datetime import date, timedelta
from pathlib import Path

import pytest

from backtest_lab.full_archive import optimized_pipeline as pipeline
from backtest_lab.full_archive.optimized_pipeline import (
    COPIED_CORE,
    DIAGNOSTIC_FILES,
    JOB_ID,
    RESEARCH_CORE,
    PipelineConflictError,
    PipelineDependencies,
    PipelineVerificationError,
    _benchmark_database,
    _bounded_json,
    _performance_block,
    build_optimized_archive,
)

CASE_IDS = ("SPY_BASE", "SPY_CONTRA2", "SPY_FIX")
SOURCE_RUN_ID = "20261129-0005"
UPSTREAM_RUN_ID = "20261129-0006"
VISUAL_VERIFICATION = {
    "status": "verified",
    "method": "interactive_browser",
    "verified_at_utc": "2026-11-29T00:00:00+00:00",
    "checked_pages": ["SPY", "QQQ", "GLD"],
    "evidence": "synthetic interactive browser review",
}


# ---------------------------------------------------------------------------
# tiny archive fixtures
# ---------------------------------------------------------------------------


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )


def _write_csv(path: Path, header, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(list(header))
        for row in rows:
            writer.writerow(list(row))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _dates(points: int) -> list[str]:
    start = date(2020, 1, 1)
    return [(start + timedelta(days=index)).isoformat() for index in range(points)]


def _make_database(path: Path, *, points: int = 300) -> None:
    connection = sqlite3.connect(str(path))
    try:
        connection.executescript(
            """
            CREATE TABLE case_catalog (
                case_id TEXT PRIMARY KEY,
                case_kind TEXT,
                benchmark_case_id TEXT
            );
            CREATE TABLE assets (symbol TEXT PRIMARY KEY);
            CREATE TABLE equity_curves (
                case_id TEXT,
                timestamp TEXT,
                equity REAL,
                performance_index REAL,
                PRIMARY KEY (case_id, timestamp)
            );
            CREATE TABLE fills (
                case_id TEXT,
                timestamp TEXT,
                notional REAL,
                fee REAL,
                cost REAL
            );
            """
        )
        connection.executemany(
            "INSERT INTO assets (symbol) VALUES (?)",
            [("SPY",), ("QQQ",), ("GLD",), ("EWJ",)],
        )
        timestamps = _dates(points)
        for case_id in CASE_IDS:
            kind = "CONTRA2" if "CONTRA" in case_id else ("BH" if case_id.endswith("BASE") else "FIX")
            benchmark = "SPY_BASE" if kind == "CONTRA2" else None
            connection.execute(
                "INSERT INTO case_catalog (case_id, case_kind, benchmark_case_id) VALUES (?, ?, ?)",
                (case_id, kind, benchmark),
            )
            curve = []
            fills = []
            for index, timestamp in enumerate(timestamps):
                performance_index = 100.0 + index * 0.1
                curve.append(
                    (case_id, timestamp, 1_000_000.0 + index * 100.0, performance_index)
                )
                if index and index % 50 == 0:
                    fills.append((case_id, timestamp, 10_000.0, 1.5, 3.5))
            connection.executemany(
                "INSERT INTO equity_curves (case_id, timestamp, equity, performance_index) "
                "VALUES (?, ?, ?, ?)",
                curve,
            )
            connection.executemany(
                "INSERT INTO fills (case_id, timestamp, notional, fee, cost) "
                "VALUES (?, ?, ?, ?, ?)",
                fills,
            )
        connection.commit()
    finally:
        connection.close()


def _make_prior_publication(root: Path) -> None:
    prior = root / "20261128-0001"
    publication = prior / "publication" / "preview"
    publication.mkdir(parents=True)
    (publication / "SPY.html").write_text(
        "<html><body>prior rendered SPY page</body></html>\n", encoding="utf-8"
    )
    _write_json(
        prior / "research" / "manifest.json",
        {
            "run_id": "20261128-0001",
            "publication": {
                "render_seconds": 0.5,
                "pages": {
                    "SPY": {"render_seconds": 0.4, "bytes": (publication / "SPY.html").stat().st_size}
                },
            },
        },
    )


def _make_source_run(root: Path) -> Path:
    source = root / SOURCE_RUN_ID
    source.mkdir(parents=True)
    _write_json(
        source / "manifest.json",
        {
            "schema_version": 1,
            "run_id": SOURCE_RUN_ID,
            "strategy_id": pipeline.STRATEGY_ID,
            "revision": pipeline.REVISION,
            "config": {"initial_cash_usd": 1_000_000.0, "currency": "USD"},
        },
    )
    _write_json(
        source / "verification.json",
        {"run_id": SOURCE_RUN_ID, "status": "passed", "checks": []},
    )
    _write_csv(
        source / "case_catalog.csv",
        ("case_id", "case_kind", "benchmark_case_id"),
        [(case_id, "FIX", "") for case_id in CASE_IDS],
    )
    return source


def _make_upstream(root: Path) -> tuple[Path, Path]:
    staging = root / f".{UPSTREAM_RUN_ID}.staging"
    research = staging / "research"
    research.mkdir(parents=True)
    source_db = staging / "research.sqlite"
    _make_database(source_db)

    _write_csv(
        research / "summary.csv",
        ("case_id", "asset_id", "strategy_label", "case_kind", "start_date"),
        [(case_id, "SPY", "synthetic", "FIX", "2020-01-01") for case_id in CASE_IDS],
    )
    _write_csv(
        research / "comparison.csv",
        ("comparison_id", "left_case_id", "right_case_id", "cagr_diff"),
        [("CT1", "SPY_FIX", "SPY_BASE", "-0.01")],
    )
    _write_csv(
        research / "annual.csv",
        ("case_id", "year", "return", "max_drawdown"),
        [(case_id, "2020", "0.10", "-0.05") for case_id in CASE_IDS],
    )
    for bad_name in DIAGNOSTIC_FILES:
        _write_csv(
            research / bad_name,
            ("case_id", "value"),
            [(case_id, bad_name) for case_id in CASE_IDS],
        )

    artifacts = []
    for name in COPIED_CORE + DIAGNOSTIC_FILES:
        path = research / name
        artifacts.append(
            {
                "path": f"research/{name}",
                "bytes": path.stat().st_size,
                "sha256": _sha256(path),
                "rows": len(CASE_IDS),
                "status": "completed",
                "role": "research_output",
            }
        )
    _write_json(
        research / "manifest.json",
        {
            "contract_version": "1.1",
            "profile": "FULL",
            "schema_version": 1,
            "run_id": UPSTREAM_RUN_ID,
            "strategy_id": pipeline.STRATEGY_ID,
            "revision": pipeline.REVISION,
            "mode": "migration",
            "status": "blocked",
            "cases": {"count": len(CASE_IDS), "case_kinds": {"BH": 1, "CONTRA2": 1, "FIX": 1}},
            "execution": {
                "currency": "USD",
                "initial_nav": 1_000_000.0,
                "requested_start": "2020-01-01",
                "requested_end": "2020-10-31",
            },
            "inputs": {"symbols": ["SPY"], "files": []},
            "analysis_rules": {"exporter_version": "synthetic"},
            "artifacts": artifacts,
        },
    )
    _write_json(
        research / "verification.json",
        {
            "run_id": UPSTREAM_RUN_ID,
            "contract_version": "1.1",
            "status": "blocked",
            "checks": [],
            "limitations": [],
        },
    )
    return source_db, research


# ---------------------------------------------------------------------------
# fake shared stages
# ---------------------------------------------------------------------------


class FakeStages:
    def __init__(
        self,
        *,
        verify_fail: bool = False,
        omit_underperformance: bool = False,
        leak_contrarian: bool = False,
        write_weakness: bool = False,
    ) -> None:
        self.verify_fail = verify_fail
        self.omit_underperformance = omit_underperformance
        self.leak_contrarian = leak_contrarian
        self.write_weakness = write_weakness
        self.build_calls = 0
        self.validate_calls = 0
        self.periods_calls = 0
        self.verify_calls = 0
        self.render_calls = 0

    def build(self, source_db: Path, dest_db: Path, source_dir: Path, **kwargs):
        self.build_calls += 1
        assert kwargs.get("run_id") == "20261129-0007"
        assert Path(source_db).is_file()
        assert Path(source_dir).is_dir()
        assert not Path(dest_db).exists()
        _make_database(Path(dest_db), points=300)
        return {
            "status": "completed",
            "version": "synthetic-optimized-1",
            "counts": {"case_catalog": len(CASE_IDS)},
        }

    def validate(self, source_db: Path, dest_db: Path, source_dir: Path):
        self.validate_calls += 1
        assert Path(dest_db).is_file()
        return {
            "status": "passed",
            "version": "synthetic-validate-1",
            "checks": [
                {
                    "check_id": "synthetic:archive",
                    "status": "pass",
                    "expected": "same values",
                    "actual": "same values",
                    "evidence": "synthetic validation",
                }
            ],
        }

    def periods(self, db_path: Path, research_dir: Path):
        self.periods_calls += 1
        _write_csv(
            Path(research_dir) / "regime.csv",
            ("case_id", "regime_id", "rule_id", "n_observations"),
            [(case_id, "E01", "event_registry_v1", "100") for case_id in CASE_IDS],
        )
        if not self.omit_underperformance:
            _write_csv(
                Path(research_dir) / "underperformance_periods.csv",
                ("event_id", "case_id", "method", "rank", "start_date", "end_date"),
                [
                    ("A:SPY_FIX:1", "SPY_FIX", "A", "1", "2020-01-01", "2020-02-01"),
                    ("B:SPY_FIX:252:1", "SPY_FIX", "B:252", "1", "2020-01-01", "2020-03-01"),
                ],
            )
        if self.write_weakness:
            _write_csv(
                Path(research_dir) / "weakness_events.csv",
                ("event_id", "case_id"),
                [("legacy", "SPY_FIX")],
            )
        _write_csv(
            Path(research_dir) / "relative_paths.csv",
            ("case_id", "date", "relative_performance", "relative_drawdown"),
            [("SPY_FIX", "2020-01-01", "0.0", "0.0")],
        )
        return {
            "status": "completed",
            "version": "synthetic-periods-1",
            "checks": [
                {
                    "check_id": "synthetic:periods",
                    "status": "pass",
                    "expected": "approved rules",
                    "actual": "approved rules",
                    "evidence": "synthetic period analysis",
                }
            ],
            "analysis_rules": {
                "regime": {"registry_version": "event_registry_v1", "overlap": True},
                "underperformance": {
                    "methods": ["A:relative_drawdown", "B:21/63/126/252"],
                    "top_n": 3,
                },
            },
        }

    def verify(
        self,
        source_db: Path,
        dest_db: Path,
        source_dir: Path,
        research_dir: Path,
        **kwargs,
    ):
        self.verify_calls += 1
        require_documents = bool(kwargs.get("require_documents", True))
        if self.verify_fail:
            return {
                "status": "failed",
                "version": "synthetic-verify-1",
                "checks": [
                    {
                        "check_id": "synthetic:reconciliation",
                        "status": "fail",
                        "expected": "equal",
                        "actual": "mismatch",
                        "evidence": "synthetic failure",
                    }
                ],
            }
        required = list(RESEARCH_CORE) if require_documents else [
            name for name in RESEARCH_CORE if name not in {"manifest.json", "verification.json"}
        ]
        missing = [
            name for name in required if not (Path(research_dir) / name).is_file()
        ]
        return {
            "status": "passed",
            "version": "synthetic-verify-1",
            "checks": [
                {
                    "check_id": "synthetic:reconciliation",
                    "status": "pass" if not missing else "fail",
                    "expected": "all research outputs",
                    "actual": missing or "present",
                    "evidence": "synthetic verification",
                }
            ],
        }

    def render(self, database: Path, research_dir: Path, out_dir: Path):
        self.render_calls += 1
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "index.html").write_text(
            "<html><body>local preview</body></html>\n", encoding="utf-8"
        )
        pages = {
            "index": {
                "path": str(out_dir / "index.html"),
                "bytes": (out_dir / "index.html").stat().st_size,
                "cases": 0,
                "excluded": [],
                "seconds": 0.005,
            }
        }
        for symbol in ("SPY", "QQQ", "GLD"):
            target = out_dir / f"{symbol}.html"
            target.write_text(
                f"<html><body>{symbol}</body></html>\n", encoding="utf-8"
            )
            pages[symbol] = {
                "path": str(target),
                "bytes": target.stat().st_size,
                "cases": 1,
                "excluded": ["SPY_CONTRA2"],
                "seconds": 0.01,
            }
        if self.leak_contrarian:
            (out_dir / "leak.html").write_text(
                "<html><body>CASE SPY_CONTRA2 SHOULD NOT APPEAR</body></html>\n",
                encoding="utf-8",
            )
        return {
            "status": "completed",
            "version": "synthetic-reporting-1",
            "included_symbols": ["SPY", "QQQ", "GLD"],
            "excluded_case_kinds": ["CONTRA2"],
            "files": 4,
            "pages": pages,
            "seconds": 0.04,
        }

    def dependencies(self) -> PipelineDependencies:
        return PipelineDependencies(
            build_optimized=self.build,
            validate_optimized=self.validate,
            build_analysis=self.periods,
            verify=self.verify,
            render_pages=self.render,
        )


@pytest.fixture()
def archive(tmp_path):
    source = _make_source_run(tmp_path)
    source_db, upstream_research = _make_upstream(tmp_path)
    _make_prior_publication(tmp_path)
    return {
        "root": tmp_path,
        "source": source,
        "source_db": source_db,
        "upstream_research": upstream_research,
        "stages": FakeStages(),
    }


def _build(archive, stages=None, **overrides):
    overrides.setdefault("visual_verification", VISUAL_VERIFICATION)
    return build_optimized_archive(
        archive["source"],
        archive["source_db"],
        archive["upstream_research"],
        run_id=overrides.pop("run_id", "20261129-0007"),
        dependencies=(stages or archive["stages"]).dependencies(),
        test_results=overrides.pop(
            "test_results", {"status": "passed", "passed": 120, "failed": 0}
        ),
        **overrides,
    )


# ---------------------------------------------------------------------------
# happy path contract
# ---------------------------------------------------------------------------


def test_end_to_end_writes_seven_core_outputs_and_manifest_v12(archive):
    result = _build(archive)

    assert result.status == "completed"
    assert result.reused is False
    assert result.final_dir.is_dir()
    assert not result.staging_dir.exists()  # type: ignore[union-attr]

    manifest = json.loads((result.final_dir / "research" / "manifest.json").read_text("utf-8"))
    verification = json.loads(
        (result.final_dir / "research" / "verification.json").read_text("utf-8")
    )
    assert manifest["contract_version"] == "1.2"
    assert manifest["status"] == "completed"
    assert manifest["run_id"] == "20261129-0007"
    assert manifest["job"]["job_id"] == JOB_ID
    assert manifest["job"]["retry_of_prior_job"] is False
    assert manifest["lineage"]["strategy_reexecuted"] is False
    assert manifest["lineage"]["new_strategy_run"] is False
    assert manifest["lineage"]["source"]["run_id"] == SOURCE_RUN_ID
    assert manifest["lineage"]["upstream"]["run_id"] == UPSTREAM_RUN_ID
    assert manifest["lineage"]["upstream"]["database_sha256"] == _sha256(archive["source_db"])
    assert manifest["backup"]["offhost_backup"] is False
    assert manifest["promotion"]["status"] == "ready"
    assert manifest["promotion"]["atomic_rename"] is True

    research = result.final_dir / "research"
    assert {path.name for path in research.iterdir()} == set(RESEARCH_CORE) | set(
        DIAGNOSTIC_FILES
    ) | {"relative_paths.csv"}
    assert not (research / "weakness_events.csv").exists()
    assert (research / "underperformance_periods.csv").is_file()

    for name in COPIED_CORE + DIAGNOSTIC_FILES:
        assert (research / name).read_bytes() == (
            archive["upstream_research"] / name
        ).read_bytes()

    artifact_paths = {item["path"] for item in manifest["artifacts"]}
    assert "research.sqlite" in artifact_paths
    assert "research/verification.json" in artifact_paths
    assert "research/manifest.json" not in artifact_paths
    assert all(
        f"research/{name}" in artifact_paths for name in RESEARCH_CORE if name != "manifest.json"
    )
    assert any(path.startswith("publication/preview/") for path in artifact_paths)

    assert manifest["optimization"]["dbstat"]["before"]["dbstat_bytes"] >= 0
    assert manifest["optimization"]["dbstat"]["after"]["dbstat_bytes"] >= 0
    assert manifest["optimization"]["dbstat"]["file_bytes"]["before"] > 0
    assert manifest["optimization"]["dbstat"]["file_bytes"]["after"] > 0
    assert manifest["optimization"]["performance"]["workload"]["id"] == (
        pipeline.PERFORMANCE_WORKLOAD_ID
    )
    performance = manifest["optimization"]["performance"]
    assert performance["old_0006"]["status"] == "measured"
    assert performance["optimized_0007"]["status"] == "measured"
    assert performance["old_0006"]["curve_load_seconds"] >= 0
    assert performance["optimized_0007"]["curve_load_seconds"] >= 0
    assert performance["user_reported_benchmark"]["comparable_to_measured_workload"] is False
    assert performance["user_reported_benchmark"]["curve_load_seconds"] == 0.480
    assert performance["reference_measurement"]["repetitions"] == 100

    assert manifest["publication"]["files"] >= 4
    assert manifest["publication"]["bytes"] > 0
    assert manifest["publication"]["render_seconds"] >= 0
    assert manifest["publication"]["per_page_seconds_available"] is True
    assert manifest["publication"]["per_page_seconds_total"] == 0.035
    assert manifest["publication"]["pages"]["SPY"]["render_seconds"] == 0.01
    assert manifest["publication"]["prior_baseline"]["status"] == "available"
    assert manifest["publication"]["prior_baseline"]["run_id"] == "20261128-0001"
    assert manifest["publication"]["comparison"]["status"] == "compared"
    assert manifest["publication"]["comparison"]["prior_render_seconds"] == 0.5
    assert manifest["publication"]["comparison"]["prior_bytes"] > 0
    assert any(
        page["file"] == "SPY.html"
        and page["prior_bytes"] is not None
        and page["prior_seconds"] == 0.4
        for page in manifest["publication"]["comparison"]["pages"]
    )
    assert manifest["publication"]["excluded_case_kinds"] == ["CONTRA2"]
    assert set(manifest["publication"]["included_symbols"]) == {"SPY", "QQQ", "GLD"}

    assert manifest["cases"]["all_cases_retained"] is True
    assert manifest["cases"]["optimized_counts"]["case_catalog"] == len(CASE_IDS)
    assert manifest["test_results"]["status"] == "passed"

    assert verification["status"] == "completed"
    assert verification["contract_version"] == "1.2"
    assert verification["failed_checks"] == []
    assert all(check["status"] != "fail" for check in verification["checks"])
    check_ids = {check["check_id"] for check in verification["checks"]}
    assert "pipeline:seven_core_outputs" in check_ids
    assert "pipeline:copied:summary.csv" in check_ids
    assert "performance:workload_measured" in check_ids
    assert "pipeline:no_offhost_backup" in check_ids
    assert "pipeline:no_new_strategy_run" in check_ids
    assert "publication:contrarian_excluded" in check_ids

    marker = json.loads((result.final_dir / "staging.json").read_text("utf-8"))
    assert marker["status"] == "completed"
    assert marker["fingerprint"] == result.fingerprint
    assert marker["promotion"]["atomic_rename"] is True


def test_deterministic_retry_reuses_completed_final_without_rebuild(archive):
    first = _build(archive)
    calls = archive["stages"].build_calls
    second = _build(archive)

    assert second.status == "completed"
    assert second.reused is True
    assert second.reused_from == "final"
    assert second.final_dir == first.final_dir
    assert second.fingerprint == first.fingerprint
    assert archive["stages"].build_calls == calls
    assert not (archive["source"].parent / ".20261129-0007.staging").exists()


def test_stage_only_blocks_unofficial_and_resumes_with_visual_verification(archive):
    first = _build(archive, stage_only=True, visual_verification=None)
    final = archive["source"].parent / "20261129-0007"
    stage = archive["source"].parent / ".20261129-0007.staging"

    assert first.status == "blocked"
    assert first.reused is False
    assert first.summary()["archive_complete"] is False
    assert first.summary()["stage_only"] is True
    assert not final.exists()
    assert stage.is_dir()
    assert first.manifest_path == stage / "research" / "manifest.json"
    blocked_manifest = json.loads(first.manifest_path.read_text("utf-8"))
    blocked_verification = json.loads(
        (stage / "research" / "verification.json").read_text("utf-8")
    )
    assert blocked_manifest["status"] == "blocked"
    assert blocked_manifest["official"] is False
    assert blocked_manifest["stage_only"] is True
    assert blocked_manifest["visual_verification"]["status"] == "pending"
    assert blocked_manifest["promotion"]["status"] == "withheld"
    assert blocked_verification["status"] == "blocked"
    assert blocked_verification["official"] is False
    assert blocked_verification["visual_verification"]["status"] == "pending"
    assert all(check["status"] != "fail" for check in blocked_verification["checks"])
    marker = json.loads((stage / "staging.json").read_text("utf-8"))
    assert marker["status"] == "blocked"
    assert marker["promotion"]["status"] == "withheld"

    calls = archive["stages"].build_calls
    again = _build(archive, stage_only=True, visual_verification=None)
    assert again.status == "blocked"
    assert again.reused is True
    assert again.reused_from == "blocked_stage"
    assert archive["stages"].build_calls == calls
    assert not final.exists()

    resumed = _build(archive, visual_verification=VISUAL_VERIFICATION)
    assert resumed.status == "completed"
    assert resumed.reused is True
    assert resumed.reused_from == "blocked_stage_resume"
    assert archive["stages"].build_calls == calls
    assert resumed.final_dir == final
    assert final.is_dir()
    assert not stage.exists()
    completed_manifest = json.loads(
        (final / "research" / "manifest.json").read_text("utf-8")
    )
    assert completed_manifest["status"] == "completed"
    assert completed_manifest["official"] is True
    assert completed_manifest["stage_only"] is False
    assert completed_manifest["visual_verification"]["status"] == "verified"
    assert completed_manifest["promotion"]["status"] == "ready"


def test_code_hash_change_builds_fresh_sibling_not_stale_stage(archive, monkeypatch):
    first = _build(archive, stage_only=True, visual_verification=None)
    calls = archive["stages"].build_calls
    assert first.status == "blocked"
    first_stage = first.staging_dir
    assert first_stage is not None and first_stage.name == ".20261129-0007.staging"

    original = pipeline._code_hashes()
    changed = {key: dict(value) for key, value in original.items()}
    changed["src/backtest_lab/full_archive/periods.py"] = {
        "bytes": 1,
        "sha256": "0" * 64,
    }
    monkeypatch.setattr(pipeline, "_code_hashes", lambda: changed)

    second = _build(archive, stage_only=True, visual_verification=None)
    assert second.status == "blocked"
    assert second.fingerprint != first.fingerprint
    assert second.staging_dir is not None
    assert second.staging_dir.name == ".20261129-0007.staging-r2"
    assert first_stage.is_dir()
    assert archive["stages"].build_calls == calls + 1


def test_existing_final_with_different_fingerprint_is_a_conflict(archive):
    first = _build(archive)
    manifest_path = first.final_dir / "research" / "manifest.json"
    before = manifest_path.read_bytes()

    source_manifest_path = archive["source"] / "manifest.json"
    source_manifest = json.loads(source_manifest_path.read_text("utf-8"))
    source_manifest["changed_after_build"] = True
    _write_json(source_manifest_path, source_manifest)

    with pytest.raises(PipelineConflictError):
        _build(archive)

    assert manifest_path.read_bytes() == before
    assert first.final_dir.is_dir()


def test_stage_without_marker_is_never_overwritten(archive):
    stage = archive["source"].parent / ".20261129-0007.staging"
    stage.mkdir()
    junk = stage / "junk.txt"
    junk.write_text("keep me\n", encoding="utf-8")

    with pytest.raises(PipelineConflictError):
        _build(archive)

    assert junk.read_text(encoding="utf-8") == "keep me\n"
    assert not (archive["source"].parent / "20261129-0007").exists()
    assert archive["stages"].build_calls == 0


def test_verification_failure_never_promotes(archive):
    archive["stages"] = FakeStages(verify_fail=True)
    with pytest.raises(PipelineVerificationError):
        _build(archive)

    final = archive["source"].parent / "20261129-0007"
    stage = archive["source"].parent / ".20261129-0007.staging"
    assert not final.exists()
    assert stage.is_dir()
    marker = json.loads((stage / "staging.json").read_text("utf-8"))
    assert marker["status"] == "failed"
    failure_manifest = json.loads((stage / "research" / "manifest.json").read_text("utf-8"))
    assert failure_manifest["status"] == "failed"
    assert any(
        check["status"] == "fail"
        for check in json.loads(
            (stage / "research" / "verification.json").read_text("utf-8")
        )["checks"]
    )

    recovered = FakeStages()
    result = _build(archive, stages=recovered)
    assert result.status == "completed"
    assert recovered.build_calls == 1
    assert final.is_dir()
    assert stage.is_dir()
    assert json.loads((stage / "staging.json").read_text("utf-8"))["status"] == "failed"


def test_declared_contrarian_leak_blocks_promotion(archive):
    archive["stages"] = FakeStages(leak_contrarian=True)
    with pytest.raises(PipelineVerificationError):
        _build(archive)

    final = archive["source"].parent / "20261129-0007"
    assert not final.exists()
    verification = json.loads(
        (
            archive["source"].parent
            / ".20261129-0007.staging"
            / "research"
            / "verification.json"
        ).read_text("utf-8")
    )
    failed_ids = {check["check_id"] for check in verification["checks"] if check["status"] == "fail"}
    assert "publication:contrarian_excluded" in failed_ids


def test_missing_underperformance_output_blocks_promotion(archive):
    archive["stages"] = FakeStages(omit_underperformance=True)
    with pytest.raises(PipelineVerificationError):
        _build(archive)

    final = archive["source"].parent / "20261129-0007"
    assert not final.exists()
    verification = json.loads(
        (
            archive["source"].parent
            / ".20261129-0007.staging"
            / "research"
            / "verification.json"
        ).read_text("utf-8")
    )
    failed_ids = {check["check_id"] for check in verification["checks"] if check["status"] == "fail"}
    assert "periods:output:underperformance_periods.csv" in failed_ids
    assert "pipeline:seven_core_outputs" in failed_ids


def test_legacy_weakness_duplicate_blocks_promotion(archive):
    archive["stages"] = FakeStages(write_weakness=True)
    with pytest.raises(PipelineVerificationError):
        _build(archive)

    assert not (archive["source"].parent / "20261129-0007").exists()
    verification = json.loads(
        (
            archive["source"].parent
            / ".20261129-0007.staging"
            / "research"
            / "verification.json"
        ).read_text("utf-8")
    )
    failed_ids = {check["check_id"] for check in verification["checks"] if check["status"] == "fail"}
    assert "periods:weakness_replaced" in failed_ids


# ---------------------------------------------------------------------------
# bounded context, benchmark and provenance details
# ---------------------------------------------------------------------------


def test_cli_json_is_valid_and_bounded():
    payload = {
        "status": "completed",
        "run_id": "20261129-0007",
        "big": "x" * 20_000,
        "checks": [
            {"check_id": f"check:{index}", "evidence": "y" * 2_000}
            for index in range(100)
        ],
    }
    text = _bounded_json(payload)
    assert len(text.encode("utf-8")) <= pipeline.MAX_CLI_BYTES
    parsed = json.loads(text)
    assert parsed["status"] == "completed"
    assert parsed["run_id"] == "20261129-0007"


def test_fixed_performance_workload_measures_both_databases(tmp_path):
    database = tmp_path / "bench.sqlite"
    _make_database(database, points=300)
    measured = _benchmark_database(database)
    assert measured["status"] == "measured"
    assert measured["curve_points"] == 300
    assert measured["curve_load_seconds"] >= 0
    assert measured["hwm_scan_seconds"] >= 0
    assert measured["fill_aggregate_seconds"] >= 0
    assert measured["fill_rows"] > 0

    report = _performance_block(database, database)
    assert report["workload"]["id"] == pipeline.PERFORMANCE_WORKLOAD_ID
    assert report["workload"]["repetitions"] == 100
    assert report["workload"]["window_sessions"] == 252
    assert report["old_0006"]["status"] == "measured"
    assert report["optimized_0007"]["status"] == "measured"
    assert report["user_reported_benchmark"]["comparable_to_measured_workload"] is False
    assert report["user_reported_benchmark"]["detail_query_seconds"] == 0.267
    assert report["reference_measurement"]["curve_load_seconds"] == 0.6734
    assert "different workload" in report["notes"][1]


def test_publication_baseline_unavailable_is_not_invented():
    comparison = pipeline._publication_comparison(
        {"SPY": {"file": "SPY.html", "bytes": 123, "render_seconds": 0.01}},
        {
            "status": "baseline_unavailable",
            "reason": "no prior rendered HTML",
            "bytes": None,
            "render_seconds": None,
            "pages": {},
        },
        current_seconds=0.03,
    )
    assert comparison["status"] == "baseline_unavailable"
    assert comparison["current_bytes"] == 123
    assert comparison["prior"] is None
    assert "no baseline bytes/time are invented" in comparison["note"]


def test_manifest_artifact_hashes_match_closed_files(archive):
    result = _build(archive)
    manifest = json.loads((result.final_dir / "research" / "manifest.json").read_text("utf-8"))

    for item in manifest["artifacts"]:
        path = result.final_dir / item["path"]
        assert path.is_file()
        assert path.stat().st_size == item["bytes"]
        assert _sha256(path) == item["sha256"]


def test_source_and_upstream_hashes_are_archived(archive):
    result = _build(archive)
    manifest = json.loads((result.final_dir / "research" / "manifest.json").read_text("utf-8"))
    source_files = manifest["lineage"]["source"]["files"]
    upstream_files = manifest["lineage"]["upstream"]["files"]

    expected_source = {
        path.relative_to(archive["source"]).as_posix(): _sha256(path)
        for path in archive["source"].rglob("*")
        if path.is_file()
    }
    expected_upstream = {
        path.relative_to(archive["upstream_research"]).as_posix(): _sha256(path)
        for path in archive["upstream_research"].rglob("*")
        if path.is_file()
    }
    assert {key: value["sha256"] for key, value in source_files.items()} == expected_source
    assert {key: value["sha256"] for key, value in upstream_files.items()} == expected_upstream
    assert manifest["lineage"]["source"]["locator"] == str(archive["source"])
    assert manifest["lineage"]["upstream"]["database_locator"] == str(archive["source_db"])
