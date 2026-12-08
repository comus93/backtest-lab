"""Provider-neutral, deterministic event-study analysis.

Public interface
----------------
``event_study(*, events, prices, calendar, one_way_cost_bps=5.0,
sell_tax_rate=0.0, availability_policy="conservative_next_session")``
returns an :class:`EventStudyResult` with five DataFrames: ``events``,
``event_returns``, ``horizon_summary``, ``coverage`` and ``summary``.  The
function only reads inputs; persistence and verification belong to the caller.

Input frames
------------
Events require ``source``, ``source_id``, ``symbol``, ``published_date`` and
``available_at`` (or the alias ``availability``).  ``event_id`` is
``source + "|" + source_id``.  A stable zero-based ``event_row_id`` identifies
input row order.  Extra event columns are preserved in the output
``events`` frame.  Dates use ISO labels or date-like values; availability
instants must be timezone-aware and comparable to session-open instants.

Prices require ``symbol``, ``session``, ``open``, ``high``, ``low``, ``close``,
``volume``, ``source`` and ``price_basis``.  Optional ``interval`` must be
``"1d"`` when present.  Optional ``status`` is ``"trading"`` or
``"suspended"``; ``limit_lock_open`` and ``limit_lock_close`` are explicit
boolean uncertainty flags.  A suspended row may have missing OHLC.  Absent
rows are *missing*, never silently reclassified as suspension.  Duplicate
symbol/session bars are rejected as ambiguous inputs.  Prices and calendar are
not interpolated, forward-filled or extended beyond observed sessions.

Calendar requires an ordered, unique ``session`` sequence of actual exchange
sessions.  Optional timezone-aware ``open_at`` and ``close_at`` columns can
supply exact session instants.  Otherwise the explicit assumption is a 09:00
KST open and 15:30 KST close.  Weekends, holidays and symbol-row counts do not
invent sessions.  With the conservative policy, the first actual calendar
session strictly after the event's published date is the D+1 entry candidate.
Horizon 0 is not emitted.  The entry session itself is D+1, so horizon 1 is
its close return from that session's open.  Horizon N targets calendar index
entry+(N-1): D+1, D+2, D+3, D+5, D+10 and D+20 closes respectively.

Returns and uncertainty
-----------------------
``raw_return = close_N / entry_open - 1``.  ``cost_return`` subtracts one-way
``one_way_cost_bps`` (default 5 bps = 0.05%) from raw return; ``tax_return``
subtracts configurable proportional ``sell_tax_rate`` from the after-cost
notional; ``tax_return = net_return - cost_return`` and
``net_return = (1 + cost_return) * (1 - sell_tax_rate) - 1``. Costs are not
compounded into entry prices and tax applies only at the hypothetical sale.
The entry open is retained in ``events.entry_open`` and repeated on return
rows; there is no separate horizon-0 return row.  ``target_close`` is the
observed target close when the target is available, even when status is
``censored``; it is never used to fill a missing return.
``mfe``/``mae`` and their first-reached session dates use highs/lows from entry
through the target horizon, relative to entry open.  For D+1 they use only the
entry session's high/low, excluding overnight moves.  Daily OHLC cannot prove
whether that high/low occurred after the entry open; these bounds are therefore
conditional on entry at the open, not verified intraday executable excursions.
A censored horizon reports excursions only through the last observed calendar
session and retains ``censored`` status; it does not pretend the horizon was
reached.  These are observable excursion bounds, *not* executable profits.

``analysis_eligible`` is true only for the first event with a unique source ID,
a resolved symbol, an availability instant safely before the entry open and an
entry without suspension or lock uncertainty.  Later duplicate rows are kept
with ``duplicate=True`` but excluded.  Same-symbol events with overlapping
entry through D+20 windows are flagged ``overlap=True`` and
``overlap_event_ids`` lists the peers; they remain independent observations and
all inferential intervals use explicit finite-sample corrections.  The study
never claims portfolio returns or independence-adjusted economic inference.

A lock-uncertain row has no executable return even if its close is observable.
Its MFE/MAE may be reported when observable.  Missing/suspended/censored
windows preserve their reason and leave unavailable values as NaN.  A horizon
is ``censored`` when the calendar ends before its target session; if an
intervening calendar session is missing it is ``missing``.  If an explicit
suspension occurs before the target it is ``suspended``.  No failure is filled
from a later date.  CIs are two-sided normal 95% intervals using sample
standard deviation, reported only with at least two valid observations.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

HORIZONS = (1, 2, 3, 5, 10, 20)
MAX_HORIZON = max(HORIZONS)
_KST = "Asia/Seoul"


@dataclass(frozen=True)
class EventStudyResult:
    """Analysis frames; no I/O and no provider-specific objects."""

    events: pd.DataFrame
    event_returns: pd.DataFrame
    horizon_summary: pd.DataFrame
    coverage: pd.DataFrame
    summary: pd.DataFrame


@dataclass(frozen=True)
class _Calendar:
    sessions: tuple[str, ...]
    positions: dict[str, int]
    opens: dict[str, pd.Timestamp]
    closes: dict[str, pd.Timestamp]
    assumed_instants: bool


def _required(frame: pd.DataFrame, columns: set[str], name: str) -> None:
    missing = columns.difference(frame.columns)
    if missing:
        raise ValueError(f"{name} missing required columns: {sorted(missing)}")


def _instant(value: Any, *, name: str) -> pd.Timestamp:
    try:
        stamp = pd.Timestamp(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} is not a valid timestamp: {value!r}") from exc
    if pd.isna(stamp) or stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware timestamp")
    return stamp.tz_convert("UTC")


def _session_label(value: Any, *, name: str) -> str:
    try:
        stamp = pd.Timestamp(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} is not a valid session: {value!r}") from exc
    if pd.isna(stamp):
        raise ValueError(f"{name} must not be missing")
    return stamp.date().isoformat()


def _flag(value: Any) -> bool:
    if pd.isna(value):
        return False
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "yes", "1"}:
            return True
        if normalized in {"false", "no", "0", ""}:
            return False
        raise ValueError(f"invalid boolean flag: {value!r}")
    return bool(value)


def _calendar_frame(calendar: pd.DataFrame) -> _Calendar:
    _required(calendar, {"session"}, "calendar")
    if calendar.empty:
        raise ValueError("calendar must contain at least one actual exchange session")
    sessions = tuple(_session_label(value, name="calendar.session") for value in calendar["session"])
    if len(set(sessions)) != len(sessions):
        raise ValueError("calendar.session must be unique")
    ordered = pd.DatetimeIndex([pd.Timestamp(f"{s} 00:00:00", tz=_KST) for s in sessions])
    if not ordered.is_monotonic_increasing or not ordered.is_unique:
        raise ValueError("calendar.session must be strictly ordered actual sessions")
    assumed = not {"open_at", "close_at"}.issubset(calendar.columns)
    opens: dict[str, pd.Timestamp] = {}
    closes: dict[str, pd.Timestamp] = {}
    for index, session in enumerate(sessions):
        row = calendar.iloc[index]
        opens[session] = (
            _instant(row["open_at"], name="calendar.open_at")
            if not assumed
            else pd.Timestamp(f"{session} 09:00:00", tz=_KST).tz_convert("UTC")
        )
        closes[session] = (
            _instant(row["close_at"], name="calendar.close_at")
            if not assumed
            else pd.Timestamp(f"{session} 15:30:00", tz=_KST).tz_convert("UTC")
        )
        if closes[session] <= opens[session]:
            raise ValueError(f"calendar close_at must follow open_at for {session}")
    return _Calendar(sessions, {s: i for i, s in enumerate(sessions)}, opens, closes, assumed)


def _events_frame(events: pd.DataFrame) -> pd.DataFrame:
    required = {"source", "source_id", "symbol", "published_date"}
    if events.empty and required.difference(events.columns):
        raise ValueError(f"events missing required columns: {sorted(required.difference(events.columns))}")
    availability = {"available_at", "availability"}.intersection(events.columns)
    if not availability:
        raise ValueError("events requires available_at (or availability)")
    _required(events, required, "events")
    frame = events.copy(deep=True)
    for column in ("source", "source_id"):
        if frame[column].isna().any():
            raise ValueError(f"events.{column} must not be missing")
        frame[column] = frame[column].astype(str)
        if not frame[column].str.len().all():
            raise ValueError(f"events.{column} must not be empty")
    if "available_at" not in frame:
        frame["available_at"] = frame["availability"]
    elif frame["available_at"].isna().any() and "availability" in frame:
        frame.loc[frame["available_at"].isna(), "available_at"] = frame.loc[
            frame["available_at"].isna(), "availability"
        ]
    frame["event_id"] = frame["source"] + "|" + frame["source_id"]
    frame["event_row_id"] = np.arange(len(frame), dtype=np.int64)
    frame["published_date"] = [_session_label(v, name="events.published_date") for v in frame["published_date"]]
    available: list[pd.Timestamp | pd.NaT] = []
    for value in frame["available_at"]:
        if pd.isna(value):
            available.append(pd.NaT)
        else:
            try:
                available.append(_instant(value, name="events.available_at"))
            except ValueError:
                available.append(pd.NaT)
    frame["available_at"] = pd.to_datetime(available, utc=True)
    frame["symbol"] = frame["symbol"].astype("string")
    frame["duplicate"] = frame.duplicated("event_id", keep="first")
    frame["duplicate_of"] = frame["event_id"].where(frame["duplicate"], "")
    return frame


def _prices_frame(prices: pd.DataFrame) -> pd.DataFrame:
    required = {"symbol", "session", "open", "high", "low", "close", "volume", "source", "price_basis"}
    _required(prices, required, "prices")
    frame = prices.copy(deep=True)
    frame["session"] = [_session_label(v, name="prices.session") for v in frame["session"]]
    frame["symbol"] = frame["symbol"].astype(str)
    frame["source"] = frame["source"].astype(str)
    if "interval" in frame and not frame["interval"].astype(str).eq("1d").all():
        raise ValueError("event study requires daily prices (interval='1d')")
    if frame.duplicated(["symbol", "session"]).any():
        raise ValueError("prices contains duplicate symbol/session bars")
    status = frame["status"].astype("string").str.lower() if "status" in frame else pd.Series("trading", index=frame.index, dtype="string")
    if not status.fillna("trading").isin({"trading", "suspended"}).all():
        raise ValueError("prices.status must be trading or suspended")
    frame["status"] = status.fillna("trading")
    for column in ("limit_lock_open", "limit_lock_close"):
        if column not in frame:
            frame[column] = False
        else:
            frame[column] = [_flag(v) for v in frame[column]]
    for column in ("open", "high", "low", "close", "volume"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    finite = np.isfinite(frame[["open", "high", "low", "close", "volume"]].to_numpy(dtype=float))
    trading = frame["status"].eq("trading")
    if not finite[trading].all():
        raise ValueError("trading price rows require finite OHLCV values")
    positive = frame[["open", "high", "low", "close"]].to_numpy(dtype=float)
    if ((positive[trading] <= 0)).any() or (frame.loc[trading, "volume"] < 0).any():
        raise ValueError("trading prices must be positive and volume non-negative")
    ohlc = frame.loc[trading, ["open", "high", "low", "close"]]
    if not ((ohlc["low"] <= ohlc[["open", "close"]].min(axis=1)) & (ohlc[["open", "close"]].max(axis=1) <= ohlc["high"])).all():
        raise ValueError("trading prices contain invalid OHLC geometry")
    return frame


def _event_window(
    published_date: str,
    available_at: pd.Timestamp,
    cal: _Calendar,
    policy: str,
) -> tuple[int | None, str, str]:
    published_position = cal.positions.get(published_date)
    if policy == "conservative_next_session":
        if published_position is not None:
            following = published_position + 1
        else:
            following = next((i for i, s in enumerate(cal.sessions) if s > published_date), None)
        if following is None or following >= len(cal.sessions):
            return None, "unavailable", "no_next_calendar_session"
        entry_session = cal.sessions[following]
        if available_at < cal.opens[entry_session]:
            return following, entry_session, "availability_before_entry_open"
        return None, "unavailable", "availability_not_before_entry_open"
    if policy == "next_session":
        if published_position is None:
            following = next((i for i, s in enumerate(cal.sessions) if s > published_date), None)
        else:
            following = published_position + 1
        if following is None or following >= len(cal.sessions):
            return None, "unavailable", "no_next_calendar_session"
        entry_session = cal.sessions[following]
        if published_position is not None and available_at < cal.opens[published_position]:
            reason = "available_before_published_session_open"
        else:
            reason = "available_after_published_session_open"
        return following, entry_session, reason
    if policy == "next_after_available":
        following = next((i for i, s in enumerate(cal.sessions) if cal.opens[s] > available_at), None)
        if following is None:
            return None, "censored", "availability_after_calendar_end"
        return following, cal.sessions[following], "first_open_after_availability"
    raise ValueError(f"unknown availability_policy: {policy!r}")


def _valid_number(row: pd.Series, column: str) -> bool:
    value = row[column]
    return bool(pd.notna(value) and np.isfinite(float(value)))


def _return_status(
    row: pd.Series,
    entry_position: int | None,
    horizon: int,
    cal: _Calendar,
    price_map: dict[tuple[str, str], pd.Series],
    analysis_eligible: bool,
) -> tuple[str, str]:
    if not analysis_eligible:
        return "invalid", "event_not_analysis_eligible"
    assert entry_position is not None
    target_position = entry_position + horizon - 1
    if target_position >= len(cal.sessions):
        return "censored", "calendar_ends_before_horizon"
    target_session = cal.sessions[target_position]
    for position in range(entry_position, target_position + 1):
        session = cal.sessions[position]
        bar = price_map.get((row["symbol"], session))
        if bar is None:
            return "missing", f"price_missing:{session}"
        if bar["status"] == "suspended":
            return "suspended", f"suspension:{session}"
        if position == target_position and _valid_number(bar, "close") and _valid_number(bar, "volume") and bar["volume"] == 0:
            return "uncertain", f"no_traded_volume:{session}"
        if position == target_position and bar["limit_lock_close"]:
            return "uncertain", f"limit_lock_close:{session}"
    return "valid", ""


def _excursions(
    row: pd.Series,
    entry_position: int,
    horizon: int,
    cal: _Calendar,
    price_map: dict[tuple[str, str], pd.Series],
    entry_open: float,
) -> tuple[float, str, float, str, str]:
    target_position = min(entry_position + horizon - 1, len(cal.sessions) - 1)
    best_high = -np.inf
    best_low = np.inf
    high_date = low_date = ""
    excursion_reason = ""
    for position in range(entry_position, target_position + 1):
        session = cal.sessions[position]
        bar = price_map.get((row["symbol"], session))
        if bar is None:
            return np.nan, "", np.nan, "", f"excursion_missing:{session}"
        if bar["status"] == "suspended":
            return np.nan, "", np.nan, "", f"excursion_suspended:{session}"
        high, low = bar["high"], bar["low"]
        if not (_valid_number(bar, "high") and _valid_number(bar, "low")):
            return np.nan, "", np.nan, "", f"excursion_missing_ohlc:{session}"
        if high > best_high:
            best_high, high_date = high, session
        if low < best_low:
            best_low, low_date = low, session
    return best_high / entry_open - 1.0, high_date, best_low / entry_open - 1.0, low_date, excursion_reason


def _analysis(
    result: EventStudyResult,
    *,
    one_way_cost_bps: float,
    sell_tax_rate: float,
    availability_policy: str,
) -> EventStudyResult:
    returns = result.event_returns
    summary_rows: list[dict[str, Any]] = []
    coverage_rows: list[dict[str, Any]] = []
    for horizon in HORIZONS:
        group = returns[returns["horizon"] == horizon]
        valid = group[group["status"] == "valid"]
        values = valid["net_return"].astype(float)
        count = len(values)
        mean = float(values.mean()) if count else np.nan
        std = float(values.std(ddof=1)) if count >= 2 else np.nan
        margin = 1.959963984540054 * std / np.sqrt(count) if count >= 2 else np.nan
        summary_rows.append({
            "horizon": horizon,
            "n_events": len(group),
            "n_valid": count,
            "n_invalid": int(group["status"].isin({"missing", "suspended", "censored", "uncertain", "invalid"}).sum()),
            "mean_return": mean,
            "median_return": float(values.median()) if count else np.nan,
            "win_rate": float(values.gt(0).mean()) if count else np.nan,
            "std_return": std,
            "ci95_low": mean - margin if count >= 2 else np.nan,
            "ci95_high": mean + margin if count >= 2 else np.nan,
            "ci_method": "normal_sample_std_ddof1_95pct" if count >= 2 else "insufficient_observations",
        })
        for (status, reason), subgroup in group.groupby(["status", "reason"], dropna=False, sort=True):
            coverage_rows.append({"horizon": horizon, "status": status, "reason": reason, "count": len(subgroup)})
    for status, subgroup in result.events.groupby("entry_status", dropna=False, sort=True):
        for reason, reasons in subgroup.groupby("entry_reason", dropna=False, sort=True):
            coverage_rows.append({"horizon": -1, "status": status, "reason": reason, "count": len(reasons)})
    summary = pd.DataFrame([{
        "n_input_events": len(result.events),
        "n_analysis_eligible": int(result.events["analysis_eligible"].sum()),
        "n_duplicate": int(result.events["duplicate"].sum()),
        "n_overlap": int(result.events["overlap"].sum()),
        "one_way_cost_bps": float(one_way_cost_bps),
        "sell_tax_rate": float(sell_tax_rate),
        "availability_policy": availability_policy,
        "return_definition": "close_N / next_session_open - 1; target index=entry+N-1; entry=D+1",
        "cost_definition": "raw_return - one_way_cost_bps/10000",
        "tax_definition": "cost_return - (1 + cost_return) * sell_tax_rate",
        "mfe_mae_definition": "high/entry_open - 1; low/entry_open - 1; entry day only for D+1; daily OHLC sequence unverified; not executable profit",
        "interval_method": "normal_95pct_sample_std_ddof1; no overlap or clustering correction",
        "calendar_assumption": result.summary.iloc[0]["calendar_assumption"],
        "scope": "event study; not portfolio accounting; no fabricated returns",
    }])
    return EventStudyResult(
        result.events,
        returns,
        pd.DataFrame(summary_rows),
        pd.DataFrame(coverage_rows, columns=["horizon", "status", "reason", "count"]),
        summary,
    )


def event_study(
    *,
    events: pd.DataFrame,
    prices: pd.DataFrame,
    calendar: pd.DataFrame,
    one_way_cost_bps: float = 5.0,
    sell_tax_rate: float = 0.0,
    availability_policy: str = "conservative_next_session",
) -> EventStudyResult:
    """Analyze daily-session event reactions without lookahead or imputation.

    ``availability_policy`` is ``conservative_next_session`` (availability
    must precede the open of the session after publication),
    ``next_session`` (also use that next session, recording whether the input
    was available before the published-session open), or
    ``next_after_available`` (first calendar open strictly after availability).
    The last policy can select a later entry and must not be used to reinterpret
    date-precision disclosures as intraday knowledge.
    """
    if not np.isfinite(one_way_cost_bps) or not 0 <= one_way_cost_bps < 10000:
        raise ValueError("one_way_cost_bps must be finite and in [0, 10000)")
    if not np.isfinite(sell_tax_rate) or not 0 <= sell_tax_rate < 1:
        raise ValueError("sell_tax_rate must be finite and in [0, 1)")
    if availability_policy not in {"conservative_next_session", "next_session", "next_after_available"}:
        raise ValueError("availability_policy must be conservative_next_session, next_session or next_after_available")
    event_frame = _events_frame(events)
    price_frame = _prices_frame(prices)
    cal = _calendar_frame(calendar)
    price_map = {(row["symbol"], row["session"]): row for _, row in price_frame.iterrows()}
    output_events = event_frame.copy(deep=True)
    for column, default in (
        ("entry_session", ""), ("entry_reason", ""), ("entry_status", "invalid"),
        ("availability_status", "unavailable"), ("entry_open", np.nan),
        ("entry_price_source", ""), ("entry_price_basis", ""),
        ("entry_session_price_status", ""),
        ("overlap", False), ("overlap_event_ids", ""), ("analysis_eligible", False),
    ):
        output_events[column] = default
    return_rows: list[dict[str, Any]] = []
    for index, row in event_frame.iterrows():
        duplicate = bool(row["duplicate"])
        symbol_missing = pd.isna(row["symbol"]) or not str(row["symbol"]).strip()
        available_at = row["available_at"]
        entry_position = None
        entry_session = ""
        entry_reason = ""
        entry_status = "invalid"
        availability_status = "unavailable"
        if duplicate:
            entry_reason = "duplicate_source_id"
        elif symbol_missing:
            entry_reason = "missing_symbol"
        elif pd.isna(available_at):
            entry_reason = "missing_or_invalid_availability"
            entry_status = "unavailable"
        else:
            availability_status = "available"
            entry_position, entry_session, entry_reason = _event_window(
                row["published_date"], available_at, cal, availability_policy,
            )
            if entry_position is None:
                entry_status = "censored" if entry_reason == "availability_after_calendar_end" else "unavailable"
        entry_open = np.nan
        entry_bar = None
        if entry_position is not None:
            entry_bar = price_map.get((str(row["symbol"]), entry_session))
            if entry_bar is None:
                entry_status, entry_reason = "missing", f"price_missing:{entry_session}"
            elif entry_bar["status"] == "suspended":
                entry_status, entry_reason = "suspended", f"suspension:{entry_session}"
            elif not _valid_number(entry_bar, "open"):
                entry_status, entry_reason = "missing", f"missing_open:{entry_session}"
            elif entry_bar["limit_lock_open"]:
                entry_status, entry_reason = "uncertain", f"limit_lock_open:{entry_session}"
            elif entry_bar["volume"] == 0:
                entry_status, entry_reason = "uncertain", f"no_traded_volume:{entry_session}"
            else:
                entry_open = float(entry_bar["open"])
                entry_status = "eligible"
        eligible = not duplicate and not symbol_missing and entry_status == "eligible"
        output_events.loc[index, ["entry_session", "entry_reason", "entry_status", "availability_status"]] = [
            entry_session, entry_reason, entry_status, availability_status,
        ]
        output_events.loc[index, "entry_open"] = entry_open
        if entry_bar is not None:
            output_events.loc[index, "entry_price_source"] = str(entry_bar["source"])
            output_events.loc[index, "entry_price_basis"] = str(entry_bar["price_basis"])
            output_events.loc[index, "entry_session_price_status"] = str(entry_bar["status"])
        output_events.loc[index, "analysis_eligible"] = eligible
        for horizon in HORIZONS:
            status, reason = _return_status(row, entry_position, horizon, cal, price_map, eligible)
            target_session = cal.sessions[entry_position + horizon - 1] if entry_position is not None and entry_position + horizon - 1 < len(cal.sessions) else ""
            raw_return = cost_return = tax_return = net_return = np.nan
            mfe = mae = np.nan
            mfe_date = mae_date = ""
            excursion_reason = ""
            if status == "valid":
                close_bar = price_map[(str(row["symbol"]), target_session)]
                raw_return = float(close_bar["close"]) / entry_open - 1.0
                cost_return = raw_return - one_way_cost_bps / 10000.0
                net_return = (1.0 + cost_return) * (1.0 - sell_tax_rate) - 1.0
                tax_return = net_return - cost_return
            if eligible:
                mfe, mfe_date, mae, mae_date, excursion_reason = _excursions(
                    row, entry_position, horizon, cal, price_map, entry_open,
                )
                if excursion_reason and status == "valid":
                    status, reason = "uncertain", excursion_reason
            target_close = np.nan
            if entry_position is not None and target_session:
                target_bar = price_map.get((str(row["symbol"]), target_session))
                if target_bar is not None and _valid_number(target_bar, "close"):
                    target_close = float(target_bar["close"])
            return_rows.append({
                "event_id": row["event_id"], "event_row_id": row["event_row_id"],
                "symbol": row["symbol"], "published_date": row["published_date"],
                "horizon": horizon, "entry_session": entry_session, "entry_open": entry_open,
                "target_session": target_session, "target_close": target_close,
                "raw_return": raw_return, "cost_return": cost_return, "tax_return": tax_return,
                "net_return": net_return, "status": status, "reason": reason,
                "mfe": mfe, "mfe_session": mfe_date, "mae": mae, "mae_session": mae_date,
                "analysis_eligible": eligible,
            })
    for index, row in output_events.iterrows():
        if not row["analysis_eligible"] or row["duplicate"]:
            continue
        peers = output_events[
            output_events["analysis_eligible"]
            & output_events["symbol"].eq(row["symbol"])
            & ~output_events["event_id"].eq(row["event_id"])
            & output_events["entry_session"].ne("")
        ]
        overlap_ids = []
        for _, peer in peers.iterrows():
            start = max(cal.positions[row["entry_session"]], cal.positions[peer["entry_session"]])
            end = min(cal.positions[row["entry_session"]] + MAX_HORIZON, cal.positions[peer["entry_session"]] + MAX_HORIZON)
            if start <= end:
                overlap_ids.append(str(peer["event_id"]))
        output_events.loc[index, "overlap"] = bool(overlap_ids)
        output_events.loc[index, "overlap_event_ids"] = ";".join(sorted(overlap_ids))
    returns = pd.DataFrame(return_rows, columns=[
        "event_id", "event_row_id", "symbol", "published_date", "horizon", "entry_session", "entry_open",
        "target_session", "target_close", "raw_return", "cost_return", "tax_return", "net_return",
        "status", "reason", "mfe", "mfe_session", "mae", "mae_session", "analysis_eligible",
    ])
    return _analysis(EventStudyResult(
        output_events,
        returns,
        pd.DataFrame(),
        pd.DataFrame(columns=["horizon", "status", "reason", "count"]),
        pd.DataFrame([{
            "calendar_assumption": "explicit calendar sequence; assumed 09:00/15:30 KST instants" if cal.assumed_instants else "explicit calendar sequence and supplied open_at/close_at",
        }]),
    ), one_way_cost_bps=one_way_cost_bps, sell_tax_rate=sell_tax_rate, availability_policy=availability_policy)
