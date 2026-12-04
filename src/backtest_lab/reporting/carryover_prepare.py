"""Host-side report preparation from a v3 Run's recorded indicator metadata.

Schema v3 does not persist indicator values.  A run records only the reusable
method identity (:class:`backtest_lab.full_archive.native.read_indicator_series`:
fingerprint, indicator name, parameters, input hash, warm-up/calculation
window, algorithm version).  This module resolves those rows **once per
asset/fingerprint** through the approved indicator-method registry, verifies the
replay against the recorded identity, and translates the replayed frames into
display-ready :class:`~backtest_lab.reporting.optimized_full_report.IndicatorLine`
and :class:`~backtest_lab.reporting.optimized_full_report.AlternativeChart`
objects.

Everything returned here is derived from the immutable archive and the frozen
input closes.  Nothing is fetched, mixed from another source, persisted to a
new cache, or calculated by the browser/renderer later.  The rendered page only
aligns these already-computed series to its shared date axis.

The Run is also authoritative for case display metadata, while
``research/manifest.json`` may refine labels, descriptions, default overlays
and the alternative chart.  For case selection the carry-over registry
(:mod:`backtest_lab.strategies.gold_trend_research.carryover`) supplies the new
future-public six-case release; this adapter overrides an archived historic
seven-case release in memory without rewriting the archive.  FIXMATCH_TREND2
therefore stays readable in old Runs but is not published by new review
output.  A synthetic test supplies real precomputed SMA105 and 3LB frames; no
signal is fabricated anywhere in this module.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import pandas as pd

from ..full_archive.direct_read import ArchiveReader
from ..strategies.gold_trend_research.carryover import (
    FUTURE_PUBLIC_CASE_IDS,
    CarryoverError,
    case_definition,
)
from .optimized_full_report import (
    ASSETS,
    AlternativeChart,
    IndicatorLine,
    _case_specs,
    _connect,
    _normalise_alternatives,
    _normalise_indicators,
)

__all__ = [
    "CarryoverPrepareError",
    "PreparedPage",
    "prepare_asset_inputs",
    "prepare_report_inputs",
]

# Indicator method identities recorded by the run pipeline.  These are the
# study's approved method names, not display labels.
SMA105 = "sma105"
LINE_BREAK_3 = "line_break_3"
SMA50_DEVIATION = "sma50_deviation"

SMA105_KEY = "SMA105"
LINE_BREAK_3_KEY = "LINEBREAK_3"
SMA50_DEVIATION_KEY = "SMA50_DEVIATION"

FULL_ROTATION_LOGICAL_CASES = frozenset({"SMA105_LONG", "LINEBREAK_LONG_CASH"})

_TRADE_TYPE_ALIASES = {
    "full": "full",
    "full_rotation": "full",
    "full-rotation": "full",
    "rotation": "full",
    "partial": "partial",
    "partial_trades": "partial",
    "partial-trades": "partial",
    "monthly": "partial",
}

_INDICATOR_ALIASES = {
    "sma105": SMA105_KEY,
    "sma105_long": SMA105_KEY,
    "sma_105": SMA105_KEY,
    "sma105 long": SMA105_KEY,
    "sma50_deviation": SMA50_DEVIATION_KEY,
    "sma50 deviation": SMA50_DEVIATION_KEY,
    "sma50-deviation": SMA50_DEVIATION_KEY,
    "sma50_deviation_long": SMA50_DEVIATION_KEY,
    "sma50 deviation pyramiding": SMA50_DEVIATION_KEY,
    "line_break_3": LINE_BREAK_3_KEY,
    "line break 3": LINE_BREAK_3_KEY,
    "3-line break": LINE_BREAK_3_KEY,
    "linebreak_3": LINE_BREAK_3_KEY,
    "3lb": LINE_BREAK_3_KEY,
    "linebreak": LINE_BREAK_3_KEY,
}

_REQUIRED_METHOD_COLUMNS = {
    SMA105: ("reference_close", "sma105", "direction"),
    SMA50_DEVIATION: (
        "reference_close", "sma50", "deviation", "previous_deviation", "delta",
    ),
    LINE_BREAK_3: (
        "reference_close",
        "direction",
        "line_formed",
        "reversal",
        "line_open",
        "line_close",
        "prior_line_high",
        "prior_line_low",
        "confirmed_lines",
    ),
}

SeriesReader = Callable[[Any], Sequence[Mapping[str, Any]]]
Replayer = Callable[[Mapping[str, Any], pd.Series], pd.DataFrame]


class CarryoverPrepareError(RuntimeError):
    """The archive cannot supply the recorded report inputs honestly."""


@dataclass(frozen=True, slots=True)
class PreparedPage:
    """Explicit, already-computed inputs for one asset page.

    ``case_metadata`` follows the existing ``case_metadata.json`` override
    shape (``cases`` plus optional ``case_ids``/``status``/``notice``/
    ``initial_case``/``methods``), so it can be passed straight to
    :func:`backtest_lab.reporting.optimized_full_report.render_pages`.
    """

    asset: str
    case_metadata: Mapping[str, Any]
    indicators: Mapping[str, IndicatorLine]
    alternatives: Mapping[str, AlternativeChart]
    notes: tuple[str, ...] = field(default_factory=tuple)


def _default_series_reader(connection: Any) -> Sequence[Mapping[str, Any]]:
    from backtest_lab.full_archive.native import read_indicator_series

    return read_indicator_series(connection)


def _default_replayer(row: Mapping[str, Any], closes: pd.Series) -> pd.DataFrame:
    from backtest_lab.strategies.gold_trend_research.indicator_methods import (
        replay_indicator_series,
    )

    return replay_indicator_series(row, closes)


def _logical_case_id(case_id: str) -> str:
    _prefix, separator, suffix = str(case_id).partition("__")
    return suffix if separator else str(case_id)


def _linked_case_ids(value: Any) -> set[str]:
    """Normalise a recorded case-link column to a set of case ids."""

    if value in (None, ""):
        return set()
    if isinstance(value, str):
        return {value}
    return {str(item) for item in value}


def _definition(logical: str):
    try:
        return case_definition(logical)
    except CarryoverError:
        return None


def _read_manifest(research_dir: Path | None) -> dict[str, Any]:
    if research_dir is None:
        return {}
    path = Path(research_dir) / "manifest.json"
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise CarryoverPrepareError(f"Invalid research manifest JSON: {path}") from error
    if not isinstance(payload, Mapping):
        raise CarryoverPrepareError("Research manifest must contain an object")
    return dict(payload)


def _manifest_case_items(payload: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """Accept a mapping keyed by case id/logical id or a list of entries."""

    raw = payload.get("cases")
    if raw in (None, ""):
        return {}
    if isinstance(raw, Mapping):
        return {
            str(key): value
            for key, value in raw.items()
            if isinstance(value, Mapping)
        }
    if isinstance(raw, list):
        out: dict[str, Mapping[str, Any]] = {}
        for item in raw:
            if not isinstance(item, Mapping) or not item.get("case_id"):
                raise CarryoverPrepareError(
                    "manifest 'cases' list entries require a case_id"
                )
            out[str(item["case_id"])] = item
        return out
    raise CarryoverPrepareError("manifest 'cases' must be an object or list")


def _case_item(
    items: Mapping[str, Mapping[str, Any]], case_id: str, logical: str
) -> Mapping[str, Any]:
    for key in (case_id, logical):
        item = items.get(key)
        if item is not None:
            return item
    return {}


def _selection_tokens(payload: Mapping[str, Any]) -> set[str] | None:
    raw = payload.get("case_ids", payload.get("published_cases"))
    if raw in (None, ""):
        return None
    if isinstance(raw, str):
        raw = (raw,)
    if not isinstance(raw, Sequence):
        raise CarryoverPrepareError("manifest 'case_ids' must be a list of case ids")
    return {str(value) for value in raw}


def _review_selection(manifest: Mapping[str, Any]) -> set[str]:
    """Return the future public selection, optionally narrowed by the manifest.

    An archived Run can still record the historic seven-case release.  Only the
    six future-public cases are publishable for new review output, so that
    archived release metadata is overridden in memory: it can narrow the
    selection but it cannot re-add a retired case such as FIXMATCH_TREND2.
    """

    selection = set(FUTURE_PUBLIC_CASE_IDS)
    allowed = _selection_tokens(manifest)
    if allowed is not None:
        requested = {
            _logical_case_id(token) if "__" in token else str(token)
            for token in allowed
        }
        selection &= requested
        if not selection:
            raise CarryoverPrepareError(
                "manifest case selection contains no publishable future-public case"
            )
    return selection


def _page_cases(
    reader: ArchiveReader,
    asset: str,
    manifest: Mapping[str, Any],
    selection_override: Sequence[str] | None = None,
) -> tuple[list[Any], list[str]]:
    """Publish only the new future-public cases requested by the manifest.

    The future public selection overrides the archived historic seven-case
    release metadata without rewriting the archive.  Registered visibility is
    still authoritative for private/excluded cases and an optional ``case_ids``
    selection can narrow the six further.  The generic renderer is not
    consulted for strategy identity.
    """

    cases, excluded = _case_specs(reader, asset)
    items = _manifest_case_items(manifest)
    selection = set(selection_override) if selection_override is not None else _review_selection(manifest)
    selected: list[Any] = []
    omitted: list[str] = []
    for case in cases:
        logical = _logical_case_id(case.case_id)
        if logical not in selection:
            omitted.append(case.case_id)
            continue
        declaration = _definition(logical)
        if declaration is not None and declaration.visibility != "public":
            omitted.append(case.case_id)
            continue
        item = _case_item(items, case.case_id, logical)
        visibility = str(item.get("visibility") or "").strip().lower()
        if visibility in {"private", "excluded"}:
            omitted.append(case.case_id)
            continue
        selected.append(case)
    if not selected:
        raise CarryoverPrepareError(
            f"No publishable cases remain for asset {asset!r} after the "
            "future-public selection and recorded case selection were applied"
        )
    order = {
        case_id: position for position, case_id in enumerate(
            selection_override if selection_override is not None else FUTURE_PUBLIC_CASE_IDS
        )
    }
    selected.sort(
        key=lambda case: (
            order.get(_logical_case_id(case.case_id), len(order)),
            case.case_id,
        )
    )
    return selected, [*excluded, *omitted]


def _closes_for_series(
    reader: ArchiveReader, asset_id: str, row: Mapping[str, Any]
) -> pd.Series:
    """Frozen closes covering the recorded warm-up and calculation window."""

    prices = reader.prices(asset_id)
    if not prices:
        raise CarryoverPrepareError(
            f"No recorded input closes for indicator asset {asset_id!r}"
        )
    index = pd.DatetimeIndex([pd.Timestamp(item.timestamp) for item in prices])
    values = [float(item.close) for item in prices]
    series = pd.Series(values, index=index, dtype=float).sort_index()
    if series.index.has_duplicates:
        raise CarryoverPrepareError(
            f"Duplicate recorded close dates for indicator asset {asset_id!r}"
        )
    try:
        warmup_start = pd.Timestamp(row["warmup_start"])
        calculation_end = pd.Timestamp(row["calculation_end"])
    except (KeyError, ValueError) as error:
        raise CarryoverPrepareError(
            "Recorded indicator metadata lacks a valid warm-up/calculation window"
        ) from error
    if pd.isna(warmup_start) or pd.isna(calculation_end):
        raise CarryoverPrepareError(
            "Recorded indicator metadata lacks a valid warm-up/calculation window"
        )
    if series.index[0] > warmup_start:
        raise CarryoverPrepareError(
            f"Recorded closes for {asset_id!r} begin {series.index[0].date()} "
            f"after the recorded warm-up start {warmup_start.date()}; no fetch or "
            "source mixing is permitted"
        )
    if series.index[-1] < calculation_end:
        raise CarryoverPrepareError(
            f"Recorded closes for {asset_id!r} end {series.index[-1].date()} "
            f"before the recorded calculation end {calculation_end.date()}"
        )
    # Pass the whole immutable tail from the recorded warm-up start: the
    # recorded input_hash covers that frozen input.  Slicing at
    # calculation_end would hash a shorter series when the snapshot extends
    # past the calculation window.
    window = series.loc[warmup_start:]
    if window.empty:
        raise CarryoverPrepareError(
            f"Recorded closes for {asset_id!r} do not cover the recorded window"
        )
    return window


def _indicator_display_key(
    indicator_name: str, fingerprint: str, used: set[str]
) -> str | None:
    base = {
        SMA105: SMA105_KEY,
        SMA50_DEVIATION: SMA50_DEVIATION_KEY,
        LINE_BREAK_3: LINE_BREAK_3_KEY,
    }.get(indicator_name)
    if base is None:
        return None
    if base not in used:
        used.add(base)
        return base
    key = f"{base}:{fingerprint[:8]}"
    suffix = 1
    while key in used:
        suffix += 1
        key = f"{base}:{fingerprint[:8]}:{suffix}"
    used.add(key)
    return key


def _trade_type(value: Any, logical: str) -> str:
    text = str(value or "").strip().lower()
    if text:
        return _TRADE_TYPE_ALIASES.get(text, "partial")
    return "full" if logical in FULL_ROTATION_LOGICAL_CASES else "partial"


def _manifest_indicator_key(
    value: Any, available: Mapping[str, str]
) -> str | None:
    """Map a manifest token to one of a case's recorded display keys."""

    text = str(value or "").strip()
    if not text:
        return None
    if text in available:
        return text
    display = _INDICATOR_ALIASES.get(text.lower())
    if display and display in available:
        return display
    return None


def _case_description(case: Any, logical: str, item: Mapping[str, Any]) -> str:
    declared = str(item.get("description") or "").strip()
    if declared:
        return declared
    definition = _definition(logical)
    if definition is not None:
        return definition.description
    return (
        f"Archived case {case.case_id} from strategy {case.strategy_id!r} "
        f"revision {case.revision!r}."
    )


def _prepare_page(
    reader: ArchiveReader,
    asset: str,
    manifest: Mapping[str, Any],
    series_rows: Sequence[Mapping[str, Any]],
    replayer: Replayer,
    replay_cache: dict[tuple[str, str], pd.DataFrame] | None = None,
    selection_override: Sequence[str] | None = None,
) -> PreparedPage:
    cases, omitted = _page_cases(reader, asset, manifest, selection_override)
    page_case_ids = {case.case_id for case in cases}
    page_asset_ids = {
        str(asset_id) for case in cases for asset_id in case.asset_ids
    }
    items = _manifest_case_items(manifest)

    # One replay per (asset, fingerprint), shared by every linked case.  A
    # fingerprint already replayed for this page is never recomputed.
    relevant: dict[tuple[str, str], dict[str, Any]] = {}
    for row in series_rows:
        if not isinstance(row, Mapping):
            continue
        asset_id = str(row.get("asset_id") or "")
        fingerprint = str(row.get("fingerprint") or "")
        linked = _linked_case_ids(row.get("case_ids"))
        if not asset_id or not fingerprint or asset_id not in page_asset_ids:
            continue
        if not (linked & page_case_ids):
            continue
        bucket = relevant.setdefault(
            (asset_id, fingerprint), {"row": row, "case_ids": set()}
        )
        bucket["case_ids"].update(linked)

    cache = replay_cache if replay_cache is not None else {}
    frame_cache: dict[tuple[str, str], pd.DataFrame] = {}
    notes: list[str] = []
    if omitted:
        notes.append(
            f"{asset}: {len(omitted)} archived case(s) are not published by the "
            "recorded visibility/selection metadata."
        )
    for (asset_id, fingerprint), bucket in relevant.items():
        row = bucket["row"]
        indicator_name = str(row.get("indicator_name") or "").strip()
        required = _REQUIRED_METHOD_COLUMNS.get(indicator_name)
        if required is None:
            notes.append(
                f"{asset}: recorded indicator {indicator_name!r} has no approved "
                "display method and is not rendered."
            )
            continue
        cache_key = (asset_id, fingerprint)
        frame = cache.get(cache_key)
        if frame is None:
            closes = _closes_for_series(reader, asset_id, row)
            frame = replayer(row, closes)
            if not isinstance(frame, pd.DataFrame):
                raise CarryoverPrepareError(
                    f"Indicator replay for {asset_id!r}/{indicator_name!r} did not "
                    "return a DataFrame"
                )
            missing = [column for column in required if column not in frame]
            if missing:
                raise CarryoverPrepareError(
                    f"Indicator replay for {asset_id!r}/{indicator_name!r} is missing "
                    f"columns: {', '.join(missing)}"
                )
            cache[cache_key] = frame
        calculation_end = pd.Timestamp(row["calculation_end"])
        if not frame.empty and frame.index[-1] > calculation_end:
            frame = frame.loc[:calculation_end]
        frame_cache[cache_key] = frame

    used_keys: set[str] = set()
    indicators: dict[str, IndicatorLine] = {}
    alternatives: dict[str, AlternativeChart] = {}
    fingerprint_keys: dict[tuple[str, str], str] = {}
    for (asset_id, fingerprint), frame in frame_cache.items():
        indicator_name = str(relevant[(asset_id, fingerprint)]["row"]["indicator_name"]).strip()
        key = _indicator_display_key(indicator_name, fingerprint, used_keys)
        if key is None:
            continue
        fingerprint_keys[(asset_id, fingerprint)] = key
        if indicator_name == SMA105:
            values = pd.to_numeric(frame["sma105"], errors="coerce").dropna()
            if values.empty:
                notes.append(
                    f"{asset}: the recorded SMA105 replay has no valid value in its "
                    "calculation window; no overlay is drawn."
                )
                continue
            indicators[key] = IndicatorLine(
                key=key,
                label=SMA105_KEY,
                unit="USD",
                basis="105 trading-day Close · recorded method replay",
                values=values.astype(float),
            )
        elif indicator_name == SMA50_DEVIATION:
            values = pd.to_numeric(frame["deviation"], errors="coerce")
            if not values.notna().any():
                notes.append(
                    f"{asset}: the recorded SMA50 deviation replay has no valid "
                    "value in its calculation window; no alternative is drawn."
                )
                continue
            alternatives[key] = AlternativeChart(
                key=key,
                label="SMA50 Deviation",
                unit="%",
                basis="50-session adjusted Close · recorded method replay",
                chart_type="line",
                frame=pd.DataFrame(
                    {"values": values.astype(float)}, index=frame.index
                ),
            )
        elif indicator_name == LINE_BREAK_3:
            alternatives[key] = AlternativeChart(
                key=key,
                label="3LB Line Break",
                unit="USD",
                basis="confirmed close blocks · recorded method replay",
                frame=frame,
            )

    if frame_cache:
        notes.append(
            f"{asset}: replayed {len(frame_cache)} indicator series from recorded "
            "metadata once per asset/fingerprint; the recorded identity was "
            "verified host-side."
        )

    # Each case sees only the series its own case_indicator_series rows linked;
    # linked methods are therefore resolved per case, not from an asset-wide
    # union that could borrow another case's series.
    case_series_keys: dict[str, dict[str, str]] = {
        case_id: {} for case_id in page_case_ids
    }
    for (asset_id, fingerprint), key in fingerprint_keys.items():
        method = str(
            relevant[(asset_id, fingerprint)]["row"]["indicator_name"]
        ).strip()
        for case_id in relevant[(asset_id, fingerprint)]["case_ids"]:
            case_series_keys.setdefault(case_id, {})[method] = key

    payload_cases: dict[str, dict[str, Any]] = {}
    for case in cases:
        logical = _logical_case_id(case.case_id)
        item = _case_item(items, case.case_id, logical)
        linked_keys = case_series_keys.get(case.case_id, {})
        linked_display = {
            key: method for method, key in linked_keys.items()
        }
        defaults: list[str] = []
        declared = item.get("indicators") or ()
        if isinstance(declared, str):
            declared = (declared,)
        for token in declared:
            key = _manifest_indicator_key(token, linked_display)
            if key and key in indicators and key not in defaults:
                defaults.append(key)
            elif key is None:
                notes.append(
                    f"{case.case_id}: declared indicator {token!r} is not present "
                    "in the recorded indicator metadata for this case."
                )
        if not declared and logical == "SMA105_LONG":
            key = linked_keys.get(SMA105)
            if key and key in indicators and key not in defaults:
                defaults.append(key)

        declared_alternative = item.get("alternative")
        alternative_key = (
            _manifest_indicator_key(declared_alternative, linked_display)
            if declared_alternative
            else None
        )
        if declared_alternative and alternative_key is None:
            notes.append(
                f"{case.case_id}: declared alternative {declared_alternative!r} is "
                "not present in the recorded indicator metadata for this case."
            )
        if not declared_alternative and logical in {"LINEBREAK_LONG_CASH", "SMA50"}:
            method = LINE_BREAK_3 if logical == "LINEBREAK_LONG_CASH" else SMA50_DEVIATION
            candidate = linked_keys.get(method)
            if candidate and candidate in alternatives:
                alternative_key = candidate
        if alternative_key and alternative_key not in alternatives:
            alternative_key = None

        declaration = _definition(logical)
        payload_cases[case.case_id] = {
            "label": str(item.get("label") or (declaration.label if declaration else case.label)),
            "description": _case_description(case, logical, item),
            "trade_type": _trade_type(item.get("trade_type"), logical),
            "indicators": tuple(defaults),
            "alternative": alternative_key,
            "ex_post": bool(
                item.get("ex_post", declaration.ex_post if declaration else False)
            ),
            "visibility": str(
                item.get("visibility")
                or (declaration.visibility if declaration else "public")
            ),
        }

    payload: dict[str, Any] = {
        "cases": payload_cases,
        "case_ids": [case.case_id for case in cases],
    }
    for key in ("status", "notice", "methods"):
        if key in manifest:
            payload[key] = manifest[key]
    declared_initial = manifest.get("initial_case")
    if declared_initial not in (None, ""):
        raw_initial = str(declared_initial)
        if raw_initial in page_case_ids or any(
            _logical_case_id(case_id) == raw_initial for case_id in page_case_ids
        ):
            payload["initial_case"] = declared_initial
        else:
            notes.append(
                f"{asset}: declared initial case {raw_initial!r} is not in the "
                "published selection; the report falls back to its recorded order."
            )

    return PreparedPage(
        asset=asset,
        case_metadata=payload,
        indicators=_normalise_indicators(indicators),
        alternatives=_normalise_alternatives(alternatives),
        notes=tuple(notes),
    )


def prepare_asset_inputs(
    db_path: str | Path,
    asset: str,
    *,
    research_dir: str | Path | None = None,
    series_reader: SeriesReader | None = None,
    replayer: Replayer | None = None,
) -> PreparedPage:
    """Prepare one asset page; see :func:`prepare_report_inputs`."""

    db = Path(db_path)
    if not db.is_file():
        raise FileNotFoundError(f"SQLite archive not found: {db}")
    manifest = _read_manifest(None if research_dir is None else Path(research_dir))
    reader_rows = series_reader or _default_series_reader
    replay = replayer or _default_replayer
    connection = _connect(db)
    try:
        reader = ArchiveReader(connection)
        rows = list(reader_rows(connection) or ())
        return _prepare_page(reader, asset, manifest, rows, replay, {})
    finally:
        connection.close()


def prepare_report_inputs(
    db_path: str | Path,
    research_dir: str | Path | None = None,
    *,
    assets: Sequence[str] = ASSETS,
    series_reader: SeriesReader | None = None,
    replayer: Replayer | None = None,
) -> dict[str, PreparedPage]:
    """Prepare every asset page of one v3 Run.

    ``series_reader`` and ``replayer`` are injectable for tests and alternative
    hosts; by default they are the approved Run metadata reader and method
    registry replay.  Every replay is cached in memory for the duration of this
    call only; nothing is written back to the Run, research directory, or a new
    cache file.
    """

    db = Path(db_path)
    if not db.is_file():
        raise FileNotFoundError(f"SQLite archive not found: {db}")
    manifest = _read_manifest(None if research_dir is None else Path(research_dir))
    reader_rows = series_reader or _default_series_reader
    replay = replayer or _default_replayer
    connection = _connect(db)
    try:
        reader = ArchiveReader(connection)
        rows = list(reader_rows(connection) or ())
        replay_cache: dict[tuple[str, str], pd.DataFrame] = {}
        pages = {
            str(asset): _prepare_page(
                reader, str(asset), manifest, rows, replay, replay_cache
            )
            for asset in assets
        }
    finally:
        connection.close()
    return pages
