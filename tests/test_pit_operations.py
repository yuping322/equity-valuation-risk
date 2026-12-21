"""Unit tests for Step 1 (EVR Gatekeeper) & Step 2 (R1/R4 Paper Ledger & Rebalance Diff)."""

from __future__ import annotations

import pandas as pd

from tools.pit_validation.evr_gatekeeper import triage_watchlist
from tools.pit_validation.paper_tracker import compute_rebalance_diff, init_paper_ledger, mark_to_market


def _sample_panel() -> pd.DataFrame:
    rows = []
    for i in range(12):
        rating = "BUY-High" if i < 8 else ("WATCH" if i < 10 else "HOLD")
        rows.append({
            "ts_code": f"0000{i:02d}.SZ",
            "pit_name": f"测试股{i}",
            "industry": f"IND_{i % 4}",
            "size_tier": "大盘(>=100亿)",
            "mcap_yi": 120.0 + i * 5,
            "pe_ttm": 12.0 + i,
            "pb": 1.8 + 0.1 * i,
            "roe_ann": 12.0 + (i % 5),
            "kcf_to_ni_pct": 85.0 if rating != "WATCH" else 55.0,
            "kcf_yoy_pct": 10.0 if rating != "HOLD" else -20.0,
            "pit_rating": rating,
            "period_label": "2026Q3",
        })
    return pd.DataFrame(rows)


def test_evr_gatekeeper_triage_colors():
    p = _sample_panel()
    tri = triage_watchlist(p, ["000001.SZ", "000008.SZ", "000010.SZ", "999999.SZ"]).set_index("ts_code")
    assert tri.loc["000001.SZ", "risk_signal"].startswith("GREEN")
    assert tri.loc["000008.SZ", "risk_signal"].startswith("RED")
    assert tri.loc["000010.SZ", "risk_signal"].startswith("YELLOW")
    assert tri.loc["999999.SZ", "risk_signal"].startswith("RED")


def test_paper_ledger_rebalance_diff_and_mtm():
    p1 = _sample_panel()
    px_entry = {f"0000{i:02d}.SZ": 10.0 for i in range(12)}
    ledger = init_paper_ledger(p1, px_entry, "R1_TEST", target_n=6, max_per_ind=2, entry_date="20261103")
    assert ledger["n_holdings"] == 6

    # Next period: 000000.SZ drops to WATCH -> must be sold, others kept
    p2 = p1.copy()
    p2.loc[p2["ts_code"] == "000000.SZ", "pit_rating"] = "WATCH"
    diff = compute_rebalance_diff(ledger, p2, rebalance_date="20270506", target_n=6, max_per_ind=2)
    assert diff["new_n"] == 6
    assert "000000.SZ" not in diff["kept_symbols"]
    assert diff["kept_count"] >= 5

    # Mark to market (+10% on all stocks)
    px_now = {f"0000{i:02d}.SZ": 11.0 for i in range(12)}
    mtm = mark_to_market(ledger, px_now, asof_date="20261217")
    assert abs(mtm["mtm_ret_pct"].mean() - 10.0) < 1e-6
