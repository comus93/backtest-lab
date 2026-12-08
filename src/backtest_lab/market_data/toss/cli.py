"""Command-line collection and read-only DuckDB queries for TOSS bars."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from backtest_lab.market_data.toss.client import TossClient
from backtest_lab.market_data.toss.loader import TossIncrementalLoader, TossLoaderConfig, read_bars

DEFAULT_ROOT = Path(r"D:\WORKSPACE\DB\market-data")


def collect_command(args: argparse.Namespace) -> int:
    client = TossClient()
    loader = TossIncrementalLoader(client, TossLoaderConfig(Path(args.output_root), interval=args.interval, request_count=args.count))
    report = loader.collect(args.symbols, args.start, args.end, force_refresh=args.force_refresh)
    payload = report.to_dict()
    if args.report:
        path = Path(args.report)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
    return 1 if report.errors else 0


def query_command(args: argparse.Namespace) -> int:
    frame = read_bars(args.output_root, args.symbol, args.start, args.end, interval=args.interval)
    preview = frame.head(5).copy()
    preview["timestamp"] = preview["timestamp"].astype(str)
    print(json.dumps({
        "rows": len(frame),
        "actual_start": str(frame["timestamp"].min()) if not frame.empty else None,
        "actual_end": str(frame["timestamp"].max()) if not frame.empty else None,
        "sample": preview.to_dict(orient="records"),
    }, ensure_ascii=False, indent=2, default=str))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="TOSS 1m/1d market-data loader (no order endpoints)")
    subparsers = parser.add_subparsers(dest="command", required=True)
    collect = subparsers.add_parser("collect", help="Incrementally collect raw Parquet")
    collect.add_argument("--symbols", nargs="+", required=True)
    collect.add_argument("--start", required=True, help="Inclusive YYYY-MM-DD")
    collect.add_argument("--end", required=True, help="Inclusive YYYY-MM-DD")
    collect.add_argument("--interval", choices=["1m", "1d"], default="1m")
    collect.add_argument("--output-root", default=str(DEFAULT_ROOT))
    collect.add_argument("--count", type=int, default=200, help="Candles per request, 1..200")
    collect.add_argument("--force-refresh", action="store_true", help="Refetch completed days; conflicts still fail")
    collect.add_argument("--report", help="Optional JSON report path outside the raw tree")
    collect.set_defaults(func=collect_command)
    query = subparsers.add_parser("query", help="Read raw bars with DuckDB")
    query.add_argument("--interval", choices=["1m", "1d"], default="1m")
    query.add_argument("--symbol", required=True)
    query.add_argument("--start", required=True)
    query.add_argument("--end", required=True)
    query.add_argument("--output-root", default=str(DEFAULT_ROOT))
    query.set_defaults(func=query_command)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
