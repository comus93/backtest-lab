from __future__ import annotations

import argparse
import json
import re
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Callable

import pandas as pd

from backtest_lab.core import RuntimeConfig
from backtest_lab.data import DataSource, MarketDataConfig, load_market_data
from backtest_lab.settings import ExecutionSettings
from backtest_lab.strategies.sp500_top2_market_cap.r01 import (
    END_EXCLUSIVE as TOP2_END_EXCLUSIVE,
    REQUIRED_COLUMNS as TOP2_REQUIRED_COLUMNS,
    START as TOP2_START,
    run_pilot as run_top2_baseline,
)
from backtest_lab.strategies.tripod_nasdaq_leverage.r01 import (
    find_active_start as find_tripod_active_start,
    run_pilot as run_tripod_baseline,
    run_sensitivity_pilot as run_tripod_sensitivity,
)
from backtest_lab.strategies.us_market_cap_leaders.evaluation import (
    run_baseline as run_market_cap_leaders_baseline,
    run_window_sensitivity as run_market_cap_leaders_window_sensitivity,
)
from backtest_lab.strategies.us_market_cap_leaders.r01 import (
    END_EXCLUSIVE as MARKET_CAP_LEADERS_END_EXCLUSIVE,
    PRICE_START as MARKET_CAP_LEADERS_PRICE_START,
    REQUIRED_COLUMNS as MARKET_CAP_LEADERS_REQUIRED_COLUMNS,
    find_active_start as find_market_cap_leaders_active_start,
)
from backtest_lab.strategies.psar_segment_duration.data import load_fdr_prices
from backtest_lab.strategies.psar_segment_duration.r01 import run_pilot as run_psar_baseline
from backtest_lab.tripod_nasdaq_leverage_pilot import load_tripod_prices
from backtest_lab.strategies.multi_asset_weekly_sma.data import load_price_snapshot
from backtest_lab.strategies.multi_asset_weekly_sma.r01 import (
    START as SMA_START, END as SMA_END, run_pilot as run_multi_asset_weekly_sma,
)

from backtest_lab.strategies.gold_trend_research.r01 import load_gold_prices, run_gold, load_expanded_prices, run_expanded, load_assets
from backtest_lab.strategies.gold_trend_research.r01 import (
    load_line_break_snapshot, run_line_break_sensitivity, LB_ASSETS, LB_OUTPUT_FILES,
    load_gold_cash_snapshot, run_gold_cash_monthly, GOLD_CASH_OUTPUT_FILES,
    load_monthly_trend_snapshot, run_monthly_trend_comparison, MONTHLY_TREND_ASSETS, MONTHLY_TREND_OUTPUT_FILES,
    run_monthly_candidates, MONTHLY_CANDIDATE_OUTPUT_FILES,
)

REQUEST_ID_RE = re.compile(r"^(?P<date>\d{8})T\d{6}(?:[+-]\d{4}|Z)?$")
RUN_ID_RE_TEMPLATE = r"^{date}-(\d{{4}})$"

TRIPOD_OUTPUT_FILES = (
    "input_prices.csv",
    "ffn_stats.csv",
    "performance_summary.csv",
    "equity_curves.csv",
    "daily_signals.csv",
    "regime_summary.csv",
    "yearly_performance.csv",
    "exposure.csv",
)

TOP2_OUTPUT_FILES = (
    "input_prices.csv",
    "ffn_stats.csv",
    "performance_summary.csv",
    "equity_curves.csv",
    "yearly_performance.csv",
    "annual_selections.csv",
    "fills.csv",
)

MARKET_CAP_LEADERS_BASELINE_OUTPUT_FILES = (
    "input_prices.csv",
    "ffn_stats.csv",
    "performance_summary.csv",
    "equity_curves.csv",
    "yearly_performance.csv",
    "quarterly_rankings.csv",
    "quarterly_selections.csv",
    "fills.csv",
)

MARKET_CAP_LEADERS_WINDOW_OUTPUT_FILES = (
    "input_prices.csv",
    "quarterly_rankings.csv",
    "window_performance.csv",
    "rolling_summary.csv",
    "start_end_cagr_top1_pct.csv",
    "start_end_cagr_top2_pct.csv",
    "start_end_cagr_spy_pct.csv",
    "start_end_cagr_qqq_pct.csv",
)

SMA_OUTPUT_FILES = (
    "input_prices.csv", "asset_manifest.csv", "performance_summary.csv",
    "ffn_stats.csv", "equity_curves.csv", "daily_signals.csv",
    "fills.csv", "instrument_coverage.csv", "yearly_performance.csv",
    "monthly_performance.csv", "line_break_signals.csv",
)

PSAR_OUTPUT_FILES = (
    "input_prices.csv",
    "ffn_stats.csv",
    "performance_summary.csv",
    "equity_curves.csv",
    "daily_signals.csv",
    "segment_summary.csv",
    "yearly_performance.csv",
    "fills.csv",
)


@dataclass(frozen=True)
class BacktestRequest:
    request_id: str
    strategy_id: str
    revision: str
    mode: str
    start: str = "2009-01-01"
    end: str | None = None

    @property
    def request_date(self) -> str:
        match = REQUEST_ID_RE.match(self.request_id)
        if not match:
            raise ValueError(
                "request_id must use YYYYMMDDTHHMMSS+ZZZZ, YYYYMMDDTHHMMSSZ, or equivalent format."
            )
        return match.group("date")


Runner = Callable[[pd.DataFrame, pd.Timestamp, RuntimeConfig], object]


def _tripod_baseline(prices: pd.DataFrame, active_start: pd.Timestamp, config: RuntimeConfig):
    return run_tripod_baseline(prices, start=active_start, config=config)


def _tripod_sensitivity(prices: pd.DataFrame, active_start: pd.Timestamp, config: RuntimeConfig):
    return run_tripod_sensitivity(prices, start=active_start, config=config)


def _top2_baseline(prices: pd.DataFrame, active_start: pd.Timestamp, config: RuntimeConfig):
    return run_top2_baseline(prices, start=active_start, config=config)


def _market_cap_leaders_baseline(prices: pd.DataFrame, active_start: pd.Timestamp, config: RuntimeConfig):
    return run_market_cap_leaders_baseline(prices, start=active_start, config=config)


def _market_cap_leaders_window_sensitivity(
    prices: pd.DataFrame, active_start: pd.Timestamp, config: RuntimeConfig
):
    return run_market_cap_leaders_window_sensitivity(prices, start=active_start, config=config)


def _psar_baseline(prices: pd.DataFrame, active_start: pd.Timestamp, config: RuntimeConfig):
    return run_psar_baseline(prices, config=config)


def _psar_long_only(prices: pd.DataFrame, active_start: pd.Timestamp, config: RuntimeConfig):
    return run_psar_baseline(prices, config=config, long_only=True)


def _sma_baseline(prices: pd.DataFrame, active_start: pd.Timestamp, config: RuntimeConfig):
    return run_multi_asset_weekly_sma(prices, start=SMA_START, end=SMA_END, config=config)


def _sma_reference(prices: pd.DataFrame, active_start: pd.Timestamp, config: RuntimeConfig):
    return run_multi_asset_weekly_sma(prices, start=SMA_START, end=SMA_END, config=config,
                                      reference_only=True)


def _gold_reference(prices: pd.DataFrame, active_start: pd.Timestamp, config: RuntimeConfig):
    result = run_gold(prices, start=SMA_START, end=SMA_END, config=config)
    parent = pd.read_csv("runs/multi_asset_weekly_sma/r01/20261127-0008/assets/gold/performance_summary.csv")
    current = result.tables["performance_summary.csv"]
    metrics = ["total_return", "cagr", "sharpe", "max_drawdown"]
    audit = parent[["strategy", *metrics]].merge(current[["strategy", *metrics]],
        on="strategy", validate="one_to_one", suffixes=("_parent", "_current"))
    if len(audit) != len(parent):
        raise ValueError("Missing inherited gold comparator")
    for metric in metrics:
        audit[metric + "_difference"] = audit[metric + "_current"] - audit[metric + "_parent"]
    result.tables["parent_control_comparison.csv"] = audit
    return result


def _gold_expanded(prices: pd.DataFrame, active_start: pd.Timestamp, config: RuntimeConfig):
    result=run_expanded(prices,start=SMA_START,end=SMA_END,config=config)
    for asset in load_assets():
        key=asset["id"]
        root=f"assets/{key}/"
        parent=pd.read_csv(f"runs/multi_asset_weekly_sma/r01/20261127-0008/assets/{key}/performance_summary.csv")
        current=result.tables[root+"performance_summary.csv"]
        metrics=["total_return","cagr","sharpe","max_drawdown"]
        audit=parent[["strategy",*metrics]].merge(current[["strategy",*metrics]],on="strategy",
            validate="one_to_one",suffixes=("_parent","_current"))
        if len(audit)!=len(parent):
            raise ValueError(f"Missing inherited comparator: {key}")
        for metric in metrics:
            audit[metric+"_difference"]=audit[metric+"_current"]-audit[metric+"_parent"]
        result.tables[root+"parent_control_comparison.csv"]=audit
    return result


def _gold_line_break_sensitivity(prices: pd.DataFrame, active_start: pd.Timestamp, config: RuntimeConfig):
    return run_line_break_sensitivity(prices, start=SMA_START, end=SMA_END, config=config)


def _gold_cash_monthly(prices, active_start, config):
    return run_gold_cash_monthly(prices, start=SMA_START, end=SMA_END, config=config)


def _monthly_candidates(prices, active_start, config):
    return run_monthly_candidates(prices, start=SMA_START, end=SMA_END, config=config)


def _monthly_trend(prices, active_start, config):
    return run_monthly_trend_comparison(prices, start=SMA_START, end=SMA_END, config=config)


GOLD_OUTPUT_FILES = ("input_prices.csv", "performance_summary.csv", "ffn_stats.csv",
    "equity_curves.csv", "daily_signals.csv", "fills.csv", "yearly_performance.csv",
    "monthly_performance.csv", "line_break_signals.csv", "sma_signals.csv", "heikin_ashi_signals.csv",
    "parent_control_comparison.csv")

ALLOWED_RUNNERS: dict[tuple[str, str, str], Runner] = {
    ("gold_trend_research", "r01", "reference"): _gold_reference,
    ("gold_trend_research", "r01", "gold_cash_monthly"): _gold_cash_monthly,
    ("gold_trend_research", "r01", "monthly_trend"): _monthly_trend,
    ("gold_trend_research", "r01", "monthly_candidates"): _monthly_candidates,
    ("gold_trend_research", "r01", "expanded"): _gold_expanded,
    ("gold_trend_research", "r01", "line_break_sensitivity"): _gold_line_break_sensitivity,
    ("multi_asset_weekly_sma", "r01", "reference"): _sma_reference,
    ("multi_asset_weekly_sma", "r01", "baseline"): _sma_baseline,
    ("tripod_nasdaq_leverage", "r01", "baseline"): _tripod_baseline,
    ("tripod_nasdaq_leverage", "r01", "sensitivity"): _tripod_sensitivity,
    ("sp500_top2_market_cap", "r01", "baseline"): _top2_baseline,
    ("us_market_cap_leaders", "r01", "baseline"): _market_cap_leaders_baseline,
    ("us_market_cap_leaders", "r01", "window_sensitivity"): _market_cap_leaders_window_sensitivity,
    ("psar_segment_duration", "r01", "baseline"): _psar_baseline,
    ("psar_segment_duration", "r01", "long_only"): _psar_long_only,
}

REQUIRED_OUTPUTS_BY_KEY: dict[tuple[str, str, str], tuple[str, ...]] = {
    ("gold_trend_research", "r01", "reference"): GOLD_OUTPUT_FILES,
    ("gold_trend_research", "r01", "monthly_candidates"): ("input_prices.csv", *tuple(
        f"monthly_candidates/{key}/{name}" for key,_ in MONTHLY_TREND_ASSETS for name in MONTHLY_CANDIDATE_OUTPUT_FILES)),
    ("gold_trend_research", "r01", "monthly_trend"): ("input_prices.csv", *tuple(
        f"monthly_trend/{key}/{name}" for key,_ in MONTHLY_TREND_ASSETS for name in MONTHLY_TREND_OUTPUT_FILES)),
    ("gold_trend_research", "r01", "gold_cash_monthly"): ("input_prices.csv", *tuple(
        f"gold_cash_monthly/{name}" for name in GOLD_CASH_OUTPUT_FILES)),
    ("gold_trend_research", "r01", "line_break_sensitivity"): ("input_prices.csv", *tuple(
        f"line_break_sensitivity/{key}/{name}" for key, _, _ in LB_ASSETS for name in LB_OUTPUT_FILES)),
    ("gold_trend_research", "r01", "expanded"): ("input_prices.csv", *tuple(
        f"assets/{a['id']}/{name}" for a in load_assets() for name in GOLD_OUTPUT_FILES)),
    ("multi_asset_weekly_sma", "r01", "reference"): SMA_OUTPUT_FILES,
    ("multi_asset_weekly_sma", "r01", "baseline"): SMA_OUTPUT_FILES,
    ("tripod_nasdaq_leverage", "r01", "baseline"): TRIPOD_OUTPUT_FILES,
    ("tripod_nasdaq_leverage", "r01", "sensitivity"): TRIPOD_OUTPUT_FILES,
    ("sp500_top2_market_cap", "r01", "baseline"): TOP2_OUTPUT_FILES,
    ("us_market_cap_leaders", "r01", "baseline"): MARKET_CAP_LEADERS_BASELINE_OUTPUT_FILES,
    ("us_market_cap_leaders", "r01", "window_sensitivity"): MARKET_CAP_LEADERS_WINDOW_OUTPUT_FILES,
    ("psar_segment_duration", "r01", "baseline"): PSAR_OUTPUT_FILES,
    ("psar_segment_duration", "r01", "long_only"): PSAR_OUTPUT_FILES,
}


def load_request(path: str | Path) -> BacktestRequest:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    required = {"request_id", "strategy_id", "revision", "mode"}
    missing = sorted(required - data.keys())
    if missing:
        raise ValueError(f"Missing request fields: {missing}")

    request = BacktestRequest(
        request_id=str(data["request_id"]),
        strategy_id=str(data["strategy_id"]),
        revision=str(data["revision"]),
        mode=str(data["mode"]),
        start=str(data.get("start") or "2009-01-01"),
        end=str(data["end"]) if data.get("end") else None,
    )
    _ = request.request_date
    key = (request.strategy_id, request.revision, request.mode)
    if key not in ALLOWED_RUNNERS:
        allowed = ", ".join("/".join(item) for item in sorted(ALLOWED_RUNNERS))
        raise ValueError(f"Unsupported backtest request {key}. Allowed: {allowed}")

    if key == ("sp500_top2_market_cap", "r01", "baseline"):
        if request.start != TOP2_START or request.end != TOP2_END_EXCLUSIVE:
            raise ValueError(
                f"sp500_top2_market_cap/r01 fixed period is start={TOP2_START}, end={TOP2_END_EXCLUSIVE}."
            )
    if request.strategy_id == "us_market_cap_leaders" and request.revision == "r01":
        if request.start != MARKET_CAP_LEADERS_PRICE_START or request.end != MARKET_CAP_LEADERS_END_EXCLUSIVE:
            raise ValueError(
                "us_market_cap_leaders/r01 fixed price coverage is "
                f"start={MARKET_CAP_LEADERS_PRICE_START}, end={MARKET_CAP_LEADERS_END_EXCLUSIVE}."
            )
    if key[:2] in (("multi_asset_weekly_sma", "r01"), ("gold_trend_research", "r01")):
        if request.start != SMA_START or request.end != SMA_END:
            raise ValueError(f"{request.strategy_id}/r01 fixed dates: {SMA_START} to {SMA_END} (exclusive)")
    return request


def next_run_id(runs_root: str | Path, request: BacktestRequest) -> str:
    revision_dir = Path(runs_root) / request.strategy_id / request.revision
    pattern = re.compile(RUN_ID_RE_TEMPLATE.format(date=request.request_date))
    serials: list[int] = []
    if revision_dir.exists():
        for child in revision_dir.iterdir():
            if not child.is_dir():
                continue
            match = pattern.match(child.name)
            if match:
                serials.append(int(match.group(1)))
    serial = max(serials, default=0) + 1
    return f"{request.request_date}-{serial:04d}"


def _load_prices(request: BacktestRequest) -> pd.DataFrame:
    if request.strategy_id == "gold_trend_research" and request.revision == "r01":
        if request.mode == "monthly_candidates":
            return load_monthly_trend_snapshot()
        if request.mode == "monthly_trend":
            return load_monthly_trend_snapshot()
        if request.mode == "gold_cash_monthly":
            return load_gold_cash_snapshot()
        if request.mode == "line_break_sensitivity":
            return load_line_break_snapshot()
        if request.mode == "expanded":
            return load_expanded_prices(start="2016-01-01",end=SMA_END)
        return load_gold_prices(start="2016-01-01", end=SMA_END)
    if request.strategy_id == "multi_asset_weekly_sma" and request.revision == "r01":
        return load_price_snapshot(start="2016-01-01", end=SMA_END, reference_only=request.mode == "reference")
    if request.strategy_id == "psar_segment_duration" and request.revision == "r01":
        if request.end is None:
            raise ValueError("psar_segment_duration/r01 requires an explicit end date.")
        return load_fdr_prices("2006-01-01", request.end)
    if request.strategy_id == "tripod_nasdaq_leverage" and request.revision == "r01":
        end = request.end or str(date.today() + timedelta(days=1))
        return load_tripod_prices(request.start, end)

    if request.strategy_id == "sp500_top2_market_cap" and request.revision == "r01":
        if request.end is None:
            raise ValueError("sp500_top2_market_cap/r01 requires an explicit end date.")
        return load_market_data(
            TOP2_REQUIRED_COLUMNS,
            request.start,
            request.end,
            config=MarketDataConfig(
                source=DataSource.YAHOO_FINANCE,
                price_column="AdjClose",
            ),
        )

    if request.strategy_id == "us_market_cap_leaders" and request.revision == "r01":
        if request.end is None:
            raise ValueError("us_market_cap_leaders/r01 requires an explicit end date.")
        return load_market_data(
            MARKET_CAP_LEADERS_REQUIRED_COLUMNS,
            request.start,
            request.end,
            config=MarketDataConfig(
                source=DataSource.YAHOO_FINANCE,
                price_column="AdjClose",
            ),
        )

    raise ValueError(f"No market-data loader registered for {request.strategy_id}/{request.revision}")


def _active_start(request: BacktestRequest, prices: pd.DataFrame) -> pd.Timestamp:
    if request.strategy_id == "gold_trend_research" and request.revision == "r01":
        return pd.Timestamp(SMA_START)
    if request.strategy_id == "multi_asset_weekly_sma" and request.revision == "r01":
        return pd.Timestamp(SMA_START)
    if request.strategy_id == "psar_segment_duration" and request.revision == "r01":
        return pd.Timestamp(prices.index[0])
    if request.strategy_id == "tripod_nasdaq_leverage" and request.revision == "r01":
        return find_tripod_active_start(prices)
    if request.strategy_id == "sp500_top2_market_cap" and request.revision == "r01":
        return pd.Timestamp(prices.index[0])
    if request.strategy_id == "us_market_cap_leaders" and request.revision == "r01":
        return find_market_cap_leaders_active_start(prices)
    raise ValueError(f"No active-start resolver registered for {request.strategy_id}/{request.revision}")


def _write_manifest(
    path: str | Path,
    request: BacktestRequest,
    run_id: str,
    output_dir: Path,
    output_files: list[str],
) -> None:
    lines = [
        "# Latest Backtest Result",
        "",
        "status: success",
        f"request_id: {request.request_id}",
        f"strategy_id: {request.strategy_id}",
        f"revision: {request.revision}",
        f"mode: {request.mode}",
        f"run_id: {run_id}",
        "",
        "output_directory:",
        f"`{output_dir.as_posix()}/`",
        "",
        "default_outputs:",
    ]
    lines.extend(f"- `{name}`" for name in output_files)
    lines.extend(
        [
            "",
            "report_url: pending",
            "",
            "> 이 파일은 성과 수치를 복사해 두는 보고서가 아니라 최신 자동 실행의 output 위치와 파일명을 가리키는 manifest다.",
            "> LLM은 위 raw output을 직접 읽어 사용자에게 분석하며, analysis report는 사용자 요청 후 별도로 작성한다.",
            "",
        ]
    )
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text("\n".join(lines), encoding="utf-8")


def execute_request(
    request_path: str | Path = "automation/backtest-request.json",
    runs_root: str | Path = "runs",
    result_path: str | Path = "automation/backtest-result.md",
) -> Path:
    request = load_request(request_path)
    key = (request.strategy_id, request.revision, request.mode)
    run_id = next_run_id(runs_root, request)
    output_dir = Path(runs_root) / request.strategy_id / request.revision / run_id
    if output_dir.exists():
        raise FileExistsError(f"Refusing to overwrite existing run directory: {output_dir}")
    output_dir.mkdir(parents=True, exist_ok=False)

    prices = _load_prices(request)
    if prices.empty:
        raise ValueError("No market data returned for request.")
    prices.to_csv(output_dir / "input_prices.csv", index=True, index_label="timestamp")

    active_start = _active_start(request, prices)
    settings = ExecutionSettings.from_env()
    runtime_config = RuntimeConfig(
        fee_rate=settings.fee_rate,
        slippage_bps=settings.slippage_bps,
    )
    runner = ALLOWED_RUNNERS[key]
    outputs = runner(prices, active_start, runtime_config)
    written = outputs.write_csv(output_dir)

    output_files = ["input_prices.csv", *sorted(path.relative_to(output_dir).as_posix() for path in written.values())]
    required_outputs = REQUIRED_OUTPUTS_BY_KEY[key]
    missing = [name for name in required_outputs if name not in output_files]
    if missing:
        raise RuntimeError(f"Required output files were not produced: {missing}")

    _write_manifest(result_path, request, run_id, output_dir, output_files)
    print(f"run_id={run_id}")
    print(f"output_directory={output_dir.as_posix()}")
    print(f"active_start={active_start.date()}")
    print(f"coverage_start={prices.index.min().date()}")
    print(f"coverage_end={prices.index.max().date()}")
    return output_dir


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("request_path", nargs="?", default="automation/backtest-request.json")
    parser.add_argument("--runs-root", default="runs")
    parser.add_argument("--result-path", default="automation/backtest-result.md")
    args = parser.parse_args()
    execute_request(args.request_path, runs_root=args.runs_root, result_path=args.result_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
