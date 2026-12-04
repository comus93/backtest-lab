"""Registered indicator calculation methods for the carry-over research.

Only the already approved calculations are exposed:

``sma50_deviation``
    the trailing 50-close SMA and ``D = 100 * (Close / SMA50 - 1)``, with the
    prior completed deviation and its delta (next-session execution is a caller
    rule).
``sma105``
    :func:`backtest_lab.strategies.multi_asset_weekly_sma.r01.daily_sma_signals`
    over the frozen reference Close, unchanged (105 completed closes including
    the signal close; next-session execution is a caller rule).
``line_break_3``
    :func:`backtest_lab.strategies.multi_asset_weekly_sma.line_break.daily_line_break_signals`
    with three reversal lines, unchanged (confirmed blocks only).

The module adds method registration, immutable-input hashing, calculation
metadata/fingerprints, replay verification and common active-start derivation.
It never stores indicator values, never fetches or mixes price sources and
never changes an existing signal function.

Identity
--------
A series fingerprint is the SHA-256 of canonical JSON over exactly:
``indicator_name``, ``asset_id``, ``input_hash``, ``price_basis``,
``parameters``, ``algorithm_version``, ``warmup_start``, ``calculation_start``
and ``calculation_end``.  ``algorithm_version`` itself records the registered
method version plus a SHA-256 of the implementing source files and a SHA-256 of
the dependency versions.  Any changed dimension therefore produces a new
fingerprint and is never shared.

Warm-up eligibility
-------------------
SMA is eligible from the first non-NaN ``sma105`` row.  A Close exactly equal to
the SMA has ``direction == 0`` but is still a valid signal (existing cash
rule), so direction is deliberately not used for SMA eligibility.  3LB needs a
non-zero confirmed direction and at least three confirmed blocks.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

import numpy as np
import pandas as pd

from backtest_lab.strategies.multi_asset_weekly_sma import line_break as _line_break_module
from backtest_lab.strategies.multi_asset_weekly_sma import r01 as _r01_module
from backtest_lab.strategies.multi_asset_weekly_sma.line_break import (
    DEFAULT_REVERSAL_LINES,
    daily_line_break_signals,
)
from backtest_lab.strategies.multi_asset_weekly_sma.r01 import (
    SMA_DAYS,
    daily_sma_signals,
)

INDICATOR_SMA105 = "sma105"
INDICATOR_LINE_BREAK = "line_break_3"
INDICATOR_SMA50_DEVIATION = "sma50_deviation"
INDICATOR_NAMES = (
    INDICATOR_SMA105,
    INDICATOR_LINE_BREAK,
    INDICATOR_SMA50_DEVIATION,
)
SMA50_DAYS = 50

MIN_CONFIRMED_BLOCKS = 3
NUMERIC_ABS_TOL = 1e-9
NUMERIC_REL_TOL = 1e-9
MAX_MISMATCH_SAMPLES = 5

_SELF_SOURCE = Path(__file__).resolve()
_SMA_SOURCES = (Path(_r01_module.__file__).resolve(), _SELF_SOURCE)
_LINE_BREAK_SOURCES = (Path(_line_break_module.__file__).resolve(), _SELF_SOURCE)
_ALGORITHM_VERSION_RE = re.compile(
    r"^(?P<version>[A-Za-z0-9_.\-]+)\|code:(?P<code>[0-9a-f]{64})"
    r"\|deps:(?P<deps>[0-9a-f]{64})$"
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class IndicatorMethodError(Exception):
    """Base class for registered-method failures."""


class UnknownIndicatorMethod(IndicatorMethodError):
    """The requested indicator name is not in the approved registry."""


class IndicatorParameterError(IndicatorMethodError):
    """Parameters differ from the approved normalized method parameters."""


class IndicatorWindowError(IndicatorMethodError):
    """The requested calculation window is inconsistent with the input."""


class IndicatorCalendarError(IndicatorMethodError):
    """Asset calendars differ or a required next session is missing."""


class IndicatorEligibilityError(IndicatorMethodError):
    """An approved method is not warm enough to derive an active start."""


class IndicatorFingerprintMismatch(IndicatorMethodError):
    """Recorded fingerprint/hash dimensions do not match recomputation."""


class IndicatorReplayMismatch(IndicatorMethodError):
    """Replayed signal values differ from the original execution."""


# ---------------------------------------------------------------------------
# canonical encoding
# ---------------------------------------------------------------------------


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _require_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise IndicatorMethodError(
            f"{field_name} must be a string, got {type(value).__name__}"
        )
    text = value.strip()
    if not text:
        raise IndicatorMethodError(f"{field_name} must not be empty")
    return text


def _require_sha256(value: Any, field_name: str) -> str:
    text = _require_text(value, field_name)
    if not _SHA256_RE.match(text):
        raise IndicatorMethodError(f"{field_name} must be lowercase SHA-256 hex")
    return text


def canonical_price_basis(value: Any) -> str:
    """Canonical price-basis token (the stored asset basis, not prose)."""

    text = _require_text(value, "price_basis")
    # Run metadata may describe the basis ("... close used for signal and
    # execution"); the stable basis identity is its first token, which matches
    # assets.price_basis in the same Run.
    return text.split()[0]


def _iso_date(value: Any, field_name: str) -> str:
    if value is None or value is pd.NaT:
        raise IndicatorWindowError(f"{field_name} must not be None/NaT")
    try:
        stamp = pd.Timestamp(value)
    except (TypeError, ValueError) as exc:
        raise IndicatorWindowError(f"{field_name} is not a valid date") from exc
    if pd.isna(stamp):
        raise IndicatorWindowError(f"{field_name} is not a valid date")
    if stamp.tzinfo is not None:
        raise IndicatorWindowError(f"{field_name} must be timezone-naive")
    return stamp.date().isoformat()


def _date_index(values: Iterable[Any], field_name: str) -> pd.DatetimeIndex:
    try:
        index = pd.DatetimeIndex(values)
    except (TypeError, ValueError) as exc:
        raise IndicatorWindowError(f"{field_name} must be dates") from exc
    if index.tz is not None:
        raise IndicatorWindowError(f"{field_name} must be timezone-naive")
    return index.normalize()


def _normalize_closes(closes: Any, field_name: str = "closes") -> pd.Series:
    if not isinstance(closes, pd.Series):
        raise IndicatorMethodError(
            f"{field_name} must be a pandas Series, got {type(closes).__name__}"
        )
    if not isinstance(closes.index, pd.DatetimeIndex):
        raise IndicatorWindowError(f"{field_name} requires a DatetimeIndex")
    data = closes.astype(float).copy()
    if data.index.tz is not None:
        raise IndicatorWindowError(f"{field_name} index must be timezone-naive")
    data.index = data.index.normalize()
    if data.index.has_duplicates:
        raise IndicatorWindowError(f"{field_name} index has duplicate dates")
    if not data.index.is_monotonic_increasing:
        data = data.sort_index()
    if data.empty:
        raise IndicatorWindowError(f"{field_name} must not be empty")
    if data.isna().any():
        raise IndicatorWindowError(f"{field_name} must not contain missing closes")
    values = data.to_numpy(dtype=float)
    if not np.isfinite(values).all() or (values <= 0).any():
        raise IndicatorWindowError(f"{field_name} must be finite and positive")
    return data


def hash_price_series(closes: Any) -> str:
    """Deterministic SHA-256 of an immutable Close series (date, exact float)."""

    data = _normalize_closes(closes)
    payload = [
        [stamp.date().isoformat(), float(value).hex()]
        for stamp, value in data.items()
    ]
    return _sha256_text(_canonical_json(payload))


def default_dependency_versions() -> dict[str, str]:
    """Versions that can change the calculation result; no optional packages."""

    return {
        "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "numpy": str(np.__version__),
        "pandas": str(pd.__version__),
    }


_CALCULATION_DEPENDENCIES = ("python", "numpy", "pandas")


def _dependency_hash(versions: Mapping[str, Any] | None) -> str:
    """Hash only dependencies that can change these calculations.

    Run metadata may record unrelated packages (ffn/scipy); they are not part
    of this method identity, so every reader hashes the same relevant subset.
    """

    if versions is None:
        versions = default_dependency_versions()
    if not isinstance(versions, Mapping) or not versions:
        raise IndicatorMethodError("dependency_versions must be a non-empty mapping")
    normalized: dict[str, str] = {}
    for key, value in versions.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise IndicatorMethodError("dependency_versions keys/values must be strings")
        if not key.strip() or not value.strip():
            raise IndicatorMethodError("dependency_versions must not be empty")
        normalized[key] = value
    missing = [key for key in _CALCULATION_DEPENDENCIES if key not in normalized]
    if missing:
        raise IndicatorMethodError(
            f"dependency_versions missing calculation dependencies: {missing}"
        )
    relevant = {key: normalized[key] for key in _CALCULATION_DEPENDENCIES}
    return _sha256_text(_canonical_json(relevant))


def _source_hash(paths: Iterable[Path]) -> str:
    files = sorted(
        {Path(path).resolve() for path in paths},
        key=lambda path: (path.name, str(path)),
    )
    if not files:
        raise IndicatorMethodError("a method must declare its source files")
    payload = []
    for path in files:
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise IndicatorMethodError(f"cannot hash method source {path}") from exc
        payload.append([path.name, hashlib.sha256(raw).hexdigest()])
    return _sha256_text(_canonical_json(payload))


def parse_algorithm_version(value: Any) -> tuple[str, str, str]:
    """Split ``version|code:<sha256>|deps:<sha256>`` or fail closed."""

    text = _require_text(value, "algorithm_version")
    match = _ALGORITHM_VERSION_RE.match(text)
    if match is None:
        raise IndicatorFingerprintMismatch(
            "algorithm_version must be '<version>|code:<sha256>|deps:<sha256>'"
        )
    return match.group("version"), match.group("code"), match.group("deps")


def series_fingerprint(
    *,
    indicator_name: str,
    asset_id: str,
    input_hash: str,
    price_basis: str,
    parameters: Mapping[str, Any],
    algorithm_version: str,
    warmup_start: str,
    calculation_start: str,
    calculation_end: str,
) -> str:
    """Canonical identity of one reusable indicator series."""

    payload = {
        "indicator_name": _require_text(indicator_name, "indicator_name"),
        "asset_id": _require_text(asset_id, "asset_id"),
        "input_hash": _require_sha256(input_hash, "input_hash"),
        "price_basis": canonical_price_basis(price_basis),
        "parameters": dict(parameters),
        "algorithm_version": _require_text(algorithm_version, "algorithm_version"),
        "warmup_start": _iso_date(warmup_start, "warmup_start"),
        "calculation_start": _iso_date(calculation_start, "calculation_start"),
        "calculation_end": _iso_date(calculation_end, "calculation_end"),
    }
    return _sha256_text(_canonical_json(payload))


# ---------------------------------------------------------------------------
# registry
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MethodDefinition:
    indicator_name: str
    version: str
    parameter_defaults: Mapping[str, Any]
    source_paths: tuple[Path, ...]
    compute: Callable[[pd.Series, Mapping[str, Any]], pd.DataFrame]
    value_columns: tuple[str, ...]

    def algorithm_version(self, code_sha: str, deps_sha: str) -> str:
        return f"{self.version}|code:{code_sha}|deps:{deps_sha}"


def _compute_sma105(
    closes: pd.Series, parameters: Mapping[str, Any]
) -> pd.DataFrame:
    return daily_sma_signals(closes, int(parameters["days"]))


def _compute_sma50_deviation(
    closes: pd.Series, parameters: Mapping[str, Any]
) -> pd.DataFrame:
    sma50 = closes.rolling(int(parameters["days"]), min_periods=int(parameters["days"])).mean()
    deviation = 100.0 * (closes / sma50 - 1.0)
    previous_deviation = deviation.shift(1)
    return pd.DataFrame(
        {
            "reference_close": closes,
            "sma50": sma50,
            "deviation": deviation,
            "previous_deviation": previous_deviation,
            "delta": deviation - previous_deviation,
        },
        index=closes.index,
    )


def _compute_line_break_3(
    closes: pd.Series, parameters: Mapping[str, Any]
) -> pd.DataFrame:
    return daily_line_break_signals(closes, int(parameters["reversal_lines"]))


_REGISTRY: dict[str, MethodDefinition] = {
    INDICATOR_SMA50_DEVIATION: MethodDefinition(
        indicator_name=INDICATOR_SMA50_DEVIATION,
        version="sma50_deviation.v1",
        parameter_defaults={
            "days": SMA50_DAYS,
            "input_field": "reference_close",
            "initialization": "first_valid_after_days",
        },
        source_paths=(_SELF_SOURCE,),
        compute=_compute_sma50_deviation,
        value_columns=(
            "reference_close",
            "sma50",
            "deviation",
            "previous_deviation",
            "delta",
        ),
    ),
    INDICATOR_SMA105: MethodDefinition(
        indicator_name=INDICATOR_SMA105,
        version="sma105.v1",
        parameter_defaults={
            "days": SMA_DAYS,
            "input_field": "reference_close",
            "initialization": "first_valid_after_days",
        },
        source_paths=_SMA_SOURCES,
        compute=_compute_sma105,
        value_columns=("reference_close", "sma105", "direction"),
    ),
    INDICATOR_LINE_BREAK: MethodDefinition(
        indicator_name=INDICATOR_LINE_BREAK,
        version="line_break_3.v1",
        parameter_defaults={
            "reversal_lines": DEFAULT_REVERSAL_LINES,
            "input_field": "reference_close",
            "initialization": "first_reference_close_baseline",
            "min_confirmed_blocks": MIN_CONFIRMED_BLOCKS,
        },
        source_paths=_LINE_BREAK_SOURCES,
        compute=_compute_line_break_3,
        value_columns=(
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
    ),
}

METHODS: Mapping[str, MethodDefinition] = _REGISTRY


def method_definition(indicator_name: str) -> MethodDefinition:
    name = _require_text(indicator_name, "indicator_name")
    try:
        return _REGISTRY[name]
    except KeyError as exc:
        raise UnknownIndicatorMethod(
            f"unknown indicator_name {name!r}; approved methods: {sorted(_REGISTRY)}"
        ) from exc


def normalize_parameters(
    indicator_name: str, parameters: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Return the approved normalized parameters for one registered method."""

    method = method_definition(indicator_name)
    defaults = dict(method.parameter_defaults)
    supplied = {} if parameters is None else dict(parameters)
    unknown = sorted(set(supplied) - set(defaults))
    if unknown:
        raise IndicatorParameterError(
            f"{method.indicator_name} does not accept parameters: {unknown}"
        )
    merged = dict(defaults)
    merged.update(supplied)
    for fixed in ("input_field", "initialization"):
        if merged[fixed] != defaults[fixed]:
            raise IndicatorParameterError(
                f"{method.indicator_name}.{fixed} must remain {defaults[fixed]!r}"
            )
    if method.indicator_name in (INDICATOR_SMA105, INDICATOR_SMA50_DEVIATION):
        days = merged["days"]
        if isinstance(days, bool) or not isinstance(days, (int, np.integer)):
            raise IndicatorParameterError(f"{method.indicator_name}.days must be an integer")
        if int(days) < 2:
            raise IndicatorParameterError(f"{method.indicator_name}.days must be >= 2")
        merged["days"] = int(days)
    else:
        lines = merged["reversal_lines"]
        if isinstance(lines, bool) or not isinstance(lines, (int, np.integer)):
            raise IndicatorParameterError("line_break_3.reversal_lines must be an integer")
        if int(lines) < 2:
            raise IndicatorParameterError("line_break_3.reversal_lines must be >= 2")
        merged["reversal_lines"] = int(lines)
        blocks = merged["min_confirmed_blocks"]
        if isinstance(blocks, bool) or not isinstance(blocks, (int, np.integer)):
            raise IndicatorParameterError(
                "line_break_3.min_confirmed_blocks must be an integer"
            )
        if int(blocks) < 1:
            raise IndicatorParameterError(
                "line_break_3.min_confirmed_blocks must be >= 1"
            )
        merged["min_confirmed_blocks"] = int(blocks)
    return {key: merged[key] for key in sorted(merged)}


def parameters_json(parameters: Mapping[str, Any]) -> str:
    return _canonical_json(dict(parameters))


# ---------------------------------------------------------------------------
# frames
# ---------------------------------------------------------------------------


def _validate_frame(
    indicator_name: str,
    frame: Any,
    closes: pd.Series,
) -> pd.DataFrame:
    method = method_definition(indicator_name)
    if not isinstance(frame, pd.DataFrame):
        raise IndicatorMethodError(f"{indicator_name} must return a DataFrame")
    if not frame.index.equals(closes.index):
        raise IndicatorMethodError(f"{indicator_name} returned a different date index")
    missing = sorted(set(method.value_columns) - set(frame.columns))
    if missing:
        raise IndicatorMethodError(
            f"{indicator_name} is missing columns: {missing}"
        )
    extra = sorted(set(frame.columns) - set(method.value_columns), key=str)
    if extra:
        raise IndicatorMethodError(
            f"{indicator_name} returned unexpected columns: {extra}"
        )
    result = frame.loc[:, list(method.value_columns)]
    numeric = (
        "reference_close",
        "sma50",
        "sma105",
        "deviation",
        "previous_deviation",
        "delta",
        "line_open",
        "line_close",
        "prior_line_high",
        "prior_line_low",
    )
    for column in (name for name in numeric if name in result.columns):
        values = result[column]
        if not pd.api.types.is_numeric_dtype(values):
            raise IndicatorMethodError(f"{indicator_name}.{column} must be numeric")
        finite = values.dropna()
        if not np.isfinite(finite.to_numpy(dtype=float)).all():
            raise IndicatorMethodError(f"{indicator_name}.{column} must be finite")
    if INDICATOR_SMA50_DEVIATION == indicator_name:
        first_valid = result["deviation"].first_valid_index()
        if first_valid is not None and result.loc[first_valid:, "deviation"].isna().any():
            raise IndicatorMethodError("sma50_deviation has an internal NaN gap")
    elif INDICATOR_SMA105 == indicator_name:
        directions = set(int(v) for v in result["direction"].unique())
        if not directions <= {-1, 0, 1}:
            raise IndicatorMethodError("sma105.direction must be -1, 0 or 1")
        first_valid = result["sma105"].first_valid_index()
        if first_valid is None:
            raise IndicatorEligibilityError("sma105 has no valid observation")
        # Only the leading warm-up prefix may be NaN.
        if result.loc[first_valid:, "sma105"].isna().any():
            raise IndicatorMethodError("sma105 has an internal NaN gap")
    else:
        directions = set(int(v) for v in result["direction"].unique())
        if not directions <= {-1, 0, 1}:
            raise IndicatorMethodError("line_break_3.direction must be -1, 0 or 1")
        for column in ("line_formed", "reversal"):
            if not pd.api.types.is_bool_dtype(result[column]):
                raise IndicatorMethodError(f"line_break_3.{column} must be boolean")
        if not pd.api.types.is_integer_dtype(result["confirmed_lines"]):
            raise IndicatorMethodError("line_break_3.confirmed_lines must be integer")
        if result["confirmed_lines"].lt(0).any():
            raise IndicatorMethodError("line_break_3.confirmed_lines must be >= 0")
    return result


def _frames_close(
    expected: pd.DataFrame,
    actual: pd.DataFrame,
    *,
    indicator_name: str,
    max_samples: int = MAX_MISMATCH_SAMPLES,
) -> None:
    if not isinstance(expected, pd.DataFrame):
        raise IndicatorReplayMismatch("expected_frame must be a DataFrame")
    if not expected.index.equals(actual.index):
        missing = expected.index.difference(actual.index)
        extra = actual.index.difference(expected.index)
        samples = [stamp.date().isoformat() for stamp in list(missing)[:max_samples]]
        samples += [stamp.date().isoformat() for stamp in list(extra)[:max_samples]]
        raise IndicatorReplayMismatch(
            f"{indicator_name}: replay dates differ; sample={samples}"
        )
    if list(expected.columns) != list(actual.columns):
        raise IndicatorReplayMismatch(
            f"{indicator_name}: replay columns differ: "
            f"{list(expected.columns)} != {list(actual.columns)}"
        )
    for column in expected.columns:
        left = expected[column]
        right = actual[column]
        if pd.api.types.is_bool_dtype(left) or pd.api.types.is_bool_dtype(right):
            mismatched = left.astype("boolean").fillna(False) != right.astype(
                "boolean"
            ).fillna(False)
        elif pd.api.types.is_integer_dtype(left) and pd.api.types.is_integer_dtype(
            right
        ):
            mismatched = left != right
        elif pd.api.types.is_numeric_dtype(left) and pd.api.types.is_numeric_dtype(
            right
        ):
            left_values = left.to_numpy(dtype=float)
            right_values = right.to_numpy(dtype=float)
            left_nan = np.isnan(left_values)
            right_nan = np.isnan(right_values)
            mismatched = pd.Series(left_nan != right_nan, index=expected.index)
            both = ~left_nan & ~right_nan
            if both.any():
                close = np.isclose(
                    left_values[both],
                    right_values[both],
                    rtol=NUMERIC_REL_TOL,
                    atol=NUMERIC_ABS_TOL,
                )
                column_mismatch = pd.Series(False, index=expected.index)
                column_mismatch.iloc[np.flatnonzero(both)] = ~close
                mismatched = mismatched | column_mismatch
        else:
            mismatched = left.fillna("<NA>") != right.fillna("<NA>")
        if bool(mismatched.any()):
            samples = []
            for stamp in list(mismatched[mismatched].index)[:max_samples]:
                samples.append(
                    (
                        stamp.date().isoformat(),
                        _sample_value(left.loc[stamp]),
                        _sample_value(right.loc[stamp]),
                    )
                )
            raise IndicatorReplayMismatch(
                f"{indicator_name}.{column}: replay differs at "
                f"{int(mismatched.sum())} row(s); sample={samples}"
            )


def _sample_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (float, np.floating)):
        number = float(value)
        if math.isnan(number):
            return "NaN"
        if math.isinf(number):
            return "Inf" if number > 0 else "-Inf"
        return float(f"{number:.12g}")
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    text = str(value)
    return text if len(text) <= 60 else text[:57] + "..."


# ---------------------------------------------------------------------------
# series metadata
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IndicatorSeriesMetadata:
    """DB metadata for one reusable method/series identity (no values)."""

    fingerprint: str
    asset_id: str
    indicator_name: str
    parameters: Mapping[str, Any]
    input_hash: str
    warmup_start: str
    calculation_start: str
    calculation_end: str
    algorithm_version: str
    price_basis: str
    code_sha: str = field(default="")
    dependency_versions: Mapping[str, Any] = field(default_factory=dict)

    @property
    def parameters_json(self) -> str:
        return parameters_json(self.parameters)

    @property
    def deps_sha(self) -> str:
        return parse_algorithm_version(self.algorithm_version)[2]

    def canonical_fingerprint(self) -> str:
        return series_fingerprint(
            indicator_name=self.indicator_name,
            asset_id=self.asset_id,
            input_hash=self.input_hash,
            price_basis=self.price_basis,
            parameters=self.parameters,
            algorithm_version=self.algorithm_version,
            warmup_start=self.warmup_start,
            calculation_start=self.calculation_start,
            calculation_end=self.calculation_end,
        )

    def db_fields(self) -> dict[str, Any]:
        """JSON-safe row fields, including ``price_basis`` for FK validation."""

        return {
            "asset_id": self.asset_id,
            "indicator_name": self.indicator_name,
            "fingerprint": self.fingerprint,
            "parameters": dict(self.parameters),
            "parameters_json": self.parameters_json,
            "input_hash": self.input_hash,
            "warmup_start": self.warmup_start,
            "calculation_start": self.calculation_start,
            "calculation_end": self.calculation_end,
            "algorithm_version": self.algorithm_version,
            "price_basis": self.price_basis,
            "code_sha": self.code_sha,
            "dependency_versions": dict(self.dependency_versions),
        }

    @classmethod
    def from_row(
        cls,
        row: Mapping[str, Any],
        *,
        price_basis: str | None = None,
    ) -> "IndicatorSeriesMetadata":
        if not isinstance(row, Mapping):
            raise IndicatorMethodError("indicator metadata must be a mapping")
        basis = price_basis if price_basis is not None else row.get("price_basis")
        if basis is None:
            raise IndicatorMethodError(
                "indicator metadata requires price_basis (joined from assets)"
            )
        basis = canonical_price_basis(basis)
        parameters = row.get("parameters")
        if parameters is None:
            raw = row.get("parameters_json")
            if not isinstance(raw, str):
                raise IndicatorMethodError("indicator metadata requires parameters_json")
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise IndicatorMethodError("parameters_json is not valid JSON") from exc
            if not isinstance(parsed, Mapping):
                raise IndicatorMethodError("parameters_json must be an object")
            parameters = dict(parsed)
        if not isinstance(parameters, Mapping):
            raise IndicatorMethodError("indicator parameters must be a mapping")
        algorithm_version = _require_text(
            row.get("algorithm_version"), "algorithm_version"
        )
        code_sha = parse_algorithm_version(algorithm_version)[1]
        return cls(
            fingerprint=_require_sha256(row.get("fingerprint"), "fingerprint"),
            asset_id=_require_text(row.get("asset_id"), "asset_id"),
            indicator_name=_require_text(row.get("indicator_name"), "indicator_name"),
            parameters=dict(parameters),
            input_hash=_require_sha256(row.get("input_hash"), "input_hash"),
            warmup_start=_iso_date(row.get("warmup_start"), "warmup_start"),
            calculation_start=_iso_date(
                row.get("calculation_start"), "calculation_start"
            ),
            calculation_end=_iso_date(row.get("calculation_end"), "calculation_end"),
            algorithm_version=algorithm_version,
            price_basis=_require_text(basis, "price_basis"),
            code_sha=code_sha,
            dependency_versions={},
        )


@dataclass(frozen=True)
class IndicatorSeries:
    metadata: IndicatorSeriesMetadata
    frame: pd.DataFrame
    method: MethodDefinition

    @property
    def visible_frame(self) -> pd.DataFrame:
        """Signals available for reporting from ``calculation_start`` onward."""

        return self.frame.loc[str(self.metadata.calculation_start):]

    def replay(
        self,
        closes: pd.Series,
        *,
        expected_frame: pd.DataFrame | None = None,
    ) -> pd.DataFrame:
        return replay_indicator_series(
            self.metadata, closes, expected_frame=expected_frame
        )


@dataclass(frozen=True)
class AssetIndicatorMethods:
    """Both approved methods computed once from one immutable asset Close."""

    asset_id: str
    calendar: pd.DatetimeIndex
    input_hash: str
    sma105: pd.DataFrame
    line_break_3: pd.DataFrame
    sma50_deviation: pd.DataFrame
    sma_parameters: Mapping[str, Any]
    line_break_parameters: Mapping[str, Any]
    sma50_parameters: Mapping[str, Any] = field(default_factory=dict)

    @property
    def frames(self) -> dict[str, pd.DataFrame]:
        # Preserve the carry-over two-method view; the new r02 method is
        # available explicitly through frame()/INDICATOR_NAMES.
        return {
            INDICATOR_SMA105: self.sma105,
            INDICATOR_LINE_BREAK: self.line_break_3,
        }

    def frame(self, indicator_name: str) -> pd.DataFrame:
        method = method_definition(indicator_name)
        if method.indicator_name == INDICATOR_SMA50_DEVIATION:
            return self.sma50_deviation
        return self.frames[method.indicator_name]

    @property
    def warmup_start(self) -> str:
        return self.calendar[0].date().isoformat()

    @property
    def calculation_end(self) -> str:
        return self.calendar[-1].date().isoformat()

    def series_metadata(
        self,
        indicator_name: str,
        *,
        price_basis: str,
        calculation_start: Any,
        calculation_end: Any | None = None,
        parameters: Mapping[str, Any] | None = None,
        dependency_versions: Mapping[str, Any] | None = None,
        asset_id: str | None = None,
    ) -> IndicatorSeriesMetadata:
        method = method_definition(indicator_name)
        effective = parameters
        if effective is None:
            effective = (
                self.sma50_parameters
                if method.indicator_name == INDICATOR_SMA50_DEVIATION
                else self.sma_parameters
                if method.indicator_name == INDICATOR_SMA105
                else self.line_break_parameters
            )
        series = build_indicator_series(
            method.indicator_name,
            _series_from_frame(self),
            asset_id=self.asset_id if asset_id is None else asset_id,
            price_basis=price_basis,
            warmup_start=self.warmup_start,
            calculation_start=calculation_start,
            calculation_end=(
                self.calculation_end
                if calculation_end is None
                else calculation_end
            ),
            parameters=effective,
            dependency_versions=dependency_versions,
            computed=self,
        )
        return series.metadata


def _series_from_frame(methods: AssetIndicatorMethods) -> pd.Series:
    # The reference Close column is part of both approved outputs; values are
    # identical and already validated on the shared calendar.
    reference = methods.sma105["reference_close"].astype(float)
    reference.name = methods.asset_id
    return reference


def compute_asset_methods(
    asset_id: str,
    closes: pd.Series,
    *,
    calendar: Any | None = None,
    sma_days: int = SMA_DAYS,
    reversal_lines: int = DEFAULT_REVERSAL_LINES,
    sma50_days: int = SMA50_DAYS,
) -> AssetIndicatorMethods:
    """Compute the approved methods once for one asset; reuse the result."""

    asset = _require_text(asset_id, "asset_id")
    data = _normalize_closes(closes)
    if calendar is not None:
        declared = _date_index(calendar, "calendar")
        if declared.has_duplicates:
            raise IndicatorCalendarError("calendar has duplicate dates")
        if not declared.equals(data.index):
            raise IndicatorCalendarError(
                f"{asset}: calendar differs from the supplied Close dates"
            )
    sma_parameters = normalize_parameters(
        INDICATOR_SMA105, {"days": sma_days}
    )
    line_parameters = normalize_parameters(
        INDICATOR_LINE_BREAK, {"reversal_lines": reversal_lines}
    )
    sma50_parameters = normalize_parameters(
        INDICATOR_SMA50_DEVIATION, {"days": sma50_days}
    )
    sma50 = _validate_frame(
        INDICATOR_SMA50_DEVIATION,
        _REGISTRY[INDICATOR_SMA50_DEVIATION].compute(data, sma50_parameters),
        data,
    )
    sma = _validate_frame(
        INDICATOR_SMA105,
        _REGISTRY[INDICATOR_SMA105].compute(data, sma_parameters),
        data,
    )
    line_break = _validate_frame(
        INDICATOR_LINE_BREAK,
        _REGISTRY[INDICATOR_LINE_BREAK].compute(data, line_parameters),
        data,
    )
    return AssetIndicatorMethods(
        asset_id=asset,
        calendar=data.index,
        input_hash=hash_price_series(data),
        sma105=sma,
        line_break_3=line_break,
        sma50_deviation=sma50,
        sma_parameters=sma_parameters,
        line_break_parameters=line_parameters,
        sma50_parameters=sma50_parameters,
    )


def methods_for_assets(
    closes_by_asset: Mapping[str, pd.Series],
    *,
    calendar: Any | None = None,
    sma_days: int = SMA_DAYS,
    reversal_lines: int = DEFAULT_REVERSAL_LINES,
    sma50_days: int = SMA50_DAYS,
) -> dict[str, AssetIndicatorMethods]:
    """Compute each asset exactly once; results stay in memory for sharing."""

    if not isinstance(closes_by_asset, Mapping) or not closes_by_asset:
        raise IndicatorMethodError("closes_by_asset must be a non-empty mapping")
    result: dict[str, AssetIndicatorMethods] = {}
    for asset_id in sorted(closes_by_asset):
        result[asset_id] = compute_asset_methods(
            asset_id,
            closes_by_asset[asset_id],
            calendar=calendar,
            sma_days=sma_days,
            reversal_lines=reversal_lines,
            sma50_days=sma50_days,
        )
    return result


def build_indicator_series(
    indicator_name: str,
    closes: pd.Series,
    *,
    asset_id: str,
    price_basis: str,
    warmup_start: Any,
    calculation_start: Any,
    calculation_end: Any,
    parameters: Mapping[str, Any] | None = None,
    dependency_versions: Mapping[str, Any] | None = None,
    code_sha: str | None = None,
    computed: AssetIndicatorMethods | None = None,
) -> IndicatorSeries:
    """Build metadata plus the already-computed signal frame for one method."""

    method = method_definition(indicator_name)
    normalized = normalize_parameters(method.indicator_name, parameters)
    asset = _require_text(asset_id, "asset_id")
    basis = canonical_price_basis(price_basis)
    data = _normalize_closes(closes)
    if computed is not None:
        if not isinstance(computed, AssetIndicatorMethods):
            raise IndicatorMethodError("computed must be AssetIndicatorMethods")
        # ``computed`` may carry the study symbol while the Run uses a richer
        # asset_id; the immutable input hash is the authoritative binding.
        if computed.input_hash != hash_price_series(data):
            raise IndicatorFingerprintMismatch(
                f"{asset}: computed methods do not match the supplied Close input"
            )
        expected_parameters = (
            computed.sma50_parameters
            if method.indicator_name == INDICATOR_SMA50_DEVIATION
            else computed.sma_parameters
            if method.indicator_name == INDICATOR_SMA105
            else computed.line_break_parameters
        )
        if dict(expected_parameters) != normalized:
            raise IndicatorParameterError(
                f"{asset}/{method.indicator_name}: computed methods used other parameters"
            )
        frame = computed.frame(method.indicator_name)
    else:
        frame = _validate_frame(
            method.indicator_name,
            method.compute(data, normalized),
            data,
        )

    warmup = _iso_date(warmup_start, "warmup_start")
    start = _iso_date(calculation_start, "calculation_start")
    end = _iso_date(calculation_end, "calculation_end")
    first = data.index[0].date().isoformat()
    last = data.index[-1].date().isoformat()
    if warmup != first:
        raise IndicatorWindowError(
            f"{asset}: warmup_start {warmup} must equal the first input date {first}"
        )
    index_dates = {stamp.date().isoformat() for stamp in data.index}
    for label, value in (
        ("calculation_start", start),
        ("calculation_end", end),
    ):
        if value not in index_dates:
            raise IndicatorWindowError(f"{asset}: {label} {value} is not an input date")
    if not (warmup <= start <= end <= last):
        raise IndicatorWindowError(
            f"{asset}: require warmup_start <= calculation_start <= "
            f"calculation_end <= last input date"
        )

    source_sha = _require_sha256(
        code_sha if code_sha is not None else _source_hash(method.source_paths),
        "code_sha",
    )
    deps = dict(dependency_versions) if dependency_versions is not None else None
    deps_sha = _dependency_hash(deps)
    algorithm_version = method.algorithm_version(source_sha, deps_sha)
    input_hash = hash_price_series(data)
    fingerprint = series_fingerprint(
        indicator_name=method.indicator_name,
        asset_id=asset,
        input_hash=input_hash,
        price_basis=basis,
        parameters=normalized,
        algorithm_version=algorithm_version,
        warmup_start=warmup,
        calculation_start=start,
        calculation_end=end,
    )
    metadata = IndicatorSeriesMetadata(
        fingerprint=fingerprint,
        asset_id=asset,
        indicator_name=method.indicator_name,
        parameters=normalized,
        input_hash=input_hash,
        warmup_start=warmup,
        calculation_start=start,
        calculation_end=end,
        algorithm_version=algorithm_version,
        price_basis=basis,
        code_sha=source_sha,
        dependency_versions=deps if deps is not None else default_dependency_versions(),
    )
    return IndicatorSeries(metadata=metadata, frame=frame, method=method)


# ---------------------------------------------------------------------------
# replay / verification
# ---------------------------------------------------------------------------


def replay_indicator_series(
    metadata: IndicatorSeriesMetadata | Mapping[str, Any],
    closes: pd.Series,
    *,
    expected_frame: pd.DataFrame | None = None,
    code_sha: str | None = None,
    dependency_versions: Mapping[str, Any] | None = None,
) -> pd.DataFrame:
    """Recompute one registered series and fail closed on any mismatch."""

    if isinstance(metadata, Mapping):
        meta = IndicatorSeriesMetadata.from_row(metadata)
    elif isinstance(metadata, IndicatorSeriesMetadata):
        meta = metadata
    else:
        raise IndicatorMethodError("metadata must be IndicatorSeriesMetadata or mapping")
    method = method_definition(meta.indicator_name)
    if meta.parameters != normalize_parameters(method.indicator_name, meta.parameters):
        raise IndicatorParameterError(
            f"{meta.indicator_name}: recorded parameters are not the approved normalization"
        )
    if meta.canonical_fingerprint() != meta.fingerprint:
        raise IndicatorFingerprintMismatch(
            f"{meta.asset_id}/{meta.indicator_name}: stored fingerprint does not match "
            "its recorded dimensions"
        )
    version, recorded_code, recorded_deps = parse_algorithm_version(
        meta.algorithm_version
    )
    if version != method.version:
        raise IndicatorFingerprintMismatch(
            f"{meta.indicator_name}: algorithm version {version!r} != {method.version!r}"
        )
    local_code = _require_sha256(
        code_sha if code_sha is not None else _source_hash(method.source_paths),
        "code_sha",
    )
    if local_code != recorded_code:
        raise IndicatorFingerprintMismatch(
            f"{meta.indicator_name}: implementation code hash differs from the recording"
        )
    deps_sha = _dependency_hash(dependency_versions)
    if deps_sha != recorded_deps:
        raise IndicatorFingerprintMismatch(
            f"{meta.indicator_name}: dependency versions differ from the recording"
        )
    data = _normalize_closes(closes)
    if hash_price_series(data) != meta.input_hash:
        raise IndicatorFingerprintMismatch(
            f"{meta.asset_id}/{meta.indicator_name}: input prices differ from input_hash"
        )
    first = data.index[0].date().isoformat()
    last = data.index[-1].date().isoformat()
    if meta.warmup_start != first:
        raise IndicatorWindowError(
            f"{meta.asset_id}: warmup_start {meta.warmup_start} != first input {first}"
        )
    index_dates = {stamp.date().isoformat() for stamp in data.index}
    for label, value in (
        ("calculation_start", meta.calculation_start),
        ("calculation_end", meta.calculation_end),
    ):
        if value not in index_dates:
            raise IndicatorWindowError(
                f"{meta.asset_id}: {label} {value} is not an input date"
            )
    if not (
        meta.warmup_start
        <= meta.calculation_start
        <= meta.calculation_end
        <= last
    ):
        raise IndicatorWindowError(f"{meta.asset_id}: recorded windows are inconsistent")
    frame = _validate_frame(
        method.indicator_name, method.compute(data, meta.parameters), data
    )
    if expected_frame is not None:
        _frames_close(expected_frame, frame, indicator_name=method.indicator_name)
    return frame


# ---------------------------------------------------------------------------
# common active start
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AssetReadiness:
    asset_id: str
    sma_signal_date: pd.Timestamp
    sma_execution_date: pd.Timestamp
    line_break_signal_date: pd.Timestamp
    line_break_execution_date: pd.Timestamp
    confirmed_lines: int
    eligibility_date: pd.Timestamp


@dataclass(frozen=True)
class CommonActiveStart:
    active_start: pd.Timestamp
    warmup_start: pd.Timestamp
    calculation_end: pd.Timestamp
    warmup_sessions: int
    sma_first_signal: pd.Timestamp
    line_break_first_signal: pd.Timestamp
    per_asset: tuple[AssetReadiness, ...]

    @property
    def active_start_iso(self) -> str:
        return self.active_start.date().isoformat()

    def to_metadata(self) -> dict[str, Any]:
        return {
            "active_start": self.active_start.date().isoformat(),
            "warmup_start": self.warmup_start.date().isoformat(),
            "calculation_end": self.calculation_end.date().isoformat(),
            "warmup_sessions": self.warmup_sessions,
            "sma_first_signal": self.sma_first_signal.date().isoformat(),
            "line_break_first_signal": self.line_break_first_signal.date().isoformat(),
            "assets": [
                {
                    "asset_id": item.asset_id,
                    "sma_signal_date": item.sma_signal_date.date().isoformat(),
                    "sma_execution_date": item.sma_execution_date.date().isoformat(),
                    "line_break_signal_date": item.line_break_signal_date.date().isoformat(),
                    "line_break_execution_date": item.line_break_execution_date.date().isoformat(),
                    "confirmed_lines": item.confirmed_lines,
                    "eligibility_date": item.eligibility_date.date().isoformat(),
                }
                for item in self.per_asset
            ],
        }


def _next_session(index: pd.DatetimeIndex, signal: pd.Timestamp, asset: str) -> pd.Timestamp:
    position = int(index.get_indexer([signal])[0])
    if position < 0:
        raise IndicatorCalendarError(f"{asset}: signal date is outside the calendar")
    if position + 1 >= len(index):
        raise IndicatorEligibilityError(
            f"{asset}: no eligible session after the completed signal"
        )
    return pd.Timestamp(index[position + 1])


def _coerce_methods(
    values: Mapping[str, Any],
    *,
    sma_days: int,
    reversal_lines: int,
) -> dict[str, AssetIndicatorMethods]:
    if not isinstance(values, Mapping) or not values:
        raise IndicatorMethodError("methods_by_asset must be a non-empty mapping")
    result: dict[str, AssetIndicatorMethods] = {}
    for asset_id in sorted(values):
        value = values[asset_id]
        if isinstance(value, AssetIndicatorMethods):
            if value.asset_id != asset_id:
                raise IndicatorMethodError(
                    f"methods for {asset_id} are labelled {value.asset_id}"
                )
            result[asset_id] = value
        else:
            result[asset_id] = compute_asset_methods(
                asset_id,
                value,
                sma_days=sma_days,
                reversal_lines=reversal_lines,
            )
    return result


def derive_common_active_start(
    methods_by_asset: Mapping[str, Any],
    *,
    min_confirmed_blocks: int = MIN_CONFIRMED_BLOCKS,
    expected_asset_count: int | None = None,
    sma_days: int = SMA_DAYS,
    reversal_lines: int = DEFAULT_REVERSAL_LINES,
) -> CommonActiveStart:
    """Latest per-asset eligibility after warm-up; fail closed if incomplete."""

    methods = _coerce_methods(
        methods_by_asset, sma_days=sma_days, reversal_lines=reversal_lines
    )
    if expected_asset_count is not None and len(methods) != expected_asset_count:
        raise IndicatorEligibilityError(
            f"expected {expected_asset_count} assets, got {len(methods)}"
        )
    if isinstance(min_confirmed_blocks, bool) or not isinstance(
        min_confirmed_blocks, int
    ):
        raise IndicatorMethodError("min_confirmed_blocks must be an integer")
    if min_confirmed_blocks < 1:
        raise IndicatorMethodError("min_confirmed_blocks must be >= 1")

    for asset_id, item in methods.items():
        if int(item.sma_parameters.get("days", -1)) != sma_days:
            raise IndicatorParameterError(
                f"{asset_id}: SMA parameters differ from sma_days={sma_days}"
            )
        if int(item.line_break_parameters.get("reversal_lines", -1)) != reversal_lines:
            raise IndicatorParameterError(
                f"{asset_id}: 3LB parameters differ from reversal_lines={reversal_lines}"
            )
        if (
            int(item.line_break_parameters.get("min_confirmed_blocks", -1))
            != min_confirmed_blocks
        ):
            raise IndicatorParameterError(
                f"{asset_id}: 3LB min_confirmed_blocks differs from the request"
            )

    calendars = {asset_id: item.calendar for asset_id, item in methods.items()}
    first_id = sorted(calendars)[0]
    reference = calendars[first_id]
    for asset_id in sorted(calendars):
        if not calendars[asset_id].equals(reference):
            mismatch = calendars[asset_id].difference(reference)
            samples = [stamp.date().isoformat() for stamp in list(mismatch)[:MAX_MISMATCH_SAMPLES]]
            raise IndicatorCalendarError(
                f"{asset_id}: calendar differs from {first_id}; sample={samples}"
            )

    readiness: list[AssetReadiness] = []
    for asset_id in sorted(methods):
        item = methods[asset_id]
        sma = item.sma105
        valid_sma = sma.index[sma["sma105"].notna()]
        if len(valid_sma) == 0:
            raise IndicatorEligibilityError(
                f"{asset_id}: SMA has no completed prior signal in the window"
            )
        sma_signal = pd.Timestamp(valid_sma[0])
        sma_execution = _next_session(item.calendar, sma_signal, asset_id)

        line = item.line_break_3
        eligible_lines = line.index[
            (line["confirmed_lines"] >= min_confirmed_blocks)
            & (line["direction"] != 0)
        ]
        if len(eligible_lines) == 0:
            raise IndicatorEligibilityError(
                f"{asset_id}: 3LB has fewer than {min_confirmed_blocks} confirmed "
                "blocks with a non-zero prior signal"
            )
        line_signal = pd.Timestamp(eligible_lines[0])
        line_execution = _next_session(item.calendar, line_signal, asset_id)
        confirmed = int(line.loc[line_signal, "confirmed_lines"])
        readiness.append(
            AssetReadiness(
                asset_id=asset_id,
                sma_signal_date=sma_signal,
                sma_execution_date=sma_execution,
                line_break_signal_date=line_signal,
                line_break_execution_date=line_execution,
                confirmed_lines=confirmed,
                eligibility_date=max(sma_execution, line_execution),
            )
        )

    active_start = max(item.eligibility_date for item in readiness)
    position = int(reference.get_indexer([active_start])[0])
    if position < 0:
        raise IndicatorCalendarError("common active start is not in the calendar")
    for item in readiness:
        if active_start <= item.sma_signal_date or active_start <= item.line_break_signal_date:
            raise IndicatorEligibilityError(
                f"{item.asset_id}: common start is not strictly after completed signals"
            )
    return CommonActiveStart(
        active_start=pd.Timestamp(active_start),
        warmup_start=pd.Timestamp(reference[0]),
        calculation_end=pd.Timestamp(reference[-1]),
        warmup_sessions=position,
        sma_first_signal=max(item.sma_signal_date for item in readiness),
        line_break_first_signal=max(
            item.line_break_signal_date for item in readiness
        ),
        per_asset=tuple(readiness),
    )
