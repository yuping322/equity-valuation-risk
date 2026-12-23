"""Deterministic investment thesis monitoring, falsification, and lifecycle state machine."""

from __future__ import annotations

from equity_valuation_risk.common.numerics import norm_ymd, safe_int

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Any


class ObservationOutcome(str, Enum):
    """Automatic observation state (strictly separated from human thesis confirmation)."""

    PASS = "pass"
    DEVIATED_ONCE = "deviated_once"
    FORCED_REVIEW = "forced_review"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"


class ThesisLifecycleState(str, Enum):
    """4-state thesis lifecycle state machine."""

    STRENGTHENED = "STRENGTHENED"
    ON_TRACK = "ON_TRACK"
    NEEDS_INVESTIGATION = "NEEDS_INVESTIGATION"
    FALSIFIED_DOWNGRADE = "FALSIFIED_DOWNGRADE"


class CatalystStatus(str, Enum):
    """Status of a tracked catalyst checkpoint attached to an investment thesis."""

    PENDING = "PENDING"
    MATERIALIZED = "MATERIALIZED"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"


@dataclass(frozen=True)
class CatalystCheckpoint:
    """Discrete time-bound catalyst checkpoint linked to a thesis."""

    catalyst_id: str
    description: str
    expected_by: str
    status: CatalystStatus = CatalystStatus.PENDING
    observed_date: str | None = None
    evidence: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "catalyst_id": self.catalyst_id,
            "description": self.description,
            "expected_by": self.expected_by,
            "status": self.status.value,
            "observed_date": self.observed_date,
            "evidence": self.evidence,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> CatalystCheckpoint:
        raw_status = payload.get("status", CatalystStatus.PENDING.value)
        status = (
            raw_status
            if isinstance(raw_status, CatalystStatus)
            else CatalystStatus(str(raw_status))
        )
        return cls(
            catalyst_id=str(payload["catalyst_id"]),
            description=str(payload["description"]),
            expected_by=str(payload["expected_by"]),
            status=status,
            observed_date=(
                str(payload["observed_date"])
                if payload.get("observed_date") is not None
                else None
            ),
            evidence=str(payload.get("evidence", "")),
        )


@dataclass(frozen=True)
class ThesisIndicator:
    """Single falsifiable quantitative indicator attached to an investment thesis."""

    indicator_id: str
    metric: str
    period_basis: str  # e.g. "FY", "TTM", "SQ"
    operator: str  # "<=", "<", ">=", ">", "==", "!="
    threshold: float
    consecutive_periods_required: int = 2
    warning_threshold: float | None = None
    upper_bound: float | None = None
    is_hard_falsifier: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "indicator_id": self.indicator_id,
            "metric": self.metric,
            "period_basis": self.period_basis,
            "operator": self.operator,
            "threshold": self.threshold,
            "consecutive_periods_required": self.consecutive_periods_required,
            "warning_threshold": self.warning_threshold,
            "upper_bound": self.upper_bound,
            "is_hard_falsifier": self.is_hard_falsifier,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> ThesisIndicator:
        return cls(
            indicator_id=str(payload["indicator_id"]),
            metric=str(payload["metric"]),
            period_basis=str(payload["period_basis"]),
            operator=str(payload["operator"]),
            threshold=float(payload["threshold"]),
            consecutive_periods_required=safe_int(payload.get("consecutive_periods_required"), 2),
            warning_threshold=(
                float(payload["warning_threshold"])
                if payload.get("warning_threshold") is not None
                else None
            ),
            upper_bound=(
                float(payload["upper_bound"])
                if payload.get("upper_bound") is not None
                else None
            ),
            is_hard_falsifier=bool(payload.get("is_hard_falsifier", True)),
        )


@dataclass(frozen=True)
class IndicatorObservation:
    """Observed metric point for evaluating a ThesisIndicator."""

    period_end: str
    period_basis: str
    value: float | None
    status: str = "reported"


@dataclass(frozen=True)
class ThesisRecord:
    """Versioned subjective investment thesis metadata and persistent lifecycle ledger."""

    thesis_id: str
    instrument_id: str
    claim: str
    owner: str
    expires_at: str
    version: int = 1
    indicators: tuple[ThesisIndicator, ...] = ()
    lifecycle_state: ThesisLifecycleState = ThesisLifecycleState.ON_TRACK
    catalysts: tuple[CatalystCheckpoint, ...] = ()
    review_history: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "thesis_id": self.thesis_id,
            "instrument_id": self.instrument_id,
            "claim": self.claim,
            "owner": self.owner,
            "expires_at": self.expires_at,
            "version": self.version,
            "lifecycle_state": self.lifecycle_state.value,
            "indicators": [ind.to_dict() for ind in self.indicators],
            "catalysts": [cat.to_dict() for cat in self.catalysts],
            "review_history": [dict(entry) for entry in self.review_history],
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> ThesisRecord:
        raw_state = payload.get("lifecycle_state", ThesisLifecycleState.ON_TRACK.value)
        lifecycle_state = (
            raw_state
            if isinstance(raw_state, ThesisLifecycleState)
            else ThesisLifecycleState(str(raw_state))
        )
        return cls(
            thesis_id=str(payload["thesis_id"]),
            instrument_id=str(payload["instrument_id"]),
            claim=str(payload["claim"]),
            owner=str(payload["owner"]),
            expires_at=str(payload["expires_at"]),
            version=safe_int(payload.get("version"), 1),
            indicators=tuple(
                ThesisIndicator.from_dict(ind) for ind in payload.get("indicators", ())
            ),
            lifecycle_state=lifecycle_state,
            catalysts=tuple(
                CatalystCheckpoint.from_dict(cat) for cat in payload.get("catalysts", ())
            ),
            review_history=tuple(dict(entry) for entry in payload.get("review_history", ())),
        )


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


def _is_valid_reported_observation(obs: IndicatorObservation) -> bool:
    return (
        obs.value is not None
        and math.isfinite(obs.value)
        and obs.status.strip().lower() in {"reported", "restated", "derived"}
    )


def evaluate_thesis_indicator(
    indicator: ThesisIndicator,
    observations: Sequence[IndicatorObservation],
) -> ThesisEvaluationResult:
    """Evaluate a thesis indicator strictly matching period_basis (e.g., H1 never counts as FY)."""
    required_basis = indicator.period_basis.strip().upper()
    ordered = sorted(observations, key=lambda o: o.period_end)

    matched_by_period: dict[str, IndicatorObservation] = {}
    ignored: list[str] = []
    for obs in ordered:
        if obs.period_basis.strip().upper() != required_basis:
            ignored.append(f"{obs.period_end}:{obs.period_basis}")
            continue
        matched_by_period[obs.period_end] = obs
    matched = [matched_by_period[k] for k in sorted(matched_by_period)]

    if not matched:
        return ThesisEvaluationResult(
            indicator_id=indicator.indicator_id,
            outcome=ObservationOutcome.INSUFFICIENT_EVIDENCE,
            consecutive_deviations=0,
            evaluated_periods=(),
            ignored_mismatched_periods=tuple(ignored),
            notes=f"No observations matching required period_basis={required_basis}.",
        )

    latest = matched[-1]
    if not _is_valid_reported_observation(latest):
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
        if not _is_valid_reported_observation(obs):
            streak = 0
            continue
        assert obs.value is not None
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


def save_thesis_ledger(case_dir: str | Path, record: ThesisRecord) -> Path:
    """Persist ThesisRecord to <case_dir>/integrated/thesis_ledger.json (RFC-8259 allow_nan=False)."""
    target_path = Path(case_dir) / "integrated" / "thesis_ledger.json"
    target_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(record.to_dict(), indent=2, ensure_ascii=False, allow_nan=False)
    target_path.write_text(serialized + "\n", encoding="utf-8")
    return target_path


def load_thesis_ledger(case_dir: str | Path) -> ThesisRecord:
    """Load ThesisRecord from <case_dir>/integrated/thesis_ledger.json."""
    target_path = Path(case_dir) / "integrated" / "thesis_ledger.json"
    payload = json.loads(target_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise TypeError(f"Expected JSON object in {target_path}")
    return ThesisRecord.from_dict(payload)


def _select_observations_for_indicator(
    indicator: ThesisIndicator,
    new_observations: Mapping[str, Sequence[IndicatorObservation]] | Sequence[IndicatorObservation],
) -> Sequence[IndicatorObservation]:
    if isinstance(new_observations, Mapping):
        if indicator.indicator_id in new_observations:
            return new_observations[indicator.indicator_id]
        if indicator.metric in new_observations:
            return new_observations[indicator.metric]
        return ()
    return new_observations


def _latest_valid_matching_value(
    indicator: ThesisIndicator,
    observations: Sequence[IndicatorObservation],
) -> float | None:
    required_basis = indicator.period_basis.strip().upper()
    matched = [
        obs
        for obs in sorted(observations, key=lambda o: o.period_end)
        if obs.period_basis.strip().upper() == required_basis
    ]
    if not matched:
        return None
    latest = matched[-1]
    if not _is_valid_reported_observation(latest):
        return None
    return latest.value


def _beats_upper_bound(indicator: ThesisIndicator, value: float) -> bool:
    if indicator.upper_bound is None:
        return False
    if indicator.operator in {">=", ">"}:
        return _passes(value, indicator.operator, indicator.upper_bound)
    if indicator.operator in {"<=", "<"}:
        if indicator.upper_bound < indicator.threshold:
            return _passes(value, indicator.operator, indicator.upper_bound)
        return value > indicator.upper_bound
    return value > indicator.upper_bound


def review_thesis_state(
    record: ThesisRecord,
    new_observations: Mapping[str, Sequence[IndicatorObservation]] | Sequence[IndicatorObservation],
    *,
    kill_switch_action: str = "PASS",
    quarterly_drift_high_count: int = 0,
    as_of_date: str = "",
) -> dict[str, Any]:
    """Run the 4-state thesis lifecycle transition machine and append to review_history."""
    action_norm = str(kill_switch_action or "PASS").strip().upper()
    drift_count = int(quarterly_drift_high_count)

    indicator_results: list[ThesisEvaluationResult] = []
    falsified_triggers: list[str] = []
    investigation_triggers: list[str] = []
    strengthened_triggers: list[str] = []

    if action_norm == "VETO":
        falsified_triggers.append("kill_switch_action=VETO")

    for indicator in record.indicators:
        obs = _select_observations_for_indicator(indicator, new_observations)
        eval_res = evaluate_thesis_indicator(indicator, obs)
        indicator_results.append(eval_res)

        if eval_res.outcome is ObservationOutcome.FORCED_REVIEW:
            if indicator.is_hard_falsifier:
                falsified_triggers.append(
                    f"hard_indicator_falsified:{indicator.indicator_id}"
                )
            else:
                investigation_triggers.append(
                    f"soft_indicator_forced_review:{indicator.indicator_id}"
                )
        elif eval_res.outcome is ObservationOutcome.DEVIATED_ONCE:
            investigation_triggers.append(
                f"indicator_deviated_once:{indicator.indicator_id}"
            )

        latest_val = _latest_valid_matching_value(indicator, obs)
        if latest_val is not None:
            if indicator.warning_threshold is not None and not _passes(
                latest_val, indicator.operator, indicator.warning_threshold
            ):
                investigation_triggers.append(
                    f"warning_breach:{indicator.indicator_id}"
                )
            if _beats_upper_bound(indicator, latest_val):
                strengthened_triggers.append(
                    f"beat_upper_bound:{indicator.indicator_id}"
                )

    if drift_count > 0:
        investigation_triggers.append(f"quarterly_drift_high_count={drift_count}")

    updated_catalysts: list[CatalystCheckpoint] = []
    expired_catalysts: list[str] = []
    materialized_catalysts: list[str] = []
    for cat in record.catalysts:
        if cat.status is CatalystStatus.EXPIRED:
            expired_catalysts.append(cat.catalyst_id)
            updated_catalysts.append(cat)
        elif (
            cat.status is CatalystStatus.PENDING
            and as_of_date
            and cat.expected_by
            and norm_ymd(as_of_date) > norm_ymd(cat.expected_by) > ""
        ):
            expired_catalysts.append(cat.catalyst_id)
            updated_catalysts.append(replace(cat, status=CatalystStatus.EXPIRED))
        elif cat.status is CatalystStatus.MATERIALIZED:
            materialized_catalysts.append(cat.catalyst_id)
            updated_catalysts.append(cat)
        else:
            updated_catalysts.append(cat)

    for cat_id in expired_catalysts:
        investigation_triggers.append(f"expired_catalyst:{cat_id}")
    for cat_id in materialized_catalysts:
        strengthened_triggers.append(f"materialized_catalyst:{cat_id}")

    if falsified_triggers:
        new_state = ThesisLifecycleState.FALSIFIED_DOWNGRADE
        active_triggers = falsified_triggers
    elif investigation_triggers:
        new_state = ThesisLifecycleState.NEEDS_INVESTIGATION
        active_triggers = investigation_triggers
    elif strengthened_triggers:
        new_state = ThesisLifecycleState.STRENGTHENED
        active_triggers = strengthened_triggers
    elif record.lifecycle_state is ThesisLifecycleState.FALSIFIED_DOWNGRADE and not new_observations:
        new_state = ThesisLifecycleState.FALSIFIED_DOWNGRADE
        active_triggers = ["retained_falsified_downgrade:no_new_observations"]
    else:
        new_state = ThesisLifecycleState.ON_TRACK
        active_triggers = ["on_track"]

    review_entry: dict[str, Any] = {
        "review_index": len(record.review_history) + 1,
        "as_of_date": as_of_date,
        "previous_state": record.lifecycle_state.value,
        "new_state": new_state.value,
        "kill_switch_action": action_norm,
        "quarterly_drift_high_count": drift_count,
        "triggers": list(active_triggers),
        "indicator_results": [res.to_dict() for res in indicator_results],
        "expired_catalysts": expired_catalysts,
        "materialized_catalysts": materialized_catalysts,
    }

    updated_history = (*record.review_history, review_entry)
    updated_record = replace(
        record,
        lifecycle_state=new_state,
        catalysts=tuple(updated_catalysts),
        review_history=updated_history,
    )

    return {
        "thesis_id": record.thesis_id,
        "instrument_id": record.instrument_id,
        "as_of_date": as_of_date,
        "previous_state": record.lifecycle_state.value,
        "new_state": new_state.value,
        "lifecycle_state": new_state,
        "triggers": list(active_triggers),
        "indicator_results": [res.to_dict() for res in indicator_results],
        "expired_catalysts": expired_catalysts,
        "materialized_catalysts": materialized_catalysts,
        "review_entry": review_entry,
        "review_history": list(updated_history),
        "updated_record": updated_record,
    }


__all__ = [
    "CatalystCheckpoint",
    "CatalystStatus",
    "IndicatorObservation",
    "ObservationOutcome",
    "ThesisEvaluationResult",
    "ThesisIndicator",
    "ThesisLifecycleState",
    "ThesisRecord",
    "evaluate_thesis_indicator",
    "load_thesis_ledger",
    "review_thesis_state",
    "save_thesis_ledger",
]
