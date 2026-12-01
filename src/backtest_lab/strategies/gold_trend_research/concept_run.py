"""Orchestrate the 2007-2026 single-asset concept study.

This runner is intentionally thin: all trading behaviour lives in
``concept_engine`` and all presentation tables live in ``concept_analysis``.
Its job is to freeze the eight per-symbol inputs, execute the six base cases
and three calibrated fixed matches for every asset (72 cases), validate the
shared-contract frames, archive the source snapshot byte-for-byte and write a
manifest that makes the provenance and modelling assumptions explicit.

Contract used by this module
----------------------------
``concept_engine.run_case(symbol, close_series, kind, fixed_target=None)``
    -> {"result": BacktestResult,
        "positions": DataFrame,
        "decisions": DataFrame,
        "fills": DataFrame}

``concept_engine.calibrate(symbol, close_series, desired_exposure)``
    -> {"target": float, "achieved": float, "difference": float}

``concept_analysis.make_analysis(summary, positions, decisions, fills, equity)``
    -> {filename: DataFrame}

The full-sample fixed matches are ex-post only: their target is calibrated
from the realised exposure of the corresponding dynamic case over the whole
sample. They are descriptive comparators, not implementable ex-ante rules.
Every case follows its continuous full daily path from 2007-01-03 through
2026-11-20; no segment restart or date splicing is performed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import platform
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import numpy as np
import pandas as pd

from backtest_lab.analysis import average_monthly_turnover, raw_ffn_stats, stat_value
from backtest_lab.core import RuntimeConfig, RuntimeObserver
from backtest_lab.strategies.gold_trend_research import concept_analysis, concept_engine

REPO_ROOT = Path(__file__).resolve().parents[4]
STRATEGY_ID = "gold_trend_research"
REVISION = "r01"
JOB_ID = "backtest-lab-mcsvr-20261129-pyramiding-concept-02"

DEFAULT_INPUT_DIR = (
    REPO_ROOT / "runs" / STRATEGY_ID / REVISION / "pyramiding-input-20261129"
)
DEFAULT_OUTPUT_DIR = REPO_ROOT / "runs" / STRATEGY_ID / REVISION / "20261129-0005"

START = pd.Timestamp("2007-01-03")
END = pd.Timestamp("2026-11-20")
INITIAL_CASH = 1_000_000.0
FEE_RATE = 0.00015
SLIPPAGE_BPS = 3.5
SLIPPAGE_RATE = SLIPPAGE_BPS / 10_000.0
RUNTIME_CONFIG = RuntimeConfig(
    fee_rate=FEE_RATE,
    slippage_bps=SLIPPAGE_BPS,
    initial_performance=100.0,
    constrain_buys_to_cash=True,
)

SYMBOLS = ("SPY", "QQQ", "EWJ", "EWY", "EEM", "GLD", "SLV", "USO")
ASSET_LABELS = {
    "SPY": "S&P 500",
    "QQQ": "Nasdaq 100",
    "EWJ": "Japan",
    "EWY": "South Korea",
    "EEM": "Emerging Markets",
    "GLD": "Gold",
    "SLV": "Silver",
    "USO": "United States Oil Fund",
}

# (case label, engine kind, fixed target)
BASE_CASES: tuple[tuple[str, str, float | None], ...] = (
    ("BH", "BH", None),
    ("FIX60", "FIX", 0.60),
    ("FIX80", "FIX", 0.80),
    ("TREND2", "TREND2", None),
    ("CONTRA2", "CONTRA2", None),
    ("TREND25", "TREND25", None),
)
CALIBRATION_BASES: tuple[tuple[str, str], ...] = (
    ("TREND2", "TREND2"),
    ("CONTRA2", "CONTRA2"),
    ("TREND25", "TREND25"),
)
CASE_LABELS = {
    "BH": "Buy & Hold",
    "FIX60": "Fixed 60/40",
    "FIX80": "Fixed 80/20",
    "TREND2": "Trend 2.0",
    "CONTRA2": "Contra 2.0",
    "TREND25": "Trend 2.5",
    "FIXMATCH_TREND2": "Fixed Match Trend 2.0",
    "FIXMATCH_CONTRA2": "Fixed Match Contra 2.0",
    "FIXMATCH_TREND25": "Fixed Match Trend 2.5",
}
CASES_PER_ASSET = len(BASE_CASES) + len(CALIBRATION_BASES)
EXPECTED_TOTAL_CASES = len(SYMBOLS) * CASES_PER_ASSET

POSITION_COLUMNS = (
    "timestamp",
    "price",
    "target_weight",
    "actual_weight",
    "cash",
    "quantity",
    "equity",
)
DECISION_COLUMNS = (
    "timestamp",
    "prior_ref_close",
    "close",
    "sampled_return",
    "previous_target",
    "new_target",
    "pretrade_weight",
    "trigger_type",
)
FILL_COLUMNS = (
    "timestamp",
    "side",
    "quantity",
    "reference_price",
    "fill_price",
    "notional",
    "fee",
    "slippage",
    "cost",
)


@dataclass(frozen=True)
class InputSpec:
    symbol: str
    source: Path
    relative: str
    sha256: str
    bytes: int
    rows: int
    columns: tuple[str, ...]
    start: pd.Timestamp
    end: pd.Timestamp
    calendar: pd.DatetimeIndex
    close: pd.Series
    prices: pd.DataFrame


@dataclass(frozen=True)
class CaseRun:
    case_index: int
    case_id: str
    asset: str
    symbol: str
    kind: str
    label: str
    fixed_target: float | None
    base_case_id: str | None
    is_calibrated_match: bool
    positions: pd.DataFrame
    decisions: pd.DataFrame
    fills: pd.DataFrame
    result: object
    summary: dict[str, object]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _relative_path(path: Path) -> str:
    resolved = path.resolve()
    try:
        return resolved.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return resolved.as_posix()


def _infer_symbol(path: Path) -> str | None:
    stem = path.stem.upper()
    if stem in SYMBOLS:
        return stem
    parent = path.parent.name.upper()
    if parent in SYMBOLS:
        return parent
    for symbol in SYMBOLS:
        tokens = stem.replace("-", "_").replace(".", "_").split("_")
        if symbol in tokens:
            return symbol
    return None


def _discover_csvs(input_dir: Path) -> dict[str, Path]:
    csvs = sorted(path for path in input_dir.rglob("*.csv") if path.is_file())
    if len(csvs) != len(SYMBOLS):
        raise ValueError(
            f"Expected exactly {len(SYMBOLS)} per-symbol CSVs under {input_dir}, "
            f"found {len(csvs)}: {[p.name for p in csvs]}"
        )
    found: dict[str, Path] = {}
    for path in csvs:
        symbol = _infer_symbol(path)
        if symbol is None:
            raise ValueError(f"Cannot infer symbol from input CSV name: {path}")
        if symbol in found:
            raise ValueError(f"Duplicate input CSV for {symbol}: {found[symbol]} and {path}")
        found[symbol] = path
    missing = sorted(set(SYMBOLS) - set(found))
    extra = sorted(set(found) - set(SYMBOLS))
    if missing or extra:
        raise ValueError(f"Input symbol mismatch; missing={missing}, unexpected={extra}")
    return found


def _validate_ohlc(frame: pd.DataFrame, source: Path) -> pd.DataFrame:
    required = {"timestamp", "Open", "High", "Low", "Close"}
    missing = sorted(required - set(frame.columns))
    if missing:
        raise ValueError(f"{source} missing required columns: {missing}")
    if frame.empty:
        raise ValueError(f"{source} is empty")
    if frame["timestamp"].isna().any():
        raise ValueError(f"{source} contains missing timestamps")
    if frame["timestamp"].duplicated().any():
        raise ValueError(f"{source} contains duplicate timestamps")
    indexed = frame.sort_values("timestamp").set_index("timestamp")
    if not isinstance(indexed.index, pd.DatetimeIndex):
        raise ValueError(f"{source} timestamp column is not datetime")
    values = indexed.loc[:, ["Open", "High", "Low", "Close"]].astype(float)
    if values.isna().any().any() or not np.isfinite(values.to_numpy()).all():
        raise ValueError(f"{source} OHLC must be finite and non-missing")
    if (values <= 0).any().any():
        raise ValueError(f"{source} OHLC must be positive")
    high_bound = values[["Open", "Close", "Low"]].max(axis=1)
    low_bound = values[["Open", "Close", "High"]].min(axis=1)
    tolerance = 16 * np.finfo(float).eps
    bad_high = (values["High"] < high_bound) & ~np.isclose(
        values["High"], high_bound, rtol=tolerance, atol=0.0
    )
    bad_low = (values["Low"] > low_bound) & ~np.isclose(
        values["Low"], low_bound, rtol=tolerance, atol=0.0
    )
    if (bad_high | bad_low).any():
        raise ValueError(f"{source} has invalid OHLC geometry")
    return indexed


def _calendar_sha256(index: pd.DatetimeIndex) -> str:
    payload = "\n".join(timestamp.strftime("%Y-%m-%d") for timestamp in index)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _load_inputs(input_dir: Path) -> list[InputSpec]:
    if not input_dir.is_dir():
        raise FileNotFoundError(f"Input directory does not exist: {input_dir}")
    csvs = _discover_csvs(input_dir)
    specs: list[InputSpec] = []
    master_calendar: pd.DatetimeIndex | None = None
    for symbol in SYMBOLS:
        source = csvs[symbol]
        original_sha = _sha256(source)
        frame = pd.read_csv(
            source,
            parse_dates=["timestamp"],
            float_precision="round_trip",
        )
        indexed = _validate_ohlc(frame, source)
        if indexed.index.min() != START or indexed.index.max() != END:
            raise ValueError(
                f"{source} must cover {START.date()}..{END.date()} exactly; "
                f"found {indexed.index.min().date()}..{indexed.index.max().date()}"
            )
        if master_calendar is None:
            master_calendar = indexed.index
        elif not indexed.index.equals(master_calendar):
            raise ValueError(
                f"{source} calendar differs from {csvs[SYMBOLS[0]]}: "
                f"{len(indexed)} vs {len(master_calendar)} rows"
            )
        close = indexed["Close"].astype(float)
        specs.append(
            InputSpec(
                symbol=symbol,
                source=source,
                relative=_relative_path(source),
                sha256=original_sha,
                bytes=source.stat().st_size,
                rows=int(len(indexed)),
                columns=tuple(str(column) for column in frame.columns),
                start=indexed.index.min(),
                end=indexed.index.max(),
                calendar=indexed.index,
                close=close.rename(symbol),
                prices=indexed,
            )
        )
    if master_calendar is None or len(master_calendar) == 0:
        raise ValueError("No input calendar was established")
    if master_calendar.has_duplicates:
        raise ValueError("Master calendar contains duplicate timestamps")
    return specs


def _archive_source_snapshot(input_dir: Path, output_dir: Path) -> dict[str, object]:
    snapshot_dir = output_dir / "source_snapshot"
    files: list[dict[str, object]] = []
    for source in sorted(path for path in input_dir.rglob("*") if path.is_file()):
        relative = source.relative_to(input_dir)
        target = snapshot_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        original_sha = _sha256(source)
        shutil.copyfile(source, target)
        archived_sha = _sha256(target)
        if archived_sha != original_sha:
            raise RuntimeError(f"Archived snapshot differs from source: {source}")
        files.append(
            {
                "path": relative.as_posix(),
                "archived_path": _relative_path(target),
                "sha256": archived_sha,
                "bytes": target.stat().st_size,
            }
        )
    return {
        "snapshot_directory": _relative_path(snapshot_dir),
        "input_directory": _relative_path(input_dir),
        "file_count": len(files),
        "files": files,
        "byte_for_byte": True,
    }


def _read_provenance(input_dir: Path, snapshot: dict[str, object]) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    for path in sorted(input_dir.rglob("*.json")):
        relative = path.relative_to(input_dir).as_posix()
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            parsed = True
        except (OSError, ValueError):
            payload = None
            parsed = False
        records.append(
            {
                "path": relative,
                "archived_path": f"{snapshot['snapshot_directory']}/{relative}",
                "sha256": _sha256(path),
                "parsed": parsed,
                "payload": payload,
            }
        )
    return records


def _git(*args: str) -> str | None:
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip()


def _git_metadata() -> dict[str, object]:
    status = _git("status", "--porcelain")
    return {
        "git_sha": _git("rev-parse", "HEAD"),
        "git_branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
        "git_dirty": bool(status),
        "worktree_status": status,
    }


def _dirty_code_hashes() -> dict[str, str]:
    status = _git("status", "--porcelain")
    hashes: dict[str, str] = {}
    if not status:
        return hashes
    for line in status.splitlines():
        if len(line) < 4:
            continue
        path_text = line[3:].strip()
        if " -> " in path_text:
            path_text = path_text.split(" -> ", 1)[1]
        if not path_text.endswith(".py"):
            continue
        path = (REPO_ROOT / path_text).resolve()
        if path.is_file():
            hashes[path.relative_to(REPO_ROOT).as_posix()] = _sha256(path)
    return hashes


def _concept_module_hashes() -> dict[str, str]:
    directory = Path(__file__).resolve().parent
    return {
        path.name: _sha256(path)
        for path in sorted(directory.glob("concept_*.py"))
    }


def _versions() -> dict[str, str]:
    from importlib.metadata import PackageNotFoundError, version

    versions: dict[str, str] = {"python": platform.python_version()}
    for package in ("pandas", "numpy", "ffn", "scipy"):
        try:
            versions[package] = version(package)
        except PackageNotFoundError:
            versions[package] = "not-installed"
    return versions


def _normalize_engine_frame(
    name: str,
    frame: pd.DataFrame,
    required: tuple[str, ...],
    case_id: str,
) -> pd.DataFrame:
    if not isinstance(frame, pd.DataFrame):
        raise TypeError(f"{case_id}: {name} must be a pandas DataFrame")
    normalized = frame.copy()
    if "timestamp" not in normalized.columns and normalized.index.name == "timestamp":
        normalized = normalized.reset_index()
    if normalized.empty and not set(required) & set(normalized.columns):
        normalized = pd.DataFrame(columns=list(required))
    missing = sorted(set(required) - set(normalized.columns))
    if missing:
        raise ValueError(f"{case_id}: {name} missing required columns {missing}")
    normalized["timestamp"] = pd.to_datetime(normalized["timestamp"])
    if normalized["timestamp"].isna().any():
        raise ValueError(f"{case_id}: {name} contains missing timestamps")
    if normalized["timestamp"].duplicated().any():
        raise ValueError(f"{case_id}: {name} contains duplicate timestamps")
    ordered = [column for column in required if column in normalized.columns]
    extras = [column for column in normalized.columns if column not in ordered]
    return normalized.loc[:, [*ordered, *extras]].reset_index(drop=True)


def _add_case_columns(
    frame: pd.DataFrame,
    case_id: str,
    asset: str,
    symbol: str,
    kind: str,
    label: str,
) -> pd.DataFrame:
    enriched = frame.copy()
    enriched.insert(0, "case_id", case_id)
    enriched.insert(1, "asset", asset)
    enriched.insert(2, "symbol", symbol)
    enriched.insert(3, "kind", kind)
    enriched.insert(4, "case_label", label)
    return enriched


def _validate_case(
    symbol: str,
    calendar: pd.DatetimeIndex,
    case_id: str,
    positions: pd.DataFrame,
    decisions: pd.DataFrame,
    fills: pd.DataFrame,
    result,
) -> None:
    if len(positions) != len(calendar):
        raise ValueError(
            f"{case_id}: expected {len(calendar)} daily position rows, got {len(positions)}"
        )
    position_dates = pd.DatetimeIndex(positions["timestamp"]).to_numpy(dtype="datetime64[ns]")
    expected_dates = pd.DatetimeIndex(calendar).to_numpy(dtype="datetime64[ns]")
    if not np.array_equal(position_dates, expected_dates):
        raise ValueError(f"{case_id}: position timestamps do not match the input calendar")
    if not decisions["timestamp"].isin(calendar).all():
        raise ValueError(f"{case_id}: decision timestamp outside the input calendar")
    if not decisions["timestamp"].is_monotonic_increasing:
        raise ValueError(f"{case_id}: decisions are not ordered")
    if not fills.empty:
        if not fills["timestamp"].isin(calendar).all():
            raise ValueError(f"{case_id}: fill timestamp outside the input calendar")
        if set(fills["side"].unique()) - {"buy", "sell"}:
            raise ValueError(f"{case_id}: invalid fill side")
        if (fills["quantity"] <= 0).any():
            raise ValueError(f"{case_id}: fill quantities must be positive")
        if (fills[["reference_price", "fill_price"]] <= 0).any().any():
            raise ValueError(f"{case_id}: fill prices must be positive")
        if (fills["fee"] < 0).any() or (fills["slippage"] < 0).any():
            raise ValueError(f"{case_id}: costs must be non-negative")

    equity = pd.Series(
        positions["equity"].astype(float).to_numpy(),
        index=pd.DatetimeIndex(positions["timestamp"]),
    )
    runtime_equity = result.equity.astype(float).copy()
    runtime_equity.index = pd.DatetimeIndex(runtime_equity.index)
    equity_dates = equity.index.to_numpy(dtype="datetime64[ns]")
    runtime_dates = runtime_equity.index.to_numpy(dtype="datetime64[ns]")
    if not np.array_equal(equity_dates, runtime_dates):
        raise ValueError(f"{case_id}: positions and Runtime equity calendars differ")
    if not np.allclose(equity.to_numpy(), runtime_equity.to_numpy(), rtol=1e-9, atol=1e-5):
        raise ValueError(f"{case_id}: positions equity does not match Runtime equity")
    if len(result.performance) != len(calendar) + 1:
        raise ValueError(f"{case_id}: unexpected Runtime performance length")
    if result.performance.index[-1] != calendar[-1]:
        raise ValueError(f"{case_id}: Runtime performance end date mismatch")


CaseObserverFactory = Callable[[str, str, str, Any], RuntimeObserver | None]
CaseFinishCallback = Callable[[str, Any, dict[str, object]], None]


def _exercise_case(
    case_index: int,
    case_id: str,
    symbol: str,
    kind: str,
    label: str,
    close: pd.Series,
    calendar: pd.DatetimeIndex,
    fixed_target: float | None,
    base_case_id: str | None,
    is_calibrated_match: bool,
    calibration: dict[str, float] | None,
    observer_factory: CaseObserverFactory | None = None,
) -> CaseRun:
    runtime_factory = None
    if observer_factory is not None:
        def runtime_factory(runtime_symbol: str, strategy: Any) -> RuntimeObserver | None:
            return observer_factory(case_id, runtime_symbol, kind, strategy)

    payload = concept_engine.run_case(
        symbol,
        close,
        kind,
        fixed_target=fixed_target,
        observer_factory=runtime_factory,
    )
    for key in ("result", "positions", "decisions", "fills"):
        if key not in payload:
            raise KeyError(f"{case_id}: engine payload missing {key!r}")
    result = payload["result"]
    positions = _normalize_engine_frame(
        "positions", payload["positions"], POSITION_COLUMNS, case_id
    )
    decisions = _normalize_engine_frame(
        "decisions", payload["decisions"], DECISION_COLUMNS, case_id
    )
    fills = _normalize_engine_frame("fills", payload["fills"], FILL_COLUMNS, case_id)
    _validate_case(symbol, calendar, case_id, positions, decisions, fills, result)

    positions = _add_case_columns(positions, case_id, symbol, symbol, kind, label)
    decisions = _add_case_columns(decisions, case_id, symbol, symbol, kind, label)
    fills = _add_case_columns(fills, case_id, symbol, symbol, kind, label)
    if "target_change" not in decisions.columns:
        decisions["target_change"] = (
            decisions["new_target"].astype(float)
            - decisions["previous_target"].astype(float)
        )

    summary = _summary_row(
        case_index=case_index,
        case_id=case_id,
        symbol=symbol,
        kind=kind,
        label=label,
        fixed_target=fixed_target,
        base_case_id=base_case_id,
        is_calibrated_match=is_calibrated_match,
        calibration=calibration,
        result=result,
        positions=positions,
        decisions=decisions,
        fills=fills,
    )
    return CaseRun(
        case_index=case_index,
        case_id=case_id,
        asset=symbol,
        symbol=symbol,
        kind=kind,
        label=label,
        fixed_target=fixed_target,
        base_case_id=base_case_id,
        is_calibrated_match=is_calibrated_match,
        positions=positions,
        decisions=decisions,
        fills=fills,
        result=result,
        summary=summary,
    )


def _summary_row(
    case_index: int,
    case_id: str,
    symbol: str,
    kind: str,
    label: str,
    fixed_target: float | None,
    base_case_id: str | None,
    is_calibrated_match: bool,
    calibration: dict[str, float] | None,
    result,
    positions: pd.DataFrame,
    decisions: pd.DataFrame,
    fills: pd.DataFrame,
) -> dict[str, object]:
    stats = raw_ffn_stats(result.performance)
    equity = result.equity.astype(float)
    elapsed_days = max(1, int((equity.index[-1] - equity.index[0]).days))
    annualization = 365.25 / elapsed_days
    average_nav = float(equity.mean())
    first_timestamp = pd.Timestamp(equity.index[0])

    if fills.empty:
        fill_notional = 0.0
        initial_notional = 0.0
        buy_notional = 0.0
        sell_notional = 0.0
        buy_count = 0
        sell_count = 0
    else:
        fill_notional = float(fills["notional"].sum())
        initial = fills.loc[fills["timestamp"] == first_timestamp]
        initial_notional = float(initial["notional"].sum())
        buy_mask = fills["side"] == "buy"
        sell_mask = fills["side"] == "sell"
        buy_notional = float(fills.loc[buy_mask, "notional"].sum())
        sell_notional = float(fills.loc[sell_mask, "notional"].sum())
        buy_count = int(buy_mask.sum())
        sell_count = int(sell_mask.sum())

    fee_total = float(fills["fee"].sum()) if not fills.empty else 0.0
    slippage_total = float(fills["slippage"].sum()) if not fills.empty else 0.0
    cost_total = fee_total + slippage_total
    target = positions["target_weight"].astype(float).to_numpy()
    lower = int((target <= 1e-12).sum())
    upper = int((target >= 1.0 - 1e-12).sum())
    actual_exposure = float(positions["actual_weight"].astype(float).mean())

    row: dict[str, object] = {
        "case_index": case_index,
        "case_id": case_id,
        "asset": symbol,
        "asset_label": ASSET_LABELS[symbol],
        "symbol": symbol,
        "kind": kind,
        "strategy": label,
        "fixed_target": fixed_target,
        "base_case_id": base_case_id,
        "match_for": (
            None if base_case_id is None else base_case_id.rsplit("__", 1)[-1]
        ),
        "is_calibrated_match": is_calibrated_match,
        "ex_post_full_sample_match": is_calibrated_match,
        "start_date": str(equity.index[0].date()),
        "end_date": str(equity.index[-1].date()),
        "total_return": stat_value(stats, "total_return"),
        "cagr": stat_value(stats, "cagr"),
        "volatility": stat_value(stats, "daily_vol"),
        "sharpe": stat_value(stats, "daily_sharpe"),
        "sortino": stat_value(stats, "daily_sortino"),
        "max_drawdown": stat_value(stats, "max_drawdown"),
        "calmar": stat_value(stats, "calmar"),
        "avg_actual_exposure": actual_exposure,
        "avg_target_exposure": float(positions["target_weight"].astype(float).mean()),
        "annualized_turnover": (
            fill_notional / average_nav * annualization if average_nav else float("nan")
        ),
        "annualized_turnover_ex_initial": (
            (fill_notional - initial_notional) / average_nav * annualization
            if average_nav
            else float("nan")
        ),
        "avg_monthly_turnover": average_monthly_turnover(result),
        "turnover_includes_initial_trade": True,
        "gross_traded_notional": fill_notional,
        "buy_notional": buy_notional,
        "sell_notional": sell_notional,
        "trade_count": int(len(fills)),
        "buy_count": buy_count,
        "sell_count": sell_count,
        "fee_total": fee_total,
        "slippage_total": slippage_total,
        "cost_total": cost_total,
        "initial_trade_notional": initial_notional,
        "annualized_cost_drag": (
            cost_total / average_nav * annualization if average_nav else float("nan")
        ),
        "cost_bps_of_traded_notional": (
            10_000.0 * cost_total / fill_notional if fill_notional else float("nan")
        ),
        "days_at_lower_bound": lower,
        "days_at_upper_bound": upper,
        "days_at_bound": lower + upper,
        "pct_days_at_bound": (lower + upper) / len(positions),
        "decision_count": int(len(decisions)),
        "fill_count": int(len(fills)),
        "final_equity": float(equity.iloc[-1]),
        "final_performance": float(result.performance.iloc[-1]),
        "desired_exposure": None,
        "calibration_target": None,
        "calibration_achieved": None,
        "calibration_difference": None,
        "achieved_exposure_gap_vs_desired": None,
    }
    if calibration is not None:
        target_value = float(calibration["target"])
        achieved = float(calibration["achieved"])
        desired = float(calibration["desired"])
        row.update(
            {
                "desired_exposure": desired,
                "calibration_target": target_value,
                "calibration_achieved": achieved,
                "calibration_difference": float(calibration["difference"]),
                "calibration_difference_achieved_minus_desired": float(
                    calibration["difference_achieved_minus_desired"]
                ),
                "achieved_exposure_gap_vs_desired": actual_exposure - desired,
            }
        )
    return row


def _calibrate(
    symbol: str,
    close: pd.Series,
    desired_exposure: float,
    source_case_id: str,
) -> dict[str, float]:
    if not math.isfinite(desired_exposure) or not 0.0 <= desired_exposure <= 1.0:
        raise ValueError(
            f"{source_case_id}: desired exposure must lie in [0, 1], got {desired_exposure}"
        )
    payload = concept_engine.calibrate(symbol, close, desired_exposure)
    for key in ("target", "achieved", "difference"):
        if key not in payload:
            raise KeyError(f"{source_case_id}: calibrate payload missing {key!r}")
    target = float(payload["target"])
    achieved = float(payload["achieved"])
    difference = float(payload["difference"])
    if not all(math.isfinite(value) for value in (target, achieved, difference)):
        raise ValueError(f"{source_case_id}: non-finite calibration result")
    if not 0.0 <= target <= 1.0:
        raise ValueError(f"{source_case_id}: calibrated target outside [0, 1]: {target}")
    signed_gap = achieved - desired_exposure
    if not (
        math.isclose(difference, signed_gap, rel_tol=1e-7, abs_tol=1e-10)
        or math.isclose(difference, -signed_gap, rel_tol=1e-7, abs_tol=1e-10)
    ):
        raise ValueError(
            f"{source_case_id}: calibration difference {difference} does not describe "
            f"achieved - desired ({signed_gap})"
        )
    return {
        "target": target,
        "achieved": achieved,
        "difference": difference,
        "difference_achieved_minus_desired": signed_gap,
        "desired": desired_exposure,
    }


def _run_cases(
    inputs: list[InputSpec],
    observer_factory: CaseObserverFactory | None = None,
    finish_case: CaseFinishCallback | None = None,
) -> list[CaseRun]:
    cases: list[CaseRun] = []
    case_index = 0
    for spec in inputs:
        by_label: dict[str, CaseRun] = {}
        for label, kind, fixed_target in BASE_CASES:
            case_index += 1
            case_id = f"{spec.symbol}__{label}"
            case = _exercise_case(
                case_index=case_index,
                case_id=case_id,
                symbol=spec.symbol,
                kind=kind,
                label=CASE_LABELS[label],
                close=spec.close,
                calendar=spec.calendar,
                fixed_target=fixed_target,
                base_case_id=None,
                is_calibrated_match=False,
                calibration=None,
                observer_factory=observer_factory,
            )
            cases.append(case)
            by_label[label] = case
            if finish_case is not None:
                finish_case(case.case_id, case.result, case.summary)

        for base_label, kind in CALIBRATION_BASES:
            base_case = by_label[base_label]
            desired = float(base_case.positions["actual_weight"].astype(float).mean())
            calibration = _calibrate(
                spec.symbol, spec.close, desired, base_case.case_id
            )
            case_index += 1
            match_id = f"{spec.symbol}__FIXMATCH_{base_label}"
            match = _exercise_case(
                case_index=case_index,
                case_id=match_id,
                symbol=spec.symbol,
                kind="FIX",
                label=CASE_LABELS[f"FIXMATCH_{base_label}"],
                close=spec.close,
                calendar=spec.calendar,
                fixed_target=calibration["target"],
                base_case_id=base_case.case_id,
                is_calibrated_match=True,
                calibration=calibration,
                observer_factory=observer_factory,
            )
            achieved = float(match.positions["actual_weight"].astype(float).mean())
            reconciliation = achieved - calibration["achieved"]
            if not math.isclose(reconciliation, 0.0, rel_tol=1e-5, abs_tol=1e-6):
                raise RuntimeError(
                    f"{match_id}: calibrated run exposure {achieved} does not match "
                    f"calibrate() achieved {calibration['achieved']}"
                )
            match.summary["calibration_achieved_run"] = achieved
            match.summary["calibration_reconciliation_error"] = reconciliation
            cases.append(match)
            if finish_case is not None:
                finish_case(match.case_id, match.result, match.summary)
    if len(cases) != EXPECTED_TOTAL_CASES:
        raise RuntimeError(f"Expected {EXPECTED_TOTAL_CASES} cases, executed {len(cases)}")
    if len({case.case_id for case in cases}) != EXPECTED_TOTAL_CASES:
        raise RuntimeError("Duplicate case_id generated")
    return cases


def load_study_inputs(input_dir: Path) -> list[InputSpec]:
    """Load and validate the eight frozen per-symbol inputs."""

    return _load_inputs(Path(input_dir).resolve())


def execute_inputs(
    inputs: list[InputSpec],
    *,
    observer_factory: CaseObserverFactory | None = None,
    finish_case: CaseFinishCallback | None = None,
) -> list[CaseRun]:
    """Execute all 72 cases for already loaded inputs.

    Calibration trials stay internal to ``concept_engine.calibrate`` and never
    receive an observer.  Only the 72 real cases stream to the callbacks.
    """

    return _run_cases(
        list(inputs),
        observer_factory=observer_factory,
        finish_case=finish_case,
    )


def execute_cases(
    input_dir: Path,
    *,
    observer_factory: CaseObserverFactory | None = None,
    finish_case: CaseFinishCallback | None = None,
) -> tuple[list[InputSpec], list[CaseRun]]:
    """Load inputs and run the 72 cases without writing research CSVs."""

    inputs = load_study_inputs(input_dir)
    return inputs, execute_inputs(
        inputs,
        observer_factory=observer_factory,
        finish_case=finish_case,
    )


def _concat(parts: list[pd.DataFrame], columns: list[str]) -> pd.DataFrame:
    if parts:
        return pd.concat(parts, ignore_index=True)
    return pd.DataFrame(columns=columns)


def _yearly_frame(case: CaseRun) -> pd.DataFrame:
    returns = case.result.performance.astype(float).pct_change().dropna()
    rows: list[dict[str, object]] = []
    for year, group in returns.groupby(returns.index.year):
        rows.append(
            {
                "case_id": case.case_id,
                "asset": case.asset,
                "symbol": case.symbol,
                "kind": case.kind,
                "case_label": case.label,
                "year": int(year),
                "return": float((1.0 + group).prod() - 1.0),
            }
        )
    return pd.DataFrame(rows)


def _case_catalog(cases: list[CaseRun]) -> pd.DataFrame:
    rows: list[dict[str, object]] = []
    for case in cases:
        rows.append(
            {
                "case_index": case.case_index,
                "case_id": case.case_id,
                "asset": case.asset,
                "asset_label": ASSET_LABELS[case.asset],
                "symbol": case.symbol,
                "kind": case.kind,
                "case_label": case.label,
                "fixed_target": case.fixed_target,
                "base_case_id": case.base_case_id,
                "match_for": (
                    None
                    if case.base_case_id is None
                    else case.base_case_id.rsplit("__", 1)[-1]
                ),
                "is_calibrated_match": case.is_calibrated_match,
                "ex_post_full_sample_match": case.is_calibrated_match,
                "desired_exposure": case.summary.get("desired_exposure"),
                "calibration_target": case.summary.get("calibration_target"),
                "calibration_achieved": case.summary.get("calibration_achieved"),
                "calibration_difference": case.summary.get("calibration_difference"),
                "calibration_achieved_run": case.summary.get("calibration_achieved_run"),
                "achieved_exposure_gap_vs_desired": case.summary.get(
                    "achieved_exposure_gap_vs_desired"
                ),
            }
        )
    return pd.DataFrame(rows)


def _equity_wide(cases: list[CaseRun]) -> pd.DataFrame:
    series: dict[str, pd.Series] = {}
    for case in cases:
        equity = case.result.equity.astype(float).copy()
        equity.index = pd.DatetimeIndex(equity.index)
        series[case.case_id] = equity
    wide = pd.concat(series, axis=1).sort_index()
    wide = wide.reindex(columns=[case.case_id for case in cases])
    wide.index.name = "timestamp"
    if wide.isna().any().any():
        raise ValueError("Equity matrix contains missing observations")
    return wide.reset_index()


def _write_csv(path: Path, frame: pd.DataFrame) -> dict[str, object]:
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_csv(path, index=False, date_format="%Y-%m-%d")
    return {
        "path": _relative_path(path),
        "rows": int(len(frame)),
        "columns": int(len(frame.columns)),
        "bytes": path.stat().st_size,
        "sha256": _sha256(path),
    }


def _analysis_tables(
    summary: pd.DataFrame,
    positions: pd.DataFrame,
    decisions: pd.DataFrame,
    fills: pd.DataFrame,
    equity: pd.DataFrame,
) -> dict[str, pd.DataFrame]:
    tables = concept_analysis.make_analysis(
        summary, positions, decisions, fills, equity
    )
    if not isinstance(tables, dict):
        raise TypeError("concept_analysis.make_analysis must return a dict")
    normalized: dict[str, pd.DataFrame] = {}
    for filename, frame in tables.items():
        if not isinstance(filename, str) or not filename.endswith(".csv"):
            raise ValueError(f"Invalid analysis filename: {filename!r}")
        if Path(filename).name != filename or filename in {"", ".", ".."}:
            raise ValueError(f"Analysis filename must be a plain CSV name: {filename!r}")
        if not isinstance(frame, pd.DataFrame):
            raise TypeError(f"Analysis table {filename} is not a DataFrame")
        normalized[filename] = frame
    return normalized


def _write_manifest(
    output_dir: Path,
    input_dir: Path,
    inputs: list[InputSpec],
    snapshot: dict[str, object],
    provenance: list[dict[str, object]],
    cases: list[CaseRun],
    outputs: list[dict[str, object]],
    analysis_outputs: list[dict[str, object]],
    validation: dict[str, object],
) -> Path:
    case_counts_by_asset: dict[str, dict[str, int]] = {}
    for symbol in SYMBOLS:
        asset_cases = [case for case in cases if case.symbol == symbol]
        case_counts_by_asset[symbol] = {
            "base_cases": sum(1 for case in asset_cases if not case.is_calibrated_match),
            "calibrated_matches": sum(
                1 for case in asset_cases if case.is_calibrated_match
            ),
            "total": len(asset_cases),
        }

    total_decisions = sum(len(case.decisions) for case in cases)
    total_fills = sum(len(case.fills) for case in cases)
    total_position_rows = sum(len(case.positions) for case in cases)
    manifest = {
        "schema_version": 1,
        "job_id": JOB_ID,
        "strategy_id": STRATEGY_ID,
        "revision": REVISION,
        "run_id": output_dir.name,
        "run_directory": _relative_path(output_dir),
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "executed_command": {
            "argv": list(sys.argv),
            "text": " ".join([sys.executable, *sys.argv]),
            "executable": sys.executable,
            "cwd": str(Path.cwd()),
            "input_dir": _relative_path(input_dir),
            "output_dir": _relative_path(output_dir),
        },
        "git": {**_git_metadata(), "dirty_code_sha256": _dirty_code_hashes()},
        "concept_module_sha256": _concept_module_hashes(),
        "environment": {
            "platform": platform.platform(),
            "versions": _versions(),
            "executable": sys.executable,
        },
        "config": {
            "initial_cash_usd": INITIAL_CASH,
            "fractional_shares": True,
            "start_date": str(START.date()),
            "end_date": str(END.date()),
            "dates_inclusive": True,
            "active_dates": int(len(inputs[0].calendar)),
            "declared_costs": {
                "fee_rate_per_side": FEE_RATE,
                "slippage_bps_per_side": SLIPPAGE_BPS,
                "slippage_price_rate_per_side": SLIPPAGE_RATE,
                "nominal_total_cost_rate_per_side": FEE_RATE + SLIPPAGE_RATE,
                "applied_to": "actual executed notional only",
            },
            "runtime_config": {
                "fee_rate": RUNTIME_CONFIG.fee_rate,
                "slippage_bps": RUNTIME_CONFIG.slippage_bps,
                "initial_performance": RUNTIME_CONFIG.initial_performance,
                "constrain_buys_to_cash": RUNTIME_CONFIG.constrain_buys_to_cash,
            },
            "assets": [
                {
                    "asset": spec.symbol,
                    "label": ASSET_LABELS[spec.symbol],
                    "symbol": spec.symbol,
                }
                for spec in inputs
            ],
            "base_cases": [
                {"label": label, "kind": kind, "fixed_target": fixed_target}
                for label, kind, fixed_target in BASE_CASES
            ],
            "calibration_bases": [
                {"label": label, "kind": kind} for label, kind in CALIBRATION_BASES
            ],
            "matched_fixed_targets": "calibrated ex post to base-case realised exposure",
            "cases_per_asset": CASES_PER_ASSET,
            "expected_total_cases": EXPECTED_TOTAL_CASES,
            "continuous_full_paths": True,
            "segments_restarted": False,
            "decision_calendar": "first active Close of each calendar month",
            "target_nav": "pretrade portfolio NAV at the same decision Close",
            "same_close_signal_execution": True,
            "next_open_execution": False,
            "cash_yield": 0.0,
            "external_cash_flows": None,
            "leverage": False,
        },
        "inputs": [
            {
                "symbol": spec.symbol,
                "asset": spec.symbol,
                "label": ASSET_LABELS[spec.symbol],
                "source_path": spec.relative,
                "sha256": spec.sha256,
                "bytes": spec.bytes,
                "rows": spec.rows,
                "columns": list(spec.columns),
                "coverage_start": str(spec.start.date()),
                "coverage_end": str(spec.end.date()),
                "calendar_sha256": _calendar_sha256(spec.calendar),
                "calendar_identical_across_assets": True,
            }
            for spec in inputs
        ],
        "source_snapshot": snapshot,
        "source_metadata": provenance,
        "counts": {
            "assets": len(inputs),
            "cases_total": len(cases),
            "base_cases": sum(1 for case in cases if not case.is_calibrated_match),
            "calibrated_matches": sum(
                1 for case in cases if case.is_calibrated_match
            ),
            "cases_by_asset": case_counts_by_asset,
            "decisions": int(total_decisions),
            "fills": int(total_fills),
            "position_rows": int(total_position_rows),
            "yearly_rows": int(
                sum(len(_yearly_frame(case)) for case in cases)
            ),
            "equity_rows": int(len(inputs[0].calendar)),
            "equity_case_columns": len(cases),
            "equity_table_columns_including_timestamp": len(cases) + 1,
            "output_files": len(outputs) + len(analysis_outputs),
        },
        "calibration": [
            {
                "case_id": case.case_id,
                "asset": case.asset,
                "kind": case.kind,
                "base_case_id": case.base_case_id,
                "desired_exposure": case.summary.get("desired_exposure"),
                "target": case.summary.get("calibration_target"),
                "achieved": case.summary.get("calibration_achieved"),
                "difference": case.summary.get("calibration_difference"),
                "difference_achieved_minus_desired": case.summary.get(
                    "calibration_difference_achieved_minus_desired"
                ),
                "achieved_run": case.summary.get("calibration_achieved_run"),
                "reconciliation_error": case.summary.get(
                    "calibration_reconciliation_error"
                ),
                "ex_post_full_sample_match": True,
            }
            for case in cases
            if case.is_calibrated_match
        ],
        "outputs": outputs,
        "analysis_outputs": analysis_outputs,
        "conventions": {
            "exposure": (
                "avg_actual_exposure is the equal-weight mean of daily quantity * Close "
                "/ pretrade NAV over every active date on the continuous path."
            ),
            "calibration": (
                "For each dynamic case the runner passes that case's full-sample mean "
                "actual exposure to concept_engine.calibrate(), then runs FIX at the "
                "returned target. This is an ex-post, full-sample-matched comparator."
            ),
            "turnover": (
                "sum(abs(executed fill_price * quantity)) over all buys and sells divided "
                "by mean daily Runtime equity, annualized by 365.25 / elapsed calendar days."
            ),
            "fee": "Runtime fee = abs(fill_price * quantity) * 0.00015 per fill.",
            "slippage": (
                "Buy fill = reference * 1.00035; sell fill = reference * 0.99965. "
                "Archived slippage = abs(fill_price - reference_price) * quantity."
            ),
            "cost_total": "fee + slippage on actual traded notional only.",
            "ffn": (
                "FFN calc_stats() supplies total_return, cagr, daily_vol, daily_sharpe, "
                "daily_sortino, max_drawdown and calmar."
            ),
            "equity": "Runtime equity in USD; the wide matrix has timestamp plus one column per case.",
            "same_close": (
                "Signals and executions use the same active Close. This is a comparability "
                "assumption, not an intraday or next-open claim."
            ),
        },
        "caveats": [
            "Full-sample exposure-matched fixed cases are EX-POST only: the target is calibrated from realised whole-sample exposure and is not an implementable ex-ante rule.",
            "Every case follows its continuous full daily path from 2007-01-03 through 2026-11-20; no segment is restarted or spliced.",
            "Signals and fills share the same Close. No next-open execution was modelled, so reported results are sensitive to that assumption.",
            "USO is an oil-futures fund, not spot oil. Futures roll, tracking and reverse splits affect returns; Yahoo adjusted history incorporates the 2020-04-29 0.125 reverse split and adjusted volume is not raw trading volume.",
            "Adjusted OHLC embeds split and dividend adjustment; no separate dividend cash flows are simulated.",
            "Results are in-sample for the frozen history and do not establish out-of-sample skill.",
            "Each asset is an independent single-asset portfolio; no combined portfolio, leverage, cash yield or risk overlay is modelled.",
            "No network access is used by this runner; inputs are the frozen CSVs and are copied byte-for-byte.",
        ],
        "validation": validation,
    }
    path = output_dir / "manifest.json"
    path.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    return path


def run_study(
    input_dir: Path,
    output_dir: Path,
    *,
    observer_factory: CaseObserverFactory | None = None,
    finish_case: CaseFinishCallback | None = None,
) -> dict[str, Path]:
    input_dir = input_dir.resolve()
    output_dir = output_dir.resolve()
    if output_dir.exists():
        if not output_dir.is_dir():
            raise FileExistsError(f"Output path is not a directory: {output_dir}")
        if any(output_dir.iterdir()):
            raise FileExistsError(f"Output directory already exists and is not empty: {output_dir}")
    else:
        output_dir.mkdir(parents=True)

    inputs = _load_inputs(input_dir)
    snapshot = _archive_source_snapshot(input_dir, output_dir)
    provenance = _read_provenance(input_dir, snapshot)
    cases = _run_cases(
        inputs,
        observer_factory=observer_factory,
        finish_case=finish_case,
    )

    summary = pd.DataFrame([case.summary for case in cases]).sort_values(
        "case_index", kind="stable"
    ).reset_index(drop=True)
    positions = _concat(
        [case.positions for case in cases],
        ["case_id", "asset", "symbol", "kind", "case_label", *POSITION_COLUMNS],
    )
    decisions = _concat(
        [case.decisions for case in cases],
        ["case_id", "asset", "symbol", "kind", "case_label", *DECISION_COLUMNS],
    )
    fills = _concat(
        [case.fills for case in cases],
        ["case_id", "asset", "symbol", "kind", "case_label", *FILL_COLUMNS],
    )
    yearly = pd.concat([_yearly_frame(case) for case in cases], ignore_index=True)
    equity = _equity_wide(cases)
    catalog = _case_catalog(cases)

    outputs: list[dict[str, object]] = []
    from importlib import import_module

    lite_names = import_module(f"{__package__}.concept_lite")
    outputs.append(_write_csv(output_dir / lite_names.SUMMARY_FILENAME, summary))
    outputs.append(_write_csv(output_dir / lite_names.POSITIONS_FILENAME, positions))
    outputs.append(_write_csv(output_dir / lite_names.TARGETS_FILENAME, decisions))
    outputs.append(_write_csv(output_dir / lite_names.FILLS_FILENAME, fills))
    outputs.append(_write_csv(output_dir / lite_names.YEARLY_FILENAME, yearly))
    outputs.append(_write_csv(output_dir / lite_names.EQUITY_FILENAME, equity))
    outputs.append(_write_csv(output_dir / lite_names.CATALOG_FILENAME, catalog))

    analysis_tables = _analysis_tables(summary, positions, decisions, fills, equity)
    core_names = {item["path"].rsplit("/", 1)[-1] for item in outputs}
    skipped_tables = sorted(core_names & set(analysis_tables))
    analysis_outputs: list[dict[str, object]] = []
    for filename in sorted(set(analysis_tables) - core_names):
        analysis_outputs.append(
            _write_csv(output_dir / filename, analysis_tables[filename])
        )

    validation = {
        "assets": len(inputs),
        "expected_cases": EXPECTED_TOTAL_CASES,
        "executed_cases": len(cases),
        "unique_case_ids": int(len({case.case_id for case in cases})),
        "all_calendars_identical": True,
        "all_inputs_start": str(START.date()),
        "all_inputs_end": str(END.date()),
        "all_ohlc_finite_positive": True,
        "all_runtime_equity_reconciled": True,
        "all_position_calendars_exact": True,
        "all_calibrations_reconciled": True,
        "base_cases": sum(1 for case in cases if not case.is_calibrated_match),
        "calibrated_matches": sum(1 for case in cases if case.is_calibrated_match),
        "decisions": int(sum(len(case.decisions) for case in cases)),
        "fills": int(sum(len(case.fills) for case in cases)),
        "position_rows": int(sum(len(case.positions) for case in cases)),
        "summary_rows": int(len(summary)),
        "catalog_rows": int(len(catalog)),
        "equity_rows": int(len(equity)),
        "equity_table_columns": int(len(equity.columns)),
        "equity_case_columns": int(len(equity.columns) - 1),
        "analysis_tables": int(len(analysis_outputs)),
        "analysis_core_filename_collisions_skipped": skipped_tables,
        "source_snapshot_files": int(snapshot["file_count"]),
        "source_snapshot_byte_for_byte": True,
    }
    manifest_path = _write_manifest(
        output_dir,
        input_dir,
        inputs,
        snapshot,
        provenance,
        cases,
        outputs,
        analysis_outputs,
        validation,
    )

    result: dict[str, Path] = {
        "run_directory": output_dir,
        "manifest": manifest_path,
    }
    for item in [*outputs, *analysis_outputs]:
        path = Path(str(item["path"]))
        result[path.name] = path.resolve() if path.is_absolute() else (REPO_ROOT / path).resolve()
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Run the 2007-2026 eight-asset concept study: six base cases and "
            "three ex-post calibrated fixed matches per asset (72 cases)."
        )
    )
    parser.add_argument(
        "--input-dir",
        type=Path,
        default=DEFAULT_INPUT_DIR,
        help="Frozen directory containing the eight per-symbol CSVs.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="New output directory; must not exist or must be empty.",
    )
    args = parser.parse_args(argv)
    result = run_study(args.input_dir, args.output_dir)
    print(json.dumps({key: str(value) for key, value in result.items()}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
