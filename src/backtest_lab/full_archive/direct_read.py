"""Versioned direct physical-table reader for FULL archive SQLite databases.

Analytical and reporting code reads physical tables directly; SQLite views are
never inspected or queried.  This module is the single shared implementation
of that access pattern and dispatches by physical schema version:

* v3 (approved Baseline revision 2.1, zero views, ``PRAGMA user_version=3``)
  stores one authoritative ``case_state`` row per case/timestamp with NAV,
  cash, stored performance index, external flow, aggregate actual/target
  exposure and a flagged pre-start row.  Cases and assets have INTEGER
  ``case_pk``/``asset_pk`` keys; logical ``case_id``/``asset_id`` strings stay
  in their dimension tables and are resolved once per reader.  Holdings are a
  sparse snapshot of actually held assets (``quantity <> 0``), with
  ``valuation_price_override`` only where the valuation price differs from the
  common ``input_prices.close``.  Decisions and per-decision target weights
  live in ``decisions``/``decision_targets``; holdings never carry a daily
  target weight.
* v1 optimized archives (``equity_prestart`` / ``equity_flow_index`` /
  ``holdings_single_asset`` / ``holdings_multi_asset``) are read through those
  physical tables with per-case indexed lookups.
* v1 physical archives (``equity_curves`` / ``holdings`` real tables) are
  read transparently instead.  Their case table is the legacy
  ``case_catalog``; the approved v1.3 Run (20261129-0007) remains readable
  without changing that file.

The stale text-key ``case_state`` layout (schema version 2) is rejected: its
``case_pk``/``asset_pk`` and holdings columns do not match the approved Run
schema, and silently reinterpreting it would mix two physical contracts.

For v1 no-flow cases the performance index is derived as
``anchor.performance_index * nav / anchor.nav`` in the same operand order as
the compatibility view, so row-for-row float equality holds.  v1 flow cases
expose the authoritative ``equity_flow_index`` values and the recorded
``external_flow``.  One pre-start reference and one flow-membership query are
cached per case.

Every query is parameterised and bounded by ``case_pk``/``asset_pk`` (v3) or
``case_id``/``asset_id`` (v1) plus an ordered timeline key.  Rows are returned
to programs; nothing is printed or echoed.  The caller owns the sqlite3
connection and is responsible for closing it.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, NamedTuple

__all__ = [
    "ArchiveLayout",
    "ArchiveReader",
    "ArchiveReaderError",
    "CaseStateRow",
    "DecisionRow",
    "DecisionTargetRow",
    "EquityRow",
    "FillRow",
    "HoldingRow",
    "PrestartRow",
    "PriceRow",
]

_CASE_STATE_EQUITY_SQL = (
    "SELECT timestamp, nav, performance_index, external_flow "
    "FROM case_state WHERE case_pk = ? ORDER BY timestamp"
)

_CASE_STATE_SQL = (
    "SELECT timestamp, nav, cash, performance_index, external_flow, "
    "actual_exposure, target_exposure, is_prestart "
    "FROM case_state WHERE case_pk = ? ORDER BY timestamp"
)

_CASE_STATE_FLOW_SQL = (
    "SELECT 1 FROM case_state "
    "WHERE case_pk = ? AND external_flow IS NOT NULL AND external_flow <> 0 "
    "LIMIT 1"
)

_CASE_STATE_PRESTART_SQL = (
    "SELECT timestamp, nav, performance_index, external_flow "
    "FROM case_state WHERE case_pk = ? AND is_prestart = 1"
)

_ASSET_HOLDINGS_SQL = (
    "SELECT asset_holdings.case_pk, asset_holdings.timestamp, "
    "asset_holdings.asset_pk, asset_holdings.quantity, "
    "asset_holdings.market_value, asset_holdings.actual_weight, "
    "COALESCE(asset_holdings.valuation_price_override, input_prices.close), "
    "asset_holdings.valuation_price_override "
    "FROM asset_holdings "
    "LEFT JOIN input_prices "
    "ON input_prices.asset_pk = asset_holdings.asset_pk "
    "AND input_prices.timestamp = asset_holdings.timestamp "
    "WHERE asset_holdings.case_pk = ? "
    "ORDER BY asset_holdings.timestamp, asset_holdings.asset_pk"
)

_FILL_COLUMNS = (
    "timestamp",
    "asset_id",
    "side",
    "quantity",
    "fill_price",
    "fee",
    "notional",
    "reference_price",
    "slippage",
    "cost",
)

_PRICE_COLUMNS = ("timestamp", "close")

_NOFLOW_EQUITY_SQL = (
    "SELECT timestamp, equity FROM position_weights "
    "WHERE case_id = ? ORDER BY timestamp"
)

_FLOW_EQUITY_SQL = (
    "SELECT timestamp, equity, performance_index, external_flow "
    "FROM equity_flow_index WHERE case_id = ? ORDER BY timestamp"
)

_TABLE_EQUITY_SQL = (
    "SELECT timestamp, equity, performance_index, external_flow "
    "FROM equity_curves WHERE case_id = ? ORDER BY timestamp"
)

_PRESTART_SQL = (
    "SELECT timestamp, equity, performance_index, external_flow "
    "FROM equity_prestart WHERE case_id = ?"
)

_FLOW_MEMBERSHIP_SQL = "SELECT 1 FROM equity_flow_index WHERE case_id = ? LIMIT 1"
_TABLE_FLOW_MEMBERSHIP_SQL = (
    "SELECT 1 FROM equity_curves "
    "WHERE case_id = ? AND external_flow IS NOT NULL LIMIT 1"
)

_SINGLE_ASSET_SQL = "SELECT asset_id FROM holdings_single_asset WHERE case_id = ?"

_SINGLE_HOLDINGS_SQL = (
    "SELECT p.case_id, p.timestamp, ? AS asset_id, p.quantity, "
    "p.quantity * p.price, p.actual_weight, p.price, NULL "
    "FROM position_weights AS p "
    "WHERE p.case_id = ? ORDER BY p.timestamp"
)

_MULTI_HOLDINGS_SQL = (
    "SELECT case_id, timestamp, asset_id, quantity, market_value, "
    "actual_weight, price, NULL "
    "FROM holdings_multi_asset WHERE case_id = ? "
    "ORDER BY timestamp, asset_id"
)

_TABLE_HOLDINGS_SQL = (
    "SELECT case_id, timestamp, asset_id, quantity, market_value, "
    "actual_weight, price, NULL "
    "FROM holdings WHERE case_id = ? "
    "ORDER BY timestamp, asset_id"
)


class ArchiveReaderError(RuntimeError):
    """The archive does not expose the physical tables this reader needs."""


class EquityRow(NamedTuple):
    """One canonical equity/NAV row in ascending timestamp order."""

    timestamp: str
    nav: float
    performance_index: float
    external_flow: float | None


class PrestartRow(NamedTuple):
    """The per-case pre-start valuation anchor."""

    timestamp: str
    nav: float
    performance_index: float
    external_flow: float | None


class HoldingRow(NamedTuple):
    """One canonical sparse holdings row with resolved logical IDs.

    ``market_value``/``actual_weight`` remain optional only for legacy v1
    rows that never recorded them; approved v3 rows always provide both.
    """

    case_id: str
    timestamp: str
    asset_id: str
    quantity: float | None
    market_value: float | None
    actual_weight: float | None
    valuation_price: float | None
    valuation_price_override: float | None


class FillRow(NamedTuple):
    """One canonical fill row ordered by ``timestamp, fill_id``."""

    timestamp: str
    asset_id: str
    side: str
    quantity: float
    fill_price: float
    fee: float
    notional: float
    reference_price: float | None
    slippage: float | None
    cost: float | None


class PriceRow(NamedTuple):
    """One canonical input price observation."""

    timestamp: str
    close: float


class DecisionRow(NamedTuple):
    """One strategy decision in ascending decision order."""

    timestamp: str
    decision_id: int
    decision_type: str
    reason: str | None
    target_exposure: float | None
    details_json: str


class DecisionTargetRow(NamedTuple):
    """One per-asset target recorded for a decision (0 is explicit)."""

    timestamp: str
    decision_id: int
    asset_id: str
    target_weight: float


class CaseStateRow(NamedTuple):
    """One authoritative v3 ``case_state`` row."""

    timestamp: str
    nav: float
    cash: float
    performance_index: float
    external_flow: float
    actual_exposure: float
    target_exposure: float | None
    is_prestart: bool


@dataclass(frozen=True)
class ArchiveLayout:
    """Resolved physical access strategy for one open archive connection."""

    version: int
    schema: str
    case_table: str
    integer_keys: bool
    equity_source: str
    holdings_source: str
    case_state: bool
    asset_holdings: bool
    equity_prestart: bool
    equity_flow_index: bool
    holdings_single_asset: bool
    holdings_multi_asset: bool
    equity_table: bool
    holdings_table: bool
    position_weights: bool


def _decode_json(raw: Any) -> Any:
    if raw is None or not isinstance(raw, str):
        return raw
    try:
        decoded = json.loads(raw)
    except (TypeError, ValueError):
        return raw
    # Metadata/parameters may carry method fingerprints and ids, but never a
    # stored computed SMA value.  Non-strict cleaning preserves string
    # identities while dropping numeric/null calculated aliases.
    from backtest_lab.full_archive.sanitize_sma import clean_decoded_sma

    decoded, _ = clean_decoded_sma(decoded, path="metadata_json", strict_values=False)
    return decoded


def _optional_float(value: Any) -> float | None:
    return None if value is None else float(value)


class ArchiveReader:
    """Read one FULL archive connection through its physical tables only."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        if not isinstance(conn, sqlite3.Connection):
            raise TypeError("ArchiveReader requires an open sqlite3.Connection")
        self._conn = conn
        self._prestart_cache: dict[Any, PrestartRow | None] = {}
        self._flow_cache: dict[Any, bool] = {}
        self._single_asset_cache: dict[str, str | None] = {}
        self._holding_source_cache: dict[Any, str] = {}
        self._columns_cache: dict[str, frozenset[str]] = {}
        self._case_pk_cache: dict[str, int | None] = {}
        self._asset_pk_cache: dict[str, int | None] = {}
        self._asset_id_cache: dict[int, str] | None = None
        self._layout = self._detect_layout()
        if self._layout.version == 3:
            if not self._layout.case_state:
                raise ArchiveReaderError("v3 archive has no case_state table")
            if self._layout.case_table == "none":
                raise ArchiveReaderError("v3 archive has no cases table")
            self._reject_unfinished_run()
        elif self._layout.equity_source == "none":
            raise ArchiveReaderError(
                "archive has neither v3 case_state, optimized equity tables, "
                "nor an equity_curves table"
            )
        elif (
            self._layout.equity_source == "prestart"
            and not self._layout.position_weights
        ):
            raise ArchiveReaderError(
                "optimized equity tables require the position_weights table"
            )

    def _reject_unfinished_run(self) -> None:
        """Fail closed on an active v3 database that is not a completed Run.

        Legacy schema-v1 archives keep their historical ``status`` verbatim and
        are therefore unaffected.  A missing ``execution_status`` is tolerated
        only because schema-v3 databases written before that key was required
        (and minimal test fixtures) remain explicitly readable; an explicitly
        recorded non-completed status is never a queryable Run.
        """

        if not _table_exists(self._conn, "run_metadata"):
            return
        try:
            row = self._conn.execute(
                "SELECT value_json FROM run_metadata WHERE key = 'execution_status'"
            ).fetchone()
        except sqlite3.Error as exc:
            raise ArchiveReaderError(
                f"v3 archive run status is unreadable: {exc}"
            ) from exc
        if row is None:
            return
        raw = row[0]
        try:
            status = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            status = raw
        if isinstance(status, str) and status.strip().lower() != "completed":
            raise ArchiveReaderError(
                "active v3 database is not a completed Run "
                f"(execution_status={status!r})"
            )

    # -- connection helpers -------------------------------------------------

    def _select(
        self, sql: str, params: Sequence[Any] = ()
    ) -> tuple[list[str], list[tuple[Any, ...]]]:
        cursor = self._conn.execute(sql, params)
        names = [column[0] for column in cursor.description or ()]
        rows = cursor.fetchall()
        normalised: list[tuple[Any, ...]] = []
        for row in rows:
            if isinstance(row, sqlite3.Row):
                normalised.append(tuple(row))
            elif isinstance(row, Mapping):
                normalised.append(tuple(row[name] for name in names))
            else:
                normalised.append(tuple(row))
        return names, normalised

    def _columns(self, table: str) -> frozenset[str]:
        if table not in self._columns_cache:
            _, rows = self._select(f'PRAGMA table_info("{table}")')
            self._columns_cache[table] = frozenset(str(row[1]) for row in rows)
        return self._columns_cache[table]

    def _detect_layout(self) -> ArchiveLayout:
        _, rows = self._select(
            "SELECT name, type FROM sqlite_master WHERE type IN ('table', 'view')"
        )
        kinds = {str(name): str(kind) for name, kind in rows}
        case_state = kinds.get("case_state") == "table"
        asset_holdings = kinds.get("asset_holdings") == "table"
        cases_table = kinds.get("cases") == "table"
        case_catalog = kinds.get("case_catalog") == "table"
        case_table = (
            "cases" if cases_table else "case_catalog" if case_catalog else "none"
        )
        if case_state:
            if "case_pk" not in self._columns("case_state"):
                raise ArchiveReaderError(
                    "stale text-key case_state layout detected; the approved "
                    "Run schema version 3 requires INTEGER case_pk/asset_pk keys"
                )
            return ArchiveLayout(
                version=3,
                schema="physical-v3",
                case_table=case_table,
                integer_keys=True,
                equity_source="case_state",
                holdings_source="asset_holdings" if asset_holdings else "none",
                case_state=True,
                asset_holdings=asset_holdings,
                equity_prestart=False,
                equity_flow_index=False,
                holdings_single_asset=False,
                holdings_multi_asset=False,
                equity_table=False,
                holdings_table=False,
                position_weights=False,
            )

        equity_table = kinds.get("equity_curves") == "table"
        holdings_table = kinds.get("holdings") == "table"
        equity_prestart = kinds.get("equity_prestart") == "table"
        equity_flow_index = kinds.get("equity_flow_index") == "table"
        holdings_single = kinds.get("holdings_single_asset") == "table"
        holdings_multi = kinds.get("holdings_multi_asset") == "table"

        if equity_table:
            equity_source = "table"
        elif equity_prestart:
            equity_source = "prestart"
        else:
            equity_source = "none"

        if holdings_table:
            holdings_source = "table"
        elif holdings_single or holdings_multi:
            holdings_source = "split"
        else:
            holdings_source = "none"

        optimised = equity_source == "prestart" or holdings_source == "split"
        return ArchiveLayout(
            version=1,
            schema="optimized-v1" if optimised else "physical-v1",
            case_table=case_table,
            integer_keys=False,
            equity_source=equity_source,
            holdings_source=holdings_source,
            case_state=False,
            asset_holdings=False,
            equity_prestart=equity_prestart,
            equity_flow_index=equity_flow_index,
            holdings_single_asset=holdings_single,
            holdings_multi_asset=holdings_multi,
            equity_table=equity_table,
            holdings_table=holdings_table,
            position_weights=kinds.get("position_weights") == "table",
        )

    # -- logical to physical key resolution --------------------------------

    def _case_pk(self, case_id: str) -> int | None:
        case_id = str(case_id)
        if case_id in self._case_pk_cache:
            return self._case_pk_cache[case_id]
        _, rows = self._select(
            "SELECT case_pk FROM cases WHERE case_id = ?", (case_id,)
        )
        value = None if not rows else int(rows[0][0])
        self._case_pk_cache[case_id] = value
        return value

    def _asset_pk(self, asset_id: str) -> int | None:
        asset_id = str(asset_id)
        if asset_id in self._asset_pk_cache:
            return self._asset_pk_cache[asset_id]
        _, rows = self._select(
            "SELECT asset_pk FROM assets WHERE asset_id = ?", (asset_id,)
        )
        value = None if not rows else int(rows[0][0])
        self._asset_pk_cache[asset_id] = value
        return value

    def _asset_ids(self) -> dict[int, str]:
        if self._asset_id_cache is None:
            _, rows = self._select("SELECT asset_pk, asset_id FROM assets")
            self._asset_id_cache = {
                int(row[0]): str(row[1]) for row in rows
            }
        return self._asset_id_cache

    # -- metadata / plan introspection -------------------------------------

    def layout(self) -> ArchiveLayout:
        """Return the physical access strategy resolved for this archive."""

        return self._layout

    def explain(self, sql: str, params: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
        """Return ``EXPLAIN QUERY PLAN`` rows for a statement plus parameters."""

        text = sql.strip()
        if not text.upper().startswith("EXPLAIN"):
            text = "EXPLAIN QUERY PLAN " + text
        return self._select(text, params)[1]

    def execute(
        self, sql: str, params: Sequence[Any] = ()
    ) -> list[tuple[Any, ...]]:
        """Execute one already-parameterised read statement and return rows."""

        return self._select(sql, params)[1]

    def run_metadata(self) -> dict[str, Any]:
        """Decode every ``run_metadata`` row in key order."""

        _, rows = self._select(
            "SELECT key, value_json FROM run_metadata ORDER BY key"
        )
        return {str(key): _decode_json(value) for key, value in rows}

    def metadata(self, key: str, default: Any = None) -> Any:
        """Decode one ``run_metadata`` value, or return ``default`` if absent."""

        _, rows = self._select(
            "SELECT value_json FROM run_metadata WHERE key = ?", (str(key),)
        )
        if not rows:
            return default
        return _decode_json(rows[0][0])

    def case_sql(self) -> str | None:
        """Return the physical case-table SELECT, or ``None`` if absent."""

        if self._layout.case_table == "none":
            return None
        return f"SELECT * FROM {self._layout.case_table}"

    def case(self, case_id: str) -> dict[str, Any] | None:
        """Return one raw case row as a column-keyed dict.

        v3 reads ``cases``; legacy archives read ``case_catalog``.
        """

        sql = self.case_sql()
        if sql is None:
            return None
        names, rows = self._select(sql + " WHERE case_id = ?", (str(case_id),))
        if not rows:
            return None
        return dict(zip(names, rows[0]))

    def cases(self) -> list[dict[str, Any]]:
        """Return every case row ordered by ``case_id``."""

        sql = self.case_sql()
        if sql is None:
            return []
        names, rows = self._select(sql + " ORDER BY case_id")
        return [dict(zip(names, row)) for row in rows]

    def case_parameters(self, case_id: str) -> dict[str, Any]:
        """Decode a case's ``parameters_json``; ``{}`` when absent or not an object."""

        row = self.case(case_id)
        if row is None:
            return {}
        decoded = _decode_json(row.get("parameters_json"))
        return decoded if isinstance(decoded, dict) else {}

    # -- assets and benchmark relations ------------------------------------

    def _asset_column(self, name: str, alias: str | None = None) -> str:
        if name in self._columns("assets"):
            return f"a.{name} AS {alias or name}"
        return f"NULL AS {alias or name}"

    def case_assets(self, case_id: str) -> list[dict[str, Any]]:
        """Return the case's asset roles with the referenced asset metadata."""

        case_id = str(case_id)
        if self._layout.version == 3:
            case_pk = self._case_pk(case_id)
            if case_pk is None:
                return []
            sql = (
                "SELECT a.asset_id, ca.role, "
                + self._asset_column("asset_key")
                + ", "
                + self._asset_column("symbol")
                + ", "
                + self._asset_column("market")
                + ", "
                + self._asset_column("currency")
                + ", "
                + self._asset_column("source")
                + ", "
                + self._asset_column("source_symbol")
                + ", "
                + self._asset_column("price_basis")
                + ", "
                + self._asset_column("calendar")
                + " FROM case_assets AS ca JOIN assets AS a "
                "ON a.asset_pk = ca.asset_pk "
                "WHERE ca.case_pk = ? "
                "ORDER BY " + _ROLE_PRIORITY_SQL + ", a.asset_id"
            )
            names, rows = self._select(sql, (case_pk,))
            return [dict(zip(names, row)) for row in rows]

        record = self.case(case_id)
        if record is None or record.get("asset_id") is None:
            return []
        asset_id = str(record["asset_id"])
        sql = (
            "SELECT a.asset_id, 'trade' AS role, "
            + self._asset_column("asset_key")
            + ", "
            + self._asset_column("symbol")
            + ", "
            + self._asset_column("market")
            + ", "
            + self._asset_column("currency")
            + ", "
            + self._asset_column("source")
            + ", "
            + self._asset_column("source_symbol")
            + ", "
            + self._asset_column("price_basis")
            + ", "
            + self._asset_column("calendar")
            + " FROM assets AS a WHERE a.asset_id = ?"
        )
        try:
            names, rows = self._select(sql, (asset_id,))
        except sqlite3.Error:
            names, rows = [], []
        if not rows:
            return [
                {
                    "asset_id": asset_id,
                    "role": "trade",
                    "asset_key": None,
                    "symbol": asset_id,
                    "market": None,
                    "currency": None,
                    "source": None,
                    "source_symbol": None,
                    "price_basis": None,
                    "calendar": None,
                }
            ]
        return [dict(zip(names, row)) for row in rows]

    def benchmarks(self, case_id: str) -> list[dict[str, Any]]:
        """Return the case's benchmark relations in stable order."""

        case_id = str(case_id)
        if self._layout.version == 3:
            case_pk = self._case_pk(case_id)
            if case_pk is None:
                return []
            _, rows = self._select(
                "SELECT b.case_id, cb.benchmark_type, cb.is_ex_post "
                "FROM case_benchmarks AS cb "
                "JOIN cases AS b ON b.case_pk = cb.benchmark_case_pk "
                "WHERE cb.case_pk = ? "
                "ORDER BY cb.is_ex_post, cb.benchmark_type, b.case_id",
                (case_pk,),
            )
            return [
                {
                    "benchmark_case_id": str(row[0]),
                    "benchmark_type": str(row[1]),
                    "is_ex_post": int(row[2]),
                }
                for row in rows
            ]

        record = self.case(case_id)
        if record is None or not record.get("benchmark_case_id"):
            return []
        return [
            {
                "benchmark_case_id": str(record["benchmark_case_id"]),
                "benchmark_type": "matched_exposure",
                "is_ex_post": 1,
            }
        ]

    # -- pre-start anchor and flow membership ------------------------------

    def prestart(self, case_id: str) -> PrestartRow | None:
        """Return the case's pre-start anchor, reading it once per reader."""

        key: Any = str(case_id)
        if self._layout.version == 3:
            key = self._case_pk(str(case_id))
            if key is None:
                return None
        if key in self._prestart_cache:
            return self._prestart_cache[key]
        row: PrestartRow | None = None
        if self._layout.version == 3:
            _, rows = self._select(_CASE_STATE_PRESTART_SQL, (key,))
            if rows:
                row = PrestartRow(
                    str(rows[0][0]),
                    _optional_float(rows[0][1]),
                    _optional_float(rows[0][2]),
                    _optional_float(rows[0][3]),
                )
        elif self._layout.equity_source == "prestart":
            _, rows = self._select(_PRESTART_SQL, (key,))
            if rows:
                row = PrestartRow(
                    str(rows[0][0]),
                    _optional_float(rows[0][1]),
                    _optional_float(rows[0][2]),
                    _optional_float(rows[0][3]),
                )
        else:
            if self._layout.position_weights:
                sql = (
                    "SELECT e.timestamp, e.equity, e.performance_index, e.external_flow "
                    "FROM equity_curves AS e WHERE e.case_id = ? AND NOT EXISTS ("
                    "  SELECT 1 FROM position_weights AS p "
                    "  WHERE p.case_id = e.case_id AND p.timestamp = e.timestamp"
                    ") ORDER BY e.timestamp LIMIT 1"
                )
            else:
                sql = (
                    "SELECT timestamp, equity, performance_index, external_flow "
                    "FROM equity_curves WHERE case_id = ? "
                    "ORDER BY timestamp LIMIT 1"
                )
            _, rows = self._select(sql, (key,))
            if rows:
                row = PrestartRow(
                    str(rows[0][0]),
                    _optional_float(rows[0][1]),
                    _optional_float(rows[0][2]),
                    _optional_float(rows[0][3]),
                )
        self._prestart_cache[key] = row
        return row

    def has_flow(self, case_id: str) -> bool:
        """Return whether the case carries external cash flows, reading it once."""

        key: Any = str(case_id)
        if self._layout.version == 3:
            key = self._case_pk(str(case_id))
            if key is None:
                return False
        if key in self._flow_cache:
            return self._flow_cache[key]
        if self._layout.version == 3:
            _, rows = self._select(_CASE_STATE_FLOW_SQL, (key,))
        elif self._layout.equity_source == "table":
            _, rows = self._select(_TABLE_FLOW_MEMBERSHIP_SQL, (key,))
        elif self._layout.equity_flow_index:
            _, rows = self._select(_FLOW_MEMBERSHIP_SQL, (key,))
        else:
            rows = []
        has_flow = bool(rows)
        self._flow_cache[key] = has_flow
        return has_flow

    # -- equity curves ------------------------------------------------------

    def equity_sql(self, case_id: str) -> tuple[str, tuple[Any, ...]]:
        """Return the direct physical SQL and parameters for a case timeline."""

        case_id = str(case_id)
        if self._layout.version == 3:
            case_pk = self._case_pk(case_id)
            return _CASE_STATE_EQUITY_SQL, (case_pk,)
        if self._layout.equity_source == "table":
            return _TABLE_EQUITY_SQL, (case_id,)
        if self.has_flow(case_id):
            return _FLOW_EQUITY_SQL, (case_id,)
        return _NOFLOW_EQUITY_SQL, (case_id,)

    def state(self, case_id: str) -> list[CaseStateRow]:
        """Return v3 authoritative state rows, ascending by timestamp."""

        if self._layout.version != 3:
            raise ArchiveReaderError(
                "case_state rows are only available in v3 archives"
            )
        case_pk = self._case_pk(str(case_id))
        if case_pk is None:
            return []
        _, rows = self._select(_CASE_STATE_SQL, (case_pk,))
        return [
            CaseStateRow(
                str(row[0]),
                float(row[1]),
                float(row[2]),
                float(row[3]),
                float(row[4]),
                float(row[5]),
                _optional_float(row[6]),
                bool(row[7]),
            )
            for row in rows
        ]

    def equity(self, case_id: str) -> list[EquityRow]:
        """Return canonical equity rows for one case, ascending by timestamp."""

        case_id = str(case_id)
        if self._layout.version == 3:
            case_pk = self._case_pk(case_id)
            if case_pk is None:
                return []
            _, rows = self._select(_CASE_STATE_EQUITY_SQL, (case_pk,))
            return [
                EquityRow(
                    str(row[0]),
                    _optional_float(row[1]),
                    _optional_float(row[2]),
                    _optional_float(row[3]),
                )
                for row in rows
            ]
        if self._layout.equity_source == "table":
            _, rows = self._select(_TABLE_EQUITY_SQL, (case_id,))
            return [
                EquityRow(
                    str(row[0]),
                    _optional_float(row[1]),
                    _optional_float(row[2]),
                    _optional_float(row[3]),
                )
                for row in rows
            ]

        anchor = self.prestart(case_id)
        if self.has_flow(case_id):
            if anchor is None:
                raise ArchiveReaderError(
                    f"case {case_id} has an equity flow index but no pre-start reference"
                )
            _, rows = self._select(_FLOW_EQUITY_SQL, (case_id,))
            result = [
                EquityRow(
                    str(anchor.timestamp),
                    anchor.nav,
                    anchor.performance_index,
                    anchor.external_flow,
                )
            ]
            result.extend(
                EquityRow(
                    str(row[0]),
                    _optional_float(row[1]),
                    _optional_float(row[2]),
                    _optional_float(row[3]),
                )
                for row in rows
            )
            return result

        _, rows = self._select(_NOFLOW_EQUITY_SQL, (case_id,))
        if anchor is None:
            if not rows:
                return []
            raise ArchiveReaderError(
                f"case {case_id} has position rows but no pre-start reference"
            )
        if anchor.nav is None or anchor.performance_index is None:
            raise ArchiveReaderError(
                f"case {case_id} pre-start reference has no nav/performance_index"
            )
        if anchor.nav == 0.0:
            raise ArchiveReaderError(
                f"case {case_id} pre-start nav is zero; performance index is undefined"
            )
        result = [
            EquityRow(
                str(anchor.timestamp),
                anchor.nav,
                anchor.performance_index,
                anchor.external_flow,
            )
        ]
        for row in rows:
            nav = _optional_float(row[1])
            if nav is None:
                raise ArchiveReaderError(
                    f"case {case_id} at {row[0]} has no nav value"
                )
            # Same operand order as the equity_curves compatibility view:
            # performance_index * nav / anchor.nav.
            result.append(
                EquityRow(
                    str(row[0]),
                    nav,
                    (anchor.performance_index * nav) / anchor.nav,
                    None,
                )
            )
        return result

    # -- holdings -----------------------------------------------------------

    def _single_asset_id(self, case_id: str) -> str | None:
        if case_id in self._single_asset_cache:
            return self._single_asset_cache[case_id]
        _, rows = self._select(_SINGLE_ASSET_SQL, (case_id,))
        asset_id = None if not rows or rows[0][0] is None else str(rows[0][0])
        self._single_asset_cache[case_id] = asset_id
        return asset_id

    def _holding_source(self, case_id: str) -> str:
        key: Any = str(case_id)
        if self._layout.version == 3:
            key = self._case_pk(str(case_id))
            if key is None:
                return "none"
        if key in self._holding_source_cache:
            return self._holding_source_cache[key]
        if self._layout.version == 3:
            source = "asset_holdings" if self._layout.asset_holdings else "none"
        elif self._layout.holdings_source == "table":
            source = "table"
        elif self._layout.holdings_source == "none":
            source = "none"
        elif (
            self._layout.holdings_single_asset
            and self._single_asset_id(str(case_id)) is not None
        ):
            source = "single"
        elif self._layout.holdings_multi_asset:
            source = "multi"
        else:
            source = "none"
        self._holding_source_cache[key] = source
        return source

    def holdings_sql(self, case_id: str) -> tuple[str, tuple[Any, ...]]:
        """Return the direct physical SQL and parameters for a case's holdings."""

        case_id = str(case_id)
        source = self._holding_source(case_id)
        if source == "asset_holdings":
            return _ASSET_HOLDINGS_SQL, (self._case_pk(case_id),)
        if source == "single":
            asset_id = self._single_asset_id(case_id)
            return _SINGLE_HOLDINGS_SQL, (asset_id, case_id)
        if source == "multi":
            return _MULTI_HOLDINGS_SQL, (case_id,)
        if source == "table":
            return _TABLE_HOLDINGS_SQL, (case_id,)
        raise ArchiveReaderError(
            f"case {case_id} has no direct physical holdings source"
        )

    def holdings(self, case_id: str) -> list[HoldingRow]:
        """Return canonical sparse holdings, ascending by (timestamp, asset_id)."""

        case_id = str(case_id)
        source = self._holding_source(case_id)
        if source == "none":
            return []
        sql, params = self.holdings_sql(case_id)
        _, rows = self._select(sql, params)
        if source == "asset_holdings":
            asset_ids = self._asset_ids()
            return [
                HoldingRow(
                    case_id,
                    str(row[1]),
                    asset_ids.get(int(row[2]), str(row[2])),
                    _optional_float(row[3]),
                    _optional_float(row[4]),
                    _optional_float(row[5]),
                    _optional_float(row[6]),
                    _optional_float(row[7]),
                )
                for row in rows
            ]
        return [
            HoldingRow(
                str(row[0]),
                str(row[1]),
                str(row[2]),
                _optional_float(row[3]),
                _optional_float(row[4]),
                _optional_float(row[5]),
                _optional_float(row[6]),
                _optional_float(row[7]),
            )
            for row in rows
        ]

    # -- decisions ----------------------------------------------------------

    def decisions(self, case_id: str) -> list[DecisionRow]:
        """Return v3 decisions in timestamp/decision-id order.

        Legacy v1 archives have no canonical decisions table and return an
        empty list.
        """

        if self._layout.version != 3 or not _table_exists(
            self._conn, "decisions"
        ):
            return []
        case_pk = self._case_pk(str(case_id))
        if case_pk is None:
            return []
        _, rows = self._select(
            "SELECT timestamp, decision_id, decision_type, reason, "
            "target_exposure, details_json FROM decisions "
            "WHERE case_pk = ? ORDER BY timestamp, decision_id",
            (case_pk,),
        )
        from backtest_lab.full_archive.sanitize_sma import (
            SmaSanitizerUnsupportedResidueError,
            sanitize_sma_json,
        )

        decisions: list[DecisionRow] = []
        for row in rows:
            details_json = str(row[5])
            try:
                # Stored computed SMA values are never returned to a reader;
                # callers must replay the registered method instead.  An
                # alias that cannot be classified fails closed.
                details_json, _ = sanitize_sma_json(
                    details_json,
                    path=f"decision {case_id}/{row[1]} details_json",
                    strict_values=True,
                )
            except SmaSanitizerUnsupportedResidueError as exc:
                raise ArchiveReaderError(
                    f"decision {case_id}/{row[1]} has an unsupported SMA value"
                ) from exc
            decisions.append(
                DecisionRow(
                    str(row[0]),
                    int(row[1]),
                    str(row[2]),
                    None if row[3] is None else str(row[3]),
                    _optional_float(row[4]),
                    details_json,
                )
            )
        return decisions

    def decision_targets(self, case_id: str) -> list[DecisionTargetRow]:
        """Return v3 per-asset decision targets with logical asset IDs.

        Explicit zero targets are retained; the caller applies its documented
        as-of/carry-forward rule.
        """

        if self._layout.version != 3 or not _table_exists(
            self._conn, "decision_targets"
        ):
            return []
        case_pk = self._case_pk(str(case_id))
        if case_pk is None:
            return []
        _, rows = self._select(
            "SELECT d.timestamp, t.decision_id, a.asset_id, t.target_weight "
            "FROM decision_targets AS t "
            "JOIN decisions AS d ON d.case_pk = t.case_pk "
            "AND d.decision_id = t.decision_id "
            "JOIN assets AS a ON a.asset_pk = t.asset_pk "
            "WHERE t.case_pk = ? "
            "ORDER BY d.timestamp, t.decision_id, a.asset_id",
            (case_pk,),
        )
        return [
            DecisionTargetRow(
                str(row[0]), int(row[1]), str(row[2]), float(row[3])
            )
            for row in rows
        ]

    # -- fills and prices ---------------------------------------------------

    def _ordered_column_sql(self, table: str, columns: Sequence[str]) -> str:
        available = self._columns(table)
        return ", ".join(
            f'"{name}"' if name in available else f"NULL AS {name}"
            for name in columns
        )

    def fills(self, case_id: str) -> list[FillRow]:
        """Return canonical fills for one case, ordered by timestamp/fill_id."""

        if not _table_exists(self._conn, "fills"):
            return []
        if self._layout.version == 3:
            case_pk = self._case_pk(str(case_id))
            if case_pk is None:
                return []
            sql = (
                "SELECT f.timestamp, a.asset_id, f.side, f.quantity, "
                "f.fill_price, f.fee, f.notional, f.reference_price, "
                "f.slippage, f.cost "
                "FROM fills AS f JOIN assets AS a ON a.asset_pk = f.asset_pk "
                "WHERE f.case_pk = ? ORDER BY f.timestamp, f.fill_id"
            )
            _, rows = self._select(sql, (case_pk,))
        else:
            available = self._columns("fills")
            order_key = "fill_id" if "fill_id" in available else "rowid"
            sql = (
                "SELECT "
                + self._ordered_column_sql("fills", _FILL_COLUMNS)
                + " FROM fills WHERE case_id = ? "
                + f"ORDER BY timestamp, {order_key}"
            )
            _, rows = self._select(sql, (str(case_id),))
        return [
            FillRow(
                str(row[0]),
                "" if row[1] is None else str(row[1]),
                "" if row[2] is None else str(row[2]),
                float(row[3]),
                float(row[4]),
                float(row[5]),
                float(row[6]),
                _optional_float(row[7]),
                _optional_float(row[8]),
                _optional_float(row[9]),
            )
            for row in rows
        ]

    def prices(self, asset_id: str) -> list[PriceRow]:
        """Return canonical input closes for one asset, ascending by timestamp."""

        if not _table_exists(self._conn, "input_prices"):
            return []
        if self._layout.version == 3:
            asset_pk = self._asset_pk(str(asset_id))
            if asset_pk is None:
                return []
            _, rows = self._select(
                "SELECT timestamp, close FROM input_prices "
                "WHERE asset_pk = ? ORDER BY timestamp",
                (asset_pk,),
            )
        else:
            sql = (
                "SELECT "
                + self._ordered_column_sql("input_prices", _PRICE_COLUMNS)
                + " FROM input_prices WHERE asset_id = ? ORDER BY timestamp"
            )
            _, rows = self._select(sql, (str(asset_id),))
        return [PriceRow(str(row[0]), float(row[1])) for row in rows]


_ROLE_PRIORITY_SQL = (
    "CASE ca.role WHEN 'trade' THEN 0 WHEN 'reference' THEN 1 "
    "WHEN 'signal' THEN 2 ELSE 3 END"
)


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None
