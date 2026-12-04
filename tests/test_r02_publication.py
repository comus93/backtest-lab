"""Contract checks for the approved r02 static publication."""
import json
from pathlib import Path
import re
import sqlite3
from types import SimpleNamespace

import pandas as pd
import pytest

from backtest_lab.full_archive.direct_read import ArchiveReader
from backtest_lab.reporting import r02_publication
from backtest_lab.reporting.carryover_prepare import _prepare_page
from backtest_lab.reporting.r02_publication import ASSETS, CASES, RUN_KEY, _stored_analysis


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


def _make_synthetic_publication_db(path: Path) -> None:
    dates = pd.bdate_range("2024-01-02", periods=70).normalize()
    connection = sqlite3.connect(path)
    try:
        connection.executescript("""
        PRAGMA foreign_keys=ON;
        PRAGMA user_version=3;
        CREATE TABLE run_metadata(key TEXT PRIMARY KEY, value_json TEXT NOT NULL) WITHOUT ROWID;
        CREATE TABLE assets(
         asset_pk INTEGER PRIMARY KEY, asset_id TEXT NOT NULL UNIQUE, asset_key TEXT NOT NULL,
         symbol TEXT NOT NULL, market TEXT NOT NULL, currency TEXT NOT NULL, source TEXT NOT NULL,
         source_symbol TEXT NOT NULL, price_basis TEXT NOT NULL, calendar TEXT,
         UNIQUE(asset_key,source,source_symbol,price_basis));
        CREATE TABLE cases(
         case_pk INTEGER PRIMARY KEY, case_id TEXT NOT NULL UNIQUE, label TEXT NOT NULL,
         kind TEXT NOT NULL, strategy_id TEXT NOT NULL, revision TEXT NOT NULL,
         parameters_json TEXT NOT NULL, start_date TEXT NOT NULL, end_date TEXT NOT NULL,
         currency TEXT NOT NULL, initial_cash REAL NOT NULL, initial_performance REAL NOT NULL,
         metric_basis TEXT NOT NULL, total_return REAL, cagr REAL, max_drawdown REAL,
         sharpe REAL, volatility REAL, calmar REAL, avg_exposure REAL, turnover REAL,
         cost_total REAL, metrics_json TEXT NOT NULL DEFAULT '{}');
        CREATE TABLE case_assets(
         case_pk INTEGER NOT NULL, asset_pk INTEGER NOT NULL, role TEXT NOT NULL,
         PRIMARY KEY(case_pk,asset_pk,role),
         FOREIGN KEY(case_pk) REFERENCES cases(case_pk), FOREIGN KEY(asset_pk) REFERENCES assets(asset_pk)) WITHOUT ROWID;
        CREATE TABLE input_prices(
         asset_pk INTEGER NOT NULL, timestamp TEXT NOT NULL, close REAL NOT NULL,
         PRIMARY KEY(asset_pk,timestamp), FOREIGN KEY(asset_pk) REFERENCES assets(asset_pk)) WITHOUT ROWID;
        CREATE TABLE case_state(
         case_pk INTEGER NOT NULL, timestamp TEXT NOT NULL, is_prestart INTEGER NOT NULL,
         nav REAL NOT NULL, cash REAL NOT NULL, performance_index REAL NOT NULL,
         external_flow REAL NOT NULL DEFAULT 0, actual_exposure REAL NOT NULL, target_exposure REAL,
         PRIMARY KEY(case_pk,timestamp), FOREIGN KEY(case_pk) REFERENCES cases(case_pk)) WITHOUT ROWID;
        CREATE UNIQUE INDEX case_state_prestart ON case_state(case_pk) WHERE is_prestart=1;
        CREATE TABLE asset_holdings(
         case_pk INTEGER NOT NULL, timestamp TEXT NOT NULL, asset_pk INTEGER NOT NULL,
         quantity REAL NOT NULL, market_value REAL NOT NULL, actual_weight REAL NOT NULL,
         valuation_price_override REAL,
         PRIMARY KEY(case_pk,timestamp,asset_pk),
         FOREIGN KEY(asset_pk) REFERENCES assets(asset_pk)) WITHOUT ROWID;
        CREATE TABLE decisions(
         case_pk INTEGER NOT NULL, decision_id INTEGER NOT NULL, timestamp TEXT NOT NULL,
         decision_type TEXT NOT NULL, reason TEXT, target_exposure REAL,
         details_json TEXT NOT NULL DEFAULT '{}', PRIMARY KEY(case_pk,decision_id),
         FOREIGN KEY(case_pk) REFERENCES cases(case_pk)) WITHOUT ROWID;
        CREATE TABLE fills(
         case_pk INTEGER NOT NULL, fill_id INTEGER NOT NULL, decision_id INTEGER,
         timestamp TEXT NOT NULL, asset_pk INTEGER NOT NULL, side TEXT NOT NULL,
         quantity REAL NOT NULL, reference_price REAL NOT NULL, fill_price REAL NOT NULL,
         notional REAL NOT NULL, fee REAL NOT NULL, slippage REAL NOT NULL, cost REAL NOT NULL,
         PRIMARY KEY(case_pk,fill_id), FOREIGN KEY(case_pk) REFERENCES cases(case_pk),
         FOREIGN KEY(asset_pk) REFERENCES assets(asset_pk)) WITHOUT ROWID;
        CREATE TABLE case_benchmarks(
         case_pk INTEGER NOT NULL, benchmark_case_pk INTEGER NOT NULL, benchmark_type TEXT NOT NULL,
         is_ex_post INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(case_pk,benchmark_case_pk,benchmark_type),
         FOREIGN KEY(case_pk) REFERENCES cases(case_pk), FOREIGN KEY(benchmark_case_pk) REFERENCES cases(case_pk)) WITHOUT ROWID;
        CREATE TABLE source_files(
         source_id TEXT PRIMARY KEY, locator TEXT NOT NULL, role TEXT NOT NULL, sha256 TEXT,
         bytes INTEGER, rows INTEGER, details_json TEXT NOT NULL DEFAULT '{}');
        CREATE TABLE verification(
         check_id TEXT PRIMARY KEY, status TEXT NOT NULL, expected_json TEXT, actual_json TEXT, evidence TEXT);
        CREATE TABLE indicator_series(
         series_pk INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL UNIQUE, asset_pk INTEGER NOT NULL,
         indicator_name TEXT NOT NULL, parameters_json TEXT NOT NULL, input_hash TEXT NOT NULL,
         warmup_start TEXT NOT NULL, calculation_start TEXT NOT NULL, calculation_end TEXT NOT NULL,
         algorithm_version TEXT NOT NULL, FOREIGN KEY(asset_pk) REFERENCES assets(asset_pk));
        CREATE TABLE case_indicator_series(
         case_pk INTEGER NOT NULL, series_pk INTEGER NOT NULL, PRIMARY KEY(case_pk,series_pk),
         FOREIGN KEY(case_pk) REFERENCES cases(case_pk), FOREIGN KEY(series_pk) REFERENCES indicator_series(series_pk)) WITHOUT ROWID;
        """)
        connection.execute(
            "INSERT INTO run_metadata VALUES ('run_key', ?)", (json.dumps(RUN_KEY),)
        )
        connection.execute(
            "INSERT INTO assets VALUES (1,'SPY','US:SPY','SPY','US','USD','synthetic','SPY','adjusted_close','XNYS')"
        )
        for index, stamp in enumerate(dates):
            connection.execute(
                "INSERT INTO input_prices VALUES (1,?,?)",
                (stamp.date().isoformat(), 100.0 + index * 0.25),
            )
        case_pks = {}
        for index, case in enumerate(CASES, start=1):
            case_id = f"SPY__{case}"
            case_pks[case] = index
            connection.execute(
                "INSERT INTO cases (case_pk,case_id,label,kind,strategy_id,revision,parameters_json,"
                "start_date,end_date,currency,initial_cash,initial_performance,metric_basis) "
                "VALUES (?,?,?,?,'gold_trend_research','r02','{}',?,?,'USD',1000000,100,'ffn_daily_total_return')",
                (index, case_id, case, case, dates[0].date().isoformat(), dates[-1].date().isoformat()),
            )
            connection.execute("INSERT INTO case_assets VALUES (?,1,'trade')", (index,))
            if case != "BH":
                connection.execute(
                    "INSERT INTO case_benchmarks VALUES (?,1,'buy_and_hold',0)", (index,)
                )
            connection.execute(
                "INSERT INTO case_state VALUES (?,?,1,1000000,1000000,100,0,0,NULL)",
                (index, (dates[0] - pd.offsets.BDay(1)).date().isoformat()),
            )
            for offset, stamp in enumerate(dates):
                nav = 1_000_000.0 + offset * 100.0
                connection.execute(
                    "INSERT INTO case_state VALUES (?,?,0,?,?,?,0,0.5,NULL)",
                    (index, stamp.date().isoformat(), nav, nav * 0.5, 100.0 + offset * 0.01),
                )
        series = (
            ("sma50_deviation", '{"days":50,"input_field":"reference_close","initialization":"first_valid_after_days"}',
             "sma50_deviation.v1|code:" + "e" * 64 + "|deps:" + "f" * 64, "SMA50"),
            ("line_break_3", '{"reversal_lines":3}', "line_break_3.v1|code:" + "c" * 64 + "|deps:" + "d" * 64, "PYRAMID"),
        )
        for pk, (method, parameters, _version, case) in enumerate(series, start=1):
            from backtest_lab.strategies.gold_trend_research.indicator_methods import (
                build_indicator_series, default_dependency_versions,
            )

            closes = pd.Series(
                [100.0 + index * 0.25 for index in range(len(dates))], index=dates
            )
            metadata = build_indicator_series(
                method, closes, asset_id="SPY", price_basis="adjusted_close",
                warmup_start=dates[0].date().isoformat(),
                calculation_start=dates[0].date().isoformat(),
                calculation_end=dates[-1].date().isoformat(),
                parameters=json.loads(parameters),
                code_sha=("e" if method == "sma50_deviation" else "c") * 64,
                dependency_versions=default_dependency_versions(),
            ).metadata
            connection.execute(
                "INSERT INTO indicator_series VALUES (?,?,1,?,?,?,?,?,?,?)",
                (pk, metadata.fingerprint, method, metadata.parameters_json,
                 metadata.input_hash, dates[0].date().isoformat(),
                 dates[0].date().isoformat(), dates[-1].date().isoformat(),
                 metadata.algorithm_version),
            )
            connection.execute(
                "INSERT INTO case_indicator_series VALUES (?,?)", (case_pks[case], pk)
            )
        connection.commit()
    finally:
        connection.close()


def _add_synthetic_assets(db: Path) -> None:
    dates = pd.bdate_range("2024-01-02", periods=70).normalize()
    connection = sqlite3.connect(db)
    try:
        for index, asset in enumerate(ASSETS[1:], start=1):
            asset_pk = index + 2
            connection.execute(
                "INSERT INTO assets VALUES (?,?,?,?,'US','USD','synthetic',?,'adjusted_close','XNYS')",
                (asset_pk, asset, f"US:{asset}:synthetic", asset, asset),
            )
            connection.execute(
                "INSERT INTO input_prices SELECT ?,timestamp,close FROM input_prices WHERE asset_pk=1",
                (asset_pk,),
            )
            for case_index, case in enumerate(CASES, start=1):
                pk = case_index + len(ASSETS) * index
                case_id = f"{asset}__{case}"
                connection.execute(
                    "INSERT INTO cases (case_pk,case_id,label,kind,strategy_id,revision,parameters_json,"
                    "start_date,end_date,currency,initial_cash,initial_performance,metric_basis) "
                    "VALUES (?,?,?,?,?,?,?,?,?,'USD',1000000,100,'ffn_daily_total_return')",
                    (pk, case_id, case, case, "gold_trend_research", "r02", "{}",
                     dates[0].date().isoformat(), dates[-1].date().isoformat()),
                )
                connection.execute("INSERT INTO case_assets VALUES (?,?,'trade')", (pk, asset_pk))
                connection.execute(
                    "INSERT INTO case_benchmarks VALUES (?,?,'buy_and_hold',0)",
                    (pk, 1 + len(ASSETS) * index),
                )
                connection.execute(
                    "INSERT INTO case_state VALUES (?,?,1,1000000,1000000,100,0,0,NULL)",
                    (pk, (dates[0] - pd.offsets.BDay(1)).date().isoformat()),
                )
                for offset, stamp in enumerate(dates):
                    nav = 1_000_000.0 + offset * 100.0
                    connection.execute(
                        "INSERT INTO case_state VALUES (?,?,0,?,?,?,0,0.5,NULL)",
                        (pk, stamp.date().isoformat(), nav, nav * 0.5, 100.0 + offset * 0.01),
                    )
            for offset, case in enumerate(("SMA50", "PYRAMID"), start=1):
                from backtest_lab.strategies.gold_trend_research.indicator_methods import (
                    build_indicator_series, default_dependency_versions,
                )

                method = "sma50_deviation" if case == "SMA50" else "line_break_3"
                pk = offset + len(ASSETS) * index
                closes = pd.Series(
                    [100.0 + value * 0.25 for value in range(len(dates))], index=dates
                )
                metadata = build_indicator_series(
                    method, closes, asset_id=asset, price_basis="adjusted_close",
                    warmup_start=dates[0].date().isoformat(),
                    calculation_start=dates[0].date().isoformat(),
                    calculation_end=dates[-1].date().isoformat(),
                    code_sha=("e" if method == "sma50_deviation" else "c") * 64,
                    dependency_versions=default_dependency_versions(),
                ).metadata
                connection.execute(
                    "INSERT INTO indicator_series VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (pk, metadata.fingerprint, asset_pk, method,
                     metadata.parameters_json, metadata.input_hash,
                     dates[0].date().isoformat(), dates[0].date().isoformat(),
                     dates[-1].date().isoformat(), metadata.algorithm_version),
                )
                connection.execute(
                    "INSERT INTO case_indicator_series VALUES (?,?)",
                    (CASES.index(case) + 1 + len(ASSETS) * index, pk),
                )
        connection.commit()
    finally:
        connection.close()


def _synthetic_package_check(db, research, replayer, metadata=None):
    from bokeh.models import GlyphRenderer, Select, Span

    from backtest_lab.reporting.optimized_full_report import (
        _build_page, _connect, _load_page_data, _read_events, _read_regimes,
    )

    connection = _connect(db)
    try:
        reader = ArchiveReader(connection)
        rows = r02_publication.read_indicator_series(connection)
        pages = {
            asset: _prepare_page(reader, asset, {}, rows, replayer, {}, CASES)
            for asset in ASSETS
        }
        for asset in ASSETS:
            page = pages[asset]
            for case in ("PYRAMID", "SMA50"):
                key = metadata[asset]["cases"][f"{asset}__{case}"]["alternative"]
                data = _load_page_data(
                    connection, asset, Path(research), None,
                    _read_events(Path(research) / "underperformance_periods.csv", set()),
                    _read_regimes(Path(research) / "regime.csv", set()),
                    case_metadata=metadata[asset] if metadata else page.case_metadata,
                    analysis={},
                    indicators=page.indicators, alternatives=page.alternatives,
                )
                layout = _build_page(data)
                panel = next(item for item in layout.select({"name": f"optimized-panel-alternative-{key}"}))
                assert panel.x_range is next(item for item in layout.select({"name": "optimized-panel-price"})).x_range
                if case == "SMA50":
                    assert panel.yaxis.axis_label == "%"
                    assert next(item for item in panel.center if isinstance(item, Span)).location == 0
                    line = next(item for item in panel.renderers if isinstance(item, GlyphRenderer) and item.name == f"{key}:0")
                    expected = page.alternatives[key].frame["values"].dropna()
                    assert list(line.data_source.data["date"]) == [int(stamp.value // 1_000_000) for stamp in expected.index]
                    pd.testing.assert_series_equal(
                        pd.Series(line.data_source.data["value"], index=pd.to_datetime(line.data_source.data["date"], unit="ms")),
                        expected, check_names=False, check_index_type=False,
                        check_freq=False,
                    )
                    fills = next(item for item in layout.select({"name": "optimized-fill-source"}))
                    marks = [item for item in panel.references() if isinstance(item, GlyphRenderer) and str(item.name).startswith(f"alt-fills:{key}:")]
                    assert marks and all(item.data_source is fills for item in marks)
                select = next(item for item in layout.select({"type": Select}) if item.name == "optimized-strategy-select")
                assert [case_id for case_id, _label in select.options] == [f"{asset}__{item}" for item in CASES]
    finally:
        connection.close()


def test_synthetic_new_package_has_four_cases_and_sma50_alternative(
    tmp_path, monkeypatch
):
    dates = pd.bdate_range("2024-01-02", periods=70).normalize()
    db = tmp_path / "synthetic.sqlite"
    _make_synthetic_publication_db(db)
    _add_synthetic_assets(db)
    connection = sqlite3.connect(db)
    try:
        connection.execute(
            "INSERT INTO fills (case_pk,fill_id,timestamp,asset_pk,side,quantity,"
            "reference_price,fill_price,notional,fee,slippage,cost) "
            "SELECT c.case_pk,1,c.start_date,a.asset_pk,'buy',1,100,100,100,0,0,0 "
            "FROM cases c JOIN case_assets a ON a.case_pk=c.case_pk"
        )
        connection.commit()
    finally:
        connection.close()
    replayer = r02_publication._default_replayer
    calls = []

    def counted_replay(row, closes):
        from backtest_lab.strategies.gold_trend_research.indicator_methods import (
            default_dependency_versions, replay_indicator_series,
        )

        calls.append(row["indicator_name"])
        return replay_indicator_series(
            row, closes,
            code_sha=("e" if row["indicator_name"] == "sma50_deviation" else "c") * 64,
            dependency_versions=default_dependency_versions(),
        )

    def fake_render(db, research, destination, **kwargs):
        Path(destination).mkdir(parents=True, exist_ok=True)
        _synthetic_package_check(db, research, counted_replay, kwargs["case_metadata"])
        for page in kwargs["case_metadata"].values():
            for case_id in page["case_ids"]:
                assert case_id in str(page)
        for asset in ASSETS:
            (Path(destination) / f"{asset.lower()}_research_report.html").write_text(
                "".join(f"{asset}__{case}" for case in CASES), encoding="utf-8"
            )
        return {"pages": {}, "seconds": 0.0}

    monkeypatch.setattr(r02_publication, "_default_replayer", counted_replay)
    monkeypatch.setattr(r02_publication, "render_pages", fake_render)
    research = tmp_path / "research"
    research.mkdir()
    (research / "manifest.json").write_text(json.dumps({"run_key": RUN_KEY}), encoding="utf-8")
    destination = tmp_path / "publication"
    r02_publication.publish(db, research, destination)
    manifest = json.loads((destination / "report_manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == 1
    assert manifest["run_key"] == RUN_KEY
    index = (destination / "index.html").read_text(encoding="utf-8")
    assert "20261204-0001" in index
    assert "SMA50 Deviation Pyramiding" in index
    assert "B-plan" not in index
    found = set()
    for page, asset in zip(manifest["pages"], ASSETS, strict=True):
        assert page["path"] == f"{asset.lower()}_research_report.html"
        assert f'href="{page["path"]}"' in index
        assert page["case_ids"] == [f"{asset}__{case}" for case in CASES]
        found.update(page["case_ids"])
    assert len(found) == 20
