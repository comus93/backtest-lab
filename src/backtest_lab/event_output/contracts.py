"""EVENT artifact contracts and frame-only validation.

This module checks storage grain and reconciliation.  Financial return and
statistic calculation belongs exclusively to ``analysis.event_study``.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from hashlib import sha256
from pathlib import Path
from typing import Any

import pandas as pd

CONTRACT_NAME = "EVENT"
CONTRACT_VERSION = "1.0"
STATUSES = frozenset({"valid", "missing", "suspended", "censored", "uncertain", "invalid"})
RETURN_COLUMNS = ("raw_return", "cost_return", "tax_return", "net_return")
RETURN_GRAIN = ("event_id", "horizon", "event_row_id")
ARTIFACT_NAMES = (
    "manifest.json", "verification.json", "summary.csv", "horizon_summary.csv",
    "coverage.csv", "events.parquet", "event_returns.parquet", "report.html",
    "research.sqlite",
)
REQUIRED_ASSUMPTIONS = (
    "price_basis", "calendar_id", "availability_policy", "one_way_cost_bps",
    "sell_tax_rate",
)


class ContractError(ValueError):
    """An EVENT frame, provenance record, or persisted artifact is invalid."""


def normalize_json(value: Any) -> Any:
    """Convert pandas/numpy values to deterministic JSON-compatible values."""
    if isinstance(value, Mapping):
        return {str(key): normalize_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [normalize_json(item) for item in value]
    if value is pd.NA or value is None:
        return None
    if isinstance(value, (pd.Timestamp,)):
        return value.isoformat()
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, float) and pd.isna(value):
        return None
    if hasattr(value, "item"):
        return normalize_json(value.item())
    return value


def assumptions_dict(assumptions: Mapping[str, Any] | Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    if isinstance(assumptions, Mapping):
        result = dict(assumptions)
    elif isinstance(assumptions, Sequence) and not isinstance(assumptions, (str, bytes)):
        result = {}
        for entry in assumptions:
            if not isinstance(entry, Mapping) or "key" not in entry or "value" not in entry:
                raise ContractError("assumption entries require key and value")
            if str(entry["key"]) in result:
                raise ContractError("duplicate assumption key")
            result[str(entry["key"])] = entry["value"]
    else:
        raise ContractError("assumptions must be a mapping or key/value entries")
    missing = [key for key in REQUIRED_ASSUMPTIONS if key not in result]
    if missing:
        raise ContractError(f"missing required assumptions: {missing}")
    return normalize_json(result)


def provenance_entries(
    provenance: Mapping[str, Any] | Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Normalize input provenance; local file hashes are verified when supplied."""
    if isinstance(provenance, Mapping):
        if "inputs" in provenance:
            provenance = provenance["inputs"]
        elif "path" in provenance or "locator" in provenance:
            provenance = [provenance]
        else:
            converted = []
            for name, value in provenance.items():
                if isinstance(value, (str, Path)):
                    value = {"locator": str(value)}
                if not isinstance(value, Mapping):
                    raise ContractError("provenance values must be mappings")
                converted.append({"name": str(name), **value})
            provenance = converted
    if not isinstance(provenance, Sequence) or isinstance(provenance, (str, bytes)):
        raise ContractError("input_provenance must contain input records")
    entries: list[dict[str, Any]] = []
    for raw in provenance:
        if not isinstance(raw, Mapping):
            raise ContractError("input provenance records must be mappings")
        entry = normalize_json(dict(raw))
        digest = entry.get("sha256")
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ContractError("each input requires a lowercase sha256")
        locator = entry.get("locator") or entry.get("path")
        if not isinstance(locator, str) or not locator:
            raise ContractError("each input requires a locator or path")
        entry.setdefault("locator", locator)
        path = entry.get("path")
        if path:
            candidate = Path(path)
            if candidate.is_file():
                actual = sha256(candidate.read_bytes()).hexdigest()
                if actual != digest:
                    raise ContractError(f"input hash mismatch: {entry.get('name', locator)}")
        entries.append(entry)
    if not entries:
        raise ContractError("input provenance cannot be empty")
    return entries


def validate_frames(
    *, events: pd.DataFrame, event_returns: pd.DataFrame,
    horizon_summary: pd.DataFrame, coverage: pd.DataFrame, summary: pd.DataFrame,
    assumptions: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    input_provenance: Mapping[str, Any] | Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Validate grain/counts and non-fabrication invariants without finance math."""
    for name, frame in (("events", events), ("event_returns", event_returns),
                        ("horizon_summary", horizon_summary), ("coverage", coverage),
                        ("summary", summary)):
        if not isinstance(frame, pd.DataFrame):
            raise ContractError(f"{name} must be a pandas DataFrame")
        if frame.columns.duplicated().any():
            raise ContractError(f"{name} has duplicate columns")
    if not {"event_id", "event_row_id"}.issubset(events):
        raise ContractError("events requires event_id and event_row_id")
    if events[["event_id", "event_row_id"]].isna().any().any() or events["event_row_id"].duplicated().any():
        raise ContractError("events require non-null unique event_row_id and non-null event_id")
    if not set(RETURN_GRAIN) <= set(event_returns):
        raise ContractError(f"event_returns requires {RETURN_GRAIN}")
    if event_returns[list(RETURN_GRAIN)].isna().any().any() or event_returns.duplicated(list(RETURN_GRAIN)).any():
        raise ContractError("event_returns grain must be unique and non-null")
    event_rows = dict(zip(events["event_row_id"], events["event_id"]))
    for row in event_returns[["event_id", "event_row_id"]].drop_duplicates().itertuples(index=False):
        if event_rows.get(row.event_row_id) != row.event_id:
            raise ContractError("event_returns references unknown event rows")
    if "status" not in event_returns or "reason" not in event_returns:
        raise ContractError("event_returns requires status and reason")
    unknown_status = set(event_returns["status"].dropna()) - STATUSES
    if unknown_status:
        raise ContractError(f"unknown event return statuses: {unknown_status}")
    if event_returns["status"].isna().any():
        raise ContractError("event return status cannot be null")
    numeric = event_returns[list(RETURN_COLUMNS)] if set(RETURN_COLUMNS) <= set(event_returns) else pd.DataFrame(index=event_returns.index)
    for column in RETURN_COLUMNS:
        if column not in event_returns:
            raise ContractError(f"event_returns requires {column}")
    nonvalid = event_returns["status"] != "valid"
    if numeric.loc[nonvalid].notna().any().any():
        raise ContractError("invalid/censored returns must not contain fabricated numeric values")
    if numeric.loc[~nonvalid].isna().any().any():
        raise ContractError("valid returns require all return fields")
    if "horizon" not in horizon_summary or "n_valid" not in horizon_summary:
        raise ContractError("horizon_summary requires horizon and n_valid")
    if horizon_summary["horizon"].duplicated().any():
        raise ContractError("horizon_summary horizon must be unique")
    if "status" not in coverage or "reason" not in coverage:
        raise ContractError("coverage requires status and reason")
    if "count" not in coverage:
        # Provider-neutral reconciliation frames commonly call the measure rows.
        for candidate in ("n_events", "n_rows", "rows"):
            if candidate in coverage:
                coverage = coverage.rename(columns={candidate: "count"})
                break
    if "count" not in coverage:
        raise ContractError("coverage requires count")
    coverage_sections = coverage["horizon"] == -1 if "horizon" in coverage else None
    returns_scope = coverage[~coverage_sections] if coverage_sections is not None else coverage
    event_counts = coverage[coverage_sections].groupby(["status", "reason"], dropna=False)["count"].sum() if coverage_sections is not None else pd.Series(dtype=float)
    returns_for_coverage = event_returns.copy()
    returns_for_coverage["reason"] = returns_for_coverage["reason"].fillna("")
    left = returns_scope.groupby(["status", "reason"], dropna=False)["count"].sum()
    right = returns_for_coverage.groupby(["status", "reason"], dropna=False).size()
    left = left[left != 0]
    right = right[right != 0]
    if not left.to_dict() == right.to_dict():
        raise ContractError("coverage status/reason counts do not reconcile to event_returns")
    if coverage_sections is not None:
        if "entry_status" not in events or "entry_reason" not in events:
            raise ContractError("events requires entry_status and entry_reason for event coverage")
        expected_events = events.groupby(["entry_status", "entry_reason"], dropna=False).size()
        event_counts = event_counts[event_counts != 0]
        expected_events = expected_events[expected_events != 0]
        if event_counts.to_dict() != expected_events.to_dict():
            raise ContractError("event coverage does not reconcile to events")
    for row in horizon_summary.itertuples(index=False):
        group = event_returns[event_returns["horizon"] == row.horizon]
        if "n_events" in horizon_summary and int(row.n_events) != len(group):
            raise ContractError(f"horizon {row.horizon} n_events does not reconcile")
        if "n_invalid" in horizon_summary and int(row.n_invalid) != int((group["status"] != "valid").sum()):
            raise ContractError(f"horizon {row.horizon} n_invalid does not reconcile")
        if "n_reference" in horizon_summary and int(row.n_reference) != 0:
            raise ContractError(f"horizon {row.horizon} n_reference must be zero")
        expected = int((group["status"] == "valid").sum())
        if int(row.n_valid) != expected:
            raise ContractError(f"horizon {row.horizon} n_valid does not reconcile")
    horizon_summary_horizons = set(horizon_summary["horizon"])
    if set(event_returns["horizon"]) - horizon_summary_horizons:
        raise ContractError("event_returns horizons missing from horizon_summary")
    normalized_assumptions = assumptions_dict(assumptions)
    normalized_provenance = provenance_entries(input_provenance)
    return {
        "events": len(events), "event_returns": len(event_returns),
        "horizon_summary": len(horizon_summary), "coverage": len(coverage),
        "summary": len(summary), "valid_returns": int((~nonvalid).sum()),
        "invalid_returns": int((event_returns["status"] == "invalid").sum()),
        "censored_returns": int((event_returns["status"] == "censored").sum()),
        "assumptions": normalized_assumptions, "input_provenance": normalized_provenance,
    }
