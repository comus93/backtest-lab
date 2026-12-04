"""Approved r02 FULL publication adapter, using the shared report renderer."""
from __future__ import annotations

import html
import json
import math
from pathlib import Path
from types import SimpleNamespace

from backtest_lab.analysis.carryover_reporting import (
    FfnSummary, _decode_metrics, _stored_value, monthly_portfolio_pnl,
)

from backtest_lab.full_archive.direct_read import ArchiveReader
from backtest_lab.full_archive.native import read_indicator_series
from .carryover_prepare import _default_replayer, _prepare_page
from .optimized_full_report import _connect, render_pages

ASSETS = ("SPY", "GLD", "MCHI", "INDA", "EWJ")
CASES = ("BH", "TREND25", "PYRAMID", "SMA50")
RUN_KEY = "gold_trend_research/r02/20261204-0001"

def _stored_analysis(case_id: str, row: dict) -> SimpleNamespace:
    """Expose stored summary values only; unavailable analysis stays absent."""
    metrics = _decode_metrics(row)
    fields = {
        "total_return": ("total_return",),
        "cagr": ("cagr",),
        "max_drawdown": ("max_drawdown",),
        "volatility": ("volatility", "daily_vol"),
        "daily_sharpe": ("daily_sharpe", "sharpe"),
        "daily_sortino": ("daily_sortino", "sortino"),
        "calmar": ("calmar",),
        "best_month": ("best_month",),
        "worst_month": ("worst_month",),
        "best_year": ("best_year",),
        "worst_year": ("worst_year",),
        "avg_drawdown": ("avg_drawdown",),
        "avg_drawdown_days": ("avg_drawdown_days",),
        "winning_year_fraction": ("winning_year_fraction", "win_year_perc"),
    }
    summary = FfnSummary(
        case_id=case_id, start_date=row.get("start_date"), end_date=row.get("end_date"),
        metric_basis=row.get("metric_basis"),
        **{name: _stored_value(row, metrics, *keys) for name, keys in fields.items()},
    )
    return SimpleNamespace(ffn=summary)


def _monthly_verified(reader: ArchiveReader, case_id: str):
    """Use the canonical analysis and fail closed unless its totals reconcile."""
    equity = reader.equity(case_id)
    anchor = reader.prestart(case_id)
    if (len(equity) < 2 or anchor is None or equity[0].timestamp != anchor.timestamp
            or any(row.external_flow is None for row in equity)):
        raise ValueError(f"Incomplete monthly P&L inputs for {case_id}")
    monthly = monthly_portfolio_pnl(equity, prestart_timestamp=anchor.timestamp)
    if monthly.empty:
        raise ValueError(f"Missing monthly P&L for {case_id}")
    expected_pnl = equity[-1].nav - equity[0].nav - sum(row.external_flow for row in equity[1:])
    expected_return = equity[-1].performance_index / equity[0].performance_index
    compounded = math.prod(1.0 + float(value) for value in monthly["return_fraction"])
    if (not math.isclose(float(monthly["net_pnl"].sum()), expected_pnl, rel_tol=1e-9, abs_tol=1e-6)
            or not math.isclose(compounded, expected_return, rel_tol=1e-9, abs_tol=1e-12)):
        raise ValueError(f"Monthly P&L does not reconcile for {case_id}")
    return monthly


def publish(db: str | Path, research: str | Path, destination: str | Path) -> dict:
    research, destination = Path(research), Path(destination)
    manifest = json.loads((research / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("run_key") != RUN_KEY:
        raise ValueError("Unexpected run identity")
    connection = _connect(db)
    try:
        reader = ArchiveReader(connection)
        rows = read_indicator_series(connection)
        cache = {}
        prepared = {asset: _prepare_page(reader, asset, {}, rows, _default_replayer, cache, CASES) for asset in ASSETS}
        analyses = {}
        for asset in ASSETS:
            for case in CASES:
                case_id = f"{asset}__{case}"
                row = reader.case(case_id)
                if row is None:
                    raise ValueError(f"Missing case {case_id}")
                analyses[case_id] = _stored_analysis(case_id, row)
                analyses[case_id].monthly = _monthly_verified(reader, case_id)
    finally:
        connection.close()
    for asset, page in prepared.items():
        linked = [row for row in rows if row.get("indicator_name") == "line_break_3"
                  and f"{asset}__PYRAMID" in row.get("case_ids", ())]
        if len(linked) != 1:
            raise ValueError(f"Expected one line-break series linked to {asset} pyramiding")
        expected = {f"{asset}__{case}" for case in CASES}
        if set(page.case_metadata["case_ids"]) != expected:
            raise ValueError(f"Unexpected case coverage for {asset}")
        pyramid = page.case_metadata["cases"][f"{asset}__PYRAMID"]
        sma50 = page.case_metadata["cases"][f"{asset}__SMA50"]
        alternatives = [key for key in page.alternatives if key.startswith("LINEBREAK_3")]
        deviation_keys = [key for key in page.alternatives if key.startswith("SMA50_DEVIATION")]
        if len(alternatives) != 1 or len(deviation_keys) != 1:
            raise ValueError(f"Expected one recorded line-break and SMA50 deviation series for {asset}")
        pyramid["alternative"] = alternatives[0]
        pyramid["description"] = "3LB pyramiding with fixed order units and next eligible close execution."
        sma50["alternative"] = deviation_keys[0]
        sma50["description"] = (
            "B-plan SMA50 deviation pyramiding using fixed order units and "
            "next eligible close execution."
        )
    result = render_pages(db, research, destination, assets=ASSETS, analysis=analyses,
        case_metadata={asset: page.case_metadata for asset, page in prepared.items()},
        indicators={asset: page.indicators for asset, page in prepared.items()},
        alternatives={asset: page.alternatives for asset, page in prepared.items()})
    pages = [{"path": f"{asset.lower()}_research_report.html", "case_ids": [f"{asset}__{case}" for case in CASES]} for asset in ASSETS]
    for page in pages:
        content = (destination / page["path"]).read_text(encoding="utf-8")
        if not all(case in content for case in page["case_ids"]):
            raise ValueError(f"Missing declared case in {page['path']}")
    (destination / "report_manifest.json").write_text(json.dumps({"version": 1, "run_key": RUN_KEY, "pages": pages}, indent=2) + "\n", encoding="utf-8")
    links = "\n".join(f'<li><a href="{page["path"]}">{html.escape(asset)}</a></li>' for asset, page in zip(ASSETS, pages))
    (destination / "index.html").write_text(f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Gold Trend Research r02 · 20261204-0001</title></head>
<body><main><a href="../../../../../">Research Index</a><h1>Gold Trend Research r02 · 20261204-0001</h1><p>FULL · Buy &amp; Hold, Trend 2.5, 3LB Pyramiding and SMA50 Deviation Pyramiding</p><nav aria-label="Asset reports"><ul>{links}</ul></nav></main></body></html>\n''', encoding="utf-8")
    return result


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("db")
    parser.add_argument("research")
    parser.add_argument("destination")
    args = parser.parse_args()
    result = publish(args.db, args.research, args.destination)
    print(json.dumps({"seconds": result["seconds"], "pages": result["pages"]}))
