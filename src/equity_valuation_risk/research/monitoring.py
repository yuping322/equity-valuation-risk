"""Deterministic investment thesis monitoring, falsification, and lifecycle state machine."""

from __future__ import annotations

from equity_valuation_risk.common.numerics import period_sort_key

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Any

from equity_valuation_risk.common.numerics import atomic_write_json, finite_float, norm_ymd, safe_int


def _require_finite_threshold(val: Any, field_name: str) -> float:
    parsed = finite_float(val)
    if parsed is None:
        raise ValueError(f"Invalid non-finite {field_name}: {val!r}")
    return parsed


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
            threshold=_require_finite_threshold(payload["threshold"], "threshold"),
            consecutive_periods_required=safe_int(payload.get("consecutive_periods_required"), 2),
            warning_threshold=(
                _require_finite_threshold(payload["warning_threshold"], "warning_threshold")
                if payload.get("warning_threshold") is not None
                else None
            ),
            upper_bound=(
                _require_finite_threshold(payload["upper_bound"], "upper_bound")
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
    decisions: tuple[dict[str, Any], ...] = ()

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
            "decisions": [dict(entry) for entry in self.decisions],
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
            decisions=tuple(dict(entry) for entry in payload.get("decisions", ())),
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
    atomic_write_json(target_path, record.to_dict(), sanitize_non_finite=False)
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


def extract_period_metric(
    period: Mapping[str, Any],
    prev_period: Mapping[str, Any] | None,
    metric: str,
) -> float | None:
    """Extract a direct or derived finite metric from a financial period dict."""
    m = str(metric or "").strip().lower()
    if not m:
        return None
    direct = finite_float(period.get(m))
    if direct is not None:
        return direct

    rev = finite_float(period.get("revenue"))
    op = finite_float(period.get("operating_profit"))
    if op is None:
        op = finite_float(period.get("ebit"))
    ni = finite_float(period.get("net_profit_parent"))
    if ni is None:
        ni = finite_float(period.get("net_income"))
    ocf = finite_float(period.get("ocf"))
    if ocf is None:
        ocf = finite_float(period.get("operating_cash_flow"))
    gp = finite_float(period.get("gross_profit"))
    if gp is None and rev is not None:
        cor = finite_float(period.get("cost_of_revenue"))
        if cor is not None:
            gp = rev - cor
    eq = finite_float(period.get("parent_equity"))
    if eq is None:
        eq = finite_float(period.get("total_equity"))
    ta = finite_float(period.get("total_assets"))
    tl = finite_float(period.get("total_liabilities"))
    capex = finite_float(period.get("capex"))

    if m == "gross_margin" and gp is not None and rev is not None and rev > 0:
        return gp / rev
    if m in ("operating_margin", "ebit_margin") and op is not None and rev is not None and rev > 0:
        return op / rev
    if m == "net_margin" and ni is not None and rev is not None and rev > 0:
        return ni / rev
    if m == "ocf_to_ni" and ocf is not None and ni is not None and ni > 0:
        return ocf / ni
    if m == "roe" and ni is not None and eq is not None and eq > 0:
        return ni / eq
    if m == "debt_to_assets" and tl is not None and ta is not None and ta > 0:
        return tl / ta
    if m == "capex_to_revenue" and capex is not None and rev is not None and rev > 0:
        return abs(capex) / rev
    if m == "fcf" and ocf is not None and capex is not None:
        return ocf - abs(capex)
    if m == "revenue_yoy" and prev_period is not None and rev is not None:
        prev_rev = finite_float(prev_period.get("revenue"))
        if prev_rev is not None and prev_rev > 0:
            return (rev - prev_rev) / prev_rev
    return None


def _normalize_period_basis(period: Mapping[str, Any]) -> str:
    rp = str(period.get("report_period") or "")
    pt_raw = str(period.get("period_type") or "").strip().upper()
    if pt_raw in ("FY", "ANNUAL", "YEAR", "FULL_YEAR", "12M") or (
        pt_raw == "" and rp.endswith("12-31")
    ):
        return "FY"
    if pt_raw in ("H1", "HY", "SEMI_ANNUAL", "SEMI-ANNUAL"):
        return "H1"
    if pt_raw in ("Q1", "Q2", "Q3", "Q4", "SQ", "TTM", "LTM"):
        return "TTM" if pt_raw == "LTM" else pt_raw
    if pt_raw in ("9M",):
        return "Q3"
    return pt_raw or "Q"


def extract_observations_from_ledger(
    record: ThesisRecord,
    ledger: Mapping[str, Any],
    *,
    as_of_date: str,
) -> dict[str, list[IndicatorObservation]]:
    """Build strictly PIT-filtered IndicatorObservation lists per indicator from a ledger."""
    eff_cut = norm_ymd(as_of_date) if as_of_date else ""
    raw_periods: list[dict[str, Any]] = []
    for p in ledger.get("periods") or ():
        if not isinstance(p, Mapping):
            continue
        pub_raw = str(p.get("known_at") or p.get("published_date") or "").strip()
        if eff_cut:
            if not pub_raw:
                # Without disclosure metadata, fall back conservatively to report_period <= eff_cut
                rp_cut = norm_ymd(str(p.get("report_period") or ""))
                if not rp_cut or rp_cut > eff_cut:
                    continue
            else:
                pub_cut = norm_ymd(pub_raw)
                if not pub_cut or pub_cut > eff_cut:
                    continue
        raw_periods.append(dict(p))

    periods = sorted(raw_periods, key=lambda x: period_sort_key(x.get("report_period")))
    obs_by_id: dict[str, list[IndicatorObservation]] = {}
    for ind in record.indicators:
        req_basis = ind.period_basis.strip().upper()
        ind_obs: list[IndicatorObservation] = []
        seen_by_year_basis: dict[tuple[int, str], dict[str, Any]] = {}
        for p in periods:
            rp = str(p.get("report_period") or "")
            p_basis = _normalize_period_basis(p)
            if req_basis == "FY" and p_basis != "FY":
                continue
            yr = int(rp[:4]) if len(rp) >= 4 and rp[:4].isdigit() else None
            prev_yoy = seen_by_year_basis.get((yr - 1, p_basis)) if yr is not None else None
            val = extract_period_metric(p, prev_yoy, ind.metric)
            ind_obs.append(
                IndicatorObservation(
                    period_end=rp,
                    period_basis=p_basis,
                    value=val,
                    status="reported" if val is not None else "missing",
                )
            )
            if yr is not None:
                seen_by_year_basis[(yr, p_basis)] = p
        obs_by_id[ind.indicator_id] = ind_obs
    return obs_by_id


def evaluate_thesis_against_ledger(
    record: ThesisRecord,
    ledger: Mapping[str, Any],
    *,
    as_of_date: str,
    kill_switch_action: str = "PASS",
    quarterly_drift_high_count: int = 0,
) -> dict[str, Any]:
    """Extract PIT observations from a ledger and evaluate the thesis lifecycle state."""
    obs_by_id = extract_observations_from_ledger(record, ledger, as_of_date=as_of_date)
    return review_thesis_state(
        record,
        obs_by_id,
        kill_switch_action=kill_switch_action,
        quarterly_drift_high_count=quarterly_drift_high_count,
        as_of_date=as_of_date,
    )


_VALID_DECISION_ACTIONS = frozenset({"maintain", "revise", "falsified", "expired"})


def record_thesis_decision(
    record: ThesisRecord,
    *,
    action: str,
    rationale: str,
    decided_by: str = "researcher",
    decided_at: str = "",
    new_claim: str | None = None,
    new_expires_at: str | None = None,
    catalyst_id: str | None = None,
    catalyst_status: str | None = None,
    catalyst_evidence: str = "",
) -> ThesisRecord:
    """Append an immutable human thesis decision without overwriting prior history."""
    eff_action = str(action or "").strip().lower()
    if eff_action not in _VALID_DECISION_ACTIONS:
        raise ValueError(
            f"Unsupported thesis decision action {action!r}; "
            f"expected one of {sorted(_VALID_DECISION_ACTIONS)}"
        )
    eff_rationale = str(rationale or "").strip()
    if not eff_rationale:
        raise ValueError("Thesis decision rationale cannot be empty.")

    eff_decided_at = str(decided_at or "").strip()
    prev_state = record.lifecycle_state
    prev_version = record.version
    prev_claim = record.claim
    updated_claim = record.claim
    updated_expires = record.expires_at

    if eff_action == "maintain":
        new_state = ThesisLifecycleState.ON_TRACK
        new_version = prev_version
    elif eff_action == "revise":
        new_state = ThesisLifecycleState.ON_TRACK
        new_version = prev_version + 1
        if new_claim is not None and str(new_claim).strip():
            updated_claim = str(new_claim).strip()
        if new_expires_at is not None and str(new_expires_at).strip():
            updated_expires = str(new_expires_at).strip()
    else:  # falsified | expired
        new_state = ThesisLifecycleState.FALSIFIED_DOWNGRADE
        new_version = prev_version + 1

    updated_catalysts = list(record.catalysts)
    updated_cat_info: dict[str, str] | None = None
    if catalyst_id is not None and str(catalyst_id).strip():
        target_cid = str(catalyst_id).strip()
        if catalyst_status is None or not str(catalyst_status).strip():
            raise ValueError("catalyst_status is required when catalyst_id is provided.")
        new_cat_status = CatalystStatus(str(catalyst_status).strip().upper())
        found_idx: int | None = None
        for idx, cat in enumerate(updated_catalysts):
            if cat.catalyst_id == target_cid:
                found_idx = idx
                break
        if found_idx is None:
            raise KeyError(f"Unknown catalyst_id {target_cid!r} in thesis {record.thesis_id!r}")
        orig_cat = updated_catalysts[found_idx]
        updated_catalysts[found_idx] = replace(
            orig_cat,
            status=new_cat_status,
            observed_date=eff_decided_at or orig_cat.observed_date,
            evidence=catalyst_evidence or orig_cat.evidence,
        )
        updated_cat_info = {
            "catalyst_id": target_cid,
            "previous_status": orig_cat.status.value,
            "new_status": new_cat_status.value,
        }

    decision_entry: dict[str, Any] = {
        "decision_index": len(record.decisions) + 1,
        "decided_at": eff_decided_at,
        "decided_by": str(decided_by or "researcher").strip(),
        "action": eff_action,
        "rationale": eff_rationale,
        "previous_state": prev_state.value,
        "new_state": new_state.value,
        "previous_version": prev_version,
        "new_version": new_version,
        "previous_claim": prev_claim,
        "new_claim": updated_claim,
    }
    if updated_cat_info is not None:
        decision_entry["catalyst_update"] = updated_cat_info

    return replace(
        record,
        claim=updated_claim,
        expires_at=updated_expires,
        version=new_version,
        lifecycle_state=new_state,
        catalysts=tuple(updated_catalysts),
        decisions=(*record.decisions, decision_entry),
    )


__all__ = [
    "CatalystCheckpoint",
    "CatalystStatus",
    "IndicatorObservation",
    "ObservationOutcome",
    "ThesisEvaluationResult",
    "ThesisIndicator",
    "ThesisLifecycleState",
    "ThesisRecord",
    "evaluate_thesis_against_ledger",
    "evaluate_thesis_indicator",
    "extract_observations_from_ledger",
    "extract_period_metric",
    "load_thesis_ledger",
    "record_thesis_decision",
    "review_thesis_state",
    "save_thesis_ledger",
]
