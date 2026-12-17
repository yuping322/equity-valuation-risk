"""Unit tests for Fundamental Forensics v2.8 gate polish, 16 tri-market peer groups, and percentile flags."""

from __future__ import annotations

import math

import pytest

from equity_valuation_risk.forensics.engine import (
    apply_cross_sectional_peer_normalization,
    build_forensics_gate,
    canonical_peer_group,
    compute_fragility_score,
)
from equity_valuation_risk.forensics.engine.peer_norm import (
    evaluate_peer_percentile_flags,
)

# ---------------------------------------------------------------------------
# 1. Gate v2.8 anti-false-VETO polish (cash_debt_paradox_combo OCF guard)
# ---------------------------------------------------------------------------


def test_v28_strong_ocf_cash_debt_paradox_stays_reduce_not_veto():
    """Strong-OCF company (ocf_ni_risk=0) with cash_debt_paradox_combo stays REDUCE, not VETO."""
    bohui_like = {
        "symbol": "300839.SZ",
        "name": "博汇股份",
        "industry_name": "化工-化学制品",
        "signals": {
            "ocf_ltm": 1.6e8,
            "net_income_ltm": 0.7e8,
            "ocf_to_net_income": 2.28,
            "receivables_to_revenue_pct": 5.0,
            "sloan_accrual_ratio_pct": -5.0,
            "inventory_growth_yoy_pct": 5.0,
            "goodwill_to_equity_pct": 0.0,
            "other_receivables_to_assets_pct": 0.5,
            "cash_to_short_debt": 0.665,
            "cash_to_assets_pct": 30.0,
            "interest_debt_to_assets_pct": 48.0,
            "interest_yield_spread_pct": 2.8,
            "debt_to_assets_pct": 64.6,
            "st_delist_risk_score": 0.0,
        },
    }
    _, sc, det = compute_fragility_score(bohui_like)
    gate = build_forensics_gate(bohui_like, sc, det)
    assert "cash_debt_paradox_combo" in det["combo_triggers"]
    assert det["point_scores"]["ocf_ni_risk"] == 0.0
    assert gate["gate_action"] == "REDUCE"
    assert gate["is_blacklisted"] is False


def test_v28_cash_debt_paradox_high_score_still_requires_ocf_deterioration():
    """Even with score >= reduce_score (55) and high spread, ocf_ni_risk < 45 must not hard-VETO."""
    payload = {
        "symbol": "300839.SZ",
        "name": "StrongOCFCorp",
        "industry_name": "化工-化学制品",
        "signals": {"interest_yield_spread_pct": 3.5},
    }
    details_healthy_ocf = {
        "sector_profile": "STANDARD",
        "point_scores": {"ocf_ni_risk": 30.0, "cash_debt_paradox": 90.0},
        "combo_triggers": ["cash_debt_paradox_combo"],
        "subscores": {},
        "confidence": "HIGH",
        "missing_dimensions": [],
    }
    gate_no_veto = build_forensics_gate(payload, 58.0, details_healthy_ocf)
    assert gate_no_veto["gate_action"] == "REDUCE"
    assert gate_no_veto["veto_reasons"] == []

    # Same score & combo, but OCF deteriorates (ocf_ni_risk == 45.0) -> hard VETO
    details_weak_ocf = {
        **details_healthy_ocf,
        "point_scores": {"ocf_ni_risk": 45.0, "cash_debt_paradox": 90.0},
    }
    gate_veto = build_forensics_gate(payload, 58.0, details_weak_ocf)
    assert gate_veto["gate_action"] == "VETO"
    assert "combo: cash_debt_paradox_combo" in gate_veto["veto_reasons"]


def test_v28_cash_debt_paradox_spread_and_severe_ocf_branches():
    """Verify exact v2.8 branch thresholds: spread>=2.5 + ocf>=45 at score>=40, and ocf>=65 at score>=45."""
    base_details = {
        "sector_profile": "STANDARD",
        "combo_triggers": ["cash_debt_paradox_combo"],
        "subscores": {},
        "confidence": "HIGH",
        "missing_dimensions": [],
    }

    # Spread 2.4 (< 2.5) at score=42 and ocf=50 -> stays REDUCE
    g_low_spread = build_forensics_gate(
        {"symbol": "A", "signals": {"interest_yield_spread_pct": 2.4}},
        42.0,
        {**base_details, "point_scores": {"ocf_ni_risk": 50.0}},
    )
    assert g_low_spread["gate_action"] == "REDUCE"

    # Spread 2.5 (>= 2.5) at score=40 and ocf=45 -> escalates to VETO
    g_high_spread = build_forensics_gate(
        {"symbol": "A", "signals": {"interest_yield_spread_pct": 2.5}},
        40.0,
        {**base_details, "point_scores": {"ocf_ni_risk": 45.0}},
    )
    assert g_high_spread["gate_action"] == "VETO"

    # Severe OCF deterioration (ocf=65) at score=45 without spread -> escalates to VETO
    g_severe_ocf = build_forensics_gate(
        {"symbol": "B", "signals": {}},
        45.0,
        {**base_details, "point_scores": {"ocf_ni_risk": 65.0}},
    )
    assert g_severe_ocf["gate_action"] == "VETO"


# ---------------------------------------------------------------------------
# 2. Shenwan '综合' mapping & 16 tri-market CN/HK/US canonical peer groups
# ---------------------------------------------------------------------------


def test_v28_shenwan_conglomerate_maps_to_service_group():
    assert canonical_peer_group("综合-综合-综合", "STANDARD") == "商贸传媒与综合服务"
    assert canonical_peer_group("综合", "STANDARD") == "商贸传媒与综合服务"


@pytest.mark.parametrize(
    ("industry_name", "sector_profile", "gics_subindustry", "expected"),
    [
        # New group 1: 金融基础设施与交易所
        ("金融-多元金融-交易所", "FINANCIAL", "", "金融基础设施与交易所"),
        ("金融信息基础设施", "STANDARD", "", "金融基础设施与交易所"),
        ("", "FINANCIAL", "Financial Exchanges & Data", "金融基础设施与交易所"),
        ("Exchanges", "STANDARD", "", "金融基础设施与交易所"),
        ("", "FINANCIAL", "Rating Agencies", "金融基础设施与交易所"),
        # Regular banks remain in 金融
        ("金融-银行", "FINANCIAL", "Diversified Banks", "金融"),
        # New group 2: 云软件与SaaS平台
        ("计算机-软件开发", "STANDARD", "", "云软件与SaaS平台"),
        ("", "STANDARD", "Application Software", "云软件与SaaS平台"),
        ("", "STANDARD", "Systems Software", "云软件与SaaS平台"),
        ("Enterprise SaaS", "STANDARD", "", "云软件与SaaS平台"),
        ("Cloud Software", "STANDARD", "", "云软件与SaaS平台"),
        # Existing CN software/IT label stays backward-compatible
        ("信息技术-计算机软件", "STANDARD", "", "软件AI与通信"),
        # New group 3: 创新药与未盈利Biotech
        ("医药生物-生物制品", "STANDARD", "", "创新药与未盈利Biotech"),
        ("医药-创新药", "STANDARD", "", "创新药与未盈利Biotech"),
        ("", "STANDARD", "Biotechnology", "创新药与未盈利Biotech"),
        ("", "STANDARD", "Pharmaceuticals", "创新药与未盈利Biotech"),
        # Medical devices remain in 医药生物
        ("医药生物-医疗器械", "STANDARD", "", "医药生物"),
        # New group 4: 住宅建筑与轻资产开发
        ("建筑-住宅建筑", "CONTRACT_HEAVY", "", "住宅建筑与轻资产开发"),
        ("", "CONTRACT_HEAVY", "Homebuilding", "住宅建筑与轻资产开发"),
        ("", "STANDARD", "Residential Construction", "住宅建筑与轻资产开发"),
        # Heavy real estate / engineering stays in 房地产与工程建筑
        ("房地产-房地产开发", "CONTRACT_HEAVY", "", "房地产与工程建筑"),
    ],
)
def test_canonical_peer_group_16_trimarket_routing(
    industry_name: str,
    sector_profile: str,
    gics_subindustry: str,
    expected: str,
):
    assert canonical_peer_group(industry_name, sector_profile, gics_subindustry) == expected


def test_cross_sectional_peer_norm_uses_gics_subindustry():
    """apply_cross_sectional_peer_normalization routes records carrying gics_subindustry into new groups."""
    recs = [
        {
            "symbol": f"SAAS{i}",
            "industry_name": "",
            "gics_subindustry": "Application Software",
            "sector_profile": "STANDARD",
            "fragility_score": 25.0 + i * 5.0,
            "gate_action": "PASS",
            "is_blacklisted": False,
            "combo_triggers": [],
            "signals": {
                "receivables_to_revenue_pct": 10.0 + i * 8.0,
                "cash_to_short_debt": 5.0 - i * 0.8,
                "debt_to_assets_pct": 20.0 + i * 7.0,
            },
            "point_scores": {"ocf_ni_risk": i * 10.0},
        }
        for i in range(5)
    ]
    out = apply_cross_sectional_peer_normalization(recs, min_peers=5)
    assert all(r["peer_context"]["peer_group"] == "云软件与SaaS平台" for r in out)
    assert out[0]["peer_context"]["peer_delta"] < 0
    assert out[-1]["peer_context"]["peer_delta"] > 0


# ---------------------------------------------------------------------------
# 3. evaluate_peer_percentile_flags (Mid-Rank pct + MAD z-score confirmation)
# ---------------------------------------------------------------------------


def test_evaluate_peer_percentile_flags_high_and_medium_severity():
    """Flag high (>=90% & z>=2.5) and medium (80-89.9% & z>=2.5), sorted high before medium."""
    # Tight core around 10..12 (MAD = 1.0, scale = 1.4826).
    # Subject at 25.0 -> top of 11-item distribution (100%) and z = (25 - 11) / 1.4826 > 3.0 -> high.
    high_dist = [10.0, 10.0, 10.5, 11.0, 11.0, 11.0, 11.5, 12.0, 12.0, 12.0, 25.0]

    # Medium case: subject at 20.0 sits below one extreme outlier (40.0) in a 10-peer distribution.
    # less = 8, equal = 1 -> rank = 8.0 / 9 = 88.9% (>= 80%, < 90%);
    # median = 11.0, MAD = 1.0, scale = 1.4826 -> z = (20 - 11) / 1.4826 = 3.0 (>= 2.5) -> medium.
    med_dist = [10.0, 10.0, 10.5, 11.0, 11.0, 11.5, 12.0, 12.0, 20.0, 40.0]

    flags = evaluate_peer_percentile_flags(
        subject_metrics={
            "receivables_to_revenue_pct": 25.0,
            "debt_to_assets_pct": 20.0,
        },
        peer_group="云软件与SaaS平台",
        peer_distributions={
            "receivables_to_revenue_pct": high_dist,
            "debt_to_assets_pct": med_dist,
        },
    )

    assert len(flags) == 2
    assert flags[0]["metric"] == "receivables_to_revenue_pct"
    assert flags[0]["severity"] == "high"
    assert flags[0]["percentile"] >= 90.0
    assert flags[0]["robust_zscore"] >= 2.5
    assert flags[0]["peer_group"] == "云软件与SaaS平台"

    assert flags[1]["metric"] == "debt_to_assets_pct"
    assert flags[1]["severity"] == "medium"
    assert 80.0 <= flags[1]["percentile"] < 90.0
    assert flags[1]["robust_zscore"] >= 2.5


def test_evaluate_peer_percentile_flags_requires_mad_zscore_confirmation():
    """High percentile alone (e.g. uniform distribution with z < 2.5) must NOT trigger a flag."""
    uniform_dist = [10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0, 90.0, 100.0]
    # Subject = 100.0 -> 100th percentile, but median=55, MAD=25, scale=37.065 -> z = 1.21 (< 2.5)
    flags = evaluate_peer_percentile_flags(
        subject_metrics={"receivables_to_revenue_pct": 100.0},
        peer_group="半导体与电子",
        peer_distributions={"receivables_to_revenue_pct": uniform_dist},
    )
    assert flags == []


def test_evaluate_peer_percentile_flags_lower_is_riskier_and_edge_cases():
    """Respect default lower-is-riskier for cash_to_short_debt, custom overrides, and small/NaN inputs."""
    # Tight cash_to_short_debt around 5.0..5.2; subject at 0.2 is riskiest low-tail outlier
    csd_dist = [0.2, 4.9, 5.0, 5.0, 5.0, 5.1, 5.1, 5.2, 5.2, 5.3]
    # Custom lower-is-riskier metric (e.g. interest_coverage)
    ic_dist = [0.5, 9.8, 10.0, 10.0, 10.1, 10.2, 10.2, 10.3, 10.4, 10.5]

    flags = evaluate_peer_percentile_flags(
        subject_metrics={
            "cash_to_short_debt": 0.2,
            "interest_coverage": 0.5,
            "too_few_peers": 999.0,
            "nan_metric": math.nan,
            "missing_dist": 50.0,
        },
        peer_group="创新药与未盈利Biotech",
        peer_distributions={
            "cash_to_short_debt": csd_dist,
            "interest_coverage": ic_dist,
            "too_few_peers": [1.0, 2.0],
            "nan_metric": [1.0, 2.0, 3.0, 4.0],
        },
        higher_is_riskier={"interest_coverage": False},
    )

    by_metric = {f["metric"]: f for f in flags}
    assert set(by_metric.keys()) == {"cash_to_short_debt", "interest_coverage"}
    assert by_metric["cash_to_short_debt"]["severity"] == "high"
    assert by_metric["cash_to_short_debt"]["higher_is_riskier"] is False
    assert by_metric["interest_coverage"]["severity"] == "high"
    assert by_metric["interest_coverage"]["higher_is_riskier"] is False

    # High cash_to_short_debt (safe tail) must NOT be flagged
    safe_flags = evaluate_peer_percentile_flags(
        subject_metrics={"cash_to_short_debt": 20.0},
        peer_group="创新药与未盈利Biotech",
        peer_distributions={"cash_to_short_debt": csd_dist},
    )
    assert safe_flags == []
