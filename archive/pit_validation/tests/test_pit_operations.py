"""Unit tests for Step 1 (EVR Gatekeeper v3) & Step 2 (R1/R4 Paper Ledger & Rebalance Diff v3)."""

from __future__ import annotations

import pandas as pd

from tools.pit_validation.evr_gatekeeper import triage_watchlist
from tools.pit_validation.paper_tracker import compute_rebalance_diff, init_paper_ledger, mark_to_market


def _sample_panel() -> pd.DataFrame:
    rows = []
    for i in range(14):
        if i < 8:
            rating = "BUY-High"
        elif i < 10:
            rating = "WATCH"
        elif i < 12:
            rating = "HOLD"
        else:
            rating = "BUY-High"
        ind = f"IND_{i % 4}" if i < 12 else ("煤炭开采" if i == 12 else "医疗保健")
        pb = 1.8 + 0.05 * i if i < 12 else (2.5 if i == 12 else 1.8)
        prev_roe = 12.0 if i != 13 else 5.0
        rows.append({
            "ts_code": f"0000{i:02d}.SZ",
            "pit_name": f"测试股{i}",
            "industry": ind,
            "size_tier": "大盘(>=100亿)",
            "mcap_yi": 120.0 + i * 5,
            "pe_ttm": 12.0 + i,
            "pb": pb,
            "roe_ann": 12.0 + (i % 5),
            "prev_roe_ann": prev_roe,
            "prev_ocfps": 1.2,
            "kcf_to_ni_pct": 85.0 if rating != "WATCH" else 55.0,
            "kcf_yoy_pct": 10.0 if rating != "HOLD" else -20.0,
            "pit_rating": rating,
            "period_label": "2026Q3",
        })
    return pd.DataFrame(rows)


def test_evr_gatekeeper_triage_colors_and_v3_guardrails():
    p = _sample_panel()
    tri = triage_watchlist(
        p,
        ["000001.SZ", "000008.SZ", "000010.SZ", "000012.SZ", "000013.SZ", "999999.SZ"],
        use_v3_guard=True,
    ).set_index("ts_code")
    assert tri.loc["000001.SZ", "risk_signal"].startswith("GREEN")
    assert tri.loc["000008.SZ", "risk_signal"].startswith("RED")
    assert tri.loc["000010.SZ", "risk_signal"].startswith("YELLOW")
    # 000012.SZ is deep cyclical (煤炭开采) with PB=2.5 > 2.0 -> YELLOW cyclical guardrail warning
    assert "强周期" in tri.loc["000012.SZ", "risk_signal"]
    # 000013.SZ has prev_roe_ann=5.0 < 8.0 -> YELLOW 2Y stability warning
    assert "连续2年" in tri.loc["000013.SZ", "risk_signal"]
    assert tri.loc["999999.SZ", "risk_signal"].startswith("RED")


def test_paper_ledger_rebalance_diff_and_mtm_v3():
    p1 = _sample_panel()
    px_entry = {f"0000{i:02d}.SZ": 10.0 for i in range(14)}
    ledger = init_paper_ledger(
        p1, px_entry, "R1_TEST_v3", target_n=6, max_per_ind=2, entry_date="20261103", use_v3_guard=True
    )
    assert ledger["n_holdings"] == 6
    assert ledger["v3_dual_guard"] is True
    held_syms = {h["ts_code"] for h in ledger["holdings"]}
    # V3 guardrail-blocked stocks must never enter ledger
    assert "000012.SZ" not in held_syms
    assert "000013.SZ" not in held_syms

    # Next period: 000000.SZ drops to WATCH -> must be sold, others kept
    p2 = p1.copy()
    p2.loc[p2["ts_code"] == "000000.SZ", "pit_rating"] = "WATCH"
    diff = compute_rebalance_diff(
        ledger, p2, rebalance_date="20270506", target_n=6, max_per_ind=2, use_v3_guard=True
    )
    assert diff["new_n"] == 6
    assert "000000.SZ" not in diff["kept_symbols"]
    assert diff["kept_count"] >= 5

    # Mark to market (+10% on all stocks)
    px_now = {f"0000{i:02d}.SZ": 11.0 for i in range(14)}
    mtm = mark_to_market(ledger, px_now, asof_date="20261217")
    assert abs(mtm["mtm_ret_pct"].mean() - 10.0) < 1e-6


def test_paper_ledger_rounds_inf_to_none():
    p1 = _sample_panel()
    p1.loc[p1["ts_code"] == "000000.SZ", "pe_ttm"] = float("inf")
    px_entry = {f"0000{i:02d}.SZ": 10.0 for i in range(14)}
    ledger = init_paper_ledger(
        p1, px_entry, "R1_INF", target_n=8, max_per_ind=2, entry_date="20261103", use_v3_guard=True
    )
    for h in ledger["holdings"]:
        assert h["pe_ttm"] is None or abs(h["pe_ttm"]) < 1e9
