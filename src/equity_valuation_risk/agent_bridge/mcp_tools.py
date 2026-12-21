"""FastMCP-compatible tool functions for the EVR agent bridge."""

from __future__ import annotations

import math

import inspect
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any

from equity_valuation_risk.agent_bridge.dossier import generate_investigation_dossier
from equity_valuation_risk.agent_bridge.facts_schema import (
    SourceTier,
    validate_fact_bundle,
)
from equity_valuation_risk.risk_monitor.orchestrator.mcp_tools import (
    risk_monitor_event_update,
    risk_monitor_scan,
)

FPE_RESTRICTIONS_SCHEMA_VERSION = "fpe_restrictions/1.0"

_HARD_BLOCK_GATES = frozenset({"REJECT", "BLOCK", "VETO", "RED", "FAIL", "FORBID"})
_SOFT_WATCH_GATES = frozenset({"WATCH", "REDUCE", "CAUTION", "YELLOW", "HOLD_ONLY", "RESTRICTED"})
_CLEAR_GATES = frozenset({"PASS", "CLEAR", "GREEN", "APPROVED", "ALLOW"})


def _to_plain_dict(obj: Any) -> dict[str, Any]:
    if isinstance(obj, dict):
        return dict(obj)
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return dict(obj.to_dict())
    if is_dataclass(obj) and not isinstance(obj, type):
        return asdict(obj)
    raise TypeError(f"Expected dict or serializable verdict object, got {type(obj).__name__}.")


def _resolve_decision_at(
    ledger_dict: dict[str, Any],
    fact_bundle: dict[str, Any] | None = None,
) -> str:
    """Resolve authoritative PIT decision_at timestamp from ledger first, then fact_bundle."""
    for key in ("as_of", "decision_at", "as_of_date", "report_date"):
        val = ledger_dict.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    if isinstance(fact_bundle, dict):
        val = fact_bundle.get("decision_at")
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_gate_action(verdict: dict[str, Any], track: str = "augmented") -> str:
    """Extract normalized gate action from either FundamentalVerdict or flat verdict dicts."""
    if track == "quant":
        q_gate = verdict.get("quant_only_gate")
        if isinstance(q_gate, dict) and isinstance(q_gate.get("action"), str):
            return q_gate["action"].strip().upper()
    else:
        a_gate = verdict.get("augmented_gate")
        if isinstance(a_gate, dict) and isinstance(a_gate.get("action"), str):
            return a_gate["action"].strip().upper()
        q_gate = verdict.get("quant_only_gate")
        if isinstance(q_gate, dict) and isinstance(q_gate.get("action"), str):
            return q_gate["action"].strip().upper()

    for key in ("gate", "final_gate", "risk_gate", "decision", "status"):
        val = verdict.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().upper()
    return "UNKNOWN"


def _extract_gate_reasons(verdict: dict[str, Any]) -> list[str]:
    a_gate = verdict.get("augmented_gate")
    if isinstance(a_gate, dict):
        reasons: list[str] = []
        for key in ("veto_reasons", "warnings", "triggered_rules"):
            items = a_gate.get(key)
            if isinstance(items, list):
                for item in items:
                    text = str(item)
                    if text and text not in reasons:
                        reasons.append(text)
        return reasons
    return list(verdict.get("risk_flags") or verdict.get("reasons") or [])


def _escalate_gate(current: str, target: str) -> str:
    rank = {"PASS": 0, "WATCH": 1, "REDUCE": 2, "VETO": 3}
    return target if rank.get(target, 0) > rank.get(current, 0) else current


def _fallback_evaluate_ledger(
    ledger_dict: dict[str, Any],
    qualitative_facts: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministic fallback evaluator used only when core.pipeline is unavailable."""
    dossier = generate_investigation_dossier(ledger_dict, None)
    triggers = dossier["quantitative_triggers"]

    critical_count = sum(1 for t in triggers if t.get("severity") == "CRITICAL")
    high_count = sum(1 for t in triggers if t.get("severity") == "HIGH")

    quant_action = "PASS"
    if critical_count >= 2:
        quant_action = "VETO"
    elif critical_count == 1 or high_count >= 1:
        quant_action = "WATCH"

    aug_action = quant_action
    risk_flags = [t["trigger_code"] for t in triggers]
    qualitative_adjustments: list[dict[str, Any]] = []

    if qualitative_facts:
        for efact in qualitative_facts.get("event_facts", []):
            sev = str(efact.get("severity_level", "")).strip().upper()
            tier = efact.get("source_tier")
            if tier == SourceTier.UNVERIFIED_RUMOR.value:
                if sev in ("CRITICAL", "HIGH", "SEVERE"):
                    aug_action = _escalate_gate(aug_action, "WATCH")
                continue
            if tier == SourceTier.TIER1_FINANCIAL_MEDIA.value:
                if sev in ("CRITICAL", "SEVERE", "VETO", "HIGH"):
                    aug_action = _escalate_gate(aug_action, "REDUCE")
                    risk_flags.append(f"QUAL_EVENT_{str(efact.get('event_type', 'EVENT')).upper()}")
                    qualitative_adjustments.append(efact)
                continue
            if sev in ("CRITICAL", "SEVERE", "VETO"):
                aug_action = _escalate_gate(aug_action, "VETO")
                risk_flags.append(f"QUAL_EVENT_{str(efact.get('event_type', 'EVENT')).upper()}")
                qualitative_adjustments.append(efact)
            elif sev == "HIGH":
                aug_action = _escalate_gate(aug_action, "REDUCE")
                risk_flags.append(f"QUAL_EVENT_{str(efact.get('event_type', 'EVENT')).upper()}")
                qualitative_adjustments.append(efact)

    return {
        "instrument_id": dossier["instrument_id"],
        "symbol": dossier["symbol"],
        "as_of": dossier["as_of"],
        "gate": aug_action,
        "quant_only_gate": {"action": quant_action, "triggered_rules": [t["trigger_code"] for t in triggers]},
        "augmented_gate": {"action": aug_action, "triggered_rules": risk_flags},
        "risk_flags": risk_flags,
        "qualitative_adjustments": qualitative_adjustments,
        "evaluation_mode": "augmented" if qualitative_facts is not None else "quant_only",
    }


def evr_evaluate_stock(
    ledger_dict: dict[str, Any],
    qualitative_facts: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate a stock ledger, optionally augmented with PIT-validated qualitative facts."""
    validated_facts_dict: dict[str, Any] | None = None
    decision_at = _resolve_decision_at(ledger_dict, qualitative_facts)
    if qualitative_facts is not None:
        validated_bundle = validate_fact_bundle(qualitative_facts, decision_at=decision_at)
        validated_facts_dict = validated_bundle.to_dict()

    try:
        from equity_valuation_risk.core.pipeline import evaluate_ledger
    except ModuleNotFoundError as exc:
        if exc.name in (
            "equity_valuation_risk.core",
            "equity_valuation_risk.core.pipeline",
        ):
            return _fallback_evaluate_ledger(
                ledger_dict, qualitative_facts=validated_facts_dict
            )
        raise

    sig = inspect.signature(evaluate_ledger)
    if "decision_at" in sig.parameters:
        raw_verdict = evaluate_ledger(
            ledger_dict,
            qualitative_facts=validated_facts_dict,
            decision_at=decision_at or None,
        )
    else:
        raw_verdict = evaluate_ledger(ledger_dict, qualitative_facts=validated_facts_dict)
    return _to_plain_dict(raw_verdict)


def evr_generate_dossier(ledger_dict: dict[str, Any]) -> dict[str, Any]:
    """Generate a targeted investigation dossier from a stock ledger."""
    verdict = evr_evaluate_stock(ledger_dict, qualitative_facts=None)
    return generate_investigation_dossier(ledger_dict, verdict)


def evr_submit_facts_and_reevaluate(
    ledger_dict: dict[str, Any],
    fact_bundle: dict[str, Any],
) -> dict[str, Any]:
    """Validate qualitative facts fail-closed, re-evaluate, and return gate diff."""
    decision_at = _resolve_decision_at(ledger_dict, fact_bundle)
    validated_bundle = validate_fact_bundle(fact_bundle, decision_at=decision_at)
    validated_dict = validated_bundle.to_dict()

    augmented_verdict = evr_evaluate_stock(ledger_dict, qualitative_facts=validated_dict)

    # If the core verdict already exposes dual-track quant_only_gate & augmented_gate,
    # reuse them directly; otherwise run a separate quant-only pass for comparison.
    if isinstance(augmented_verdict.get("quant_only_gate"), dict) and isinstance(
        augmented_verdict.get("augmented_gate"), dict
    ):
        quant_only_gate = _extract_gate_action(augmented_verdict, track="quant")
        augmented_gate = _extract_gate_action(augmented_verdict, track="augmented")
        quant_only_verdict = None
    else:
        quant_only_verdict = evr_evaluate_stock(ledger_dict, qualitative_facts=None)
        quant_only_gate = _extract_gate_action(quant_only_verdict, track="quant")
        augmented_gate = _extract_gate_action(augmented_verdict, track="augmented")

    return {
        "instrument_id": validated_bundle.instrument_id,
        "decision_at": decision_at,
        "quant_only_gate": quant_only_gate,
        "augmented_gate": augmented_gate,
        "gate_diff": {
            "quant_only_gate": quant_only_gate,
            "augmented_gate": augmented_gate,
            "changed": quant_only_gate != augmented_gate,
        },
        "verdict": augmented_verdict,
        "quant_only_verdict": quant_only_verdict,
        "validated_fact_bundle": validated_dict,
    }


def evr_export_fpe_restrictions(verdicts: list[dict[str, Any]]) -> dict[str, Any]:
    """Export portfolio execution (FPE) restriction rules from evaluated verdicts.

    Duplicate ``instrument_id`` entries are deduplicated fail-closed: the strictest
    restriction bucket, lowest ``max_weight_cap`` (``0.0`` if blocked), and union
    of reasons are preserved so a blocked instrument can never appear in ``cleared_ids``.
    """
    _severity_rank = {"CLEAR": 0, "MANUAL_REVIEW": 1, "CAP_WEIGHT": 2, "BLOCK_BUY": 3}
    merged: dict[str, dict[str, Any]] = {}

    for verdict in verdicts:
        v = _to_plain_dict(verdict)
        instrument_id = str(v.get("instrument_id") or v.get("symbol") or "")
        symbol = str(v.get("symbol") or instrument_id)
        gate = _extract_gate_action(v, track="augmented")
        reasons = _extract_gate_reasons(v)
        raw_cap = (
            v["augmented_gate"].get("max_weight_cap")
            if isinstance(v.get("augmented_gate"), dict)
            else None
        )
        max_weight_cap: float | None = None
        if raw_cap is not None and not isinstance(raw_cap, bool):
            try:
                parsed_cap = float(raw_cap)
                if math.isfinite(parsed_cap):
                    max_weight_cap = parsed_cap
            except (TypeError, ValueError):
                max_weight_cap = None

        cap: float | None
        if gate in _HARD_BLOCK_GATES:
            action = "BLOCK_BUY"
            cap = 0.0 if max_weight_cap is None else min(0.0, max_weight_cap)
        elif gate in _SOFT_WATCH_GATES:
            action = "CAP_WEIGHT"
            cap = max_weight_cap
        elif gate in _CLEAR_GATES:
            action = "CLEAR"
            cap = max_weight_cap
        else:
            action = "MANUAL_REVIEW"
            cap = max_weight_cap

        existing = merged.get(instrument_id)
        if existing is None:
            merged[instrument_id] = {
                "instrument_id": instrument_id,
                "symbol": symbol,
                "gate": gate,
                "action": action,
                "max_weight_cap": cap,
                "reasons": list(dict.fromkeys(reasons)),
            }
        else:
            if _severity_rank[action] > _severity_rank[existing["action"]]:
                existing["action"] = action
                existing["gate"] = gate
            if existing["action"] == "BLOCK_BUY":
                existing["max_weight_cap"] = 0.0
            elif cap is not None:
                prev_cap = existing["max_weight_cap"]
                existing["max_weight_cap"] = cap if prev_cap is None else min(prev_cap, cap)
            existing["reasons"] = list(dict.fromkeys([*existing["reasons"], *reasons]))

    blocked_ids: list[str] = []
    watchlist_ids: list[str] = []
    cleared_ids: list[str] = []
    restricted_instruments: list[dict[str, Any]] = []

    for instrument_id, rec in merged.items():
        if rec["action"] == "BLOCK_BUY":
            blocked_ids.append(instrument_id)
            restricted_instruments.append(rec)
        elif rec["action"] in ("CAP_WEIGHT", "MANUAL_REVIEW"):
            watchlist_ids.append(instrument_id)
            restricted_instruments.append(rec)
        else:
            cleared_ids.append(instrument_id)

    return {
        "schema_version": FPE_RESTRICTIONS_SCHEMA_VERSION,
        "total_evaluated": len(merged),
        "blocked_ids": blocked_ids,
        "watchlist_ids": watchlist_ids,
        "cleared_ids": cleared_ids,
        "restricted_instruments": restricted_instruments,
    }




def evr_init_research_case(
    ticker: str,
    *,
    company_name: str = "",
    as_of_date: str | None = None,
    case_dir: str | None = None,
    with_cpe_scaffold: bool = False,
) -> dict[str, Any]:
    """Initialize a standardized subjective research case workspace."""
    from equity_valuation_risk.deep_research.case import init_case
    from equity_valuation_risk.deep_research.cpe import scaffold_cpe

    case = init_case(
        ticker,
        company_name=company_name,
        as_of_date=as_of_date,
        case_dir=case_dir,
    )
    cpe_paths: dict[str, str] = {}
    if with_cpe_scaffold:
        raw_paths = scaffold_cpe(
            case.root,
            ticker=ticker,
            company_name=company_name,
            as_of_date=as_of_date,
        )
        cpe_paths = {k: str(v) for k, v in raw_paths.items()}
    return {
        "case_dir": str(case.root),
        "manifest_path": str(case.manifest_path),
        "cpe_paths": cpe_paths,
    }


def evr_run_research_workbench(
    *,
    ticker: str | None = None,
    company_name: str = "",
    as_of_date: str | None = None,
    case_dir: str | None = None,
    ledger_dict: dict[str, Any] | None = None,
    qualitative_facts: dict[str, Any] | None = None,
    peer_ledgers: list[Any] | None = None,
    run_evr_core: bool = True,
    run_fqe_engine: bool = True,
    init_cpe_scaffold: bool = False,
    run_qa_audit: bool = True,
    render_memo: bool = True,
) -> dict[str, Any]:
    """Run the unified subjective research workbench (EVR Core + FQE + CPE + QA + IC Memo)."""
    from equity_valuation_risk.deep_research.bridge import run_research_workbench

    validated_facts_dict: dict[str, Any] | None = None
    if qualitative_facts is not None and ledger_dict is not None:
        decision_at = as_of_date or _resolve_decision_at(ledger_dict, qualitative_facts)
        validated_facts_dict = validate_fact_bundle(
            qualitative_facts, decision_at=decision_at
        ).to_dict()
    elif qualitative_facts is not None:
        validated_facts_dict = qualitative_facts

    return run_research_workbench(
        ticker=ticker,
        company_name=company_name,
        as_of_date=as_of_date,
        case_dir=case_dir,
        ledger=ledger_dict,
        qualitative_facts=validated_facts_dict,
        peer_ledgers=peer_ledgers,
        run_evr_core=run_evr_core,
        run_fqe_engine=run_fqe_engine,
        init_cpe_scaffold=init_cpe_scaffold,
        run_qa_audit=run_qa_audit,
        render_memo=render_memo,
    )


def evr_run_fqe(
    *,
    financial_facts: dict[str, Any] | None = None,
    ledger_dict: dict[str, Any] | None = None,
    case_dir: str,
    as_of_date: str | None = None,
) -> dict[str, Any]:
    """Run Financial Quality Engine (FQE) into a research case directory."""
    from equity_valuation_risk.deep_research.bridge import ledger_to_fqe_facts
    from equity_valuation_risk.deep_research.fqe import run_fqe

    payload = financial_facts
    if payload is None:
        if ledger_dict is None:
            raise ValueError("Either financial_facts or ledger_dict must be provided.")
        payload = ledger_to_fqe_facts(ledger_dict, decision_at=as_of_date)
    res = run_fqe(payload=payload, case_dir=case_dir)
    return res["verdict"]


def evr_run_research_qa(
    case_dir: str,
    *,
    skip_cpe: bool = False,
    evr_verdict: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run Deep Research QA (FQE + CPE + EVR cross-engine consistency) on a case directory."""
    from equity_valuation_risk.deep_research.qa import run_qa

    return run_qa(
        case_dir,
        skip_cpe=skip_cpe,
        evr_verdict=evr_verdict,
        write_report=True,
    )


def evr_render_research_memo(
    case_dir: str,
    *,
    out_path: str | None = None,
) -> dict[str, Any]:
    """Render a subjective IC Memo Markdown report from materialized case artifacts."""
    from equity_valuation_risk.deep_research.case import ResearchCase, record_module_status
    from equity_valuation_risk.presentation.research_memo import render_case_memo

    dest = out_path or str(ResearchCase(Path(case_dir)).ic_memo_path)
    markdown = render_case_memo(case_dir, out_path=dest, write_file=True)
    record_module_status(
        case_dir,
        "memo",
        status="completed",
        artifacts={"ic_memo": dest},
        summary={"char_count": len(markdown)},
    )
    return {
        "ic_memo_path": dest,
        "char_count": len(markdown),
        "markdown": markdown,
    }


__all__ = [
    "evr_evaluate_stock",
    "evr_export_fpe_restrictions",
    "evr_generate_dossier",
    "evr_init_research_case",
    "evr_render_research_memo",
    "evr_run_fqe",
    "evr_run_research_qa",
    "evr_run_research_workbench",
    "evr_submit_facts_and_reevaluate",
    "risk_monitor_event_update",
    "risk_monitor_scan",
]
