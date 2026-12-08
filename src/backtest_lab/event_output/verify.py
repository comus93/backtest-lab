"""Independent, aggregate-only verification of persisted EVENT artifacts."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pandas as pd

from backtest_lab.full_archive.manifest import collect_artifacts

from .contracts import (
    ARTIFACT_NAMES, RETURN_COLUMNS, STATUSES, ContractError, normalize_json,
)


def _persisted_checks(root: Path) -> dict[str, pd.DataFrame]:
    events = pd.read_parquet(root / "events.parquet")
    returns = pd.read_parquet(root / "event_returns.parquet")
    horizons = pd.read_csv(root / "horizon_summary.csv")
    coverage = pd.read_csv(root / "coverage.csv")
    summary = pd.read_csv(root / "summary.csv")
    if "event_row_id" not in events or events["event_row_id"].isna().any() or events["event_row_id"].duplicated().any():
        raise ContractError("persisted events grain is invalid")
    if returns.duplicated(["event_id", "horizon", "event_row_id"]).any() or returns[["event_id", "horizon", "event_row_id"]].isna().any().any():
        raise ContractError("persisted event_returns grain is invalid")
    event_rows = dict(zip(events["event_row_id"], events["event_id"]))
    for row in returns[["event_id", "event_row_id"]].drop_duplicates().itertuples(index=False):
        if event_rows.get(row.event_row_id) != row.event_id:
            raise ContractError("persisted returns reference unknown event rows")
    if not set(returns["status"]) <= STATUSES:
        raise ContractError("persisted returns contain unknown statuses")
    numeric = returns[list(RETURN_COLUMNS)]
    invalid_mask = returns["status"] != "valid"
    invalid_numeric = numeric.loc[invalid_mask]
    if invalid_numeric.notna().any().any():
        raise ContractError("persisted invalid/censored returns contain fabricated values")
    if numeric.loc[returns["status"] == "valid"].isna().any().any():
        raise ContractError("persisted valid returns are incomplete")
    if "analysis_eligible" in returns:
        if (returns.loc[returns["status"] == "valid", "analysis_eligible"] != True).any():  # noqa: E712
            raise ContractError("valid returns must be analysis eligible")
    if len(summary) != 1:
        raise ContractError("summary must contain exactly one scalar row")
    if "n_input_events" in summary and int(summary.iloc[0]["n_input_events"]) != len(events):
        raise ContractError("summary n_input_events does not reconcile to events")
    if "n_analysis_eligible" in summary:
        expected_eligible = int(events["analysis_eligible"].sum())
        if int(summary.iloc[0]["n_analysis_eligible"]) != expected_eligible:
            raise ContractError("summary n_analysis_eligible does not reconcile to events")
    if "n_duplicate" in summary and int(summary.iloc[0]["n_duplicate"]) != int(events["duplicate"].sum()):
        raise ContractError("summary n_duplicate does not reconcile to events")
    if "n_overlap" in summary and int(summary.iloc[0]["n_overlap"]) != int(events["overlap"].sum()):
        raise ContractError("summary n_overlap does not reconcile to events")
    coverage["reason"] = coverage["reason"].fillna("")
    returns["reason"] = returns["reason"].fillna("")
    returns_scope = coverage[coverage["horizon"] != -1] if "horizon" in coverage else coverage
    event_scope = coverage[coverage["horizon"] == -1] if "horizon" in coverage else coverage.iloc[0:0]
    coverage_counts = returns_scope.groupby(["status", "reason"], dropna=False)["count"].sum()
    return_counts = returns.groupby(["status", "reason"], dropna=False).size()
    if coverage_counts[coverage_counts != 0].to_dict() != return_counts[return_counts != 0].to_dict():
        raise ContractError("persisted coverage does not reconcile")
    if not event_scope.empty:
        expected_events = events.groupby(["entry_status", "entry_reason"], dropna=False).size()
        event_counts = event_scope.groupby(["status", "reason"], dropna=False)["count"].sum()
        if event_counts[event_counts != 0].to_dict() != expected_events[expected_events != 0].to_dict():
            raise ContractError("persisted event coverage does not reconcile")
    if horizons["horizon"].duplicated().any():
        raise ContractError("persisted horizon grain is invalid")
    for row in horizons.itertuples(index=False):
        group = returns[returns["horizon"] == row.horizon]
        if "n_events" in horizons and int(row.n_events) != len(group):
            raise ContractError(f"persisted horizon {row.horizon} n_events does not reconcile")
        if "n_invalid" in horizons and int(row.n_invalid) != int((group["status"] != "valid").sum()):
            raise ContractError(f"persisted horizon {row.horizon} n_invalid does not reconcile")
        if "n_reference" in horizons and int(row.n_reference) != 0:
            raise ContractError(f"persisted horizon {row.horizon} n_reference must be zero")
        expected = int((group["status"] == "valid").sum())
        if int(row.n_valid) != expected:
            raise ContractError(f"persisted horizon {row.horizon} n_valid does not reconcile")
    return {"events": events, "event_returns": returns, "horizon_summary": horizons,
            "coverage": coverage, "summary": summary}


def verify_output(
    output_dir: str | Path, *, expected_counts: dict[str, int] | None = None,
    expected_input_provenance: list[dict[str, Any]] | None = None,
    expected_assumptions: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify files against their manifest without recalculating finance."""
    root = Path(output_dir)
    if not root.is_dir():
        raise ContractError("EVENT output directory does not exist")
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    verification = json.loads((root / "verification.json").read_text(encoding="utf-8"))
    if manifest.get("contract") != "EVENT" or manifest.get("contract_version") != "1.0":
        raise ContractError("not an EVENT manifest")
    frames = _persisted_checks(root)
    actual_counts = {key: len(frame) for key, frame in frames.items()}
    entries = {entry["path"]: entry for entry in collect_artifacts(root)}
    if set(entries) != set(ARTIFACT_NAMES) - {"manifest.json"}:
        raise ContractError("artifact set is incomplete or contains unexpected files")
    declared = {entry["path"]: entry for entry in manifest["artifacts"]}
    for path in ("summary.csv", "horizon_summary.csv", "coverage.csv"):
        entries[path]["rows"] = actual_counts[path.removesuffix(".csv")]
    for path in ("events.parquet", "event_returns.parquet"):
        entries[path]["rows"] = actual_counts[path.removesuffix(".parquet")]
    for entry in entries.values():
        for key in ("kind", "status"):
            if key in declared.get(entry["path"], {}):
                entry[key] = declared[entry["path"]][key]
        for key in ("path", "bytes", "sha256"):
            if key not in declared.get(entry["path"], {}):
                raise ContractError("artifact metadata is incomplete")
    if entries != declared:
        raise ContractError("artifact hash/count metadata does not match persisted files")
    expected = expected_counts or manifest.get("counts")
    if actual_counts != expected:
        raise ContractError("persisted frame counts do not match manifest")
    if expected_input_provenance is not None and manifest.get("input_provenance") != expected_input_provenance:
        raise ContractError("input provenance does not match verified inputs")
    if expected_assumptions is not None and manifest.get("assumptions") != expected_assumptions:
        raise ContractError("assumptions do not match analysis contract")
    for key, value in (expected_assumptions or {}).items():
        if key not in frames["summary"].columns:
            continue  # Standalone assumptions need not be duplicated as summary columns.
        if frames["summary"].iloc[0][key] != value:
            raise ContractError(f"summary assumption does not reconcile: {key}")
    if verification.get("status") != "pass" or manifest.get("verification", {}).get("status") != "pass":
        raise ContractError("persisted verification is not passing")
    return normalize_json({"status": "pass", "counts": actual_counts,
                           "artifact_count": len(entries) + 1, "raw_rows_emitted": False})
