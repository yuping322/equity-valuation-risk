"""Unit tests for Lixinger manufacturing segment and operating data adapters."""

from __future__ import annotations

from typing import Any

import pytest

from equity_valuation_risk.providers.lixinger_operating import (
    LixingerOperatingClient,
    check_manufacturing_volume_readiness,
    normalize_operating_unit,
    reconcile_segments_to_consolidated,
)


def _mock_post(endpoint: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    if endpoint == "cn/company/operation-revenue-constitution":
        return [
            {
                "date": "2025-12-31",
                "declarationDate": "2026-03-28",
                "dataList": [
                    {
                        "classifyType": "按产品",
                        "itemName": "动力电池系统",
                        "parentItemName": None,
                        "revenue": 250_000_000_000,
                        "costs": 190_000_000_000,
                        "grossProfitMargin": 0.24,
                    },
                    {
                        "classifyType": "按产品",
                        "itemName": "储能电池系统",
                        "parentItemName": None,
                        "revenue": 60_000_000_000,
                        "costs": 45_000_000_000,
                        "grossProfitMargin": 0.25,
                    },
                ],
            }
        ]
    if endpoint == "cn/company/operating-data":
        return [
            {
                "date": "2025-12-31",
                "startDate": "2025-01-01",
                "declarationDate": "2026-03-28",
                "dataList": [
                    {"itemName": "锂离子电池销量", "unitText": "GWh", "value": 475.0},
                    {"itemName": "特色定制模组", "unitText": "标准箱", "value": 1200.0},
                ],
            }
        ]
    return []


def test_segment_reconciliation_and_operating_units() -> None:
    client = LixingerOperatingClient(post_fn=_mock_post)
    ingested = "2026-04-01T10:00:00+08:00"

    segs = client.fetch_revenue_constitution("300750", "2025-01-01", ingested)
    rec = reconcile_segments_to_consolidated(segs, 312_000_000_000, classify_type="按产品")
    assert rec.segment_sum == pytest.approx(310_000_000_000)
    assert rec.residual_elimination == pytest.approx(2_000_000_000)
    assert rec.within_tolerance is True

    ops = client.fetch_operating_data("300750", "2025-01-01", ingested)
    assert ops[0].unit_canonical == "GWh" and ops[0].is_unit_normalized is True
    assert ops[1].unit_canonical == "标准箱" and ops[1].is_unit_normalized is False

    readiness = check_manufacturing_volume_readiness(ops)
    assert readiness["ready"] is True

    fallback = check_manufacturing_volume_readiness([])
    assert fallback["ready"] is False
    assert fallback["fallback_method"] == "fallback_to_revenue_growth_assumption"
    assert normalize_operating_unit("万吨") == ("10k_ton", True)
