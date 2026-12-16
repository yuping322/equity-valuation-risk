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

import logging
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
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
            revision=int(data.get("revision", 1)),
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


def _parse_period_date(period_end: str) -> date:
    if not isinstance(period_end, str) or not period_end.strip():
        raise ValueError(f"Invalid period_end date: {period_end!r}")
    return date.fromisoformat(period_end.strip())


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
            d = _parse_period_date(obs.period_end)
            fy_by_year[d.year] = obs

    # 2) Full-year YTD ending 12-31 (strictly NOT Q1/H1/9M!)
    for obs in visible:
        if obs.basis == "YTD" and _is_reported(obs):
            d = _parse_period_date(obs.period_end)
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


__all__ = [
    "PeriodObservation",
    "build_fy_normalization_window",
    "compute_epv_from_window",
    "derive_single_quarters",
    "derive_ttm",
    "parse_iso_utc",
    "select_visible_revisions",
]
