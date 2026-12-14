"""Regression tests for Fundamental Forensics v2.7 final 1,211-stock polish."""

from __future__ import annotations

import sys
from pathlib import Path

from equity_valuation_risk.forensics.engine import (
    apply_cross_sectional_peer_normalization,
    build_forensics_gate,
    compute_fragility_score,
)


def test_v27_cash_debt_paradox_graduated_veto_vs_reduce():
    # Profitable, cash-generative processor with normal spread (1.23%) and score < 55 -> REDUCE, not VETO
    chenguang_like = {
        "symbol": "300138.SZ",
        "name": "晨光生物",
        "industry_name": "农林牧渔-农业-农产品加工",
        "signals": {
            "ocf_ltm": 2.3e8,
            "net_income_ltm": 3.35e8,
            "ocf_to_net_income": 0.688,
            "cash_to_short_debt": 0.663,
            "cash_to_assets_pct": 32.48,
            "interest_debt_to_assets_pct": 49.84,
            "interest_yield_spread_pct": 1.23,
            "receivables_to_revenue_pct": 8.0,
            "sloan_accrual_ratio_pct": 1.0,
            "goodwill_to_equity_pct": 0.02,
            "other_receivables_to_assets_pct": 0.5,
            "debt_to_assets_pct": 60.86,
            "st_delist_risk_score": 0.0,
        },
    }
    _, sc1, det1 = compute_fragility_score(chenguang_like)
    g1 = build_forensics_gate(chenguang_like, sc1, det1)
    assert "cash_debt_paradox_combo" in det1["combo_triggers"]
    assert g1["gate_action"] == "REDUCE"

    # Fake-cash profile with huge interest spread (3.8%) -> hard VETO
    fraud_like = {**chenguang_like, "signals": {**chenguang_like["signals"], "interest_yield_spread_pct": 3.8}}
    _, sc2, det2 = compute_fragility_score(fraud_like)
    g2 = build_forensics_gate(fraud_like, sc2, det2)
    assert g2["gate_action"] == "VETO"


def test_v27_peer_relief_never_rescues_extreme_90pct_debt_loss_out_of_reduce():
    # Even inside distressed Real Estate where other peers are worse, 97.5% debt + loss must NOT drop to WATCH
    recs = []
    for i in range(6):
        recs.append({
            "symbol": f"00000{i}.SZ",
            "industry_name": "房地产-房地产开发",
            "sector_profile": "CONTRACT_HEAVY",
            "signals": {"debt_to_assets_pct": 99.0, "cash_to_short_debt": 0.05, "net_income_ltm": -50e8},
            "point_scores": {"ocf_ni_risk": 100.0},
            "fragility_score": 88.0,
            "gate_action": "VETO",
            "is_blacklisted": True,
            "combo_triggers": ["solvency_liquidity_crunch_combo"],
        })
    recs.append({
        "symbol": "300621.SZ",
        "industry_name": "建筑-装修装饰",
        "sector_profile": "CONTRACT_HEAVY",
        "signals": {"debt_to_assets_pct": 97.53, "cash_to_short_debt": 1.32, "net_income_ltm": -6.09e8},
        "point_scores": {"ocf_ni_risk": 45.0},
        "fragility_score": 56.0,
        "gate_action": "REDUCE",
        "is_blacklisted": False,
        "combo_triggers": [],
    })
    apply_cross_sectional_peer_normalization(recs, min_peers=5)
    assert recs[-1]["peer_adjusted_gate"] == "REDUCE"
    assert recs[-1]["peer_adjusted_score"] >= 56.0
