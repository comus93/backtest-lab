"""Synthetic contract tests for EVENT local artifacts."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pandas as pd
import pytest

from backtest_lab.event_output import (
    ContractError, query_events, render_verified_report, verify_output,
    write_event_output,
)
from backtest_lab.full_archive.query import QueryError, QuerySecurityError


def frames():
    events = pd.DataFrame([
        {"event_id": "src|1", "event_row_id": 0, "symbol": "AAA", "analysis_eligible": True},
        {"event_id": "src|2", "event_row_id": 1, "symbol": "BBB", "analysis_eligible": False},
    ])
    rows = []
    for event_id in ("src|1", "src|2"):
        for horizon in (1, 2):
            status = "valid" if event_id == "src|1" else "censored"
            reason = "" if status == "valid" else "right_censored"
            values = [0.0, -0.0005, 0.0, -0.0005] if status == "valid" else [None] * 4
            rows.append({"event_id": event_id, "event_row_id": 0 if event_id == "src|1" else 1,
                         "horizon": horizon, "status": status,
                         "reason": reason, **dict(zip(
                             ("raw_return", "cost_return", "tax_return", "net_return"), values))})
    returns = pd.DataFrame(rows)
    horizons = pd.DataFrame([
        {"horizon": 1, "n_valid": 1}, {"horizon": 2, "n_valid": 1},
    ])
    coverage = returns.groupby(["status", "reason"], as_index=False).size().rename(columns={"size": "count"})
    summary = pd.DataFrame([{"n_events": 2, "one_way_cost_bps": 5.0, "price_basis": "unadjusted",
                             "calendar_id": "XKRX", "availability_policy": "conservative_next_session",
                             "sell_tax_rate": 0.0}])
    return events, returns, horizons, coverage, summary


def kwargs():
    events, returns, horizons, coverage, summary = frames()
    return {"events": events, "event_returns": returns, "horizon_summary": horizons,
            "coverage": coverage, "summary": summary,
            "input_provenance": [{"name": "synthetic", "locator": "memory://synthetic-v1", "sha256": "a" * 64}],
            "assumptions": {"price_basis": "unadjusted", "calendar_id": "XKRX",
                            "availability_policy": "conservative_next_session", "one_way_cost_bps": 5.0,
                            "sell_tax_rate": 0.0},
            "run_id": "20261208-0001", "strategy_id": "synthetic", "revision": "r01"}


def test_roundtrip_hashes_counts_report_and_sql(tmp_path):
    output = tmp_path / "run"
    result = write_event_output(**kwargs(), output_dir=output)
    assert result["status"] == "pass"
    research = output / "research"
    manifest = json.loads((research / "manifest.json").read_text())
    assert manifest["profile"] == "EVENT"
    assert {a["path"] for a in manifest["artifacts"]} == {
        "summary.csv", "horizon_summary.csv", "coverage.csv", "events.parquet",
        "event_returns.parquet", "research.sqlite", "verification.json", "report.html"}
    assert verify_output(research)["status"] == "pass"
    html = (research / "report.html").read_text()
    assert "No portfolio metrics" in html and "<script" not in html
    queried = query_events(research, "SELECT event_id, horizon, net_return FROM event_returns WHERE status='valid'")
    assert queried.returned_rows == 2
    assert queried.byte_size == len(queried.text.encode("utf-8"))
    assert queried.byte_size <= 10000
    assert render_verified_report(research) == research / "report.html"


def test_duplicate_source_ids_remain_distinct_rows(tmp_path):
    values = kwargs()
    values["events"].loc[1, "event_id"] = "src|1"
    values["event_returns"].loc[values["event_returns"]["event_row_id"] == 1, "event_id"] = "src|1"
    values["events"]["entry_status"] = "eligible"
    values["events"]["entry_reason"] = "availability_before_entry_open"
    values["coverage"] = pd.concat([values["coverage"], pd.DataFrame([
        {"horizon": -1, "status": "eligible", "reason": "availability_before_entry_open", "count": 2}
    ])], ignore_index=True)
    write_event_output(**values, output_dir=tmp_path / "run")
    assert verify_output(tmp_path / "run" / "research")["status"] == "pass"


def test_output_is_immutable(tmp_path):
    output = tmp_path / "run"
    write_event_output(**kwargs(), output_dir=output)
    with pytest.raises(ContractError, match="overwrite"):
        write_event_output(**kwargs(), output_dir=output)


def test_corrupt_artifact_is_rejected(tmp_path):
    output = tmp_path / "run"
    write_event_output(**kwargs(), output_dir=output)
    research = output / "research"
    with (research / "events.parquet").open("ab") as handle:
        handle.write(b"tamper")
    with pytest.raises(Exception):
        verify_output(research)


def test_fabricated_invalid_return_is_rejected(tmp_path):
    values = kwargs()
    values["event_returns"].loc[values["event_returns"]["status"] == "censored", "net_return"] = 0.5
    with pytest.raises(ContractError, match="fabricated"):
        write_event_output(**values, output_dir=tmp_path / "run")
    assert not (tmp_path / "run").exists()


def test_duplicate_grain_and_bad_provenance_are_rejected(tmp_path):
    values = kwargs()
    values["events"] = pd.concat([values["events"], values["events"].iloc[[1]]], ignore_index=True)
    with pytest.raises(ContractError, match="unique"):
        write_event_output(**values, output_dir=tmp_path / "run")
    values = kwargs()
    values["input_provenance"][0]["sha256"] = "bad"
    with pytest.raises(ContractError, match="sha256"):
        write_event_output(**values, output_dir=tmp_path / "run")


def test_missing_assumptions_are_rejected(tmp_path):
    values = kwargs()
    values["assumptions"].pop("calendar_id")
    with pytest.raises(ContractError, match="calendar_id"):
        write_event_output(**values, output_dir=tmp_path / "run")


def test_coverage_and_summary_counts_must_reconcile(tmp_path):
    values = kwargs()
    values["coverage"].loc[0, "count"] += 1
    with pytest.raises(ContractError, match="reconcile"):
        write_event_output(**values, output_dir=tmp_path / "run")
    values = kwargs()
    values["horizon_summary"].loc[1, "n_valid"] = 0
    with pytest.raises(ContractError, match="n_valid"):
        write_event_output(**values, output_dir=tmp_path / "run")


def test_query_limits_and_read_only_allowlist(tmp_path):
    output = tmp_path / "run"
    write_event_output(**kwargs(), output_dir=output)
    research = output / "research"
    result = query_events(research, "SELECT * FROM event_returns", max_rows=1)
    assert result.truncated and result.returned_rows <= 1
    result = query_events(research, "SELECT * FROM event_returns", max_rows=101, max_bytes=10001, timeout_seconds=31)
    assert result.limits.max_rows == 100
    assert result.limits.max_bytes == 10000
    assert result.limits.timeout_seconds == 30
    with pytest.raises(ValueError):
        query_events(research, "SELECT 1", max_rows=0)
    with pytest.raises(QuerySecurityError):
        query_events(research, "DELETE FROM event_returns")
    with pytest.raises(QuerySecurityError):
        query_events(research, "SELECT * FROM event_returns; DELETE FROM event_returns")
    other = tmp_path / "other.sqlite"
    sqlite3.connect(other).close()
    with pytest.raises(QueryError):
        query_events(research, f"SELECT * FROM '{other}'")


def test_utf8_byte_limit_truncates_multibyte_rows(tmp_path):
    output = tmp_path / "run"
    values = kwargs()
    values["events"]["payload"] = ["한글" * 1000, "x" * 9000]
    write_event_output(**values, output_dir=output)
    result = query_events(output / "research", "SELECT payload FROM events")
    assert result.byte_size == len(result.text.encode("utf-8"))
    assert result.byte_size <= 10000
    assert result.truncated
    assert result.truncation_reasons


def test_coverage_reason_counts_are_independent_of_horizon(tmp_path):
    values = kwargs()
    values["coverage"]["reason"] = values["coverage"]["reason"].str.upper()
    with pytest.raises(ContractError, match="reconcile"):
        write_event_output(**values, output_dir=tmp_path / "run")


def test_summary_must_be_single_scalar_row(tmp_path):
    values = kwargs()
    values["summary"] = pd.concat([values["summary"], values["summary"]])
    with pytest.raises(ContractError, match="exactly one"):
        write_event_output(**values, output_dir=tmp_path / "run")


def test_nonvalid_rows_cannot_contain_returns(tmp_path):
    values = kwargs()
    censored = values["event_returns"]["status"] == "censored"
    for column in ("raw_return", "cost_return", "tax_return", "net_return"):
        values["event_returns"].loc[censored, column] = 0.0
    with pytest.raises(ContractError, match="fabricated"):
        write_event_output(**values, output_dir=tmp_path / "run")


def test_html_escapes_stored_values(tmp_path):
    output = tmp_path / "run"
    values = kwargs()
    values["summary"]["note"] = "<script>alert('x')</script>"
    write_event_output(**values, output_dir=output)
    html = (output / "research" / "report.html").read_text()
    assert "<script>" not in html
    assert "&lt;script&gt;" in html


def test_report_adapter_does_not_mutate_archived_artifacts(tmp_path):
    output = tmp_path / "run"
    write_event_output(**kwargs(), output_dir=output)
    before = {path.name: path.read_bytes() for path in (output / "research").iterdir()}
    assert render_verified_report(output / "research") == output / "research" / "report.html"
    after = {path.name: path.read_bytes() for path in (output / "research").iterdir()}
    assert before == after


def test_unknown_return_status_is_rejected(tmp_path):
    values = kwargs()
    values["event_returns"].loc[0, "status"] = "fabricated"
    with pytest.raises(ContractError, match="unknown"):
        write_event_output(**values, output_dir=tmp_path / "run")


def test_assumption_mismatch_is_rejected(tmp_path):
    values = kwargs()
    values["summary"]["calendar_id"] = "OTHER"
    with pytest.raises(ContractError, match="calendar_id"):
        write_event_output(**values, output_dir=tmp_path / "run")
