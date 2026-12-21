"""Regression tests for v3.1.5 stress-test fixes (macro buckets & cyclical routing)."""

from __future__ import annotations

import pytest

from equity_valuation_risk.deep_research.portfolio_overlay import (
    MACRO_AI_SEMI_CAPEX,
    MACRO_CN_RATES_SOE,
    MACRO_GEOPOLITICS_TARIFF,
    MACRO_GLOBAL_CONSUMER,
    MACRO_LONG_DURATION_GROWTH,
    infer_macro_buckets,
)
from equity_valuation_risk.valuation.core.model_router import resolve_valuation_route


@pytest.mark.parametrize(
    ("industry", "market", "expected_bucket"),
    [
        ("建筑-建筑施工-房屋建筑", "CN", MACRO_CN_RATES_SOE),
        ("建筑-基础建设-铁路城轨建设", "CN", MACRO_CN_RATES_SOE),
        ("交通运输-公路铁路-铁路运输", "CN", MACRO_CN_RATES_SOE),
        ("交通运输-物流-物流", "CN", MACRO_GLOBAL_CONSUMER),
        ("交通运输-航空机场-航空", "CN", MACRO_GLOBAL_CONSUMER),
        ("农林牧渔-畜牧业-养殖", "CN", MACRO_GLOBAL_CONSUMER),
        ("农林牧渔-农业-农产品加工", "CN", MACRO_GLOBAL_CONSUMER),
        ("机械设备-专用设备-工程机械", "CN", MACRO_GEOPOLITICS_TARIFF),
        ("机械设备-通用设备-基础件", "CN", MACRO_GEOPOLITICS_TARIFF),
        ("电子设备-电子设备制造-电子设备制造", "CN", MACRO_AI_SEMI_CAPEX),
        ("工业工程", "HK", MACRO_GEOPOLITICS_TARIFF),
        ("药品及生物科技", "HK", MACRO_LONG_DURATION_GROWTH),
    ],
)
def test_v3_1_5_macro_buckets_cover_previously_empty_sectors(
    industry: str, market: str, expected_bucket: str
) -> None:
    buckets = infer_macro_buckets(industry, market)
    assert buckets, f"Expected non-empty buckets for {industry}"
    assert expected_bucket in buckets


@pytest.mark.parametrize(
    ("industry", "expected_model"),
    [
        ("房地产-房地产开发-房地产开发", "mid_cycle_dcf"),
        ("农林牧渔-畜牧业-养殖", "mid_cycle_dcf"),
        ("交通运输-航空机场-航空", "mid_cycle_dcf"),
        ("机械设备-专用设备-工程机械", "mid_cycle_dcf"),
        ("Airlines", "mid_cycle_dcf"),
        ("国防与装备-航空航天装备-航空装备", "owner_earnings_dcf"),
        ("Aerospace & Defense", "owner_earnings_dcf"),
    ],
)
def test_v3_1_5_cyclical_routing_and_defense_exclusion(
    industry: str, expected_model: str
) -> None:
    route = resolve_valuation_route({"industry": industry})
    assert route.primary_model == expected_model
