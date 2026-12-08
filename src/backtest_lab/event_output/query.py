"""Bounded, read-only SQLite access for EVENT research artifacts.

The FULL query engine supplies SQL parsing, authorizer, timeout and byte/row
rendering.  This adapter restricts its use to the generated ``research.sqlite``
inside a manifest-verified EVENT directory.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from backtest_lab.full_archive.manifest import collect_artifacts
from backtest_lab.full_archive.query import HARD_MAX_BYTES, HARD_MAX_ROWS, QueryEngine, QueryResult

from .contracts import ContractError
from .verify import verify_output

DB_NAME = "research.sqlite"
QUERY_TABLES = ("events", "event_returns", "horizon_summary", "coverage", "summary")


def _read_manifest(root: Path) -> dict[str, Any]:
    path = root / "manifest.json"
    if not path.is_file() or path.parent.resolve() != root.resolve():
        raise ContractError("EVENT manifest is unavailable")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if manifest.get("contract") != "EVENT":
        raise ContractError("not an EVENT manifest")
    entries = {item["path"]: item for item in collect_artifacts(root)}
    if DB_NAME not in entries or root.joinpath(DB_NAME).resolve().parent != root.resolve():
        raise ContractError("EVENT query database is unavailable")
    return manifest


def query_events(
    output_dir: str | Path, sql: str, *, params: Mapping[str, Any] | Sequence[Any] | None = None,
    max_rows: int = HARD_MAX_ROWS, max_bytes: int = HARD_MAX_BYTES,
    timeout_seconds: float = 30.0,
) -> QueryResult:
    """Execute one SELECT/WITH against EVENT's derived read-only SQLite view.

    Limits are hard-capped at 100 rows, 10,000 UTF-8 bytes and 30 seconds.
    Query output contains rows only; callers must treat them as untrusted data.
    """
    root = Path(output_dir).resolve(strict=True)
    _read_manifest(root)
    verify_output(root)
    engine = QueryEngine([root], max_rows=max_rows, max_bytes=max_bytes,
                         timeout_seconds=timeout_seconds)
    return engine.run(root / DB_NAME, sql, params=params)
