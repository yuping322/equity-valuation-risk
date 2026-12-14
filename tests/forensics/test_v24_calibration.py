"""Regression tests for Fundamental Forensics v2.4 real-data business-model calibrations."""

from __future__ import annotations

import sys
from pathlib import Path

from equity_valuation_risk.forensics.engine import (
    build_forensics_gate,
    canonical_peer_group,
    classify_sector_profile,
    compute_fragility_score,
    score_cash_debt_paradox,
)


def test_v24_defense_company_name_routing():
    # EastMoney tags 中航光电 as 电子设备-电子设备制造, but it is a core defense supplier
    prof = classify_sector_profile("电子设备-电子设备制造-电子设备制造", "中航光电")
    assert prof == "DEFENSE_SEASONAL"
    assert canonical_peer_group("电子设备-电子设备制造-电子设备制造", prof) == "国防军工"


def test_v24_peer_group_splits_agri_building_materials_airlines():
    assert canonical_peer_group("农林牧渔-农业-农产品加工", "STANDARD") == "农林牧渔与大宗加工"
    assert canonical_peer_group("食品饮料-白酒", "STANDARD") == "食品饮料与家电消费"
    assert canonical_peer_group("建材-其他建材-其他建材", "STANDARD") == "建筑材料"
    assert canonical_peer_group("房地产-房地产开发", "CONTRACT_HEAVY") == "房地产与工程建筑"
    prof_air = classify_sector_profile("交通运输-航空机场-航空", "中国东航")
    assert prof_air == "AIRLINE_LEASE"
    assert canonical_peer_group("交通运输-航空机场-航空", prof_air) == "航空运输"
    # Airports remain STANDARD in 交运与公用事业
    assert classify_sector_profile("交通运输-航空机场-机场", "上海机场") == "STANDARD"
    assert canonical_peer_group("交通运输-航空机场-机场", "STANDARD") == "交运与公用事业"


def test_v24_low_spread_trade_finance_dampens_cash_debt_paradox():
    # Genuine low-spread commodity trade-finance (yield spread <= 0.5%) should be strongly dampened
    low_spread = score_cash_debt_paradox(28.0, 36.0, interest_yield_spread_pct=-0.3)
    # Classic A-share fake-cash fraud (high debt cost vs tiny deposit yield, spread = 4.5%) stays high
    high_spread = score_cash_debt_paradox(28.0, 36.0, interest_yield_spread_pct=4.5)
    assert low_spread is not None and high_spread is not None
    assert low_spread < 25.0
    assert high_spread >= 70.0


def test_v24_hypergrowth_expansion_buffer_protects_clean_leaders_not_leveraged_burners():
    # Case A: Clean AI PCB hyper-growth leader (Rev +53.8%, positive OCF/NI=0.69, 0% GW, 56.9% debt)
    shennan_like = {
        "symbol": "002916.SZ",
        "name": "深南电路",
        "industry_name": "电子设备-电子元件-电子元件",
        "signals": {
            "revenue_growth_yoy_pct": 53.8,
            "ocf_ltm": 34.8e8,
            "net_income_ltm": 50.8e8,
            "ocf_to_net_income": 0.6857,
            "receivables_to_revenue_pct": 27.73,
            "ar_rev_scissors_pct": 12.33,
            "sloan_accrual_ratio_pct": 3.43,
            "inventory_to_assets_pct": 20.81,
            "inventory_growth_yoy_pct": 106.89,
            "inv_rev_scissors_pct": 53.05,
            "goodwill_to_equity_pct": 0.0,
            "other_receivables_to_assets_pct": 0.19,
            "cash_to_short_debt": 0.478,
            "cash_to_assets_pct": 2.36,
            "interest_debt_to_assets_pct": 20.15,
            "debt_to_assets_pct": 56.91,
            "st_delist_risk_score": 0.0,
        },
    }
    _, sc_a, det_a = compute_fragility_score(shennan_like)
    gate_a = build_forensics_gate(shennan_like, sc_a, det_a)
    assert sc_a < 45.0, f"Expected hyper-growth buffer to lower score below 45, got {sc_a}"
    assert gate_a["gate_action"] in ("PASS", "WATCH")

    # Case B: Leveraged cash-burning roll-up (Rev +32%, OCF=-53.6e8, GW 75.7%, Debt 84.2%) MUST stay VETO
    unis_like = {
        "symbol": "000938.SZ",
        "name": "紫光股份",
        "industry_name": "信息技术-计算机软件-其他软件服务",
        "signals": {
            "revenue_growth_yoy_pct": 32.1,
            "ocf_ltm": -53.6e8,
            "net_income_ltm": 30.5e8,
            "ocf_to_net_income": -1.755,
            "receivables_to_revenue_pct": 19.28,
            "ar_rev_scissors_pct": 32.88,
            "sloan_accrual_ratio_pct": 6.47,
            "inventory_to_assets_pct": 51.29,
            "inventory_growth_yoy_pct": 68.53,
            "inv_rev_scissors_pct": 36.41,
            "goodwill_to_equity_pct": 75.68,
            "other_receivables_to_assets_pct": 0.21,
            "cash_to_short_debt": 0.247,
            "cash_to_assets_pct": 5.95,
            "interest_debt_to_assets_pct": 26.06,
            "debt_to_assets_pct": 84.25,
            "st_delist_risk_score": 0.0,
        },
    }
    _, sc_b, det_b = compute_fragility_score(unis_like)
    gate_b = build_forensics_gate(unis_like, sc_b, det_b)
    assert sc_b >= 80.0
    assert gate_b["gate_action"] == "VETO"
