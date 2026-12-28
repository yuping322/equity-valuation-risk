from __future__ import annotations

import math
from typing import Any

from equity_valuation_risk.core.gate.rules import (
    RULE_AUDIT_RESTATEMENT_REGULATORY,
    RULE_CASH_DEBT_PARADOX,
    RULE_PLEDGE_LOCKUP_GOVERNANCE,
    RULE_PROFIT_OCF_SCISSORS,
    RuleOutcome,
    max_action,
    run_all_quant_rules,
)
from equity_valuation_risk.core.ledger import AccountingArchetype, CanonicalFinancialLedger, is_pit_available
from equity_valuation_risk.core.verdict import GateAction, GateResult

WEIGHT_CAPS: dict[GateAction, float] = {
    GateAction.PASS: 1.0,
    GateAction.WATCH: 0.05,
    GateAction.REDUCE: 0.02,
    GateAction.VETO: 0.0,
}

SEVERE_QUALITATIVE_LEVELS: frozenset[str] = frozenset(
    {"veto", "critical", "high", "major", "severe"}
)

MODERATE_QUALITATIVE_LEVELS: frozenset[str] = frozenset(
    {"medium", "moderate"}
)

SEVERE_FACT_KEYWORDS: tuple[str, ...] = (
    "pledged_deposit",
    "restricted_cash_controlling_shareholder",
    "controlling_shareholder_pledge",
    "csrc_investigation",
    "filing_investigation",
    "illegal_guarantee",
    "unauthorized_guarantee",
    "debt_default",
    "bond_default",
    "fraud",
    "financial_fraud",
    "tunneling",
    "embezzlement",
    "bankruptcy",
    "delist",
    "public_condemnation",
    "立案调查",
    "违规担保",
    "资金占用",
    "存单质押",
    "债务违约",
    "财务造假",
)


def _is_pit_violation(known_at: str, decision_at: str) -> bool:
    return not is_pit_available(known_at, decision_at)


def _fragility_band(fragility_score: float, action: GateAction) -> str:
    if action == GateAction.VETO or fragility_score >= 70.0:
        return "CRITICAL"
    if action == GateAction.REDUCE or fragility_score >= 45.0:
        return "HIGH"
    if action == GateAction.WATCH or fragility_score >= 20.0:
        return "MODERATE"
    return "LOW"


def _evaluate_combo_triggers(
    outcomes: list[RuleOutcome],
) -> tuple[list[str], GateAction, float, list[str], list[str]]:
    by_id = {o.rule_id: o for o in outcomes if o.triggered}
    combos: list[str] = []
    combo_action = GateAction.PASS
    bonus_fragility = 0.0
    warnings: list[str] = []
    veto_reasons: list[str] = []

    if RULE_CASH_DEBT_PARADOX in by_id and RULE_PLEDGE_LOCKUP_GOVERNANCE in by_id:
        combos.append("CASH_DEBT_AND_PLEDGE_RESONANCE")
        bonus_fragility += 15.0
        cash_action = by_id[RULE_CASH_DEBT_PARADOX].action
        pledge_action = by_id[RULE_PLEDGE_LOCKUP_GOVERNANCE].action
        if cash_action in {GateAction.REDUCE, GateAction.VETO} and pledge_action in {
            GateAction.REDUCE,
            GateAction.VETO,
        }:
            combo_action = max_action(combo_action, GateAction.VETO)
            veto_reasons.append(
                "Combo resonance: cash-debt paradox combined with severe shareholder pledge/tunneling"
            )
        else:
            combo_action = max_action(combo_action, GateAction.REDUCE)
            warnings.append(
                "Combo warning: cash-debt paradox co-occurring with shareholder pledge/governance stress"
            )

    if RULE_PROFIT_OCF_SCISSORS in by_id and RULE_CASH_DEBT_PARADOX in by_id:
        combos.append("FAKE_PROFIT_AND_CASH_PARADOX")
        bonus_fragility += 15.0
        combo_action = max_action(combo_action, GateAction.VETO)
        veto_reasons.append(
            "Combo resonance: profit-OCF scissors combined with cash-debt paradox"
        )

    if RULE_AUDIT_RESTATEMENT_REGULATORY in by_id and RULE_PROFIT_OCF_SCISSORS in by_id:
        combos.append("AUDIT_AND_EARNINGS_QUALITY_RESONANCE")
        bonus_fragility += 10.0
        combo_action = max_action(combo_action, GateAction.REDUCE)
        warnings.append(
            "Combo warning: audit/regulatory red flags co-occurring with profit-OCF divergence"
        )

    if len(by_id) >= 3:
        combos.append("MULTI_RULE_FRAGILITY_CASCADE")
        bonus_fragility += 10.0
        combo_action = max_action(combo_action, GateAction.REDUCE)
        warnings.append(f"Multi-rule fragility cascade: {len(by_id)} independent gate rules triggered")

    return combos, combo_action, bonus_fragility, warnings, veto_reasons


def _build_quant_gate(outcomes: list[RuleOutcome]) -> GateResult:
    action = GateAction.PASS
    fragility = 0.0
    veto_reasons: list[str] = []
    warnings: list[str] = []
    triggered_rules: list[str] = []

    for outcome in outcomes:
        if not outcome.triggered:
            continue
        triggered_rules.append(outcome.rule_id)
        action = max_action(action, outcome.action)
        fragility += outcome.fragility_points
        veto_reasons.extend(outcome.veto_reasons)
        warnings.extend(outcome.warnings)

    combos, combo_action, combo_fragility, combo_warnings, combo_vetos = _evaluate_combo_triggers(
        outcomes
    )
    action = max_action(action, combo_action)
    fragility = min(100.0, round(fragility + combo_fragility, 2))
    veto_reasons.extend(combo_vetos)
    warnings.extend(combo_warnings)

    return GateResult(
        action=action,
        max_weight_cap=WEIGHT_CAPS[action],
        fragility_score=fragility,
        band=_fragility_band(fragility, action),
        veto_reasons=veto_reasons,
        warnings=warnings,
        triggered_rules=triggered_rules,
        combo_triggers=combos,
    )


def _is_severe_fact(fact: dict[str, Any], fact_type: str, summary: str) -> bool:
    severity = str(fact.get("severity") or fact.get("severity_level") or "").strip().lower()
    if severity in SEVERE_QUALITATIVE_LEVELS:
        return True
    if severity in MODERATE_QUALITATIVE_LEVELS or severity == "low":
        return False
    combined = f"{fact_type} {summary}".lower()
    return any(kw in combined for kw in SEVERE_FACT_KEYWORDS)


def _apply_qualitative_facts(
    quant_gate: GateResult,
    qualitative_facts: dict[str, Any] | None,
    effective_decision_at: str | None,
) -> GateResult:
    if not qualitative_facts:
        return GateResult(
            action=quant_gate.action,
            max_weight_cap=quant_gate.max_weight_cap,
            fragility_score=quant_gate.fragility_score,
            band=quant_gate.band,
            veto_reasons=list(quant_gate.veto_reasons),
            warnings=list(quant_gate.warnings),
            triggered_rules=list(quant_gate.triggered_rules),
            combo_triggers=list(quant_gate.combo_triggers),
        )

    all_facts: list[tuple[str, dict[str, Any]]] = []
    for bucket in ("accounting_facts", "event_facts"):
        raw_items = qualitative_facts.get(bucket) or []
        if not isinstance(raw_items, list):
            raise TypeError(f"qualitative_facts['{bucket}'] must be a list")
        for item in raw_items:
            if not isinstance(item, dict):
                raise TypeError(f"Each entry in qualitative_facts['{bucket}'] must be a dict")
            all_facts.append((bucket, item))

    if not all_facts:
        return GateResult(
            action=quant_gate.action,
            max_weight_cap=quant_gate.max_weight_cap,
            fragility_score=quant_gate.fragility_score,
            band=quant_gate.band,
            veto_reasons=list(quant_gate.veto_reasons),
            warnings=list(quant_gate.warnings),
            triggered_rules=list(quant_gate.triggered_rules),
            combo_triggers=list(quant_gate.combo_triggers),
        )

    action = quant_gate.action
    fragility = quant_gate.fragility_score
    veto_reasons = list(quant_gate.veto_reasons)
    warnings = list(quant_gate.warnings)
    triggered_rules = list(quant_gate.triggered_rules)
    combo_triggers = list(quant_gate.combo_triggers)

    for bucket, fact in all_facts:
        fact_known_at = fact.get("known_at")
        if (
            effective_decision_at
            and fact_known_at
            and _is_pit_violation(str(fact_known_at), effective_decision_at)
        ):
            raise ValueError(
                    f"PIT violation: qualitative fact in '{bucket}' has "
                    f"known_at={fact_known_at!r} > decision_at={effective_decision_at!r}"
                )

        source_tier = str(fact.get("source_tier", "unverified_rumor")).strip().lower()
        fact_type = str(
            fact.get("fact_type")
            or fact.get("event_type")
            or fact.get("type")
            or fact.get("category")
            or fact.get("code")
            or "qualitative_signal"
        ).strip()
        summary = str(
            fact.get("summary")
            or fact.get("evidence_quote")
            or fact.get("description")
            or fact.get("detail")
            or fact_type
        ).strip()
        severity = str(fact.get("severity") or fact.get("severity_level") or "").strip().lower()
        from equity_valuation_risk.common.numerics import finite_int

        raw_corr = fact.get("corroborated_count")
        parsed_corr = finite_int(raw_corr)
        corroborated_count = 1 if parsed_corr is None else max(0, parsed_corr)
        severe = _is_severe_fact(fact, fact_type, summary)

        if source_tier == "official_filing":
            rule_tag = f"QUAL_OFFICIAL_FILING:{fact_type}"
            if rule_tag not in triggered_rules:
                triggered_rules.append(rule_tag)
            if severe:
                action = max_action(action, GateAction.VETO)
                fragility += 35.0
                veto_reasons.append(f"[official_filing] {summary}")
            elif severity in MODERATE_QUALITATIVE_LEVELS:
                action = max_action(action, GateAction.REDUCE)
                fragility += 20.0
                warnings.append(f"[official_filing] {summary}")
            else:
                action = max_action(action, GateAction.WATCH)
                fragility += 10.0
                warnings.append(f"[official_filing] {summary}")

        elif source_tier == "tier1_financial_media":
            # Max escalation for tier1_financial_media is REDUCE (never VETO)
            rule_tag = f"QUAL_TIER1_MEDIA:{fact_type}"
            if rule_tag not in triggered_rules:
                triggered_rules.append(rule_tag)
            if corroborated_count >= 2 or severe:
                action = max_action(action, GateAction.REDUCE)
                fragility += 20.0
                warnings.append(
                    f"[tier1_financial_media, corroborated={corroborated_count}] {summary}"
                )
            else:
                action = max_action(action, GateAction.WATCH)
                fragility += 10.0
                warnings.append(
                    f"[tier1_financial_media, corroborated={corroborated_count}] {summary}"
                )

        else:
            # unverified_rumor (or unknown tier): NEVER escalates to VETO or REDUCE; max WATCH tag only
            rule_tag = f"QUAL_UNVERIFIED_RUMOR:{fact_type}"
            if rule_tag not in triggered_rules:
                triggered_rules.append(rule_tag)
            action = max_action(action, GateAction.WATCH)
            fragility += 5.0
            warnings.append(f"[unverified_rumor] {summary}")

    fragility = min(100.0, round(fragility, 2))
    return GateResult(
        action=action,
        max_weight_cap=WEIGHT_CAPS[action],
        fragility_score=fragility,
        band=_fragility_band(fragility, action),
        veto_reasons=veto_reasons,
        warnings=warnings,
        triggered_rules=triggered_rules,
        combo_triggers=combo_triggers,
    )


def evaluate_gate(
    ledger: CanonicalFinancialLedger,
    qualitative_facts: dict[str, Any] | None = None,
    decision_at: str | None = None,
) -> tuple[GateResult, GateResult]:
    """Evaluate Stage 1 Survival & Governance Gate.

    Returns ``(quant_only_gate, augmented_gate)`` where:
    - ``quant_only_gate`` is computed strictly from PIT quantitative ledger periods
      and governance snapshot.
    - ``augmented_gate`` incorporates PIT-validated qualitative facts subject to
      source-tier gating (official_filing <= VETO, tier1_financial_media <= REDUCE,
      unverified_rumor <= WATCH).
    """
    effective_decision_at = decision_at if decision_at is not None else (ledger.as_of or None)
    periods = ledger.pit_periods(effective_decision_at)

    outcomes = run_all_quant_rules(ledger, periods, decision_at=effective_decision_at)
    quant_only_gate = _build_quant_gate(outcomes)
    if not periods and quant_only_gate.action == GateAction.PASS:
        quant_only_gate = GateResult(
            action=GateAction.WATCH,
            max_weight_cap=min(0.05, quant_only_gate.max_weight_cap),
            fragility_score=quant_only_gate.fragility_score,
            band=quant_only_gate.band,
            veto_reasons=list(quant_only_gate.veto_reasons),
            warnings=list(quant_only_gate.warnings)
            + ["DATA_MISSING: 无可用 PIT 财报期（pit_periods 为空），禁止默认 PASS，降级为 WATCH。"],
            triggered_rules=list(quant_only_gate.triggered_rules) + ["DATA_MISSING_PIT_PERIODS"],
            combo_triggers=list(quant_only_gate.combo_triggers),
        )
    elif periods and quant_only_gate.action == GateAction.PASS:
        latest_p = periods[-1]
        _core_num_fields = (
            "revenue",
            "operating_profit",
            "net_profit_parent",
            "ocf",
            "total_assets",
            "total_liabilities",
            "parent_equity",
            "monetary_funds",
            "short_term_debt",
        )
        sanitized_set = set(getattr(latest_p, "_sanitized_non_finite_fields", ()))
        non_finite_fields = [
            f
            for f in _core_num_fields
            if (
                f in sanitized_set
                or isinstance(getattr(latest_p, f, None), bool)
                or (
                    isinstance(getattr(latest_p, f, None), (int, float))
                    and not math.isfinite(float(getattr(latest_p, f)))
                )
            )
        ]
        if non_finite_fields:
            quant_only_gate = GateResult(
                action=GateAction.WATCH,
                max_weight_cap=min(0.05, quant_only_gate.max_weight_cap),
                fragility_score=max(20.0, quant_only_gate.fragility_score),
                band=_fragility_band(max(20.0, quant_only_gate.fragility_score), GateAction.WATCH),
                veto_reasons=list(quant_only_gate.veto_reasons),
                warnings=list(quant_only_gate.warnings)
                + [
                    f"DATA_NON_FINITE: 最新 PIT 财报期核心字段含非有限值（{', '.join(non_finite_fields)}），禁止静默 PASS，降级为 WATCH。"
                ],
                triggered_rules=list(quant_only_gate.triggered_rules) + ["DATA_NON_FINITE_CORE_FIELDS"],
                combo_triggers=list(quant_only_gate.combo_triggers),
            )
    if ledger.archetype == AccountingArchetype.FINANCIAL and quant_only_gate.action == GateAction.PASS:
        quant_only_gate = GateResult(
            action=quant_only_gate.action,
            max_weight_cap=min(0.05, quant_only_gate.max_weight_cap),
            fragility_score=quant_only_gate.fragility_score,
            band=quant_only_gate.band,
            veto_reasons=list(quant_only_gate.veto_reasons),
            warnings=list(quant_only_gate.warnings) + [
                "FINANCIAL_LIMITED_SCOPE: 金融分型跳过工业股杠杆/ROIC/FCF规则，在补充银行/险企专属指标（不良率、拨备覆盖率、CET1、NIM）前，默认单股仓位上限封顶 5.0%。"
            ],
            triggered_rules=list(quant_only_gate.triggered_rules),
            combo_triggers=list(quant_only_gate.combo_triggers),
        )
    augmented_gate = _apply_qualitative_facts(
        quant_only_gate,
        qualitative_facts,
        effective_decision_at,
    )
    if ledger.archetype == AccountingArchetype.FINANCIAL and augmented_gate.action == GateAction.PASS:
        augmented_gate = GateResult(
            action=augmented_gate.action,
            max_weight_cap=min(0.05, augmented_gate.max_weight_cap),
            fragility_score=augmented_gate.fragility_score,
            band=augmented_gate.band,
            veto_reasons=list(augmented_gate.veto_reasons),
            warnings=list(augmented_gate.warnings),
            triggered_rules=list(augmented_gate.triggered_rules),
            combo_triggers=list(augmented_gate.combo_triggers),
        )
    return quant_only_gate, augmented_gate
