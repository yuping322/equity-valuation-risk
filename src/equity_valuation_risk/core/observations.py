"""Canonical Point-in-Time (PIT) observation model and parsing primitives.

Pure Python standard-library module defining the observation status taxonomy,
period basis semantics, conservative date-only PIT timestamp alignment, and
JSON-safe immutable ``Observation`` records.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from enum import Enum
from typing import Any

CST = timezone(timedelta(hours=8))

_MISSING_STRING_TOKENS = frozenset({"", "-", "--", "n/a", "na", "null", "none"})


class ObservationStatus(str, Enum):
    """Lifecycle and provenance status of a single metric observation."""

    REPORTED = "reported"
    NOT_DISCLOSED = "not_disclosed"
    FETCH_FAILED = "fetch_failed"
    NOT_APPLICABLE = "not_applicable"
    CONFLICT = "conflict"
    DERIVED = "derived"
    ESTIMATED = "estimated"
    MANUAL = "manual"
    UNKNOWN = "unknown"


class PeriodBasis(str, Enum):
    """Accounting measurement basis for an observation."""

    FY = "FY"
    YTD = "YTD"
    SQ = "SQ"
    TTM = "TTM"
    POINT_IN_TIME = "POINT_IN_TIME"


class DateOnlyPitPolicy(str, Enum):
    """Conservative PIT timestamp alignment policy for date-only disclosures."""

    END_OF_DAY_CST = "end_of_day_cst"
    NEXT_DAY_OPEN_CST = "next_day_open_cst"


def _parse_iso_datetime(value: str, *, default_tz: timezone = UTC) -> datetime:
    """Parse an ISO-8601 date or datetime string into a timezone-aware datetime."""
    text = str(value).strip()
    if not text:
        raise ValueError("Empty ISO-8601 timestamp")
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        parsed_date = date.fromisoformat(text)
        return datetime(
            parsed_date.year,
            parsed_date.month,
            parsed_date.day,
            0,
            0,
            0,
            tzinfo=default_tz,
        )
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=default_tz)
    return dt


def resolve_date_only_known_at(
    published_date: str | None,
    ingested_at: str,
    policy: DateOnlyPitPolicy = DateOnlyPitPolicy.END_OF_DAY_CST,
) -> str | None:
    """Resolve a conservative PIT ``known_at`` timestamp from a disclosure date."""
    resolved_policy = DateOnlyPitPolicy(policy)
    if published_date is None or not isinstance(published_date, str):
        return None
    raw_pub = published_date.strip()
    if not raw_pub:
        return None

    try:
        if len(raw_pub) == 10 and raw_pub[4] == "-" and raw_pub[7] == "-":
            pub_d = date.fromisoformat(raw_pub)
            if resolved_policy is DateOnlyPitPolicy.END_OF_DAY_CST:
                conservative_published_dt = datetime(
                    pub_d.year, pub_d.month, pub_d.day, 23, 59, 59, tzinfo=CST
                )
            else:
                next_d = pub_d + timedelta(days=1)
                conservative_published_dt = datetime(
                    next_d.year, next_d.month, next_d.day, 9, 30, 0, tzinfo=CST
                )
        else:
            conservative_published_dt = _parse_iso_datetime(raw_pub, default_tz=CST)
    except ValueError:
        return None

    try:
        ingested_dt = _parse_iso_datetime(ingested_at, default_tz=UTC)
    except ValueError:
        return None
    known_dt = max(conservative_published_dt, ingested_dt)
    return known_dt.astimezone(CST).isoformat()


def parse_optional_float(raw: Any) -> tuple[float | None, ObservationStatus]:
    """Parse an optional numeric value while preserving zero vs missing vs invalid."""
    if raw is None:
        return None, ObservationStatus.NOT_DISCLOSED
    if isinstance(raw, bool):
        return None, ObservationStatus.CONFLICT
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(float(raw)):
        num = float(raw)
        if not math.isfinite(num):
            return None, ObservationStatus.CONFLICT
        return (0.0 if num == 0.0 else num), ObservationStatus.REPORTED
    if isinstance(raw, str):
        text = raw.strip()
        if text.lower() in _MISSING_STRING_TOKENS:
            return None, ObservationStatus.NOT_DISCLOSED
        try:
            num = float(text)
        except ValueError:
            return None, ObservationStatus.CONFLICT
        if not math.isfinite(num):
            return None, ObservationStatus.CONFLICT
        return (0.0 if num == 0.0 else num), ObservationStatus.REPORTED
    return None, ObservationStatus.CONFLICT


@dataclass(frozen=True, kw_only=True)
class Observation:
    """Immutable, audit-traceable financial observation record."""

    observation_id: str
    instrument_id: str
    metric: str
    scope: str = "consolidated"
    period_start: str | None
    period_end: str | None
    basis: PeriodBasis
    value: float | None
    unit: str
    status: ObservationStatus
    published_at: str | None
    ingested_at: str
    known_at: str | None
    source_ref: str
    locator: str
    revision: int = 1
    parent_ids: tuple[str, ...] = ()
    notes: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.basis, PeriodBasis):
            object.__setattr__(self, "basis", PeriodBasis(self.basis))
        if not isinstance(self.status, ObservationStatus):
            object.__setattr__(self, "status", ObservationStatus(self.status))
        if not isinstance(self.parent_ids, tuple):
            object.__setattr__(self, "parent_ids", tuple(self.parent_ids))
        if self.value is not None:
            if isinstance(self.value, bool):
                raise ValueError("Observation.value cannot be a bool")
            num = float(self.value)
            if not math.isfinite(num):
                raise ValueError(f"Observation.value must be finite, got {self.value!r}")
            object.__setattr__(self, "value", 0.0 if num == 0.0 else num)
        if isinstance(self.revision, bool) or not isinstance(self.revision, int) or self.revision < 1:
            raise ValueError(f"Observation.revision must be an integer >= 1, got {self.revision!r}")

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a plain dictionary safe for json.dumps(..., allow_nan=False)."""
        safe_value: float | None = (
            None
            if self.value is None or not math.isfinite(self.value)
            else (0.0 if self.value == 0.0 else float(self.value))
        )
        return {
            "observation_id": self.observation_id,
            "instrument_id": self.instrument_id,
            "metric": self.metric,
            "scope": self.scope,
            "period_start": self.period_start,
            "period_end": self.period_end,
            "basis": self.basis.value,
            "value": safe_value,
            "unit": self.unit,
            "status": self.status.value,
            "published_at": self.published_at,
            "ingested_at": self.ingested_at,
            "known_at": self.known_at,
            "source_ref": self.source_ref,
            "locator": self.locator,
            "revision": self.revision,
            "parent_ids": list(self.parent_ids),
            "notes": self.notes,
        }


__all__ = [
    "CST",
    "DateOnlyPitPolicy",
    "Observation",
    "ObservationStatus",
    "PeriodBasis",
    "parse_optional_float",
    "resolve_date_only_known_at",
]
