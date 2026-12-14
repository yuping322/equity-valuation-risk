"""Regression tests for Fundamental Forensics v2.6 (711-stock REDUCE & False-Negative audit fixes)."""

from __future__ import annotations

import sys
from pathlib import Path

from equity_valuation_risk.forensics.adapters.financial_fetcher import assemble_forensics_input
from equity_valuation_risk.forensics.engine import build_forensics_gate, compute_fragility_score


def test_v26_zero_short_debt_fields_absent_returns_9_99():
    bundle = {
        "code": "600241",
        "secucode": "600241.SH",
        "name": "时代万恒",
        "industry_name": "电气设备-电池",
        "fs_rows": [
            {
                "date": "2026-09-30",
                "revenue": 5e8,
                "net_income": 1e7,
                "operating_cash_flow": 2e7,
                "cash": 3e8,
                "short_loan": None,
                "noncurrent_liab_1year": None,
                "total_assets": 10e8,
                "total_liabilities": 2.3e8,
                "total_parent_equity": 7.7e8,
            }
        ],
    }
    inp = assemble_forensics_input(bundle, compute_trend=False)
    assert inp["signals"]["cash_to_short_debt"] == 9.99


def test_v26_extreme_insolvency_debt_90pct_plus_loss_never_slips_to_watch():
    # Case 1: Debt 95.1% + Net Loss (positive OCF) -> at least REDUCE (floor 56)
    gcl_like = {
        "symbol": "002506.SZ",
        "name": "协鑫集成",
        "industry_name": "电气设备-光伏设备",
        "signals": {
            "ocf_ltm": 4.2e8,
            "net_income_ltm": -12.3e8,
            "cash_to_short_debt": 0.92,
            "debt_to_assets_pct": 95.1,
            "goodwill_to_equity_pct": 3.5,
            "st_delist_risk_score": 0.0,
        },
    }
    _, sc1, det1 = compute_fragility_score(gcl_like)
    g1 = build_forensics_gate(gcl_like, sc1, det1)
    assert sc1 >= 56.0
    assert g1["gate_action"] in ("REDUCE", "VETO")

    # Case 2: Debt 91.3% + Net Loss + Neg OCF + Cash/SD 0.41 -> VETO (floor 70)
    wind_like = {
        "symbol": "688660.SH",
        "name": "电气风电",
        "industry_name": "电气设备-风电设备",
        "signals": {
            "ocf_ltm": -24.4e8,
            "net_income_ltm": -11.2e8,
            "cash_to_short_debt": 0.41,
            "debt_to_assets_pct": 91.3,
            "goodwill_to_equity_pct": 0.2,
            "st_delist_risk_score": 0.0,
        },
    }
    _, sc2, det2 = compute_fragility_score(wind_like)
    g2 = build_forensics_gate(wind_like, sc2, det2)
    assert sc2 >= 70.0
    assert g2["gate_action"] == "VETO"


def test_v26_extreme_goodwill_plus_high_debt_triggers_impairment_combo():
    # GW/Eq = 109.8% AND Debt = 77% -> triggers impairment_pressure_combo (REDUCE) even with positive OCF
    shuyu_like = {
        "symbol": "301017.SZ",
        "name": "漱玉平民",
        "industry_name": "医药生物-医药商业",
        "signals": {
            "ocf_ltm": 5.4e8,
            "net_income_ltm": 0.3e8,
            "ocf_to_net_income": 18.0,
            "cash_to_short_debt": 0.93,
            "debt_to_assets_pct": 77.0,
            "goodwill_to_equity_pct": 109.8,
            "st_delist_risk_score": 0.0,
        },
    }
    _, sc, det = compute_fragility_score(shuyu_like)
    g = build_forensics_gate(shuyu_like, sc, det)
    assert "impairment_pressure_combo" in det["combo_triggers"]
    assert g["gate_action"] in ("REDUCE", "VETO")
