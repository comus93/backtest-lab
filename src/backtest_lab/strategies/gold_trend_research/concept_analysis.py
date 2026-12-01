"""Comparative analysis for the 2007-2026 Concept study.

The module consumes the long audit frames produced by
``concept_engine.run_case`` (after the runner has appended ``case_id`` and
``asset``) plus the runner's wide equity table and case summary.  It does not
run a strategy and never re-simulates a path: every period statistic is read
from the single continuous equity curve.

Definitions
-----------
``actual_weight``
    Post-trade market value of the asset divided by NAV on that close.
``prior actual exposure``
    ``actual_weight`` shifted one observation forward, so the exposure carried
    from ``t-1`` close to ``t`` close is paired with the asset return at ``t``.
``up capture`` / ``down capture``
    Return-weighted exposure capture.  With ``w`` the prior actual exposure and
    ``r`` the asset daily return::

        up_capture   = sum_{r>0} w * r / sum_{r>0} r
        down_capture = sum_{r<0} w * r / sum_{r<0} r

    The down ratio is positive when both sums are negative.  A zero (or
    non-finite) denominator yields ``NaN``.  Fees are deliberately excluded:
    this is an exposure diagnostic, not a net-of-cost attribution.
``covariance_252_pop``
    ``252 * population_covariance(prior actual exposure, asset daily return)``
    (``ddof=0``).  This is a diagnostic of the exposure/return joint path, not
    an alpha estimate.
``MATCH_*``
    Fixed-target cases calibrated to a strategy's *full-sample* average actual
    exposure.  That target is measured with hindsight, so every ``MATCH_*``
    comparison is ex-post and must not be read as an investable control.
Period segments
    Annual buckets and the fixed chronological segments 2007-2011, 2012-2016,
    2017-2021 and 2022-2026.  A period return is
    ``NAV(period_end) / NAV(previous point before period_start) - 1`` and the
    drawdown path includes that prior anchor, so no period resets NAV to 100.
    The first study period has no prior NAV, so it anchors at the pre-trade
    starting capital of $1,000,000 (which captures the initial fill cost)
    without counting that synthetic anchor as an active trading day.
    Periods truncated by the available sample are labelled ``(partial)``.
"""
from __future__ import annotations

import re

import numpy as np
import pandas as pd

__all__ = ["make_analysis"]

TRADING_DAYS = 252.0
DAYS_PER_YEAR = 365.25
INITIAL_NAV = 1_000_000.0
PARTIAL_TOLERANCE = pd.Timedelta(days=7)

TREND_KINDS = ("TREND2", "CONTRA2", "TREND25")

SEGMENTS = (
    ("2007-2011", pd.Timestamp("2007-01-01"), pd.Timestamp("2011-12-31")),
    ("2012-2016", pd.Timestamp("2012-01-01"), pd.Timestamp("2016-12-31")),
    ("2017-2021", pd.Timestamp("2017-01-01"), pd.Timestamp("2021-12-31")),
    ("2022-2026", pd.Timestamp("2022-01-01"), pd.Timestamp("2026-12-31")),
)

COMPARATIVE_COLUMNS = [
    "asset",
    "comparison",
    "left_kind",
    "right_kind",
    "left_case_id",
    "right_case_id",
    "cagr_left",
    "cagr_right",
    "cagr_diff",
    "max_drawdown_left",
    "max_drawdown_right",
    "max_drawdown_diff",
    "sharpe_left",
    "sharpe_right",
    "sharpe_diff",
    "avg_exposure_left",
    "avg_exposure_right",
    "avg_exposure_diff",
    "matched_is_ex_post",
]

CAPTURE_COLUMNS = [
    "case_id",
    "asset",
    "kind",
    "up_days",
    "down_days",
    "up_exposure_return",
    "up_asset_return",
    "up_capture",
    "down_exposure_return",
    "down_asset_return",
    "down_capture",
]

COVARIANCE_COLUMNS = [
    "case_id",
    "asset",
    "kind",
    "observations",
    "prior_exposure_mean",
    "asset_return_mean",
    "prior_exposure_std_pop",
    "asset_return_std_pop",
    "covariance_daily_pop",
    "covariance_252_pop",
    "correlation",
]

FILL_REGIME_COLUMNS = [
    "case_id",
    "asset",
    "kind",
    "sampled_return_sign",
    "fill_count",
    "buys",
    "sells",
    "buy_notional",
    "sell_notional",
    "total_notional",
]

ANNUAL_COLUMNS = [
    "case_id",
    "asset",
    "kind",
    "year",
    "period_label",
    "start",
    "end",
    "return",
    "cagr",
    "max_drawdown",
    "sharpe",
    "avg_exposure",
    "n_days",
    "n_months",
    "is_partial",
]

SEGMENT_COLUMNS = [
    "case_id",
    "asset",
    "kind",
    "segment",
    "period_label",
    "start",
    "end",
    "return",
    "cagr",
    "max_drawdown",
    "sharpe",
    "avg_exposure",
    "n_days",
    "n_months",
    "is_partial",
]

_RETURN_SIGNS = ("positive", "negative", "zero", "unclassified")


def _canonical(value: object) -> str:
    return "".join(character for character in str(value).upper() if character.isalnum())


def _to_datetime(values: object):
    converted = pd.to_datetime(values)
    if isinstance(converted, pd.Series):
        if getattr(converted.dt, "tz", None) is not None:
            converted = converted.dt.tz_localize(None)
    elif isinstance(converted, pd.DatetimeIndex) and converted.tz is not None:
        converted = converted.tz_localize(None)
    return converted


def _require(frame: pd.DataFrame, columns: tuple[str, ...] | list[str], name: str) -> None:
    missing = [column for column in columns if column not in frame.columns]
    if missing:
        raise ValueError(f"{name} is missing required columns: {missing}")


def _first_column(frame: pd.DataFrame, candidates: tuple[str, ...]) -> str | None:
    for candidate in candidates:
        if candidate in frame.columns:
            return candidate
    return None


def _safe_ratio(numerator: float, denominator: float) -> float:
    if not np.isfinite(numerator) or not np.isfinite(denominator) or denominator == 0.0:
        return float("nan")
    return float(numerator / denominator)


def _sharpe(daily_returns: pd.Series) -> float:
    if len(daily_returns) < 2:
        return float("nan")
    values = daily_returns.to_numpy(dtype=float)
    values = values[np.isfinite(values)]
    if len(values) < 2:
        return float("nan")
    standard_deviation = float(np.std(values, ddof=1))
    if standard_deviation == 0.0:
        return float("nan")
    return float(np.mean(values) / standard_deviation * np.sqrt(TRADING_DAYS))


def _prepare_summary(summary: pd.DataFrame) -> pd.DataFrame:
    if not isinstance(summary, pd.DataFrame) or summary.empty:
        raise ValueError("summary must be a non-empty DataFrame.")
    required = ("case_id", "asset", "kind", "cagr", "max_drawdown", "sharpe")
    _require(summary, required, "summary")

    frame = summary.copy()
    frame["case_id"] = frame["case_id"].astype(str)
    frame["asset"] = frame["asset"].astype(str)
    frame["kind"] = frame["kind"].astype(str)
    frame["_kind_key"] = frame["kind"].map(_canonical)

    exposure_column = _first_column(
        frame, ("avg_actual_exposure", "avg_exposure", "actual_exposure")
    )
    if exposure_column is None:
        frame["avg_actual_exposure"] = np.nan
    elif exposure_column != "avg_actual_exposure":
        frame["avg_actual_exposure"] = frame[exposure_column]

    target_column = _first_column(
        frame, ("fixed_target", "target_weight", "initial_target", "target")
    )
    if target_column is None:
        frame["_fixed_target"] = np.nan
    else:
        frame["_fixed_target"] = frame[target_column]

    match_column = _first_column(
        frame, ("match_for", "matched_kind", "source_kind", "match_kind")
    )
    if match_column is None:
        frame["_match_for"] = ""
    else:
        frame["_match_for"] = frame[match_column].map(_canonical)

    for column in (
        "cagr",
        "max_drawdown",
        "sharpe",
        "avg_actual_exposure",
        "_fixed_target",
    ):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    return frame


def _single_case_id(frame: pd.DataFrame, summary: pd.DataFrame, name: str) -> pd.DataFrame:
    if "case_id" in frame.columns:
        frame["case_id"] = frame["case_id"].astype(str)
        return frame
    if len(summary) == 1:
        frame = frame.copy()
        frame["case_id"] = str(summary["case_id"].iloc[0])
        return frame
    raise ValueError(
        f"{name} has no case_id column and summary contains more than one case."
    )


def _prepare_positions(positions: pd.DataFrame, summary: pd.DataFrame) -> pd.DataFrame:
    if not isinstance(positions, pd.DataFrame):
        raise ValueError("positions must be a DataFrame.")
    if positions.empty and not len(positions.columns):
        frame = pd.DataFrame(columns=("case_id", "timestamp", "price", "actual_weight"))
        return frame
    required = ("timestamp", "price", "actual_weight")
    _require(positions, required, "positions")
    frame = _single_case_id(positions.copy(), summary, "positions")
    frame["timestamp"] = _to_datetime(frame["timestamp"])
    for column in ("price", "actual_weight", "equity"):
        if column in frame.columns:
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
    frame = frame.sort_values(["case_id", "timestamp"], kind="stable")
    frame = frame.drop_duplicates(["case_id", "timestamp"], keep="first")
    return frame.reset_index(drop=True)


def _prepare_decisions(decisions: pd.DataFrame, summary: pd.DataFrame) -> pd.DataFrame:
    if not isinstance(decisions, pd.DataFrame):
        raise ValueError("decisions must be a DataFrame.")
    if decisions.empty and not len(decisions.columns):
        return pd.DataFrame(columns=("case_id", "timestamp", "sampled_return"))
    required = ("timestamp", "sampled_return")
    _require(decisions, required, "decisions")
    frame = _single_case_id(decisions.copy(), summary, "decisions")
    frame["timestamp"] = _to_datetime(frame["timestamp"])
    frame["sampled_return"] = pd.to_numeric(frame["sampled_return"], errors="coerce")
    frame = frame.sort_values(["case_id", "timestamp"], kind="stable")
    return frame.drop_duplicates(["case_id", "timestamp"], keep="first").reset_index(drop=True)


def _prepare_fills(fills: pd.DataFrame, summary: pd.DataFrame) -> pd.DataFrame:
    if not isinstance(fills, pd.DataFrame):
        raise ValueError("fills must be a DataFrame.")
    if fills.empty and not len(fills.columns):
        return pd.DataFrame(columns=("case_id", "timestamp", "side", "notional"))
    required = ("timestamp", "side", "notional")
    _require(fills, required, "fills")
    frame = _single_case_id(fills.copy(), summary, "fills")
    frame["timestamp"] = _to_datetime(frame["timestamp"])
    frame["side"] = frame["side"].astype(str).str.lower()
    frame["notional"] = pd.to_numeric(frame["notional"], errors="coerce").fillna(0.0)
    return frame.sort_values(["case_id", "timestamp"], kind="stable").reset_index(drop=True)


def _prepare_equity(equity: pd.DataFrame) -> pd.DataFrame:
    if not isinstance(equity, pd.DataFrame) or equity.empty:
        raise ValueError("equity must be a non-empty wide DataFrame.")
    frame = equity.copy()
    if "timestamp" in frame.columns:
        frame = frame.set_index("timestamp")
    frame.index = _to_datetime(frame.index)
    if frame.index.has_duplicates:
        raise ValueError("equity index must not contain duplicate timestamps.")
    frame = frame.sort_index()
    frame.columns = [str(column) for column in frame.columns]
    if frame.columns.has_duplicates:
        raise ValueError("equity columns must be unique case IDs.")
    for column in frame.columns:
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    return frame


def _pick_fix80(records: list[dict[str, object]]) -> dict[str, object] | None:
    fixed = [
        record
        for record in records
        if record["_kind_key"].startswith("FIX")
    ]
    if not fixed:
        return None
    if len(fixed) == 1:
        return fixed[0]
    matching = [
        record
        for record in fixed
        if np.isfinite(record["_fixed_target"])
        and abs(float(record["_fixed_target"]) - 0.8) <= 1e-6
    ]
    if matching:
        return matching[0]
    named = [record for record in fixed if "FIX80" in _canonical(record["case_id"])]
    if named:
        return named[0]
    return fixed[0]


def _is_match_label(value: object, key: str) -> bool:
    """True when a kind or case-id label names a ``MATCH_<key>`` control."""
    tokens = [
        _canonical(part)
        for part in re.split(r"[^A-Za-z0-9]+", str(value).upper())
        if part
    ]
    match_key = "MATCH" + key
    if match_key in tokens:
        return True
    if any(token.startswith("MATCH") for token in tokens) and key in tokens:
        return True
    for token in tokens:
        if token.startswith("MATCH") and token.endswith(key):
            return True
    return False


def _find_match(
    records: list[dict[str, object]],
    kind: str,
    base: dict[str, object] | None,
) -> dict[str, object] | None:
    key = _canonical(kind)
    for record in records:
        if record["_match_for"] == key:
            return record
    for record in records:
        if _is_match_label(record["_kind_key"], key) or _is_match_label(
            record["case_id"], key
        ):
            return record
    if base is None:
        return None
    exposure = base.get("avg_actual_exposure")
    if exposure is None or not np.isfinite(exposure):
        return None
    candidates = [
        record
        for record in records
        if record["_kind_key"].startswith("FIX")
        and np.isfinite(record["_fixed_target"])
    ]
    if not candidates:
        return None
    best = min(candidates, key=lambda record: abs(float(record["_fixed_target"]) - exposure))
    if abs(float(best["_fixed_target"]) - float(exposure)) <= 5e-3:
        return best
    return None


def _case_roles(
    summary: pd.DataFrame,
) -> list[tuple[str, dict[str, dict[str, object]]]]:
    roles_by_asset: list[tuple[str, dict[str, dict[str, object]]]] = []
    for asset, group in summary.groupby("asset", sort=False):
        records = group.to_dict("records")
        roles: dict[str, dict[str, object]] = {}

        def first(predicate) -> dict[str, object] | None:
            for record in records:
                if predicate(record):
                    return record
            return None

        buy_and_hold = first(lambda record: record["_kind_key"] == "BH")
        if buy_and_hold is not None:
            roles["BH"] = buy_and_hold
        fixed = _pick_fix80(records)
        if fixed is not None:
            roles["FIX80"] = fixed
        for kind in TREND_KINDS:
            record = first(lambda candidate, key=_canonical(kind): candidate["_kind_key"] == key)
            if record is not None:
                roles[kind] = record
        for kind in TREND_KINDS:
            record = _find_match(records, kind, roles.get(kind))
            if record is not None:
                roles[f"MATCH_{kind}"] = record
        roles_by_asset.append((str(asset), roles))
    return roles_by_asset


def _comparative(summary: pd.DataFrame) -> pd.DataFrame:
    pairs = [(kind, "FIX80") for kind in TREND_KINDS]
    pairs.extend((kind, f"MATCH_{kind}") for kind in TREND_KINDS)
    pairs.extend(
        (
            ("TREND2", "CONTRA2"),
            ("TREND2", "TREND25"),
            ("CONTRA2", "TREND25"),
        )
    )

    rows: list[dict[str, object]] = []
    missing: list[str] = []
    for asset, roles in _case_roles(summary):
        for left_kind, right_kind in pairs:
            left = roles.get(left_kind)
            right = roles.get(right_kind)
            comparison = f"{left_kind}_vs_{right_kind}"
            if left is None or right is None:
                missing.append(f"{asset}:{comparison}")
                continue
            cagr_left = float(left["cagr"])
            cagr_right = float(right["cagr"])
            drawdown_left = float(left["max_drawdown"])
            drawdown_right = float(right["max_drawdown"])
            sharpe_left = float(left["sharpe"])
            sharpe_right = float(right["sharpe"])
            exposure_left = float(left["avg_actual_exposure"])
            exposure_right = float(right["avg_actual_exposure"])
            rows.append(
                {
                    "asset": asset,
                    "comparison": comparison,
                    "left_kind": left_kind,
                    "right_kind": right_kind,
                    "left_case_id": left["case_id"],
                    "right_case_id": right["case_id"],
                    "cagr_left": cagr_left,
                    "cagr_right": cagr_right,
                    "cagr_diff": cagr_left - cagr_right,
                    "max_drawdown_left": drawdown_left,
                    "max_drawdown_right": drawdown_right,
                    "max_drawdown_diff": drawdown_left - drawdown_right,
                    "sharpe_left": sharpe_left,
                    "sharpe_right": sharpe_right,
                    "sharpe_diff": sharpe_left - sharpe_right,
                    "avg_exposure_left": exposure_left,
                    "avg_exposure_right": exposure_right,
                    "avg_exposure_diff": exposure_left - exposure_right,
                    "matched_is_ex_post": "MATCH_" in left_kind
                    or "MATCH_" in right_kind,
                }
            )
    frame = pd.DataFrame(rows, columns=COMPARATIVE_COLUMNS)
    frame.attrs["definition"] = (
        "Diff = left - right. CAGR, max_drawdown and Sharpe come from the "
        "case summary; avg_exposure is the full-sample mean actual weight. "
        "MATCH_* rows are ex-post full-sample exposure-matched fixed controls."
    )
    frame.attrs["missing_pairs"] = missing
    return frame


def _exposure_metadata(summary: pd.DataFrame) -> dict[str, dict[str, object]]:
    metadata: dict[str, dict[str, object]] = {}
    for record in summary.to_dict("records"):
        metadata.setdefault(
            str(record["case_id"]),
            {"asset": str(record["asset"]), "kind": str(record["kind"])},
        )
    return metadata


def _capture(positions: pd.DataFrame, summary: pd.DataFrame) -> pd.DataFrame:
    metadata = _exposure_metadata(summary)
    rows: list[dict[str, object]] = []
    for case_id, group in positions.groupby("case_id", sort=False):
        ordered = group.sort_values("timestamp")
        returns = ordered["price"].pct_change()
        prior_exposure = ordered["actual_weight"].shift(1)
        valid = returns.notna() & prior_exposure.notna()
        valid &= np.isfinite(returns.to_numpy(dtype=float)) & np.isfinite(
            prior_exposure.to_numpy(dtype=float)
        )
        returns = returns[valid]
        prior_exposure = prior_exposure[valid]
        up = returns > 0
        down = returns < 0
        up_exposure_return = float((prior_exposure[up] * returns[up]).sum())
        up_asset_return = float(returns[up].sum())
        down_exposure_return = float((prior_exposure[down] * returns[down]).sum())
        down_asset_return = float(returns[down].sum())
        info = metadata.get(str(case_id), {"asset": "", "kind": ""})
        rows.append(
            {
                "case_id": str(case_id),
                "asset": info["asset"],
                "kind": info["kind"],
                "up_days": int(up.sum()),
                "down_days": int(down.sum()),
                "up_exposure_return": up_exposure_return,
                "up_asset_return": up_asset_return,
                "up_capture": _safe_ratio(up_exposure_return, up_asset_return),
                "down_exposure_return": down_exposure_return,
                "down_asset_return": down_asset_return,
                "down_capture": _safe_ratio(down_exposure_return, down_asset_return),
            }
        )
    frame = pd.DataFrame(rows, columns=CAPTURE_COLUMNS)
    frame.attrs["definition"] = (
        "Return-weighted capture using the prior actual exposure w(t-1) and "
        "the asset daily return r(t): up_capture = sum_{r>0} w*r / sum_{r>0} r; "
        "down_capture = sum_{r<0} w*r / sum_{r<0} r. Zero denominator -> NaN. "
        "Fees are excluded."
    )
    return frame


def _covariance(positions: pd.DataFrame, summary: pd.DataFrame) -> pd.DataFrame:
    metadata = _exposure_metadata(summary)
    rows: list[dict[str, object]] = []
    for case_id, group in positions.groupby("case_id", sort=False):
        ordered = group.sort_values("timestamp")
        returns = ordered["price"].pct_change()
        prior_exposure = ordered["actual_weight"].shift(1)
        valid = returns.notna() & prior_exposure.notna()
        valid &= np.isfinite(returns.to_numpy(dtype=float)) & np.isfinite(
            prior_exposure.to_numpy(dtype=float)
        )
        weights = prior_exposure[valid].to_numpy(dtype=float)
        asset_returns = returns[valid].to_numpy(dtype=float)
        observations = int(len(weights))
        if observations >= 2:
            covariance = float(np.cov(weights, asset_returns, ddof=0)[0, 1])
            weight_std = float(np.std(weights, ddof=0))
            return_std = float(np.std(asset_returns, ddof=0))
            correlation = (
                float(np.corrcoef(weights, asset_returns)[0, 1])
                if weight_std > 0.0 and return_std > 0.0
                else float("nan")
            )
            weight_mean = float(np.mean(weights))
            return_mean = float(np.mean(asset_returns))
        else:
            covariance = float("nan")
            weight_std = float("nan")
            return_std = float("nan")
            correlation = float("nan")
            weight_mean = float(np.mean(weights)) if observations else float("nan")
            return_mean = float(np.mean(asset_returns)) if observations else float("nan")
        info = metadata.get(str(case_id), {"asset": "", "kind": ""})
        rows.append(
            {
                "case_id": str(case_id),
                "asset": info["asset"],
                "kind": info["kind"],
                "observations": observations,
                "prior_exposure_mean": weight_mean,
                "asset_return_mean": return_mean,
                "prior_exposure_std_pop": weight_std,
                "asset_return_std_pop": return_std,
                "covariance_daily_pop": covariance,
                "covariance_252_pop": TRADING_DAYS * covariance,
                "correlation": correlation,
            }
        )
    frame = pd.DataFrame(rows, columns=COVARIANCE_COLUMNS)
    frame.attrs["definition"] = (
        "Population covariance (ddof=0) between prior actual exposure w(t-1) "
        "and asset daily return r(t), annualized by 252. Diagnostic only; it "
        "is not an alpha estimate."
    )
    return frame


def _fill_regimes(
    fills: pd.DataFrame,
    decisions: pd.DataFrame,
    summary: pd.DataFrame,
) -> pd.DataFrame:
    metadata = _exposure_metadata(summary)
    if fills.empty:
        frame = pd.DataFrame(columns=FILL_REGIME_COLUMNS)
        frame.attrs["definition"] = "No fills to group."
        return frame

    merged = fills.merge(
        decisions.loc[:, ["case_id", "timestamp", "sampled_return"]],
        on=["case_id", "timestamp"],
        how="left",
        validate="many_to_one",
    )
    conditions = [
        merged["sampled_return"] > 0,
        merged["sampled_return"] < 0,
        merged["sampled_return"] == 0,
    ]
    merged["sampled_return_sign"] = np.select(
        conditions, ["positive", "negative", "zero"], default="unclassified"
    )
    merged["is_buy"] = merged["side"] == "buy"
    merged["is_sell"] = merged["side"] == "sell"

    rows: list[dict[str, object]] = []
    for case_id, group in merged.groupby("case_id", sort=False):
        info = metadata.get(str(case_id), {"asset": "", "kind": ""})
        for sign in _RETURN_SIGNS:
            subset = group.loc[group["sampled_return_sign"] == sign]
            buys = int(subset["is_buy"].sum())
            sells = int(subset["is_sell"].sum())
            rows.append(
                {
                    "case_id": str(case_id),
                    "asset": info["asset"],
                    "kind": info["kind"],
                    "sampled_return_sign": sign,
                    "fill_count": int(len(subset)),
                    "buys": buys,
                    "sells": sells,
                    "buy_notional": float(
                        subset.loc[subset["is_buy"], "notional"].sum()
                    ),
                    "sell_notional": float(
                        subset.loc[subset["is_sell"], "notional"].sum()
                    ),
                    "total_notional": float(subset["notional"].sum()),
                }
            )
    frame = pd.DataFrame(rows, columns=FILL_REGIME_COLUMNS)
    frame.attrs["definition"] = (
        "Actual fills joined to the decision sampled_return on (case_id, "
        "timestamp). Rows group fill counts and traded notional by the sign of "
        "the sampled monthly return, with buys and sells reported separately. "
        "Zero covers initial/first-close decisions; unclassified covers fills "
        "without a matching decision."
    )
    return frame


def _nav_series(
    case_id: str,
    equity: pd.DataFrame,
    positions: pd.DataFrame,
) -> pd.Series | None:
    if case_id in equity.columns:
        series = equity[case_id].dropna()
        if not series.empty:
            return series.sort_index()
    if "equity" in positions.columns and not positions.empty:
        subset = positions.loc[positions["case_id"] == case_id]
        if not subset.empty:
            series = (
                subset.set_index("timestamp")["equity"].dropna().sort_index()
            )
            if not series.empty:
                return series
    return None


def _exposure_series(case_id: str, positions: pd.DataFrame) -> pd.Series:
    if positions.empty or "actual_weight" not in positions.columns:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([]))
    subset = positions.loc[positions["case_id"] == case_id]
    if subset.empty:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([]))
    return subset.set_index("timestamp")["actual_weight"].dropna().sort_index()


def _period_stats(
    nav: pd.Series,
    period_start: pd.Timestamp,
    period_end: pd.Timestamp,
    exposures: pd.Series,
    initial_nav: float = INITIAL_NAV,
) -> dict[str, object] | None:
    window = nav.loc[(nav.index >= period_start) & (nav.index <= period_end)]
    if window.empty:
        return None

    prior = nav.loc[nav.index < period_start]
    if not prior.empty:
        anchor_date = pd.Timestamp(prior.index[-1])
        anchor_value = float(prior.iloc[-1])
        years_anchor = anchor_date
        path_values = np.concatenate(([anchor_value], window.to_numpy(dtype=float)))
        path_index = pd.DatetimeIndex([anchor_date, *window.index])
    else:
        # Pre-trade starting capital: the first study period must include the
        # initial fill cost.  The anchor is synthetic and is not an active day.
        anchor_date = pd.Timestamp(window.index[0]) - pd.Timedelta(days=1)
        anchor_value = float(initial_nav)
        years_anchor = pd.Timestamp(window.index[0])
        path_values = np.concatenate(([anchor_value], window.to_numpy(dtype=float)))
        path_index = pd.DatetimeIndex([anchor_date, *window.index])

    if not np.isfinite(anchor_value) or anchor_value <= 0.0:
        return None

    path = pd.Series(path_values, index=path_index)
    ending_value = float(window.iloc[-1])
    period_return = ending_value / anchor_value - 1.0
    running_max = np.maximum.accumulate(path.to_numpy(dtype=float))
    drawdown = path.to_numpy(dtype=float) / running_max - 1.0
    max_drawdown = float(np.nanmin(drawdown))

    years = (pd.Timestamp(window.index[-1]) - years_anchor).days / DAYS_PER_YEAR
    if years > 0.0 and ending_value > 0.0:
        cagr = float((ending_value / anchor_value) ** (1.0 / years) - 1.0)
    else:
        cagr = float("nan")

    daily_returns = path.pct_change().dropna()
    if exposures.empty:
        average_exposure = float("nan")
    else:
        period_exposures = exposures.loc[
            (exposures.index >= period_start) & (exposures.index <= period_end)
        ]
        average_exposure = (
            float(period_exposures.mean())
            if not period_exposures.empty
            else float("nan")
        )
    is_partial = bool(
        period_start < nav.index.min() - PARTIAL_TOLERANCE
        or period_end > nav.index.max() + PARTIAL_TOLERANCE
    )
    return {
        "start": window.index[0].date(),
        "end": window.index[-1].date(),
        "return": float(period_return),
        "cagr": cagr,
        "max_drawdown": max_drawdown,
        "sharpe": _sharpe(daily_returns),
        "avg_exposure": average_exposure,
        "n_days": int(len(window)),
        "n_months": int(window.index.to_period("M").nunique()),
        "is_partial": is_partial,
    }


def _annual_table(
    summary: pd.DataFrame,
    equity: pd.DataFrame,
    positions: pd.DataFrame,
    initial_nav: float = INITIAL_NAV,
) -> pd.DataFrame:
    rows: list[dict[str, object]] = []
    for record in summary.to_dict("records"):
        case_id = str(record["case_id"])
        nav = _nav_series(case_id, equity, positions)
        if nav is None:
            continue
        exposures = _exposure_series(case_id, positions)
        for year in sorted({int(value) for value in nav.index.year}):
            period_start = pd.Timestamp(year=year, month=1, day=1)
            period_end = pd.Timestamp(year=year, month=12, day=31)
            stats = _period_stats(
                nav, period_start, period_end, exposures, initial_nav
            )
            if stats is None:
                continue
            label = str(year) if not stats["is_partial"] else f"{year} (partial)"
            rows.append(
                {
                    "case_id": case_id,
                    "asset": str(record["asset"]),
                    "kind": str(record["kind"]),
                    "year": year,
                    "period_label": label,
                    **stats,
                }
            )
    frame = pd.DataFrame(rows, columns=ANNUAL_COLUMNS)
    frame.attrs["definition"] = (
        "Calendar-year buckets on the continuous equity path. Return uses the "
        "last NAV before the year as anchor; the first study year instead uses "
        "the pre-trade starting capital, which captures the initial fill cost. "
        "Max_drawdown includes the anchor in the running peak; the synthetic "
        "first anchor is not counted as an active day; no NAV reset. Years "
        "truncated by the sample are labelled '(partial)'."
    )
    return frame


def _segment_table(
    summary: pd.DataFrame,
    equity: pd.DataFrame,
    positions: pd.DataFrame,
    initial_nav: float = INITIAL_NAV,
) -> pd.DataFrame:
    rows: list[dict[str, object]] = []
    for record in summary.to_dict("records"):
        case_id = str(record["case_id"])
        nav = _nav_series(case_id, equity, positions)
        if nav is None:
            continue
        exposures = _exposure_series(case_id, positions)
        for segment, period_start, period_end in SEGMENTS:
            stats = _period_stats(
                nav, period_start, period_end, exposures, initial_nav
            )
            if stats is None:
                continue
            label = (
                segment if not stats["is_partial"] else f"{segment} (partial)"
            )
            rows.append(
                {
                    "case_id": case_id,
                    "asset": str(record["asset"]),
                    "kind": str(record["kind"]),
                    "segment": segment,
                    "period_label": label,
                    **stats,
                }
            )
    frame = pd.DataFrame(rows, columns=SEGMENT_COLUMNS)
    frame.attrs["definition"] = (
        "Fixed chronological segments on the continuous equity path: "
        "2007-2011, 2012-2016, 2017-2021, 2022-2026. Return anchors on the last "
        "NAV before the segment; the first segment instead uses the pre-trade "
        "starting capital, capturing the initial fill cost. Max_drawdown "
        "includes the anchor; the synthetic first anchor is not an active day; "
        "no reset simulation. Truncated segments are labelled '(partial)'."
    )
    return frame


def make_analysis(
    summary: pd.DataFrame,
    positions: pd.DataFrame,
    decisions: pd.DataFrame,
    fills: pd.DataFrame,
    equity: pd.DataFrame,
    initial_nav: float = INITIAL_NAV,
) -> dict[str, pd.DataFrame]:
    """Build the Concept study comparative tables.

    Parameters
    ----------
    summary:
        One row per case with at least ``case_id``, ``asset``, ``kind``,
        ``cagr``, ``max_drawdown``, ``sharpe`` and ``avg_actual_exposure``.
    positions:
        Long daily audit frame with ``case_id``, ``timestamp``, ``price`` and
        ``actual_weight`` (README contract columns are sufficient; extra
        columns are ignored).
    decisions:
        Long frame with ``case_id``, ``timestamp`` and ``sampled_return``.
    fills:
        Long frame with ``case_id``, ``timestamp``, ``side`` and ``notional``.
    equity:
        Wide NAV frame whose index is timestamp and whose columns are case IDs.
    initial_nav:
        Pre-trade starting capital used only when the first study period has no
        prior NAV observation.  Defaults to the study's $1,000,000.

    Returns
    -------
    dict[str, pandas.DataFrame]
        ``comparative.csv``, ``exposure_capture.csv``,
        ``exposure_return_covariance.csv``, ``fills_by_return_sign.csv``,
        ``annual.csv`` and ``segments.csv``.
    """
    summary_frame = _prepare_summary(summary)
    positions_frame = _prepare_positions(positions, summary_frame)
    decisions_frame = _prepare_decisions(decisions, summary_frame)
    fills_frame = _prepare_fills(fills, summary_frame)
    equity_frame = _prepare_equity(equity)

    comparative = _comparative(summary_frame)
    capture = _capture(positions_frame, summary_frame)
    covariance = _covariance(positions_frame, summary_frame)
    fill_regimes = _fill_regimes(fills_frame, decisions_frame, summary_frame)
    annual = _annual_table(summary_frame, equity_frame, positions_frame, initial_nav)
    segments = _segment_table(
        summary_frame, equity_frame, positions_frame, initial_nav
    )

    return {
        "comparative.csv": comparative,
        "exposure_capture.csv": capture,
        "exposure_return_covariance.csv": covariance,
        "fills_by_return_sign.csv": fill_regimes,
        "annual.csv": annual,
        "segments.csv": segments,
    }
