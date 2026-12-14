"""Regression tests for Fundamental Forensics v2.5 711-stock red-team hardening."""

from __future__ import annotations

import sys
from pathlib import Path

from equity_valuation_risk.forensics.engine import (
    apply_cross_sectional_peer_normalization,
    build_forensics_gate,
    canonical_peer_group,
    compute_fragility_score,
)


def test_v25_peer_delta_never_promotes_non_veto_to_veto():
    # A moderate-debt company with abs_score=67.5 (REDUCE) that lags its peers
    # MUST NOT be promoted to hard VETO solely by positive peer_delta.
    records = []
    for i in range(6):
        records.append({
            "symbol": f"60000{i}.SH",
            "industry_name": "机械设备-通用设备",
            "sector_profile": "STANDARD",
            "signals": {
                "receivables_to_revenue_pct": 10.0,
                "ar_rev_scissors_pct": 0.0,
                "sloan_accrual_ratio_pct": 0.0,
                "inventory_growth_yoy_pct": 5.0,
                "inv_rev_scissors_pct": 0.0,
                "goodwill_to_equity_pct": 0.0,
                "other_receivables_to_assets_pct": 0.5,
                "cash_to_short_debt": 3.0,
                "debt_to_assets_pct": 30.0,
            },
            "point_scores": {"ocf_ni_risk": 0.0},
            "fragility_score": 5.0,
            "gate_action": "PASS",
            "is_blacklisted": False,
            "combo_triggers": [],
        })
    # Add laggard at abs=67.5 (REDUCE, not VETO)
    records.append({
        "symbol": "688308.SH",
        "industry_name": "机械设备-金属制品",
        "sector_profile": "STANDARD",
        "signals": {
            "receivables_to_revenue_pct": 40.0,
            "ar_rev_scissors_pct": 30.0,
            "sloan_accrual_ratio_pct": 12.0,
            "inventory_growth_yoy_pct": 50.0,
            "inv_rev_scissors_pct": 35.0,
            "goodwill_to_equity_pct": 0.0,
            "other_receivables_to_assets_pct": 1.0,
            "cash_to_short_debt": 0.55,
            "debt_to_assets_pct": 40.0,
        },
        "point_scores": {"ocf_ni_risk": 100.0},
        "fragility_score": 67.5,
        "gate_action": "REDUCE",
        "is_blacklisted": False,
        "combo_triggers": ["working_capital_deterioration_combo"],
    })

    apply_cross_sectional_peer_normalization(records, min_peers=5)
    laggard = records[-1]
    assert laggard["peer_adjusted_gate"] == "REDUCE"
    assert laggard["peer_adjusted_score"] < 70.0


def test_v25_cash_fortress_caps_single_wc_combo_at_watch():
    # Clean cash-fortress tech leader (Cash/SD=20x, Debt=21.7%, GW=3.4%) with WC combo & score < 55 -> WATCH
    payload = {
        "symbol": "688012.SH",
        "name": "中微公司",
        "industry_name": "电子设备-半导体-集成电路",
        "signals": {
            "revenue_growth_yoy_pct": 28.08,
            "ocf_ltm": 8.9e8,
            "net_income_ltm": 50.3e8,
            "ocf_to_net_income": 0.177,
            "receivables_to_revenue_pct": 25.0,
            "ar_rev_scissors_pct": 55.0,
            "sloan_accrual_ratio_pct": 10.0,
            "inventory_to_assets_pct": 18.0,
            "inventory_growth_yoy_pct": 20.0,
            "inv_rev_scissors_pct": 5.0,
            "goodwill_to_equity_pct": 3.4,
            "other_receivables_to_assets_pct": 0.5,
            "cash_to_short_debt": 20.2,
            "debt_to_assets_pct": 21.7,
            "st_delist_risk_score": 0.0,
        },
    }
    _, sc, det = compute_fragility_score(payload)
    gate = build_forensics_gate(payload, sc, det)
    assert "working_capital_deterioration_combo" in det["combo_triggers"]
    assert sc < 55.0
    assert gate["gate_action"] == "WATCH"


def test_v25_full_shenwan_industry_coverage():
    assert canonical_peer_group("交运设备-轨道交通设备-轨道交通设备", "STANDARD") == "汽车与高端机械"
    assert canonical_peer_group("交运设备-其他交运设备-其他交运设备", "STANDARD") == "汽车与高端机械"
    assert canonical_peer_group("休闲、生活及专业服务-专业服务-其他专业服务", "STANDARD") == "商贸传媒与综合服务"
    assert canonical_peer_group("休闲、生活及专业服务-休闲服务-景区", "STANDARD") == "商贸传媒与综合服务"
    assert canonical_peer_group("休闲、生活及专业服务-休闲服务-餐饮", "STANDARD") == "商贸传媒与综合服务"
