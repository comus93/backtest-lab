"""FULL profile archive tooling.

The legacy v1 migration entrypoint is re-exported lazily so importing the
native Baseline v2.1 pipeline (or any other native module) never imports the
obsolete migration path.  Explicit ``from backtest_lab.full_archive import
migrate`` and ``from backtest_lab.full_archive import build_archive`` remain
compatible for historical read-only callers.
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "ArchiveBuildError",
    "ArchiveConflictError",
    "ArchiveError",
    "ArchiveResult",
    "CONTRACT_VERSION",
    "MIGRATED_RUN_ID",
    "PROFILE",
    "SCHEMA_VERSION",
    "build_archive",
    "default_source_dir",
    "default_staging_dir",
    "main",
]

_LEGACY_MIGRATE_EXPORTS = frozenset(__all__)


def __getattr__(name: str) -> Any:
    if name in _LEGACY_MIGRATE_EXPORTS:
        from importlib import import_module

        module = import_module(".migrate", __name__)
        value = getattr(module, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | _LEGACY_MIGRATE_EXPORTS)
