"""Deterministic investment thesis monitoring and falsification state machine."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Any


class ObservationOutcome(str, Enum):
    """Automatic observation state (strictly separated from human thesis confirmation)."""

    PASS = "pass"
    DEVIATED_ONCE = "deviated_once"
    FORCED_REVIEW = "forced_review"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"


@dataclass(frozen=True)
class ThesisIndicator:
    """Single falsifiable quantitative indicator attached to an investment thesis."""

    indicator_id: str
    metric: str
    period_basis: str  # e.g. "FY", "TTM", "SQ"
    operator: str  # "<=", "<", ">=", ">", "==", "!="
    threshold: float
    consecutive_periods_required: int = 2


@dataclass(frozen=True)
class IndicatorObservation:
    """Observed metric point for evaluating a ThesisIndicator."""

    period_end: str
    period_basis: str
    value: float | None
    status: str = "reported"


@dataclass(frozen=True)
class ThesisRecord:
    """Versioned subjective investment thesis metadata."""

    thesis_id: str
    instrument_id: str
    claim: str
    owner: str
    expires_at: str
    version: int = 1
    indicators: tuple[ThesisIndicator, ...] = ()


@dataclass(frozen=True)
class ThesisEvaluationResult:
    """Evaluation output separating automatic observation from human confirmation."""

    indicator_id: str
    outcome: ObservationOutcome
    consecutive_deviations: int
    evaluated_periods: tuple[str, ...]
    ignored_mismatched_periods: tuple[str, ...]
    human_status: str = "pending_review"
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "indicator_id": self.indicator_id,
            "outcome": self.outcome.value,
            "consecutive_deviations": self.consecutive_deviations,
            "evaluated_periods": list(self.evaluated_periods),
            "ignored_mismatched_periods": list(self.ignored_mismatched_periods),
            "human_status": self.human_status,
            "notes": self.notes,
        }


def _passes(value: float, operator: str, threshold: float) -> bool:
    if operator == "<=":
        return value <= threshold
    if operator == "<":
        return value < threshold
    if operator == ">=":
        return value >= threshold
    if operator == ">":
        return value > threshold
    if operator == "==":
        return value == threshold
    if operator == "!=":
        return value != threshold
    raise ValueError(f"Unsupported operator {operator!r}")


def evaluate_thesis_indicator(
    indicator: ThesisIndicator,
    observations: Sequence[IndicatorObservation],
) -> ThesisEvaluationResult:
    """Evaluate a thesis indicator strictly matching period_basis (e.g., H1 never counts as FY)."""
    required_basis = indicator.period_basis.strip().upper()
    ordered = sorted(observations, key=lambda o: o.period_end)

    matched: list[IndicatorObservation] = []
    ignored: list[str] = []
    for obs in ordered:
        if obs.period_basis.strip().upper() != required_basis:
            ignored.append(f"{obs.period_end}:{obs.period_basis}")
            continue
        matched.append(obs)

    if not matched:
        return ThesisEvaluationResult(
            indicator_id=indicator.indicator_id,
            outcome=ObservationOutcome.INSUFFICIENT_EVIDENCE,
            consecutive_deviations=0,
            evaluated_periods=(),
            ignored_mismatched_periods=tuple(ignored),
            notes=f"No observations matching required period_basis={required_basis}.",
        )

    import math

    latest = matched[-1]
    if (
        latest.value is None
        or not math.isfinite(latest.value)
        or latest.status.strip().lower() not in {"reported", "restated", "derived"}
    ):
        return ThesisEvaluationResult(
            indicator_id=indicator.indicator_id,
            outcome=ObservationOutcome.INSUFFICIENT_EVIDENCE,
            consecutive_deviations=0,
            evaluated_periods=tuple(o.period_end for o in matched),
            ignored_mismatched_periods=tuple(ignored),
            notes=f"Latest matching period {latest.period_end} has missing/non-reported value.",
        )

    streak = 0
    for obs in matched:
        if (
            obs.value is None
            or not math.isfinite(obs.value)
            or obs.status.strip().lower() not in {"reported", "restated", "derived"}
        ):
            streak = 0
            continue
        if _passes(obs.value, indicator.operator, indicator.threshold):
            streak = 0
        else:
            streak += 1

    if streak == 0:
        outcome = ObservationOutcome.PASS
    elif streak >= indicator.consecutive_periods_required:
        outcome = ObservationOutcome.FORCED_REVIEW
    else:
        outcome = ObservationOutcome.DEVIATED_ONCE

    return ThesisEvaluationResult(
        indicator_id=indicator.indicator_id,
        outcome=outcome,
        consecutive_deviations=streak,
        evaluated_periods=tuple(o.period_end for o in matched),
        ignored_mismatched_periods=tuple(ignored),
        human_status="pending_review",
        notes=(
            f"Consecutive deviations={streak}/{indicator.consecutive_periods_required} "
            f"on basis={required_basis}."
        ),
    )


__all__ = [
    "IndicatorObservation",
    "ObservationOutcome",
    "ThesisEvaluationResult",
    "ThesisIndicator",
    "ThesisRecord",
    "evaluate_thesis_indicator",
]
