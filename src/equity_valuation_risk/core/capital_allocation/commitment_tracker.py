"""Pure deterministic management commitment & fulfillment tracker (P2, §5.1–§5.2).

Standard-library only module (zero external or I/O dependencies).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ManagementCommitment:
    """Single verifiable management guidance or capital-allocation promise."""

    commitment_id: str
    fiscal_year: int
    metric: str
    operator: str  # ">=", "<=", ">", "<", "between"
    target_value: float
    target_upper: float | None = None
    unit: str = ""
    source_ref: str = ""
    locator: str = ""
    announced_at: str = ""
    notes: str = ""

    def __post_init__(self) -> None:
        if not math.isfinite(self.target_value):
            raise ValueError(f"target_value must be finite; got {self.target_value!r}")
        if self.target_upper is not None:
            if not math.isfinite(self.target_upper):
                raise ValueError(f"target_upper must be finite; got {self.target_upper!r}")
            if self.operator == "between" and self.target_upper < self.target_value:
                raise ValueError("operator='between' requires target_upper >= target_value")


@dataclass(frozen=True)
class CommitmentObservation:
    """Actual disclosed outcome paired with a ManagementCommitment."""

    commitment_id: str
    actual_value: float | None
    actual_period: str = ""
    status: str = "reported"  # "reported" | "pending" | "not_disclosed" | "unverifiable"
    source_ref: str = ""


@dataclass(frozen=True)
class CommitmentOutcome:
    """Evaluated fulfillment result for a single management commitment."""

    commitment_id: str
    fiscal_year: int
    metric: str
    status: str  # "met" | "missed" | "pending" | "unverifiable"
    target_value: float
    target_upper: float | None
    actual_value: float | None
    variance: float | None
    source_ref: str
    locator: str
    notes: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "commitment_id": self.commitment_id,
            "fiscal_year": self.fiscal_year,
            "metric": self.metric,
            "status": self.status,
            "target_value": self.target_value,
            "target_upper": self.target_upper,
            "actual_value": self.actual_value,
            "variance": self.variance,
            "source_ref": self.source_ref,
            "locator": self.locator,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class ManagementTrackRecordReport:
    """Aggregated management fulfillment track record across multi-year commitments."""

    total_commitments: int
    evaluated_count: int
    met_count: int
    missed_count: int
    pending_count: int
    unverifiable_count: int
    fulfillment_rate: float | None
    consecutive_misses: int
    outcomes: tuple[CommitmentOutcome, ...]
    warnings: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_commitments": self.total_commitments,
            "evaluated_count": self.evaluated_count,
            "met_count": self.met_count,
            "missed_count": self.missed_count,
            "pending_count": self.pending_count,
            "unverifiable_count": self.unverifiable_count,
            "fulfillment_rate": self.fulfillment_rate,
            "consecutive_misses": self.consecutive_misses,
            "outcomes": [o.to_dict() for o in self.outcomes],
            "warnings": list(self.warnings),
        }


def _check_target(
    actual: float,
    operator: str,
    target_value: float,
    target_upper: float | None,
) -> bool:
    if not math.isfinite(target_value):
        raise ValueError("target_value must be finite")
    if operator == ">=":
        return actual >= target_value
    if operator == "<=":
        return actual <= target_value
    if operator == ">":
        return actual > target_value
    if operator == "<":
        return actual < target_value
    if operator == "between":
        if target_upper is None or not math.isfinite(target_upper):
            raise ValueError("operator='between' requires finite target_upper")
        if target_upper < target_value:
            raise ValueError("operator='between' requires target_upper >= target_value")
        return target_value <= actual <= target_upper
    raise ValueError(f"Unsupported commitment operator: {operator!r}")


def _compute_variance(
    actual: float,
    operator: str,
    target_value: float,
    target_upper: float | None,
) -> float:
    if operator == "between" and target_upper is not None:
        if actual < target_value:
            return actual - target_value
        if actual > target_upper:
            return actual - target_upper
        return 0.0
    return actual - target_value


def evaluate_management_commitments(
    commitments: Sequence[ManagementCommitment],
    observations: Sequence[CommitmentObservation] = (),
) -> ManagementTrackRecordReport:
    """Evaluate management promises against actual disclosed results."""
    obs_by_id = {o.commitment_id: o for o in observations}
    ordered = sorted(commitments, key=lambda c: (c.fiscal_year, c.commitment_id))

    outcomes: list[CommitmentOutcome] = []
    met = 0
    missed = 0
    pending = 0
    unverifiable = 0
    streak_misses = 0

    for item in ordered:
        obs = obs_by_id.get(item.commitment_id)
        if obs is None or obs.status.strip().lower() == "pending":
            pending += 1
            outcomes.append(
                CommitmentOutcome(
                    commitment_id=item.commitment_id,
                    fiscal_year=item.fiscal_year,
                    metric=item.metric,
                    status="pending",
                    target_value=item.target_value,
                    target_upper=item.target_upper,
                    actual_value=None,
                    variance=None,
                    source_ref=item.source_ref,
                    locator=item.locator,
                    notes="Awaiting actual period disclosure.",
                )
            )
            continue

        if (
            obs.actual_value is None
            or not math.isfinite(obs.actual_value)
            or obs.status.strip().lower() not in {"reported", "restated", "derived"}
        ):
            unverifiable += 1
            outcomes.append(
                CommitmentOutcome(
                    commitment_id=item.commitment_id,
                    fiscal_year=item.fiscal_year,
                    metric=item.metric,
                    status="unverifiable",
                    target_value=item.target_value,
                    target_upper=item.target_upper,
                    actual_value=None,
                    variance=None,
                    source_ref=obs.source_ref or item.source_ref,
                    locator=item.locator,
                    notes=f"Actual disclosure status={obs.status!r}; cannot verify commitment.",
                )
            )
            continue

        actual = float(obs.actual_value)
        passed = _check_target(actual, item.operator, item.target_value, item.target_upper)
        variance = _compute_variance(actual, item.operator, item.target_value, item.target_upper)
        target_desc = (
            f"[{item.target_value:.4g}, {item.target_upper:.4g}]"
            if item.operator == "between" and item.target_upper is not None
            else f"{item.operator} {item.target_value:.4g}"
        )
        if passed:
            met += 1
            streak_misses = 0
            status = "met"
            note = f"Met target ({actual:.4g} vs {target_desc})."
        else:
            missed += 1
            streak_misses += 1
            status = "missed"
            note = f"Missed target ({actual:.4g} vs {target_desc})."

        outcomes.append(
            CommitmentOutcome(
                commitment_id=item.commitment_id,
                fiscal_year=item.fiscal_year,
                metric=item.metric,
                status=status,
                target_value=item.target_value,
                target_upper=item.target_upper,
                actual_value=actual,
                variance=variance,
                source_ref=obs.source_ref or item.source_ref,
                locator=item.locator,
                notes=note,
            )
        )

    evaluated = met + missed
    fulfillment_rate = (met / evaluated) if evaluated > 0 else None
    warnings: list[str] = []
    if streak_misses >= 2:
        warnings.append(
            f"Management credibility warning: {streak_misses} consecutive missed commitments."
        )
    if fulfillment_rate is not None and evaluated >= 2 and fulfillment_rate < 0.50:
        warnings.append(
            f"Low historical management fulfillment rate: {met}/{evaluated} ({fulfillment_rate:.1%})."
        )

    return ManagementTrackRecordReport(
        total_commitments=len(ordered),
        evaluated_count=evaluated,
        met_count=met,
        missed_count=missed,
        pending_count=pending,
        unverifiable_count=unverifiable,
        fulfillment_rate=fulfillment_rate,
        consecutive_misses=streak_misses,
        outcomes=tuple(outcomes),
        warnings=tuple(warnings),
    )


__all__ = [
    "CommitmentObservation",
    "CommitmentOutcome",
    "ManagementCommitment",
    "ManagementTrackRecordReport",
    "evaluate_management_commitments",
]
