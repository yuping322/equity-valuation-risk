"""Regression tests for v3.1.6 full-market 13,926-stock audit fixes."""

from __future__ import annotations

import pytest

from equity_valuation_risk.deep_research.fqe import _compute_red_flags
from equity_valuation_risk.deep_research.portfolio_overlay import (
    MACRO_CN_RATES_SOE,
    MACRO_GEOPOLITICS_TARIFF,
    MACRO_GLOBAL_CONSUMER,
    MACRO_INDUSTRIAL_METALS,
    infer_macro_buckets,
)
from equity_valuation_risk.valuation.core.model_router import resolve_valuation_route


def test_v3_1_6_financial_archetype_skips_industrial_ocf_fcf_red_flags() -> None:
    payload = {
        "archetype": "FINANCIAL",
        "periods": [
            {"period": "2024-12-31", "revenue": 100.0, "net_income": 30.0, "operating_cash_flow": -10.0, "capex": 2.0, "equity": 200.0},
            {"period": "2025-12-31", "revenue": 110.0, "net_income": 35.0, "operating_cash_flow": -5.0, "capex": 2.0, "equity": 220.0},
        ],
    }
    flags = _compute_red_flags(payload, {})
    rule_ids = {f.rule_id for f in flags}
    assert "fq_cash_003" not in rule_ids
    assert "fq_cash_003t" not in rule_ids
    assert "fq_cash_005" not in rule_ids


@pytest.mark.parametrize(
    ("industry", "market", "expected_bucket"),
    [
        ("轻工制造-家具-家具制造", "CN", MACRO_GLOBAL_CONSUMER),
        ("文化传媒-影视动漫-影视", "CN", MACRO_GLOBAL_CONSUMER),
        ("休闲、生活及专业服务-专业服务-其他专业服务", "CN", MACRO_GLOBAL_CONSUMER),
        ("综合-综合-综合", "CN", MACRO_CN_RATES_SOE),
        ("食物饮品", "HK", MACRO_GLOBAL_CONSUMER),
        ("支援服务", "HK", MACRO_GLOBAL_CONSUMER),
        ("原材料", "HK", MACRO_INDUSTRIAL_METALS),
        ("工用支援", "HK", MACRO_GEOPOLITICS_TARIFF),
        ("综合企业", "HK", MACRO_CN_RATES_SOE),
        ("工业", "US", MACRO_GEOPOLITICS_TARIFF),
        ("原材料", "US", MACRO_INDUSTRIAL_METALS),
    ],
)
def test_v3_1_6_full_market_macro_buckets(industry: str, market: str, expected_bucket: str) -> None:
    buckets = infer_macro_buckets(industry, market)
    assert expected_bucket in buckets


@pytest.mark.parametrize(
    ("industry", "expected_model"),
    [
        ("房地产-房地产服务-房地产服务", "owner_earnings_dcf"),
        ("Consumer Discretionary - RETAIL: Building Materials", "owner_earnings_dcf"),
        ("原材料", "mid_cycle_dcf"),
    ],
)
def test_v3_1_6_routing_excludes_property_mgmt_and_retail(industry: str, expected_model: str) -> None:
    route = resolve_valuation_route({"industry": industry})
    assert route.primary_model == expected_model
