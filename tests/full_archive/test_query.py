"""Contract tests for the bounded read-only FULL run query utility."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from backtest_lab.full_archive.query import (
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_ROWS,
    QueryEngine,
    QueryError,
    QueryLimitError,
    QuerySecurityError,
    QueryTimeout,
    format_error,
    main,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _create_db(path: Path, statement: str = "CREATE TABLE t(x)") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute(statement)
        connection.commit()
    finally:
        connection.close()
    return path


def _try_symlink(source: Path, link: Path, *, directory: bool = False) -> None:
    try:
        os.symlink(source, link, target_is_directory=directory)
        return
    except (OSError, NotImplementedError):
        pass
    if directory and os.name == "nt":
        # Directory junctions do not require the Windows symlink privilege.
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(source)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        is_junction = getattr(os.path, "isjunction", None)
        if result.returncode == 0 and is_junction is not None and is_junction(link):
            return
    pytest.skip("symlinks are not available on this host")


@pytest.fixture()
def archive(tmp_path: Path) -> tuple[Path, Path]:
    root = (
        tmp_path
        / "runs"
        / "gold_trend_research"
        / "r01"
        / "20261129-0005"
    )
    root.mkdir(parents=True)
    db = root / "research.sqlite"
    connection = sqlite3.connect(db)
    try:
        connection.executescript(
            """
            CREATE TABLE run_metadata (
                key TEXT PRIMARY KEY,
                value_json TEXT NOT NULL
            );
            CREATE TABLE case_catalog (
                case_id TEXT PRIMARY KEY,
                strategy_id TEXT NOT NULL,
                revision TEXT NOT NULL,
                label TEXT,
                start_date TEXT,
                end_date TEXT
            );
            CREATE TABLE performance_metrics (
                case_id TEXT PRIMARY KEY,
                total_return REAL,
                cagr REAL,
                max_drawdown REAL
            );
            CREATE TABLE source_performance_summary (
                case_id TEXT,
                metric TEXT,
                value TEXT
            );
            CREATE TABLE wide_rows (
                id INTEGER PRIMARY KEY,
                payload TEXT
            );
            CREATE TABLE unicode_rows (
                id INTEGER PRIMARY KEY,
                payload TEXT
            );
            CREATE TABLE blobs (
                id INTEGER PRIMARY KEY,
                payload BLOB
            );
            """
        )
        connection.execute(
            "INSERT INTO run_metadata(key, value_json) VALUES (?, ?)",
            ("run_id", '"20261129-0005"'),
        )
        connection.executemany(
            "INSERT INTO case_catalog VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("case-a", "gold_trend", "r01", "A", "2010-01-01", "2015-12-31"),
                ("case-b", "gold_trend", "r01", "B", "2010-01-01", "2015-12-31"),
                ("case-c", "gold_trend", "r01", "C", "2010-01-01", "2015-12-31"),
            ],
        )
        connection.executemany(
            "INSERT INTO performance_metrics VALUES (?, ?, ?, ?)",
            [
                ("case-a", 0.10, 0.02, -0.20),
                ("case-b", 0.20, 0.08, -0.15),
                ("case-c", 0.30, 0.12, -0.10),
            ],
        )
        connection.executemany(
            "INSERT INTO source_performance_summary VALUES (?, ?, ?)",
            [
                ("case-a", "cagr", "0.02"),
                ("case-b", "cagr", "0.08"),
            ],
        )
        connection.executemany(
            "INSERT INTO wide_rows VALUES (?, ?)",
            [(index, f"row-{index:03d}") for index in range(1, 151)],
        )
        connection.execute(
            "INSERT INTO blobs VALUES (?, ?)",
            (1, b"\x00\x01SECRET-BLOB-CONTENT"),
        )
        connection.commit()
    finally:
        connection.close()
    return root, db


def _file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_select_returns_typed_rows_and_metadata(archive):
    root, db = archive
    engine = QueryEngine([root])
    result = engine.run(
        db,
        "SELECT case_id, total_return FROM performance_metrics "
        "WHERE cagr > :floor ORDER BY case_id",
        params={"floor": 0.06},
        compute_total=True,
    )

    assert result.returned_rows == 2
    assert result.total == 2
    assert result.truncated is False
    assert result.truncation_reasons == ()
    assert result.byte_size == len(result.text.encode("utf-8"))
    assert result.byte_size <= DEFAULT_MAX_BYTES

    document = result.to_dict()
    assert document["returned_rows"] == 2
    assert document["total"] == 2
    assert document["truncated"] is False
    assert document["truncation_reasons"] == []
    assert document["limits"]["max_rows"] == DEFAULT_MAX_ROWS
    assert document["limits"]["max_bytes"] == DEFAULT_MAX_BYTES
    assert document["bytes"] == result.byte_size
    assert isinstance(document["rows"][0][1], float)


def test_cte_select_is_allowed(archive):
    root, db = archive
    engine = QueryEngine([root])
    result = engine.run(
        db,
        "WITH ranked AS ("
        "  SELECT case_id, cagr FROM performance_metrics"
        ") SELECT case_id FROM ranked WHERE cagr >= 0.08 ORDER BY case_id",
    )
    assert [row[0] for row in result.rows] == ["case-b", "case-c"]


def test_semicolon_inside_string_is_not_a_second_statement(archive):
    root, db = archive
    result = QueryEngine([root]).run(db, "SELECT 'a;b' AS value")
    assert result.rows == (("a;b",),)


def test_sqlite_master_is_readable(archive):
    root, db = archive
    result = QueryEngine([root]).run(
        db,
        "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name",
    )
    names = {row[0] for row in result.rows}
    assert {"case_catalog", "performance_metrics"} <= names


def test_row_cap_reports_truncation_and_unknown_total(archive):
    root, db = archive
    assert DEFAULT_MAX_ROWS == 5
    result = QueryEngine([root]).run(
        db, "SELECT id FROM wide_rows ORDER BY id"
    )
    assert result.returned_rows == DEFAULT_MAX_ROWS
    assert result.truncated is True
    assert result.truncation_reasons == ("rows",)
    assert result.total is None
    assert result.to_dict()["total"] is None


def test_compute_total_for_truncated_result(archive):
    root, db = archive
    result = QueryEngine([root]).run(
        db,
        "SELECT id FROM wide_rows WHERE id > :floor ORDER BY id",
        params={"floor": 0},
        compute_total=True,
    )
    assert result.returned_rows == DEFAULT_MAX_ROWS
    assert result.truncated is True
    assert result.total == 150


def test_row_cap_is_inclusive_and_complete_at_limit(archive):
    root, db = archive
    result = QueryEngine([root], max_rows=100).run(
        db, "SELECT id FROM wide_rows WHERE id <= 100 ORDER BY id"
    )
    assert result.returned_rows == 100
    assert result.truncated is False
    assert result.total == 100


def test_unicode_bytes_are_capped(archive):
    root, db = archive
    connection = sqlite3.connect(db)
    try:
        connection.executemany(
            "INSERT INTO unicode_rows(payload) VALUES (?)",
            [("\uac00" * 900 + "\U0001f600",) for _ in range(20)],
        )
        connection.commit()
    finally:
        connection.close()

    result = QueryEngine([root]).run(
        db, "SELECT payload FROM unicode_rows ORDER BY id"
    )
    assert result.byte_size <= DEFAULT_MAX_BYTES
    assert result.byte_size == len(result.text.encode("utf-8"))
    assert result.truncated is True
    document = json.loads(result.text)
    assert document["truncated"]
    for row in document["rows"]:
        assert len(row[0]) <= 1000


def test_large_cell_is_truncated_with_indicator(archive):
    root, db = archive
    connection = sqlite3.connect(db)
    try:
        connection.execute(
            "INSERT INTO unicode_rows(payload) VALUES (?)",
            ("x" * 5000,),
        )
        connection.commit()
    finally:
        connection.close()

    result = QueryEngine([root]).run(
        db, "SELECT payload FROM unicode_rows ORDER BY id"
    )
    assert result.byte_size <= DEFAULT_MAX_BYTES
    assert "cells" in result.truncation_reasons
    document = json.loads(result.text)
    assert "\u2026" in document["rows"][0][0]


def test_small_byte_cap_bounds_metadata(archive):
    root, db = archive
    engine = QueryEngine([root], max_bytes=300)
    result = engine.run(
        db,
        'SELECT 1 AS "' + "N" * 4000 + '"',
    )
    assert result.byte_size <= 300
    document = json.loads(result.text)
    assert document["bytes"] == result.byte_size
    assert document["truncated"]


def test_limits_are_clamped_to_contract_maximum(archive):
    root, _ = archive
    engine = QueryEngine(
        [root],
        max_rows=5000,
        max_bytes=1_000_000,
        timeout_seconds=300.0,
    )
    assert engine.limits.max_rows == 100
    assert engine.limits.max_bytes == 10_000
    assert engine.limits.timeout_seconds == 30.0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_rows": 0},
        {"max_bytes": 0},
        {"timeout_seconds": 0},
        {"timeout_seconds": -1},
    ],
)
def test_invalid_limits_are_rejected(archive, kwargs):
    root, _ = archive
    with pytest.raises(ValueError):
        QueryEngine([root], **kwargs)


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO case_catalog(case_id, strategy_id, revision) "
        "VALUES ('evil', 'x', 'r01')",
        "UPDATE case_catalog SET label = 'evil'",
        "DELETE FROM case_catalog",
        "CREATE TABLE evil(x)",
        "DROP TABLE case_catalog",
        "ALTER TABLE case_catalog ADD COLUMN evil TEXT",
        "REPLACE INTO case_catalog(case_id, strategy_id, revision) "
        "VALUES ('evil', 'x', 'r01')",
    ],
)
def test_write_statements_are_rejected(archive, sql):
    root, db = archive
    before = _file_hash(db)
    with pytest.raises(QuerySecurityError):
        QueryEngine([root]).run(db, sql)
    assert _file_hash(db) == before


@pytest.mark.parametrize(
    "sql",
    [
        "ATTACH DATABASE ':memory:' AS extra",
        "DETACH DATABASE main",
        "PRAGMA writable_schema = ON",
        "PRAGMA journal_mode = WAL",
        "PRAGMA table_info(case_catalog)",
        "VACUUM",
        "REINDEX",
        "ANALYZE",
        "BEGIN",
        "SAVEPOINT s1",
    ],
)
def test_unsafe_or_non_select_statements_are_rejected(archive, sql):
    root, db = archive
    before = _file_hash(db)
    with pytest.raises(QuerySecurityError):
        QueryEngine([root]).run(db, sql)
    assert _file_hash(db) == before


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT load_extension('evil')",
        "SELECT readfile('secret.txt')",
        "SELECT writefile('leak.txt', 'x')",
        "SELECT fts3_tokenizer('simple')",
    ],
)
def test_dangerous_functions_are_rejected(archive, sql):
    root, db = archive
    with pytest.raises(QuerySecurityError):
        QueryEngine([root]).run(db, sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM pragma_table_info('case_catalog')",
        "SELECT * FROM sqlite_dbpage",
    ],
)
def test_pragma_and_raw_page_virtual_tables_are_rejected(archive, sql):
    root, db = archive
    with pytest.raises(QueryError):
        QueryEngine([root]).run(db, sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1; SELECT 2",
        "SELECT 1; DROP TABLE case_catalog",
        "SELECT 1;\nDELETE FROM case_catalog",
    ],
)
def test_multiple_statements_are_rejected(archive, sql):
    root, db = archive
    before = _file_hash(db)
    with pytest.raises(QuerySecurityError):
        QueryEngine([root]).run(db, sql)
    assert _file_hash(db) == before


@pytest.mark.parametrize(
    "sql",
    [
        "WITH x AS (SELECT 1) DELETE FROM case_catalog",
        "WITH x AS (SELECT 1) INSERT INTO case_catalog(case_id) SELECT 1",
        "WITH x AS (SELECT 1) UPDATE case_catalog SET label = 'x'",
    ],
)
def test_cte_dml_is_rejected_by_authorizer(archive, sql):
    root, db = archive
    before = _file_hash(db)
    with pytest.raises(QuerySecurityError):
        QueryEngine([root]).run(db, sql)
    assert _file_hash(db) == before


def test_blob_values_never_render_raw_bytes(archive):
    root, db = archive
    result = QueryEngine([root]).run(db, "SELECT payload FROM blobs")
    assert "SECRET" not in result.text
    assert result.rows[0][0].startswith("<blob:")
    assert "bytes>" in result.rows[0][0]


def test_recursive_cte_times_out(archive):
    root, db = archive
    engine = QueryEngine([root], timeout_seconds=0.2)
    with pytest.raises(QueryTimeout):
        engine.run(
            db,
            "WITH RECURSIVE counter(x) AS ("
            "  SELECT 1 UNION ALL SELECT x + 1 FROM counter"
            ") SELECT count(*) FROM counter",
        )


def test_sql_length_limit_is_enforced(archive):
    root, db = archive
    with pytest.raises(QueryLimitError):
        QueryEngine([root]).run(db, "SELECT 1 " + "x" * 100_000)


def test_error_output_is_bounded(archive):
    root, db = archive
    engine = QueryEngine([root], max_bytes=300)
    with pytest.raises(QueryError) as excinfo:
        engine.run(db, "SELECT * FROM " + "missing_table_" + "z" * 200)
    text = format_error(excinfo.value, engine.limits)
    assert len(text.encode("utf-8")) <= 300
    document = json.loads(text)
    assert document["error"]["type"] == "error"
    assert "missing_table_" in document["error"]["message"]


def test_database_outside_allowed_root_is_rejected(tmp_path):
    root = tmp_path / "runs" / "run"
    root.mkdir(parents=True)
    outside = _create_db(tmp_path / "outside" / "x.sqlite")
    with pytest.raises(QuerySecurityError):
        QueryEngine([root]).run(outside, "SELECT 1")


def test_dotdot_path_escape_is_rejected(archive, tmp_path):
    root, _ = archive
    outside = _create_db(tmp_path / "outside" / "x.sqlite")
    escaped = root / ".." / ".." / ".." / ".." / "outside" / "x.sqlite"
    assert escaped.resolve() == outside.resolve()
    with pytest.raises(QuerySecurityError):
        QueryEngine([root]).run(escaped, "SELECT 1")


def test_missing_database_is_not_created(archive):
    root, _ = archive
    missing = root / "does-not-exist.sqlite"
    with pytest.raises(QueryError):
        QueryEngine([root]).run(missing, "SELECT 1")
    assert not missing.exists()


def test_database_path_must_be_a_regular_file(archive):
    root, _ = archive
    with pytest.raises(QueryError):
        QueryEngine([root]).run(root, "SELECT 1")


def test_symlinked_database_is_rejected(archive, tmp_path):
    root, db = archive
    link = root / "alias.sqlite"
    _try_symlink(db, link, directory=False)
    with pytest.raises(QuerySecurityError):
        QueryEngine([root]).run(link, "SELECT 1")


def test_symlinked_directory_is_rejected(archive, tmp_path):
    root, _ = archive
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    outside_db = _create_db(outside_dir / "x.sqlite")
    link = root / "linked-dir"
    _try_symlink(outside_dir, link, directory=True)
    with pytest.raises(QuerySecurityError):
        QueryEngine([root]).run(link / outside_db.name, "SELECT 1")


def test_symlinked_root_is_rejected(tmp_path):
    real_root = tmp_path / "real_runs"
    real_root.mkdir()
    link_root = tmp_path / "linked_runs"
    _try_symlink(real_root, link_root, directory=True)
    with pytest.raises(QuerySecurityError):
        QueryEngine([link_root])


def test_read_only_queries_do_not_modify_database(archive):
    root, db = archive
    before = _file_hash(db)
    engine = QueryEngine([root])
    engine.run(db, "SELECT count(*) FROM wide_rows")
    engine.run(db, "SELECT * FROM case_catalog ORDER BY case_id")
    assert _file_hash(db) == before


def test_cli_select_outputs_bounded_json(archive, capsys):
    root, db = archive
    code = main(
        [
            "--db",
            str(db),
            "--root",
            str(root),
            "--sql",
            "SELECT case_id FROM case_catalog ORDER BY case_id",
            "--max-rows",
            "2",
        ]
    )
    captured = capsys.readouterr()
    assert code == 0
    assert len(captured.out.encode("utf-8")) <= DEFAULT_MAX_BYTES
    document = json.loads(captured.out)
    assert document["returned_rows"] == 2
    assert document["truncated"] is True
    assert document["truncation_reasons"] == ["rows"]
    assert document["total"] is None


def test_cli_tables(archive, capsys):
    root, db = archive
    code = main(["--db", str(db), "--root", str(root), "--tables"])
    captured = capsys.readouterr()
    assert code == 0
    document = json.loads(captured.out)
    names = {row[0] for row in document["rows"]}
    assert {"case_catalog", "performance_metrics"} <= names


def test_cli_sql_file_and_typed_param(archive, tmp_path, capsys):
    root, db = archive
    sql_file = tmp_path / "query.sql"
    sql_file.write_text(
        "SELECT case_id FROM case_catalog WHERE case_id = :cid",
        encoding="utf-8",
    )
    code = main(
        [
            "--db",
            str(db),
            "--root",
            str(root),
            "--sql-file",
            str(sql_file),
            "--param",
            "cid=case-b",
        ]
    )
    captured = capsys.readouterr()
    assert code == 0
    document = json.loads(captured.out)
    assert document["rows"] == [["case-b"]]


def test_cli_error_is_bounded_json(archive, capsys):
    root, db = archive
    code = main(
        [
            "--db",
            str(db),
            "--root",
            str(root),
            "--sql",
            "SELECT * FROM no_such_table",
            "--max-bytes",
            "300",
        ]
    )
    captured = capsys.readouterr()
    assert code == 1
    assert len(captured.err.encode("utf-8")) <= 300
    document = json.loads(captured.err)
    assert document["error"]["type"] == "error"


def test_cli_rejects_multiple_statements(archive, capsys):
    root, db = archive
    code = main(
        [
            "--db",
            str(db),
            "--root",
            str(root),
            "--sql",
            "SELECT 1; DROP TABLE case_catalog",
        ]
    )
    captured = capsys.readouterr()
    assert code == 1
    assert json.loads(captured.err)["error"]["type"] == "security"


def _create_active_run(
    root: Path,
    name: str,
    *,
    execution_status: str = "completed",
    details_json: list[str] | None = None,
    staging: str | None = None,
    sanitized: bool | None = None,
) -> Path:
    directory = root / "gold_trend_research" / "r01" / name
    directory.mkdir(parents=True, exist_ok=True)
    db = directory / "research.sqlite"
    connection = sqlite3.connect(db)
    try:
        connection.executescript(
            """
            CREATE TABLE run_metadata (
                key TEXT PRIMARY KEY,
                value_json TEXT NOT NULL
            );
            CREATE TABLE cases (
                case_pk INTEGER PRIMARY KEY,
                case_id TEXT NOT NULL UNIQUE,
                metrics_json TEXT NOT NULL DEFAULT '{}',
                parameters_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE case_state (
                case_pk INTEGER NOT NULL,
                timestamp TEXT NOT NULL,
                nav REAL NOT NULL,
                PRIMARY KEY (case_pk, timestamp)
            );
            CREATE TABLE decisions (
                case_pk INTEGER NOT NULL,
                decision_id INTEGER NOT NULL,
                timestamp TEXT NOT NULL,
                decision_type TEXT NOT NULL,
                reason TEXT,
                target_exposure REAL,
                details_json TEXT NOT NULL DEFAULT '{}'
            );
            """
        )
        connection.execute("PRAGMA user_version = 3")
        connection.executemany(
            "INSERT INTO run_metadata(key, value_json) VALUES (?, ?)",
            (
                ("execution_status", json.dumps(execution_status)),
                ("contract_version", json.dumps("2.1")),
            ),
        )
        connection.execute(
            "INSERT INTO cases(case_pk, case_id) VALUES (1, 'CASE')"
        )
        rows = details_json or ['{"signal_date": "2020-01-02", "direction": 1}']
        connection.executemany(
            "INSERT INTO decisions VALUES (1, ?, '2020-01-03', 'signal_entry', "
            "NULL, 1.0, ?)",
            [(index + 1, text) for index, text in enumerate(rows)],
        )
        connection.commit()
    finally:
        connection.close()
    if staging is not None:
        marker = {
            "status": staging,
            "database": {"sha256": _file_hash(db), "bytes": db.stat().st_size},
        }
        if sanitized is not None:
            marker["sanitized"] = True
            marker["sanitization"] = {
                "status": "verified" if sanitized else "pending",
                "strategy_executed": False,
                "clean_database_sha256": _file_hash(db),
                "source_database_sha256": "a" * 64,
                "source_staging": str(directory.with_name(".source.native-staging")),
            }
        (directory / "staging.json").write_text(
            json.dumps(marker), encoding="utf-8"
        )
    return db


def test_active_run_completed_status_is_queryable(tmp_path):
    root = tmp_path / "runs"
    db = _create_active_run(root, "20261201-0100")
    result = QueryEngine([root]).run(db, "SELECT case_id FROM cases")
    assert result.rows == (("CASE",),)


def test_active_run_failed_status_is_rejected(tmp_path):
    root = tmp_path / "runs"
    db = _create_active_run(root, "20261201-0101", execution_status="failed")
    with pytest.raises(QueryError, match="execution_status"):
        QueryEngine([root]).run(db, "SELECT case_id FROM cases")


def test_active_staging_with_stored_sma_is_rejected(tmp_path):
    root = tmp_path / "runs"
    db = _create_active_run(
        root,
        ".20261201-0102.native-staging",
        details_json=[
            '{"signal_date": "2020-01-02", "direction": 1, "sma105": 101.5}',
            '{"signal_date": "2020-01-03", "direction": 0, "sma105": null}',
            '{"signal_date": "2020-01-06", "direction": 1, '
            '"diagnostics": {"sma_105": 101.5, "keep": 2}}',
        ],
        staging="staged",
    )
    with pytest.raises(QueryError, match="computed SMA"):
        QueryEngine([root]).run(db, "SELECT case_id FROM cases")


def test_sanctioned_sanitized_staging_is_queryable(tmp_path):
    root = tmp_path / "runs"
    db = _create_active_run(
        root,
        ".20261201-0103.native-sanitized-staging",
        details_json=[
            '{"signal_date": "2020-01-02", "direction": 1, '
            '"sma105": "sha256-fingerprint", "signal_dates": {"sma105": '
            '"identity"}}'
        ],
        staging="staged",
        sanitized=True,
    )
    result = QueryEngine([root]).run(db, "SELECT details_json FROM decisions")
    assert json.loads(result.rows[0][0])["direction"] == 1


def test_clean_but_unsanctioned_staging_is_rejected(tmp_path):
    root = tmp_path / "runs"
    db = _create_active_run(root, ".20261201-0105.native-staging", staging="staged")
    with pytest.raises(QueryError, match="approved sanitized candidate"):
        QueryEngine([root]).run(db, "SELECT case_id FROM cases")


def test_stale_staging_hash_is_rejected(tmp_path):
    root = tmp_path / "runs"
    db = _create_active_run(root, ".20261201-0104.native-staging", staging="staged")
    marker_path = db.parent / "staging.json"
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    marker["database"]["sha256"] = "0" * 64
    marker_path.write_text(json.dumps(marker), encoding="utf-8")
    with pytest.raises(QueryError, match="stale"):
        QueryEngine([root]).run(db, "SELECT case_id FROM cases")


def test_legacy_blocked_archive_remains_explicitly_readable(tmp_path):
    root = tmp_path / "runs"
    directory = root / "gold_trend_research" / "r01" / "20261129-0007"
    directory.mkdir(parents=True)
    db = directory / "research.sqlite"
    connection = sqlite3.connect(db)
    try:
        connection.executescript(
            """
            CREATE TABLE run_metadata (
                key TEXT PRIMARY KEY,
                value_json TEXT NOT NULL
            );
            CREATE TABLE case_catalog (case_id TEXT PRIMARY KEY);
            """
        )
        connection.execute("PRAGMA user_version = 1")
        connection.execute(
            "INSERT INTO run_metadata VALUES ('status', '\"blocked\"')"
        )
        connection.execute("INSERT INTO case_catalog VALUES ('LEGACY')")
        connection.commit()
    finally:
        connection.close()
    result = QueryEngine([root]).run(db, "SELECT case_id FROM case_catalog")
    assert result.rows == (("LEGACY",),)


def test_cli_module_entrypoint(archive):
    root, db = archive
    environment = os.environ.copy()
    existing = environment.get("PYTHONPATH")
    source_path = str(REPO_ROOT / "src")
    environment["PYTHONPATH"] = (
        source_path
        if not existing
        else source_path + os.pathsep + existing
    )
    process = subprocess.run(
        [
            sys.executable,
            "-m",
            "backtest_lab.full_archive.query",
            "--db",
            str(db),
            "--root",
            str(root),
            "--sql",
            "SELECT 1 AS ok",
        ],
        cwd=str(REPO_ROOT),
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert process.returncode == 0, process.stderr[-500:]
    document = json.loads(process.stdout)
    assert document["rows"] == [[1]]
    assert len(process.stdout.encode("utf-8")) <= DEFAULT_MAX_BYTES
