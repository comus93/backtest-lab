"""Legacy LITE-oriented concept CSV filenames.

This module is imported only by the legacy ``concept_run.run_study`` CSV
writer, never by the native Baseline v2.1 pipeline path.  Keeping these
strings out of ``concept_run`` prevents the native import closure from
exposing obsolete dense-result output names.
"""

from __future__ import annotations

SUMMARY_FILENAME = "performance_summary.csv"
POSITIONS_FILENAME = "position_weights.csv"
TARGETS_FILENAME = "rebalance_targets.csv"
FILLS_FILENAME = "fills.csv"
YEARLY_FILENAME = "yearly_performance.csv"
EQUITY_FILENAME = "equity_curves.csv"
CATALOG_FILENAME = "case_catalog.csv"

__all__ = [
    "SUMMARY_FILENAME",
    "POSITIONS_FILENAME",
    "TARGETS_FILENAME",
    "FILLS_FILENAME",
    "YEARLY_FILENAME",
    "EQUITY_FILENAME",
    "CATALOG_FILENAME",
]
