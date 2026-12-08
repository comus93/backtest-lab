"""Source-preserving KIND facts and provider-neutral disclosure contracts.

Security identity is deliberately unresolved: a KIND company code is not a
six-character ticker, and a viewer header may describe a preferred share's
parent issuer. Strategy and period-specific security classification belong to
later consumers, not this provider.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal

KIND_SOURCE = "kind"
LIBRARY_NAME = "krx-kind-data-api"
LIBRARY_VERSION = "0.1.0"
LIBRARY_COMMIT = "aa03c840b700e21de5cf185ea8cb45cb7c46ba80"
BASE_TITLE = "[투자주의]투자경고종목 지정예고"

SecurityResolution = Literal["unresolved", "excluded_preferred", "confirmed"]
EligibilityStatus = Literal["pending_security_resolution", "included_common", "excluded_preferred", "excluded_unresolved"]


@dataclass(frozen=True)
class RawPage:
    method: str
    url: str
    params: dict[str, str]
    status_code: int
    body: bytes
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.body).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            "method": self.method,
            "url": self.url,
            "params": self.params,
            "status_code": self.status_code,
            "sha256": self.sha256,
            "bytes": len(self.body),
            "headers": self.headers,
        }


@dataclass(frozen=True)
class DisclosureRecord:
    """One source receipt with explicit, conservative security resolution."""

    source: str
    source_id: str
    title: str
    published_date: date
    published_time: str | None
    time_precision: str
    available_at: datetime
    source_url: str
    company_code: str | None
    company_name: str | None
    market: str | None
    submitter: str | None
    corrected: bool
    corrected_later: bool
    payload: dict[str, Any] = field(default_factory=dict)
    security_code: str | None = None
    security_code_source: str | None = None
    security_type: str | None = None
    security_resolution: SecurityResolution = "unresolved"
    eligibility_status: EligibilityStatus = "pending_security_resolution"
    exclusion_reason: str | None = "security_identity_unresolved"

    def __post_init__(self) -> None:
        if self.security_resolution != "unresolved" and not (
            self.security_code and re.fullmatch(r"[0-9][0-9A-Z]{5}", self.security_code)
        ):
            raise ValueError("resolved security_code must be a six-character KRX short code")
        if self.security_code_source and not self.security_code:
            raise ValueError("security_code_source requires security_code")
        if self.security_resolution == "excluded_preferred":
            expected = ("excluded_preferred", "preferred_security")
        elif self.security_resolution == "confirmed":
            expected = ("included_common", None)
        else:
            expected = ("pending_security_resolution", "security_identity_unresolved")
        if (self.eligibility_status, self.exclusion_reason) != expected:
            raise ValueError("security resolution and eligibility status disagree")

    @property
    def title_suffix(self) -> str:
        if self.title.startswith(BASE_TITLE):
            return self.title[len(BASE_TITLE):].strip()
        return ""

    @property
    def dedup_key(self) -> tuple[str, str]:
        return self.source, self.source_id

    def to_dict(self) -> dict[str, Any]:
        row = asdict(self)
        row["published_date"] = self.published_date.isoformat()
        row["available_at"] = self.available_at.isoformat()
        row["title_suffix"] = self.title_suffix
        row["dedup_key"] = list(self.dedup_key)
        return row

    @classmethod
    def from_dict(cls, row: dict[str, Any]) -> DisclosureRecord:
        row = dict(row)
        row.pop("title_suffix", None)
        row.pop("dedup_key", None)
        row["published_date"] = date.fromisoformat(row["published_date"])
        row["available_at"] = datetime.fromisoformat(row["available_at"])
        return cls(**row)


@dataclass(frozen=True)
class SecurityAttestation:
    """A separate, explicit point-in-time identity decision.

    KIND's list company code and a viewer's parent ticker are source facts, not
    sufficient evidence that the disclosed security is the ordinary share.
    """

    source: str
    source_id: str
    security_code: str
    security_type: str
    status: SecurityResolution
    basis: str
    as_of: date

    def __post_init__(self) -> bool | None:
        import re

        if not re.fullmatch(r"[0-9][0-9A-Z]{5}", self.security_code):
            raise ValueError("security_code must be a six-character KRX short code")
        if self.status == "confirmed" and self.security_type != "common":
            raise ValueError("only common shares may be confirmed")
        if self.status == "excluded_preferred" and self.security_type != "preferred":
            raise ValueError("only preferred shares may be excluded as preferred")
        if not self.basis.strip():
            raise ValueError("security attestation basis is required")
        return None


@dataclass(frozen=True)
class CollectionCoverage:
    month: str
    from_date: str
    to_date: str
    server_filter: dict[str, str]
    page_size: int
    page_count: int
    server_total: int
    row_count: int
    unique_count: int
    duplicate_count: int
    pages: list[dict[str, Any]]
    complete: bool
    warnings: list[str] = field(default_factory=list)
    body_expected: int = 0
    body_cached: int = 0
    body_failed: int = 0
    failed_source_ids: list[str] = field(default_factory=list)
    resume_required: bool = False
    status: str = "complete"
    failure_phase: str | None = None
    failure: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class KindCollection:
    month: str
    records: tuple[DisclosureRecord, ...]
    raw_pages: tuple[RawPage, ...]
    coverage: CollectionCoverage
    collection_sha256: str = ""
    list_sha256: str = ""

    @property
    def list_snapshot_sha256(self) -> str:
        return self.list_sha256

    def to_dict(self) -> dict[str, Any]:
        return {
            "month": self.month,
            "records": [r.to_dict() for r in self.records],
            "raw_pages": [p.to_dict() for p in self.raw_pages],
            "coverage": self.coverage.to_dict(),
            "collection_sha256": self.collection_sha256,
            "list_sha256": self.list_sha256,
        }

    @classmethod
    def from_dict(cls, row: dict[str, Any]) -> KindCollection:
        return cls(
            month=row["month"],
            records=tuple(DisclosureRecord.from_dict(r) for r in row["records"]),
            raw_pages=tuple(
                RawPage(
                    method=p["method"], url=p["url"], params=p["params"],
                    status_code=p["status_code"],
                    body=bytes.fromhex(p["body_hex"]),
                    headers=p.get("headers", {}),
                )
                for p in row["raw_pages"]
            ),
            coverage=CollectionCoverage(**row["coverage"]),
            collection_sha256=row.get("collection_sha256", ""),
            list_sha256=row.get("list_sha256", ""),
        )


@dataclass(frozen=True)
class DisclosureEvent:
    """Provider-neutral event projection; source facts remain in the record."""

    source: str
    source_id: str
    event_type: str
    published_at: datetime | None
    published_date: date
    time_precision: str
    available_at: datetime
    effective_date: date | None
    title: str
    source_url: str
    symbol: str | None
    security_resolution: SecurityResolution
    eligibility_status: EligibilityStatus
    exclusion_reason: str | None
    market: str | None
    issuer_code: str | None
    issuer_name: str | None
    payload: dict[str, Any] = field(default_factory=dict)
    correction_status: Literal["original", "corrected", "corrected_later"] = "original"

    @property
    def dedup_key(self) -> tuple[str, str]:
        return self.source, self.source_id

    def to_dict(self) -> dict[str, Any]:
        row = asdict(self)
        row["published_at"] = self.published_at.isoformat() if self.published_at else None
        row["published_date"] = self.published_date.isoformat()
        row["available_at"] = self.available_at.isoformat()
        row["effective_date"] = self.effective_date.isoformat() if self.effective_date else None
        row["dedup_key"] = list(self.dedup_key)
        return row

    @classmethod
    def from_record(cls, record: DisclosureRecord) -> DisclosureEvent:
        published_at = record.available_at if record.time_precision == "minute" else None
        correction = "corrected" if record.corrected else (
            "corrected_later" if record.corrected_later else "original"
        )
        return cls(
            source=record.source,
            source_id=record.source_id,
            event_type="investment_warning_advance_notice",
            published_at=published_at,
            published_date=record.published_date,
            time_precision=record.time_precision,
            available_at=record.available_at,
            effective_date=None,
            title=record.title,
            source_url=record.source_url,
            symbol=record.security_code if record.security_resolution == "confirmed" else None,
            security_resolution=record.security_resolution,
            eligibility_status=record.eligibility_status,
            exclusion_reason=record.exclusion_reason,
            market=record.market,
            issuer_code=record.company_code,
            issuer_name=record.company_name,
            payload=record.payload,
            correction_status=correction,
        )


def apply_security_attestation(record: DisclosureRecord, attestation: SecurityAttestation) -> DisclosureRecord:
    """Apply an explicit identity decision without treating issuer code as ticker."""
    if (attestation.source, attestation.source_id) != record.dedup_key:
        raise ValueError("security attestation does not match the disclosure source")
    resolution: SecurityResolution = "confirmed" if attestation.status == "confirmed" else "excluded_preferred"
    return replace(
        record,
        security_code=attestation.security_code,
        security_code_source=f"attestation:{attestation.source}:{attestation.as_of.isoformat()}",
        security_type=attestation.security_type,
        security_resolution=resolution,
        eligibility_status="included_common" if resolution == "confirmed" else "excluded_preferred",
        exclusion_reason=None if resolution == "confirmed" else "preferred_security",
    )


def parse_disclosure_time(value: str) -> tuple[date, str | None, str, datetime]:
    """Parse KIND list time in KST without inventing seconds or publication dates."""
    text = str(value).strip()
    published_date = date.fromisoformat(text[:10])
    clock = text[11:16] if len(text) > 10 else None
    if clock is not None:
        if len(text) != 16 or text[10] != " " or clock[2] != ":":
            raise ValueError(f"Unsupported KIND disclosure timestamp: {text!r}")
        datetime.strptime(text, "%Y-%m-%d %H:%M")
    kst = timezone(timedelta(hours=9))
    if clock is None:
        available_at = datetime(published_date.year, published_date.month, published_date.day, 23, 59, 59, tzinfo=kst)
        precision = "date"
    else:
        available_at = datetime.combine(published_date, datetime.strptime(clock, "%H:%M").time(), kst)
        precision = "minute"
    return published_date, clock, precision, available_at
