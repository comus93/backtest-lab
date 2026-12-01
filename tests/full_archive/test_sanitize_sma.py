"""Synthetic tests for the crash-safe SMA residue sanitizer.

The fixtures are tiny staged candidates with the physical Run v3 tables needed
by the sanitizer.  No production archive, Runtime, strategy or network path is
used.  Assertions inspect bounded result/document metadata and the approved
JSON delta only.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import stat
from pathlib import Path
from typing import Any, Mapping

import pytest

import backtest_lab.full_archive.sanitize_sma as sm
from backtest_lab.full_archive.sanitize_sma import (
    SmaSanitizerConflictError,
    SmaSanitizerNoResidueError,
    SmaSanitizerUnsupportedResidueError,
    clean_decoded_sma,
    is_computed_sma_member,
    sanitize_sma_json,
    sanitize_sma_staging,
)

RUN_ID = "20261201-0002"
RUN_KEY = "gold_trend_research/r01/20261201-0002"
CASE_ID = "AAA__SMA105_LONG"

DDL = """
PRAGMA user_version=3;
CREATE TABLE run_metadata(
    key TEXT PRIMARY KEY, value_json TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE cases(
    case_pk INTEGER PRIMARY KEY, case_id TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL, kind TEXT NOT NULL,
    parameters_json TEXT NOT NULL DEFAULT '{}',
    metrics_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE decisions(
    case_pk INTEGER NOT NULL, decision_id INTEGER NOT NULL,
    timestamp TEXT, decision_type TEXT, reason TEXT, target_exposure REAL,
    details_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY(case_pk, decision_id)
) WITHOUT ROWID;
CREATE TABLE indicator_series(
    series_pk INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL,
    asset_pk INTEGER NOT NULL, indicator_name TEXT NOT NULL,
    parameters_json TEXT NOT NULL, input_hash TEXT NOT NULL,
    warmup_start TEXT, calculation_start TEXT, calculation_end TEXT,
    algorithm_version TEXT NOT NULL
);
CREATE TABLE case_indicator_series(
    case_pk INTEGER NOT NULL, series_pk INTEGER NOT NULL,
    PRIMARY KEY(case_pk, series_pk)
) WITHOUT ROWID;
"""


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tree_hashes(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): _sha(path)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def _csv_bytes() -> bytes:
    return b"case_id,value\nAAA,1\n"


def _build_source(
    tmp_path: Path,
    decisions: list[tuple[int, int, str]],
    *,
    metrics_json: str = "{}",
    extra_tables: Mapping[str, str] | None = None,
) -> Path:
    root = tmp_path / f".{RUN_ID}.native-staging"
    root.mkdir()
    research = root / "research"
    research.mkdir()

    database = root / "research.sqlite"
    connection = sqlite3.connect(database)
    try:
        connection.executescript(DDL)
        connection.execute(
            "INSERT INTO run_metadata(key, value_json) VALUES(?, ?)",
            ("schema_version", "3"),
        )
        connection.execute(
            "INSERT INTO cases(case_pk, case_id, label, kind, parameters_json, metrics_json) "
            "VALUES(?, ?, ?, ?, ?, ?)",
            (
                1,
                CASE_ID,
                "SMA105 LONG",
                "SMA105",
                json.dumps({"sma_days": 105}, separators=(",", ":")),
                metrics_json,
            ),
        )
        connection.execute(
            "INSERT INTO indicator_series(series_pk, fingerprint, asset_pk, "
            "indicator_name, parameters_json, input_hash, warmup_start, "
            "calculation_start, calculation_end, algorithm_version) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                1,
                "a" * 64,
                1,
                "sma105",
                json.dumps(
                    {
                        "days": 105,
                        "sma": 105,
                        "sma_days": 105,
                        "input_field": "reference_close",
                    },
                    separators=(",", ":"),
                ),
                "b" * 64,
                "2007-01-03",
                "2007-06-05",
                "2026-11-20",
                "sma105.v1|code:" + "c" * 64,
            ),
        )
        connection.execute(
            "INSERT INTO indicator_series(series_pk, fingerprint, asset_pk, "
            "indicator_name, parameters_json, input_hash, warmup_start, "
            "calculation_start, calculation_end, algorithm_version) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                2,
                "d" * 64,
                1,
                "line_break_3",
                json.dumps(
                    {"min_confirmed_blocks": 3, "reversal_lines": 3},
                    separators=(",", ":"),
                ),
                "b" * 64,
                "2007-01-03",
                "2007-06-05",
                "2026-11-20",
                "line_break_3.v1|code:" + "e" * 64,
            ),
        )
        connection.execute(
            "INSERT INTO case_indicator_series(case_pk, series_pk) VALUES(1, 1)"
        )
        connection.execute(
            "INSERT INTO case_indicator_series(case_pk, series_pk) VALUES(1, 2)"
        )
        for case_pk, decision_id, details in decisions:
            connection.execute(
                "INSERT INTO decisions(case_pk, decision_id, timestamp, "
                "decision_type, details_json) VALUES(?, ?, ?, ?, ?)",
                (
                    case_pk,
                    decision_id,
                    f"2020-01-{decision_id:02d}",
                    "monthly",
                    details,
                ),
            )
        if extra_tables:
            for statement in extra_tables.values():
                connection.execute(statement)
        connection.commit()
    finally:
        connection.close()

    csv_artifacts: list[dict[str, Any]] = [
        {
            "path": "research.sqlite",
            "kind": "run_database",
            "bytes": database.stat().st_size,
            "sha256": _sha(database),
        }
    ]
    for name in sm.PUBLISHED_CSVS:
        path = research / name
        path.write_bytes(_csv_bytes())
        csv_artifacts.append(
            {
                "path": f"research/{name}",
                "kind": sm._ARTIFACT_KINDS[name],
                "rows": 1,
                "bytes": path.stat().st_size,
                "sha256": _sha(path),
            }
        )

    verification = {
        "schema_version": 3,
        "contract_version": "2.1",
        "builder": "synthetic",
        "generated_at_utc": "2026-11-30T00:00:00+00:00",
        "status": "pass",
        "failed": [],
        "message": None,
        "checks": [
            {
                "check_id": "legacy:execution",
                "status": "pass",
                "expected": "source execution",
                "actual": "source execution",
                "evidence": "Synthetic source execution evidence.",
            }
        ],
    }
    _write_json(research / "verification.json", verification)
    artifacts = [
        *csv_artifacts,
        {
            "path": "research/verification.json",
            "kind": "verification_document",
            "bytes": (research / "verification.json").stat().st_size,
            "sha256": _sha(research / "verification.json"),
        },
    ]
    manifest = {
        "schema_version": 3,
        "contract_version": "2.1",
        "manifest_version": 1,
        "builder": "synthetic",
        "builder_version": 1,
        "run_id": RUN_ID,
        "run_key": RUN_KEY,
        "status": "staged",
        "archived": False,
        "published": False,
        "official": False,
        "fingerprint": "f" * 64,
        "database": {
            "path": "research.sqlite",
            "bytes": database.stat().st_size,
            "sha256": _sha(database),
            "schema_version": 3,
            "integrity_check": ["ok"],
            "foreign_key_violations": 0,
            "views": [],
        },
        "counts": {
            "cases": 1,
            "decisions": len(decisions),
            "indicator_series": 2,
            "case_indicator_series": 2,
            "expected": {"cases": 1},
        },
        "execution": {
            "kind": "native_carryover_c_frozen_snapshot",
            "cases_executed": 1,
        },
        "artifacts": artifacts,
        "verification": {
            "path": "research/verification.json",
            "status": "pass",
            "sha256": _sha(research / "verification.json"),
            "bytes": (research / "verification.json").stat().st_size,
        },
        "limitations": ["Synthetic fixture."],
    }
    _write_json(research / "manifest.json", manifest)
    staging = {
        "schema_version": 3,
        "builder": "synthetic",
        "builder_version": 1,
        "run_id": RUN_ID,
        "run_key": RUN_KEY,
        "fingerprint": "f" * 64,
        "status": "staged",
        "published": False,
        "official": False,
        "database": {
            "path": "research.sqlite",
            "bytes": database.stat().st_size,
            "sha256": _sha(database),
        },
        "manifest": {
            "path": "research/manifest.json",
            "sha256": _sha(research / "manifest.json"),
        },
        "verification": {
            "path": "research/verification.json",
            "sha256": _sha(research / "verification.json"),
        },
        "counts": {
            "cases": 1,
            "decisions": len(decisions),
            "run_metadata": 1,
        },
    }
    _write_json(root / "staging.json", staging)
    return root


def _details(path: Path, decision_id: int) -> dict[str, Any]:
    connection = sqlite3.connect(path)
    try:
        raw = connection.execute(
            "SELECT details_json FROM decisions WHERE case_pk=1 AND decision_id=?",
            (decision_id,),
        ).fetchone()[0]
    finally:
        connection.close()
    return json.loads(raw)


def _decision_decisions() -> list[tuple[int, int, str]]:
    return [
        (
            1,
            1,
            json.dumps(
                {
                    "direction": 1,
                    "signal_date": "2020-01-01",
                    "sma105": 101.5,
                    "sma": 102.5,
                    "sma105_note": "method reference",
                    "nested": {"sma_105": None, "sma": None, "keep": 2},
                    "other": None,
                    "line_break_close": 100.0,
                },
                separators=(",", ":"),
            ),
        ),
        (
            1,
            2,
            json.dumps(
                {"direction": -1, "SMA105": None, "keep": "x"},
                separators=(",", ":"),
            ),
        ),
        (
            1,
            3,
            json.dumps({"direction": 0, "keep": 3}, separators=(",", ":")),
        ),
    ]


def test_public_cleaning_api_is_non_mutating_and_fail_closed():
    value = {
        "direction": 1,
        "SMA_105": 12.5,
        "sma": 34.5,
        "nested": [{"sma105_value": None, "sma": None, "keep": 4}],
        "sma_days": 105,
    }
    cleaned, stats = clean_decoded_sma(value)
    assert stats.removed_numeric == 2
    assert stats.removed_null == 2
    assert stats.removed_total == 4
    assert "SMA_105" not in cleaned
    assert "sma" not in cleaned
    assert "sma105_value" not in cleaned["nested"][0]
    assert "sma" not in cleaned["nested"][0]
    assert cleaned["nested"][0]["keep"] == 4
    assert cleaned["sma_days"] == 105
    assert value["SMA_105"] == 12.5  # input untouched

    assert is_computed_sma_member("sma", 1.0)
    assert is_computed_sma_member("sma", None)
    assert is_computed_sma_member("sma105", 1.0)
    assert is_computed_sma_member("SMA_105", None)
    assert is_computed_sma_member("sma20_average", 101.0)
    assert not is_computed_sma_member("sma", "101.0")
    assert not is_computed_sma_member("sma", True)
    assert not is_computed_sma_member("sma105", "101.0")
    assert not is_computed_sma_member("sma105", True)
    assert not is_computed_sma_member("sma_days", 105)

    # Bare period parameters are method metadata, but only in the indicator
    # registry, and at any depth inside it.
    parameters, parameter_stats = clean_decoded_sma(
        {"sma": 105, "sma_days": 105, "nested": {"sma": 20, "keep": 2}},
        path="indicator_series[0].parameters_json",
    )
    assert parameter_stats.removed_total == 0
    assert parameters == {
        "sma": 105,
        "sma_days": 105,
        "nested": {"sma": 20, "keep": 2},
    }

    # The exemption is exclusive to the indicator registry: the same member in
    # case parameters, run metadata or decision details is computed residue.
    for non_registry_path in (
        "cases[0].parameters_json",
        "metadata_json",
        "decisions[1,4].details_json",
    ):
        non_registry, non_registry_stats = clean_decoded_sma(
            {"sma": 105, "keep": 2},
            path=non_registry_path,
            strict_values=False,
        )
        assert non_registry == {"keep": 2}
        assert non_registry_stats.removed_numeric == 1

    text = json.dumps(value, separators=(",", ":"))
    cleaned_text, text_stats = sanitize_sma_json(text)
    assert text_stats.removed_total == 4
    assert "SMA_105" not in cleaned_text
    assert "sma105_value" not in cleaned_text
    assert '"sma":' not in cleaned_text
    assert "sma_days" in cleaned_text

    clean_text = '{"keep":1,"other":null}'
    same, same_stats = sanitize_sma_json(clean_text)
    assert same == clean_text
    assert same_stats.removed_total == 0

    with pytest.raises(SmaSanitizerUnsupportedResidueError):
        clean_decoded_sma({"sma105": "101.5"})
    with pytest.raises(SmaSanitizerUnsupportedResidueError):
        clean_decoded_sma({"sma": "101.5"}, strict_values=False)
    with pytest.raises(SmaSanitizerUnsupportedResidueError):
        clean_decoded_sma({"sma_note": 1.0}, strict_values=False)
    with pytest.raises(SmaSanitizerUnsupportedResidueError):
        clean_decoded_sma({"nested": {"sma105_custom": 101.5}}, strict_values=False)


def test_sanitizes_numeric_and_null_members_and_preserves_everything_else(
    tmp_path: Path,
):
    source = _build_source(tmp_path, _decision_decisions())
    source_hashes = _tree_hashes(source)
    source_db_hash = _sha(source / "research.sqlite")

    result = sanitize_sma_staging(source, tmp_path / "clean")

    assert result.status == "verified_sanitized"
    assert result.reused_existing is False
    assert result.removed_numeric_count == 2
    assert result.removed_null_count == 3
    assert result.removed_total_count == 5
    assert result.affected_decision_rows == 2
    assert result.residue_count == 0
    assert result.case_rows == 1
    assert result.decision_rows == 3
    assert result.indicator_series_rows == 2
    assert result.case_indicator_links == 2
    assert "decisions" in result.scanned_tables
    assert "decisions.details_json" in result.scanned_json_columns

    clean_db = tmp_path / "clean" / "research.sqlite"
    row1 = _details(clean_db, 1)
    assert "sma105" not in row1
    assert "sma" not in row1
    assert "sma_105" not in row1["nested"]
    assert "sma" not in row1["nested"]
    assert row1["nested"]["keep"] == 2
    assert row1["sma105_note"] == "method reference"
    assert row1["direction"] == 1
    assert row1["signal_date"] == "2020-01-01"
    assert row1["other"] is None
    assert row1["line_break_close"] == 100.0
    row2 = _details(clean_db, 2)
    assert "SMA105" not in row2
    assert row2["direction"] == -1
    assert row2["keep"] == "x"
    row3 = _details(clean_db, 3)
    assert row3 == {"direction": 0, "keep": 3}

    # Indicator registry parameters are method metadata and survive verbatim.
    connection = sqlite3.connect(clean_db)
    try:
        raw_parameters = connection.execute(
            "SELECT parameters_json FROM indicator_series WHERE series_pk=1"
        ).fetchone()[0]
    finally:
        connection.close()
    assert json.loads(raw_parameters) == {
        "days": 105,
        "sma": 105,
        "sma_days": 105,
        "input_field": "reference_close",
    }

    # Source staging is byte-identical, including mtime-sensitive research files.
    assert _sha(source / "research.sqlite") == source_db_hash
    assert _tree_hashes(source) == source_hashes
    assert _sha(source / "research.sqlite") == result.source_database_sha256

    marker = json.loads((tmp_path / "clean" / "staging.json").read_text("utf-8"))
    manifest = json.loads(
        (tmp_path / "clean" / "research" / "manifest.json").read_text("utf-8")
    )
    verification = json.loads(
        (tmp_path / "clean" / "research" / "verification.json").read_text("utf-8")
    )
    assert {
        path.name
        for path in (tmp_path / "clean" / "research").iterdir()
        if path.is_file()
    } == set(sm.PUBLISHED_CSVS) | set(sm.PUBLISHED_DOCUMENTS)
    assert marker["status"] == "staged"
    assert marker["sanitized"] is True
    assert marker["sanitization"]["status"] == "verified"
    assert marker["sanitization"]["strategy_executed"] is False
    assert marker["sanitization"]["clean_database_sha256"] == (
        result.clean_database_sha256
    )
    assert marker["sanitization"]["source_database_sha256"] == (
        result.source_database_sha256
    )
    assert marker["sanitization"]["source_staging"] == str(source.resolve())
    assert marker["database"]["sha256"] == result.clean_database_sha256
    assert manifest["sanitized"] is True
    assert manifest["sanitization"]["strategy_executed"] is False
    assert manifest["execution"] == {
        "kind": "native_carryover_c_frozen_snapshot",
        "cases_executed": 1,
    }
    assert manifest["verification"]["sha256"] == result.verification_sha256
    assert verification["status"] == "pass"
    assert verification["verification_mode"] == (
        "sanitized_existing_candidate_no_strategy_rerun"
    )
    assert any(
        item["check_id"] == "sanitize:database_delta"
        and item["status"] == "pass"
        for item in verification["checks"]
    )
    # The five CSVs are copied byte-identically from the approved source.
    for name in sm.PUBLISHED_CSVS:
        assert _sha(tmp_path / "clean" / "research" / name) == source_hashes[
            f"research/{name}"
        ]


def test_reuse_only_with_identical_evidence(tmp_path: Path):
    source = _build_source(tmp_path, _decision_decisions())
    output = tmp_path / "clean"
    first = sanitize_sma_staging(source, output)
    second = sanitize_sma_staging(source, output)
    assert second.reused_existing is True
    assert second.clean_database_sha256 == first.clean_database_sha256
    assert second.manifest_sha256 == first.manifest_sha256
    assert second.verification_sha256 == first.verification_sha256
    assert second.removed_total_count == first.removed_total_count

    with pytest.raises(SmaSanitizerConflictError):
        sanitize_sma_staging(source, output, reuse_existing=False)

    # A changed candidate hash is different evidence and must not be reused.
    with (output / "research.sqlite").open("ab") as handle:
        handle.write(b"tampered")
    with pytest.raises(SmaSanitizerConflictError):
        sanitize_sma_staging(source, output)


def test_refuses_existing_unrelated_output_without_overwriting(tmp_path: Path):
    source = _build_source(tmp_path, _decision_decisions())
    output = tmp_path / "occupied"
    output.mkdir()
    marker = output / "keep.txt"
    marker.write_text("do not overwrite", encoding="utf-8")

    with pytest.raises(SmaSanitizerConflictError):
        sanitize_sma_staging(source, output)
    assert marker.read_text(encoding="utf-8") == "do not overwrite"


def test_fails_closed_for_computed_sma_outside_decisions(tmp_path: Path):
    source = _build_source(
        tmp_path,
        _decision_decisions(),
        metrics_json=json.dumps({"sma105": 123.5}, separators=(",", ":")),
    )
    output = tmp_path / "clean"
    with pytest.raises(SmaSanitizerUnsupportedResidueError):
        sanitize_sma_staging(source, output)
    assert not output.exists()
    assert not list(tmp_path.glob(".*partial-*"))


def test_fails_closed_for_unhandled_decision_sma_value(tmp_path: Path):
    source = _build_source(
        tmp_path,
        [(1, 1, json.dumps({"direction": 1, "sma105": "101.5"}, separators=(",", ":")))],
    )
    output = tmp_path / "clean"
    with pytest.raises(SmaSanitizerUnsupportedResidueError):
        sanitize_sma_staging(source, output)
    assert not output.exists()
    assert not list(tmp_path.glob(".*partial-*"))


def test_fails_closed_for_ambiguous_unknown_sma_alias(tmp_path: Path):
    source = _build_source(
        tmp_path,
        [
            (
                1,
                1,
                json.dumps(
                    {"direction": 1, "sma105_custom": 101.5},
                    separators=(",", ":"),
                ),
            )
        ],
    )
    output = tmp_path / "clean"
    with pytest.raises(SmaSanitizerUnsupportedResidueError):
        sanitize_sma_staging(source, output)
    assert not output.exists()
    assert not list(tmp_path.glob(".*partial-*"))


def test_no_residue_fails_closed(tmp_path: Path):
    source = _build_source(
        tmp_path,
        [(1, 1, json.dumps({"direction": 1, "keep": 2}, separators=(",", ":")))],
    )
    with pytest.raises(SmaSanitizerNoResidueError):
        sanitize_sma_staging(source, tmp_path / "clean")
    assert not (tmp_path / "clean").exists()


def test_database_comparison_accepts_only_the_approved_delta(tmp_path: Path):
    source = _build_source(tmp_path, _decision_decisions())
    clean = tmp_path / "clean"
    sanitize_sma_staging(source, clean)

    delta = sm._compare_databases(
        source / "research.sqlite", clean / "research.sqlite"
    )
    assert delta.mismatches == 0
    assert delta.rows_compared > 0

    connection = sqlite3.connect(clean / "research.sqlite")
    try:
        connection.execute(
            "UPDATE decisions SET details_json=? "
            "WHERE case_pk=1 AND decision_id=3",
            (json.dumps({"direction": 9, "keep": 3}, separators=(",", ":")),),
        )
        connection.commit()
    finally:
        connection.close()
    changed = sm._compare_databases(
        source / "research.sqlite", clean / "research.sqlite"
    )
    assert changed.mismatches > 0


def test_rollback_leaves_no_candidate_or_partial_directory(tmp_path: Path, monkeypatch):
    source = _build_source(tmp_path, _decision_decisions())
    source_hashes = _tree_hashes(source)
    output = tmp_path / "clean"

    def fail_manifest(*args, **kwargs):
        raise RuntimeError("synthetic manifest failure")

    monkeypatch.setattr(sm, "_build_manifest_document", fail_manifest)
    with pytest.raises(RuntimeError):
        sanitize_sma_staging(source, output)
    assert not output.exists()
    assert not list(tmp_path.glob(".*partial-*"))
    assert _tree_hashes(source) == source_hashes


def test_readonly_source_hash_is_unchanged(tmp_path: Path):
    source = _build_source(tmp_path, _decision_decisions())
    source_db = source / "research.sqlite"
    before_hash = _sha(source_db)
    before_stat = source_db.stat()
    source_db.chmod(stat.S_IREAD | stat.S_IRGRP | stat.S_IROTH)
    try:
        sanitize_sma_staging(source, tmp_path / "clean")
    finally:
        source_db.chmod(stat.S_IWRITE | stat.S_IREAD)
    after_stat = source_db.stat()
    assert _sha(source_db) == before_hash
    assert after_stat.st_mtime_ns == before_stat.st_mtime_ns
    assert after_stat.st_size == before_stat.st_size


def test_source_hash_mismatch_is_rejected(tmp_path: Path):
    source = _build_source(tmp_path, _decision_decisions())
    (source / "research.sqlite").write_bytes((source / "research.sqlite").read_bytes() + b"x")
    with pytest.raises(SmaSanitizerConflictError):
        sanitize_sma_staging(source, tmp_path / "clean")
