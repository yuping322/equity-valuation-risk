"""Unit tests for industry cross-sectional percentile normalization (engine/peer_norm.py)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from equity_valuation_risk.forensics.engine.peer_norm import apply_cross_sectional_peer_normalization, canonical_peer_group


def _make_rec(sym: str, ind: str, abs_sc: float, ar: float, ocf_r: float, csd: float, debt: float, gate: str = "WATCH", veto: bool = False):
    return {
        "symbol": sym,
        "industry_name": ind,
        "sector_profile": "STANDARD",
        "fragility_score": abs_sc,
        "gate_action": gate,
        "is_blacklisted": veto,
        "combo_triggers": [],
        "signals": {
            "receivables_to_revenue_pct": ar,
            "cash_to_short_debt": csd,
            "debt_to_assets_pct": debt,
        },
        "point_scores": {"ocf_ni_risk": ocf_r},
    }


def test_canonical_peer_group_mapping():
    assert canonical_peer_group("信息技术-计算机软件", "STANDARD") == "软件AI与通信"
    assert canonical_peer_group("半导体-集成电路", "STANDARD") == "半导体与电子"
    assert canonical_peer_group("金融-银行", "FINANCIAL") == "金融"
    assert canonical_peer_group("国防与装备-航空装备", "DEFENSE_SEASONAL") == "国防军工"


def test_peer_norm_separates_leader_from_laggard_in_same_industry():
    """Within the same software peer group, cleanest peer gets relief and worst peer gets penalized."""
    recs = [
        _make_rec("S1", "信息技术-计算机软件", 35.0, ar=12.0, ocf_r=0.0, csd=5.0, debt=20.0, gate="PASS"),
        _make_rec("S2", "信息技术-计算机软件", 38.0, ar=25.0, ocf_r=15.0, csd=2.5, debt=35.0, gate="PASS"),
        _make_rec("S3", "信息技术-计算机软件", 42.0, ar=32.0, ocf_r=30.0, csd=1.8, debt=45.0, gate="WATCH"),
        _make_rec("S4", "信息技术-计算机软件", 46.0, ar=40.0, ocf_r=50.0, csd=1.1, debt=55.0, gate="WATCH"),
        _make_rec("S5", "信息技术-计算机软件", 52.0, ar=65.0, ocf_r=85.0, csd=0.4, debt=72.0, gate="WATCH"),
    ]
    out = apply_cross_sectional_peer_normalization(recs, min_peers=5)
    by_s = {r["symbol"]: r for r in out}

    assert by_s["S1"]["peer_context"]["peer_delta"] < 0
    assert by_s["S1"]["peer_adjusted_score"] < by_s["S1"]["fragility_score"]

    assert by_s["S5"]["peer_context"]["peer_delta"] > 0
    assert by_s["S5"]["peer_adjusted_score"] > by_s["S5"]["fragility_score"]
    assert by_s["S5"]["peer_adjusted_gate"] == "REDUCE"  # Elevated from WATCH -> REDUCE by peer tail!


def test_peer_norm_never_rescues_hard_veto():
    """Even if a hard VETO stock is the 'least bad' in a bankrupt sector, peer relief must be clamped at 0."""
    recs = [
        _make_rec("P1", "房地产-房地产开发", 72.0, ar=15.0, ocf_r=45.0, csd=0.35, debt=78.0, gate="VETO", veto=True),
        _make_rec("P2", "房地产-房地产开发", 80.0, ar=25.0, ocf_r=95.0, csd=0.15, debt=88.0, gate="VETO", veto=True),
        _make_rec("P3", "房地产-房地产开发", 85.0, ar=35.0, ocf_r=95.0, csd=0.10, debt=92.0, gate="VETO", veto=True),
        _make_rec("P4", "房地产-房地产开发", 90.0, ar=45.0, ocf_r=100.0, csd=0.05, debt=98.0, gate="VETO", veto=True),
        _make_rec("P5", "房地产-房地产开发", 95.0, ar=55.0, ocf_r=100.0, csd=0.03, debt=105.0, gate="VETO", veto=True),
    ]
    out = apply_cross_sectional_peer_normalization(recs, min_peers=5)
    assert out[0]["peer_context"]["peer_delta"] == 0.0
    assert out[0]["peer_adjusted_score"] == 72.0
    assert out[0]["peer_adjusted_gate"] == "VETO"
