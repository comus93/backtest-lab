"""Contract checks for the approved r02 static publication."""
import json
from pathlib import Path
import re

from backtest_lab.reporting.r02_publication import ASSETS, CASES, RUN_KEY
from backtest_lab.reporting.r02_publication import _stored_analysis


def test_stored_analysis_does_not_derive_missing_fields(monkeypatch):
    from backtest_lab.analysis import carryover_reporting

    def forbidden(*args, **kwargs):
        raise AssertionError("FFN recomputation is forbidden")

    monkeypatch.setattr(carryover_reporting, "_derived_ffn", forbidden)
    result = _stored_analysis("SPY__BH", {
        "total_return": 0.5,
        "metrics_json": '{"daily_sharpe": 1.25}',
    })
    assert result.ffn.total_return == 0.5
    assert result.ffn.daily_sharpe == 1.25
    assert result.ffn.best_month is None
    assert result.ffn.avg_drawdown is None
    assert result.ffn.derived_fields == ()
    assert not hasattr(result, "monthly")


def test_monthly_analysis_reconciles_and_rejects_missing_inputs():
    from types import SimpleNamespace
    import pytest
    from backtest_lab.full_archive.direct_read import EquityRow, PrestartRow
    from backtest_lab.reporting.r02_publication import _monthly_verified

    rows = [
        EquityRow("2024-01-31", 100.0, 100.0, 0.0),
        EquityRow("2024-02-29", 110.0, 110.0, 0.0),
        EquityRow("2024-03-28", 121.0, 121.0, 0.0),
    ]
    reader = SimpleNamespace(
        equity=lambda _: rows,
        prestart=lambda _: PrestartRow(*rows[0]),
    )
    monthly = _monthly_verified(reader, "SPY__BH")
    assert len(monthly) == 2
    assert monthly["net_pnl"].sum() == pytest.approx(21.0)
    assert list(monthly["return_fraction"]) == pytest.approx([0.1, 0.1])
    rows[1] = rows[1]._replace(external_flow=None)
    with pytest.raises(ValueError, match="Incomplete monthly P&L"):
        _monthly_verified(reader, "SPY__BH")


PACKAGE = Path("publication/archive/gold_trend_research/r02/20261203-0001")


def test_approved_package_coverage_and_no_local_secrets():
    manifest = json.loads((PACKAGE / "report_manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == 1
    assert manifest["run_key"] == RUN_KEY
    index = (PACKAGE / "index.html").read_text(encoding="utf-8")
    found = set()
    for page, asset in zip(manifest["pages"], ASSETS, strict=True):
        assert page["path"] == f"{asset.lower()}_research_report.html"
        assert f'href="{page["path"]}"' in index
        ids = {f"{asset}__{case}" for case in CASES}
        assert set(page["case_ids"]) == ids
        text = (PACKAGE / page["path"]).read_text(encoding="utf-8")
        assert all(re.search(rf"(?<![A-Za-z0-9_]){case}(?![A-Za-z0-9_])", text) for case in ids)
        assert not re.search(r"(?i)(?:[a-z]:\\\\(?:users|workspace)|stock\.db|research\.sqlite)", text)
        found.update(ids)
    assert len(found) == 15
