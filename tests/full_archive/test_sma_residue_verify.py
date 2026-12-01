"""Synthetic tests for the independent SMA residue audit.

No production archive, sanitizer, strategy or UI is used.  The tests cover
hidden alias names, nested/double-encoded JSON, method-id false positives,
authorised-vs-unauthorised database deltas, tamper detection, stale path
aliases, read-only cache classification and the bounded report.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from backtest_lab.full_archive import sma_residue_verify as audit


def _connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    return connection


def _decisions_db(path: Path, rows: list[dict[str, object]], extra_sql: str = "") -> Path:
    connection = _connect(path)
    connection.executescript(
        """
        CREATE TABLE decisions(
            case_pk INTEGER NOT NULL,
            decision_id INTEGER NOT NULL,
            timestamp TEXT NOT NULL,
            decision_type TEXT NOT NULL,
            reason TEXT,
            target_exposure REAL,
            details_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY(case_pk, decision_id)
        ) WITHOUT ROWID;
        CREATE TABLE run_metadata(key TEXT PRIMARY KEY, value_json TEXT NOT NULL)
            WITHOUT ROWID;
        """
    )
    if extra_sql:
        connection.executescript(extra_sql)
    for index, details in enumerate(rows, start=1):
        connection.execute(
            "INSERT INTO decisions(case_pk, decision_id, timestamp, decision_type, "
            "reason, target_exposure, details_json) "
            "VALUES (1, ?, '2020-01-02', 'initial', NULL, 1.0, ?)",
            (
                index,
                details if isinstance(details, str) else json.dumps(details, separators=(",", ":")),
            ),
        )
    connection.commit()
    connection.close()
    return path


def test_nested_and_hidden_aliases_are_detected(tmp_path: Path) -> None:
    path = _decisions_db(
        tmp_path / "original.sqlite",
        [
            {
                "outer": {"SMA-105": 3.4},
                "encoded": json.dumps({"sma_105": None}, separators=(",", ":")),
                "SMA 105": 1,
            }
        ],
    )
    scan = audit.scan_sma_residues(path)
    assert scan.occurrences == 3
    assert scan.numeric == 2
    assert scan.null == 1
    assert {sample["path"] for sample in scan.samples} >= {
        "$.outer.SMA-105",
        "$.SMA 105",
    }


def test_alias_column_is_a_residue(tmp_path: Path) -> None:
    path = _decisions_db(
        tmp_path / "original.sqlite",
        [{"ok": 1}],
        extra_sql="ALTER TABLE decisions ADD COLUMN sma_105_value REAL;",
    )
    scan = audit.scan_sma_residues(path)
    assert scan.alias_columns == [
        {"table": "decisions", "column": "sma_105_value", "type": "REAL"}
    ]
    assert scan.clean is False


def test_method_identities_and_parameters_are_not_residue(tmp_path: Path) -> None:
    path = _decisions_db(
        tmp_path / "original.sqlite",
        [
            {
                "indicator_name": "sma105",
                "sma_days": 105,
                "sma_first_signal": "2007-06-04",
                "SMA105_LONG": True,
                "indicator_methods_fingerprint": {
                    "SPY": {"sma105": "a" * 64}
                },
            }
        ],
        extra_sql="""
        CREATE TABLE cases(
            case_pk INTEGER PRIMARY KEY, parameters_json TEXT, metrics_json TEXT
        );
        CREATE TABLE indicator_series(
            series_pk INTEGER PRIMARY KEY, parameters_json TEXT
        );
        INSERT INTO cases VALUES (1, '{"sma_days":105,"case_index":5}', '{}');
        INSERT INTO indicator_series VALUES (1, '{"days":105,"sma":105}');
        """,
    )
    scan = audit.scan_sma_residues(path)
    assert scan.occurrences == 0
    assert scan.alias_columns == []
    assert scan.clean is True
    assert audit.is_sma_value_alias("sma_days") is False
    assert audit.is_sma_value_alias("SMA_105") is True
    assert audit.is_sma_value_alias("sma") is True
    assert audit.is_sma_value_alias("SMA") is True
    assert audit.is_sma_value_alias("SMA105_LONG") is False
    assert audit.is_sma_value_alias("computedsma105") is True
    assert audit.is_sma_value_alias("calculated_sma_105_value") is True
    assert audit.is_sma_like_key("computedsma105") is True
    assert audit.is_sma_like_key("sma_days") is False
    assert audit.is_sma_residue_member("sma", None) is True
    assert audit.is_sma_residue_member("sma105", "hash") is False
    assert (
        audit.classify_sma_member(
            "sma",
            105,
            parent_table="indicator_series",
            parent_column="parameters_json",
        )
        is None
    )
    assert (
        audit.classify_sma_member(
            "sma", 105, parent_table="cases", parent_column="parameters_json"
        )
        == "numeric"
    )
    assert audit.is_sma_computed_member("sma105", "hash") is False
    assert audit.is_sma_computed_member("sma105", None) is True
    assert audit.is_sma_computed_member("computedsma105", None) is True


def test_strip_preserves_keys_order_and_siblings() -> None:
    original = {
        "a": 1,
        "sma105": 1.5,
        "nested": {"b": 2, "SMA_105": None, "keep": "x"},
        "items": [{"sma_value": 3.0, "keep": 4}, "sma105"],
    }
    cleaned, removed = audit.strip_sma_calculated_values(original)
    assert list(cleaned) == ["a", "nested", "items"]
    assert list(cleaned["nested"]) == ["b", "keep"]
    assert list(cleaned["items"][0]) == ["keep"]
    assert cleaned["items"][1] == "sma105"
    assert [item.kind for item in removed] == ["numeric", "null", "numeric"]
    assert list(original) == ["a", "sma105", "nested", "items"]


def test_generic_sma_numeric_and_null_are_detected(tmp_path: Path) -> None:
    path = _decisions_db(
        tmp_path / "original.sqlite",
        [
            {
                "sma": None,
                "keep": 1,
                "SMA": 101.5,
                "nested": {
                    "sma_value": 3.0,
                    "computedsma105": 2,
                    "sma_note": 7,
                    "keep": "x",
                },
                "encoded": json.dumps(
                    {"sma_105": 4.5, "sma": None}, separators=(",", ":")
                ),
            }
        ],
    )
    scan = audit.scan_sma_residues(path)
    assert scan.occurrences == 7
    assert scan.numeric == 5
    assert scan.null == 2
    assert scan.ambiguous == 1
    assert scan.clean is False
    paths = {sample["path"] for sample in scan.samples}
    assert {"$.sma", "$.SMA", "$.nested.computedsma105"} <= paths


def test_generic_sma_method_parameter_is_registry_only(tmp_path: Path) -> None:
    path = _decisions_db(
        tmp_path / "original.sqlite",
        [{"ok": 1}],
        extra_sql="""
        CREATE TABLE cases(
            case_pk INTEGER PRIMARY KEY, parameters_json TEXT, metrics_json TEXT
        );
        INSERT INTO cases VALUES (1, '{"sma":105,"sma_days":105}', '{}');
        CREATE TABLE indicator_series(
            series_pk INTEGER PRIMARY KEY, parameters_json TEXT
        );
        INSERT INTO indicator_series VALUES (1, '{"sma":105,"days":105}');
        """,
    )
    scan = audit.scan_sma_residues(path)
    assert scan.occurrences == 1
    assert scan.numeric == 1
    assert scan.ambiguous == 0
    assert scan.samples[0]["table"] == "cases"
    assert scan.samples[0]["key"] == "sma"
    assert all(sample["table"] != "indicator_series" for sample in scan.samples)


def test_strip_generic_sma_preserves_case_and_order() -> None:
    original = {
        "first": 1,
        "sma": 2.5,
        "SMA": None,
        "keep": {"sma_days": 105, "SMA105": 3.0},
        "computedsma105": 4.0,
        "sma_note": 9,
        "sma105_note": "method reference",
    }
    cleaned, removed = audit.strip_sma_calculated_values(original)
    assert list(cleaned) == ["first", "keep", "sma105_note"]
    assert list(cleaned["keep"]) == ["sma_days"]
    assert cleaned["keep"]["sma_days"] == 105
    assert cleaned["sma105_note"] == "method reference"
    assert [(item.key, item.kind) for item in removed] == [
        ("sma", "numeric"),
        ("SMA", "null"),
        ("SMA105", "numeric"),
        ("computedsma105", "numeric"),
        ("sma_note", "numeric"),
    ]
    assert [item.ambiguous for item in removed] == [False, False, False, False, True]
    assert list(original) == [
        "first",
        "sma",
        "SMA",
        "keep",
        "computedsma105",
        "sma_note",
        "sma105_note",
    ]
    assert original["SMA"] is None
    assert original["sma"] == 2.5


def test_compare_accepts_generic_sma_removal_and_rejects_leftover(
    tmp_path: Path,
) -> None:
    original = _decisions_db(
        tmp_path / "original.sqlite",
        [{"a": 1, "sma": None}],
    )
    clean = _decisions_db(tmp_path / "clean.sqlite", [{"a": 1}])
    result = audit.compare_databases(original, clean)
    assert result.mismatches == 0
    assert result.unauthorized == 0
    assert result.removals_null == 1

    leftover = _decisions_db(
        tmp_path / "leftover.sqlite",
        [{"a": 1, "nested": {"computedsma105": 2.0}}],
    )
    result = audit.compare_databases(original, leftover)
    assert result.mismatches > 0


def test_compare_accepts_only_authorised_removal(tmp_path: Path) -> None:
    original = _decisions_db(
        tmp_path / "original.sqlite",
        [{"a": 1, "keep": {"x": 1, "SMA_105": None}, "sma105": 101.5}],
    )
    clean = _decisions_db(
        tmp_path / "clean.sqlite",
        [{"a": 1, "keep": {"x": 1}}],
    )
    result = audit.compare_databases(original, clean)
    assert result.mismatches == 0
    assert result.unauthorized == 0
    assert result.removals_numeric == 1
    assert result.removals_null == 1
    assert result.rows == 1


def test_compare_detects_value_key_and_extra_table_tamper(tmp_path: Path) -> None:
    original = _decisions_db(
        tmp_path / "original.sqlite",
        [{"a": 1, "sma105": 101.5}],
    )
    clean = _decisions_db(
        tmp_path / "clean.sqlite",
        [{"a": 2}],
    )
    result = audit.compare_databases(original, clean)
    assert result.mismatches > 0

    clean = _decisions_db(
        tmp_path / "clean2.sqlite",
        [{"a": 1, "extra": 9}],
    )
    result = audit.compare_databases(original, clean)
    assert result.mismatches > 0

    clean = _decisions_db(
        tmp_path / "clean3.sqlite",
        [{"a": 1}],
        extra_sql="CREATE TABLE extra_table(x INTEGER);",
    )
    result = audit.compare_databases(original, clean)
    assert result.mismatches > 0


def test_compare_detects_remaining_residue_in_clean(tmp_path: Path) -> None:
    original = _decisions_db(
        tmp_path / "original.sqlite",
        [{"a": 1, "sma105": 101.5}],
    )
    clean = _decisions_db(
        tmp_path / "clean.sqlite",
        [{"a": 1, "nested": {"sma105": 2.0}}],
    )
    result = audit.compare_databases(original, clean)
    assert result.mismatches > 0


def _write_json(path: Path, payload: object) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    path.write_text(text, encoding="utf-8")
    return audit.sha256_file(path)


def _research_dir(root: Path) -> Path:
    research = root / "research"
    research.mkdir(parents=True)
    for name in (
        "annual.csv",
        "comparison.csv",
        "regime.csv",
        "summary.csv",
        "underperformance_periods.csv",
    ):
        (research / name).write_text("case_id,value\n", encoding="utf-8")
    return research


def _minimal_case_db(path: Path, details: str) -> Path:
    connection = _connect(path)
    connection.executescript(
        """
        CREATE TABLE run_metadata(key TEXT PRIMARY KEY, value_json TEXT NOT NULL)
            WITHOUT ROWID;
        CREATE TABLE cases(
            case_pk INTEGER PRIMARY KEY, case_id TEXT NOT NULL UNIQUE,
            total_return REAL, metrics_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE assets(
            asset_pk INTEGER PRIMARY KEY, asset_id TEXT NOT NULL,
            price_basis TEXT NOT NULL
        );
        CREATE TABLE input_prices(
            asset_pk INTEGER NOT NULL, timestamp TEXT NOT NULL, close REAL NOT NULL,
            PRIMARY KEY(asset_pk, timestamp)
        ) WITHOUT ROWID;
        CREATE TABLE case_state(
            case_pk INTEGER NOT NULL, timestamp TEXT NOT NULL,
            is_prestart INTEGER NOT NULL, nav REAL NOT NULL,
            PRIMARY KEY(case_pk, timestamp)
        ) WITHOUT ROWID;
        CREATE INDEX case_state_prestart ON case_state(is_prestart);
        CREATE TABLE asset_holdings(
            case_pk INTEGER NOT NULL, timestamp TEXT NOT NULL,
            asset_pk INTEGER NOT NULL, quantity REAL NOT NULL,
            market_value REAL NOT NULL, actual_weight REAL NOT NULL,
            valuation_price_override REAL,
            PRIMARY KEY(case_pk, timestamp, asset_pk)
        ) WITHOUT ROWID;
        CREATE TABLE decisions(
            case_pk INTEGER NOT NULL, decision_id INTEGER NOT NULL,
            timestamp TEXT NOT NULL, decision_type TEXT NOT NULL, reason TEXT,
            target_exposure REAL, details_json TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY(case_pk, decision_id)
        ) WITHOUT ROWID;
        CREATE INDEX decisions_case_time ON decisions(case_pk, timestamp);
        CREATE TABLE decision_targets(
            case_pk INTEGER NOT NULL, decision_id INTEGER NOT NULL,
            asset_pk INTEGER NOT NULL, target_weight REAL NOT NULL,
            PRIMARY KEY(case_pk, decision_id, asset_pk)
        ) WITHOUT ROWID;
        CREATE TABLE fills(
            case_pk INTEGER NOT NULL, fill_id INTEGER NOT NULL,
            decision_id INTEGER, timestamp TEXT NOT NULL, asset_pk INTEGER NOT NULL,
            side TEXT NOT NULL, quantity REAL NOT NULL,
            PRIMARY KEY(case_pk, fill_id)
        ) WITHOUT ROWID;
        CREATE INDEX fills_case_time ON fills(case_pk, timestamp);
        CREATE TABLE case_benchmarks(
            case_pk INTEGER NOT NULL, benchmark_case_pk INTEGER NOT NULL,
            benchmark_type TEXT NOT NULL, is_ex_post INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(case_pk, benchmark_case_pk, benchmark_type)
        ) WITHOUT ROWID;
        CREATE TABLE source_files(
            source_id TEXT PRIMARY KEY, locator TEXT NOT NULL,
            role TEXT NOT NULL, sha256 TEXT, bytes INTEGER, rows INTEGER,
            details_json TEXT NOT NULL DEFAULT '{}'
        ) WITHOUT ROWID;
        CREATE TABLE indicator_series(
            series_pk INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL,
            asset_pk INTEGER NOT NULL, indicator_name TEXT NOT NULL,
            parameters_json TEXT NOT NULL, input_hash TEXT NOT NULL,
            warmup_start TEXT NOT NULL, calculation_start TEXT NOT NULL,
            calculation_end TEXT NOT NULL, algorithm_version TEXT NOT NULL
        );
        CREATE TABLE case_indicator_series(
            case_pk INTEGER NOT NULL, series_pk INTEGER NOT NULL,
            PRIMARY KEY(case_pk, series_pk)
        ) WITHOUT ROWID;
        CREATE TABLE verification(
            check_id TEXT PRIMARY KEY, status TEXT NOT NULL,
            expected_json TEXT, actual_json TEXT, evidence TEXT
        ) WITHOUT ROWID;
        CREATE TABLE case_assets(
            case_pk INTEGER NOT NULL, asset_pk INTEGER NOT NULL, role TEXT NOT NULL,
            PRIMARY KEY(case_pk, asset_pk, role)
        ) WITHOUT ROWID;
        INSERT INTO cases VALUES (1, 'SPY__SMA105_LONG', 0.0, '{}');
        INSERT INTO assets VALUES (1, 'US.SPY.YAHOO.ADJUSTED_OHLC', 'yahoo_auto_adjusted_ohlc');
        INSERT INTO input_prices VALUES (1, '2020-01-02', 100.0);
        INSERT INTO case_state VALUES (1, '2020-01-02', 1, 100.0);
        INSERT INTO asset_holdings VALUES (1, '2020-01-02', 1, 1.0, 100.0, 1.0, NULL);
        INSERT INTO decision_targets VALUES (1, 1, 1, 1.0);
        INSERT INTO fills VALUES (1, 1, 1, '2020-01-02', 1, 'buy', 1.0);
        """
    )
    connection.execute(
        "INSERT INTO decisions VALUES (1, 1, '2020-01-02', 'initial', NULL, 1.0, ?)",
        (details,),
    )
    connection.commit()
    connection.close()
    return path


def test_verify_minimal_clean_candidate_passes(tmp_path: Path) -> None:
    original_root = tmp_path / "runs" / ".20261201-0002.native-staging"
    clean_root = tmp_path / "runs" / ".20261201-0002.native-sanitized-staging"
    original_root.mkdir(parents=True)
    clean_root.mkdir(parents=True)
    original = _minimal_case_db(
        original_root / "research.sqlite",
        '{"a":1,"sma105":101.5}',
    )
    clean = _minimal_case_db(
        clean_root / "research.sqlite",
        '{"a":1}',
    )
    original_research = _research_dir(original_root)
    clean_research = _research_dir(clean_root)
    for name in ("annual.csv", "comparison.csv", "regime.csv", "summary.csv", "underperformance_periods.csv"):
        (clean_research / name).write_bytes((original_research / name).read_bytes())
    clean_digest = audit.sha256_file(clean)
    original_digest = audit.sha256_file(original)
    manifest_sha = _write_json(
        clean_research / "manifest.json",
        {
            "sanitization": {"strategy_executed": False},
            "integration": {"database_path": "research.sqlite"},
        },
    )
    verification_sha = _write_json(
        clean_research / "verification.json",
        {"status": "pass", "checks": [{"check_id": "sanitize:delta", "status": "pass"}]},
    )
    _write_json(
        clean_root / "staging.json",
        {
            "schema_version": 3,
            "status": "staged",
            "sanitized": True,
            "database": {
                "path": "research.sqlite",
                "sha256": clean_digest,
                "bytes": clean.stat().st_size,
            },
            "manifest": {
                "path": "research/manifest.json",
                "sha256": manifest_sha,
            },
            "verification": {
                "path": "research/verification.json",
                "sha256": verification_sha,
            },
            "sanitization": {
                "status": "verified",
                "strategy_executed": False,
                "residue_count": 0,
                "source_staging": str(original_root),
                "source_database_sha256": original_digest,
                "clean_database_sha256": clean_digest,
                "removed_numeric_count": 1,
                "removed_null_count": 0,
            },
        },
    )
    result = audit.verify_sanitized_candidate(
        clean,
        original,
        clean_root=clean_root,
        original_root=original_root,
        catalog_db=tmp_path / "missing-catalog.sqlite",
        cache_roots=[],
        expected_cases=1,
        expected_indicator_rows=0,
        expected_indicator_links=0,
        expected_sma_numeric=1,
        expected_sma_null=0,
        verify_replay=False,
        verify_sources=False,
    )
    assert result.status == "pass", result.to_dict()
    assert result.comparison is not None
    assert result.comparison.removals_numeric == 1


def _schema_cookie_db(path: Path, *, schema_version: int) -> Path:
    connection = _connect(path)
    connection.executescript(
        """
        PRAGMA user_version=3;
        CREATE TABLE decisions(
            case_pk INTEGER NOT NULL,
            decision_id INTEGER NOT NULL,
            timestamp TEXT NOT NULL,
            decision_type TEXT NOT NULL,
            reason TEXT,
            target_exposure REAL,
            details_json TEXT NOT NULL,
            PRIMARY KEY(case_pk, decision_id)
        ) WITHOUT ROWID;
        CREATE INDEX decisions_case_time ON decisions(case_pk, timestamp);
        """
    )
    connection.execute(f"PRAGMA schema_version = {int(schema_version)}")
    connection.commit()
    connection.close()
    return path


def _read_pragma(path: Path, name: str) -> int:
    connection = _connect(path)
    try:
        return int(connection.execute(f"PRAGMA {name}").fetchone()[0])
    finally:
        connection.close()


def test_transaction_check_compares_logical_schema_not_cookie(
    tmp_path: Path,
) -> None:
    original = _schema_cookie_db(tmp_path / "original.sqlite", schema_version=18)
    clean = _schema_cookie_db(tmp_path / "clean.sqlite", schema_version=1)
    clean_root = tmp_path / "clean-root"
    clean_root.mkdir()
    assert _read_pragma(original, "schema_version") == 18
    assert _read_pragma(clean, "schema_version") == 1
    assert _read_pragma(original, "user_version") == _read_pragma(
        clean, "user_version"
    )

    def run_check() -> list[str]:
        result = audit.AuditResult(
            clean_database=str(clean), original_database=str(original)
        )
        digest = audit.sha256_file(original)
        audit._check_db_transaction(
            result,
            original_db=original,
            clean_db=clean,
            original_sha_before=digest,
            original_sha_after=digest,
            clean_root=clean_root,
        )
        return [check.status for check in result.checks]

    # The backup API resets SQLite's internal schema cookie; identical logical
    # DDL and user_version must still pass.
    assert run_check() == ["pass"]

    connection = _connect(clean)
    connection.execute("CREATE TABLE extra_schema(x INTEGER)")
    connection.commit()
    connection.close()
    assert run_check() == ["fail"]


def test_path_alias_scan_separates_provenance_from_active(tmp_path: Path) -> None:
    original = tmp_path / ".20261201-0002.native-staging"
    clean = tmp_path / ".20261201-0002.native-sanitized-staging"
    original.mkdir()
    clean.mkdir()
    staging = clean / "staging.json"
    _write_json(
        staging,
        {
            "database": {"path": "research.sqlite"},
            "sanitization": {"source_staging": str(original)},
        },
    )
    scan = audit.scan_path_aliases([staging], original_roots=[original])
    assert scan.active_aliases == 0
    assert any(item["classification"] == "read_only_provenance" for item in scan.aliases)

    _write_json(
        staging,
        {
            "database": {"path": str(original / "research.sqlite")},
            "sanitization": {"source_staging": str(original)},
        },
    )
    scan = audit.scan_path_aliases([staging], original_roots=[original])
    assert scan.active_aliases == 1
    assert any(item["classification"] == "active_stale_alias" for item in scan.aliases)


def test_prior_staging_is_read_only_artifact() -> None:
    original = Path("D:/runs/.20261201-0002.native-staging")
    clean = Path("D:/runs/.20261201-0002.native-sanitized-staging")
    classification = audit._classify_prior_staging(original, clean)
    assert classification["role"] == "read_only_source_artifact"
    assert classification["selectable"] is False
    assert classification["active"] is False
    assert classification["same_as_clean"] is False
    same = audit._classify_prior_staging(original, original)
    assert same["same_as_clean"] is True


def test_catalog_registration_of_prior_staging_fails(tmp_path: Path) -> None:
    original = tmp_path / ".20261201-0002.native-staging"
    original.mkdir()
    (original / "research.sqlite").write_bytes(b"")
    catalog = tmp_path / "catalog.sqlite"
    connection = _connect(catalog)
    connection.executescript(
        """
        CREATE TABLE runs(
            run_pk INTEGER PRIMARY KEY, run_key TEXT, status TEXT, archive_path TEXT
        );
        CREATE TABLE artifacts(
            run_pk INTEGER, artifact_path TEXT
        );
        """
    )
    connection.execute(
        "INSERT INTO runs VALUES (1, 'gold_trend_research/r01/20261201-0002', 'staging', ?)",
        (str((original / "research.sqlite").resolve()),),
    )
    connection.execute("INSERT INTO artifacts VALUES (1, 'research.sqlite')")
    connection.commit()
    connection.close()
    result = audit.AuditResult(clean_database="clean", original_database="original")
    audit._check_catalog(
        result,
        catalog_db=catalog,
        original_root=original,
        original_run_key="gold_trend_research/r01/20261201-0002",
    )
    assert [check.status for check in result.checks] == ["fail", "fail"]


def test_cache_discovery_marks_artifacts_read_only(tmp_path: Path) -> None:
    root = tmp_path / "cache"
    root.mkdir()
    (root / "sma_cache.csv").write_text("date,sma105\n2020-01-02,1.0\n", encoding="utf-8")
    (root / "plain.csv").write_text("date,close\n2020-01-02,1.0\n", encoding="utf-8")
    (root / "computed.csv").write_text(
        "date,computed_sma105\n2020-01-02,1.0\n", encoding="utf-8"
    )
    (root / "metadata.csv").write_text(
        "date,sma_days\n2020-01-02,105\n", encoding="utf-8"
    )
    (root / "values.json").write_text('{"nested":{"SMA_105":2.0}}', encoding="utf-8")
    (root / "method.json").write_text(
        '{"indicator_name":"sma105","sma_days":105}', encoding="utf-8"
    )
    findings = audit.discover_sma_caches([root], active_roots=[root])
    kinds = {item["kind"] for item in findings}
    assert kinds == {"csv_sma_value_column", "json_sma_values"}
    names = {Path(item["path"]).name for item in findings}
    assert "computed.csv" in names
    assert "metadata.csv" not in names
    assert all(item["read_only"] is True for item in findings)
    assert all(item["selectable"] is False for item in findings)
    assert all(item["active"] is True for item in findings)


def test_report_budget_is_enforced() -> None:
    result = audit.AuditResult(clean_database="clean", original_database="original")
    for index in range(80):
        result.add(
            f"check:{index}",
            "pass",
            {"expected": index},
            {"samples": [{"row": str(item), "path": "$.sma105"} for item in range(20)]},
            "bounded evidence " * 20,
        )
    payload = result.to_dict()
    serialized = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    assert len(serialized) <= audit.MAX_REPORT_BYTES
    assert audit._payload_rows(payload) <= audit.MAX_REPORT_ROWS
