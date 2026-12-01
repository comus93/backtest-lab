"""Contract tests for the bounded read-only research CSV query utility."""

from __future__ import annotations

import csv
import hashlib
import inspect
import json
import os
import subprocess
from pathlib import Path

import pytest

from backtest_lab.full_archive import research_query
from backtest_lab.full_archive.query import QueryLimits, format_error
from backtest_lab.full_archive.research_query import (
    CSV_TABLE,
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_ROWS,
    DEFAULT_TIMEOUT_SECONDS,
    CsvConversion,
    LiteQueryEngine,
    QueryError,
    QueryLimitError,
    QuerySecurityError,
    QueryTimeout,
    ResearchQueryEngine,
    convert_csv_to_sqlite,
    main,
    query_lite_csv,
    query_research_csv,
)

REGIME_HEADER = (
    "case_id",
    "regime_id",
    "rule_id",
    "n_observations",
    "start_date",
    "end_date",
    "asset_return",
    "strategy_return",
    "benchmark_return",
    "relative_return",
    "avg_exposure",
)


def _write_csv(
    path: Path,
    header,
    rows,
    *,
    encoding: str = "utf-8",
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding=encoding, newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)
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
def workspace(tmp_path: Path) -> dict[str, Path]:
    root = (
        tmp_path
        / "runs"
        / "gold_trend_research"
        / "r01"
        / "20261129-0005"
    )
    research = root / "research"
    research.mkdir(parents=True)

    regime_rows = []
    for index in range(1, 13):
        regime_rows.append(
            [
                "case-a" if index % 2 else "case-b",
                f"regime-{index:02d}",
                "R1" if index <= 3 else "R2",
                "10",
                "2020-01-01",
                "2020-12-31",
                "0.01",
                "0.02",
                "0.03",
                f"{index / 100:.2f}",
                "0.50",
            ]
        )
    regime = _write_csv(research / "regime.csv", REGIME_HEADER, regime_rows)

    unicode_csv = _write_csv(
        research / "unicode.csv",
        ("case_id", "label", "note"),
        [
            ("case-1", "금 현금 흐름", "한글 설명 " + "가" * 20),
            ("case-2", "📈 상승", "emoji"),
            ("case-3", "日本語", "multi-byte"),
        ],
    )

    wide = _write_csv(
        research / "wide.csv",
        ("id", "value"),
        [(str(index), f"row-{index:03d}") for index in range(1, 151)],
    )

    oversize = _write_csv(
        research / "oversize.csv",
        ("id", "payload"),
        [("1", "x" * 5_000), ("2", "short")],
    )

    five = _write_csv(
        research / "five.csv",
        ("id",),
        [(str(index),) for index in range(1, 6)],
    )

    header_only = _write_csv(research / "header_only.csv", ("case_id", "value"), [])

    empty = research / "empty.csv"
    empty.write_bytes(b"")

    malformed = _write_csv(
        research / "malformed.csv", ("a", "b"), [("1", "2", "3")]
    )

    duplicate = _write_csv(research / "duplicate.csv", ("a", "a"), [("1", "2")])

    bom = _write_csv(
        research / "bom.csv",
        ("case_id", "label"),
        [("case-1", "금")],
        encoding="utf-8-sig",
    )

    nulls = _write_csv(
        research / "nulls.csv",
        ("id", "flag", "note"),
        [("1", "true", ""), ("2", "false", "x"), ("3", "TRUE", "")],
    )

    latin1 = research / "latin1.csv"
    latin1.write_bytes(b"a,b\n\xff,2\n")

    return {
        "root": root,
        "research": research,
        "regime": regime,
        "unicode": unicode_csv,
        "wide": wide,
        "oversize": oversize,
        "five": five,
        "header_only": header_only,
        "empty": empty,
        "malformed": malformed,
        "duplicate": duplicate,
        "bom": bom,
        "nulls": nulls,
        "latin1": latin1,
    }


def test_research_engine_rejects_raw_csv_paths(workspace, tmp_path):
    raw = _write_csv(
        workspace["root"] / "input_prices.csv",
        ("timestamp", "close"),
        [(f"2020-01-{index:02d}", "100.5") for index in range(1, 11)],
    )
    engine = ResearchQueryEngine([workspace["root"]])
    with pytest.raises(QuerySecurityError):
        engine.query(raw)
    with pytest.raises(QuerySecurityError):
        query_research_csv(raw, allowed_roots=[workspace["root"]])


def test_lite_csv_is_converted_and_queried_through_sqlite(workspace):
    raw = _write_csv(
        workspace["root"] / "input_prices.csv",
        ("timestamp", "close", "symbol"),
        [
            ("2020-01-01", "100.5", "AAA"),
            ("2020-01-02", "101", "AAA"),
            ("", "not-a-number", "BBB"),
        ],
    )
    result = query_lite_csv(
        raw,
        f'SELECT "symbol", COUNT(*) AS n, SUM("close") AS total '
        f'FROM "{CSV_TABLE}" GROUP BY "symbol" ORDER BY "symbol"',
        allowed_roots=[workspace["root"]],
        max_rows=10,
    )
    assert result.returned_rows == 2
    assert result.rows[0][0] == "AAA"
    assert result.rows[0][1] == 2
    assert result.rows[0][2] == pytest.approx(201.5)
    assert result.rows[1][0] == "BBB"
    assert result.rows[1][1] == 1
    assert result.rows[1][2] == pytest.approx(0.0)
    assert result.byte_size <= DEFAULT_MAX_BYTES
    assert result.limits.max_rows == 10


def test_lite_conversion_defaults_to_five_rows_and_cleans_up(workspace):
    raw = _write_csv(
        workspace["root"] / "equity_curves.csv",
        ("timestamp", "equity"),
        [(f"2020-02-{index:02d}", str(index)) for index in range(1, 16)],
    )
    engine = LiteQueryEngine(raw, allowed_roots=[workspace["root"]])
    try:
        assert engine.columns == ("timestamp", "equity")
        assert engine.source_rows == 15
        assert engine.limits.max_rows == 5
        db_path = engine.conversion.db_path
        assert db_path.is_file()
        result = engine.query(f'SELECT * FROM "{CSV_TABLE}"')
        assert result.returned_rows == 5
        assert result.truncated is True
        assert "rows" in result.truncation_reasons
        with pytest.raises(QuerySecurityError):
            engine.query(f'INSERT INTO "{CSV_TABLE}" VALUES ("x", 1)')
    finally:
        engine.close()
    assert not db_path.exists()


def test_convert_csv_reports_metadata_not_rows(workspace, tmp_path):
    raw = _write_csv(
        workspace["root"] / "fills.csv",
        ("timestamp", "side", "quantity"),
        [("2020-01-02", "buy", "10"), ("2020-01-03", "sell", "4")],
    )
    destination = tmp_path / "work" / "analysis.sqlite"
    conversion = convert_csv_to_sqlite(
        raw, destination, allowed_roots=[workspace["root"]]
    )
    assert isinstance(conversion, CsvConversion)
    assert conversion.table == CSV_TABLE
    assert conversion.columns == ("timestamp", "side", "quantity")
    assert conversion.source_rows == 2
    assert conversion.db_path.is_file()
    with pytest.raises(QueryError):
        convert_csv_to_sqlite(
            raw, destination, allowed_roots=[workspace["root"]]
        )


def test_cli_sql_mode_uses_converted_sqlite(workspace, capsys):
    raw = _write_csv(
        workspace["root"] / "input_prices.csv",
        ("timestamp", "close"),
        [(f"2020-03-{index:02d}", str(index)) for index in range(1, 9)],
    )
    code = main(
        [
            "--file",
            str(raw),
            "--root",
            str(workspace["root"]),
            "--sql",
            f'SELECT COUNT(*) AS n, MIN("close") AS lo FROM "{CSV_TABLE}"',
        ]
    )
    captured = capsys.readouterr()
    assert code == 0
    document = json.loads(captured.out)
    assert document["returned_rows"] == 1
    assert document["rows"][0] == [8, 1.0]
    assert document["limits"]["max_rows"] == 5


def test_defaults_are_five_rows_and_report_truncation(workspace):
    engine = ResearchQueryEngine([workspace["root"]])
    result = engine.query(workspace["regime"])

    assert DEFAULT_MAX_ROWS == 5
    assert DEFAULT_MAX_BYTES == 10_000
    assert DEFAULT_TIMEOUT_SECONDS == 30.0
    assert engine.limits.max_rows == 5
    assert engine.limits.max_bytes == 10_000
    assert engine.limits.timeout_seconds == 30.0

    assert result.returned_rows == 5
    assert result.truncated is True
    assert "rows" in result.truncation_reasons
    assert result.total is None
    assert result.byte_size == len(result.text.encode("utf-8"))
    assert result.byte_size <= DEFAULT_MAX_BYTES

    document = result.to_dict()
    assert document["returned_rows"] == 5
    assert document["truncated"] is True
    assert document["total"] is None
    assert document["limits"]["max_rows"] == 5
    assert document["limits"]["max_bytes"] == 10_000
    assert document["limits"]["timeout_seconds"] == 30.0
    assert document["bytes"] == result.byte_size


def test_complete_result_has_known_total_and_requested_column_order(workspace):
    engine = ResearchQueryEngine([workspace["root"]], max_rows=10)
    result = engine.query(
        workspace["regime"],
        columns=("relative_return", "case_id"),
        filters={"rule_id": "R1"},
    )

    assert result.returned_rows == 3
    assert result.truncated is False
    assert result.truncation_reasons == ()
    assert result.total == 3
    assert result.columns == ("relative_return", "case_id")
    assert [row[0] for row in result.rows] == ["0.01", "0.02", "0.03"]
    assert [row[1] for row in result.rows] == ["case-a", "case-b", "case-a"]


def test_filters_support_or_values_and_numeric_scalars(workspace):
    engine = ResearchQueryEngine([workspace["root"]], max_rows=10)
    result = engine.query(
        workspace["regime"],
        columns=("case_id", "n_observations"),
        filters={"case_id": ["case-a"], "n_observations": 10},
    )

    assert result.returned_rows == 6
    assert result.truncated is False
    assert result.total == 6
    assert {row[0] for row in result.rows} == {"case-a"}
    assert {row[1] for row in result.rows} == {"10"}


def test_boolean_and_null_filter_semantics(workspace):
    engine = ResearchQueryEngine([workspace["root"]])
    result = engine.query(
        workspace["nulls"],
        columns=("id",),
        filters={"flag": True, "note": None},
    )

    assert result.rows == (("1",),)
    assert result.total == 1


def test_unicode_values_match_exactly(workspace):
    engine = ResearchQueryEngine([workspace["root"]])
    result = engine.query(
        workspace["unicode"],
        filters={"label": "금 현금 흐름"},
    )
    assert result.returned_rows == 1
    assert result.rows[0][0] == "case-1"
    assert "금 현금 흐름" in result.text


def test_multibyte_unicode_respects_byte_cap(workspace):
    engine = ResearchQueryEngine(
        [workspace["root"]], max_rows=100, max_bytes=300
    )
    result = engine.query(workspace["unicode"])

    assert result.byte_size <= 300
    assert len(result.text.encode("utf-8")) <= 300
    assert result.truncated is True
    document = result.to_dict()
    assert document["limits"]["max_bytes"] == 300
    assert document["bytes"] == result.byte_size


def test_oversize_cell_is_truncated_with_indicator(workspace):
    engine = ResearchQueryEngine([workspace["root"]])
    result = engine.query(workspace["oversize"])

    assert result.returned_rows == 2
    assert result.truncated is True
    assert "cells" in result.truncation_reasons
    assert result.total == 2
    cell = result.rows[0][1]
    assert len(cell) <= 1_001
    assert cell.endswith("\u2026")
    assert len(cell.encode("utf-8")) <= 1_004


def test_row_cap_is_inclusive_at_default(workspace):
    engine = ResearchQueryEngine([workspace["root"]])
    result = engine.query(workspace["five"])

    assert result.returned_rows == 5
    assert result.truncated is False
    assert result.total == 5


def test_row_cap_is_clamped_to_contract_maximum(workspace):
    engine = ResearchQueryEngine(
        [workspace["root"]],
        max_rows=10_000,
        max_bytes=1_000_000,
        timeout_seconds=1_000,
    )
    assert engine.limits.max_rows == 100
    assert engine.limits.max_bytes == 10_000
    assert engine.limits.timeout_seconds == 30.0

    result = engine.query(workspace["wide"])
    assert result.returned_rows == 100
    assert result.truncated is True
    assert result.total is None


@pytest.mark.parametrize(
    "kwargs, error",
    [
        ({"max_rows": 0}, ValueError),
        ({"max_rows": -1}, ValueError),
        ({"max_rows": "5"}, TypeError),
        ({"max_bytes": 0}, ValueError),
        ({"max_bytes": 255}, ValueError),
        ({"timeout_seconds": 0}, ValueError),
        ({"timeout_seconds": float("inf")}, ValueError),
    ],
)
def test_invalid_limits_are_rejected(workspace, kwargs, error):
    with pytest.raises(error):
        ResearchQueryEngine([workspace["root"]], **kwargs)


@pytest.mark.parametrize(
    "filters, error",
    [
        (["case_id"], QueryError),
        ({"missing": "case-a"}, QueryError),
        ({"case_id": lambda value: True}, QueryError),
        ({"case_id": {"case-a": 1}}, QueryError),
        ({"case_id": [["case-a"]]}, QueryError),
        ({"case_id": []}, QueryError),
        ({1: "case-a"}, QueryError),
        ({"case_id": object()}, QueryError),
        ({"case_id": "case-\x00a"}, QuerySecurityError),
    ],
)
def test_bad_filters_are_rejected(workspace, filters, error):
    engine = ResearchQueryEngine([workspace["root"]])
    with pytest.raises(error):
        engine.query(workspace["regime"], filters=filters)


def test_filter_metadata_bombs_are_rejected(workspace):
    engine = ResearchQueryEngine([workspace["root"]])
    too_many = {f"column-{index}": "x" for index in range(17)}
    with pytest.raises(QueryLimitError):
        engine.query(workspace["regime"], filters=too_many)
    with pytest.raises(QueryLimitError):
        engine.query(
            workspace["regime"], filters={"case_id": ["x"] * 65}
        )


@pytest.mark.parametrize(
    "columns, error",
    [
        ("case_id", QueryError),
        ((), QueryError),
        (("case_id", "missing"), QueryError),
        (("case_id", "case_id"), QueryError),
        ((1,), QueryError),
        (("case_id\x00",), QuerySecurityError),
    ],
)
def test_bad_columns_are_rejected(workspace, columns, error):
    engine = ResearchQueryEngine([workspace["root"]])
    with pytest.raises(error):
        engine.query(workspace["regime"], columns=columns)


def test_scan_cap_reports_unknown_total(workspace, monkeypatch):
    monkeypatch.setattr(research_query, "MAX_SCAN_ROWS", 3)
    result = ResearchQueryEngine([workspace["root"]]).query(
        workspace["regime"], filters={"case_id": "missing"}
    )

    assert result.returned_rows == 0
    assert result.truncated is True
    assert "scan" in result.truncation_reasons
    assert "rows" in result.truncation_reasons
    assert result.total is None


def test_timeout_is_enforced_while_reading(workspace, monkeypatch):
    class Clock:
        def __init__(self):
            self.values = iter([0.0, 0.0, 0.0, 100.0])

        def monotonic(self):
            return next(self.values, 100.0)

    monkeypatch.setattr(research_query, "time", Clock())
    engine = ResearchQueryEngine(
        [workspace["root"]], timeout_seconds=1.0
    )
    with pytest.raises(QueryTimeout):
        engine.query(workspace["regime"])


def test_csv_outside_allowed_root_is_rejected(workspace, tmp_path):
    outside = _write_csv(tmp_path / "outside.csv", ("a",), [("1",)])
    with pytest.raises(QuerySecurityError):
        ResearchQueryEngine([workspace["root"]]).query(outside)


def test_dotdot_path_escape_is_rejected(workspace):
    outside = _write_csv(
        workspace["root"].parents[3] / "outside.csv", ("a",), [("1",)]
    )
    escape = (
        workspace["root"] / ".." / ".." / ".." / ".." / "outside.csv"
    )
    assert escape.name == outside.name
    with pytest.raises(QuerySecurityError):
        ResearchQueryEngine([workspace["root"]]).query(escape)


def test_symlinked_csv_is_rejected(workspace, tmp_path):
    target = _write_csv(tmp_path / "target.csv", ("a",), [("1",)])
    link = workspace["research"] / "link.csv"
    _try_symlink(target, link)
    with pytest.raises(QuerySecurityError):
        ResearchQueryEngine([workspace["root"]]).query(link)


def test_symlinked_directory_is_rejected(workspace, tmp_path):
    outside_dir = tmp_path / "elsewhere"
    outside_dir.mkdir()
    target = _write_csv(outside_dir / "data.csv", ("a",), [("1",)])
    link_dir = workspace["root"] / "linked"
    _try_symlink(outside_dir, link_dir, directory=True)
    path = link_dir / target.name
    with pytest.raises(QuerySecurityError):
        ResearchQueryEngine([workspace["root"]]).query(path)


def test_symlinked_root_is_rejected(workspace, tmp_path):
    link_root = tmp_path / "root-link"
    _try_symlink(workspace["root"], link_root, directory=True)
    with pytest.raises(QuerySecurityError):
        ResearchQueryEngine([link_root])


def test_non_csv_missing_and_directory_paths_are_rejected(workspace):
    engine = ResearchQueryEngine([workspace["root"]])
    notes = workspace["research"] / "notes.txt"
    notes.write_text("not a csv", encoding="utf-8")
    for path in (notes, workspace["research"] / "missing.csv", workspace["research"]):
        with pytest.raises(QueryError):
            engine.query(path)


def test_header_problems_are_rejected(workspace):
    engine = ResearchQueryEngine([workspace["root"]])
    with pytest.raises(QueryError):
        engine.query(workspace["empty"])
    with pytest.raises(QueryError):
        engine.query(workspace["malformed"])
    with pytest.raises(QueryError):
        engine.query(workspace["duplicate"])
    with pytest.raises(QueryError):
        engine.query(workspace["latin1"])


def test_header_only_file_returns_zero_rows(workspace):
    result = ResearchQueryEngine([workspace["root"]]).query(
        workspace["header_only"]
    )
    assert result.returned_rows == 0
    assert result.truncated is False
    assert result.total == 0
    assert result.columns == ("case_id", "value")


def test_utf8_bom_is_stripped_from_header(workspace):
    result = ResearchQueryEngine([workspace["root"]]).query(
        workspace["bom"], columns=("case_id",)
    )
    assert result.columns == ("case_id",)
    assert result.rows[0][0] == "case-1"


def test_query_is_read_only(workspace):
    path = workspace["regime"]
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    listing = sorted(item.name for item in workspace["research"].iterdir())

    ResearchQueryEngine([workspace["root"]], max_rows=100).query(
        path, filters={"rule_id": "R1"}
    )

    after = hashlib.sha256(path.read_bytes()).hexdigest()
    assert before == after
    assert sorted(item.name for item in workspace["research"].iterdir()) == listing


def test_error_output_is_bounded():
    limits = QueryLimits(max_rows=5, max_bytes=256, timeout_seconds=30.0)
    text = format_error(QueryError("x" * 5_000), limits)
    assert len(text.encode("utf-8")) <= 256
    document = json.loads(text)
    assert document["error"]["type"] == "error"


def test_query_has_no_paging_parameter():
    parameters = inspect.signature(ResearchQueryEngine.query).parameters
    assert not {"offset", "start", "page", "cursor"} & set(parameters)
    constructor = inspect.signature(ResearchQueryEngine).parameters
    assert constructor["max_rows"].default == 5
    convenience = inspect.signature(query_research_csv).parameters
    assert convenience["max_rows"].default == 5
    assert not {"offset", "start", "page", "cursor"} & set(convenience)


def test_convenience_wrapper_and_engine_agree(workspace):
    via_wrapper = query_research_csv(
        workspace["regime"],
        allowed_roots=[workspace["root"]],
        filters={"rule_id": "R1"},
    )
    via_engine = ResearchQueryEngine([workspace["root"]]).query(
        workspace["regime"], filters={"rule_id": "R1"}
    )
    assert via_wrapper.rows == via_engine.rows
    assert via_wrapper.limits == via_engine.limits


def test_cli_defaults_and_bounded_output(workspace, capsys):
    code = main(
        ["--file", str(workspace["regime"]), "--root", str(workspace["root"])]
    )
    captured = capsys.readouterr()
    assert code == 0
    assert len(captured.out.encode("utf-8")) <= DEFAULT_MAX_BYTES
    document = json.loads(captured.out)
    assert document["returned_rows"] == 5
    assert document["limits"]["max_rows"] == 5
    assert document["truncated"] is True


def test_cli_filter_and_column(workspace, capsys):
    code = main(
        [
            "--file",
            str(workspace["regime"]),
            "--root",
            str(workspace["root"]),
            "--column",
            "case_id",
            "--filter",
            "rule_id=R1",
            "--max-rows",
            "10",
        ]
    )
    captured = capsys.readouterr()
    assert code == 0
    document = json.loads(captured.out)
    assert document["columns"] == ["case_id"]
    assert document["returned_rows"] == 3
    assert document["total"] == 3


def test_cli_error_is_bounded_json(workspace, tmp_path, capsys):
    outside = _write_csv(tmp_path / "outside.csv", ("a",), [("1",)])
    code = main(["--file", str(outside), "--root", str(workspace["root"])])
    captured = capsys.readouterr()
    assert code == 1
    assert len(captured.err.encode("utf-8")) <= DEFAULT_MAX_BYTES
    document = json.loads(captured.err)
    assert document["error"]["type"] == "security"
