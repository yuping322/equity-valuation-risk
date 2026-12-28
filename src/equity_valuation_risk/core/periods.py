"""Pure, deterministic point-in-time (PIT) period semantics and normalization engine.

Standard-library only module for:
- Strict UTC ISO-8601 timestamp parsing (rejects naive or malformed timestamps)
- Point-in-time revision visibility selection (known_at <= decision_at)
- Single-quarter (SQ) derivation from cumulative YTD observations without fabrication
- Trailing-twelve-month (TTM) derivation via Path A (YTD bridge) and Path B (4 SQ sum)
- Fiscal-year (FY) normalization window construction without YTD/FY mixing
- Earnings Power Value (EPV) calculation helper from normalized operating profit
"""

from __future__ import annotations

import calendar
import logging
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from enum import Enum
from typing import Any, Protocol, runtime_checkable

logger = logging.getLogger(__name__)

REPORTED_STATUSES: frozenset[str] = frozenset({"reported", "restated"})
COMPUTABLE_STATUSES: frozenset[str] = frozenset({"reported", "restated", "derived"})

_QUARTER_END_MONTH_DAY: dict[int, tuple[int, int]] = {
    1: (3, 31),
    2: (6, 30),
    3: (9, 30),
    4: (12, 31),
}

_QUARTER_START_MONTH_DAY: dict[int, tuple[int, int]] = {
    1: (1, 1),
    2: (4, 1),
    3: (7, 1),
    4: (10, 1),
}

_MONTH_TO_QUARTER: dict[int, int] = {3: 1, 6: 2, 9: 3, 12: 4}


def _normalize_enum_str(value: Any, *, default: str = "") -> str:
    if value is None:
        return default
    if isinstance(value, Enum):
        return str(value.value)
    return str(value)


def _normalize_basis(value: Any) -> str:
    raw = _normalize_enum_str(value, default="FY").strip().upper()
    aliases = {
        "FULL_YEAR": "FY",
        "ANNUAL": "FY",
        "SINGLE_QUARTER": "SQ",
        "QUARTER": "SQ",
        "Q": "SQ",
        "YEAR_TO_DATE": "YTD",
        "CUMULATIVE": "YTD",
        "TRAILING_TWELVE_MONTHS": "TTM",
    }
    return aliases.get(raw, raw)


def _normalize_status(value: Any) -> str:
    return _normalize_enum_str(value, default="reported").strip().lower()


def _normalize_parent_ids(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,) if value else ()
    return tuple(str(item) for item in value if item is not None and str(item))


def _optional_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise TypeError(f"Boolean value is not a valid numeric observation: {value!r}")
    num = float(value)
    if not math.isfinite(num):
        return None
    return num


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


@runtime_checkable
class ObservationLike(Protocol):
    """Structural protocol compatible with canonical Observation dataclasses."""

    observation_id: str
    instrument_id: str
    metric: str
    scope: str
    period_start: str | None
    period_end: str | None
    basis: Any
    value: float | None
    unit: str
    status: Any
    published_at: str | None
    ingested_at: str | None
    known_at: str | None
    source_ref: str
    locator: str
    revision: int
    parent_ids: Any


def _safe_revision_int(value: Any, default: int = 1) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    if f != f or f in (float("inf"), float("-inf")):
        return default
    return int(f)


@dataclass(frozen=True)
class PeriodObservation:
    """Immutable, stdlib-only observation contract for period arithmetic and PIT replay."""

    observation_id: str
    instrument_id: str
    metric: str
    scope: str
    period_end: str
    basis: str = "FY"
    value: float | None = None
    unit: str = ""
    status: str = "reported"
    period_start: str | None = None
    published_at: str | None = None
    ingested_at: str | None = None
    known_at: str | None = None
    source_ref: str = ""
    locator: str = ""
    revision: int = 1
    parent_ids: tuple[str, ...] = ()
    derivation_path: str | None = None
    notes: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "basis", _normalize_basis(self.basis))
        object.__setattr__(self, "status", _normalize_status(self.status))
        object.__setattr__(self, "parent_ids", _normalize_parent_ids(self.parent_ids))
        object.__setattr__(self, "value", _optional_float(self.value))
        object.__setattr__(self, "revision", int(self.revision))

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> PeriodObservation:
        return cls(
            observation_id=str(data.get("observation_id", "")),
            instrument_id=str(data.get("instrument_id", "")),
            metric=str(data.get("metric", "")),
            scope=str(data.get("scope", "consolidated")),
            period_start=_optional_str(data.get("period_start")),
            period_end=str(data.get("period_end", "")),
            basis=_normalize_basis(data.get("basis", "FY")),
            value=_optional_float(data.get("value")),
            unit=str(data.get("unit", "")),
            status=_normalize_status(data.get("status", "reported")),
            published_at=_optional_str(data.get("published_at")),
            ingested_at=_optional_str(data.get("ingested_at")),
            known_at=_optional_str(data.get("known_at")),
            source_ref=str(data.get("source_ref", "")),
            locator=str(data.get("locator", "")),
            revision=_safe_revision_int(data.get("revision"), 1),
            parent_ids=_normalize_parent_ids(data.get("parent_ids")),
            derivation_path=_optional_str(data.get("derivation_path")),
            notes=str(data.get("notes", "")),
        )

    @classmethod
    def from_any(cls, obj: PeriodObservation | Mapping[str, Any] | ObservationLike) -> PeriodObservation:
        if isinstance(obj, cls):
            return obj
        if isinstance(obj, Mapping):
            return cls.from_mapping(obj)
        return cls(
            observation_id=str(getattr(obj, "observation_id", "")),
            instrument_id=str(getattr(obj, "instrument_id", "")),
            metric=str(getattr(obj, "metric", "")),
            scope=str(getattr(obj, "scope", "consolidated")),
            period_start=_optional_str(getattr(obj, "period_start", None)),
            period_end=str(getattr(obj, "period_end", "") or ""),
            basis=_normalize_basis(getattr(obj, "basis", "FY")),
            value=_optional_float(getattr(obj, "value", None)),
            unit=str(getattr(obj, "unit", "")),
            status=_normalize_status(getattr(obj, "status", "reported")),
            published_at=_optional_str(getattr(obj, "published_at", None)),
            ingested_at=_optional_str(getattr(obj, "ingested_at", None)),
            known_at=_optional_str(getattr(obj, "known_at", None)),
            source_ref=str(getattr(obj, "source_ref", "")),
            locator=str(getattr(obj, "locator", "")),
            revision=int(getattr(obj, "revision", 1)),
            parent_ids=_normalize_parent_ids(getattr(obj, "parent_ids", ())),
            derivation_path=_optional_str(getattr(obj, "derivation_path", None)),
            notes=str(getattr(obj, "notes", "")),
        )

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "observation_id": self.observation_id,
            "instrument_id": self.instrument_id,
            "metric": self.metric,
            "scope": self.scope,
            "period_start": self.period_start,
            "period_end": self.period_end,
            "basis": self.basis,
            "value": self.value,
            "unit": self.unit,
            "status": self.status,
            "published_at": self.published_at,
            "ingested_at": self.ingested_at,
            "known_at": self.known_at,
            "source_ref": self.source_ref,
            "locator": self.locator,
            "revision": self.revision,
            "parent_ids": list(self.parent_ids),
        }
        if self.derivation_path is not None:
            result["derivation_path"] = self.derivation_path
        if self.notes:
            result["notes"] = self.notes
        return result


def parse_iso_utc(ts: str) -> datetime:
    """Parse an ISO-8601 timestamp with explicit timezone offset and convert to UTC."""
    if not isinstance(ts, str) or not ts.strip():
        raise ValueError(f"Timestamp must be a non-empty ISO-8601 string, got: {ts!r}")
    normalized = ts.strip()
    if normalized.endswith(("z", "Z")):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"Invalid ISO-8601 timestamp: {ts!r}") from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"Naive timestamp without timezone is forbidden: {ts!r}")
    return dt.astimezone(UTC)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _max_known_at(observations: Iterable[PeriodObservation]) -> str | None:
    parsed: list[datetime] = []
    for obs in observations:
        if obs.known_at:
            try:
                parsed.append(parse_iso_utc(obs.known_at))
            except ValueError:
                continue
    return _format_utc(max(parsed)) if parsed else None


_PERIOD_LABEL_RE = re.compile(
    r"^(\d{4})[-_/]?(Q[1-4]|H1|FY)$",
    re.IGNORECASE,
)
_PERIOD_LABEL_SUFFIX_TO_MD: dict[str, str] = {
    "Q1": "03-31",
    "Q2": "06-30",
    "H1": "06-30",
    "Q3": "09-30",
    "Q4": "12-31",
    "FY": "12-31",
}


def normalize_period_end(period_end: str) -> str:
    """Normalize canonical period labels (e.g. ``2026Q3``, ``2025FY``, ``20260930``) to ``YYYY-MM-DD``."""
    raw = str(period_end or "").strip()
    if not raw:
        return ""
    if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
        return raw
    if len(raw) == 8 and raw.isdigit():
        return f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
    m = _PERIOD_LABEL_RE.match(raw)
    if m:
        year, suffix = m.group(1), m.group(2).upper()
        md = _PERIOD_LABEL_SUFFIX_TO_MD.get(suffix)
        if md:
            return f"{year}-{md}"
    return raw


def _parse_period_date(period_end: str) -> date:
    if not isinstance(period_end, str) or not period_end.strip():
        raise ValueError(f"Invalid period_end date: {period_end!r}")
    return date.fromisoformat(normalize_period_end(period_end))


def _quarter_of_date(d: date) -> int | None:
    expected = _MONTH_TO_QUARTER.get(d.month)
    if expected is None:
        return None
    _, expected_day = _QUARTER_END_MONTH_DAY[expected]
    return expected if d.day == expected_day else None


def _is_reported(obs: PeriodObservation | None) -> bool:
    return obs is not None and obs.value is not None and obs.status in REPORTED_STATUSES


def _is_computable(obs: PeriodObservation | None) -> bool:
    return obs is not None and obs.value is not None and obs.status in COMPUTABLE_STATUSES


def _dedupe_latest_revision(observations: Iterable[PeriodObservation]) -> list[PeriodObservation]:
    best: dict[tuple[str, str, str, str, str], tuple[tuple[int, datetime, str], PeriodObservation]] = {}
    epoch_min = datetime.min.replace(tzinfo=UTC)
    for obs in observations:
        key = (obs.instrument_id, obs.metric, obs.scope, obs.period_end, obs.basis)
        known_dt = epoch_min
        if obs.known_at:
            try:
                known_dt = parse_iso_utc(obs.known_at)
            except ValueError:
                known_dt = epoch_min
        rank = (obs.revision, known_dt, obs.observation_id)
        existing = best.get(key)
        if existing is None or rank > existing[0]:
            best[key] = (rank, obs)
    return [pair[1] for _, pair in sorted(best.items(), key=lambda item: item[0])]


def _unique_ids(ids: Iterable[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in ids:
        if item and item not in seen:
            seen.add(item)
            ordered.append(item)
    return tuple(ordered)


def select_visible_revisions(
    observations: Iterable[PeriodObservation | Mapping[str, Any] | ObservationLike],
    decision_at: str,
    *,
    warnings: list[str] | None = None,
) -> list[PeriodObservation]:
    """Select the highest revision per key strictly visible at ``decision_at`` (UTC)."""
    decision_dt = parse_iso_utc(decision_at)
    best: dict[tuple[str, str, str, str, str], tuple[tuple[int, datetime, datetime, str], PeriodObservation]] = {}
    epoch_min = datetime.min.replace(tzinfo=UTC)

    for raw in observations:
        obs = PeriodObservation.from_any(raw)
        if not obs.known_at:
            msg = f"Excluded observation {obs.observation_id!r} ({obs.instrument_id}/{obs.metric}): missing known_at"
            logger.warning(msg)
            if warnings is not None:
                warnings.append(msg)
            continue
        try:
            known_dt = parse_iso_utc(obs.known_at)
        except ValueError as exc:
            msg = f"Excluded observation {obs.observation_id!r}: invalid known_at ({exc})"
            logger.warning(msg)
            if warnings is not None:
                warnings.append(msg)
            continue

        if known_dt > decision_dt:
            continue

        ingested_dt = epoch_min
        if obs.ingested_at:
            try:
                ingested_dt = parse_iso_utc(obs.ingested_at)
            except ValueError:
                ingested_dt = epoch_min

        key = (obs.instrument_id, obs.metric, obs.scope, obs.period_end, obs.basis)
        rank = (obs.revision, known_dt, ingested_dt, obs.observation_id)
        existing = best.get(key)
        if existing is None or rank > existing[0]:
            best[key] = (rank, obs)

    return [pair[1] for _, pair in sorted(best.items(), key=lambda item: item[0])]


def derive_single_quarters(
    observations: Iterable[PeriodObservation | Mapping[str, Any] | ObservationLike],
) -> list[PeriodObservation]:
    """Derive single-quarter (SQ) observations from cumulative YTD/FY observations."""
    normalized = _dedupe_latest_revision(PeriodObservation.from_any(raw) for raw in observations)
    groups: dict[tuple[str, str, str, int], dict[int, PeriodObservation]] = {}

    for obs in normalized:
        if obs.basis not in {"YTD", "FY"}:
            continue
        try:
            d = _parse_period_date(obs.period_end)
        except ValueError:
            continue
        quarter = _quarter_of_date(d)
        if quarter is None or (obs.basis == "FY" and quarter != 4):
            continue
        q_map = groups.setdefault((obs.instrument_id, obs.metric, obs.scope, d.year), {})
        existing = q_map.get(quarter)
        if existing is None or quarter == 4 and existing.basis != "FY" and obs.basis == "FY" and _is_reported(obs) or not _is_reported(existing) and _is_reported(obs):
            q_map[quarter] = obs

    results: list[PeriodObservation] = []
    for (instrument_id, metric, scope, fiscal_year), q_map in sorted(groups.items()):
        for q in (1, 2, 3, 4):
            curr = q_map.get(q)
            if curr is None:
                continue
            start_m, start_d = _QUARTER_START_MONTH_DAY[q]
            period_start = f"{fiscal_year:04d}-{start_m:02d}-{start_d:02d}"
            obs_id = f"sq:{instrument_id}:{metric}:{scope}:{curr.period_end}"

            if q == 1:
                if _is_reported(curr):
                    assert curr.value is not None
                    results.append(
                        PeriodObservation(
                            observation_id=obs_id,
                            instrument_id=instrument_id,
                            metric=metric,
                            scope=scope,
                            period_start=period_start,
                            period_end=curr.period_end,
                            basis="SQ",
                            value=float(curr.value),
                            unit=curr.unit,
                            status="derived",
                            published_at=curr.published_at,
                            ingested_at=curr.ingested_at,
                            known_at=_max_known_at([curr]),
                            source_ref=curr.source_ref or "derived:single_quarter",
                            locator=curr.locator,
                            revision=curr.revision,
                            parent_ids=(curr.observation_id,),
                            derivation_path="q1_from_ytd_q1",
                        )
                    )
                else:
                    results.append(
                        PeriodObservation(
                            observation_id=obs_id,
                            instrument_id=instrument_id,
                            metric=metric,
                            scope=scope,
                            period_start=period_start,
                            period_end=curr.period_end,
                            basis="SQ",
                            value=None,
                            unit=curr.unit,
                            status="not_disclosed",
                            known_at=_max_known_at([curr]),
                            source_ref=curr.source_ref or "derived:single_quarter",
                            revision=curr.revision,
                            parent_ids=(curr.observation_id,),
                            derivation_path="unavailable",
                            notes=f"Q1 YTD non-reported (status={curr.status})",
                        )
                    )
                continue

            prev = q_map.get(q - 1)
            if _is_reported(curr) and _is_reported(prev):
                assert curr.value is not None and prev is not None and prev.value is not None
                results.append(
                    PeriodObservation(
                        observation_id=obs_id,
                        instrument_id=instrument_id,
                        metric=metric,
                        scope=scope,
                        period_start=period_start,
                        period_end=curr.period_end,
                        basis="SQ",
                        value=float(curr.value) - float(prev.value),
                        unit=curr.unit or prev.unit,
                        status="derived",
                        published_at=curr.published_at,
                        ingested_at=curr.ingested_at,
                        known_at=_max_known_at([prev, curr]),
                        source_ref=curr.source_ref or prev.source_ref or "derived:single_quarter",
                        locator=curr.locator,
                        revision=max(prev.revision, curr.revision),
                        parent_ids=(prev.observation_id, curr.observation_id),
                        derivation_path=f"q{q}_ytd_diff",
                    )
                )
            else:
                parent_objs = [o for o in (prev, curr) if o is not None]
                results.append(
                    PeriodObservation(
                        observation_id=obs_id,
                        instrument_id=instrument_id,
                        metric=metric,
                        scope=scope,
                        period_start=period_start,
                        period_end=curr.period_end,
                        basis="SQ",
                        value=None,
                        unit=curr.unit,
                        status="not_disclosed",
                        known_at=_max_known_at(parent_objs),
                        source_ref=curr.source_ref or "derived:single_quarter",
                        revision=curr.revision,
                        parent_ids=_unique_ids(o.observation_id for o in parent_objs),
                        derivation_path="unavailable",
                        notes=f"Adjacent Q{q - 1} cumulative YTD missing or non-reported",
                    )
                )
    return results


def _four_consecutive_quarter_ends(target_date: date) -> list[str]:
    q = _quarter_of_date(target_date)
    if q is None:
        raise ValueError(f"target_period_end must be a quarter-end date, got {target_date.isoformat()!r}")
    ends: list[str] = []
    for offset in range(-3, 1):
        idx = (q - 1) + offset
        q_year = target_date.year + (idx // 4)
        q_num = (idx % 4) + 1
        m, d = _QUARTER_END_MONTH_DAY[q_num]
        ends.append(f"{q_year:04d}-{m:02d}-{d:02d}")
    return ends


def _ttm_period_start(target_date: date) -> str:
    q = _quarter_of_date(target_date)
    if q == 4:
        return f"{target_date.year:04d}-01-01"
    if q == 1:
        return f"{target_date.year - 1:04d}-04-01"
    if q == 2:
        return f"{target_date.year - 1:04d}-07-01"
    if q == 3:
        return f"{target_date.year - 1:04d}-10-01"
    return f"{target_date.year - 1:04d}-{target_date.month:02d}-{target_date.day:02d}"


def derive_ttm(
    observations: Iterable[PeriodObservation | Mapping[str, Any] | ObservationLike],
    target_period_end: str,
    *,
    instrument_id: str | None = None,
    metric: str | None = None,
    scope: str = "consolidated",
    tolerance: float = 1e-6,
) -> PeriodObservation:
    """Derive a TTM observation via Path A (YTD bridge) and/or Path B (4 consecutive SQs)."""
    target_date = _parse_period_date(target_period_end)
    target_q = _quarter_of_date(target_date)
    if target_q is None:
        raise ValueError(f"target_period_end must be a quarter-end date, got {target_period_end!r}")

    all_obs = _dedupe_latest_revision(PeriodObservation.from_any(raw) for raw in observations)
    filtered = [
        o
        for o in all_obs
        if o.scope == scope
        and (instrument_id is None or o.instrument_id == instrument_id)
        and (metric is None or o.metric == metric)
    ]

    inferred_inst = instrument_id or (filtered[0].instrument_id if filtered else "")
    inferred_metric = metric or (filtered[0].metric if filtered else "")
    unit = next((o.unit for o in filtered if o.unit), "")
    period_start = _ttm_period_start(target_date)
    obs_id = f"ttm:{inferred_inst}:{inferred_metric}:{scope}:{target_period_end}"

    by_key: dict[tuple[str, str], PeriodObservation] = {(o.period_end, o.basis): o for o in filtered}

    # Path A: prior_FY + current_YTD - prior_same_YTD (or direct FY/YTD_12M at Q4)
    path_a_val: float | None = None
    path_a_parents: list[PeriodObservation] = []
    if target_q == 4:
        direct = by_key.get((target_period_end, "FY")) or by_key.get((target_period_end, "YTD"))
        if _is_reported(direct):
            assert direct is not None and direct.value is not None
            path_a_val = float(direct.value)
            path_a_parents = [direct]
    else:
        prior_fy_end = f"{target_date.year - 1:04d}-12-31"
        m, d = _QUARTER_END_MONTH_DAY[target_q]
        prior_ytd_end = f"{target_date.year - 1:04d}-{m:02d}-{d:02d}"
        prior_fy = by_key.get((prior_fy_end, "FY")) or by_key.get((prior_fy_end, "YTD"))
        curr_ytd = by_key.get((target_period_end, "YTD"))
        prior_ytd = by_key.get((prior_ytd_end, "YTD"))
        if _is_reported(prior_fy) and _is_reported(curr_ytd) and _is_reported(prior_ytd):
            assert prior_fy and curr_ytd and prior_ytd
            assert prior_fy.value is not None and curr_ytd.value is not None and prior_ytd.value is not None
            path_a_val = float(prior_fy.value) + float(curr_ytd.value) - float(prior_ytd.value)
            path_a_parents = [prior_fy, curr_ytd, prior_ytd]

    # Path B: sum of 4 consecutive single quarters
    sq_map: dict[str, PeriodObservation] = {o.period_end: o for o in filtered if o.basis == "SQ" and _is_computable(o)}
    for derived_sq in derive_single_quarters(filtered):
        if _is_computable(derived_sq) and derived_sq.period_end not in sq_map:
            sq_map[derived_sq.period_end] = derived_sq

    needed_ends = _four_consecutive_quarter_ends(target_date)
    sq_objs = [sq_map.get(pe) for pe in needed_ends]
    path_b_val: float | None = None
    path_b_parents: list[PeriodObservation] = []
    if all(_is_computable(o) for o in sq_objs):
        valid_sqs = [o for o in sq_objs if o is not None and o.value is not None]
        path_b_val = sum(float(o.value) for o in valid_sqs if o.value is not None)
        path_b_parents = valid_sqs

    if path_a_val is not None and path_b_val is not None:
        diff = abs(path_a_val - path_b_val)
        reconciled = diff <= tolerance * max(1.0, abs(path_a_val), abs(path_b_val))
        note = (
            "Path A (YTD bridge) and Path B (4 SQ sum) reconciled."
            if reconciled
            else f"Path A ({path_a_val}) and Path B ({path_b_val}) differ by {diff:.6g}; using Path A."
        )
        return PeriodObservation(
            observation_id=obs_id,
            instrument_id=inferred_inst,
            metric=inferred_metric,
            scope=scope,
            period_start=period_start,
            period_end=target_period_end,
            basis="TTM",
            value=path_a_val,
            unit=unit,
            status="derived" if reconciled else "conflict",
            known_at=_max_known_at(path_a_parents),
            source_ref="derived:ttm",
            parent_ids=_unique_ids(o.observation_id for o in path_a_parents),
            derivation_path="path_a_and_b_reconciled" if reconciled else "path_a_b_conflict",
            notes=note,
        )

    if path_a_val is not None:
        return PeriodObservation(
            observation_id=obs_id,
            instrument_id=inferred_inst,
            metric=inferred_metric,
            scope=scope,
            period_start=period_start,
            period_end=target_period_end,
            basis="TTM",
            value=path_a_val,
            unit=unit,
            status="derived",
            known_at=_max_known_at(path_a_parents),
            source_ref="derived:ttm",
            parent_ids=_unique_ids(o.observation_id for o in path_a_parents),
            derivation_path="path_a_ytd_bridge",
            notes="Derived TTM via Path A (prior FY + current YTD - prior same YTD).",
        )

    if path_b_val is not None:
        return PeriodObservation(
            observation_id=obs_id,
            instrument_id=inferred_inst,
            metric=inferred_metric,
            scope=scope,
            period_start=period_start,
            period_end=target_period_end,
            basis="TTM",
            value=path_b_val,
            unit=unit,
            status="derived",
            known_at=_max_known_at(path_b_parents),
            source_ref="derived:ttm",
            parent_ids=_unique_ids(o.observation_id for o in path_b_parents),
            derivation_path="path_b_four_sq_sum",
            notes="Derived TTM via Path B (sum of 4 consecutive single quarters).",
        )

    return PeriodObservation(
        observation_id=obs_id,
        instrument_id=inferred_inst,
        metric=inferred_metric,
        scope=scope,
        period_start=period_start,
        period_end=target_period_end,
        basis="TTM",
        value=None,
        unit=unit,
        status="not_disclosed",
        known_at=None,
        source_ref="derived:ttm",
        derivation_path="unavailable",
        notes="Neither Path A (YTD bridge) nor Path B (4 consecutive SQs) had complete inputs.",
    )


def build_fy_normalization_window(
    observations: Iterable[PeriodObservation | Mapping[str, Any] | ObservationLike],
    decision_at: str,
    *,
    max_years: int = 5,
    scope: str = "consolidated",
) -> dict[str, Any]:
    """Build a non-overlapping FY normalization window plus separate latest TTM."""
    warnings: list[str] = []
    visible = [o for o in select_visible_revisions(observations, decision_at, warnings=warnings) if o.scope == scope]

    fy_by_year: dict[int, PeriodObservation] = {}
    # 1) Direct FY observations
    for obs in visible:
        if obs.basis == "FY" and _is_reported(obs):
            try:
                d = _parse_period_date(obs.period_end)
            except ValueError:
                continue
            fy_by_year[d.year] = obs

    # 2) Full-year YTD ending 12-31 (strictly NOT Q1/H1/9M!)
    for obs in visible:
        if obs.basis == "YTD" and _is_reported(obs):
            try:
                d = _parse_period_date(obs.period_end)
            except ValueError:
                continue
            if _quarter_of_date(d) == 4 and d.year not in fy_by_year:
                fy_by_year[d.year] = PeriodObservation(
                    observation_id=f"fy_from_ytd:{obs.observation_id}",
                    instrument_id=obs.instrument_id,
                    metric=obs.metric,
                    scope=obs.scope,
                    period_start=f"{d.year:04d}-01-01",
                    period_end=obs.period_end,
                    basis="FY",
                    value=obs.value,
                    unit=obs.unit,
                    status="derived",
                    published_at=obs.published_at,
                    ingested_at=obs.ingested_at,
                    known_at=obs.known_at,
                    source_ref=obs.source_ref,
                    locator=obs.locator,
                    revision=obs.revision,
                    parent_ids=(obs.observation_id,),
                    derivation_path="fy_from_q4_ytd",
                )

    # 3) 4 complete SQs of the same fiscal year
    sq_by_year: dict[int, dict[int, PeriodObservation]] = {}
    for obs in visible:
        if obs.basis == "SQ" and _is_computable(obs):
            d = _parse_period_date(obs.period_end)
            q = _quarter_of_date(d)
            if q is not None:
                sq_by_year.setdefault(d.year, {})[q] = obs

    for yr, q_map in sq_by_year.items():
        if yr not in fy_by_year and set(q_map.keys()) == {1, 2, 3, 4}:
            sqs = [q_map[q] for q in (1, 2, 3, 4)]
            fy_by_year[yr] = PeriodObservation(
                observation_id=f"fy_from_4sq:{sqs[0].instrument_id}:{sqs[0].metric}:{yr}",
                instrument_id=sqs[0].instrument_id,
                metric=sqs[0].metric,
                scope=scope,
                period_start=f"{yr:04d}-01-01",
                period_end=f"{yr:04d}-12-31",
                basis="FY",
                value=sum(float(s.value) for s in sqs if s.value is not None),
                unit=sqs[0].unit,
                status="derived",
                known_at=_max_known_at(sqs),
                source_ref="derived:fy_from_4sq",
                parent_ids=tuple(s.observation_id for s in sqs),
                derivation_path="fy_from_4sq",
            )

    selected_years = sorted(fy_by_year.keys())[-max_years:]
    selected_fy = [fy_by_year[yr] for yr in selected_years]
    avg_val = (
        sum(float(o.value) for o in selected_fy if o.value is not None) / len(selected_fy)
        if selected_fy
        else None
    )

    if len(selected_fy) < max_years:
        warnings.append(f"Cycle coverage warning: only {len(selected_fy)} complete FY(s) available (target={max_years}).")

    # Separately derive latest TTM without merging into FY average
    latest_ttm: PeriodObservation | None = None
    candidate_ends = sorted({o.period_end for o in visible if o.basis in {"YTD", "FY", "SQ"}})
    for pe in reversed(candidate_ends):
        try:
            ttm = derive_ttm(visible, pe, scope=scope)
        except ValueError:
            continue
        if ttm.value is not None:
            latest_ttm = ttm
            break

    return {
        "decision_at": decision_at,
        "scope": scope,
        "fy_years": selected_years,
        "fy_count": len(selected_fy),
        "fy_observations": [o.to_dict() for o in selected_fy],
        "normalized_average": avg_val,
        "latest_ttm": latest_ttm.to_dict() if latest_ttm is not None else None,
        "warnings": warnings,
    }


def compute_epv_from_window(
    avg_operating_profit: float,
    tax_rate: float,
    discount_rate: float,
    shares: float,
    net_debt: float = 0.0,
) -> dict[str, float]:
    """Compute unrounded NOPAT, enterprise EPV, equity EPV, and EPV per share."""
    for _nm, _val in (
        ("avg_operating_profit", avg_operating_profit),
        ("tax_rate", tax_rate),
        ("discount_rate", discount_rate),
        ("shares", shares),
        ("net_debt", net_debt),
    ):
        if isinstance(_val, bool) or not math.isfinite(float(_val)):
            raise ValueError(f"{_nm} must be finite, got: {_val!r}")
    if not (0.0 <= float(tax_rate) < 1.0):
        raise ValueError(f"tax_rate must be in [0, 1), got: {tax_rate!r}")
    if discount_rate <= 0:
        raise ValueError("discount_rate must be positive")
    if shares <= 0:
        raise ValueError("shares must be positive")
    nopat = avg_operating_profit * (1.0 - tax_rate)
    enterprise_epv = nopat / discount_rate
    equity_epv = enterprise_epv - net_debt
    epv_per_share = equity_epv / shares
    return {
        "nopat": nopat,
        "enterprise_epv": enterprise_epv,
        "equity_epv": equity_epv,
        "epv_per_share": epv_per_share,
    }



_SEMIANNUAL_H1_BASES: frozenset[str] = frozenset({"H1", "YTD", "INTERIM", "HY", "SA", "SEMIANNUAL"})


def _subtract_months(year: int, month: int, delta_months: int) -> tuple[int, int]:
    total = (year * 12 + (month - 1)) - delta_months
    return total // 12, (total % 12) + 1


def _month_end_date(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def _effective_fiscal_year_month(d: date) -> tuple[int, int]:
    """Map 52/53-week period ends spilling into days 1-7 back to the prior month."""
    if d.day <= 7:
        return _subtract_months(d.year, d.month, 1)
    return d.year, d.month


def _fiscal_year_and_quarter(d: date, fiscal_year_end_month: int) -> tuple[int, int] | None:
    """Resolve ``(fiscal_year, fiscal_quarter)`` for an arbitrary fiscal year-end month.

    Fiscal year is labeled by the calendar year in which the fiscal year ends
    (e.g., NVDA Jan-2025 is FY2025 Q4; AAPL Dec-2024 is FY2025 Q1).
    """
    eff_year, eff_month = _effective_fiscal_year_month(d)
    months_after_fye = (eff_month - fiscal_year_end_month) % 12
    quarter_map = {3: 1, 6: 2, 9: 3, 0: 4}
    fq = quarter_map.get(months_after_fye)
    if fq is None:
        return None
    if months_after_fye == 0:
        return eff_year, 4
    fye_total_months = eff_year * 12 + (eff_month - 1) + (12 - months_after_fye)
    return fye_total_months // 12, fq


def derive_hk_semiannual_periods(
    observations: Iterable[PeriodObservation | Mapping[str, Any] | ObservationLike],
    *,
    decision_at: str,
) -> list[PeriodObservation]:
    """Derive H1 and H2 single half-year periods (``H2 = FY - H1``) for HK stocks.

    Applies strict PIT revision visibility at ``decision_at`` before grouping by
    ``(instrument_id, metric, scope)``. Never fabricates H2 when H1 is missing or
    non-reported (emits ``status="not_disclosed"`` with ``value=None`` instead).
    """
    visible = select_visible_revisions(observations, decision_at)
    grouped: dict[tuple[str, str, str], list[PeriodObservation]] = {}
    for obs in visible:
        grouped.setdefault((obs.instrument_id, obs.metric, obs.scope), []).append(obs)

    results: list[PeriodObservation] = []
    for (instrument_id, metric, scope), group in sorted(grouped.items()):
        # Infer fiscal year-end month from FY observations (defaulting to Dec for HK).
        fy_month_counts: dict[int, int] = {}
        for obs in group:
            if obs.basis == "FY":
                try:
                    d = _parse_period_date(obs.period_end)
                except ValueError:
                    continue
                _, eff_m = _effective_fiscal_year_month(d)
                fy_month_counts[eff_m] = fy_month_counts.get(eff_m, 0) + 1
        fye_month = max(fy_month_counts, key=lambda m: (fy_month_counts[m], m)) if fy_month_counts else 12
        h1_month = ((fye_month - 6 - 1) % 12) + 1

        fy_by_year: dict[int, PeriodObservation] = {}
        h1_by_year: dict[int, PeriodObservation] = {}
        h2_by_year: dict[int, PeriodObservation] = {}

        for obs in group:
            try:
                d = _parse_period_date(obs.period_end)
            except ValueError:
                continue
            eff_year, eff_month = _effective_fiscal_year_month(d)

            if obs.basis == "H2" and eff_month == fye_month:
                existing = h2_by_year.get(eff_year)
                if existing is None or (not _is_reported(existing) and _is_reported(obs)):
                    h2_by_year[eff_year] = obs
                continue

            if obs.basis == "FY" and eff_month == fye_month:
                existing = fy_by_year.get(eff_year)
                if existing is None or (not _is_reported(existing) and _is_reported(obs)):
                    fy_by_year[eff_year] = obs
                continue

            if obs.basis == "YTD" and eff_month == fye_month:
                existing = fy_by_year.get(eff_year)
                if existing is None:
                    fy_by_year[eff_year] = obs
                continue

            if obs.basis in _SEMIANNUAL_H1_BASES and eff_month == h1_month:
                fy_year = (eff_year * 12 + (eff_month - 1) + 6) // 12
                existing = h1_by_year.get(fy_year)
                if (
                    existing is None
                    or (existing.basis != "H1" and obs.basis == "H1" and _is_reported(obs))
                    or (not _is_reported(existing) and _is_reported(obs))
                ):
                    h1_by_year[fy_year] = obs

        all_years = sorted(set(fy_by_year) | set(h1_by_year) | set(h2_by_year))
        for fy_year in all_years:
            h1 = h1_by_year.get(fy_year)
            fy = fy_by_year.get(fy_year)
            explicit_h2 = h2_by_year.get(fy_year)

            if h1 is not None:
                prev_fy_end = _month_end_date(*_subtract_months(fy_year, fye_month, 12))
                h1_start = h1.period_start or (prev_fy_end + timedelta(days=1)).isoformat()
                h1_id = f"h1:{instrument_id}:{metric}:{scope}:{h1.period_end}"
                if _is_reported(h1):
                    assert h1.value is not None
                    results.append(
                        PeriodObservation(
                            observation_id=h1.observation_id if h1.basis == "H1" else h1_id,
                            instrument_id=instrument_id,
                            metric=metric,
                            scope=scope,
                            period_start=h1_start,
                            period_end=h1.period_end,
                            basis="H1",
                            value=float(h1.value),
                            unit=h1.unit,
                            status=h1.status if h1.basis == "H1" else "derived",
                            published_at=h1.published_at,
                            ingested_at=h1.ingested_at,
                            known_at=_max_known_at([h1]),
                            source_ref=h1.source_ref or "derived:hk_semiannual",
                            locator=h1.locator,
                            revision=h1.revision,
                            parent_ids=(h1.observation_id,),
                            derivation_path="h1_reported" if h1.basis == "H1" else "h1_from_interim",
                        )
                    )
                else:
                    results.append(
                        PeriodObservation(
                            observation_id=h1_id,
                            instrument_id=instrument_id,
                            metric=metric,
                            scope=scope,
                            period_start=h1_start,
                            period_end=h1.period_end,
                            basis="H1",
                            value=None,
                            unit=h1.unit,
                            status="not_disclosed",
                            known_at=_max_known_at([h1]),
                            source_ref=h1.source_ref or "derived:hk_semiannual",
                            revision=h1.revision,
                            parent_ids=(h1.observation_id,),
                            derivation_path="unavailable",
                            notes=f"H1 interim non-reported (status={h1.status})",
                        )
                    )

            if explicit_h2 is not None and _is_reported(explicit_h2):
                results.append(explicit_h2)
                continue

            if fy is not None:
                fy_date = _parse_period_date(fy.period_end)
                if h1 is not None:
                    h2_start_date = _parse_period_date(h1.period_end) + timedelta(days=1)
                else:
                    h2_start_date = _month_end_date(*_subtract_months(fy_date.year, fy_date.month, 6)) + timedelta(days=1)
                h2_id = f"h2:{instrument_id}:{metric}:{scope}:{fy.period_end}"

                if _is_reported(fy) and _is_reported(h1):
                    assert fy.value is not None and h1 is not None and h1.value is not None
                    results.append(
                        PeriodObservation(
                            observation_id=h2_id,
                            instrument_id=instrument_id,
                            metric=metric,
                            scope=scope,
                            period_start=h2_start_date.isoformat(),
                            period_end=fy.period_end,
                            basis="H2",
                            value=float(fy.value) - float(h1.value),
                            unit=fy.unit or h1.unit,
                            status="derived",
                            published_at=fy.published_at,
                            ingested_at=fy.ingested_at,
                            known_at=_max_known_at([h1, fy]),
                            source_ref=fy.source_ref or h1.source_ref or "derived:hk_semiannual",
                            locator=fy.locator,
                            revision=max(h1.revision, fy.revision),
                            parent_ids=(h1.observation_id, fy.observation_id),
                            derivation_path="h2_from_fy_minus_h1",
                        )
                    )
                else:
                    parent_objs = [o for o in (h1, fy) if o is not None]
                    results.append(
                        PeriodObservation(
                            observation_id=h2_id,
                            instrument_id=instrument_id,
                            metric=metric,
                            scope=scope,
                            period_start=h2_start_date.isoformat(),
                            period_end=fy.period_end,
                            basis="H2",
                            value=None,
                            unit=fy.unit,
                            status="not_disclosed",
                            known_at=_max_known_at(parent_objs),
                            source_ref=fy.source_ref or "derived:hk_semiannual",
                            revision=fy.revision,
                            parent_ids=_unique_ids(o.observation_id for o in parent_objs),
                            derivation_path="unavailable",
                            notes="H1 interim or FY observation missing or non-reported; H2 cannot be derived.",
                        )
                    )

    return sorted(results, key=lambda o: (o.instrument_id, o.metric, o.scope, o.period_end, o.basis))


def align_fiscal_quarter_sequence(
    observations: Iterable[PeriodObservation | Mapping[str, Any] | ObservationLike],
    *,
    fiscal_year_end_month: int = 12,
    decision_at: str,
) -> list[dict[str, Any]]:
    """Align single-quarter observations onto a company's true fiscal calendar.

    Supports non-December US fiscal year ends (e.g., Jan for NVDA, Nov for ADBE,
    Sep for AAPL/DHI) including 52/53-week quarter-end dates, ensuring YoY comparisons
    match identical fiscal quarters ``(FY, Q)`` vs ``(FY - 1, Q)`` without calendar-year
    mismatch.
    """
    if isinstance(fiscal_year_end_month, bool) or not isinstance(fiscal_year_end_month, int) or not (1 <= fiscal_year_end_month <= 12):
        raise ValueError(f"fiscal_year_end_month must be an integer in 1..12, got: {fiscal_year_end_month!r}")

    visible = select_visible_revisions(observations, decision_at)
    grouped: dict[tuple[str, str, str], list[PeriodObservation]] = {}
    for obs in visible:
        grouped.setdefault((obs.instrument_id, obs.metric, obs.scope), []).append(obs)

    aligned: list[dict[str, Any]] = []
    for (instrument_id, metric, scope), group in sorted(grouped.items()):
        sq_map: dict[tuple[int, int], PeriodObservation] = {}
        ytd_map: dict[tuple[int, int], PeriodObservation] = {}
        fy_map: dict[int, PeriodObservation] = {}

        for obs in group:
            try:
                d = _parse_period_date(obs.period_end)
            except ValueError:
                continue
            fy_fq = _fiscal_year_and_quarter(d, fiscal_year_end_month)
            if fy_fq is None:
                continue
            fy, fq = fy_fq

            if obs.basis == "SQ":
                existing = sq_map.get((fy, fq))
                if existing is None or (not _is_computable(existing) and _is_computable(obs)):
                    sq_map[(fy, fq)] = obs
            elif obs.basis == "YTD":
                existing = ytd_map.get((fy, fq))
                if existing is None or (not _is_reported(existing) and _is_reported(obs)):
                    ytd_map[(fy, fq)] = obs
            elif obs.basis == "FY" and fq == 4:
                existing = fy_map.get(fy)
                if existing is None or (not _is_reported(existing) and _is_reported(obs)):
                    fy_map[fy] = obs

        all_fys = sorted({k[0] for k in sq_map} | {k[0] for k in ytd_map} | set(fy_map))
        resolved: dict[tuple[int, int], PeriodObservation] = {}

        for fy in all_fys:
            for fq in (1, 2, 3, 4):
                key = (fy, fq)
                direct_sq = sq_map.get(key)
                if _is_computable(direct_sq):
                    assert direct_sq is not None
                    resolved[key] = direct_sq
                    continue

                ytd_curr = ytd_map.get(key)
                if fq == 1 and _is_reported(ytd_curr):
                    assert ytd_curr is not None and ytd_curr.value is not None
                    resolved[key] = PeriodObservation(
                        observation_id=f"sq:{instrument_id}:{metric}:{scope}:{ytd_curr.period_end}",
                        instrument_id=instrument_id,
                        metric=metric,
                        scope=scope,
                        period_start=ytd_curr.period_start,
                        period_end=ytd_curr.period_end,
                        basis="SQ",
                        value=float(ytd_curr.value),
                        unit=ytd_curr.unit,
                        status="derived",
                        published_at=ytd_curr.published_at,
                        ingested_at=ytd_curr.ingested_at,
                        known_at=_max_known_at([ytd_curr]),
                        source_ref=ytd_curr.source_ref or "derived:fiscal_quarter",
                        locator=ytd_curr.locator,
                        revision=ytd_curr.revision,
                        parent_ids=(ytd_curr.observation_id,),
                        derivation_path="q1_from_ytd_q1",
                    )
                    continue

                if fq in (2, 3) and _is_reported(ytd_curr):
                    ytd_prev = ytd_map.get((fy, fq - 1))
                    if _is_reported(ytd_prev):
                        assert ytd_curr is not None and ytd_curr.value is not None
                        assert ytd_prev is not None and ytd_prev.value is not None
                        resolved[key] = PeriodObservation(
                            observation_id=f"sq:{instrument_id}:{metric}:{scope}:{ytd_curr.period_end}",
                            instrument_id=instrument_id,
                            metric=metric,
                            scope=scope,
                            period_end=ytd_curr.period_end,
                            basis="SQ",
                            value=float(ytd_curr.value) - float(ytd_prev.value),
                            unit=ytd_curr.unit or ytd_prev.unit,
                            status="derived",
                            published_at=ytd_curr.published_at,
                            ingested_at=ytd_curr.ingested_at,
                            known_at=_max_known_at([ytd_prev, ytd_curr]),
                            source_ref=ytd_curr.source_ref or ytd_prev.source_ref or "derived:fiscal_quarter",
                            locator=ytd_curr.locator,
                            revision=max(ytd_prev.revision, ytd_curr.revision),
                            parent_ids=(ytd_prev.observation_id, ytd_curr.observation_id),
                            derivation_path=f"q{fq}_ytd_diff",
                        )
                        continue

                if fq == 4:
                    fy_obs = fy_map.get(fy) or ytd_curr
                    if _is_reported(fy_obs):
                        assert fy_obs is not None and fy_obs.value is not None
                        ytd_q3 = ytd_map.get((fy, 3))
                        if _is_reported(ytd_q3):
                            assert ytd_q3 is not None and ytd_q3.value is not None
                            resolved[key] = PeriodObservation(
                                observation_id=f"sq:{instrument_id}:{metric}:{scope}:{fy_obs.period_end}",
                                instrument_id=instrument_id,
                                metric=metric,
                                scope=scope,
                                period_end=fy_obs.period_end,
                                basis="SQ",
                                value=float(fy_obs.value) - float(ytd_q3.value),
                                unit=fy_obs.unit or ytd_q3.unit,
                                status="derived",
                                published_at=fy_obs.published_at,
                                ingested_at=fy_obs.ingested_at,
                                known_at=_max_known_at([ytd_q3, fy_obs]),
                                source_ref=fy_obs.source_ref or ytd_q3.source_ref or "derived:fiscal_quarter",
                                locator=fy_obs.locator,
                                revision=max(ytd_q3.revision, fy_obs.revision),
                                parent_ids=(ytd_q3.observation_id, fy_obs.observation_id),
                                derivation_path="q4_from_fy_minus_ytd_q3",
                            )
                            continue
                        first_three = [resolved.get((fy, q)) for q in (1, 2, 3)]
                        if all(_is_computable(q_obs) for q_obs in first_three):
                            valid_three = [q_obs for q_obs in first_three if q_obs is not None and q_obs.value is not None]
                            q4_val = float(fy_obs.value) - sum(float(q_obs.value) for q_obs in valid_three if q_obs.value is not None)
                            parents = [*valid_three, fy_obs]
                            resolved[key] = PeriodObservation(
                                observation_id=f"sq:{instrument_id}:{metric}:{scope}:{fy_obs.period_end}",
                                instrument_id=instrument_id,
                                metric=metric,
                                scope=scope,
                                period_end=fy_obs.period_end,
                                basis="SQ",
                                value=q4_val,
                                unit=fy_obs.unit or valid_three[0].unit,
                                status="derived",
                                published_at=fy_obs.published_at,
                                ingested_at=fy_obs.ingested_at,
                                known_at=_max_known_at(parents),
                                source_ref=fy_obs.source_ref or "derived:fiscal_quarter",
                                locator=fy_obs.locator,
                                revision=max(o.revision for o in parents),
                                parent_ids=_unique_ids(o.observation_id for o in parents),
                                derivation_path="q4_from_fy_minus_3sq",
                            )

        for fy, fq in sorted(resolved.keys()):
            curr = resolved[(fy, fq)]
            yoy_prior = resolved.get((fy - 1, fq))
            prev_key = (fy - 1, 4) if fq == 1 else (fy, fq - 1)
            qoq_prior = resolved.get(prev_key)

            yoy_growth: float | None = None
            if (
                curr.value is not None
                and math.isfinite(curr.value)
                and yoy_prior is not None
                and yoy_prior.value is not None
                and math.isfinite(yoy_prior.value)
                and abs(yoy_prior.value) > 1e-9
            ):
                _yoy_val = (curr.value - yoy_prior.value) / abs(yoy_prior.value)
                if math.isfinite(_yoy_val):
                    yoy_growth = _yoy_val

            qoq_growth: float | None = None
            if (
                curr.value is not None
                and math.isfinite(curr.value)
                and qoq_prior is not None
                and qoq_prior.value is not None
                and math.isfinite(qoq_prior.value)
                and abs(qoq_prior.value) > 1e-9
            ):
                _qoq_val = (curr.value - qoq_prior.value) / abs(qoq_prior.value)
                if math.isfinite(_qoq_val):
                    qoq_growth = _qoq_val

            aligned.append(
                {
                    "instrument_id": instrument_id,
                    "metric": metric,
                    "scope": scope,
                    "fiscal_year": fy,
                    "fiscal_quarter": fq,
                    "fiscal_label": f"FY{fy}Q{fq}",
                    "fiscal_year_end_month": fiscal_year_end_month,
                    "period_end": curr.period_end,
                    "basis": curr.basis,
                    "value": curr.value,
                    "unit": curr.unit,
                    "status": curr.status,
                    "known_at": curr.known_at,
                    "observation_id": curr.observation_id,
                    "yoy_prior_period_end": yoy_prior.period_end if yoy_prior is not None else None,
                    "yoy_prior_value": yoy_prior.value if yoy_prior is not None else None,
                    "yoy_growth": yoy_growth,
                    "qoq_prior_period_end": qoq_prior.period_end if qoq_prior is not None else None,
                    "qoq_prior_value": qoq_prior.value if qoq_prior is not None else None,
                    "qoq_growth": qoq_growth,
                    "observation": curr,
                }
            )

    return aligned

__all__ = [
    "PeriodObservation",
    "align_fiscal_quarter_sequence",
    "build_fy_normalization_window",
    "compute_epv_from_window",
    "derive_hk_semiannual_periods",
    "derive_single_quarters",
    "derive_ttm",
    "normalize_period_end",
    "parse_iso_utc",
    "select_visible_revisions",
]
