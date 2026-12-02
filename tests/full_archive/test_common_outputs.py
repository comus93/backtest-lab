"""Tests for the shared FULL summary/annual, validation and manifest modules."""

from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from backtest_lab.full_archive.export import (
    ANNUAL_HEADER,
    COMPARISON_HEADER,
    SUMMARY_HEADER,
    ExportError,
    build_standard_research,
)
from backtest_lab.full_archive.manifest import (
    ManifestError,
    artifact_entry,
    build_manifest,
    build_verification,
    collect_artifacts,
    write_documents,
)
from backtest_lab.full_archive.native import INDICATOR_SERIES_TABLE_SQL, RUN_DDL
from backtest_lab.strategies.gold_trend_research.indicator_methods import series_fingerprint
from backtest_lab.full_archive.validation import (
    MANDATORY_CHECKS,
    ValidationError,
    validate_run_database,
)

CASES = ("A__BH", "A__TREND")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _csv(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
        return list(rows[0].keys()) if rows else [], rows


def _build_database(path: Path) -> Path:
    connection = sqlite3.connect(path)
    try:
        connection.executescript(RUN_DDL)
        connection.execute(
            "INSERT INTO run_metadata(key,value_json) VALUES(?,?)",
            ("run_key", json.dumps("fixture/r01/20200101-0001")),
        )
        connection.execute(
            "INSERT INTO assets(asset_pk,asset_id,asset_key,symbol,market,currency,"
            "source,source_symbol,price_basis,calendar) VALUES(1,'GLD','GLD','GLD',"
            "'US','USD','fixture','GLD','close','XNYS')"
        )
        cases = (
            (
                1,
                "A__BH",
                "Buy & Hold",
                "BH",
                "fixture",
                "r01",
                "{}",
                "2020-01-02",
                "2021-12-31",
                "USD",
                100000.0,
                100.0,
                0.20,
                0.10,
                -0.20,
                1.0,
                0.20,
                0.50,
                0.95,
                0.10,
                10.0,
                json.dumps({"note": "first", "sortino": 1.2}),
            ),
            (
                2,
                "A__TREND",
                "Trend",
                "TREND",
                "fixture",
                "r01",
                "{}",
                "2020-01-02",
                "2021-12-31",
                "USD",
                100000.0,
                100.0,
                0.30,
                0.15,
                -0.10,
                1.5,
                0.25,
                0.75,
                0.80,
                0.20,
                7.0,
                json.dumps({"sortino": 1.8}),
            ),
        )
        for row in cases:
            connection.execute(
                "INSERT INTO cases(case_pk,case_id,label,kind,strategy_id,revision,"
                "parameters_json,start_date,end_date,currency,initial_cash,"
                "initial_performance,metric_basis,total_return,cagr,max_drawdown,"
                "sharpe,volatility,calmar,avg_exposure,turnover,cost_total,"
                "metrics_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'daily',?,?,?,?,?,?,?,?,?,?)",
                row,
            )
            connection.execute(
                "INSERT INTO case_assets(case_pk,asset_pk,role) VALUES(?,1,'trade')",
                (row[0],),
            )
        connection.execute(
            "INSERT INTO case_benchmarks(case_pk,benchmark_case_pk,benchmark_type,"
            "is_ex_post) VALUES(2,1,'buy_and_hold',0)"
        )
        states = (
            ("2020-01-01", 1, 100000.0, 100000.0, 100.0, 0.0, 0.0),
            ("2020-01-02", 0, 100500.0, 50000.0, 100.5, 0.0, 0.0),
            ("2020-12-31", 0, 110000.0, 110000.0, 110.0, 0.0, 0.0),
            ("2021-01-04", 0, 110500.0, 110500.0, 110.5, 0.0, 0.0),
            ("2021-12-31", 0, 121000.0, 121000.0, 121.0, 0.0, 0.0),
        )
        for case_pk in (1, 2):
            for timestamp, prestart, nav, cash, index, flow, exposure in states:
                connection.execute(
                    "INSERT INTO case_state(case_pk,timestamp,is_prestart,nav,cash,"
                    "performance_index,external_flow,actual_exposure,target_exposure) "
                    "VALUES(?,?,?,?,?,?,?,?,NULL)",
                    (
                        case_pk,
                        timestamp,
                        prestart,
                        nav,
                        cash,
                        index,
                        flow,
                        exposure,
                    ),
                )
        connection.execute(
            "INSERT INTO asset_holdings(case_pk,timestamp,asset_pk,quantity,"
            "market_value,actual_weight,valuation_price_override) "
            "VALUES(1,'2020-01-02',1,100,50500.0,0.5024875621890548,NULL)"
        )
        connection.execute(
            "UPDATE case_state SET actual_exposure=0.5024875621890548 "
            "WHERE case_pk=1 AND timestamp='2020-01-02'"
        )
        connection.execute(
            "UPDATE case_state SET cash=100500.0 "
            "WHERE case_pk=2 AND timestamp='2020-01-02'"
        )
        connection.execute(
            "INSERT INTO fills(case_pk,fill_id,decision_id,timestamp,asset_pk,side,"
            "quantity,reference_price,fill_price,notional,fee,slippage,cost) "
            "VALUES(1,1,NULL,'2020-01-02',1,'buy',100,100.0,100.5,10050.0,5.0,2.0,7.0)"
        )
        connection.commit()
    finally:
        connection.close()
    return path


@pytest.fixture()
def database(tmp_path: Path) -> Path:
    return _build_database(tmp_path / "research.sqlite")


def test_export_summary_annual_comparison_and_determinism(
    database: Path, tmp_path: Path
) -> None:
    original = _sha(database)
    output = tmp_path / "research"
    result = build_standard_research(
        database,
        output,
        comparison=True,
        periods=False,
        run_id="20200101-0001",
        expected_cases=2,
    )

    assert result["status"] == "completed"
    assert result["run_id"] == "20200101-0001"
    assert [entry["path"] for entry in result["artifacts"]] == [
        "summary.csv",
        "comparison.csv",
        "annual.csv",
    ]
    assert _sha(database) == original
    for entry in result["artifacts"]:
        path = output / entry["path"]
        assert path.is_file()
        assert entry["sha256"] == _sha(path)
        assert entry["bytes"] == path.stat().st_size
        assert entry["rows"] >= 0

    summary_header, summary_rows = _csv(output / "summary.csv")
    assert summary_header[: len(SUMMARY_HEADER)] == list(SUMMARY_HEADER)
    assert summary_header[-3:] == ["asset_symbol", "note", "sortino"]
    assert [row["case_id"] for row in summary_rows] == list(CASES)
    assert summary_rows[0]["asset_id"] == "GLD"
    assert summary_rows[0]["note"] == "first"
    assert summary_rows[1]["sortino"] == "1.8"
    assert summary_rows[1]["note"] == ""

    comparison_header, comparison_rows = _csv(output / "comparison.csv")
    assert comparison_header == [
        *COMPARISON_HEADER,
        "asset_symbol",
        "comparison",
        "left_kind",
        "right_kind",
    ]
    assert len(comparison_rows) == 1
    assert comparison_rows[0]["left_case_id"] == "A__TREND"
    assert comparison_rows[0]["right_case_id"] == "A__BH"
    assert comparison_rows[0]["comparison"] == "TREND_vs_BH"
    assert comparison_rows[0]["asset_symbol"] == "GLD"
    assert float(comparison_rows[0]["cagr_diff"]) == pytest.approx(0.05)
    assert float(comparison_rows[0]["max_drawdown_diff"]) == pytest.approx(0.10)

    annual_header, annual_rows = _csv(output / "annual.csv")
    assert annual_header == list(ANNUAL_HEADER)
    assert [(row["case_id"], row["year"]) for row in annual_rows] == [
        ("A__BH", "2020"),
        ("A__BH", "2021"),
        ("A__TREND", "2020"),
        ("A__TREND", "2021"),
    ]
    assert float(annual_rows[0]["return"]) == pytest.approx(0.10)
    assert annual_rows[0]["is_partial"] == "0"
    assert int(annual_rows[0]["n_observations"]) == 2

    second = build_standard_research(
        database,
        output,
        comparison=True,
        periods=False,
        expected_cases=2,
    )
    assert [entry["sha256"] for entry in second["artifacts"]] == [
        entry["sha256"] for entry in result["artifacts"]
    ]


def test_export_reuses_shared_period_analysis(database: Path, tmp_path: Path) -> None:
    output = tmp_path / "research"
    result = build_standard_research(database, output, periods=True)
    paths = [entry["path"] for entry in result["artifacts"]]
    assert paths[:3] == ["summary.csv", "comparison.csv", "annual.csv"]
    assert "regime.csv" in paths
    assert "underperformance_periods.csv" in paths
    assert not (output / "relative_paths.csv").exists()
    assert result["status"] in {"completed", "partial"}
    artifacts = {entry["path"]: entry for entry in result["artifacts"]}
    assert artifacts["regime.csv"]["coverage"]["regimes"] == 10
    assert artifacts["regime.csv"]["status"] in {"completed", "partial"}
    assert artifacts["underperformance_periods.csv"]["coverage"]["methods"]


def test_export_case_selection_comparison_pairs_and_extra_artifacts(
    database: Path, tmp_path: Path
) -> None:
    output = tmp_path / "research"
    selected = build_standard_research(
        database, output, case_ids=("A__TREND",), periods=False
    )
    assert selected["cases"] == 1
    assert _csv(output / "comparison.csv")[1] == []
    assert [row["case_id"] for row in _csv(output / "summary.csv")[1]] == ["A__TREND"]

    paired = build_standard_research(
        database,
        tmp_path / "paired",
        periods=False,
        comparison_pairs=(
            {
                "comparison": "TREND_vs_BH",
                "left_case_id": "A__TREND",
                "right_case_id": "A__BH",
                "asset_symbol": "GLD",
            },
        ),
    )
    header, rows = _csv(tmp_path / "paired" / "comparison.csv")
    assert header[: len(COMPARISON_HEADER)] == list(COMPARISON_HEADER)
    assert header[-4:] == ["asset_symbol", "comparison", "left_kind", "right_kind"]
    assert rows[0]["comparison"] == "TREND_vs_BH"
    assert rows[0]["left_kind"] == "TREND"
    assert rows[0]["right_kind"] == "BH"
    assert rows[0]["benchmark_type"] == "buy_and_hold"
    assert paired["status"] == "completed"

    note = tmp_path / "paired" / "note.json"
    note.write_text('{"ok": true}\n', encoding="utf-8")
    with_extra = build_standard_research(
        database,
        tmp_path / "paired",
        periods=False,
        extra_artifacts=[{"path": "note.json"}],
    )
    assert [entry["path"] for entry in with_extra["artifacts"]][-1] == "note.json"
    assert with_extra["artifacts"][-1]["kind"] == "document"

    with pytest.raises(ExportError):
        build_standard_research(
            database, tmp_path / "bad", periods=False, case_ids=("MISSING",)
        )
    with pytest.raises(ExportError):
        build_standard_research(
            database, tmp_path / "bad", periods=False, expected_cases=3
        )


def test_validation_mandatory_checks_pass_on_fixture(database: Path) -> None:
    result = validate_run_database(database, expected_cases=2)
    assert result["status"] == "pass"
    check_ids = [check["check_id"] for check in result["checks"]]
    for required in MANDATORY_CHECKS:
        assert any(check_id.startswith(required.replace("_", "")) or required in check_id for check_id in check_ids)
    assert "db:integrity" in check_ids
    assert "db:foreign_keys" in check_ids
    assert "db:schema" in check_ids
    assert "accounting:nav" in check_ids
    assert result["counts"]["fail"] == 0


def test_validation_detects_accounting_foreign_key_and_optional_contracts(
    database: Path,
) -> None:
    connection = sqlite3.connect(database)
    try:
        connection.execute(
            "UPDATE case_state SET nav=100600.0 WHERE case_pk=1 AND timestamp='2020-01-02'"
        )
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute(
            "INSERT INTO fills(case_pk,fill_id,decision_id,timestamp,asset_pk,side,"
            "quantity,reference_price,fill_price,notional,fee,slippage,cost) "
            "VALUES(999,1,NULL,'2020-01-02',1,'buy',1,1,1,1,0,0,0)"
        )
        connection.execute("UPDATE fills SET cost=9.0 WHERE case_pk=1 AND fill_id=1")
        connection.execute("UPDATE fills SET quantity=100.5 WHERE fill_id=1")
        connection.commit()
    finally:
        connection.close()

    result = validate_run_database(
        database, require=("cost", "integer_shares"), expected_cases=2
    )
    assert result["status"] == "fail"
    failed = {check["check_id"] for check in result["checks"] if check["status"] == "fail"}
    assert "db:foreign_keys" in failed
    assert "accounting:nav" in failed
    assert "optional:cost" in failed
    assert "optional:integer_shares" in failed

    with pytest.raises(ValidationError):
        validate_run_database(database, require=("not_a_check",))


@pytest.mark.parametrize(
    ("sql", "check_id"),
    [
        ("UPDATE case_state SET cash=cash-10 WHERE case_pk=1 AND is_prestart=1", "accounting:prestart"),
        ("UPDATE case_state SET nav=nav+10 WHERE case_pk=1 AND is_prestart=0", "accounting:nav"),
        ("UPDATE case_state SET actual_exposure=0.1 WHERE case_pk=1 AND is_prestart=0", "accounting:exposure"),
        ("UPDATE case_state SET performance_index=99 WHERE case_pk=1 AND is_prestart=0", "accounting:performance_index"),
        ("UPDATE asset_holdings SET actual_weight=0.1", "accounting:holdings"),
    ],
)
def test_mandatory_accounting_rejects_invalid_values(database, sql, check_id):
    with sqlite3.connect(database) as connection:
        connection.execute(sql)
    result = validate_run_database(database)
    assert any(check["check_id"] == check_id and check["status"] == "fail"
               for check in result["checks"])


def test_indicator_identity_is_default_and_replay_requires_callback(database):
    with sqlite3.connect(database) as connection:
        for ddl in INDICATOR_SERIES_TABLE_SQL:
            connection.execute(ddl)
        connection.execute(
            "INSERT INTO indicator_series VALUES(1,'incorrect',1,'SMA','{}','hash',"
            "'2020-01-01','2020-01-02','2020-12-31','v1')"
        )
        connection.execute("INSERT INTO case_indicator_series VALUES(1,1)")
    result = validate_run_database(database)
    assert any(check["check_id"] == "indicator:identity" and check["status"] == "fail"
               for check in result["checks"])
    assert not any("replay" in check["check_id"] for check in result["checks"])
    fingerprint = series_fingerprint(
        indicator_name="SMA", asset_id="GLD", input_hash="a" * 64,
        price_basis="close", parameters={}, algorithm_version="v1",
        warmup_start="2020-01-01", calculation_start="2020-01-02",
        calculation_end="2020-12-31",
    )
    with sqlite3.connect(database) as connection:
        connection.execute("UPDATE indicator_series SET fingerprint=?, input_hash=?",
                           (fingerprint, "a" * 64))
    valid = validate_run_database(database)
    assert valid["status"] == "pass"
    assert any(check["check_id"] == "indicator:identity" and check["status"] == "pass"
               for check in valid["checks"])
    missing = validate_run_database(database, optional=("indicator_replay",))
    assert any(check["check_id"] == "validation:missing_recalculation" and check["status"] == "fail"
               for check in missing["checks"])
    invoked = []
    def replay(*, check):
        invoked.append(True)
        return check("research:indicator_replay", True, "recomputed", "recomputed", "fixture")
    result = validate_run_database(database, optional=("indicator_replay",), indicator_replay=replay)
    assert invoked and any(check["check_id"] == "research:indicator_replay"
                           for check in result["checks"])


def test_indicator_identity_uses_canonical_normalization(database):
    fingerprint = series_fingerprint(
        indicator_name="SMA", asset_id="GLD", input_hash="a" * 64,
        price_basis="close", parameters={}, algorithm_version="v1",
        warmup_start="2020-01-01", calculation_start="2020-01-02",
        calculation_end="2020-12-31",
    )
    with sqlite3.connect(database) as connection:
        for ddl in INDICATOR_SERIES_TABLE_SQL:
            connection.execute(ddl)
        connection.execute("UPDATE assets SET price_basis=? WHERE asset_pk=1",
                           (" close reference price ",))
        connection.execute(
            "INSERT INTO indicator_series VALUES(1,?,1,?,'{}',?,"
            "'2020-01-01','2020-01-02','2020-12-31',?)",
            (fingerprint, " SMA ", "a" * 64, " v1 "),
        )
        connection.execute("INSERT INTO case_indicator_series VALUES(1,1)")
    result = validate_run_database(database)
    assert any(check["check_id"] == "indicator:identity" and check["status"] == "pass"
               for check in result["checks"])


def test_validation_extra_strategy_checks_receive_context(database: Path) -> None:
    seen: dict[str, object] = {}

    def strategy_check(*, db_path, connection, cases, check):
        seen["db_path"] = db_path
        seen["cases"] = len(cases)
        count = connection.execute("SELECT COUNT(*) FROM fills").fetchone()[0]
        return [
            check(
                "strategy:fill_count",
                count == 1,
                1,
                int(count),
                "fixture has one fill",
            )
        ]

    result = validate_run_database(database, extra_checks=(strategy_check,))
    assert result["status"] == "pass"
    assert seen["db_path"] == database
    assert seen["cases"] == 2
    assert "strategy:fill_count" in {
        check["check_id"] for check in result["checks"]
    }

    def failing(*, connection):
        connection.execute("SELECT 1").fetchone()
        return {"check_id": "strategy:always_fail", "passed": False, "evidence": "x"}

    failed = validate_run_database(database, extra_checks=(failing,))
    assert failed["status"] == "fail"
    assert "strategy:always_fail" in {
        check["check_id"] for check in failed["checks"] if check["status"] == "fail"
    }


def test_manifest_verification_and_document_writer(
    database: Path, tmp_path: Path
) -> None:
    research = tmp_path / "research"
    export = build_standard_research(database, research, periods=False)
    export_artifacts = [
        {**entry, "coverage": {"cases": 2}} if entry["path"] == "summary.csv" else entry
        for entry in export["artifacts"]
    ]
    validation = validate_run_database(database, expected_cases=2)
    verification = build_verification(
        run_id="20200101-0001",
        run_key="fixture/r01/20200101-0001",
        status=validation["status"],
        checks=validation["checks"],
        summary=validation["counts"],
    )
    assert verification["status"] == "pass"
    assert verification["contract_version"] == "2.1"

    manifest = build_manifest(
        run_id="20200101-0001",
        run_key="fixture/r01/20200101-0001",
        strategy_id="fixture",
        revision="r01",
        profile="FULL",
        status="staging",
        archived=False,
        created_at_utc="2026-12-02T00:00:00Z",
        execution={"timezone": "UTC"},
        inputs={"source": "fixture"},
        artifacts=export_artifacts,
        verification=verification,
        artifacts_root=research,
        extra={"strategy_metadata": {"approved": True}},
    )
    assert manifest["strategy_metadata"] == {"approved": True}
    assert manifest["verification"]["status"] == "pass"
    assert manifest["verification"]["checks"] == len(verification["checks"])
    assert manifest["artifacts"][0]["coverage"] == {"cases": 2}
    assert all(entry["path"] != "manifest.json" for entry in manifest["artifacts"])
    for entry in manifest["artifacts"]:
        assert entry["sha256"] == _sha(research / entry["path"])

    written = write_documents(
        research, manifest=manifest, verification=verification
    )
    manifest_path = research / "manifest.json"
    verification_path = research / "verification.json"
    assert manifest_path.is_file() and verification_path.is_file()
    assert written["verification"]["sha256"] == _sha(verification_path)
    assert written["manifest"]["sha256"] == _sha(manifest_path)
    stored_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    stored_verification = json.loads(verification_path.read_text(encoding="utf-8"))
    paths = [entry["path"] for entry in stored_manifest["artifacts"]]
    assert "manifest.json" not in paths
    assert paths[-1] == "verification.json"
    assert stored_manifest["artifacts"][-1]["sha256"] == _sha(verification_path)
    assert stored_manifest["artifacts"][0]["coverage"] == {"cases": 2}
    assert stored_verification["status"] == "pass"

    collected = collect_artifacts(research)
    assert {entry["path"] for entry in collected} == {
        "summary.csv",
        "comparison.csv",
        "annual.csv",
        "verification.json",
    }
    assert artifact_entry(verification_path, research)["path"] == "verification.json"

    with pytest.raises(ManifestError):
        build_manifest(
            run_id="x",
            run_key="y",
            strategy_id="s",
            revision="r01",
            artifacts=export["artifacts"],
            verification=verification,
            artifacts_root=research,
            extra={"run_id": "override"},
        )

    forced = build_verification(
        run_id="20200101-0001",
        run_key="fixture/r01/20200101-0001",
        status="pass",
        checks=[{"check_id": "x", "status": "fail", "expected": 1, "actual": 0}],
    )
    assert forced["status"] == "fail"


def _artifact_manifest(artifact: dict, root: Path | None = None) -> dict:
    return build_manifest(
        run_id="fixture",
        run_key="fixture/r01/fixture",
        strategy_id="fixture",
        revision="r01",
        artifacts=[artifact],
        artifacts_root=root,
    )


@pytest.mark.parametrize(
    "name",
    ["../outside.txt", "nested/../../outside.txt", r"..\outside.txt",
     r"C:\outside.txt", "C:outside.txt", r"\\server\share\outside.txt"],
)
@pytest.mark.parametrize("with_root", [False, True])
def test_manifest_rejects_unsafe_artifact_paths(
    tmp_path: Path, name: str, with_root: bool
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (tmp_path / "outside.txt").write_text("outside", encoding="utf-8")
    with pytest.raises(ManifestError):
        _artifact_manifest({"path": name, "sha256": "provided"}, root if with_root else None)
    with pytest.raises(ManifestError):
        collect_artifacts(root, names=[name])


def test_manifest_accepts_contained_artifacts_and_rejects_absolute_escape(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    nested = root / "nested"
    nested.mkdir(parents=True)
    artifact = nested / "output.txt"
    artifact.write_text("inside", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")

    for name in ("nested/output.txt", str(artifact)):
        entry = _artifact_manifest({"path": name}, root)["artifacts"][0]
        assert entry["path"] == "nested/output.txt"
        assert entry["sha256"] == _sha(artifact)
    assert _artifact_manifest({"path": "nested/output.txt", "sha256": "provided"})[
        "artifacts"
    ][0]["path"] == "nested/output.txt"
    assert collect_artifacts(root, names=["nested/output.txt"])[0]["path"] == "nested/output.txt"
    for artifact_root in (None, root):
        with pytest.raises(ManifestError):
            _artifact_manifest({"path": str(outside), "sha256": "provided"}, artifact_root)
    with pytest.raises(ManifestError):
        collect_artifacts(root, names=[str(artifact)])


def test_artifact_symlinks_cannot_escape_root(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    link = root / "link.txt"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    with pytest.raises(ManifestError):
        _artifact_manifest({"path": "link.txt", "sha256": "provided"}, root)
    with pytest.raises(ManifestError):
        artifact_entry(link, root)
    with pytest.raises(ManifestError):
        artifact_entry(link)
    with pytest.raises(ManifestError):
        collect_artifacts(root, names=["link.txt"])
    with pytest.raises(ManifestError):
        collect_artifacts(root)
