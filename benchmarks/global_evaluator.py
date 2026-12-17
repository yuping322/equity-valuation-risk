"""Global (CN/HK/US) PIT Blowup & Landmark-White Forensics Benchmark Evaluator."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from equity_valuation_risk.core.ledger import CanonicalFinancialLedger
from equity_valuation_risk.core.pipeline import evaluate_ledger
from equity_valuation_risk.core.verdict import GateAction

DEFAULT_GLOBAL_CORPUS_PATH = (
    Path(__file__).resolve().parent / "global_blowup_corpus.json"
)
CAUGHT_ACTIONS = frozenset({GateAction.REDUCE.value, GateAction.VETO.value})

LANDMARK_WHITE_SYMBOLS = frozenset(
    {"ICE", "ADBE", "CRM", "SHEL", "DHI", "300750", "600690", "605499"}
)

KillSwitchHook = Callable[[CanonicalFinancialLedger, dict[str, Any] | None, str], str]


def _rate(hits: int, total: int) -> float:
    if total <= 0:
        return 0.0
    return round(hits / total, 4)


def evaluate_global_corpus(
    corpus_path: Path | None = None,
    *,
    kill_switch_hook: KillSwitchHook | None = None,
) -> dict[str, Any]:
    """Evaluate all CN/HK/US PIT snapshots in the global blowup benchmark corpus."""
    path = Path(corpus_path) if corpus_path is not None else DEFAULT_GLOBAL_CORPUS_PATH
    manifest = json.loads(path.read_text(encoding="utf-8"))
    cases = manifest.get("cases", [])

    per_case_results: list[dict[str, Any]] = []
    for case in cases:
        case_id = case["case_id"]
        market = case["market"]
        split = case["split"]
        label = case["label"]
        category = case["category"]
        is_landmark_white = bool(case.get("is_landmark_white", False))
        blowup_date = case.get("blowup_date")

        snap_results: list[dict[str, Any]] = []
        for snap in case.get("snapshots", []):
            as_of = snap["as_of"]
            q_before = snap.get("quarters_before_blowup")
            ledger = CanonicalFinancialLedger.from_dict(snap["ledger"])
            agent_facts = snap.get("optional_agent_facts")

            verdict = evaluate_ledger(
                ledger,
                qualitative_facts=agent_facts,
                decision_at=as_of,
            )
            action = verdict.augmented_gate.action.value
            triggered = list(verdict.augmented_gate.triggered_rules)
            fragility = verdict.augmented_gate.fragility_score

            if kill_switch_hook is not None:
                hook_action = kill_switch_hook(ledger, agent_facts, as_of)
                if hook_action == GateAction.VETO.value:
                    action = GateAction.VETO.value
                elif (
                    hook_action == GateAction.REDUCE.value
                    and action == GateAction.PASS.value
                ):
                    action = GateAction.REDUCE.value

            snap_results.append(
                {
                    "as_of": as_of,
                    "quarters_before_blowup": q_before,
                    "action": action,
                    "fragility_score": fragility,
                    "triggered_rules": triggered,
                }
            )

        entry: dict[str, Any] = {
            "case_id": case_id,
            "symbol": case["snapshots"][0]["ledger"]["symbol"],
            "market": market,
            "split": split,
            "label": label,
            "category": category,
            "is_landmark_white": is_landmark_white,
            "blowup_date": blowup_date,
            "snapshots": snap_results,
        }

        if label == "black":
            t4 = [s for s in snap_results if s["quarters_before_blowup"] == 4]
            t2_t1 = [
                s for s in snap_results if s["quarters_before_blowup"] in (1, 2)
            ]
            entry["caught_t4q"] = any(s["action"] in CAUGHT_ACTIONS for s in t4)
            entry["caught_t2q_or_t1q"] = any(
                s["action"] in CAUGHT_ACTIONS for s in t2_t1
            )
            entry["caught_any"] = any(
                s["action"] in CAUGHT_ACTIONS for s in snap_results
            )
            entry["vetoed_any"] = any(
                s["action"] == GateAction.VETO.value for s in snap_results
            )
        else:
            actions = [s["action"] for s in snap_results]
            entry["false_positive_veto"] = GateAction.VETO.value in actions
            entry["false_positive_reduce"] = any(a in CAUGHT_ACTIONS for a in actions)

        per_case_results.append(entry)

    blacks = [c for c in per_case_results if c["label"] == "black"]
    whites = [c for c in per_case_results if c["label"] == "white"]
    landmark_whites = [c for c in whites if c["is_landmark_white"]]

    recall_t1_t2 = _rate(sum(1 for c in blacks if c["caught_t2q_or_t1q"]), len(blacks))
    recall_t4 = _rate(sum(1 for c in blacks if c["caught_t4q"]), len(blacks))
    white_veto_fpr = _rate(
        sum(1 for c in whites if c["false_positive_veto"]), len(whites)
    )
    landmark_veto_cases = [
        c["case_id"] for c in landmark_whites if c["false_positive_veto"]
    ]

    by_market: dict[str, dict[str, float]] = {}
    for m in ("CN", "HK", "US"):
        mb = [c for c in blacks if c["market"] == m]
        mw = [c for c in whites if c["market"] == m]
        by_market[m] = {
            "black_recall_t1_t2": _rate(
                sum(1 for c in mb if c["caught_t2q_or_t1q"]), len(mb)
            ),
            "black_recall_t4": _rate(sum(1 for c in mb if c["caught_t4q"]), len(mb)),
            "white_hard_veto_fpr": _rate(
                sum(1 for c in mw if c["false_positive_veto"]), len(mw)
            ),
        }

    return {
        "schema_version": manifest.get(
            "schema_version", "global_pit_blowup_corpus/3.1"
        ),
        "corpus_path": str(path),
        "counts": {
            "total": len(per_case_results),
            "black": len(blacks),
            "white": len(whites),
            "landmark_white": len(landmark_whites),
        },
        "black_recall_t1_t2": recall_t1_t2,
        "black_recall_t4": recall_t4,
        "white_hard_veto_fpr": white_veto_fpr,
        "landmark_white_veto_count": len(landmark_veto_cases),
        "landmark_white_veto_cases": landmark_veto_cases,
        "by_market": by_market,
        "per_case_results": per_case_results,
    }


def assert_global_ci_thresholds(summary: dict[str, Any]) -> None:
    """Enforce mandatory v3.1 Global Forensics CI calibration gates."""
    if summary["black_recall_t1_t2"] < 0.85:
        raise AssertionError(
            f"T-1Q/T-2Q recall {summary['black_recall_t1_t2']:.2%} < 85% gate"
        )
    if summary["black_recall_t4"] < 0.65:
        raise AssertionError(
            f"T-4Q recall {summary['black_recall_t4']:.2%} < 65% gate"
        )
    if summary["white_hard_veto_fpr"] > 0.10:
        raise AssertionError(
            f"White Hard-VETO FPR {summary['white_hard_veto_fpr']:.2%} > 10% gate"
        )
    if summary["landmark_white_veto_count"] != 0:
        raise AssertionError(
            "Landmark white cases must have 0 Hard-VETO, got: "
            f"{summary['landmark_white_veto_cases']}"
        )
