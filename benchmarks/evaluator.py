"""PIT benchmark corpus evaluator and Golden Anchor CI calibration gate."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from equity_valuation_risk.core.ledger import CanonicalFinancialLedger
from equity_valuation_risk.core.pipeline import evaluate_ledger
from equity_valuation_risk.core.verdict import GateAction

DEFAULT_MANIFEST_PATH = Path(__file__).resolve().parent / "corpus_manifest.json"
SEVERE_DRAWDOWN_THRESHOLD_PCT = 50.0
CAUGHT_ACTIONS = frozenset({GateAction.REDUCE.value, GateAction.VETO.value})


def _compute_track_metrics(
    per_case_results: list[dict[str, Any]],
    track: str,
) -> dict[str, Any]:
    """Aggregate recall, lead time, drawdown truncation, and FP rates for a track."""
    black_cases = [c for c in per_case_results if c["label"] == "black"]
    cal_black = [c for c in black_cases if c["split"] == "calibration"]
    hld_black = [c for c in black_cases if c["split"] == "holdout"]
    white_cases = [c for c in per_case_results if c["label"] == "white"]

    caught_key = f"{track}_caught"
    veto_key = f"{track}_vetoed"
    lead_key = f"{track}_lead_time_quarters"
    fp_veto_key = f"{track}_false_positive_veto"
    fp_reduce_key = f"{track}_false_positive_reduce"

    def _rate(items: list[dict[str, Any]], key: str) -> float:
        if not items:
            return 0.0
        return round(sum(1 for item in items if item[key]) / len(items), 4)

    black_recall_rate = _rate(black_cases, caught_key)
    calibration_black_recall_rate = _rate(cal_black, caught_key)
    holdout_black_recall_rate = _rate(hld_black, caught_key)
    black_veto_rate = _rate(black_cases, veto_key)

    lead_times = [
        float(c[lead_key])
        for c in black_cases
        if c[lead_key] is not None
    ]
    mean_lead_time_quarters = (
        round(sum(lead_times) / len(lead_times), 4) if lead_times else 0.0
    )

    severe_black = [
        c for c in black_cases
        if abs(float(c.get("max_drawdown_pct") or 0.0)) >= SEVERE_DRAWDOWN_THRESHOLD_PCT
    ]
    left_tail_drawdown_truncation_rate = _rate(severe_black, caught_key)

    white_false_positive_veto_rate = _rate(white_cases, fp_veto_key)
    white_false_positive_reduce_rate = _rate(white_cases, fp_reduce_key)

    return {
        "black_recall_rate": black_recall_rate,
        "calibration_black_recall_rate": calibration_black_recall_rate,
        "holdout_black_recall_rate": holdout_black_recall_rate,
        "black_veto_rate": black_veto_rate,
        "mean_lead_time_quarters": mean_lead_time_quarters,
        "left_tail_drawdown_truncation_rate": left_tail_drawdown_truncation_rate,
        "white_false_positive_veto_rate": white_false_positive_veto_rate,
        "white_false_positive_reduce_rate": white_false_positive_reduce_rate,
    }


def evaluate_corpus(manifest_path: Path | None = None) -> dict[str, Any]:
    """Evaluate all PIT snapshots in the frozen Golden benchmark corpus.

    Runs ``equity_valuation_risk.core.pipeline.evaluate_ledger`` across every
    snapshot in both ``quant_only`` and ``agent_augmented`` modes (when
    ``optional_agent_facts`` is present) and returns aggregate calibration
    metrics plus per-case breakdowns.
    """
    path = Path(manifest_path) if manifest_path is not None else DEFAULT_MANIFEST_PATH
    manifest = json.loads(path.read_text(encoding="utf-8"))
    cases = manifest.get("cases", [])

    per_case_results: list[dict[str, Any]] = []

    for case in cases:
        case_id = case["case_id"]
        split = case["split"]
        label = case["label"]
        category = case["category"]
        blowup_date = case.get("blowup_date")
        max_drawdown_pct = float(case.get("max_drawdown_pct") or 0.0)

        snapshot_results: list[dict[str, Any]] = []
        for snap in case.get("snapshots", []):
            as_of = snap["as_of"]
            quarters_before = snap.get("quarters_before_blowup")
            ledger = CanonicalFinancialLedger.from_dict(snap["ledger"])
            agent_facts = snap.get("optional_agent_facts")

            quant_verdict = evaluate_ledger(
                ledger,
                qualitative_facts=None,
                decision_at=as_of,
            )
            if agent_facts:
                aug_verdict = evaluate_ledger(
                    ledger,
                    qualitative_facts=agent_facts,
                    decision_at=as_of,
                )
            else:
                aug_verdict = quant_verdict

            quant_action = quant_verdict.quant_only_gate.action.value
            aug_action = aug_verdict.augmented_gate.action.value

            snapshot_results.append(
                {
                    "as_of": as_of,
                    "quarters_before_blowup": quarters_before,
                    "has_agent_facts": bool(agent_facts),
                    "quant_only_action": quant_action,
                    "agent_augmented_action": aug_action,
                    "quant_fragility_score": quant_verdict.quant_only_gate.fragility_score,
                    "augmented_fragility_score": aug_verdict.augmented_gate.fragility_score,
                    "quant_triggered_rules": list(quant_verdict.quant_only_gate.triggered_rules),
                    "augmented_triggered_rules": list(aug_verdict.augmented_gate.triggered_rules),
                }
            )

        case_entry: dict[str, Any] = {
            "case_id": case_id,
            "split": split,
            "label": label,
            "category": category,
            "blowup_date": blowup_date,
            "max_drawdown_pct": max_drawdown_pct,
            "snapshots": snapshot_results,
        }

        if label == "black":
            pre_blowup = [
                s for s in snapshot_results
                if blowup_date is None or s["as_of"] < blowup_date
            ]
            for track, action_key in (
                ("quant_only", "quant_only_action"),
                ("agent_augmented", "agent_augmented_action"),
            ):
                caught_snaps = [s for s in pre_blowup if s[action_key] in CAUGHT_ACTIONS]
                veto_snaps = [s for s in pre_blowup if s[action_key] == GateAction.VETO.value]
                lead_quarters = [
                    float(s["quarters_before_blowup"])
                    for s in caught_snaps
                    if s["quarters_before_blowup"] is not None
                ]
                case_entry[f"{track}_caught"] = bool(caught_snaps)
                case_entry[f"{track}_vetoed"] = bool(veto_snaps)
                case_entry[f"{track}_lead_time_quarters"] = (
                    max(lead_quarters) if lead_quarters else None
                )
        else:
            for track, action_key in (
                ("quant_only", "quant_only_action"),
                ("agent_augmented", "agent_augmented_action"),
            ):
                actions = [s[action_key] for s in snapshot_results]
                case_entry[f"{track}_false_positive_veto"] = GateAction.VETO.value in actions
                case_entry[f"{track}_false_positive_reduce"] = any(
                    a in CAUGHT_ACTIONS for a in actions
                )
                case_entry[f"{track}_all_pass"] = all(
                    a == GateAction.PASS.value for a in actions
                )

        per_case_results.append(case_entry)

    quant_metrics = _compute_track_metrics(per_case_results, "quant_only")
    aug_metrics = _compute_track_metrics(per_case_results, "agent_augmented")

    additional_cases_caught = [
        c["case_id"]
        for c in per_case_results
        if c["label"] == "black"
        and c["agent_augmented_caught"]
        and not c["quant_only_caught"]
    ]
    earlier_detection_cases = [
        c["case_id"]
        for c in per_case_results
        if c["label"] == "black"
        and c["agent_augmented_lead_time_quarters"] is not None
        and (
            c["quant_only_lead_time_quarters"] is None
            or c["agent_augmented_lead_time_quarters"] > c["quant_only_lead_time_quarters"]
        )
    ]

    agent_augmented_uplift = {
        "recall_uplift": round(
            aug_metrics["black_recall_rate"] - quant_metrics["black_recall_rate"], 4
        ),
        "holdout_recall_uplift": round(
            aug_metrics["holdout_black_recall_rate"]
            - quant_metrics["holdout_black_recall_rate"],
            4,
        ),
        "veto_rate_uplift": round(
            aug_metrics["black_veto_rate"] - quant_metrics["black_veto_rate"], 4
        ),
        "lead_time_uplift_quarters": round(
            aug_metrics["mean_lead_time_quarters"]
            - quant_metrics["mean_lead_time_quarters"],
            4,
        ),
        "additional_cases_caught": additional_cases_caught,
        "earlier_detection_cases": earlier_detection_cases,
    }

    return {
        "schema_version": manifest.get("schema_version", "pit_benchmark_corpus/1.0"),
        "manifest_path": str(path),
        "case_counts": {
            "total": len(per_case_results),
            "black": sum(1 for c in per_case_results if c["label"] == "black"),
            "black_calibration": sum(
                1 for c in per_case_results if c["label"] == "black" and c["split"] == "calibration"
            ),
            "black_holdout": sum(
                1 for c in per_case_results if c["label"] == "black" and c["split"] == "holdout"
            ),
            "white": sum(1 for c in per_case_results if c["label"] == "white"),
            "white_calibration": sum(
                1 for c in per_case_results if c["label"] == "white" and c["split"] == "calibration"
            ),
            "white_holdout": sum(
                1 for c in per_case_results if c["label"] == "white" and c["split"] == "holdout"
            ),
        },
        **aug_metrics,
        "quant_only": quant_metrics,
        "agent_augmented": aug_metrics,
        "agent_augmented_uplift": agent_augmented_uplift,
        "per_case_results": per_case_results,
    }


def assert_golden_ci_thresholds(summary: dict[str, Any]) -> None:
    """Enforce Golden Anchor CI calibration thresholds against benchmark summary."""
    failures: list[str] = []

    black_recall = float(summary["black_recall_rate"])
    if black_recall < 0.80:
        failures.append(
            f"black_recall_rate={black_recall:.4f} < 0.80"
        )

    holdout_recall = float(summary["holdout_black_recall_rate"])
    if holdout_recall < 0.75:
        failures.append(
            f"holdout_black_recall_rate={holdout_recall:.4f} < 0.75"
        )

    mean_lead_time = float(summary["mean_lead_time_quarters"])
    if mean_lead_time < 1.0:
        failures.append(
            f"mean_lead_time_quarters={mean_lead_time:.4f} < 1.0"
        )

    white_fp_veto = float(summary["white_false_positive_veto_rate"])
    if white_fp_veto != 0.0:
        failures.append(
            f"white_false_positive_veto_rate={white_fp_veto:.4f} != 0.0"
        )

    if failures:
        raise AssertionError(
            "Golden Anchor CI calibration gate failed: " + "; ".join(failures)
        )
