"""Shared validation for canonical FULL Run databases (FW-04).

The validator is read-only.  It opens schema-version-3 Run SQLite databases
through a ``mode=ro`` URI and returns one bounded check per validation rule.
Raw rows are never returned: mismatch evidence is limited to a handful of
clipped scalar samples.

Mandatory checks (always executed, even when a caller omits them from
``require``):

* ``db:integrity`` -- ``PRAGMA integrity_check``
* ``db:foreign_keys`` -- ``PRAGMA foreign_key_check``
* ``db:schema`` -- canonical tables/columns, zero views, ``user_version``,
  INTEGER primary keys and declared foreign keys
* ``accounting:*`` -- prestart state, ``nav = cash + holdings``,
  ``actual_exposure = holdings/nav``, sparse holding weights and the
  flow-adjusted ``performance_index`` recurrence

Optional reusable checks, enabled by name through ``require``/``optional``:
``cost``, ``fill_timing``, ``integer_shares`` and ``indicator_replay``.  Each
research may add its own checks without changing this module.  An extra check
is a callable invoked with the keyword arguments ``db_path``, ``connection``,
``cases``, ``expected_cases``, ``max_samples`` and ``check``; only parameters
the callable declares are passed (or all when it accepts ``**kwargs``).  It
returns either one check mapping or a sequence of check mappings.
"""

from __future__ import annotations

import inspect
import json
import math
import os
import sqlite3
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from backtest_lab.strategies.gold_trend_research.indicator_methods import (
    IndicatorMethodError,
    series_fingerprint,
)


__all__ = [
    "SCHEMA_VERSION",
    "MANDATORY_CHECKS",
    "OPTIONAL_CHECKS",
    "ValidationError",
    "ValidationContext",
    "validate_run_database",
]

SCHEMA_VERSION = 3
MANDATORY_CHECKS = ("integrity", "foreign_keys", "schema", "accounting")
OPTIONAL_CHECKS = ("cost", "fill_timing", "integer_shares", "indicator_replay")

ABS_TOL = 1e-6
REL_TOL = 1e-9
INTEGER_TOL = 1e-9

_CANONICAL_SCHEMA: dict[str, tuple[str, ...]] = {
    "run_metadata": ("key", "value_json"),
    "cases": (
        "case_pk",
        "case_id",
        "label",
        "kind",
        "strategy_id",
        "revision",
        "parameters_json",
        "start_date",
        "end_date",
        "currency",
        "initial_cash",
        "initial_performance",
        "metric_basis",
        "total_return",
        "cagr",
        "max_drawdown",
        "sharpe",
        "volatility",
        "calmar",
        "avg_exposure",
        "turnover",
        "cost_total",
        "metrics_json",
    ),
    "assets": (
        "asset_pk",
        "asset_id",
        "asset_key",
        "symbol",
        "market",
        "currency",
        "source",
        "source_symbol",
        "price_basis",
        "calendar",
    ),
    "case_assets": ("case_pk", "asset_pk", "role"),
    "input_prices": ("asset_pk", "timestamp", "close"),
    "case_state": (
        "case_pk",
        "timestamp",
        "is_prestart",
        "nav",
        "cash",
        "performance_index",
        "external_flow",
        "actual_exposure",
        "target_exposure",
    ),
    "asset_holdings": (
        "case_pk",
        "timestamp",
        "asset_pk",
        "quantity",
        "market_value",
        "actual_weight",
        "valuation_price_override",
    ),
    "decisions": (
        "case_pk",
        "decision_id",
        "timestamp",
        "decision_type",
        "reason",
        "target_exposure",
        "details_json",
    ),
    "decision_targets": ("case_pk", "decision_id", "asset_pk", "target_weight"),
    "fills": (
        "case_pk",
        "fill_id",
        "decision_id",
        "timestamp",
        "asset_pk",
        "side",
        "quantity",
        "reference_price",
        "fill_price",
        "notional",
        "fee",
        "slippage",
        "cost",
    ),
    "case_benchmarks": (
        "case_pk",
        "benchmark_case_pk",
        "benchmark_type",
        "is_ex_post",
    ),
    "source_files": (
        "source_id",
        "locator",
        "role",
        "sha256",
        "bytes",
        "rows",
        "details_json",
    ),
    "verification": ("check_id", "status", "expected_json", "actual_json", "evidence"),
}

_INTEGER_KEY_COLUMNS: dict[str, tuple[str, ...]] = {
    "cases": ("case_pk",),
    "assets": ("asset_pk",),
    "case_assets": ("case_pk", "asset_pk"),
    "input_prices": ("asset_pk",),
    "case_state": ("case_pk",),
    "asset_holdings": ("case_pk", "asset_pk"),
    "decisions": ("case_pk", "decision_id"),
    "decision_targets": ("case_pk", "decision_id", "asset_pk"),
    "fills": ("case_pk", "fill_id"),
    "case_benchmarks": ("case_pk", "benchmark_case_pk"),
}

_FOREIGN_KEY_TABLES = (
    "case_assets",
    "input_prices",
    "case_state",
    "asset_holdings",
    "decisions",
    "decision_targets",
    "fills",
    "case_benchmarks",
)

_INDICATOR_TABLES = ("indicator_series", "case_indicator_series")


class ValidationError(RuntimeError):
    """Raised for invalid validation requests or unreadable databases."""


def _clip(value: Any, limit: int = 400) -> str:
    text = value if isinstance(value, str) else repr(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _json_safe(value: Any, *, depth: int = 0) -> Any:
    if depth > 4:
        return _clip(value)
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else _clip(value)
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item, depth=depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item, depth=depth + 1) for item in value]
    return _clip(value)


def _close(actual: Any, expected: Any, abs_tol: float = ABS_TOL, rel_tol: float = REL_TOL) -> bool:
    left = _number(actual)
    right = _number(expected)
    if left is None or right is None:
        return False
    return math.isclose(left, right, abs_tol=abs_tol, rel_tol=rel_tol)


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


class _Samples:
    def __init__(self, max_samples: int) -> None:
        self.max_samples = max(1, int(max_samples))
        self.count = 0
        self.items: list[dict[str, Any]] = []

    def add(self, scope: Any, expected: Any, actual: Any, detail: str | None = None) -> None:
        self.count += 1
        if len(self.items) >= self.max_samples:
            return
        entry = {
            "scope": _json_safe(scope),
            "expected": _json_safe(expected),
            "actual": _json_safe(actual),
        }
        if detail:
            entry["detail"] = detail
        self.items.append(entry)

    def payload(self) -> dict[str, Any]:
        return {"mismatches": self.count, "samples": self.items}

    @property
    def ok(self) -> bool:
        return self.count == 0


def _check(
    check_id: str,
    passed: bool,
    expected: Any,
    actual: Any,
    evidence: str,
) -> dict[str, Any]:
    return {
        "check_id": check_id,
        "status": "pass" if passed else "fail",
        "expected": _json_safe(expected),
        "actual": _json_safe(actual),
        "evidence": _clip(evidence),
    }


def _not_applicable(
    check_id: str,
    expected: Any,
    actual: Any,
    evidence: str,
) -> dict[str, Any]:
    return {
        "check_id": check_id,
        "status": "not_applicable",
        "expected": _json_safe(expected),
        "actual": _json_safe(actual),
        "evidence": _clip(evidence),
    }


def _connect_readonly(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise ValidationError(f"Run database not found: {path}")
    uri = path.resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=30)
    connection.row_factory = sqlite3.Row
    return connection


class ValidationContext:
    """Keyword context handed to research-specific extra checks."""

    def __init__(
        self,
        db_path: Path,
        connection: sqlite3.Connection,
        cases: Mapping[str, Mapping[str, Any]],
        *,
        expected_cases: int | None,
        max_samples: int,
    ) -> None:
        self.db_path = db_path
        self.connection = connection
        self.cases = cases
        self.expected_cases = expected_cases
        self.max_samples = max_samples

    def check(
        self,
        check_id: str,
        passed: bool,
        expected: Any = None,
        actual: Any = None,
        evidence: str = "",
    ) -> dict[str, Any]:
        return _check(check_id, passed, expected, actual, evidence)

    def as_kwargs(self) -> dict[str, Any]:
        return {
            "db_path": self.db_path,
            "connection": self.connection,
            "cases": self.cases,
            "expected_cases": self.expected_cases,
            "max_samples": self.max_samples,
            "check": self.check,
        }


def _case_records(connection: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    rows = connection.execute(
        "SELECT case_pk, case_id, initial_cash, initial_performance, "
        "start_date, end_date, kind FROM cases ORDER BY case_id"
    ).fetchall()
    return {
        str(row[1]): {
            "case_pk": int(row[0]),
            "case_id": str(row[1]),
            "initial_cash": row[2],
            "initial_performance": row[3],
            "start_date": str(row[4]),
            "end_date": str(row[5]),
            "kind": str(row[6]),
        }
        for row in rows
    }


def _table_names(connection: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%'"
        )
    }


def _schema_check(
    connection: sqlite3.Connection,
    expected_version: int,
) -> dict[str, Any]:
    tables = _table_names(connection)
    missing_tables = sorted(set(_CANONICAL_SCHEMA) - tables)
    missing_columns: dict[str, list[str]] = {}
    integer_key_errors: list[str] = []
    foreign_key_errors: list[str] = []
    for table, columns in _CANONICAL_SCHEMA.items():
        if table not in tables:
            continue
        info = {
            str(row[1]): str(row[2] or "")
            for row in connection.execute(f'PRAGMA table_info("{table}")')
        }
        absent = [name for name in columns if name not in info]
        if absent:
            missing_columns[table] = absent
        for name in _INTEGER_KEY_COLUMNS.get(table, ()):
            declared = info.get(name)
            if declared is None or "INT" not in declared.upper():
                integer_key_errors.append(f"{table}.{name}={declared!r}")
        if table in _FOREIGN_KEY_TABLES:
            if not connection.execute(f'PRAGMA foreign_key_list("{table}")').fetchall():
                foreign_key_errors.append(f"{table} declares no foreign key")
    version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    views = int(
        connection.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='view'"
        ).fetchone()[0]
    )
    indicator_present = [name for name in _INDICATOR_TABLES if name in tables]
    indicator_error: str | None = None
    if indicator_present and len(indicator_present) != len(_INDICATOR_TABLES):
        indicator_error = (
            "indicator extension tables must be created together; present="
            + ",".join(sorted(indicator_present))
        )
    passed = (
        not missing_tables
        and not missing_columns
        and not integer_key_errors
        and not foreign_key_errors
        and version == expected_version
        and views == 0
        and indicator_error is None
    )
    actual = {
        "user_version": version,
        "views": views,
        "missing_tables": missing_tables,
        "missing_columns": missing_columns,
        "non_integer_keys": integer_key_errors,
        "missing_foreign_keys": foreign_key_errors,
        "indicator_tables": sorted(indicator_present),
    }
    if indicator_error:
        actual["indicator_error"] = indicator_error
    return _check(
        "db:schema",
        passed,
        {
            "user_version": expected_version,
            "views": 0,
            "tables": len(_CANONICAL_SCHEMA),
            "integer_keys": True,
        },
        actual,
        "Canonical schema-v3 tables/columns, zero views, INTEGER Run keys and declared foreign keys.",
    )


def _integrity_check(connection: sqlite3.Connection) -> dict[str, Any]:
    rows = connection.execute("PRAGMA integrity_check").fetchall()
    values = [str(row[0]) for row in rows]
    return _check(
        "db:integrity",
        values == ["ok"],
        "ok",
        values[:5],
        "PRAGMA integrity_check on the read-only Run database.",
    )


def _foreign_key_check(connection: sqlite3.Connection) -> dict[str, Any]:
    rows = connection.execute("PRAGMA foreign_key_check").fetchall()
    samples = [
        {
            "table": str(row[0]),
            "rowid": row[1],
            "parent": str(row[2]),
            "fkid": row[3],
        }
        for row in rows[:5]
    ]
    return _check(
        "db:foreign_keys",
        not rows,
        0,
        {"violations": len(rows), "samples": samples},
        "PRAGMA foreign_key_check on the read-only Run database.",
    )


def _accounting_checks(
    connection: sqlite3.Connection,
    cases: Mapping[str, Mapping[str, Any]],
    max_samples: int,
) -> list[dict[str, Any]]:
    prestart = _Samples(max_samples)
    nav_identity = _Samples(max_samples)
    exposure_identity = _Samples(max_samples)
    performance = _Samples(max_samples)
    holding_weights = _Samples(max_samples)
    for case_id, record in cases.items():
        case_pk = int(record["case_pk"])
        states = connection.execute(
            "SELECT s.timestamp, s.nav, s.cash, s.performance_index, s.external_flow, "
            "s.actual_exposure, s.target_exposure, s.is_prestart, "
            "COALESCE(SUM(h.market_value), 0.0) AS holdings_value "
            "FROM case_state s LEFT JOIN asset_holdings h "
            "ON h.case_pk=s.case_pk AND h.timestamp=s.timestamp "
            "WHERE s.case_pk=? GROUP BY s.case_pk, s.timestamp "
            "ORDER BY s.timestamp",
            (case_pk,),
        ).fetchall()
        prestart_rows = [row for row in states if int(row[7]) == 1]
        if prestart_rows and states[0] is not prestart_rows[0]:
            prestart.add(case_id, "prestart is first state", str(prestart_rows[0][0]))
        if len(prestart_rows) != 1:
            prestart.add(
                case_id,
                "exactly one prestart row",
                len(prestart_rows),
            )
        previous_nav: float | None = None
        previous_performance: float | None = None
        for row in states:
            timestamp = str(row[0])
            scope = {"case_id": case_id, "timestamp": timestamp}
            nav = _number(row[1])
            cash = _number(row[2])
            index_value = _number(row[3])
            flow = _number(row[4])
            exposure = _number(row[5])
            holdings = _number(row[8])
            if nav is None or cash is None or holdings is None:
                nav_identity.add(scope, "finite values", [row[1], row[2], row[8]])
            elif not _close(nav, cash + holdings):
                nav_identity.add(scope, cash + holdings, nav, "nav = cash + sum(market_value)")
            if exposure is None:
                exposure_identity.add(scope, "finite actual_exposure", row[5])
            elif nav in (None, 0.0) or holdings is None:
                exposure_identity.add(scope, "non-zero finite nav and finite holdings", [row[1], row[8]])
            else:
                expected_exposure = holdings / nav
                if not _close(exposure, expected_exposure):
                    exposure_identity.add(scope, expected_exposure, exposure)
            if int(row[7]) == 1:
                initial_cash = _number(record["initial_cash"])
                initial_performance = _number(record["initial_performance"])
                if nav is None or initial_cash is None or not _close(
                    nav, initial_cash
                ):
                    prestart.add(scope, initial_cash, nav, "prestart nav = initial_cash")
                if cash is None or initial_cash is None or not _close(cash, initial_cash):
                    prestart.add(scope, initial_cash, cash, "prestart cash = initial_cash")
                if index_value is None or initial_performance is None or not _close(
                    index_value, initial_performance
                ):
                    prestart.add(
                        scope,
                        initial_performance,
                        row[3],
                        "prestart performance_index = initial_performance",
                    )
                if flow != 0.0:
                    prestart.add(scope, 0.0, row[4], "prestart external_flow")
                if exposure is None or not _close(exposure, 0.0, 0.0, REL_TOL):
                    prestart.add(scope, 0.0, row[5], "prestart actual_exposure")
                if row[6] is not None:
                    prestart.add(scope, None, row[6], "prestart target_exposure")
                if holdings is None or not _close(holdings, 0.0):
                    prestart.add(scope, 0.0, holdings, "prestart holdings")
                previous_nav = nav
                previous_performance = index_value
                continue
            if index_value is None or flow is None:
                performance.add(scope, "finite performance and external flow", [row[3], row[4]])
            if previous_nav is None or previous_performance is None or flow is None:
                previous_nav = nav
                previous_performance = index_value
                continue
            if nav is None or previous_nav + flow == 0:
                performance.add(scope, "finite NAV and non-zero return denominator",
                                [row[1], previous_nav + flow])
            else:
                period_return = nav / (previous_nav + flow) - 1.0
                expected_index = previous_performance * (1.0 + period_return)
                if index_value is None or not _close(index_value, expected_index):
                    performance.add(
                        scope,
                        expected_index,
                        row[3],
                        "performance_index recurrence with previous NAV plus external flow",
                    )
            previous_nav = nav
            previous_performance = index_value

        holdings_rows = connection.execute(
            "SELECT h.timestamp, h.quantity, h.market_value, h.actual_weight, s.nav "
            "FROM asset_holdings h JOIN case_state s "
            "ON s.case_pk=h.case_pk AND s.timestamp=h.timestamp "
            "WHERE h.case_pk=? ORDER BY h.timestamp, h.asset_pk",
            (case_pk,),
        ).fetchall()
        for row in holdings_rows:
            scope = {"case_id": case_id, "timestamp": str(row[0])}
            quantity = _number(row[1])
            market_value = _number(row[2])
            weight = _number(row[3])
            nav = _number(row[4])
            if quantity is None or quantity == 0.0:
                holding_weights.add(scope, "quantity != 0", row[1], "sparse holdings")
            if nav in (None, 0.0) or weight is None or market_value is None:
                holding_weights.add(scope, "finite weight, market value and non-zero nav", [row[3], row[2], row[4]])
            else:
                expected_weight = market_value / nav
                if not _close(weight, expected_weight):
                    holding_weights.add(scope, expected_weight, weight)

    return [
        _check(
            "accounting:prestart",
            prestart.ok,
            {"prestart_rows": 1, "flow": 0.0, "exposure": 0.0},
            prestart.payload(),
            "Exactly one prestart state per Case anchored at initial cash/performance.",
        ),
        _check(
            "accounting:nav",
            nav_identity.ok,
            {"identity": "nav = cash + sum(market_value)"},
            nav_identity.payload(),
            "Post-trade/post-flow state NAV reconciles against cash plus sparse holdings.",
        ),
        _check(
            "accounting:exposure",
            exposure_identity.ok,
            {"identity": "actual_exposure = sum(market_value)/nav"},
            exposure_identity.payload(),
            "Actual ETF market-value exposure is distinct from target exposure.",
        ),
        _check(
            "accounting:performance_index",
            performance.ok,
            {"basis": "flow-adjusted post-flow authoritative performance"},
            performance.payload(),
            "Stored performance_index satisfies the Runtime recurrence using previous NAV plus external flow.",
        ),
        _check(
            "accounting:holdings",
            holding_weights.ok,
            {"quantity": "non-zero", "actual_weight": "market_value/nav"},
            holding_weights.payload(),
            "Sparse holdings contain only non-zero quantities with reconciled weights.",
        ),
    ]


def _cost_check(connection: sqlite3.Connection, max_samples: int) -> dict[str, Any]:
    samples = _Samples(max_samples)
    rows = connection.execute(
        "SELECT case_pk, fill_id, timestamp, quantity, reference_price, fill_price, "
        "notional, fee, slippage, cost FROM fills ORDER BY case_pk, fill_id"
    ).fetchall()
    for row in rows:
        scope = {"case_pk": row[0], "fill_id": row[1], "timestamp": row[2]}
        quantity = _number(row[3])
        reference = _number(row[4])
        fill_price = _number(row[5])
        notional = _number(row[6])
        fee = _number(row[7])
        slippage = _number(row[8])
        cost = _number(row[9])
        if quantity is None or quantity <= 0:
            samples.add(scope, "quantity > 0", row[3])
        if reference is None or reference <= 0:
            samples.add(scope, "reference_price > 0", row[4])
        if fill_price is None or fill_price <= 0:
            samples.add(scope, "fill_price > 0", row[5])
        if fee is None or fee < 0:
            samples.add(scope, "fee >= 0", row[7])
        if slippage is None or slippage < 0:
            samples.add(scope, "slippage >= 0", row[8])
        if cost is None or fee is None or slippage is None or not _close(cost, fee + slippage):
            samples.add(scope, "cost = fee + slippage", row[9])
        if (
            notional is None
            or quantity is None
            or fill_price is None
            or not _close(notional, quantity * fill_price)
        ):
            samples.add(scope, "notional = quantity * fill_price", row[6])
    return _check(
        "optional:cost",
        samples.ok,
        {"cost": "fee+slippage", "notional": "quantity*fill_price", "signs": "non-negative"},
        samples.payload(),
        "Optional trade-cost contract used when the research requires cost verification.",
    )


def _fill_timing_check(
    connection: sqlite3.Connection,
    cases: Mapping[str, Mapping[str, Any]],
    max_samples: int,
) -> dict[str, Any]:
    samples = _Samples(max_samples)
    rows = connection.execute(
        "SELECT f.case_pk, f.fill_id, f.timestamp, f.decision_id, "
        "d.timestamp AS decision_timestamp, c.start_date, c.end_date, "
        "(SELECT COUNT(*) FROM case_state s "
        " WHERE s.case_pk=f.case_pk AND s.timestamp=f.timestamp) AS state_rows "
        "FROM fills f JOIN cases c ON c.case_pk=f.case_pk "
        "LEFT JOIN decisions d ON d.case_pk=f.case_pk AND d.decision_id=f.decision_id "
        "ORDER BY f.case_pk, f.fill_id"
    ).fetchall()
    for row in rows:
        scope = {"case_pk": row[0], "fill_id": row[1], "timestamp": row[2]}
        timestamp = str(row[2])
        start = str(row[5])
        end = str(row[6])
        if int(row[7]) == 0:
            samples.add(scope, "fill timestamp has a post-trade state", row[7])
        if timestamp < start or timestamp > end:
            samples.add(scope, f"within {start}..{end}", timestamp)
        decision_id = row[3]
        if decision_id is not None:
            decision_timestamp = row[4]
            if decision_timestamp is None:
                samples.add(scope, "decision exists", decision_id)
            elif str(decision_timestamp) > timestamp:
                samples.add(scope, f"decision timestamp <= {timestamp}", decision_timestamp)
    return _check(
        "optional:fill_timing",
        samples.ok,
        {"fill_timestamp": "post-trade state within case window", "decision": "at or before fill"},
        samples.payload(),
        "Optional fill/decision timing contract used when the research executes on observed decisions.",
    )


def _integer_shares_check(connection: sqlite3.Connection, max_samples: int) -> dict[str, Any]:
    samples = _Samples(max_samples)
    rows = connection.execute(
        "SELECT case_pk, fill_id, timestamp, quantity FROM fills ORDER BY case_pk, fill_id"
    ).fetchall()
    for row in rows:
        quantity = _number(row[3])
        scope = {"case_pk": row[0], "fill_id": row[1], "timestamp": row[2]}
        if quantity is None or not math.isclose(
            quantity, round(quantity), abs_tol=INTEGER_TOL
        ):
            samples.add(scope, "integer quantity", row[3])
    return _check(
        "optional:integer_shares",
        samples.ok,
        {"quantity": "integer shares"},
        samples.payload(),
        "Optional integer-share execution contract used when the research trades whole shares.",
    )


def _indicator_check(connection: sqlite3.Connection, max_samples: int) -> dict[str, Any]:
    tables = _table_names(connection)
    present = [name for name in _INDICATOR_TABLES if name in tables]
    if not present:
        return _not_applicable(
            "indicator:identity",
            {"indicator_tables": "created only when methods are registered"},
            {"present": []},
            "Run does not use the optional indicator-method extension.",
        )
    if len(present) != len(_INDICATOR_TABLES):
        return _check(
            "indicator:identity",
            False,
            {"indicator_tables": list(_INDICATOR_TABLES)},
            {"present": sorted(present)},
            "Indicator extension tables must be created together.",
        )
    samples = _Samples(max_samples)
    rows = connection.execute(
        "SELECT s.series_pk, s.fingerprint, a.price_basis, s.parameters_json, "
        "s.input_hash, s.warmup_start, s.calculation_start, s.calculation_end, "
        "s.algorithm_version, s.indicator_name, a.asset_id FROM indicator_series s "
        "JOIN assets a ON a.asset_pk=s.asset_pk ORDER BY s.series_pk"
    ).fetchall()
    for row in rows:
        scope = {"series_pk": row[0], "fingerprint": row[1]}
        try:
            parameters = json.loads(str(row[3]))
        except json.JSONDecodeError:
            samples.add(scope, "valid parameters JSON", row[3])
            continue
        try:
            expected = series_fingerprint(
                input_hash=str(row[4]),
                price_basis=str(row[2]),
                parameters=parameters,
                algorithm_version=str(row[8]),
                warmup_start=str(row[5]),
                calculation_start=str(row[6]),
                calculation_end=str(row[7]),
                indicator_name=str(row[9]),
                asset_id=str(row[10]),
            )
        except (IndicatorMethodError, TypeError, ValueError) as exc:
            samples.add(scope, "valid indicator identity", str(exc))
            continue
        if str(row[1]) != expected:
            samples.add(scope, expected, row[1], "indicator fingerprint")
    missing_links = connection.execute(
        "SELECT COUNT(*) FROM case_indicator_series c LEFT JOIN indicator_series s "
        "ON s.series_pk=c.series_pk LEFT JOIN cases ca ON ca.case_pk=c.case_pk "
        "WHERE s.series_pk IS NULL OR ca.case_pk IS NULL"
    ).fetchone()[0]
    if int(missing_links):
        samples.add({"case_indicator_series": "orphans"}, 0, int(missing_links))
    return _check(
        "indicator:identity",
        samples.ok,
        {"fingerprint": "canonical OPT07 identity", "links": "valid"},
        samples.payload(),
        "Indicator-series identity and link check; values are not recomputed.",
    )


def _invoke_extra_check(callback: Callable[..., Any], context: ValidationContext) -> Any:
    available = context.as_kwargs()
    try:
        signature = inspect.signature(callback)
    except (TypeError, ValueError):
        return callback(**available)
    positional: list[Any] = []
    keywords: dict[str, Any] = {}
    accepts_kwargs = False
    for name, parameter in signature.parameters.items():
        if parameter.kind is inspect.Parameter.VAR_KEYWORD:
            accepts_kwargs = True
            continue
        if name not in available:
            continue
        if parameter.kind is inspect.Parameter.POSITIONAL_ONLY:
            positional.append(available[name])
        elif parameter.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            keywords[name] = available[name]
    if accepts_kwargs:
        keywords.update(available)
    return callback(*positional, **keywords)


def _normalize_check(entry: Any, fallback_id: str) -> dict[str, Any] | None:
    if not isinstance(entry, Mapping):
        return None
    check_id = entry.get("check_id") or entry.get("id") or fallback_id
    status = entry.get("status")
    if status not in {"pass", "fail", "not_applicable"}:
        passed = entry.get("passed")
        if isinstance(passed, bool):
            status = "pass" if passed else "fail"
        else:
            status = "fail"
    expected = entry.get("expected", entry.get("expected_json"))
    actual = entry.get("actual", entry.get("actual_json"))
    evidence = entry.get("evidence", entry.get("message", entry.get("reason", "")))
    return {
        "check_id": str(check_id),
        "status": str(status),
        "expected": _json_safe(expected),
        "actual": _json_safe(actual),
        "evidence": _clip(evidence),
    }


def _extra_check_entries(
    callbacks: Sequence[Callable[..., Any]],
    context: ValidationContext,
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for index, callback in enumerate(callbacks):
        label = getattr(callback, "__name__", f"extra_{index + 1}")
        try:
            result = _invoke_extra_check(callback, context)
        except Exception as exc:
            entries.append(
                _check(
                    f"strategy:{label}",
                    False,
                    "extra check completes",
                    f"{type(exc).__name__}: {_clip(exc)}",
                    "Research-specific validation check raised an error.",
                )
            )
            continue
        raw_entries = result if isinstance(result, (list, tuple)) else [result]
        for item_index, item in enumerate(raw_entries):
            normalized = _normalize_check(
                item, f"strategy:{label}:{item_index + 1}"
            )
            if normalized is None:
                entries.append(
                    _check(
                        f"strategy:{label}:{item_index + 1}",
                        False,
                        "check mapping",
                        _clip(item),
                        "Research-specific validation check returned no check mapping.",
                    )
                )
            else:
                entries.append(normalized)
    return entries


def _unique_checks(checks: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: dict[str, int] = {}
    result: list[dict[str, Any]] = []
    for entry in checks:
        check_id = str(entry["check_id"])
        seen[check_id] = seen.get(check_id, 0) + 1
        if seen[check_id] > 1:
            check_id = f"{check_id}#{seen[check_id]}"
            entry = {**entry, "check_id": check_id}
        result.append(entry)
    return result


def _summary(checks: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    statuses = [str(check.get("status")) for check in checks]
    return {
        "checks": len(checks),
        "pass": statuses.count("pass"),
        "fail": statuses.count("fail"),
        "not_applicable": statuses.count("not_applicable"),
    }


def validate_run_database(
    db_path: str | os.PathLike[str],
    *,
    require: Sequence[str] = MANDATORY_CHECKS,
    optional: Sequence[str] = (),
    extra_checks: Sequence[Callable[..., Any]] = (),
    indicator_replay: Callable[..., Any] | None = None,
    expected_cases: int | None = None,
    max_samples: int = 5,
) -> dict[str, Any]:
    """Validate a schema-v3 Run database and return a verification payload.

    The four mandatory checks in :data:`MANDATORY_CHECKS` always run; passing
    ``require`` selects known optional names from :data:`OPTIONAL_CHECKS` and
    can never suppress a mandatory check.  ``extra_checks`` receive the
    :class:`ValidationContext` keyword arguments described in the module
    docstring and may return one check mapping or a sequence of them.  The
    caller owns persistence (``verification.json``); the result can be passed
    directly to :func:`manifest.build_verification`.
    """

    database = Path(db_path)
    requested = [str(name) for name in require]
    selected = [str(name) for name in optional]
    unknown = sorted(
        {
            name
            for name in (*requested, *selected)
            if name not in MANDATORY_CHECKS and name not in OPTIONAL_CHECKS
        }
    )
    if unknown:
        raise ValidationError("unknown validation checks: " + ", ".join(unknown))
    optional_names: list[str] = []
    for name in (*requested, *selected):
        if name in OPTIONAL_CHECKS and name not in optional_names:
            optional_names.append(name)
    if indicator_replay is not None and "indicator_replay" not in optional_names:
        optional_names.append("indicator_replay")

    limitations = [
        "Validation is read-only and inspects the closed Run database; it does not rerun the strategy.",
        "Numeric identities use abs 1e-6 and relative 1e-9 reconciliation tolerances.",
        "Sparse holdings mean an absent asset row has quantity zero, not missing evidence.",
        "Indicator identity and links are checked when indicator tables exist; replay requires an explicit callback.",
    ]
    if not database.is_file():
        return {
            "db_path": str(database),
            "status": "fail",
            "checks": [
                _check(
                    "db:present",
                    False,
                    "existing SQLite Run database",
                    "missing",
                    f"Run database not found: {_clip(database)}",
                )
            ],
            "counts": _summary([]),
            "limitations": limitations,
        }

    try:
        connection = _connect_readonly(database)
    except (sqlite3.Error, ValidationError) as exc:
        return {
            "db_path": str(database),
            "status": "fail",
            "checks": [
                _check(
                    "db:open",
                    False,
                    "read-only SQLite connection",
                    "error",
                    f"{type(exc).__name__}: {_clip(exc)}",
                )
            ],
            "counts": _summary([]),
            "limitations": limitations,
        }

    checks: list[dict[str, Any]] = []
    try:
        checks.extend(
            (
                _integrity_check(connection),
                _foreign_key_check(connection),
                _schema_check(connection, SCHEMA_VERSION),
            )
        )
        try:
            cases = _case_records(connection)
        except sqlite3.Error as exc:
            checks.append(
                _check(
                    "db:cases",
                    False,
                    "readable cases dimension",
                    "error",
                    f"{type(exc).__name__}: {_clip(exc)}",
                )
            )
            cases = {}
        context = ValidationContext(
            database,
            connection,
            cases,
            expected_cases=expected_cases,
            max_samples=max_samples,
        )
        if expected_cases is not None and cases:
            checks.append(
                _check(
                    "run:case_count",
                    len(cases) == int(expected_cases),
                    int(expected_cases),
                    len(cases),
                    "Run case count matches the research plan.",
                )
            )
        if cases:
            try:
                checks.extend(_accounting_checks(connection, cases, max_samples))
            except (sqlite3.Error, TypeError, ValueError) as exc:
                checks.append(
                    _check(
                        "accounting:error",
                        False,
                        "accounting checks complete",
                        f"{type(exc).__name__}: {_clip(exc)}",
                        "Accounting validation could not complete on this database.",
                    )
                )
        else:
            checks.append(
                _check(
                    "accounting:empty",
                    False,
                    "at least one Case",
                    0,
                    "A completed Run must contain at least one Case for accounting validation.",
                )
            )
        try:
            if any(name in _table_names(connection) for name in _INDICATOR_TABLES):
                checks.append(_indicator_check(connection, max_samples))
        except (sqlite3.Error, TypeError, ValueError) as exc:
            checks.append(_check("indicator:identity", False, "indicator identity check completes",
                                 f"{type(exc).__name__}: {_clip(exc)}", "Indicator validation failed."))


        for name in optional_names:
            try:
                if name == "cost":
                    checks.append(_cost_check(connection, max_samples))
                elif name == "fill_timing":
                    checks.append(_fill_timing_check(connection, cases, max_samples))
                elif name == "integer_shares":
                    checks.append(_integer_shares_check(connection, max_samples))
                elif name == "indicator_replay":
                    if indicator_replay is None:
                        checks.append(_check("validation:missing_recalculation", False,
                                             "recalculation callback", "missing",
                                             "Indicator replay requires an explicit recalculation callback."))
                    else:
                        replay_checks = _extra_check_entries((indicator_replay,), context)
                        if not replay_checks:
                            checks.append(_check("optional:indicator_replay", False,
                                                 "replay check result", "empty",
                                                 "Indicator replay returned no checks."))
                        checks.extend(replay_checks)
            except (sqlite3.Error, TypeError, ValueError) as exc:
                checks.append(
                    _check(
                        f"optional:{name}",
                        False,
                        "optional check completes",
                        f"{type(exc).__name__}: {_clip(exc)}",
                        "Optional validation check could not complete.",
                    )
                )

        if extra_checks:
            checks.extend(_extra_check_entries(extra_checks, context))
    finally:
        connection.close()

    checks = _unique_checks(checks)
    status = "fail" if any(check["status"] == "fail" for check in checks) else "pass"
    return {
        "db_path": str(database),
        "status": status,
        "checks": checks,
        "counts": _summary(checks),
        "limitations": limitations,
    }
