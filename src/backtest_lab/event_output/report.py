"""Locally rendered, read-only EVENT report from persisted verified values."""
from __future__ import annotations

import json
from html import escape
from pathlib import Path
from typing import Any

import pandas as pd

from backtest_lab.reporting.tables import tabular_html

from .contracts import ContractError


def _scalar(value: Any) -> str:
    if pd.isna(value):
        return "—"
    return str(value)


def render_html(
    *, summary: pd.DataFrame, horizon_summary: pd.DataFrame,
    coverage: pd.DataFrame, verification: dict[str, Any], assumptions: dict[str, Any],
) -> str:
    """Render stored aggregates only; never calculate returns or statistics."""
    if verification.get("status") != "pass":
        raise ContractError("only passing EVENT outputs can be rendered")
    summary_columns = [column for column in (
        "n_events", "n_input_events", "n_analysis_eligible", "n_duplicate", "n_overlap", "note"
    ) if column in summary.columns]
    summary_view = summary.loc[:, summary_columns]
    summary_table = tabular_html(summary_view.astype(object).where(summary_view.notna(), "—"))
    horizons = tabular_html(horizon_summary.astype(object).where(horizon_summary.notna(), "—"))
    coverage_view = coverage.loc[coverage["horizon"] != -1] if "horizon" in coverage.columns else coverage
    coverage_table = tabular_html(coverage_view.astype(object).where(coverage_view.notna(), "—"))
    assumptions_table = tabular_html(pd.DataFrame(
        [{"assumption": key, "value": _scalar(value)} for key, value in assumptions.items()]
    ))
    title = escape("EVENT research report")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{title}</title>
<style>body{{font:14px system-ui;max-width:1200px;margin:28px auto;padding:0 18px;color:#172033}}td:first-child,th:first-child{{text-align:left}}h1{{margin-bottom:4px}}.note{{color:#475569}}.warning{{color:#9a3412}}section{{margin:24px 0}}</style></head>
<body><h1>{title}</h1>
<p class="note">Read-only event-study aggregates. No portfolio metrics, positions, or executable instructions.</p>
<p class="warning">Historical research only; returns are not fabricated fills. Invalid and censored observations remain excluded and visible.</p>
<section><h2>Summary</h2>{summary_table}</section>
<section><h2>Horizon summary</h2>{horizons}</section>
<section><h2>Coverage reconciliation</h2>{coverage_table}</section>
<section><h2>Assumptions</h2>{assumptions_table}</section>
</body></html>
"""


def render_verified_report(output_dir: str | Path, destination: str | Path | None = None) -> Path:
    """Render from persisted verified values without modifying archived artifacts."""
    from .verify import verify_output

    root = Path(output_dir)
    verify_output(root)
    verification = json.loads((root / "verification.json").read_text(encoding="utf-8"))
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    if verification.get("status") != "pass":
        raise ContractError("only passing EVENT outputs can be rendered")
    html = render_html(summary=pd.read_csv(root / "summary.csv"),
                       horizon_summary=pd.read_csv(root / "horizon_summary.csv"),
                       coverage=pd.read_csv(root / "coverage.csv"),
                       verification=verification, assumptions=manifest["assumptions"])
    target = Path(destination) if destination is not None else root / "report.html"
    if target.exists():
        return target
    with target.open("x", encoding="utf-8", newline="\n") as handle:
        handle.write(html)
    return target
