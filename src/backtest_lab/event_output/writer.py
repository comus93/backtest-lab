"""Immutable, local-only EVENT research output writer."""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Mapping, Sequence

import pandas as pd

from backtest_lab.full_archive.manifest import artifact_entry

from .contracts import (
    ARTIFACT_NAMES, CONTRACT_NAME, CONTRACT_VERSION, ContractError,
    normalize_json, validate_frames,
)
from .report import render_html
from .verify import verify_output


def _sql_value(value: Any) -> Any:
    value = normalize_json(value)
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def _sqlite_schema(frame: pd.DataFrame) -> list[str]:
    definitions = []
    for column in frame.columns:
        name = '"' + str(column).replace('"', '""') + '"'
        dtype = frame[column].dtype
        if pd.api.types.is_integer_dtype(dtype):
            sql_type = "INTEGER"
        elif pd.api.types.is_float_dtype(dtype):
            sql_type = "REAL"
        elif pd.api.types.is_bool_dtype(dtype):
            sql_type = "INTEGER"
        else:
            sql_type = "TEXT"
        definitions.append(f"{name} {sql_type}")
    return definitions


def _derive_sqlite(root: Path, frames: dict[str, pd.DataFrame]) -> None:
    """Persist values deterministically for bounded read-only SQL access."""
    path = root / "research.sqlite"
    connection = sqlite3.connect(path)
    try:
        for name, frame in frames.items():
            definitions = _sqlite_schema(frame)
            connection.execute(f'CREATE TABLE "{name}" ({", ".join(definitions)})')
            columns = list(frame.columns)
            names = ",".join('"' + str(c).replace('"', '""') + '"' for c in columns)
            placeholders = ",".join("?" for _ in columns)
            rows = [tuple(_sql_value(row[i]) for i in range(len(columns)))
                    for row in frame.itertuples(index=False, name=None)]
            connection.executemany(f'INSERT INTO "{name}" ({names}) VALUES ({placeholders})', rows)
        connection.execute("CREATE TABLE event_query_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        connection.executemany("INSERT INTO event_query_metadata VALUES (?, ?)", [
            ("contract", CONTRACT_NAME), ("contract_version", CONTRACT_VERSION),
            ("raw_evidence_included", "false"),
        ])
        connection.commit()
    finally:
        connection.close()


def write_event_output(
    *, events: pd.DataFrame, event_returns: pd.DataFrame,
    horizon_summary: pd.DataFrame, coverage: pd.DataFrame, summary: pd.DataFrame,
    input_provenance: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    assumptions: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    output_dir: str | Path, run_id: str, strategy_id: str, revision: str,
) -> dict[str, Any]:
    """Write an immutable EVENT bundle without recomputing finance."""
    destination = Path(output_dir)
    if destination.exists():
        raise ContractError("EVENT output already exists; overwrite is forbidden")
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = destination.with_name(destination.name + f".staging-{os.getpid()}")
    if staging.exists():
        raise ContractError("EVENT staging directory already exists")
    staging.mkdir()
    try:
        checks = validate_frames(events=events, event_returns=event_returns,
                                 horizon_summary=horizon_summary, coverage=coverage,
                                 summary=summary, assumptions=assumptions,
                                 input_provenance=input_provenance)
        research = staging / "research"
        research.mkdir()
        frames = {"events": events, "event_returns": event_returns,
                  "horizon_summary": horizon_summary, "coverage": coverage,
                  "summary": summary}
        events.to_parquet(research / "events.parquet", index=False)
        event_returns.to_parquet(research / "event_returns.parquet", index=False)
        horizon_summary.to_csv(research / "horizon_summary.csv", index=False)
        coverage.to_csv(research / "coverage.csv", index=False)
        summary.to_csv(research / "summary.csv", index=False)
        _derive_sqlite(research, frames)
        verification = {
            "contract": CONTRACT_NAME, "contract_version": CONTRACT_VERSION,
            "status": "pass", "checks": [
                {"check_id": "grain", "status": "pass"},
                {"check_id": "counts", "status": "pass"},
                {"check_id": "invalid_censored", "status": "pass"},
                {"check_id": "coverage_reconciliation", "status": "pass"},
                {"check_id": "assumptions", "status": "pass"},
                {"check_id": "input_provenance", "status": "pass"},
            ],
            "raw_rows_emitted": False,
        }
        manifest = {
            "contract": CONTRACT_NAME, "contract_version": CONTRACT_VERSION,
            "profile": CONTRACT_NAME, "run_id": run_id, "strategy_id": strategy_id,
            "revision": revision, "mode": "event_study", "status": "completed",
            "created_at_utc": None, "input_provenance": checks["input_provenance"],
            "assumptions": checks["assumptions"],
            "counts": {key: checks[key] for key in frames},
            "artifacts": [],
        }
        for name in ("events.parquet", "event_returns.parquet"):
            manifest["artifacts"].append(artifact_entry(
                research / name, research, rows=len(frames[name.removesuffix(".parquet")])))
        for name in ("horizon_summary.csv", "coverage.csv", "summary.csv"):
            manifest["artifacts"].append(artifact_entry(
                research / name, research, rows=len(frames[name.removesuffix(".csv")])))
        manifest["artifacts"].append(artifact_entry(research / "research.sqlite", research,
                                                     kind="query_database"))
        (research / "verification.json").write_text(
            json.dumps(verification, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        manifest["artifacts"].append(artifact_entry(research / "verification.json", research,
                                                     kind="verification_document"))
        manifest["verification"] = {"status": "pass", "document": "verification.json"}
        html = render_html(summary=summary, horizon_summary=horizon_summary,
                           coverage=coverage, verification=verification,
                           assumptions=checks["assumptions"])
        (research / "report.html").write_text(html, encoding="utf-8")
        manifest["artifacts"].append(artifact_entry(research / "report.html", research,
                                                     kind="local_report"))
        (research / "manifest.json").write_text(
            json.dumps(normalize_json(manifest), indent=2, sort_keys=True) + "\n", encoding="utf-8")
        # Verify the canonical artifact set before exposing it in its final name.
        verify_output(research, expected_counts=manifest["counts"],
                      expected_input_provenance=checks["input_provenance"],
                      expected_assumptions=checks["assumptions"])
        os.rename(staging, destination)
    except BaseException:
        import shutil
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return {"status": "pass", "output_dir": str(destination),
            "counts": {key: len(frame) for key, frame in frames.items()}}
