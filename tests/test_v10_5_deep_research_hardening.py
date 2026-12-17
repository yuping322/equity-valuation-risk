"""Regression tests for v10.5 deep research, FQE scoring, memo rendering, exchange routing, and QA logic gates."""

from __future__ import annotations

import json
from pathlib import Path

from equity_valuation_risk.core.ledger import (
    AccountingArchetype,
    CanonicalFinancialLedger,
    FinancialPeriod,
    GovernanceSnapshot,
    MarketSnapshot,
)
from equity_valuation_risk.deep_research.bridge import ledger_to_fqe_facts
from equity_valuation_risk.deep_research.fqe import _score_from_ratio, evaluate_fqe
from equity_valuation_risk.deep_research.qa import run_qa
from equity_valuation_risk.presentation.research_memo import render_research_memo
from equity_valuation_risk.valuation.adapters.data_builder import infer_industry_routing


def test_score_from_ratio_lower_is_better_and_bs_score():
    assert _score_from_ratio(0.0, good=(0.0, 0.05), bad=(0.35, 0.6)) == 1.0
    assert _score_from_ratio(0.05, good=(0.0, 0.05), bad=(0.35, 0.6)) == 1.0
    assert _score_from_ratio(0.35, good=(0.0, 0.05), bad=(0.35, 0.6)) == 0.0
    mid = _score_from_ratio(0.20, good=(0.0, 0.05), bad=(0.35, 0.6))
    assert 0.45 < mid < 0.55

    payload = {
        "company": "NetCashCo",
        "ticker": "00728",
        "as_of_date": "2026-12-16",
        "currency": "HKD",
        "unit": "raw",
        "periods": [
            {
                "period": "2024-12-31", "revenue": 1000.0, "net_income": 100.0,
                "operating_cash_flow": 130.0, "capex": 40.0, "cash": 300.0,
                "total_debt": 50.0, "short_term_debt": 10.0, "goodwill": 0.0,
                "equity": 500.0, "total_assets": 800.0,
            },
            {
                "period": "2025-12-31", "revenue": 1100.0, "net_income": 110.0,
                "operating_cash_flow": 140.0, "capex": 40.0, "cash": 350.0,
                "total_debt": 40.0, "short_term_debt": 10.0, "goodwill": 0.0,
                "equity": 550.0, "total_assets": 850.0,
            },
        ],
        "governance": {"audit_opinion": "unqualified"},
        "one_off_adjustments": [],
    }
    res = evaluate_fqe(payload)
    assert res["verdict"]["scores"]["balance_sheet_quality"] == 1.0


def test_bridge_auto_qoe_interim_and_governance_not_hardcoded():
    ledger = CanonicalFinancialLedger(
        instrument_id="CN:600660.SH",
        symbol="600660.SH",
        name="福耀玻璃",
        market="CN",
        as_of="2026-12-16",
        archetype=AccountingArchetype.INDUSTRIAL,
        periods=[
            FinancialPeriod("2024-12-31", "2025-03-31", "2025-03-31", revenue=39000, net_profit_parent=7500, deducted_net_profit=7400, ocf=8500, capex=3000, total_assets=60000, parent_equity=35000),
            FinancialPeriod("2025-12-31", "2026-03-31", "2026-03-31", revenue=42000, net_profit_parent=8500, deducted_net_profit=7800, ocf=9200, capex=3200, total_assets=65000, parent_equity=39000),
            FinancialPeriod("2026-09-30", "2026-10-30", "2026-10-30", revenue=33000, net_profit_parent=6200, deducted_net_profit=6000, ocf=-500, capex=2000, total_assets=67000, parent_equity=41000),
        ],
        governance=GovernanceSnapshot(),
        market_data=MarketSnapshot(as_of="2026-12-16", price=56.5, shares_outstanding=2600, market_cap=146900),
    )
    facts = ledger_to_fqe_facts(ledger, decision_at="2026-12-16", annual_only=True)
    assert facts["governance"]["cfo_turnover_in_last_3y"] is None
    assert facts["governance"]["related_party_transactions_flag"] is None
    assert len(facts["one_off_adjustments"]) == 1
    assert facts["one_off_adjustments"][0]["amount"] == 700.0
    assert facts["latest_interim_period"]["period"] == "2026-09-30"
    res = evaluate_fqe(facts)
    rfs = res["red_flags"]["red_flags"] if isinstance(res["red_flags"], dict) else res["red_flags"]
    assert any(rf.get("rule_id") == "fq_interim_001" for rf in rfs)


def test_exchange_routing_guard_for_ice():
    mtype, weights, notes = infer_industry_routing("Finance", company_name="Intercontinental Exchange", symbol="ICE")
    assert mtype is None
    assert weights["dcf"] == 0.6
    assert any("交易所" in n for n in notes)


def test_memo_renders_implied_5y_fcf_cagr_and_cr3_pct():
    md = render_research_memo(
        subject={"ticker": "00728", "name": "中国电信", "as_of_date": "2026-12-16"},
        evr_verdict={
            "augmented_gate": {"action": "PASS", "max_weight_cap": 0.15, "fragility_score": 0.2, "band": "LOW"},
            "normalized": {"clean_roic": 0.12, "clean_nopat": 100.0, "clean_fcf": 90.0, "clean_net_debt": -50.0},
            "expectations": {"implied_5y_fcf_cagr": -0.032, "clean_epv_per_share": 6.5, "clean_asset_floor_per_share": 4.2},
        },
        cpe_market_map={
            "market_definition": {"scope": "电信", "geographic_scope": "中国", "value_chain_position": "运营商"},
            "overall_concentration": {"cr3_pct": 0.96, "cr5_pct": 0.99, "notes": "三家寡头"},
        },
    )
    assert "-3.2%" in md or "-3.20%" in md
    assert "CR3=96.0%" in md
    assert "CR3=0.96%" not in md


def test_qa_hard_logic_conflict_veto_gate(tmp_path: Path):
    (tmp_path / "subjective_thesis.json").write_text(
        json.dumps({"ic_recommendation": "BUY", "moat_strength": "wide", "moat_trend": "widening"}),
        encoding="utf-8",
    )
    (tmp_path / "valuation_v10_4_result.json").write_text(
        json.dumps({"market_outputs": {"upside": -0.692}}),
        encoding="utf-8",
    )
    rep = run_qa(tmp_path, write_report=False)
    assert rep["qa_verdict"] == "Fail"
    assert any("逻辑倒挂" in i["description"] and "-69.2%" in i["description"] for i in rep["issues"])
