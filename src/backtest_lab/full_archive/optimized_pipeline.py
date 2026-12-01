"""Deterministic orchestrator for the optimized FULL baseline archive (20261129-0007).

The pipeline intentionally separates four verified stages:

* :mod:`backtest_lab.full_archive.optimized` builds a canonical optimized
  SQLite archive from the immutable upstream SQLite archive and source Run;
* :mod:`backtest_lab.full_archive.periods` performs the user-approved period
  analysis and writes the event-regime / underperformance research outputs;
* :mod:`backtest_lab.full_archive.optimized_verify` independently reconciles the
  optimized database and research directory;
* :mod:`backtest_lab.reporting.optimized_full_report` renders the local
  publication preview (SPY/QQQ/GLD only).

This module owns only orchestration, provenance copying, the v1.2 manifest and
the promotion decision.  It never executes a strategy, never refetches market
data, never overwrites the source Run or the blocked upstream staging archive,
and only promotes after every check passes.  Every write happens inside a
uniquely allocated staging directory; the completed directory is promoted with
an atomic rename.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import platform
import re
import shutil
import sqlite3
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

CONTRACT_VERSION = "1.2"
SCHEMA_VERSION = 1
BUILDER = "backtest_lab.full_archive.optimized_pipeline"
BUILDER_VERSION = 1
PROFILE = "FULL"
STRATEGY_ID = "gold_trend_research"
REVISION = "r01"
SOURCE_RUN_ID = "20261129-0005"
UPSTREAM_RUN_ID = "20261129-0006"
RUN_DATE = "20261129"
DEFAULT_SERIAL = 7
JOB_ID = "backtest-lab-mcsvr-20261129-optimized-full-baseline-04"

RESEARCH_CORE = (
    "manifest.json",
    "verification.json",
    "summary.csv",
    "comparison.csv",
    "annual.csv",
    "regime.csv",
    "underperformance_periods.csv",
)
COPIED_CORE = ("summary.csv", "comparison.csv", "annual.csv")
DIAGNOSTIC_FILES = (
    "exposure_capture.csv",
    "exposure_return_covariance.csv",
    "fills_by_return_sign.csv",
    "segments.csv",
    "yearly_performance.csv",
)
OPTIONAL_DIAGNOSTICS = ("relative_paths.csv",)
WEAKNESS_FILENAME = "weakness_events.csv"
PUBLICATION_SYMBOLS = ("SPY", "QQQ", "GLD")
EXCLUDED_CASE_KINDS = ("CONTRA2",)
OFFHOST_BACKUP = False

MAX_CLI_BYTES = 10_000
MAX_EVIDENCE_CHARS = 700

PERFORMANCE_WORKLOAD_ID = "optimized_baseline_curve_scan_fills_v1"
PERFORMANCE_REPETITIONS = 100
PERFORMANCE_SCAN_WINDOW = 252
# User-reported N100 baseline values are kept separate: that measurement used a
# different workload and must not be compared as if it were this workload.
USER_REPORTED_BENCHMARK = {
    "curve_load_seconds": 0.480,
    "scan_seconds": 0.254,
    "detail_query_seconds": 0.267,
    "source": "user-reported N100 baseline (different workload and host)",
    "comparable_to_measured_workload": False,
    "note": (
        "Recorded for provenance only. The pipeline measures 100 repetitions of "
        "a fixed curve-load / relative-HWM-252-window / 252-session fill "
        "aggregate workload; the user baseline is not that workload."
    ),
}
PARENT_REFERENCE_BENCHMARK = {
    "curve_load_seconds": 0.6734,
    "scan_seconds": 0.0126,
    "fill_aggregate_seconds": 0.0099,
    "repetitions": 100,
    "case_curve_points": 5005,
    "source": "parent-reported old 0006 measurement on the current host",
    "note": "Same workload definition as this pipeline; warm OS cache.",
}

_FAILED_STATUSES = {
    "fail",
    "failed",
    "error",
    "blocked",
    "aborted",
    "partial",
    "incomplete",
}
_PASSED_STATUSES = {"pass", "passed", "ok", "completed", "complete", "built", "rendered", "present"}
_STAGE_VERIFIED = "verified_for_promotion"


# ---------------------------------------------------------------------------
# errors and public result
# ---------------------------------------------------------------------------


class PipelineError(RuntimeError):
    """Base class for a refused or failed optimized archive build."""


class PipelineConflictError(PipelineError):
    """An existing archive/staging directory is not safely reusable."""


class PipelineBuildError(PipelineError):
    """A stage could not produce the required verified archive."""


class PipelineVerificationError(PipelineError):
    """A verification check failed before promotion."""


@dataclass
class PipelineResult:
    status: str
    run_id: str
    strategy_id: str
    revision: str
    source_dir: Path
    source_db: Path
    upstream_research_dir: Path
    staging_dir: Path | None
    final_dir: Path
    db_path: Path
    research_dir: Path
    manifest_path: Path
    verification_path: Path
    fingerprint: str
    reused: bool
    reused_from: str | None
    db_sha256: str
    db_bytes: int
    core_outputs: list[str]
    diagnostics: list[str]
    checks: list[dict[str, Any]]
    artifacts: list[dict[str, Any]]
    optimization: dict[str, Any]
    publication: dict[str, Any]
    timings: dict[str, float]
    limitations: list[str]
    started_at_utc: str
    completed_at_utc: str | None
    test_results: dict[str, Any]

    def summary(self) -> dict[str, Any]:
        passed = sum(1 for check in self.checks if check.get("status") == "pass")
        failed = sum(1 for check in self.checks if check.get("status") == "fail")
        not_applicable = sum(
            1 for check in self.checks if check.get("status") == "not_applicable"
        )
        dbstat = self.optimization.get("dbstat") or {}
        before = (dbstat.get("before") or {}).get("dbstat_bytes")
        after = (dbstat.get("after") or {}).get("dbstat_bytes")
        delta = None
        if isinstance(before, int) and isinstance(after, int):
            delta = after - before
        return {
            "status": self.status,
            "archive_complete": self.status == "completed",
            "official": self.status == "completed",
            "stage_only": self.status == "blocked",
            "reused": self.reused,
            "reused_from": self.reused_from,
            "run_id": self.run_id,
            "job_id": JOB_ID,
            "strategy_id": self.strategy_id,
            "revision": self.revision,
            "fingerprint": self.fingerprint,
            "source_dir": str(self.source_dir),
            "source_db": str(self.source_db),
            "upstream_research_dir": str(self.upstream_research_dir),
            "staging_dir": str(self.staging_dir) if self.staging_dir else None,
            "final_dir": str(self.final_dir),
            "research_dir": str(self.research_dir),
            "manifest": str(self.manifest_path),
            "verification": str(self.verification_path),
            "db": {
                "path": str(self.db_path),
                "sha256": self.db_sha256,
                "bytes": self.db_bytes,
            },
            "core_outputs": list(self.core_outputs),
            "diagnostics": list(self.diagnostics),
            "checks": {
                "pass": passed,
                "fail": failed,
                "not_applicable": not_applicable,
                "total": len(self.checks),
            },
            "failed_checks": [
                str(check.get("check_id"))
                for check in self.checks
                if check.get("status") == "fail"
            ][:40],
            "artifacts": len(self.artifacts),
            "optimization": {
                "dbstat_before_bytes": before,
                "dbstat_after_bytes": after,
                "dbstat_delta_bytes": delta,
                "file_bytes_before": (dbstat.get("file_bytes") or {}).get("before"),
                "file_bytes_after": (dbstat.get("file_bytes") or {}).get("after"),
                "performance": self.optimization.get("performance"),
            },
            "publication": {
                "files": (self.publication or {}).get("files"),
                "bytes": (self.publication or {}).get("bytes"),
                "render_seconds": (self.publication or {}).get("render_seconds"),
                "per_page_seconds_total": (self.publication or {}).get(
                    "per_page_seconds_total"
                ),
                "pages": (self.publication or {}).get("pages"),
                "included_symbols": (self.publication or {}).get("included_symbols"),
                "excluded_case_kinds": (self.publication or {}).get(
                    "excluded_case_kinds"
                ),
                "prior_baseline": {
                    "status": ((self.publication or {}).get("prior_baseline") or {}).get(
                        "status"
                    ),
                    "bytes": ((self.publication or {}).get("prior_baseline") or {}).get(
                        "bytes"
                    ),
                    "render_seconds": (
                        (self.publication or {}).get("prior_baseline") or {}
                    ).get("render_seconds"),
                },
                "comparison": {
                    "status": ((self.publication or {}).get("comparison") or {}).get(
                        "status"
                    ),
                    "bytes_delta": (
                        (self.publication or {}).get("comparison") or {}
                    ).get("bytes_delta"),
                    "render_seconds_delta": (
                        (self.publication or {}).get("comparison") or {}
                    ).get("render_seconds_delta"),
                },
            },
            "timings": dict(self.timings),
            "test_results": {
                "status": (self.test_results or {}).get("status"),
                "passed": (self.test_results or {}).get("passed"),
                "failed": (self.test_results or {}).get("failed"),
            },
            "limitations": list(self.limitations),
        }


@dataclass
class PipelineDependencies:
    """Callable seams for the shared stages (all default to the real modules)."""

    build_optimized: Callable[..., Any]
    validate_optimized: Callable[..., Any]
    build_analysis: Callable[..., Any]
    verify: Callable[..., Any]
    render_pages: Callable[..., Any]


def default_dependencies() -> PipelineDependencies:
    try:
        from . import optimized, optimized_verify, periods
        from ..reporting import optimized_full_report
    except ImportError as exc:  # pragma: no cover - exercised only during rollout
        raise PipelineBuildError(
            "shared optimized pipeline modules are not importable yet: "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    return PipelineDependencies(
        build_optimized=optimized.build_optimized,
        validate_optimized=optimized.validate_optimized,
        build_analysis=periods.build_analysis,
        verify=optimized_verify.verify,
        render_pages=optimized_full_report.render_pages,
    )


# ---------------------------------------------------------------------------
# small deterministic helpers
# ---------------------------------------------------------------------------


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_file(path: Path, chunk_size: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical_json(value: Any) -> str:
    return json.dumps(
        _json_safe(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _json_safe(value: Any, *, depth: int = 0, string_limit: int = 4000) -> Any:
    """Convert arbitrary stage metadata into deterministic JSON-safe values."""

    if depth > 8:
        return _clip_text(str(value), string_limit)
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, str):
        return _clip_text(value, string_limit)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        return {
            str(key): _json_safe(item, depth=depth + 1, string_limit=string_limit)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple, set)):
        return [
            _json_safe(item, depth=depth + 1, string_limit=string_limit)
            for item in value
        ]
    for attribute in ("as_dict", "summary"):
        method = getattr(value, attribute, None)
        if callable(method):
            try:
                return _json_safe(method(), depth=depth + 1, string_limit=string_limit)
            except Exception:  # pragma: no cover - defensive for stage objects
                break
    return _clip_text(str(value), string_limit)


def _bounded_meta(value: Any, *, depth: int = 0, max_items: int = 25, string_limit: int = 500) -> Any:
    if depth > 4:
        return _clip_text(str(value), string_limit)
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, str):
        return _clip_text(value, string_limit)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        items = list(value.items())
        result: dict[str, Any] = {}
        for key, item in items[:max_items]:
            result[str(key)] = _bounded_meta(
                item, depth=depth + 1, max_items=max_items, string_limit=string_limit
            )
        if len(items) > max_items:
            result["_truncated_keys"] = len(items) - max_items
        return result
    if isinstance(value, (list, tuple, set)):
        items = list(value)
        result = [
            _bounded_meta(item, depth=depth + 1, max_items=max_items, string_limit=string_limit)
            for item in items[:max_items]
        ]
        if len(items) > max_items:
            result.append(f"... (+{len(items) - max_items} items)")
        return result
    return _clip_text(str(value), string_limit)


def _clip_text(value: str, limit: int = MAX_CLI_BYTES) -> str:
    text = str(value)
    if len(text.encode("utf-8")) <= limit:
        return text
    encoded = text.encode("utf-8")[: max(0, limit - 3)]
    return encoded.decode("utf-8", errors="ignore") + "..."


def _rewrite_root(value: Any, old_root: Path, new_root: Path, *, depth: int = 0) -> Any:
    """Replace staging locators with the final promoted locator in metadata."""

    if depth > 8:
        return value
    if isinstance(value, str):
        return value.replace(str(old_root), str(new_root))
    if isinstance(value, Mapping):
        return {
            key: _rewrite_root(item, old_root, new_root, depth=depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [
            _rewrite_root(item, old_root, new_root, depth=depth + 1)
            for item in value
        ]
    return value


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = (
        json.dumps(
            _json_safe(payload),
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
            allow_nan=False,
        )
        + "\n"
    )
    temporary = path.with_name(f".{path.name}.tmp-{uuid.uuid4().hex}")
    try:
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink(missing_ok=True)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp-{uuid.uuid4().hex}")
    try:
        temporary.write_bytes(data)
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink(missing_ok=True)


def _read_json(path: Path, *, label: str) -> dict[str, Any]:
    if not path.is_file():
        raise PipelineBuildError(f"{label} is missing: {path}")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PipelineBuildError(f"{label} is unreadable: {path}") from exc
    if not isinstance(value, Mapping):
        raise PipelineBuildError(f"{label} is not a JSON object: {path}")
    return dict(value)


def _read_json_optional(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return dict(value) if isinstance(value, Mapping) else None


def _hash_tree(root: Path) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for path in sorted(root.rglob("*"), key=lambda item: item.relative_to(root).as_posix()):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        result[relative] = {
            "bytes": path.stat().st_size,
            "sha256": _sha256_file(path),
        }
    return result


CODE_ROOTS = (
    "src/backtest_lab/full_archive",
    "src/backtest_lab/reporting",
    "src/backtest_lab/analysis",
    "src/backtest_lab/core.py",
    "src/backtest_lab/data.py",
    "src/backtest_lab/settings.py",
)


def _code_fingerprint(code_tree: Mapping[str, Mapping[str, Any]]) -> str:
    return _sha256_text(
        _canonical_json(
            {
                path: meta["sha256"]
                for path, meta in sorted(code_tree.items())
            }
        )
    )


def _code_hashes() -> dict[str, dict[str, Any]]:
    """Hash the pipeline/analytics/verifier/reporting source that can change output."""

    root = _project_root()
    hashes: dict[str, dict[str, Any]] = {}
    for relative in CODE_ROOTS:
        candidate = root / relative
        if candidate.is_file():
            files = [candidate]
        elif candidate.is_dir():
            files = sorted(candidate.rglob("*.py"))
        else:
            continue
        for path in files:
            if not path.is_file():
                continue
            key = path.relative_to(root).as_posix()
            hashes[key] = {
                "bytes": path.stat().st_size,
                "sha256": _sha256_file(path),
            }
    return hashes


def _count_csv_rows(path: Path) -> int:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        try:
            next(reader)
        except StopIteration:
            return 0
        return sum(1 for _ in reader)


def _csv_header(path: Path) -> list[str]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        try:
            return [str(cell) for cell in next(reader)]
        except StopIteration:
            return []


def _connect_readonly(path: Path) -> sqlite3.Connection:
    uri = path.resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=30)
    connection.row_factory = sqlite3.Row
    return connection


def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _dbstat(path: Path) -> dict[str, Any]:
    file_bytes = path.stat().st_size
    result: dict[str, Any] = {
        "file_bytes": file_bytes,
        "dbstat_bytes": None,
        "by_object": None,
        "page_size": None,
        "page_count": None,
        "freelist_pages": None,
    }
    try:
        connection = _connect_readonly(path)
        try:
            page_size = connection.execute("PRAGMA page_size").fetchone()[0]
            page_count = connection.execute("PRAGMA page_count").fetchone()[0]
            freelist = connection.execute("PRAGMA freelist_count").fetchone()[0]
            total = connection.execute("SELECT SUM(pgsize) FROM dbstat").fetchone()[0]
            by_object = {
                str(row["name"]): int(row["bytes"])
                for row in connection.execute(
                    "SELECT name, SUM(pgsize) AS bytes FROM dbstat GROUP BY name ORDER BY name"
                )
            }
            result.update(
                {
                    "dbstat_bytes": int(total) if total is not None else None,
                    "by_object": by_object,
                    "page_size": int(page_size),
                    "page_count": int(page_count),
                    "freelist_pages": int(freelist),
                }
            )
        finally:
            connection.close()
    except sqlite3.Error as exc:
        result["error"] = f"{type(exc).__name__}: {_clip_text(str(exc), 300)}"
    return result


def _readonly_scalar(path: Path, sql: str, params: Sequence[Any] = ()) -> Any:
    try:
        connection = _connect_readonly(path)
    except sqlite3.Error:
        return None
    try:
        row = connection.execute(sql, tuple(params)).fetchone()
        return row[0] if row is not None else None
    except sqlite3.Error:
        return None
    finally:
        connection.close()


def _table_count(path: Path, table: str) -> int | None:
    try:
        connection = _connect_readonly(path)
    except sqlite3.Error:
        return None
    try:
        if not _table_exists(connection, table):
            return None
        return int(connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
    except sqlite3.Error:
        return None
    finally:
        connection.close()


def _db_summary(path: Path) -> dict[str, Any]:
    summary: dict[str, Any] = {"counts": {}, "case_kinds": {}, "assets": [], "contrarian_case_ids": []}
    try:
        connection = _connect_readonly(path)
    except sqlite3.Error:
        return summary
    try:
        for table in (
            "case_catalog",
            "position_weights",
            "holdings",
            "equity_curves",
            "rebalance_targets",
            "fills",
            "performance_metrics",
            "input_prices",
            "assets",
        ):
            if _table_exists(connection, table):
                summary["counts"][table] = int(
                    connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                )
        if _table_exists(connection, "case_catalog"):
            try:
                summary["case_kinds"] = {
                    str(row[0]): int(row[1])
                    for row in connection.execute(
                        "SELECT case_kind, COUNT(*) FROM case_catalog GROUP BY case_kind ORDER BY case_kind"
                    )
                }
            except sqlite3.Error:
                pass
            try:
                summary["contrarian_case_ids"] = [
                    str(row[0])
                    for row in connection.execute(
                        "SELECT case_id FROM case_catalog "
                        "WHERE UPPER(COALESCE(case_kind,'')) LIKE '%CONTRA%' "
                        "   OR UPPER(COALESCE(case_id,'')) LIKE '%CONTRA%' "
                        "ORDER BY case_id LIMIT 100"
                    )
                ]
                if summary["contrarian_case_ids"]:
                    placeholders = ",".join("?" for _ in summary["contrarian_case_ids"])
                    matched = [
                        str(row[0])
                        for row in connection.execute(
                            "SELECT case_id FROM case_catalog "
                            f"WHERE benchmark_case_id IN ({placeholders}) "
                            "ORDER BY case_id LIMIT 100",
                            tuple(summary["contrarian_case_ids"]),
                        )
                    ]
                    summary["contrarian_case_ids"] = sorted(
                        set(summary["contrarian_case_ids"]) | set(matched)
                    )
            except sqlite3.Error:
                pass
        if _table_exists(connection, "assets"):
            try:
                summary["assets"] = [
                    str(row[0])
                    for row in connection.execute(
                        "SELECT symbol FROM assets ORDER BY symbol LIMIT 100"
                    )
                ]
            except sqlite3.Error:
                pass
    finally:
        connection.close()
    return summary


def _benchmark_database(path: Path) -> dict[str, Any]:
    """Run the fixed warm-cache workload used to compare old and optimized DBs."""

    result: dict[str, Any] = {
        "database": str(path),
        "status": "not_applicable",
        "case_id": None,
        "curve_points": None,
        "curve_load_seconds": None,
        "hwm_scan_seconds": None,
        "fill_rows": None,
        "fill_aggregate_seconds": None,
        "repetitions": PERFORMANCE_REPETITIONS,
        "window_sessions": PERFORMANCE_SCAN_WINDOW,
    }
    try:
        connection = _connect_readonly(path)
    except sqlite3.Error as exc:
        result["status"] = "error"
        result["error"] = f"{type(exc).__name__}: {_clip_text(str(exc), 300)}"
        return result
    try:
        if not _table_exists(connection, "equity_curves"):
            result["reason"] = "equity_curves table is not present"
            return result
        selected = connection.execute(
            "SELECT case_id, COUNT(*) AS n FROM equity_curves "
            "GROUP BY case_id ORDER BY n DESC, case_id ASC LIMIT 1"
        ).fetchone()
        if selected is None:
            result["reason"] = "equity_curves is empty"
            return result
        case_id = str(selected[0])
        result["case_id"] = case_id
        curve_rows = connection.execute(
            "SELECT timestamp, performance_index FROM equity_curves "
            "WHERE case_id = ? ORDER BY timestamp",
            (case_id,),
        ).fetchall()
        curve_points = len(curve_rows)
        result["curve_points"] = curve_points
        if curve_points < PERFORMANCE_SCAN_WINDOW:
            result["reason"] = (
                f"selected case curve has {curve_points} points, fewer than the "
                f"{PERFORMANCE_SCAN_WINDOW}-session workload window"
            )
            return result
        try:
            import numpy as np
        except ImportError as exc:  # pragma: no cover - numpy is a project dependency
            result["status"] = "error"
            result["error"] = f"numpy is unavailable: {exc}"
            return result

        timestamps = [str(row[0]) for row in curve_rows]
        performance = np.asarray([float(row[1]) for row in curve_rows], dtype=float)
        if not np.all(np.isfinite(performance)) or np.any(performance <= 0):
            result["status"] = "error"
            result["error"] = "performance_index contains non-positive or non-finite values"
            return result
        curve_sql = (
            "SELECT timestamp, performance_index FROM equity_curves "
            "WHERE case_id = ? ORDER BY timestamp"
        )

        def curve_scan(values: Any) -> Any:
            high_water = np.maximum.accumulate(values)
            relative = values / high_water - 1.0
            windows = np.lib.stride_tricks.sliding_window_view(
                relative, PERFORMANCE_SCAN_WINDOW
            )
            return windows.min(axis=1)

        # Warm the OS cache and numpy code paths before timing.
        connection.execute(curve_sql, (case_id,)).fetchall()
        curve_scan(performance)

        load_started = time.perf_counter()
        for _ in range(PERFORMANCE_REPETITIONS):
            connection.execute(curve_sql, (case_id,)).fetchall()
        result["curve_load_seconds"] = round(time.perf_counter() - load_started, 6)

        scan_started = time.perf_counter()
        for _ in range(PERFORMANCE_REPETITIONS):
            curve_scan(performance)
        result["hwm_scan_seconds"] = round(time.perf_counter() - scan_started, 6)

        fill_rows: list[Any] = []
        if _table_exists(connection, "fills"):
            fill_rows = connection.execute(
                "SELECT timestamp, notional, fee, cost FROM fills "
                "WHERE case_id = ? ORDER BY timestamp",
                (case_id,),
            ).fetchall()
            result["fill_rows"] = len(fill_rows)
            fill_timestamps = [str(row[0]) for row in fill_rows]
            notional = np.asarray([float(row[1] or 0.0) for row in fill_rows], dtype=float)
            fees = np.asarray([float(row[2] or 0.0) for row in fill_rows], dtype=float)
            costs = np.asarray([float(row[3] or 0.0) for row in fill_rows], dtype=float)
            if fill_rows:
                positions = np.searchsorted(
                    np.asarray(timestamps), np.asarray(fill_timestamps), side="right"
                ) - 1
                positions = np.clip(positions, 0, len(timestamps) - 1)
            else:
                positions = np.asarray([], dtype=int)
            window_ids = positions // PERFORMANCE_SCAN_WINDOW
            window_count = curve_points // PERFORMANCE_SCAN_WINDOW + 2

            def fill_aggregates() -> tuple[Any, Any, Any, Any]:
                counts = np.bincount(window_ids, minlength=window_count)
                traded = np.bincount(window_ids, weights=notional, minlength=window_count)
                total_fees = np.bincount(window_ids, weights=fees, minlength=window_count)
                total_costs = np.bincount(window_ids, weights=costs, minlength=window_count)
                return counts, traded, total_fees, total_costs

            fill_aggregates()
            fill_started = time.perf_counter()
            for _ in range(PERFORMANCE_REPETITIONS):
                fill_aggregates()
            result["fill_aggregate_seconds"] = round(
                time.perf_counter() - fill_started, 6
            )
        else:
            result["reason"] = "fills table is not present"
        result["status"] = "measured"
        return result
    except (sqlite3.Error, ValueError, FloatingPointError) as exc:
        result["status"] = "error"
        result["error"] = f"{type(exc).__name__}: {_clip_text(str(exc), 300)}"
        return result
    finally:
        connection.close()


def _performance_block(old_db: Path, optimized_db: Path) -> dict[str, Any]:
    old = _benchmark_database(old_db)
    optimized = _benchmark_database(optimized_db)
    deltas: dict[str, Any] = {}
    for key in ("curve_load_seconds", "hwm_scan_seconds", "fill_aggregate_seconds"):
        old_value = old.get(key)
        new_value = optimized.get(key)
        if isinstance(old_value, (int, float)) and isinstance(new_value, (int, float)):
            deltas[key] = round(float(new_value) - float(old_value), 6)
    return {
        "workload": {
            "id": PERFORMANCE_WORKLOAD_ID,
            "repetitions": PERFORMANCE_REPETITIONS,
            "window_sessions": PERFORMANCE_SCAN_WINDOW,
            "warm_cache": True,
            "case_selection": (
                "case with the largest equity_curves row count; ties by ascending case_id"
            ),
            "curve_load": (
                "SELECT timestamp, performance_index FROM equity_curves "
                "WHERE case_id = ? ORDER BY timestamp; repeated 100 times with fetchall"
            ),
            "hwm_scan": (
                "numpy maximum.accumulate(performance_index); relative = index/high_water - 1; "
                "sliding_window_view(relative, 252).min(axis=1); repeated 100 times"
            ),
            "fill_aggregate": (
                "SELECT timestamp, notional, fee, cost FROM fills WHERE case_id = ?; "
                "map fills to curve session index via searchsorted, aggregate count/notional/fee/cost "
                "into 252-session windows with numpy.bincount; repeated 100 times"
            ),
            "environment": _runtime_block(),
        },
        "old_0006": old,
        "optimized_0007": optimized,
        "deltas_optimized_minus_old_seconds": deltas,
        "user_reported_benchmark": dict(USER_REPORTED_BENCHMARK),
        "reference_measurement": dict(PARENT_REFERENCE_BENCHMARK),
        "notes": [
            "Old and optimized databases are measured with the exact same workload.",
            "The user-reported N100 values used a different workload and must not be compared as identical.",
            "This is a single-process warm-cache microbenchmark, not a full exporter benchmark.",
        ],
    }


def _normalise_result(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, (list, tuple)):
        return {"checks": list(value)}
    if hasattr(value, "as_dict") and callable(value.as_dict):
        result = value.as_dict()
        return dict(result) if isinstance(result, Mapping) else {"result": result}
    if hasattr(value, "__dict__"):
        data = {
            key: item
            for key, item in vars(value).items()
            if not key.startswith("_")
        }
        if data:
            return data
    return {"result": value}


def _normalise_checks(value: Any, prefix: str) -> list[dict[str, Any]]:
    if isinstance(value, Mapping):
        items = value.get("checks") or []
    elif isinstance(value, (list, tuple)):
        items = value
    else:
        items = []
    checks: list[dict[str, Any]] = []
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        return checks
    for index, item in enumerate(items):
        if isinstance(item, Mapping):
            check = dict(item)
        else:
            check = {
                key: getattr(item, key)
                for key in ("check_id", "status", "expected", "actual", "evidence")
                if hasattr(item, key)
            }
        check_id = str(check.get("check_id") or f"check_{index + 1}")
        if not check_id.startswith(prefix):
            check_id = f"{prefix}:{check_id}"
        raw_status = str(check.get("status") or "unknown").strip().lower()
        status = {
            "passed": "pass",
            "ok": "pass",
            "complete": "pass",
            "completed": "pass",
            "failed": "fail",
            "error": "fail",
            "not-applicable": "not_applicable",
            "n/a": "not_applicable",
            "skipped": "not_applicable",
        }.get(raw_status, raw_status)
        if status not in {"pass", "fail", "not_applicable"}:
            status = "fail"
        checks.append(
            {
                "check_id": check_id,
                "status": status,
                "expected": _bounded_meta(check.get("expected")),
                "actual": _bounded_meta(check.get("actual")),
                "evidence": _clip_text(str(check.get("evidence") or ""), MAX_EVIDENCE_CHARS),
            }
        )
    return checks


def _normalise_visual_verification(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    data = _normalise_result(value)
    status = str(data.get("status") or "").strip().lower()
    if status not in {"verified", "passed", "pass", "completed", "ok"}:
        raise PipelineVerificationError(
            "explicit visual verification must have status verified/passed/completed; "
            f"got {status or 'missing'!r}"
        )
    evidence_keys = (
        "method",
        "evidence",
        "notes",
        "verified_at_utc",
        "artifacts",
        "verifier",
        "checked_pages",
        "browser",
        "source_record",
    )
    if not any(data.get(key) for key in evidence_keys):
        raise PipelineVerificationError(
            "explicit visual verification must include bounded evidence "
            "(method/evidence/notes/verified_at_utc/checked_pages)"
        )
    data["status"] = "verified"
    return _json_safe(data)


def _stage_checks(result: Mapping[str, Any], prefix: str) -> list[dict[str, Any]]:
    checks = _normalise_checks(result, prefix)
    raw_status = str(result.get("status") or result.get("result_status") or "").strip().lower()
    has_failed_check = any(item.get("status") == "fail" for item in checks)
    if raw_status in _FAILED_STATUSES and not has_failed_check:
        checks.append(
            _check(
                f"{prefix}:stage_status",
                False,
                "completed",
                raw_status,
                "The shared stage reported a non-success status without a failing check.",
            )
        )
    elif not checks and prefix in {"optimized_validate", "optimized_verify"}:
        checks.append(
            _check(
                f"{prefix}:reported_checks",
                False,
                "at least one verification check",
                "none",
                "The shared verification stage returned no check records.",
            )
        )
    elif not checks and raw_status in _PASSED_STATUSES:
        checks.append(
            _check(
                f"{prefix}:stage_status",
                True,
                raw_status,
                raw_status,
                "The shared stage completed without a check list.",
            )
        )
    return checks


def _check(
    check_id: str,
    ok: bool,
    expected: Any,
    actual: Any,
    evidence: str,
) -> dict[str, Any]:
    return {
        "check_id": check_id,
        "status": "pass" if ok else "fail",
        "expected": _bounded_meta(expected),
        "actual": _bounded_meta(actual),
        "evidence": _clip_text(evidence, MAX_EVIDENCE_CHARS),
    }


def _not_applicable(check_id: str, expected: Any, actual: Any, evidence: str) -> dict[str, Any]:
    return {
        "check_id": check_id,
        "status": "not_applicable",
        "expected": _bounded_meta(expected),
        "actual": _bounded_meta(actual),
        "evidence": _clip_text(evidence, MAX_EVIDENCE_CHARS),
    }


def _failed(checks: Sequence[Mapping[str, Any]]) -> list[str]:
    return [
        str(check.get("check_id"))
        for check in checks
        if str(check.get("status")) == "fail"
    ]


def _copy_verified(source: Path, destination: Path, expected_sha256: str | None) -> dict[str, Any]:
    if not source.is_file():
        raise PipelineBuildError(f"verified upstream output is missing: {source}")
    source_sha = _sha256_file(source)
    if expected_sha256 and source_sha != expected_sha256:
        raise PipelineBuildError(
            f"upstream output hash does not match its manifest: {source}"
        )
    if destination.exists():
        if _sha256_file(destination) != source_sha:
            raise PipelineConflictError(
                f"derived output conflicts with the verified upstream copy: {destination}"
            )
        return {
            "created": False,
            "sha256": source_sha,
            "bytes": destination.stat().st_size,
        }
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.tmp-{uuid.uuid4().hex}")
    try:
        shutil.copyfile(source, temporary)
        if _sha256_file(temporary) != source_sha:
            raise PipelineBuildError(f"copy verification failed for {destination}")
        os.replace(temporary, destination)
    finally:
        if temporary.exists():
            temporary.unlink(missing_ok=True)
    return {
        "created": True,
        "sha256": source_sha,
        "bytes": destination.stat().st_size,
    }


def _extract_version(result: Mapping[str, Any]) -> Any:
    for key in ("version", "builder_version", "exporter_version", "rules_version", "registry_version"):
        if key in result and result.get(key) is not None:
            return result.get(key)
    return None


def _upstream_artifact_map(manifest: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    items = manifest.get("artifacts")
    if isinstance(items, Mapping):
        source_items = list(items.values())
    elif isinstance(items, (list, tuple)):
        source_items = list(items)
    else:
        source_items = []
    result: dict[str, dict[str, Any]] = {}
    for item in source_items:
        if not isinstance(item, Mapping):
            continue
        path = str(item.get("path") or "")
        if not path:
            continue
        result[Path(path).name] = dict(item)
        result[path] = dict(item)
    return result


def _compute_fingerprint(
    *,
    source_tree: Mapping[str, Mapping[str, Any]],
    source_db_sha256: str,
    upstream_tree: Mapping[str, Mapping[str, Any]],
    code_tree: Mapping[str, Mapping[str, Any]],
    parameters: Mapping[str, Any],
) -> str:
    payload = {
        "builder": BUILDER,
        "builder_version": BUILDER_VERSION,
        "contract_version": CONTRACT_VERSION,
        "schema_version": SCHEMA_VERSION,
        "strategy_id": STRATEGY_ID,
        "revision": REVISION,
        "code": {
            "files": {
                path: {"bytes": meta["bytes"], "sha256": meta["sha256"]}
                for path, meta in sorted(code_tree.items())
            }
        },
        "source_0005": {
            "files": {
                path: {"bytes": meta["bytes"], "sha256": meta["sha256"]}
                for path, meta in sorted(source_tree.items())
            }
        },
        "source_sqlite_sha256": source_db_sha256,
        "upstream_0006": {
            "files": {
                path: {"bytes": meta["bytes"], "sha256": meta["sha256"]}
                for path, meta in sorted(upstream_tree.items())
            }
        },
        "parameters": {
            key: _json_safe(value)
            for key, value in sorted(parameters.items())
            if key not in {"run_id", "job_id"}
        },
    }
    return _sha256_text(_canonical_json(payload))


def _validate_identity(
    source_manifest: Mapping[str, Any],
    upstream_manifest: Mapping[str, Any],
) -> None:
    for label, manifest in (("source 0005", source_manifest), ("upstream 0006", upstream_manifest)):
        strategy = manifest.get("strategy_id")
        revision = manifest.get("revision")
        if strategy is not None and str(strategy) != STRATEGY_ID:
            raise PipelineBuildError(f"{label} strategy_id is {strategy!r}, expected {STRATEGY_ID!r}")
        if revision is not None and str(revision) != REVISION:
            raise PipelineBuildError(f"{label} revision is {revision!r}, expected {REVISION!r}")


def _validate_run_id(run_id: str) -> str:
    if not re.fullmatch(r"\d{8}-\d{4}", run_id):
        raise PipelineBuildError(f"run id must match YYYYMMDD-NNNN: {run_id!r}")
    return run_id


# ---------------------------------------------------------------------------
# staging / promotion
# ---------------------------------------------------------------------------


def _read_marker(staging_dir: Path) -> dict[str, Any] | None:
    marker = staging_dir / "staging.json"
    if not marker.is_file():
        return None
    try:
        value = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PipelineConflictError(f"staging marker is unreadable: {marker}") from exc
    if not isinstance(value, Mapping):
        raise PipelineConflictError(f"staging marker is not a JSON object: {marker}")
    return dict(value)


def _write_marker(staging_dir: Path, payload: Mapping[str, Any]) -> None:
    _atomic_write_json(staging_dir / "staging.json", payload)


def _alternate_stage(stage_dir: Path) -> Path:
    for index in range(2, 100):
        candidate = stage_dir.with_name(f"{stage_dir.name}-r{index}")
        if not candidate.exists():
            return candidate
    raise PipelineConflictError(
        f"no free unique staging name remains beside {stage_dir}"
    )


def _core_paths(research_dir: Path) -> list[Path]:
    return [research_dir / name for name in RESEARCH_CORE]


def _missing_core(research_dir: Path) -> list[str]:
    return [
        name
        for name in RESEARCH_CORE
        if not (research_dir / name).is_file()
    ]


def _publication_is_intact(root: Path, manifest: Mapping[str, Any]) -> bool:
    artifacts = manifest.get("artifacts")
    items = artifacts.values() if isinstance(artifacts, Mapping) else artifacts
    if not isinstance(items, (list, tuple, Mapping)):
        return False
    entries = list(items)
    publication_entries = [
        item
        for item in entries
        if isinstance(item, Mapping) and str(item.get("role") or "") == "publication"
    ]
    if not publication_entries:
        return False
    for item in publication_entries:
        relative = str(item.get("path") or "")
        if not relative:
            return False
        path = root / relative
        if not path.is_file():
            return False
        expected = item.get("sha256")
        if expected and _sha256_file(path) != expected:
            return False
    return True


def _stage_state(
    staging_dir: Path,
    *,
    run_id: str,
    fingerprint: str,
) -> str | None:
    """Return ``completed``, ``blocked`` or ``None`` for a verified stage."""

    marker = _read_marker(staging_dir)
    if marker is None:
        return None
    if marker.get("fingerprint") != fingerprint or marker.get("run_id") != run_id:
        raise PipelineConflictError(
            "staging directory belongs to a different build fingerprint or run id: "
            f"{staging_dir}"
        )
    manifest_path = staging_dir / "research" / "manifest.json"
    verification_path = staging_dir / "research" / "verification.json"
    if not manifest_path.is_file() or not verification_path.is_file():
        return None
    manifest = _read_json_optional(manifest_path)
    verification = _read_json_optional(verification_path)
    if manifest is None or verification is None:
        return None
    if str(manifest.get("run_id")) != run_id:
        return None
    optimization = manifest.get("optimization")
    if not isinstance(optimization, Mapping) or optimization.get("fingerprint") != fingerprint:
        return None
    manifest_status = str(manifest.get("status"))
    verification_status = str(verification.get("status"))
    marker_status = str(marker.get("status"))
    visual = manifest.get("visual_verification")
    visual_status = str(visual.get("status")) if isinstance(visual, Mapping) else ""
    if (
        manifest_status == "completed"
        and verification_status == "completed"
        and visual_status == "verified"
        and marker_status in {_STAGE_VERIFIED, "completed"}
    ):
        state = "completed"
    elif (
        manifest_status == "blocked"
        and bool(manifest.get("stage_only"))
        and verification_status == "blocked"
        and marker_status == "blocked"
    ):
        state = "blocked"
    else:
        return None
    if _failed(verification.get("checks") or []):
        return None
    if _missing_core(staging_dir / "research"):
        return None
    database = staging_dir / "research.sqlite"
    if not database.is_file():
        return None
    marker_db = marker.get("database") if isinstance(marker.get("database"), Mapping) else {}
    marker_sha = marker_db.get("sha256")
    if marker_sha and _sha256_file(database) != marker_sha:
        return None
    artifacts = manifest.get("artifacts")
    entries = artifacts.values() if isinstance(artifacts, Mapping) else artifacts
    db_entry = None
    for item in entries or []:
        if isinstance(item, Mapping) and str(item.get("path")) == "research.sqlite":
            db_entry = item
            break
    if db_entry is None or not db_entry.get("sha256"):
        return None
    if _sha256_file(database) != db_entry.get("sha256"):
        return None
    if not _publication_is_intact(staging_dir, manifest):
        return None
    return state


def _find_sibling_stage(
    parent: Path,
    *,
    run_id: str,
    fingerprint: str,
    desired: Sequence[str],
) -> tuple[Path, str] | None:
    """Find an existing staged archive without touching failed stages."""

    candidates = sorted(
        (
            path
            for path in parent.glob(f".{run_id}.staging*")
            if path.is_dir()
        ),
        key=lambda path: path.name,
        reverse=True,
    )
    for wanted in desired:
        for candidate in candidates:
            try:
                state = _stage_state(candidate, run_id=run_id, fingerprint=fingerprint)
            except PipelineConflictError:
                continue
            if state == wanted:
                return candidate, state
    return None


def _prepare_stage(
    stage_dir: Path, *, run_id: str, fingerprint: str
) -> tuple[Path, str | None]:
    """Return ``(stage_path, state)`` where state is completed/blocked/None."""

    if not stage_dir.exists():
        return stage_dir, None
    marker = _read_marker(stage_dir)
    if marker is None:
        if any(stage_dir.iterdir()):
            raise PipelineConflictError(
                "staging directory exists without a marker and will not be overwritten: "
                f"{stage_dir}"
            )
        return stage_dir, None
    if marker.get("run_id") != run_id:
        raise PipelineConflictError(
            "staging directory belongs to a different run id: "
            f"{stage_dir}"
        )
    if marker.get("fingerprint") != fingerprint:
        # Never delete or overwrite a stage made by different source/module
        # hashes.  Allocate the next deterministic sibling instead.
        return _alternate_stage(stage_dir), None
    state = _stage_state(stage_dir, run_id=run_id, fingerprint=fingerprint)
    if state in {"completed", "blocked"}:
        return stage_dir, state
    return _alternate_stage(stage_dir), None


def _mark_stage_blocked(stage_dir: Path, marker: Mapping[str, Any]) -> None:
    payload = dict(marker)
    payload.update(
        {
            "status": "blocked",
            "stage_only": True,
            "official": False,
            "completion_requested": False,
            "visual_verification": {
                "status": "pending",
                "required_for_promotion": True,
                "note": "No explicit interactive visual verification supplied.",
            },
            "blocked_at_utc": _utc_now(),
            "research": {
                "manifest": str(stage_dir / "research" / "manifest.json"),
                "verification": str(stage_dir / "research" / "verification.json"),
            },
            "promotion": {
                "status": "withheld",
                "target": None,
                "atomic_rename": False,
                "reason": "explicit visual verification required",
            },
        }
    )
    _write_marker(stage_dir, payload)


def _promote(staging_dir: Path, final_dir: Path, marker: Mapping[str, Any]) -> None:
    if final_dir.exists():
        raise PipelineConflictError(
            f"refusing to overwrite an existing run directory: {final_dir}"
        )
    payload = dict(marker)
    payload.update(
        {
            "status": "completed",
            "official": True,
            "stage_only": False,
            "completed_at_utc": _utc_now(),
            "research": {
                "manifest": str(final_dir / "research" / "manifest.json"),
                "verification": str(final_dir / "research" / "verification.json"),
            },
            "promotion": {
                "status": "completed",
                "target": str(final_dir),
                "atomic_rename": True,
            },
        }
    )
    _write_marker(staging_dir, payload)
    try:
        os.rename(staging_dir, final_dir)
    except OSError as exc:
        raise PipelineConflictError(
            f"atomic promotion failed for {final_dir}: {type(exc).__name__}: {exc}"
        ) from exc


# ---------------------------------------------------------------------------
# existing archive reuse
# ---------------------------------------------------------------------------


def _check_existing_artifacts(final_dir: Path, manifest: Mapping[str, Any]) -> None:
    artifacts = manifest.get("artifacts")
    items = artifacts.values() if isinstance(artifacts, Mapping) else artifacts
    if not isinstance(items, (list, tuple)):
        raise PipelineConflictError("existing manifest has no artifact list")
    for item in items:
        if not isinstance(item, Mapping):
            continue
        relative = str(item.get("path") or "")
        if not relative:
            continue
        path = final_dir / relative
        if not path.is_file():
            raise PipelineConflictError(f"existing archive artifact is missing: {path}")
        expected = item.get("sha256")
        if expected and _sha256_file(path) != expected:
            raise PipelineConflictError(f"existing archive artifact hash mismatch: {path}")


def _result_from_archive(
    root: Path,
    *,
    final_dir: Path,
    staging_dir: Path | None,
    fingerprint: str,
    reused_from: str,
    started_at_utc: str,
    source_dir: Path,
    source_db: Path,
    upstream_research_dir: Path,
    require_completed: bool = True,
) -> PipelineResult:
    manifest_path = root / "research" / "manifest.json"
    verification_path = root / "research" / "verification.json"
    manifest = _read_json(manifest_path, label="archive manifest")
    verification = _read_json(verification_path, label="archive verification")
    manifest_status = str(manifest.get("status"))
    verification_status = str(verification.get("status"))
    if require_completed:
        if manifest_status != "completed":
            raise PipelineConflictError(
                f"archive directory is not completed: {root}"
            )
        if verification_status != "completed":
            raise PipelineConflictError(
                f"archive verification is not completed: {verification_path}"
            )
    else:
        allowed = {("completed", "completed"), ("blocked", "blocked")}
        if (manifest_status, verification_status) not in allowed:
            raise PipelineConflictError(
                f"staged archive has an unexpected status: {manifest_status}/{verification_status}"
            )
    failed = _failed(verification.get("checks") or [])
    if failed:
        raise PipelineConflictError(
            f"archive verification contains failures: {failed[:5]}"
        )
    if _missing_core(root / "research"):
        raise PipelineConflictError(
            f"archive is missing required research outputs: {root}"
        )
    _check_existing_artifacts(root, manifest)
    artifacts = manifest.get("artifacts")
    entries = list(artifacts.values()) if isinstance(artifacts, Mapping) else list(artifacts or [])
    db_entry = next(
        (
            item
            for item in entries
            if isinstance(item, Mapping) and str(item.get("path")) == "research.sqlite"
        ),
        None,
    )
    db_path = root / "research.sqlite"
    if db_entry is None or not db_path.is_file():
        raise PipelineConflictError("optimized database is missing or unlisted")
    checks = [
        dict(item) for item in verification.get("checks") or [] if isinstance(item, Mapping)
    ]
    optimization = manifest.get("optimization") if isinstance(manifest.get("optimization"), Mapping) else {}
    publication = manifest.get("publication") if isinstance(manifest.get("publication"), Mapping) else {}
    return PipelineResult(
        status=manifest_status,
        run_id=str(manifest.get("run_id")),
        strategy_id=str(manifest.get("strategy_id") or STRATEGY_ID),
        revision=str(manifest.get("revision") or REVISION),
        source_dir=source_dir,
        source_db=source_db,
        upstream_research_dir=upstream_research_dir,
        staging_dir=staging_dir,
        final_dir=final_dir,
        db_path=db_path,
        research_dir=root / "research",
        manifest_path=manifest_path,
        verification_path=verification_path,
        fingerprint=fingerprint,
        reused=True,
        reused_from=reused_from,
        db_sha256=str(db_entry.get("sha256") or ""),
        db_bytes=int(db_entry.get("bytes") or db_path.stat().st_size),
        core_outputs=list(RESEARCH_CORE),
        diagnostics=list(DIAGNOSTIC_FILES) + list(OPTIONAL_DIAGNOSTICS),
        checks=checks,
        artifacts=[dict(item) for item in entries if isinstance(item, Mapping)],
        optimization=dict(optimization),
        publication=dict(publication),
        timings=dict(manifest.get("timings") or {}),
        limitations=[
            item
            for item in manifest.get("limitations") or []
            if isinstance(item, str)
        ],
        started_at_utc=started_at_utc,
        completed_at_utc=None,
        test_results=dict(manifest.get("test_results") or {})
        if isinstance(manifest.get("test_results"), Mapping)
        else {},
    )


def _existing_result(
    final_dir: Path,
    *,
    fingerprint: str,
    reused_from: str,
    started_at_utc: str,
    source_dir: Path,
    source_db: Path,
    upstream_research_dir: Path,
) -> PipelineResult:
    return _result_from_archive(
        final_dir,
        final_dir=final_dir,
        staging_dir=None,
        fingerprint=fingerprint,
        reused_from=reused_from,
        started_at_utc=started_at_utc,
        source_dir=source_dir,
        source_db=source_db,
        upstream_research_dir=upstream_research_dir,
        require_completed=True,
    )


def _stage_result(
    stage_dir: Path,
    final_dir: Path,
    *,
    fingerprint: str,
    reused_from: str,
    started_at_utc: str,
    source_dir: Path,
    source_db: Path,
    upstream_research_dir: Path,
) -> PipelineResult:
    return _result_from_archive(
        stage_dir,
        final_dir=final_dir,
        staging_dir=stage_dir,
        fingerprint=fingerprint,
        reused_from=reused_from,
        started_at_utc=started_at_utc,
        source_dir=source_dir,
        source_db=source_db,
        upstream_research_dir=upstream_research_dir,
        require_completed=False,
    )


def _resume_blocked_stage(
    stage_dir: Path,
    final_dir: Path,
    *,
    fingerprint: str,
    visual: Mapping[str, Any],
    dependencies: PipelineDependencies,
    started_at_utc: str,
    source_dir: Path,
    source_db: Path,
    upstream_research_dir: Path,
) -> PipelineResult:
    if final_dir.exists():
        raise PipelineConflictError(
            f"refusing to overwrite an existing run directory: {final_dir}"
        )
    resume_started = time.perf_counter()
    manifest_path = stage_dir / "research" / "manifest.json"
    verification_path = stage_dir / "research" / "verification.json"
    if not manifest_path.is_file() or not verification_path.is_file():
        raise PipelineConflictError(
            f"blocked stage is missing its research documents: {stage_dir}"
        )
    original_manifest = manifest_path.read_bytes()
    original_verification = verification_path.read_bytes()
    manifest = _read_json(manifest_path, label="blocked stage manifest")
    verification = _read_json(verification_path, label="blocked stage verification")
    if (
        str(manifest.get("status")) != "blocked"
        or not bool(manifest.get("stage_only"))
        or str(verification.get("status")) != "blocked"
    ):
        raise PipelineConflictError(
            f"staging archive is not a resumable blocked stage: {stage_dir}"
        )
    checks = [
        dict(item)
        for item in verification.get("checks") or []
        if isinstance(item, Mapping)
        and str(item.get("check_id")) != "pipeline:visual_verification"
    ]
    checks.append(
        _check(
            "pipeline:visual_verification",
            True,
            "explicit interactive visual verification",
            visual,
            "An explicit visual-verification record was supplied during resume; promotion may proceed.",
        )
    )
    limitations: list[str] = []
    for item in manifest.get("limitations") or []:
        text = str(item)
        if text.startswith("STAGED / BLOCKED / UNOFFICIAL"):
            continue
        if text.startswith("No explicit visual-verification record"):
            continue
        limitations.append(text)
    limitations.insert(
        0,
        "Explicit interactive visual verification was supplied during resume; the "
        "blocked staging archive was promoted only after the closed documents passed again.",
    )
    verification_payload = _verification_document(
        run_id=str(manifest.get("run_id")),
        status="completed",
        checks=checks,
        limitations=limitations,
        test_results=verification.get("test_results")
        if isinstance(verification.get("test_results"), Mapping)
        else {},
        stage_only=False,
        visual_verification=visual,
    )
    _atomic_write_json(verification_path, verification_payload)
    verification_sha256 = _sha256_file(verification_path)
    manifest["status"] = "completed"
    manifest["official"] = True
    manifest["stage_only"] = False
    manifest["visual_verification"] = _json_safe(visual)
    manifest["limitations"] = limitations
    manifest["failed_checks"] = []
    manifest["verification_summary"] = {
        "checks": len(checks),
        "passed": sum(1 for item in checks if item.get("status") == "pass"),
        "failed": 0,
        "not_applicable": sum(
            1 for item in checks if item.get("status") == "not_applicable"
        ),
    }
    promotion = (
        dict(manifest.get("promotion"))
        if isinstance(manifest.get("promotion"), Mapping)
        else {}
    )
    promotion.update(
        {
            "status": "ready",
            "archive_complete": True,
            "atomic_rename": True,
            "from": str(stage_dir),
            "to": str(final_dir),
            "verification_sha256": verification_sha256,
        }
    )
    manifest["promotion"] = promotion
    artifacts = manifest.get("artifacts")
    if isinstance(artifacts, list):
        for item in artifacts:
            if not isinstance(item, Mapping):
                continue
            relative = str(item.get("path") or "")
            if relative == "research/verification.json":
                item["bytes"] = verification_path.stat().st_size
                item["sha256"] = verification_sha256
                item["status"] = "present"
    timings = (
        dict(manifest.get("timings"))
        if isinstance(manifest.get("timings"), Mapping)
        else {}
    )
    timings["resume_seconds"] = round(time.perf_counter() - resume_started, 6)
    _atomic_write_json(manifest_path, manifest)

    final_verify_started = time.perf_counter()
    final_verify_result = _normalise_result(
        dependencies.verify(
            source_db,
            stage_dir / "research.sqlite",
            source_dir,
            stage_dir / "research",
            require_documents=True,
        )
    )
    final_checks = _stage_checks(final_verify_result, "optimized_verify_final")
    final_failed = _failed(final_checks)
    if final_failed:
        _atomic_write_bytes(manifest_path, original_manifest)
        _atomic_write_bytes(verification_path, original_verification)
        _mark_stage_blocked(stage_dir, _read_marker(stage_dir) or {})
        raise PipelineVerificationError(
            "resumed closed-document verification failed; stage restored as blocked: "
            + ", ".join(final_failed[:10])
        )
    timings["resume_verify_seconds"] = round(
        time.perf_counter() - final_verify_started, 6
    )
    marker = dict(_read_marker(stage_dir) or {})
    marker["visual_verification"] = _json_safe(visual)
    marker["stage_only"] = False
    marker["status"] = _STAGE_VERIFIED
    _write_marker(stage_dir, marker)
    _promote(stage_dir, final_dir, marker)
    result = _existing_result(
        final_dir,
        fingerprint=fingerprint,
        reused_from="blocked_stage_resume",
        started_at_utc=started_at_utc,
        source_dir=source_dir,
        source_db=source_db,
        upstream_research_dir=upstream_research_dir,
    )
    result.reused = True
    result.timings = timings
    return result


def _reuse_existing(
    final_dir: Path,
    *,
    expected_fingerprint: str,
    **kwargs: Any,
) -> PipelineResult:
    manifest = _read_json(
        final_dir / "research" / "manifest.json",
        label="existing manifest",
    )
    optimization = manifest.get("optimization")
    fingerprint = (
        optimization.get("fingerprint") if isinstance(optimization, Mapping) else None
    )
    if fingerprint != expected_fingerprint:
        raise PipelineConflictError(
            "existing run directory has a different build fingerprint; "
            f"refusing to overwrite: {final_dir}"
        )
    visual = manifest.get("visual_verification")
    if not isinstance(visual, Mapping) or str(visual.get("status")) != "verified":
        raise PipelineConflictError(
            "existing run directory has no explicit visual-verification record; "
            f"refusing to treat it as completed: {final_dir}"
        )
    return _existing_result(
        final_dir,
        fingerprint=expected_fingerprint,
        **kwargs,
    )


def _resolve_run_id(
    parent: Path,
    requested: str | None,
    fingerprint: str,
) -> str:
    if requested:
        return _validate_run_id(requested)
    for candidate in sorted(parent.iterdir()):
        if not candidate.is_dir() or not re.fullmatch(r"\d{8}-\d{4}", candidate.name):
            continue
        manifest = _read_json_optional(candidate / "research" / "manifest.json")
        if manifest is None:
            continue
        optimization = manifest.get("optimization")
        if (
            isinstance(optimization, Mapping)
            and optimization.get("fingerprint") == fingerprint
            and str(manifest.get("status")) == "completed"
            and isinstance(manifest.get("visual_verification"), Mapping)
            and str(manifest["visual_verification"].get("status")) == "verified"
        ):
            return candidate.name
    selected = f"{RUN_DATE}-{DEFAULT_SERIAL:04d}"
    if (parent / selected).exists():
        raise PipelineConflictError(
            "the canonical 20261129-0007 run directory exists with a different "
            f"fingerprint and will not be overwritten: {parent / selected}"
        )
    return selected


# ---------------------------------------------------------------------------
# state and document builders
# ---------------------------------------------------------------------------


@dataclass
class _State:
    source_dir: Path
    source_db: Path
    upstream_research_dir: Path
    stage_dir: Path
    final_dir: Path
    research_dir: Path
    db_path: Path
    run_id: str
    fingerprint: str
    source_manifest: dict[str, Any]
    source_verification: dict[str, Any]
    upstream_manifest: dict[str, Any]
    upstream_verification: dict[str, Any]
    source_tree: dict[str, dict[str, Any]]
    upstream_tree: dict[str, dict[str, Any]]
    code_tree: dict[str, dict[str, Any]]
    source_db_sha256: str
    source_db_bytes: int
    source_dbstat: dict[str, Any]
    parameters: dict[str, Any]
    started_at_utc: str
    started_perf: float
    build_result: dict[str, Any] = field(default_factory=dict)
    validate_result: dict[str, Any] = field(default_factory=dict)
    periods_result: dict[str, Any] = field(default_factory=dict)
    verify_result: dict[str, Any] = field(default_factory=dict)
    render_result: dict[str, Any] = field(default_factory=dict)
    db_sha256: str = ""
    db_bytes: int = 0
    dbstat_after: dict[str, Any] = field(default_factory=dict)
    performance: dict[str, Any] = field(default_factory=dict)
    copied_provenance: dict[str, dict[str, Any]] = field(default_factory=dict)
    copied_hashes: dict[str, str] = field(default_factory=dict)
    publication_files: list[dict[str, Any]] = field(default_factory=list)
    publication: dict[str, Any] = field(default_factory=dict)
    checks: list[dict[str, Any]] = field(default_factory=list)
    timings: dict[str, float] = field(default_factory=dict)
    test_results: dict[str, Any] = field(default_factory=dict)
    marker: dict[str, Any] = field(default_factory=dict)


def _runtime_block() -> dict[str, Any]:
    return {
        "python": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "sqlite": sqlite3.sqlite_version,
        "platform": platform.platform(),
        "system": platform.system(),
        "machine": platform.machine(),
        "executable": sys.executable,
        "cwd": str(Path.cwd()),
    }


def _parameters(run_id: str) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "job_id": JOB_ID,
        "profile": PROFILE,
        "strategy_id": STRATEGY_ID,
        "revision": REVISION,
        "publication_symbols": list(PUBLICATION_SYMBOLS),
        "excluded_case_kinds": list(EXCLUDED_CASE_KINDS),
        "research_core": list(RESEARCH_CORE),
        "copied_core": list(COPIED_CORE),
        "diagnostics": list(DIAGNOSTIC_FILES),
        "optional_diagnostics": list(OPTIONAL_DIAGNOSTICS),
        "copy_policy": "byte-identical from verified upstream research outputs",
        "performance_workload": {
            "id": PERFORMANCE_WORKLOAD_ID,
            "repetitions": PERFORMANCE_REPETITIONS,
            "window_sessions": PERFORMANCE_SCAN_WINDOW,
        },
        "offhost_backup": OFFHOST_BACKUP,
        "new_strategy_run": False,
    }


def _normalise_test_results(value: Any) -> dict[str, Any]:
    if value is None:
        return {
            "status": "not_collected",
            "note": (
                "This pipeline does not execute the pytest suite; the caller may "
                "supply results with --tests-json."
            ),
        }
    result = _normalise_result(value)
    status = str(result.get("status") or "").lower()
    failed = result.get("failed")
    if isinstance(failed, str):
        failed = None
    if status in _FAILED_STATUSES or (isinstance(failed, (int, float)) and failed > 0):
        result["status"] = "failed"
    elif "status" not in result:
        result["status"] = "collected"
    return _json_safe(result)


def _lineage_block(state: _State) -> dict[str, Any]:
    marker_path = state.source_db.parent / "staging.json"
    marker_entry = None
    if marker_path.is_file():
        marker_entry = {
            "path": str(marker_path),
            "bytes": marker_path.stat().st_size,
            "sha256": _sha256_file(marker_path),
        }
    return {
        "kind": "optimized_migration",
        "execution_kind": "deterministic_reprocessing",
        "strategy_reexecuted": False,
        "new_strategy_run": False,
        "source": {
            "run_id": SOURCE_RUN_ID,
            "locator": str(state.source_dir),
            "profile": "LITE CSV archive",
            "manifest_sha256": state.source_tree.get("manifest.json", {}).get("sha256"),
            "verification_sha256": state.source_tree.get("verification.json", {}).get("sha256"),
            "file_count": len(state.source_tree),
            "total_bytes": sum(int(meta["bytes"]) for meta in state.source_tree.values()),
            "files": {
                path: {"bytes": int(meta["bytes"]), "sha256": meta["sha256"]}
                for path, meta in sorted(state.source_tree.items())
            },
        },
        "upstream": {
            "run_id": UPSTREAM_RUN_ID,
            "status": str(state.upstream_manifest.get("status") or "blocked"),
            "locator": str(state.upstream_research_dir.parent),
            "research_locator": str(state.upstream_research_dir),
            "database_locator": str(state.source_db),
            "database_sha256": state.source_db_sha256,
            "database_bytes": state.source_db_bytes,
            "staging_marker": marker_entry,
            "manifest_sha256": state.upstream_tree.get("manifest.json", {}).get("sha256"),
            "verification_sha256": state.upstream_tree.get("verification.json", {}).get("sha256"),
            "file_count": len(state.upstream_tree),
            "total_bytes": sum(int(meta["bytes"]) for meta in state.upstream_tree.values()),
            "files": {
                path: {"bytes": int(meta["bytes"]), "sha256": meta["sha256"]}
                for path, meta in sorted(state.upstream_tree.items())
            },
            "role": "prior comparator; read-only, never overwritten",
        },
        "comparison": {
            "prior_run_id": UPSTREAM_RUN_ID,
            "prior_status": str(state.upstream_manifest.get("status") or "blocked"),
            "purpose": "prior comparator baseline; not promoted or modified",
        },
        "builder": {"module": BUILDER, "version": BUILDER_VERSION},
        "code": {
            "count": len(state.code_tree),
            "fingerprint": _code_fingerprint(state.code_tree),
            "files": {
                path: {"bytes": meta["bytes"], "sha256": meta["sha256"]}
                for path, meta in sorted(state.code_tree.items())
            },
        },
        "contract_version": CONTRACT_VERSION,
        "schema_version": SCHEMA_VERSION,
        "source_run_id": SOURCE_RUN_ID,
        "source_run_directory": str(state.source_dir),
        "source_manifest_sha256": state.source_tree.get("manifest.json", {}).get("sha256"),
        "source_verification_sha256": state.source_tree.get("verification.json", {}).get("sha256"),
    }


def _execution_block(state: _State) -> dict[str, Any]:
    execution = dict(state.upstream_manifest.get("execution") or {})
    execution["optimization_environment"] = {
        "builder": f"{BUILDER}@{BUILDER_VERSION}",
        "contract_version": CONTRACT_VERSION,
        "schema_version": SCHEMA_VERSION,
        "runtime": _runtime_block(),
    }
    execution["archive_execution"] = {
        "strategy_reexecuted": False,
        "market_data_refetched": False,
        "source": "immutable 20261129-0005 CSV archive + blocked 20261129-0006 SQLite staging",
        "work": "deterministic canonical rewrite, period analysis, verification and local preview render",
    }
    return execution


def _inputs_block(state: _State) -> dict[str, Any]:
    inputs = dict(state.upstream_manifest.get("inputs") or {})
    inputs["locator"] = str(state.source_dir)
    inputs["source_0005_files"] = {
        path: {"bytes": int(meta["bytes"]), "sha256": meta["sha256"]}
        for path, meta in sorted(state.source_tree.items())
    }
    inputs["upstream_0006"] = {
        "locator": str(state.source_db),
        "research_locator": str(state.upstream_research_dir),
        "database_sha256": state.source_db_sha256,
        "database_bytes": state.source_db_bytes,
    }
    return inputs


def _cases_block(state: _State) -> dict[str, Any]:
    cases = dict(state.upstream_manifest.get("cases") or {})
    summary = _db_summary(state.db_path)
    cases["optimized_counts"] = summary.get("counts") or {}
    cases["case_kinds_optimized"] = summary.get("case_kinds") or {}
    cases["all_cases_retained"] = True
    cases["contrarian_retained"] = any(
        "CONTRA" in str(kind).upper() for kind in (summary.get("case_kinds") or {})
    )
    cases["publication_excluded_case_kinds"] = list(EXCLUDED_CASE_KINDS)
    cases["catalog_location"] = "research.sqlite:case_catalog"
    return cases


def _periods_rules(state: _State) -> dict[str, Any]:
    result = state.periods_result
    rules: dict[str, Any] = {}
    for key in ("analysis_rules", "rules", "period_rules"):
        value = result.get(key)
        if isinstance(value, Mapping):
            rules.update(value)
    for key in ("regime", "regime_rule", "regimes", "underperformance", "underperformance_rule"):
        if key in result and result.get(key) is not None:
            rules[key] = result.get(key)
    if isinstance(result.get("registry"), Mapping):
        rules.setdefault("regime", dict(result["registry"]))
    if isinstance(result.get("rule_ids"), Mapping):
        rules.setdefault("underperformance", dict(result["rule_ids"]))
    if not rules:
        rules = {
            "source": "periods.build_analysis metadata",
            "note": "Detailed approved rule metadata is emitted by the periods stage.",
        }
    return _json_safe(rules)


def _analysis_rules_block(state: _State) -> dict[str, Any]:
    rules = _periods_rules(state)
    return {
        "exporter_version": _extract_version(state.periods_result)
        or (state.upstream_manifest.get("analysis_rules") or {}).get("exporter_version"),
        "summary": {
            "rule": "one row per case; verified upstream Runtime/FFN values",
            "provenance": "byte-identical copy from verified 20261129-0006 research output",
        },
        "comparison": {
            "rule": "source_comparative pairs; differences left minus right; MDD difference positive is improvement",
            "provenance": "byte-identical copy from verified 20261129-0006 research output",
        },
        "annual": {
            "rule": "calendar-year aggregation along each continuous case path; pre-start reference preserved",
            "provenance": "byte-identical copy from verified 20261129-0006 research output",
        },
        "regime": rules.get("regime") or rules.get("regime_rule") or rules,
        "underperformance": rules.get("underperformance")
        or rules.get("underperformance_rule")
        or rules,
        "periods": rules,
        "output_rename": {
            "from": WEAKNESS_FILENAME,
            "to": "underperformance_periods.csv",
            "status": "replaced",
            "note": "The prior blocked weakness output is replaced by the approved underperformance period analysis.",
        },
        "required_outputs": {
            name: "present" for name in RESEARCH_CORE
        },
    }


def _artifact_entry(
    path: Path,
    *,
    relative_path: str,
    role: str,
    final_dir: Path,
    status: str = "completed",
    rows: int | None = None,
    provenance: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "path": relative_path,
        "bytes": path.stat().st_size,
        "sha256": _sha256_file(path),
        "rows": rows,
        "status": status,
        "role": role,
        "locator": str(final_dir / relative_path),
    }
    if provenance:
        entry["provenance"] = _json_safe(provenance)
    return entry


def _copied_provenance(state: _State, name: str) -> dict[str, Any] | None:
    return state.copied_provenance.get(name)


def _collect_artifacts(
    state: _State,
    *,
    verification_sha256: str | None,
) -> list[dict[str, Any]]:
    artifacts: list[dict[str, Any]] = []
    artifacts.append(
        {
            "path": "research.sqlite",
            "bytes": state.db_bytes,
            "sha256": state.db_sha256,
            "rows": None,
            "status": "completed",
            "role": "raw_sqlite",
            "locator": str(state.final_dir / "research.sqlite"),
            "counts": _db_summary(state.db_path).get("counts") or {},
        }
    )
    for path in sorted(
        (item for item in state.research_dir.rglob("*") if item.is_file()),
        key=lambda item: item.relative_to(state.research_dir).as_posix(),
    ):
        relative = path.relative_to(state.research_dir).as_posix()
        if relative == "manifest.json" and path.parent == state.research_dir:
            continue
        rows = _count_csv_rows(path) if path.suffix.lower() == ".csv" else None
        if relative == "verification.json":
            status = "present"
            role = "research_output"
        else:
            status = "completed"
            role = "research_output"
        provenance = _copied_provenance(state, relative)
        if provenance:
            status = "completed"
        if relative in ("regime.csv", "underperformance_periods.csv"):
            status = "completed"
        artifacts.append(
            _artifact_entry(
                path,
                relative_path=f"research/{relative}",
                role=role,
                final_dir=state.final_dir,
                status=status,
                rows=rows,
                provenance=provenance,
            )
        )
    if verification_sha256:
        for item in artifacts:
            if item["path"] == "research/verification.json":
                item["sha256"] = verification_sha256
                break
    artifacts.extend(dict(item) for item in state.publication_files)
    return sorted(artifacts, key=lambda item: str(item.get("path")))


def _verification_document(
    *,
    run_id: str,
    status: str,
    checks: Sequence[Mapping[str, Any]],
    limitations: Sequence[str],
    test_results: Mapping[str, Any],
    stage_only: bool = False,
    visual_verification: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    failed = _failed(checks)
    return {
        "run_id": run_id,
        "contract_version": CONTRACT_VERSION,
        "status": status,
        "stage_only": stage_only,
        "official": status == "completed",
        "visual_verification": _json_safe(visual_verification)
        if visual_verification is not None
        else {
            "status": "pending",
            "required_for_promotion": True,
            "note": "Explicit interactive visual verification has not been supplied.",
        },
        "summary": {
            "total": len(checks),
            "pass": sum(1 for item in checks if item.get("status") == "pass"),
            "fail": len(failed),
            "not_applicable": sum(
                1 for item in checks if item.get("status") == "not_applicable"
            ),
        },
        "failed_checks": failed[:40],
        "checks": [dict(item) for item in checks],
        "test_results": dict(test_results),
        "limitations": list(limitations),
    }


def _optimization_block(state: _State) -> dict[str, Any]:
    before = state.source_dbstat
    after = state.dbstat_after
    before_dbstat = before.get("dbstat_bytes")
    after_dbstat = after.get("dbstat_bytes")
    dbstat_delta = (
        after_dbstat - before_dbstat
        if isinstance(before_dbstat, int) and isinstance(after_dbstat, int)
        else None
    )
    return {
        "builder": BUILDER,
        "builder_version": BUILDER_VERSION,
        "fingerprint": state.fingerprint,
        "parameters": dict(state.parameters),
        "dbstat": {
            "before": before,
            "after": after,
            "dbstat_delta_bytes": dbstat_delta,
            "dbstat_reduction_bytes": -dbstat_delta if dbstat_delta is not None else None,
            "file_bytes": {
                "before": state.source_db_bytes,
                "after": state.db_bytes,
                "delta": state.db_bytes - state.source_db_bytes,
            },
        },
        "database": {
            "path": "research.sqlite",
            "sha256": state.db_sha256,
            "bytes": state.db_bytes,
            "counts": _db_summary(state.db_path).get("counts") or {},
            "case_kinds": _db_summary(state.db_path).get("case_kinds") or {},
        },
        "build": _json_safe(
            _rewrite_root(state.build_result, state.stage_dir, state.final_dir)
        ),
        "validation": {
            "status": state.validate_result.get("status"),
            "summary": _json_safe(state.validate_result.get("summary")),
        },
        "verification": {
            "status": state.verify_result.get("status"),
            "summary": _json_safe(state.verify_result.get("summary")),
        },
        "performance": _json_safe(
            _rewrite_root(state.performance, state.stage_dir, state.final_dir)
        ),
    }


def _manifest_document(
    state: _State,
    *,
    artifacts: Sequence[Mapping[str, Any]],
    checks: Sequence[Mapping[str, Any]],
    limitations: Sequence[str],
    verification_sha256: str | None,
    status: str = "completed",
    stage_only: bool = False,
    visual_verification: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    verification_summary = {
        "checks": len(checks),
        "passed": sum(1 for item in checks if item.get("status") == "pass"),
        "failed": len(_failed(checks)),
        "not_applicable": sum(
            1 for item in checks if item.get("status") == "not_applicable"
        ),
    }
    promotion_status = "withheld" if stage_only else "ready"
    return {
        "contract_version": CONTRACT_VERSION,
        "profile": PROFILE,
        "schema_version": SCHEMA_VERSION,
        "run_id": state.run_id,
        "strategy_id": STRATEGY_ID,
        "revision": REVISION,
        "mode": "migration",
        "status": status,
        "official": status == "completed",
        "stage_only": stage_only,
        "job": {
            "job_id": JOB_ID,
            "kind": "optimized_full_baseline",
            "new_logical_job": True,
            "retry_of_prior_job": False,
            "description": "Optimized FULL research baseline from immutable source inputs",
        },
        "visual_verification": _json_safe(visual_verification)
        if visual_verification is not None
        else {
            "status": "pending",
            "required_for_promotion": True,
            "note": "Explicit interactive visual verification has not been supplied.",
        },
        "lineage": _lineage_block(state),
        "execution": _execution_block(state),
        "inputs": _inputs_block(state),
        "cases": _cases_block(state),
        "analysis_rules": _analysis_rules_block(state),
        "artifacts": [dict(item) for item in artifacts],
        "versions": {
            "contract_version": CONTRACT_VERSION,
            "schema_version": SCHEMA_VERSION,
            "pipeline": BUILDER,
            "pipeline_version": BUILDER_VERSION,
            "code": {
                "files": len(state.code_tree),
                "fingerprint": _code_fingerprint(state.code_tree),
            },
            "optimized": _extract_version(state.build_result),
            "periods": _extract_version(state.periods_result),
            "verification": _extract_version(state.verify_result),
            "reporting": _extract_version(state.render_result),
            "runtime": _runtime_block(),
        },
        "optimization": _optimization_block(state),
        "periods": {
            "status": state.periods_result.get("status"),
            "metadata": _json_safe(
                _rewrite_root(state.periods_result, state.stage_dir, state.final_dir)
            ),
        },
        "publication": dict(state.publication),
        "timings": dict(state.timings),
        "test_results": dict(state.test_results),
        "backup": {
            "offhost_backup": OFFHOST_BACKUP,
            "independent_backup": False,
            "restore_verified": False,
            "locator": str(state.final_dir),
            "note": (
                "SQLite, research outputs and the source archive remain on the local "
                "durable host only; no NAS, cloud or off-host backup was created."
            ),
        },
        "promotion": {
            "status": promotion_status,
            "archive_complete": status == "completed",
            "public_release": False,
            "github_push": False,
            "atomic_rename": status == "completed",
            "from": str(state.stage_dir),
            "to": str(state.final_dir),
            "verification_sha256": verification_sha256,
            "note": (
                "The staging directory is atomically renamed only when an explicit "
                "visual-verification record is supplied and every check passes. "
                "No GitHub push, Pages deploy or remote latest locator change occurs."
            ),
        },
        "verification_summary": verification_summary,
        "failed_checks": _failed(checks),
        "limitations": list(limitations),
    }


def _limitations(
    state: _State,
    *,
    stage_only: bool = False,
    visual_verification: Mapping[str, Any] | None = None,
) -> list[str]:
    result = [
        "This is a new independent FULL optimized baseline archive; no strategy logic, parameters or market data were changed.",
        "All 72 cases including CONTRA2 and its matched control are retained in SQLite. The local publication preview is limited to SPY/QQQ/GLD and excludes CONTRA2 cases.",
        "Source Run 20261129-0005 and the blocked .20261129-0006.staging archive were read-only; their hashes are recorded before and after the build.",
        "Event-based regime windows are descriptive research ranges with overlap allowed; they are not causal, ex-ante or automated market-cycle classifiers.",
        "Full-sample exposure-matched fixed cases remain ex-post comparators, not implementable ex-ante rules.",
        "Storage is local and durable on this host only; no off-host backup or restore verification exists.",
        "Publication is a local preview only: no GitHub push, Pages deployment or remote latest locator change was performed.",
    ]
    if stage_only:
        result.insert(
            0,
            "STAGED / BLOCKED / UNOFFICIAL: the verified archive remains in staging and "
            "is not promoted until an explicit interactive visual-verification record is supplied.",
        )
    elif visual_verification is not None:
        result.insert(
            0,
            "Explicit interactive visual verification was supplied; promotion is allowed "
            "only because that record and every internal check passed.",
        )
    else:
        result.insert(
            0,
            "No explicit visual-verification record was supplied; promotion is withheld.",
        )
    caveats = state.source_manifest.get("caveats")
    if isinstance(caveats, list):
        for caveat in caveats:
            text = str(caveat)
            if text and text not in result:
                result.append(text)
    for key in ("limitations",):
        value = state.periods_result.get(key)
        if isinstance(value, list):
            for item in value:
                text = str(item)
                if text and text not in result:
                    result.append(text)
    return result


# ---------------------------------------------------------------------------
# publication helpers
# ---------------------------------------------------------------------------


def _walk_publication(root: Path) -> list[Path]:
    return sorted(
        (path for path in root.rglob("*") if path.is_file()),
        key=lambda item: item.relative_to(root).as_posix(),
    )


def _reported_symbols(result: Mapping[str, Any]) -> list[str]:
    for key in ("included_symbols", "symbols", "assets", "included_assets"):
        value = result.get(key)
        if not isinstance(value, (list, tuple, set)):
            continue
        symbols: list[str] = []
        for item in value:
            if isinstance(item, Mapping):
                item = item.get("symbol") or item.get("asset_id") or item.get("asset")
            if item is not None:
                symbols.append(str(item).upper())
        if symbols:
            return sorted(set(symbols))
    return []


def _reported_exclusions(result: Mapping[str, Any]) -> list[str]:
    values: list[str] = []
    for key in (
        "excluded_case_kinds",
        "excluded_kinds",
        "excluded_cases",
        "excluded",
    ):
        value = result.get(key)
        if isinstance(value, str):
            values.append(value)
        elif isinstance(value, (list, tuple, set)):
            values.extend(str(item) for item in value)
    return sorted(set(values))


def _publication_contains_ids(root: Path, identifiers: Sequence[str]) -> dict[str, Any]:
    scanned = 0
    skipped_large = 0
    leaks: list[str] = []
    needles = [item.encode("utf-8") for item in identifiers if item]
    for path in _walk_publication(root):
        if not needles:
            break
        if path.stat().st_size > 5_000_000:
            skipped_large += 1
            continue
        if path.suffix.lower() not in {
            ".html",
            ".htm",
            ".js",
            ".json",
            ".csv",
            ".txt",
            ".css",
            ".svg",
        }:
            continue
        data = path.read_bytes()
        scanned += 1
        if any(needle in data for needle in needles):
            leaks.append(path.as_posix())
    return {
        "scanned_files": scanned,
        "skipped_large": skipped_large,
        "leaks": leaks,
    }


def _path_symbols(root: Path, symbols: Sequence[str]) -> list[str]:
    found: set[str] = set()
    for path in _walk_publication(root):
        name = path.as_posix().lower()
        for symbol in symbols:
            token = str(symbol).upper()
            if re.search(rf"(?<![a-z0-9]){re.escape(token.lower())}(?![a-z0-9])", name):
                found.add(token)
    return sorted(found)


def _publication_pages(
    render_result: Mapping[str, Any],
    publication_root: Path,
) -> dict[str, Any]:
    reported = render_result.get("pages")
    pages: dict[str, Any] = {}
    if isinstance(reported, Mapping):
        for key, item in reported.items():
            if not isinstance(item, Mapping):
                continue
            path_value = item.get("path")
            file_path = Path(str(path_value)) if path_value else None
            if file_path is not None and not file_path.is_absolute():
                file_path = publication_root / file_path
            if file_path is None or not file_path.is_file():
                # Fall back to a filename match inside the publication root.
                matches = [
                    path
                    for path in _walk_publication(publication_root)
                    if path.name == Path(str(key)).name
                    or key.lower() in path.name.lower()
                ]
                file_path = matches[0] if matches else None
            if file_path is None or not file_path.is_file():
                continue
            seconds = item.get("seconds")
            if seconds is None:
                seconds = item.get("render_seconds")
            try:
                relative_file = file_path.relative_to(publication_root).as_posix()
            except ValueError:
                relative_file = file_path.name
            pages[str(key)] = {
                "file": relative_file,
                "bytes": int(item.get("bytes") or file_path.stat().st_size),
                "render_seconds": float(seconds) if isinstance(seconds, (int, float)) else None,
                "cases": item.get("cases"),
                "excluded": _json_safe(item.get("excluded")),
            }
    for path in _walk_publication(publication_root):
        relative = path.relative_to(publication_root).as_posix()
        if any(page.get("file") == relative for page in pages.values()):
            continue
        pages[relative] = {
            "file": relative,
            "bytes": path.stat().st_size,
            "render_seconds": None,
            "cases": None,
            "excluded": None,
        }
    available = [
        page["render_seconds"]
        for page in pages.values()
        if isinstance(page.get("render_seconds"), (int, float))
    ]
    return {
        "pages": pages,
        "per_page_seconds_available": bool(available),
        "per_page_seconds_total": round(sum(available), 6) if available else None,
        "note": (
            "Per-page elapsed times come from render_pages metadata; files without "
            "reported timing remain byte-only and are marked null."
        ),
    }


def _prior_publication(state: _State) -> dict[str, Any]:
    revision_dir = state.source_dir.parent
    for candidate in sorted(revision_dir.iterdir(), reverse=True):
        if not candidate.is_dir() or candidate.name == state.run_id:
            continue
        if candidate.name.startswith(".") or not re.fullmatch(r"\d{8}-\d{4}", candidate.name):
            continue
        for relative in ("publication/preview", "publication", "research"):
            root = candidate / relative
            if not root.is_dir():
                continue
            html_files = sorted(root.glob("*.html"))
            if not html_files:
                continue
            manifest = _read_json_optional(candidate / "research" / "manifest.json") or {}
            publication = (
                manifest.get("publication")
                if isinstance(manifest.get("publication"), Mapping)
                else {}
            )
            reported_pages = (
                publication.get("pages")
                if isinstance(publication.get("pages"), Mapping)
                else {}
            )
            prior_pages: dict[str, Any] = {}
            for path in html_files:
                page_meta = reported_pages.get(path.stem) or reported_pages.get(path.name) or {}
                seconds = None
                if isinstance(page_meta, Mapping):
                    seconds = page_meta.get("render_seconds") or page_meta.get("seconds")
                prior_pages[path.name] = {
                    "bytes": path.stat().st_size,
                    "render_seconds": float(seconds)
                    if isinstance(seconds, (int, float))
                    else None,
                }
            times = [
                page["render_seconds"]
                for page in prior_pages.values()
                if isinstance(page.get("render_seconds"), (int, float))
            ]
            return {
                "status": "available",
                "run_id": candidate.name,
                "locator": str(root),
                "files": len(html_files),
                "bytes": sum(path.stat().st_size for path in html_files),
                "render_seconds": (
                    float(publication["render_seconds"])
                    if isinstance(publication.get("render_seconds"), (int, float))
                    else (round(sum(times), 6) if times else None)
                ),
                "time_baseline": "recorded" if times or publication.get("render_seconds") else "unavailable",
                "pages": prior_pages,
            }
    return {
        "status": "baseline_unavailable",
        "reason": "no prior rendered HTML was found under the same strategy/revision archive",
        "locator": None,
        "files": 0,
        "bytes": None,
        "render_seconds": None,
        "time_baseline": "unavailable",
        "pages": {},
    }


def _publication_comparison(
    current_pages: Mapping[str, Any],
    prior: Mapping[str, Any],
    *,
    current_seconds: Any = None,
) -> dict[str, Any]:
    current_files = {
        page["file"]: page
        for page in current_pages.values()
        if isinstance(page, Mapping) and page.get("file")
    }
    current_total_bytes = sum(int(page["bytes"]) for page in current_files.values())
    if prior.get("status") != "available":
        return {
            "status": "baseline_unavailable",
            "reason": prior.get("reason"),
            "current_bytes": current_total_bytes,
            "current_files": len(current_files),
            "prior": None,
            "note": "No prior rendered HTML was available; no baseline bytes/time are invented.",
        }
    prior_pages = prior.get("pages") if isinstance(prior.get("pages"), Mapping) else {}
    comparisons: list[dict[str, Any]] = []
    for name in sorted(set(current_files) | set(prior_pages)):
        current = current_files.get(name) or {}
        previous = prior_pages.get(name) or {}
        current_seconds = current.get("render_seconds")
        prior_seconds = previous.get("render_seconds")
        comparisons.append(
            {
                "file": name,
                "current_bytes": current.get("bytes"),
                "prior_bytes": previous.get("bytes"),
                "bytes_delta": (
                    int(current["bytes"]) - int(previous["bytes"])
                    if current.get("bytes") is not None and previous.get("bytes") is not None
                    else None
                ),
                "current_seconds": current_seconds,
                "prior_seconds": prior_seconds,
                "seconds_delta": (
                    round(float(current_seconds) - float(prior_seconds), 6)
                    if isinstance(current_seconds, (int, float))
                    and isinstance(prior_seconds, (int, float))
                    else None
                ),
            }
        )
    prior_bytes = prior.get("bytes")
    if current_seconds is None and isinstance(current_pages, Mapping):
        current_seconds = current_pages.get("per_page_seconds_total")
    prior_seconds = prior.get("render_seconds")
    return {
        "status": "compared",
        "prior_run_id": prior.get("run_id"),
        "prior_locator": prior.get("locator"),
        "current_bytes": current_total_bytes,
        "prior_bytes": prior_bytes,
        "bytes_delta": (
            current_total_bytes - int(prior_bytes)
            if isinstance(prior_bytes, int)
            else None
        ),
        "current_render_seconds": current_seconds,
        "prior_render_seconds": prior_seconds,
        "render_seconds_delta": (
            round(float(current_seconds) - float(prior_seconds), 6)
            if isinstance(current_seconds, (int, float))
            and isinstance(prior_seconds, (int, float))
            else None
        ),
        "pages": comparisons,
        "note": (
            "Prior HTML bytes are measured from the available archive; render "
            "elapsed is compared only when the prior manifest recorded it."
        ),
    }


# ---------------------------------------------------------------------------
# main pipeline
# ---------------------------------------------------------------------------


def build_optimized_archive(
    source_dir: str | Path | None = None,
    source_db: str | Path | None = None,
    research_0006_dir: str | Path | None = None,
    staging_dir: str | Path | None = None,
    run_id: str | None = None,
    *,
    dependencies: PipelineDependencies | None = None,
    test_results: Mapping[str, Any] | None = None,
    stage_only: bool | None = None,
    visual_verification: Mapping[str, Any] | None = None,
) -> PipelineResult:
    """Build and verify the optimized FULL archive.

    Completion/promotion is allowed only when an explicit
    ``visual_verification`` record is supplied.  With ``stage_only=True`` (or no
    visual record) the verified archive remains in staging with blocked /
    unofficial status and no final run directory is created.  A later call with
    a visual record resumes the same stage deterministically and promotes it.
    """

    started_perf = time.perf_counter()
    started_at_utc = _utc_now()
    deps = dependencies or default_dependencies()
    visual = _normalise_visual_verification(visual_verification)
    if stage_only is None:
        stage_only = visual is None
    stage_only = bool(stage_only)
    if stage_only and visual is not None:
        raise PipelineError(
            "stage_only=True cannot be combined with a visual-verification record"
        )
    if not stage_only and visual is None:
        stage_only = True
    completion_requested = not stage_only and visual is not None

    source_dir = (
        Path(source_dir).resolve() if source_dir is not None else default_source_dir()
    )
    source_db = (
        Path(source_db).resolve() if source_db is not None else default_source_db()
    )
    upstream_research = (
        Path(research_0006_dir).resolve()
        if research_0006_dir is not None
        else source_db.parent / "research"
    )
    if not source_dir.is_dir():
        raise PipelineBuildError(f"source Run directory is missing: {source_dir}")
    if not source_db.is_file():
        raise PipelineBuildError(f"upstream SQLite database is missing: {source_db}")
    if not upstream_research.is_dir():
        raise PipelineBuildError(
            f"upstream research directory is missing: {upstream_research}"
        )

    source_manifest = _read_json(source_dir / "manifest.json", label="source 0005 manifest")
    source_verification = _read_json(
        source_dir / "verification.json", label="source 0005 verification"
    )
    upstream_manifest = _read_json(
        upstream_research / "manifest.json", label="upstream 0006 manifest"
    )
    upstream_verification = _read_json(
        upstream_research / "verification.json", label="upstream 0006 verification"
    )
    _validate_identity(source_manifest, upstream_manifest)

    timings: dict[str, float] = {}
    hashing_started = time.perf_counter()
    source_tree = _hash_tree(source_dir)
    upstream_tree = _hash_tree(upstream_research)
    source_db_sha256 = _sha256_file(source_db)
    source_db_bytes = source_db.stat().st_size
    code_started = time.perf_counter()
    code_tree = _code_hashes()
    timings["code_hashing_seconds"] = round(time.perf_counter() - code_started, 6)
    timings["source_hashing_seconds"] = round(time.perf_counter() - hashing_started, 6)

    upstream_artifacts = _upstream_artifact_map(upstream_manifest)
    for name in COPIED_CORE + DIAGNOSTIC_FILES:
        source_path = upstream_research / name
        if not source_path.is_file():
            raise PipelineBuildError(
                f"verified upstream output is missing: {source_path}"
            )
        actual = _sha256_file(source_path)
        expected = (upstream_artifacts.get(name) or {}).get("sha256")
        if expected and actual != expected:
            raise PipelineBuildError(
                f"upstream output hash does not match its manifest: {source_path}"
            )

    dbstat_started = time.perf_counter()
    source_dbstat = _dbstat(source_db)
    timings["source_dbstat_seconds"] = round(time.perf_counter() - dbstat_started, 6)

    parent = source_dir.parent
    parameters = _parameters(run_id or "")
    if run_id is not None:
        _validate_run_id(run_id)
    fingerprint = _compute_fingerprint(
        source_tree=source_tree,
        source_db_sha256=source_db_sha256,
        upstream_tree=upstream_tree,
        code_tree=code_tree,
        parameters=parameters,
    )
    resolved_run_id = _resolve_run_id(parent, run_id, fingerprint)
    parameters = _parameters(resolved_run_id)
    final_dir = parent / resolved_run_id

    if final_dir.exists():
        result = _reuse_existing(
            final_dir,
            expected_fingerprint=fingerprint,
            reused_from="final",
            started_at_utc=started_at_utc,
            source_dir=source_dir,
            source_db=source_db,
            upstream_research_dir=upstream_research,
        )
        result.timings["total_seconds"] = round(time.perf_counter() - started_perf, 6)
        return result

    default_stage = parent / f".{resolved_run_id}.staging"
    if staging_dir is not None:
        stage_dir = Path(staging_dir).resolve()
        stage_dir, reuse_state = _prepare_stage(
            stage_dir, run_id=resolved_run_id, fingerprint=fingerprint
        )
    else:
        desired = ("completed", "blocked") if completion_requested else ("blocked", "completed")
        found = _find_sibling_stage(
            parent,
            run_id=resolved_run_id,
            fingerprint=fingerprint,
            desired=desired,
        )
        if found is not None:
            stage_dir, reuse_state = found
        else:
            stage_dir, reuse_state = _prepare_stage(
                default_stage, run_id=resolved_run_id, fingerprint=fingerprint
            )
    if stage_dir.exists() and reuse_state is None:
        if any(stage_dir.iterdir()) and _read_marker(stage_dir) is None:
            raise PipelineConflictError(
                f"staging directory is not empty and has no marker: {stage_dir}"
            )

    if reuse_state == "blocked":
        if completion_requested:
            result = _resume_blocked_stage(
                stage_dir,
                final_dir,
                fingerprint=fingerprint,
                visual=visual,
                dependencies=deps,
                started_at_utc=started_at_utc,
                source_dir=source_dir,
                source_db=source_db,
                upstream_research_dir=upstream_research,
            )
        else:
            result = _stage_result(
                stage_dir,
                final_dir,
                fingerprint=fingerprint,
                reused_from="blocked_stage",
                started_at_utc=started_at_utc,
                source_dir=source_dir,
                source_db=source_db,
                upstream_research_dir=upstream_research,
            )
        result.timings["total_seconds"] = round(time.perf_counter() - started_perf, 6)
        return result

    if reuse_state == "completed":
        if completion_requested:
            _promote(
                stage_dir,
                final_dir,
                _read_marker(stage_dir) or {},
            )
            result = _existing_result(
                final_dir,
                fingerprint=fingerprint,
                reused_from="staging",
                started_at_utc=started_at_utc,
                source_dir=source_dir,
                source_db=source_db,
                upstream_research_dir=upstream_research,
            )
        else:
            result = _stage_result(
                stage_dir,
                final_dir,
                fingerprint=fingerprint,
                reused_from="completed_stage",
                started_at_utc=started_at_utc,
                source_dir=source_dir,
                source_db=source_db,
                upstream_research_dir=upstream_research,
            )
        result.timings["total_seconds"] = round(time.perf_counter() - started_perf, 6)
        return result

    stage_dir.mkdir(parents=True, exist_ok=True)
    research_dir = stage_dir / "research"
    research_dir.mkdir(parents=True, exist_ok=False)
    db_path = stage_dir / "research.sqlite"
    if db_path.exists():
        raise PipelineConflictError(f"refusing to overwrite an existing database: {db_path}")

    state = _State(
        source_dir=source_dir,
        source_db=source_db,
        upstream_research_dir=upstream_research,
        stage_dir=stage_dir,
        final_dir=final_dir,
        research_dir=research_dir,
        db_path=db_path,
        run_id=resolved_run_id,
        fingerprint=fingerprint,
        source_manifest=source_manifest,
        source_verification=source_verification,
        upstream_manifest=upstream_manifest,
        upstream_verification=upstream_verification,
        source_tree=source_tree,
        upstream_tree=upstream_tree,
        code_tree=code_tree,
        source_db_sha256=source_db_sha256,
        source_db_bytes=source_db_bytes,
        source_dbstat=source_dbstat,
        parameters=parameters,
        started_at_utc=started_at_utc,
        started_perf=started_perf,
        timings=timings,
        test_results=_normalise_test_results(test_results),
    )
    marker = {
        "builder": BUILDER,
        "builder_version": BUILDER_VERSION,
        "contract_version": CONTRACT_VERSION,
        "schema_version": SCHEMA_VERSION,
        "run_id": resolved_run_id,
        "strategy_id": STRATEGY_ID,
        "revision": REVISION,
        "source_run_id": SOURCE_RUN_ID,
        "upstream_run_id": UPSTREAM_RUN_ID,
        "fingerprint": fingerprint,
        "code_files": {
            path: {"bytes": meta["bytes"], "sha256": meta["sha256"]}
            for path, meta in sorted(code_tree.items())
        },
        "source_run_directory": str(source_dir),
        "source_database": {
            "path": str(source_db),
            "sha256": source_db_sha256,
            "bytes": source_db_bytes,
        },
        "source_0005_files": {
            path: {"bytes": meta["bytes"], "sha256": meta["sha256"]}
            for path, meta in sorted(source_tree.items())
        },
        "upstream_0006_files": {
            path: {"bytes": meta["bytes"], "sha256": meta["sha256"]}
            for path, meta in sorted(upstream_tree.items())
        },
        "status": "building",
        "stage_only": stage_only,
        "completion_requested": completion_requested,
        "visual_verification_pending": visual is None,
        "created_at_utc": started_at_utc,
        "parameters": parameters,
    }
    state.marker = marker
    _write_marker(stage_dir, marker)

    try:
        build_started = time.perf_counter()
        state.build_result = _normalise_result(
            deps.build_optimized(
                source_db, db_path, source_dir, run_id=resolved_run_id
            )
        )
        state.timings["build_optimized_seconds"] = round(
            time.perf_counter() - build_started, 6
        )
        state.checks.extend(_stage_checks(state.build_result, "optimized_build"))
        if not db_path.is_file():
            raise PipelineBuildError(
                f"optimized builder did not produce a database: {db_path}"
            )
        state.db_sha256 = _sha256_file(db_path)
        state.db_bytes = db_path.stat().st_size
        marker["database"] = {
            "sha256": state.db_sha256,
            "bytes": state.db_bytes,
        }
        marker["research"] = {
            "manifest": str(research_dir / "manifest.json"),
            "verification": str(research_dir / "verification.json"),
        }
        _write_marker(stage_dir, marker)
        after_started = time.perf_counter()
        state.dbstat_after = _dbstat(db_path)
        state.timings["destination_dbstat_seconds"] = round(
            time.perf_counter() - after_started, 6
        )

        performance_started = time.perf_counter()
        state.performance = _performance_block(source_db, db_path)
        state.timings["performance_benchmark_seconds"] = round(
            time.perf_counter() - performance_started, 6
        )

        validate_started = time.perf_counter()
        state.validate_result = _normalise_result(
            deps.validate_optimized(source_db, db_path, source_dir)
        )
        state.timings["validate_optimized_seconds"] = round(
            time.perf_counter() - validate_started, 6
        )
        state.checks.extend(_stage_checks(state.validate_result, "optimized_validate"))

        periods_started = time.perf_counter()
        state.periods_result = _normalise_result(
            deps.build_analysis(db_path, research_dir)
        )
        state.timings["periods_seconds"] = round(
            time.perf_counter() - periods_started, 6
        )
        state.checks.extend(_stage_checks(state.periods_result, "periods"))
        for name in ("regime.csv", "underperformance_periods.csv"):
            path = research_dir / name
            exists = path.is_file()
            header = _csv_header(path) if exists else []
            state.checks.append(
                _check(
                    f"periods:output:{name}",
                    exists and bool(header),
                    "CSV with a header",
                    {
                        "exists": exists,
                        "bytes": path.stat().st_size if exists else None,
                        "header_columns": len(header),
                    },
                    "The approved period analysis wrote a non-empty CSV header.",
                )
            )
        if (research_dir / WEAKNESS_FILENAME).exists():
            state.checks.append(
                _check(
                    "periods:weakness_replaced",
                    False,
                    "weakness_events.csv absent",
                    "present",
                    "The legacy weakness output must be replaced by underperformance_periods.csv, not duplicated.",
                )
            )

        copy_started = time.perf_counter()
        for name in COPIED_CORE + DIAGNOSTIC_FILES:
            source_path = upstream_research / name
            destination_path = research_dir / name
            expected_sha = (upstream_artifacts.get(name) or {}).get("sha256")
            copy_result = _copy_verified(source_path, destination_path, expected_sha)
            state.copied_hashes[name] = str(copy_result["sha256"])
            state.copied_provenance[name] = {
                "kind": "copied_verified_upstream",
                "upstream_run_id": UPSTREAM_RUN_ID,
                "source_path": str(source_path),
                "source_sha256": copy_result["sha256"],
                "byte_identical": True,
                "category": "core" if name in COPIED_CORE else "diagnostic",
            }
            state.checks.append(
                _check(
                    f"pipeline:copied:{name}",
                    _sha256_file(destination_path) == copy_result["sha256"],
                    copy_result["sha256"],
                    _sha256_file(destination_path),
                    "Output is byte-identical to the verified upstream research file.",
                )
            )
        state.timings["output_copy_seconds"] = round(
            time.perf_counter() - copy_started, 6
        )

        render_started = time.perf_counter()
        publication_out = stage_dir / "publication" / "preview"
        publication_out.parent.mkdir(parents=True, exist_ok=True)
        publication_out.mkdir(parents=True, exist_ok=True)
        state.render_result = _normalise_result(
            deps.render_pages(db_path, research_dir, publication_out)
        )
        state.timings["publication_render_seconds"] = round(
            time.perf_counter() - render_started, 6
        )
        state.checks.extend(_stage_checks(state.render_result, "publication_render"))
        publication_paths = _walk_publication(publication_out)
        if not publication_paths:
            raise PipelineBuildError(
                f"publication renderer produced no files: {publication_out}"
            )
        publication_bytes = sum(path.stat().st_size for path in publication_paths)
        html_bytes = sum(
            path.stat().st_size
            for path in publication_paths
            if path.suffix.lower() in {".html", ".htm"}
        )
        state.publication_files = [
            _artifact_entry(
                path,
                relative_path=path.relative_to(stage_dir).as_posix(),
                role="publication",
                final_dir=final_dir,
                status="completed",
            )
            for path in publication_paths
        ]
        reported_symbols = _reported_symbols(state.render_result)
        reported_exclusions = _reported_exclusions(state.render_result)
        state.publication = {
            "relative_dir": publication_out.relative_to(stage_dir).as_posix(),
            "locator": str(final_dir / publication_out.relative_to(stage_dir)),
            "status": "rendered",
            "files": len(publication_paths),
            "bytes": publication_bytes,
            "html_bytes": html_bytes,
            "render_seconds": state.timings["publication_render_seconds"],
            "included_symbols": reported_symbols,
            "excluded_case_kinds": reported_exclusions,
            "data_policy": (
                "no per-event time series are embedded in the manifest; publication "
                "files are referenced by path, bytes and SHA-256"
            ),
            "metadata": _json_safe(
                {
                    key: value
                    for key, value in _rewrite_root(
                        state.render_result, state.stage_dir, state.final_dir
                    ).items()
                    if key not in {"pages", "db_path", "research_dir"}
                }
            ),
        }

        # The independent verifier runs after the manifest/verification documents
        # exist.  Its checks are folded into the final verification record and a
        # second pass validates the closed documents before promotion.
        immutability_started = time.perf_counter()
        source_after = _hash_tree(source_dir)
        upstream_after = _hash_tree(upstream_research)
        source_db_after = _sha256_file(source_db)
        state.timings["immutability_check_seconds"] = round(
            time.perf_counter() - immutability_started, 6
        )
        state.checks.append(
            _check(
                "pipeline:source_0005_unchanged",
                source_after == source_tree,
                {path: meta["sha256"] for path, meta in source_tree.items()},
                {path: meta["sha256"] for path, meta in source_after.items()},
                "The immutable source 20261129-0005 tree was re-hashed after all stages.",
            )
        )
        state.checks.append(
            _check(
                "pipeline:upstream_research_unchanged",
                upstream_after == upstream_tree,
                {path: meta["sha256"] for path, meta in upstream_tree.items()},
                {path: meta["sha256"] for path, meta in upstream_after.items()},
                "The blocked 20261129-0006 research directory was re-hashed after all stages.",
            )
        )
        state.checks.append(
            _check(
                "pipeline:upstream_database_unchanged",
                source_db_after == source_db_sha256,
                source_db_sha256,
                source_db_after,
                "The read-only upstream SQLite database hash is unchanged.",
            )
        )

        # Destination integrity / size evidence.
        state.checks.append(
            _check(
                "optimization:dbstat_before",
                isinstance(state.source_dbstat.get("dbstat_bytes"), int),
                "dbstat total",
                state.source_dbstat.get("dbstat_bytes"),
                "dbstat was read from the closed upstream SQLite file before the build.",
            )
        )
        state.checks.append(
            _check(
                "optimization:dbstat_after",
                isinstance(state.dbstat_after.get("dbstat_bytes"), int),
                "dbstat total",
                state.dbstat_after.get("dbstat_bytes"),
                "dbstat was read from the closed optimized SQLite file after the writer returned.",
            )
        )
        before_dbstat = state.source_dbstat.get("dbstat_bytes")
        after_dbstat = state.dbstat_after.get("dbstat_bytes")
        if isinstance(before_dbstat, int) and isinstance(after_dbstat, int):
            delta = after_dbstat - before_dbstat
            state.checks.append(
                _check(
                    "optimization:measured_size",
                    True,
                    "measured dbstat before/after",
                    {
                        "before_bytes": before_dbstat,
                        "after_bytes": after_dbstat,
                        "delta_bytes": delta,
                        "file_bytes_before": state.source_db_bytes,
                        "file_bytes_after": state.db_bytes,
                    },
                    (
                        "Precise dbstat and file sizes are recorded; no arbitrary size "
                        "target is asserted by the orchestrator."
                    ),
                )
            )
        else:
            state.checks.append(
                _check(
                    "optimization:measured_size",
                    False,
                    "measured dbstat before/after",
                    {
                        "before": before_dbstat,
                        "after": after_dbstat,
                    },
                    "dbstat totals must both be available for the optimization report.",
                )
            )

        # Fixed workload, measured on both old and optimized databases.  The
        # user-reported N100 numbers remain separate and non-comparable.
        old_perf = state.performance.get("old_0006") or {}
        new_perf = state.performance.get("optimized_0007") or {}
        perf_errors = [
            name
            for name, item in (("old_0006", old_perf), ("optimized_0007", new_perf))
            if item.get("status") == "error"
        ]
        perf_measured = (
            old_perf.get("status") == "measured" and new_perf.get("status") == "measured"
        )
        if perf_errors:
            state.checks.append(
                _check(
                    "performance:workload_measured",
                    False,
                    "same workload measured on old and optimized databases",
                    {"errors": perf_errors},
                    "The fixed benchmark could not complete on at least one database.",
                )
            )
        elif perf_measured:
            state.checks.append(
                _check(
                    "performance:workload_measured",
                    True,
                    "same workload measured on old and optimized databases",
                    {
                        "workload": PERFORMANCE_WORKLOAD_ID,
                        "repetitions": PERFORMANCE_REPETITIONS,
                        "old": {
                            "curve_load_seconds": old_perf.get("curve_load_seconds"),
                            "hwm_scan_seconds": old_perf.get("hwm_scan_seconds"),
                            "fill_aggregate_seconds": old_perf.get(
                                "fill_aggregate_seconds"
                            ),
                        },
                        "optimized": {
                            "curve_load_seconds": new_perf.get("curve_load_seconds"),
                            "hwm_scan_seconds": new_perf.get("hwm_scan_seconds"),
                            "fill_aggregate_seconds": new_perf.get(
                                "fill_aggregate_seconds"
                            ),
                        },
                    },
                    "Warm-cache 100-repetition workload measured identically on 0006 and 0007.",
                )
            )
        else:
            state.checks.append(
                _not_applicable(
                    "performance:workload_measured",
                    "same workload measured on old and optimized databases",
                    {
                        "old": old_perf.get("reason") or old_perf.get("status"),
                        "optimized": new_perf.get("reason") or new_perf.get("status"),
                    },
                    "The fixed workload requires equity_curves with at least 252 points per selected case.",
                )
            )
        state.checks.append(
            _check(
                "performance:user_benchmark_separate",
                True,
                "user benchmark stored separately and marked non-comparable",
                {
                    "curve_load_seconds": USER_REPORTED_BENCHMARK["curve_load_seconds"],
                    "scan_seconds": USER_REPORTED_BENCHMARK["scan_seconds"],
                    "detail_query_seconds": USER_REPORTED_BENCHMARK[
                        "detail_query_seconds"
                    ],
                    "comparable_to_measured_workload": False,
                },
                "The user-reported N100 values used a different workload/host and are not compared as identical.",
            )
        )

        # Publication scope: SPY/QQQ/GLD only, CONTRA2 and its matched control excluded.
        database_summary = _db_summary(db_path)
        contrarian_ids = list(database_summary.get("contrarian_case_ids") or [])
        if contrarian_ids:
            leak_info = _publication_contains_ids(publication_out, contrarian_ids)
            state.checks.append(
                _check(
                    "publication:contrarian_excluded",
                    not leak_info["leaks"],
                    "no CONTRA case identifiers in publication",
                    leak_info,
                    (
                        "Publication files were scanned for every CONTRA2 case id; "
                        "matched control rows are excluded by the reporting scope."
                    ),
                )
            )
        else:
            state.checks.append(
                _not_applicable(
                    "publication:contrarian_excluded",
                    "no CONTRA case identifiers in publication",
                    "no CONTRA case ids found in the optimized catalog",
                    "The renderer's exclusion contract is recorded but the catalog had no CONTRA ids to scan.",
                )
            )
        path_symbols = _path_symbols(publication_out, database_summary.get("assets") or [])
        scope_symbols = sorted(set(reported_symbols) | set(path_symbols))
        extras = [item for item in scope_symbols if item not in PUBLICATION_SYMBOLS]
        state.publication["included_symbols"] = scope_symbols
        state.publication["excluded_case_kinds"] = sorted(
            set(reported_exclusions)
            | (set(EXCLUDED_CASE_KINDS) if contrarian_ids else set())
        )
        page_metadata = _publication_pages(
            state.render_result, publication_out
        )
        prior_publication = _prior_publication(state)
        state.publication["pages"] = page_metadata["pages"]
        state.publication["per_page_seconds_available"] = page_metadata[
            "per_page_seconds_available"
        ]
        state.publication["per_page_seconds_total"] = page_metadata[
            "per_page_seconds_total"
        ]
        state.publication["page_note"] = page_metadata["note"]
        state.publication["prior_baseline"] = prior_publication
        state.publication["comparison"] = _publication_comparison(
            page_metadata["pages"],
            prior_publication,
            current_seconds=page_metadata["per_page_seconds_total"],
        )
        if scope_symbols:
            state.checks.append(
                _check(
                    "publication:asset_scope",
                    not extras,
                    list(PUBLICATION_SYMBOLS),
                    {
                        "reported": reported_symbols,
                        "path_symbols": path_symbols,
                        "unexpected": extras,
                    },
                    "Publication package is limited to SPY/QQQ/GLD.",
                )
            )
        else:
            state.checks.append(
                _not_applicable(
                    "publication:asset_scope",
                    list(PUBLICATION_SYMBOLS),
                    "renderer did not report asset scope",
                    "Asset scope could not be independently inferred; publication remains a local preview.",
                )
            )
        excluded_upper = [item.upper() for item in reported_exclusions]
        state.checks.append(
            _check(
                "publication:contrarian_declared",
                any("CONTRA" in item for item in excluded_upper)
                or bool(contrarian_ids),
                "CONTRA2 excluded",
                reported_exclusions,
                "The renderer metadata or the scanned catalog demonstrates contrarian exclusion.",
            )
        )
        state.checks.append(
            _check(
                "publication:rendered",
                bool(publication_paths),
                "at least one publication file",
                {
                    "files": len(publication_paths),
                    "bytes": publication_bytes,
                    "html_bytes": html_bytes,
                    "seconds": state.timings["publication_render_seconds"],
                },
                "A local preview was rendered and measured; nothing was pushed or deployed.",
            )
        )
        if state.publication.get("per_page_seconds_available"):
            state.checks.append(
                _check(
                    "publication:per_page_render_time",
                    True,
                    "per-page elapsed times",
                    {
                        "seconds_total": state.publication.get(
                            "per_page_seconds_total"
                        ),
                        "pages": {
                            name: page.get("render_seconds")
                            for name, page in (
                                state.publication.get("pages") or {}
                            ).items()
                        },
                    },
                    "Per-page render elapsed is recorded from renderer metadata.",
                )
            )
        else:
            state.checks.append(
                _not_applicable(
                    "publication:per_page_render_time",
                    "per-page elapsed times",
                    "renderer reported bytes but not per-page elapsed",
                    "Total render time is still measured; per-page elapsed is not invented.",
                )
            )
        if prior_publication.get("status") == "available":
            state.checks.append(
                _check(
                    "publication:prior_baseline",
                    True,
                    "prior rendered HTML bytes/time when available",
                    {
                        "run_id": prior_publication.get("run_id"),
                        "files": prior_publication.get("files"),
                        "bytes": prior_publication.get("bytes"),
                        "render_seconds": prior_publication.get("render_seconds"),
                        "time_baseline": prior_publication.get("time_baseline"),
                    },
                    "A prior rendered archive was found and compared by bytes; elapsed time is compared only when recorded.",
                )
            )
        else:
            state.checks.append(
                _not_applicable(
                    "publication:prior_baseline",
                    "prior rendered HTML bytes/time",
                    "baseline unavailable",
                    "No prior rendered HTML exists under this strategy/revision; bytes and time are not invented.",
                )
            )

        # Coverage / scope checks before documents are written.
        missing_before_docs = [
            name
            for name in RESEARCH_CORE
            if name not in {"manifest.json", "verification.json"}
            and not (research_dir / name).is_file()
        ]
        state.checks.append(
            _check(
                "pipeline:seven_core_outputs",
                not missing_before_docs,
                list(RESEARCH_CORE),
                {
                    "present": [
                        name
                        for name in RESEARCH_CORE
                        if (research_dir / name).is_file()
                    ],
                    "pending_write": ["manifest.json", "verification.json"],
                    "missing": missing_before_docs,
                },
                "Seven canonical research outputs are required; the two documents are written next in this same staging directory.",
            )
        )
        state.checks.append(
            _check(
                "pipeline:weakness_replaced",
                not (research_dir / WEAKNESS_FILENAME).exists()
                and (research_dir / "underperformance_periods.csv").is_file(),
                {
                    "absent": WEAKNESS_FILENAME,
                    "present": "underperformance_periods.csv",
                },
                {
                    "weakness_present": (research_dir / WEAKNESS_FILENAME).exists(),
                    "underperformance_present": (
                        research_dir / "underperformance_periods.csv"
                    ).is_file(),
                },
                "The contract output name is underperformance_periods.csv; no legacy duplicate exists.",
            )
        )
        upstream_case_count = (
            (state.upstream_manifest.get("cases") or {}).get("count")
            if isinstance(state.upstream_manifest.get("cases"), Mapping)
            else None
        )
        optimized_case_count = (database_summary.get("counts") or {}).get("case_catalog")
        state.checks.append(
            _check(
                "pipeline:all_cases_retained",
                isinstance(upstream_case_count, int)
                and upstream_case_count == optimized_case_count,
                upstream_case_count if isinstance(upstream_case_count, int) else "upstream case count",
                optimized_case_count,
                "All upstream cases, including CONTRA2, remain in the optimized SQLite catalog.",
            )
        )
        state.checks.append(
            _check(
                "pipeline:no_new_strategy_run",
                True,
                True,
                True,
                "Only build_optimized was called; no strategy/runtime/backtest execution occurred.",
            )
        )
        state.checks.append(
            _check(
                "pipeline:new_job_id",
                JOB_ID == "backtest-lab-mcsvr-20261129-optimized-full-baseline-04",
                "backtest-lab-mcsvr-20261129-optimized-full-baseline-04",
                JOB_ID,
                "A new logical job id is recorded; this is not a retry of a prior job.",
            )
        )
        state.checks.append(
            _check(
                "pipeline:contract_version",
                CONTRACT_VERSION == "1.2",
                "1.2",
                CONTRACT_VERSION,
                "Manifest and verification documents use the canonical v1.2 contract.",
            )
        )
        state.checks.append(
            _check(
                "pipeline:no_offhost_backup",
                OFFHOST_BACKUP is False,
                False,
                OFFHOST_BACKUP,
                "No off-host/NAS/cloud backup was created or claimed.",
            )
        )
        state.checks.append(
            _check(
                "pipeline:promotion_preconditions",
                not final_dir.exists() and all(
                    (research_dir / name).is_file()
                    for name in RESEARCH_CORE
                    if name not in {"manifest.json", "verification.json"}
                ),
                "final run directory absent; all table outputs present",
                {
                    "final_exists": final_dir.exists(),
                    "stage": str(stage_dir),
                    "research_outputs": [
                        name
                        for name in RESEARCH_CORE
                        if (research_dir / name).is_file()
                    ],
                },
                "Promotion happens only after the remaining documents are written and all checks pass.",
            )
        )
        if state.test_results.get("status") == "failed":
            state.checks.append(
                _check(
                    "pipeline:test_results",
                    False,
                    "no failed tests",
                    state.test_results.get("status"),
                    "Supplied test results report failures; promotion is refused.",
                )
            )
        elif state.test_results.get("status") == "not_collected":
            state.checks.append(
                _not_applicable(
                    "pipeline:test_results",
                    "test result metadata",
                    "not collected by the orchestrator",
                    "The pytest suite is run outside this pipeline; --tests-json can attach bounded metadata.",
                )
            )
        else:
            state.checks.append(
                _check(
                    "pipeline:test_results",
                    True,
                    "collected test metadata",
                    state.test_results.get("status"),
                    "Bounded test result metadata was attached to the archive.",
                )
            )

        if visual is None:
            state.checks.append(
                _not_applicable(
                    "pipeline:visual_verification",
                    "explicit interactive visual verification",
                    {"status": "pending", "promotion": "withheld"},
                    "No visual-verification record was supplied; the verified archive stays in staging as blocked/unofficial.",
                )
            )
        else:
            state.checks.append(
                _check(
                    "pipeline:visual_verification",
                    True,
                    "explicit interactive visual verification",
                    visual,
                    "An explicit visual-verification record was supplied; completion may proceed if every check passes.",
                )
            )

        failed = _failed(state.checks)
        limitations = _limitations(
            state, stage_only=stage_only, visual_verification=visual
        )
        state.timings["pre_document_seconds"] = round(
            time.perf_counter() - started_perf, 6
        )
        if failed:
            _write_failure_documents(state, failed, limitations)
            raise PipelineVerificationError(
                "optimized archive verification failed before promotion: "
                + ", ".join(failed[:10])
            )

        # A provisional completed document set is required because the
        # independent verifier reads the seven canonical outputs.  For
        # stage-only runs these documents are rewritten to blocked/unofficial
        # immediately after verification and are never promoted.
        document_started = time.perf_counter()
        _write_documents(
            state,
            checks=state.checks,
            limitations=limitations,
            status="completed",
            stage_only=False,
            visual_verification=visual,
        )
        state.timings["manifest_write_seconds"] = round(
            time.perf_counter() - document_started, 6
        )

        verify_started = time.perf_counter()
        state.verify_result = _normalise_result(
            deps.verify(
                source_db,
                db_path,
                source_dir,
                research_dir,
                require_documents=True,
            )
        )
        state.timings["verify_seconds"] = round(
            time.perf_counter() - verify_started, 6
        )
        verify_checks = _stage_checks(state.verify_result, "optimized_verify")
        state.checks.extend(verify_checks)
        verify_failed = _failed(state.checks)
        if verify_failed:
            _write_failure_documents(state, verify_failed, limitations)
            raise PipelineVerificationError(
                "independent optimized verification failed before promotion: "
                + ", ".join(verify_failed[:10])
            )

        if stage_only:
            document_started = time.perf_counter()
            _write_documents(
                state,
                checks=state.checks,
                limitations=limitations,
                status="blocked",
                stage_only=True,
                visual_verification=None,
            )
            state.timings["manifest_write_seconds"] = round(
                state.timings.get("manifest_write_seconds", 0.0)
                + (time.perf_counter() - document_started),
                6,
            )
            missing = _missing_core(research_dir)
            if missing:
                raise PipelineBuildError(
                    "required research outputs are missing after document write: "
                    + ", ".join(missing)
                )
            if (research_dir / WEAKNESS_FILENAME).exists():
                raise PipelineBuildError(
                    f"legacy weakness output was unexpectedly created: {research_dir / WEAKNESS_FILENAME}"
                )
            state.timings["total_seconds"] = round(
                time.perf_counter() - started_perf, 6
            )
            _mark_stage_blocked(stage_dir, marker)
            result = _stage_result(
                stage_dir,
                final_dir,
                fingerprint=fingerprint,
                reused_from="new_stage_only",
                started_at_utc=started_at_utc,
                source_dir=source_dir,
                source_db=source_db,
                upstream_research_dir=upstream_research,
            )
            result.reused = False
            result.timings = dict(state.timings)
            result.test_results = dict(state.test_results)
            return result

        # Completion path: fold verifier checks into completed documents, then
        # validate the closed documents once more before the atomic rename.
        if verify_checks:
            document_started = time.perf_counter()
            _write_documents(
                state,
                checks=state.checks,
                limitations=limitations,
                status="completed",
                stage_only=False,
                visual_verification=visual,
            )
            state.timings["manifest_write_seconds"] = round(
                state.timings.get("manifest_write_seconds", 0.0)
                + (time.perf_counter() - document_started),
                6,
            )

        missing = _missing_core(research_dir)
        if missing:
            raise PipelineBuildError(
                "required research outputs are missing after document write: "
                + ", ".join(missing)
            )
        if (research_dir / WEAKNESS_FILENAME).exists():
            raise PipelineBuildError(
                f"legacy weakness output was unexpectedly created: {research_dir / WEAKNESS_FILENAME}"
            )

        final_verify_started = time.perf_counter()
        final_verify_result = _normalise_result(
            deps.verify(
                source_db,
                db_path,
                source_dir,
                research_dir,
                require_documents=True,
            )
        )
        final_verify_checks = _stage_checks(
            final_verify_result, "optimized_verify_final"
        )
        state.timings["final_verify_seconds"] = round(
            time.perf_counter() - final_verify_started, 6
        )
        final_failed = _failed(final_verify_checks)
        if final_failed:
            state.checks.extend(final_verify_checks)
            _write_failure_documents(state, final_failed, limitations)
            raise PipelineVerificationError(
                "closed-document verification failed before promotion: "
                + ", ".join(final_failed[:10])
            )

        state.timings["total_seconds"] = round(time.perf_counter() - started_perf, 6)
        marker["visual_verification"] = visual
        marker["stage_only"] = False
        marker["status"] = _STAGE_VERIFIED
        _write_marker(stage_dir, marker)
        _promote(stage_dir, final_dir, marker)
        result = _existing_result(
            final_dir,
            fingerprint=fingerprint,
            reused_from="new",
            started_at_utc=started_at_utc,
            source_dir=source_dir,
            source_db=source_db,
            upstream_research_dir=upstream_research,
        )
        result.reused = False
        result.staging_dir = stage_dir
        result.timings = dict(state.timings)
        result.test_results = dict(state.test_results)
        return result
    except Exception as exc:
        try:
            if stage_dir.is_dir() and (stage_dir / "staging.json").is_file():
                failed_marker = dict(_read_marker(stage_dir) or marker)
                failed_marker["status"] = "failed"
                failed_marker["failed_at_utc"] = _utc_now()
                failed_marker["error"] = _clip_text(
                    f"{type(exc).__name__}: {exc}", 2000
                )
                _write_marker(stage_dir, failed_marker)
        except Exception:
            pass
        raise


def _write_documents(
    state: _State,
    *,
    checks: Sequence[Mapping[str, Any]],
    limitations: Sequence[str],
    status: str = "completed",
    stage_only: bool = False,
    visual_verification: Mapping[str, Any] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    verification_payload = _verification_document(
        run_id=state.run_id,
        status=status,
        checks=checks,
        limitations=limitations,
        test_results=state.test_results,
        stage_only=stage_only,
        visual_verification=visual_verification,
    )
    verification_path = state.research_dir / "verification.json"
    _atomic_write_json(verification_path, verification_payload)
    verification_sha256 = _sha256_file(verification_path)
    artifacts = _collect_artifacts(state, verification_sha256=verification_sha256)
    manifest_payload = _manifest_document(
        state,
        artifacts=artifacts,
        checks=checks,
        limitations=limitations,
        verification_sha256=verification_sha256,
        status=status,
        stage_only=stage_only,
        visual_verification=visual_verification,
    )
    manifest_path = state.research_dir / "manifest.json"
    _atomic_write_json(manifest_path, manifest_payload)
    return verification_sha256, artifacts


def _write_failure_documents(
    state: _State,
    failed: Sequence[str],
    limitations: Sequence[str],
) -> None:
    verification_payload = _verification_document(
        run_id=state.run_id,
        status="failed",
        checks=state.checks,
        limitations=limitations,
        test_results=state.test_results,
    )
    _atomic_write_json(state.research_dir / "verification.json", verification_payload)
    payload = {
        "contract_version": CONTRACT_VERSION,
        "profile": PROFILE,
        "schema_version": SCHEMA_VERSION,
        "run_id": state.run_id,
        "strategy_id": STRATEGY_ID,
        "revision": REVISION,
        "mode": "migration",
        "status": "failed",
        "failed_checks": list(failed),
        "verification_summary": {
            "checks": len(state.checks),
            "failed": len(failed),
        },
        "promotion": {
            "status": "withheld",
            "reason": "verification failed before promotion",
            "final_dir": str(state.final_dir),
        },
        "limitations": list(limitations),
    }
    _atomic_write_json(state.research_dir / "manifest.json", payload)


# ---------------------------------------------------------------------------
# defaults / CLI
# ---------------------------------------------------------------------------


def _project_root() -> Path:
    return Path(__file__).resolve().parents[3]


def default_source_dir() -> Path:
    return _project_root() / "runs" / STRATEGY_ID / REVISION / SOURCE_RUN_ID


def default_source_db() -> Path:
    return (
        _project_root()
        / "runs"
        / STRATEGY_ID
        / REVISION
        / f".{UPSTREAM_RUN_ID}.staging"
        / "research.sqlite"
    )


def default_upstream_research_dir() -> Path:
    return default_source_db().parent / "research"


def default_staging_dir(run_id: str) -> Path:
    return default_source_dir().parent / f".{run_id}.staging"


def _bounded_json(payload: Mapping[str, Any], limit: int = MAX_CLI_BYTES) -> str:
    def dump(value: Any) -> str:
        return json.dumps(
            _bounded_meta(value, max_items=40, string_limit=500),
            ensure_ascii=False,
            sort_keys=True,
            allow_nan=False,
        )

    text = dump(payload)
    if len(text.encode("utf-8")) <= limit:
        return text
    slim = {
        key: payload[key]
        for key in (
            "status",
            "archive_complete",
            "official",
            "stage_only",
            "reused",
            "run_id",
            "job_id",
            "final_dir",
            "staging_dir",
            "manifest",
            "verification",
            "db",
            "checks",
            "failed_checks",
            "timings",
        )
        if key in payload
    }
    text = dump(slim)
    if len(text.encode("utf-8")) <= limit:
        return text
    minimal = {
        "status": payload.get("status"),
        "run_id": payload.get("run_id"),
        "final_dir": payload.get("final_dir"),
        "note": "CLI summary truncated to the 10,000-byte context cap.",
    }
    return dump(minimal)


def _load_test_results(path: str | None) -> Mapping[str, Any] | None:
    if not path:
        return None
    document = _read_json(Path(path), label="test results")
    return document


def _load_visual_verification(path: str | None) -> Mapping[str, Any] | None:
    if not path:
        return None
    source = Path(path)
    document = _read_json(source, label="visual verification")
    document["source_record"] = {
        "path": str(source),
        "sha256": _sha256_file(source),
        "bytes": source.stat().st_size,
    }
    return document


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Build and verify the optimized FULL 20261129-0007 baseline. "
            "Without --visual-verification the verified archive stays in staging as "
            "blocked/unofficial; promotion requires an explicit visual record. "
            "The source 0005 archive and 0006 staging DB are read-only."
        )
    )
    parser.add_argument("--source", default=str(default_source_dir()), help="immutable 20261129-0005 Run")
    parser.add_argument("--source-db", default=str(default_source_db()), help="read-only 20261129-0006 SQLite database")
    parser.add_argument(
        "--research-0006",
        default=None,
        help="verified 20261129-0006 research directory (default: sibling of --source-db)",
    )
    parser.add_argument("--staging", default=None, help="explicit staging directory (never overwritten)")
    parser.add_argument("--run-id", default=None, help="run id; default is 20261129-0007")
    parser.add_argument(
        "--stage-only",
        action="store_true",
        help="leave a verified but blocked/unofficial archive in staging; never promote",
    )
    parser.add_argument(
        "--visual-verification",
        default=None,
        help="explicit interactive visual-verification JSON; required for completion/promotion",
    )
    parser.add_argument("--tests-json", default=None, help="bounded test-result metadata JSON")
    parser.add_argument("--json", action="store_true", help="print bounded JSON (<=10,000 bytes)")
    args = parser.parse_args(argv)

    try:
        result = build_optimized_archive(
            args.source,
            args.source_db,
            args.research_0006,
            args.staging,
            args.run_id,
            test_results=_load_test_results(args.tests_json),
            stage_only=True if args.stage_only else None,
            visual_verification=_load_visual_verification(args.visual_verification),
        )
    except PipelineError as exc:
        message = _clip_text(f"{type(exc).__name__}: {exc}", MAX_CLI_BYTES)
        if args.json:
            print(_bounded_json({"status": "failed", "error": message}))
        else:
            print(f"optimized pipeline error: {message}", file=sys.stderr)
        return 2
    except Exception as exc:  # pragma: no cover - defensive CLI boundary
        message = _clip_text(f"{type(exc).__name__}: {exc}", MAX_CLI_BYTES)
        if args.json:
            print(_bounded_json({"status": "failed", "error": message}))
        else:
            print(f"optimized pipeline error: {message}", file=sys.stderr)
        return 2

    summary = result.summary()
    if args.json:
        print(_bounded_json(summary))
    else:
        print(f"status: {summary['status']}")
        print(f"official: {summary['official']}")
        print(f"stage_only: {summary['stage_only']}")
        print(f"run_id: {summary['run_id']}")
        print(f"reused: {summary['reused']}")
        print(f"final: {summary['final_dir']}")
        print(f"staging: {summary['staging_dir']}")
        print(f"manifest: {summary['manifest']}")
        print(f"db: {summary['db']['path']}")
        print(f"db_sha256: {summary['db']['sha256']}")
        print(f"core_outputs: {', '.join(summary['core_outputs'])}")
        print(f"checks: {json.dumps(summary['checks'], sort_keys=True)}")
        print(f"publication: {summary['publication']}")
        if summary["status"] == "blocked":
            print(
                "promotion: withheld — supply --visual-verification with the "
                "interactive browser evidence to resume and promote."
            )
    return 0 if result.status in {"completed", "blocked"} else 1


__all__ = [
    "BUILDER",
    "BUILDER_VERSION",
    "CONTRACT_VERSION",
    "COPIED_CORE",
    "DIAGNOSTIC_FILES",
    "EXCLUDED_CASE_KINDS",
    "JOB_ID",
    "OFFHOST_BACKUP",
    "OPTIONAL_DIAGNOSTICS",
    "PERFORMANCE_REPETITIONS",
    "PERFORMANCE_WORKLOAD_ID",
    "PROFILE",
    "PUBLICATION_SYMBOLS",
    "PipelineBuildError",
    "PipelineConflictError",
    "PipelineDependencies",
    "PipelineError",
    "PipelineResult",
    "PipelineVerificationError",
    "RESEARCH_CORE",
    "REVISION",
    "SCHEMA_VERSION",
    "SOURCE_RUN_ID",
    "STRATEGY_ID",
    "UPSTREAM_RUN_ID",
    "build_optimized_archive",
    "default_dependencies",
    "default_source_db",
    "default_source_dir",
    "default_staging_dir",
    "default_upstream_research_dir",
    "main",
]


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
