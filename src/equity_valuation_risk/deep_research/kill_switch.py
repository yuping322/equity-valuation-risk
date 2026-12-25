"""Unified Kill-Switch Aggregator across EVR, Forensics, Risk Monitor, FQE, Drift, and Market Forensics.

Enforces strict action precedence: ``VETO > REDUCE > WATCH > PASS``.
Coordinates with ``market_forensics`` cross-border cash pool / spread-management
whitelist so benign cash-debt / short-debt alerts are downgraded into ``whitelisted_info``
rather than triggering false-positive vetoes or reductions.
"""

from __future__ import annotations

import math

from enum import Enum
from typing import Any

from equity_valuation_risk.deep_research.market_forensics import (
    ACTION_RANK,
    CASH_DEBT_FLAG_TOKENS,
    WHITELIST_REASON_CASH_POOL,
)

KILL_SWITCH_SCHEMA_VERSION = "3.1.0"


def _normalize_action(raw: Any) -> str:
    if raw is None:
        return "PASS"
    if isinstance(raw, Enum):
        raw = raw.value
    text = str(raw).strip().upper()
    if not text:
        return "PASS"
    mapping = {
        "VETO": "VETO",
        "EXCLUDE": "VETO",
        "BLOCK": "VETO",
        "REJECT": "VETO",
        "CRITICAL": "VETO",
        "FALSIFIED": "VETO",
        "BROKEN": "VETO",
        "P0": "VETO",
        "REDUCE": "REDUCE",
        "TRIM": "REDUCE",
        "HIGH": "REDUCE",
        "SEVERE": "REDUCE",
        "DRIFTING": "REDUCE",
        "DETERIORATING": "REDUCE",
        "P1": "REDUCE",
        "WATCH": "WATCH",
        "WARNING": "WATCH",
        "MEDIUM": "WATCH",
        "MODERATE": "WATCH",
        "P2": "WATCH",
        "CAP": "WATCH",
        "DEGRADED": "WATCH",
        "NOT_EVALUATED": "WATCH",
        "UNVERIFIED": "WATCH",
        "UNKNOWN": "WATCH",
        "INCOMPLETE": "WATCH",
        "ERROR": "WATCH",
        "FAIL": "WATCH",
        "FAILED": "WATCH",
        "PASS": "PASS",
        "KEEP": "PASS",
        "OK": "PASS",
        "ON_TRACK": "PASS",
        "LOW": "PASS",
        "INFO": "PASS",
        "P3": "PASS",
    }
    return mapping.get(text, "WATCH")


def _max_action(a: str, b: str) -> str:
    na = _normalize_action(a)
    nb = _normalize_action(b)
    return na if ACTION_RANK.get(na, 0) >= ACTION_RANK.get(nb, 0) else nb


def _is_cash_debt_text(text: str) -> bool:
    low = text.lower()
    return any(tok in low for tok in CASH_DEBT_FLAG_TOKENS)


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        s = str(item).strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _extract_evr_gate(
    evr_gate: Any,
    *,
    cash_pool_whitelisted: bool,
) -> dict[str, Any]:
    if evr_gate is None:
        return {"present": False, "action": "PASS", "veto_reasons": [], "reduce_reasons": [], "warnings": [], "whitelisted": []}

    if hasattr(evr_gate, "to_dict"):
        gate_dict = evr_gate.to_dict()
    elif isinstance(evr_gate, dict):
        gate_dict = evr_gate.get("augmented_gate") or evr_gate.get("quant_only_gate") or evr_gate
    else:
        gate_dict = {}

    raw_action = _normalize_action(gate_dict.get("action") or gate_dict.get("gate_action"))
    triggered = [str(r) for r in (gate_dict.get("triggered_rules") or [])]
    vetos = [str(r) for r in (gate_dict.get("veto_reasons") or [])]
    warns = [str(w) for w in (gate_dict.get("warnings") or [])]
    whitelisted: list[dict[str, Any]] = []

    if cash_pool_whitelisted and triggered and all(_is_cash_debt_text(r) for r in triggered):
        for r in triggered:
            whitelisted.append(
                {
                    "source": "evr_gate",
                    "rule_id": r,
                    "severity": "info",
                    "original_action": raw_action,
                    "whitelist_reason": WHITELIST_REASON_CASH_POOL,
                    "message": f"EVR gate cash-debt rule {r} downgraded via cross-border cash pool / spread-management whitelist.",
                }
            )
        return {
            "present": True,
            "action": "PASS",
            "veto_reasons": [],
            "reduce_reasons": [],
            "warnings": [],
            "whitelisted": whitelisted,
        }

    veto_reasons = [f"[evr_gate] {v}" for v in vetos]
    reduce_reasons: list[str] = []
    warnings = [f"[evr_gate] {w}" for w in warns]
    if raw_action == "VETO" and not veto_reasons:
        veto_reasons.append("[evr_gate] EVR Stage 1 gate action=VETO")
    elif raw_action == "REDUCE":
        reduce_reasons = [f"[evr_gate] {w}" for w in warns] or ["[evr_gate] EVR Stage 1 gate action=REDUCE"]
    else:
        cap_val = gate_dict.get("max_weight_cap")
        if (
            raw_action == "PASS"
            and isinstance(cap_val, (int, float)) and not isinstance(cap_val, bool)
            and not isinstance(cap_val, bool)
            and math.isfinite(float(cap_val))
            and 0.0 < float(cap_val) <= 0.05
        ):
            raw_action = "WATCH"
            warnings.append(
                f"[evr_gate:limited_scope] EVR 仓位上限受限 ({float(cap_val):.0%})，金融/特殊分型需人工核验专属指标"
            )

    return {
        "present": True,
        "action": raw_action,
        "veto_reasons": veto_reasons,
        "reduce_reasons": reduce_reasons,
        "warnings": warnings,
        "whitelisted": whitelisted,
    }


def _extract_forensics_gate(
    forensics_gate: dict[str, Any] | None,
    *,
    cash_pool_whitelisted: bool,
) -> dict[str, Any]:
    if not isinstance(forensics_gate, dict):
        return {"present": False, "action": "PASS", "veto_reasons": [], "reduce_reasons": [], "warnings": [], "whitelisted": []}

    raw_action = _normalize_action(forensics_gate.get("gate_action") or forensics_gate.get("action"))
    if forensics_gate.get("is_blacklisted") is True:
        raw_action = "VETO"
    combos = [str(c) for c in (forensics_gate.get("combo_triggers") or [])]
    vetos = [str(v) for v in (forensics_gate.get("veto_reasons") or [])]
    drivers = [str(d) for d in (forensics_gate.get("top_drivers") or [])]
    whitelisted: list[dict[str, Any]] = []

    only_cash_debt = (
        cash_pool_whitelisted
        and forensics_gate.get("is_blacklisted") is not True
        and bool(combos or vetos)
        and (raw_action != "VETO" or bool(vetos))
        and all(_is_cash_debt_text(c) for c in combos)
        and all(_is_cash_debt_text(v) for v in vetos)
        and (not drivers or all(_is_cash_debt_text(d) for d in drivers))
    )
    if only_cash_debt:
        whitelisted.append(
            {
                "source": "forensics_gate",
                "rule_id": combos[0] if combos else "cash_debt_paradox_combo",
                "severity": "info",
                "original_action": raw_action,
                "whitelist_reason": WHITELIST_REASON_CASH_POOL,
                "message": "Forensics cash-debt paradox combo downgraded via cross-border cash pool / spread-management whitelist.",
            }
        )
        return {
            "present": True,
            "action": "PASS",
            "veto_reasons": [],
            "reduce_reasons": [],
            "warnings": [],
            "whitelisted": whitelisted,
        }

    veto_reasons = [f"[forensics_gate] {v}" for v in vetos]
    reduce_reasons: list[str] = []
    warnings: list[str] = []
    if raw_action == "VETO" and not veto_reasons:
        veto_reasons.append("[forensics_gate] Forensics gate blacklisted/VETO")
    elif raw_action == "REDUCE":
        desc = ", ".join(combos or drivers) or "elevated fragility score"
        reduce_reasons.append(f"[forensics_gate] {desc}")
    elif raw_action == "WATCH":
        desc = ", ".join(drivers) or "moderate fragility score"
        warnings.append(f"[forensics_gate] {desc}")

    return {
        "present": True,
        "action": raw_action,
        "veto_reasons": veto_reasons,
        "reduce_reasons": reduce_reasons,
        "warnings": warnings,
        "whitelisted": whitelisted,
    }


def _extract_risk_monitor(
    risk_monitor_report: dict[str, Any] | None,
    *,
    cash_pool_whitelisted: bool,
) -> dict[str, Any]:
    if not isinstance(risk_monitor_report, dict):
        return {"present": False, "action": "PASS", "veto_reasons": [], "reduce_reasons": [], "warnings": [], "whitelisted": []}

    action = "PASS"
    veto_reasons: list[str] = []
    reduce_reasons: list[str] = []
    warnings: list[str] = []
    whitelisted: list[dict[str, Any]] = []

    top_action = risk_monitor_report.get("action") or risk_monitor_report.get("max_severity")
    if top_action is not None:
        action = _max_action(action, _normalize_action(top_action))

    assessments = risk_monitor_report.get("security_assessments") or []
    alerts: list[dict[str, Any]] = []
    for sa in assessments:
        if not isinstance(sa, dict):
            continue
        sa_action = _normalize_action(sa.get("action") or sa.get("max_severity"))
        sa_alerts = [a for a in (sa.get("triggered_alerts") or []) if isinstance(a, dict)]
        if sa_alerts:
            alerts.extend(sa_alerts)
        elif sa_action != "PASS":
            action = _max_action(action, sa_action)
            msg = f"[risk_monitor] {sa.get('security_id', '')}: action={sa.get('action')}"
            if sa_action == "VETO":
                veto_reasons.append(msg)
            elif sa_action == "REDUCE":
                reduce_reasons.append(msg)
            elif sa_action == "WATCH":
                warnings.append(msg)

    for key in ("alerts", "triggered_alerts"):
        for al in risk_monitor_report.get(key) or []:
            if isinstance(al, dict) and al not in alerts:
                alerts.append(al)

    for al in alerts:
        al_action = _normalize_action(al.get("action") or al.get("severity") or al.get("level"))
        rule_id = str(al.get("rule_id") or al.get("code") or "rm_alert")
        msg_body = str(al.get("message") or al.get("title") or al.get("rule_name") or rule_id)

        if cash_pool_whitelisted and _is_cash_debt_text(f"{rule_id} {msg_body}"):
            whitelisted.append(
                {
                    "source": "risk_monitor",
                    "rule_id": rule_id,
                    "severity": "info",
                    "original_action": al_action,
                    "whitelist_reason": WHITELIST_REASON_CASH_POOL,
                    "message": msg_body,
                }
            )
            continue

        action = _max_action(action, al_action)
        formatted = f"[risk_monitor:{rule_id}] {msg_body}"
        if al_action == "VETO":
            veto_reasons.append(formatted)
        elif al_action == "REDUCE":
            reduce_reasons.append(formatted)
        elif al_action == "WATCH":
            warnings.append(formatted)

    if action == "VETO" and not veto_reasons:
        veto_reasons.append("[risk_monitor] Critical risk monitor alert")
    elif action == "REDUCE" and not reduce_reasons:
        reduce_reasons.append("[risk_monitor] High severity risk monitor alert")

    return {
        "present": True,
        "action": action,
        "veto_reasons": veto_reasons,
        "reduce_reasons": reduce_reasons,
        "warnings": warnings,
        "whitelisted": whitelisted,
    }


def _extract_fqe_verdict(
    fqe_verdict: dict[str, Any] | None,
    *,
    cash_pool_whitelisted: bool,
) -> dict[str, Any]:
    if not isinstance(fqe_verdict, dict):
        return {"present": False, "action": "PASS", "veto_reasons": [], "reduce_reasons": [], "warnings": [], "whitelisted": []}

    action = "PASS"
    veto_reasons: list[str] = []
    reduce_reasons: list[str] = []
    warnings: list[str] = []
    whitelisted: list[dict[str, Any]] = []

    raw_verdict_obj = fqe_verdict.get("verdict")
    verdict_obj: dict[str, Any] = raw_verdict_obj if isinstance(raw_verdict_obj, dict) else {}
    grade = str(verdict_obj.get("grade") or fqe_verdict.get("grade") or "").strip().upper()
    if grade == "F":
        action = _max_action(action, "VETO")
        veto_reasons.append("[fqe_verdict] FQE financial quality grade=F")
    elif grade == "D":
        action = _max_action(action, "REDUCE")
        reduce_reasons.append("[fqe_verdict] FQE financial quality grade=D")
    elif grade == "C":
        action = _max_action(action, "WATCH")
        warnings.append("[fqe_verdict] FQE financial quality grade=C")

    high_flags: list[str] = []
    for rf in fqe_verdict.get("red_flags") or []:
        if not isinstance(rf, dict):
            continue
        rule_id = str(rf.get("rule_id") or rf.get("id") or "fqe_flag")
        sev = str(rf.get("severity") or "medium").strip().lower()
        title = str(rf.get("title") or rf.get("description") or rule_id)
        if cash_pool_whitelisted and _is_cash_debt_text(f"{rule_id} {title}"):
            whitelisted.append(
                {
                    "source": "fqe_verdict",
                    "rule_id": rule_id,
                    "severity": "info",
                    "original_severity": sev,
                    "whitelist_reason": WHITELIST_REASON_CASH_POOL,
                    "message": title,
                }
            )
            continue

        if sev == "critical":
            action = _max_action(action, "VETO")
            veto_reasons.append(f"[fqe_verdict:{rule_id}] {title}")
        elif sev == "high":
            formatted_h = f"[fqe_verdict:{rule_id}] {title}"
            if rule_id in {"fq_interim_002", "fq_interim_004", "fq_sbc_001", "fq_qoe_001", "fq_fin_001", "fq_div_001", "fq_dil_001", "fq_imp_001"}:
                action = _max_action(action, "REDUCE")
                reduce_reasons.append(formatted_h)
            else:
                high_flags.append(formatted_h)
        elif sev == "medium":
            action = _max_action(action, "WATCH")
            warnings.append(f"[fqe_verdict:{rule_id}] {title}")

    if len(high_flags) >= 2:
        action = _max_action(action, "REDUCE")
        reduce_reasons.extend(high_flags)
    elif len(high_flags) == 1:
        action = _max_action(action, "WATCH")
        warnings.extend(high_flags)

    return {
        "present": True,
        "action": action,
        "veto_reasons": veto_reasons,
        "reduce_reasons": reduce_reasons,
        "warnings": warnings,
        "whitelisted": whitelisted,
    }


def _extract_quarterly_drift(quarterly_drift: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(quarterly_drift, dict):
        return {
            "present": False,
            "action": "PASS",
            "veto_reasons": [],
            "reduce_reasons": [],
            "warnings": [],
            "whitelisted": [],
            "coverage_status": "absent",
            "data_gap_count": 0,
        }

    raw_status = str(quarterly_drift.get("status") or "").strip().lower()
    raw_gaps = quarterly_drift.get("data_gaps") or []
    gap_count = len(raw_gaps) if isinstance(raw_gaps, list) else 0

    raw_action = "PASS"
    for key in ("action", "status", "severity"):
        if quarterly_drift.get(key) is not None:
            raw_action = _max_action(raw_action, _normalize_action(quarterly_drift.get(key)))

    reasons = [
        str(r)
        for k in ("veto_reasons", "drift_reasons", "reasons", "breached_milestones")
        for r in (quarterly_drift.get(k) or [])
    ]
    raw_warns = [str(w) for w in (quarterly_drift.get("warnings") or [])]

    veto_reasons: list[str] = []
    reduce_reasons: list[str] = []
    warnings: list[str] = [f"[quarterly_drift] {w}" for w in raw_warns]

    if raw_action == "VETO":
        veto_reasons = [f"[quarterly_drift] {r}" for r in reasons] or [
            "[quarterly_drift] Core investment thesis falsified"
        ]
    elif raw_action == "REDUCE":
        reduce_reasons = [f"[quarterly_drift] {r}" for r in reasons] or [
            "[quarterly_drift] Material quarterly earnings/thesis drift"
        ]
    elif raw_action == "WATCH":
        warnings.extend(f"[quarterly_drift] {r}" for r in reasons)
        if not warnings:
            warnings.append("[quarterly_drift] Minor quarterly thesis drift detected")

    # Parse structured red_flags emitted by evaluate_quarterly_drift()
    high_flags: list[str] = []
    for rf in quarterly_drift.get("red_flags") or []:
        if not isinstance(rf, dict):
            continue
        rule_id = str(rf.get("rule_id") or "qtr_flag")
        sev = str(rf.get("severity") or "medium").strip().lower()
        title = str(rf.get("title") or rf.get("description") or rule_id)
        formatted = f"[quarterly_drift:{rule_id}] {title}"
        if sev == "critical":
            raw_action = _max_action(raw_action, "VETO")
            veto_reasons.append(formatted)
        elif sev == "high":
            high_flags.append(formatted)
        elif sev == "medium":
            raw_action = _max_action(raw_action, "WATCH")
            warnings.append(formatted)

    if len(high_flags) >= 2:
        raw_action = _max_action(raw_action, "REDUCE")
        reduce_reasons.extend(high_flags)
    elif len(high_flags) == 1:
        raw_action = _max_action(raw_action, "WATCH")
        warnings.extend(high_flags)

    # Guard against silent Fail-Open when quarterly drift coverage is blocked or severely degraded
    if raw_status == "blocked":
        raw_action = _max_action(raw_action, "WATCH")
        warnings.append(
            "[quarterly_drift] Coverage blocked: insufficient PIT quarterly/YTD periods to evaluate drift"
        )
    elif raw_status == "partial" and gap_count >= 4:
        raw_action = _max_action(raw_action, "WATCH")
        warnings.append(
            f"[quarterly_drift] Severe data coverage degradation ({gap_count} blocked drift rules)"
        )

    return {
        "present": True,
        "action": raw_action,
        "veto_reasons": veto_reasons,
        "reduce_reasons": reduce_reasons,
        "warnings": warnings,
        "whitelisted": [],
        "coverage_status": raw_status or "ok",
        "data_gap_count": gap_count,
    }


def _extract_market_forensics(market_forensics: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(market_forensics, dict):
        return {"present": False, "action": "PASS", "veto_reasons": [], "reduce_reasons": [], "warnings": [], "whitelisted": []}

    action = _normalize_action(market_forensics.get("action"))
    veto_reasons: list[str] = []
    reduce_reasons: list[str] = []
    warnings: list[str] = []
    whitelisted: list[dict[str, Any]] = []

    active_flags = market_forensics.get("active_flags")
    if active_flags is None:
        active_flags = [
            f
            for f in (market_forensics.get("flags") or [])
            if isinstance(f, dict) and str(f.get("severity") or "").lower() != "info"
        ]

    for flag in active_flags or []:
        if not isinstance(flag, dict):
            continue
        rule_id = str(flag.get("rule_id") or "market_flag")
        f_action = _normalize_action(flag.get("action") or flag.get("severity"))
        action = _max_action(action, f_action)
        title = str(flag.get("title") or flag.get("description") or rule_id)
        formatted = f"[market_forensics:{rule_id}] {title}"
        if f_action == "VETO":
            veto_reasons.append(formatted)
        elif f_action == "REDUCE":
            reduce_reasons.append(formatted)
        elif f_action == "WATCH":
            warnings.append(formatted)

    wl_flags = market_forensics.get("whitelisted_flags")
    if wl_flags is None:
        wl_flags = [
            f
            for f in (market_forensics.get("flags") or [])
            if isinstance(f, dict)
            and (str(f.get("severity") or "").lower() == "info" or f.get("whitelist_reason"))
        ]

    for wf in wl_flags or []:
        if isinstance(wf, dict):
            whitelisted.append(
                {
                    "source": "market_forensics",
                    "rule_id": str(wf.get("rule_id") or "whitelisted"),
                    "severity": "info",
                    "original_severity": wf.get("original_severity"),
                    "whitelist_reason": wf.get("whitelist_reason") or WHITELIST_REASON_CASH_POOL,
                    "message": str(wf.get("title") or wf.get("description") or ""),
                }
            )

    return {
        "present": True,
        "action": action,
        "veto_reasons": veto_reasons,
        "reduce_reasons": reduce_reasons,
        "warnings": warnings,
        "whitelisted": whitelisted,
    }


def aggregate_kill_switch(
    *,
    evr_gate: Any = None,
    forensics_gate: dict[str, Any] | None = None,
    risk_monitor_report: dict[str, Any] | None = None,
    fqe_verdict: dict[str, Any] | None = None,
    quarterly_drift: dict[str, Any] | None = None,
    market_forensics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Aggregate all risk/forensic gates into a single unified Kill-Switch decision.

    Action precedence is strictly ``VETO > REDUCE > WATCH > PASS``.
    """
    cash_pool_whitelisted = bool(
        isinstance(market_forensics, dict)
        and isinstance(market_forensics.get("whitelist_evaluation"), dict)
        and market_forensics["whitelist_evaluation"].get("eligible") is True
    )

    extracted: dict[str, dict[str, Any]] = {
        "evr_gate": _extract_evr_gate(evr_gate, cash_pool_whitelisted=cash_pool_whitelisted),
        "forensics_gate": _extract_forensics_gate(
            forensics_gate, cash_pool_whitelisted=cash_pool_whitelisted
        ),
        "risk_monitor_report": _extract_risk_monitor(
            risk_monitor_report, cash_pool_whitelisted=cash_pool_whitelisted
        ),
        "fqe_verdict": _extract_fqe_verdict(
            fqe_verdict, cash_pool_whitelisted=cash_pool_whitelisted
        ),
        "quarterly_drift": _extract_quarterly_drift(quarterly_drift),
        "market_forensics": _extract_market_forensics(market_forensics),
    }

    unified_action = "PASS"
    veto_reasons: list[str] = []
    reduce_reasons: list[str] = []
    warnings: list[str] = []
    whitelisted_info: list[dict[str, Any]] = []
    source_breakdown: dict[str, dict[str, Any]] = {}

    for src_name, item in extracted.items():
        unified_action = _max_action(unified_action, item["action"])
        veto_reasons.extend(item["veto_reasons"])
        reduce_reasons.extend(item["reduce_reasons"])
        warnings.extend(item["warnings"])
        whitelisted_info.extend(item["whitelisted"])
        bd_entry: dict[str, Any] = {
            "present": item["present"],
            "action": item["action"],
            "veto_count": len(item["veto_reasons"]),
            "reduce_count": len(item["reduce_reasons"]),
            "warning_count": len(item["warnings"]),
            "whitelisted_count": len(item["whitelisted"]),
        }
        if "coverage_status" in item:
            bd_entry["coverage_status"] = item["coverage_status"]
            bd_entry["data_gap_count"] = item["data_gap_count"]
        source_breakdown[src_name] = bd_entry

    return {
        "schema_version": KILL_SWITCH_SCHEMA_VERSION,
        "action": unified_action,
        "veto_reasons": _dedupe(veto_reasons),
        "reduce_reasons": _dedupe(reduce_reasons),
        "warnings": _dedupe(warnings),
        "whitelisted_info": whitelisted_info,
        "source_breakdown": source_breakdown,
    }


__all__ = [
    "KILL_SWITCH_SCHEMA_VERSION",
    "aggregate_kill_switch",
]
