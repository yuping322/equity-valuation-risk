from __future__ import annotations

import ast
from pathlib import Path

import pytest

from equity_valuation_risk.core.gate import (
    RULE_AUDIT_RESTATEMENT_REGULATORY,
    RULE_BALANCE_SHEET_ST_REDLINE,
    RULE_CASH_DEBT_PARADOX,
    RULE_PLEDGE_LOCKUP_GOVERNANCE,
    RULE_PROFIT_OCF_SCISSORS,
    WEIGHT_CAPS,
    evaluate_gate,
)
from equity_valuation_risk.core.ledger import (
    AccountingArchetype,
    AuditOpinionType,
    CanonicalFinancialLedger,
    FinancialPeriod,
    GovernanceSnapshot,
)
from equity_valuation_risk.core.verdict import GateAction


def _healthy_period(
    report_period: str = "2024-12-31",
    known_at: str = "2025-04-20",
    **overrides,
) -> FinancialPeriod:
    base = {
        "report_period": report_period,
        "published_date": known_at,
        "known_at": known_at,
        "revenue": 1000.0,
        "operating_profit": 180.0,
        "net_profit_parent": 150.0,
        "deducted_net_profit": 145.0,
        "ocf": 160.0,
        "capex": 40.0,
        "da": 35.0,
        "monetary_funds": 400.0,
        "cash_and_equivalents_end": 380.0,
        "interest_income": 8.0,
        "interest_expense": 3.0,
        "short_term_debt": 40.0,
        "noncurrent_liab_1y": 10.0,
        "long_term_debt": 60.0,
        "accounts_receivable": 120.0,
        "contract_assets": 20.0,
        "other_receivables": 10.0,
        "inventory": 100.0,
        "total_assets": 2000.0,
        "total_liabilities": 700.0,
        "parent_equity": 1300.0,
        "audit_opinion": AuditOpinionType.STANDARD_UNQUALIFIED,
    }
    base.update(overrides)
    return FinancialPeriod(**base)


def _make_ledger(
    periods: list[FinancialPeriod] | None = None,
    governance: GovernanceSnapshot | None = None,
    archetype: AccountingArchetype = AccountingArchetype.INDUSTRIAL,
    as_of: str = "2025-05-01",
) -> CanonicalFinancialLedger:
    if periods is None:
        periods = [
            _healthy_period(report_period="2023-12-31", known_at="2024-04-20", revenue=900.0),
            _healthy_period(report_period="2024-12-31", known_at="2025-04-20", revenue=1000.0),
        ]
    return CanonicalFinancialLedger(
        instrument_id="CN:600519",
        symbol="600519.SH",
        name="Sample Corp",
        as_of=as_of,
        archetype=archetype,
        periods=periods,
        governance=governance or GovernanceSnapshot(),
    )


def test_healthy_company_passes_gate():
    ledger = _make_ledger()
    quant, aug = evaluate_gate(ledger, decision_at="2025-05-01")
    assert quant.action == GateAction.PASS
    assert quant.max_weight_cap == WEIGHT_CAPS[GateAction.PASS] == 1.0
    assert quant.fragility_score == 0.0
    assert quant.band == "LOW"
    assert quant.triggered_rules == []
    assert aug == quant


def test_cash_debt_paradox_resonance_triggers_veto_and_reduce():
    prev = _healthy_period(
        report_period="2023-12-31",
        known_at="2024-04-20",
        monetary_funds=1000.0,
        cash_and_equivalents_end=450.0,
        interest_income=5.0,
        short_term_debt=800.0,
        noncurrent_liab_1y=100.0,
        total_assets=2500.0,
    )
    curr = _healthy_period(
        report_period="2024-12-31",
        known_at="2025-04-20",
        monetary_funds=1000.0,
        cash_and_equivalents_end=450.0,  # 55% non-cash gap
        interest_income=5.0,  # 0.5% implied yield (< 0.8%)
        short_term_debt=750.0,
        noncurrent_liab_1y=100.0,  # 85% of monetary funds
        total_assets=2500.0,
    )
    quant, _ = evaluate_gate(_make_ledger(periods=[prev, curr]), decision_at="2025-05-01")
    assert RULE_CASH_DEBT_PARADOX in quant.triggered_rules
    assert quant.action == GateAction.VETO
    assert quant.max_weight_cap == 0.0
    assert quant.veto_reasons


def test_time_deposit_white_sample_anti_false_positive():
    """Cash-rich company with 6m+ time deposits has high non-cash-equivalent gap,
    high implied interest yield (>= 1.5%), and low short-term debt — MUST NOT trigger.
    """
    prev = _healthy_period(
        report_period="2023-12-31",
        known_at="2024-04-20",
        monetary_funds=1200.0,
        cash_and_equivalents_end=400.0,  # 67% in 6m+ time deposits
        interest_income=26.0,  # ~2.17% yield
        short_term_debt=30.0,
        noncurrent_liab_1y=10.0,
        total_assets=2600.0,
    )
    curr = _healthy_period(
        report_period="2024-12-31",
        known_at="2025-04-20",
        monetary_funds=1300.0,
        cash_and_equivalents_end=450.0,  # 65% in 6m+ time deposits
        interest_income=28.0,  # 2.24% implied yield (>= 1.5%)
        short_term_debt=25.0,
        noncurrent_liab_1y=5.0,
        total_assets=2800.0,
    )
    quant, _ = evaluate_gate(_make_ledger(periods=[prev, curr]), decision_at="2025-05-01")
    assert RULE_CASH_DEBT_PARADOX not in quant.triggered_rules
    assert quant.action == GateAction.PASS
    assert quant.max_weight_cap == 1.0


def test_profit_ocf_scissors_triggers():
    prev = _healthy_period(
        report_period="2023-12-31",
        known_at="2024-04-20",
        revenue=1000.0,
        deducted_net_profit=120.0,
        ocf=30.0,
        accounts_receivable=150.0,
        contract_assets=50.0,
        inventory=100.0,  # WC = 300
    )
    curr = _healthy_period(
        report_period="2024-12-31",
        known_at="2025-04-20",
        revenue=1100.0,  # +10% revenue growth
        deducted_net_profit=150.0,
        ocf=20.0,  # cumulative OCF/deducted_NP = 50/270 = 0.185 (< 0.25)
        accounts_receivable=260.0,
        contract_assets=90.0,
        inventory=160.0,  # WC = 510 (+70% vs +10% rev => +60% gap)
    )
    quant, _ = evaluate_gate(_make_ledger(periods=[prev, curr]), decision_at="2025-05-01")
    assert RULE_PROFIT_OCF_SCISSORS in quant.triggered_rules
    assert quant.action == GateAction.REDUCE
    assert quant.max_weight_cap == 0.02


def test_audit_opinion_qualified_and_emphasis():
    # QUALIFIED -> VETO
    p_qual = _healthy_period(audit_opinion=AuditOpinionType.QUALIFIED)
    quant_qual, _ = evaluate_gate(_make_ledger(periods=[p_qual]), decision_at="2025-05-01")
    assert RULE_AUDIT_RESTATEMENT_REGULATORY in quant_qual.triggered_rules
    assert quant_qual.action == GateAction.VETO

    # UNQUALIFIED_WITH_EMPHASIS -> WATCH
    p_emp = _healthy_period(audit_opinion=AuditOpinionType.UNQUALIFIED_WITH_EMPHASIS)
    quant_emp, _ = evaluate_gate(_make_ledger(periods=[p_emp]), decision_at="2025-05-01")
    assert RULE_AUDIT_RESTATEMENT_REGULATORY in quant_emp.triggered_rules
    assert quant_emp.action == GateAction.WATCH
    assert quant_emp.max_weight_cap == 0.05


def test_restatement_benign_anti_false_positive_vs_malicious():
    # Benign common_control_merger restatement MUST NOT trigger
    p_benign = _healthy_period(
        restatement_equity_diff=-200.0,
        restatement_net_profit_diff=-40.0,
        restatement_reason="common_control_merger",
    )
    quant_benign, _ = evaluate_gate(_make_ledger(periods=[p_benign]), decision_at="2025-05-01")
    assert RULE_AUDIT_RESTATEMENT_REGULATORY not in quant_benign.triggered_rules
    assert quant_benign.action == GateAction.PASS

    # Benign accounting_standard_change restatement MUST NOT trigger
    p_std = _healthy_period(
        restatement_equity_diff=-150.0,
        restatement_net_profit_diff=-30.0,
        restatement_reason="accounting_standard_change",
    )
    quant_std, _ = evaluate_gate(_make_ledger(periods=[p_std]), decision_at="2025-05-01")
    assert RULE_AUDIT_RESTATEMENT_REGULATORY not in quant_std.triggered_rules
    assert quant_std.action == GateAction.PASS

    # Non-benign material negative restatement MUST trigger
    p_bad = _healthy_period(
        restatement_equity_diff=-150.0,  # ~11.5% of parent_equity
        restatement_net_profit_diff=-25.0,  # ~16.7% of net_profit_parent
        restatement_reason="prior_period_accounting_error",
    )
    quant_bad, _ = evaluate_gate(_make_ledger(periods=[p_bad]), decision_at="2025-05-01")
    assert RULE_AUDIT_RESTATEMENT_REGULATORY in quant_bad.triggered_rules
    assert quant_bad.action == GateAction.REDUCE


def test_regulatory_investigation_veto_and_inquiry_letters():
    gov_veto = GovernanceSnapshot(
        regulatory_measures=[{"type": "filing_investigation", "authority": "CSRC"}],
    )
    quant_veto, _ = evaluate_gate(_make_ledger(governance=gov_veto), decision_at="2025-05-01")
    assert RULE_AUDIT_RESTATEMENT_REGULATORY in quant_veto.triggered_rules
    assert quant_veto.action == GateAction.VETO

    gov_watch = GovernanceSnapshot(
        inquiry_letters=[{"date": "2025-04-01", "topic": "annual_report_inquiry"}],
        auditor_changed_recently=True,
    )
    quant_watch, _ = evaluate_gate(_make_ledger(governance=gov_watch), decision_at="2025-05-01")
    assert RULE_AUDIT_RESTATEMENT_REGULATORY in quant_watch.triggered_rules
    assert quant_watch.action in {GateAction.WATCH, GateAction.REDUCE}


def test_balance_sheet_st_redline_and_financial_archetype_handling():
    # *ST -> VETO
    quant_st, _ = evaluate_gate(
        _make_ledger(governance=GovernanceSnapshot(is_st=True)),
        decision_at="2025-05-01",
    )
    assert RULE_BALANCE_SHEET_ST_REDLINE in quant_st.triggered_rules
    assert quant_st.action == GateAction.VETO

    # Negative parent equity -> VETO
    p_neg_eq = _healthy_period(parent_equity=-50.0)
    quant_neg, _ = evaluate_gate(_make_ledger(periods=[p_neg_eq]), decision_at="2025-05-01")
    assert RULE_BALANCE_SHEET_ST_REDLINE in quant_neg.triggered_rules
    assert quant_neg.action == GateAction.VETO

    # Industrial liquidity collapse: cash/short_debt < 0.35 & debt/assets > 75%
    p_distress = _healthy_period(
        monetary_funds=100.0,
        cash_and_equivalents_end=80.0,
        short_term_debt=400.0,
        noncurrent_liab_1y=100.0,  # cash/short_debt = 0.16
        total_assets=2000.0,
        total_liabilities=1600.0,  # debt/assets = 80%
        parent_equity=400.0,
    )
    quant_ind, _ = evaluate_gate(
        _make_ledger(periods=[p_distress], archetype=AccountingArchetype.INDUSTRIAL),
        decision_at="2025-05-01",
    )
    assert RULE_BALANCE_SHEET_ST_REDLINE in quant_ind.triggered_rules
    assert quant_ind.action in {GateAction.REDUCE, GateAction.VETO}

    # Same high leverage on FINANCIAL archetype -> skips industrial debt/cash rules
    quant_fin, _ = evaluate_gate(
        _make_ledger(periods=[p_distress], archetype=AccountingArchetype.FINANCIAL),
        decision_at="2025-05-01",
    )
    assert RULE_BALANCE_SHEET_ST_REDLINE not in quant_fin.triggered_rules
    assert quant_fin.action == GateAction.PASS


def test_pledge_lockup_governance_and_tunneling():
    # High pledge near liquidation + 60d drawdown feedback loop -> VETO
    gov_pledge = GovernanceSnapshot(
        pledge_ratio_pct=65.0,
        pledge_near_liquidation_pct=25.0,
        price_drawdown_60d_pct=-32.0,
    )
    quant_pledge, _ = evaluate_gate(_make_ledger(governance=gov_pledge), decision_at="2025-05-01")
    assert RULE_PLEDGE_LOCKUP_GOVERNANCE in quant_pledge.triggered_rules
    assert quant_pledge.action == GateAction.VETO

    # Massive lockup unlock + major holder reduction -> REDUCE
    gov_unlock = GovernanceSnapshot(
        lockup_unlock_30d_pct=25.0,
        lockup_unlock_adv_multiple=18.0,
        major_holder_reduction_pct=3.5,
    )
    quant_unlock, _ = evaluate_gate(_make_ledger(governance=gov_unlock), decision_at="2025-05-01")
    assert RULE_PLEDGE_LOCKUP_GOVERNANCE in quant_unlock.triggered_rules
    assert quant_unlock.action == GateAction.REDUCE

    # High other receivables (15% of total assets -> tunneling signal) -> REDUCE
    p_tunnel = _healthy_period(other_receivables=300.0, total_assets=2000.0)
    quant_tunnel, _ = evaluate_gate(_make_ledger(periods=[p_tunnel]), decision_at="2025-05-01")
    assert RULE_PLEDGE_LOCKUP_GOVERNANCE in quant_tunnel.triggered_rules
    assert quant_tunnel.action == GateAction.REDUCE


def test_qualitative_source_tier_gating_all_three_tiers():
    ledger = _make_ledger()

    # 1. official_filing -> allowed to escalate all the way to VETO
    official_facts = {
        "accounting_facts": [
            {
                "source_tier": "official_filing",
                "fact_type": "pledged_deposit_for_controlling_shareholder",
                "severity": "critical",
                "summary": "RMB 1.2B time deposits pledged for controlling shareholder debt",
                "known_at": "2025-04-28",
            }
        ],
        "event_facts": [],
    }
    quant1, aug1 = evaluate_gate(ledger, qualitative_facts=official_facts, decision_at="2025-05-01")
    assert quant1.action == GateAction.PASS
    assert aug1.action == GateAction.VETO
    assert aug1.max_weight_cap == 0.0
    assert aug1.veto_reasons

    # 2. tier1_financial_media (corroborated >= 2 or major severity) -> max REDUCE, NEVER VETO
    media_facts = {
        "accounting_facts": [],
        "event_facts": [
            {
                "source_tier": "tier1_financial_media",
                "fact_type": "csrc_investigation",
                "severity": "veto",  # even if tagged veto/critical, tier caps at REDUCE
                "corroborated_count": 3,
                "summary": "Caixin & Yicai report potential CSRC inquiry into channel stuffing",
                "known_at": "2025-04-29",
            }
        ],
    }
    quant2, aug2 = evaluate_gate(ledger, qualitative_facts=media_facts, decision_at="2025-05-01")
    assert quant2.action == GateAction.PASS
    assert aug2.action == GateAction.REDUCE
    assert aug2.max_weight_cap == 0.02
    assert aug2.veto_reasons == []
    assert aug2.warnings

    # 3. unverified_rumor -> NEVER escalates to VETO or REDUCE; max WATCH only
    rumor_facts = {
        "accounting_facts": [],
        "event_facts": [
            {
                "source_tier": "unverified_rumor",
                "fact_type": "debt_default",
                "severity": "critical",
                "corroborated_count": 5,
                "summary": "Forum rumor claiming imminent commercial paper default",
                "known_at": "2025-04-30",
            }
        ],
    }
    quant3, aug3 = evaluate_gate(ledger, qualitative_facts=rumor_facts, decision_at="2025-05-01")
    assert quant3.action == GateAction.PASS
    assert aug3.action == GateAction.WATCH
    assert aug3.max_weight_cap == 0.05
    assert aug3.veto_reasons == []
    assert any("[unverified_rumor]" in w for w in aug3.warnings)


def test_pit_enforcement_rejects_future_qualitative_facts_and_filters_future_periods():
    # Future period (known_at > decision_at) must not contaminate quant_only_gate
    clean_p = _healthy_period(report_period="2023-12-31", known_at="2024-04-20")
    future_bad_p = _healthy_period(
        report_period="2024-12-31",
        known_at="2025-05-15",  # after decision_at
        audit_opinion=AuditOpinionType.DISCLAIMER,
    )
    ledger = _make_ledger(periods=[clean_p, future_bad_p], as_of="2025-05-01")
    quant, _ = evaluate_gate(ledger, decision_at="2025-05-01")
    assert quant.action == GateAction.PASS

    # Future qualitative fact -> fail-closed ValueError
    future_facts = {
        "accounting_facts": [],
        "event_facts": [
            {
                "source_tier": "official_filing",
                "fact_type": "csrc_investigation",
                "severity": "critical",
                "summary": "Post-decision investigation notice",
                "known_at": "2025-05-02",
            }
        ],
    }
    with pytest.raises(ValueError, match="PIT violation"):
        evaluate_gate(ledger, qualitative_facts=future_facts, decision_at="2025-05-01")


def test_zero_pollution_imports_in_core_gate():
    forbidden = {
        "matplotlib",
        "mcp",
        "requests",
        "akshare",
        "agent_bridge",
        "presentation",
        "providers",
    }
    gate_dir = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "equity_valuation_risk"
        / "core"
        / "gate"
    )
    py_files = list(gate_dir.glob("*.py"))
    assert len(py_files) >= 3

    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top not in forbidden, f"Forbidden import {alias.name} in {path.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                parts = set(node.module.split("."))
                assert not (parts & forbidden), f"Forbidden import {node.module} in {path.name}"
