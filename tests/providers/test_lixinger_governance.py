"""Unit tests for Lixinger governance and supply chain adapters."""

from __future__ import annotations

from typing import Any

from equity_valuation_risk.core.observations import ObservationStatus
from equity_valuation_risk.providers.lixinger_governance import (
    LixingerGovernanceClient,
    build_governance_investigations,
)


def _mock_post(endpoint: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    if endpoint == "cn/company/customers":
        return [
            {
                "date": "2025-12-31",
                "declarationDate": "2026-04-20",
                "top5Customer": {"tradeAmount": 500_000_000, "ratio": 0.62},
                "dataList": [{"trader": "客户A", "tradeAmount": 200_000_000, "ratio": 0.25}],
            }
        ]
    if endpoint == "cn/company/suppliers":
        return [
            {
                "date": "2025-12-31",
                "declarationDate": "2026-04-20",
                "top5Supplier": {"tradeAmount": None, "ratio": None},
                "dataList": [],
            }
        ]
    if endpoint == "cn/company/inquiry":
        return [
            {
                "date": "2026-05-10",
                "type": "olo_prpa",
                "displayTypeText": "定期报告审核意见函",
                "linkText": "关于2025年年报的信息披露监管问询函",
                "linkUrl": "https://static.cninfo.com.cn/finalpage/2026-05-10/inquiry.pdf",
                "linkType": "pdf",
            }
        ]
    if endpoint == "cn/company/measures":
        return [
            {
                "date": "2026-05-15",
                "type": "pcar",
                "linkText": "公开谴责决定书",
                "linkUrl": "https://static.cninfo.com.cn/finalpage/2026-05-15/measure.pdf",
                "referent": "公司及实际控制人",
            }
        ]
    return []


def test_governance_and_counterparty_adapters_offline() -> None:
    client = LixingerGovernanceClient(post_fn=_mock_post)
    ingested = "2026-05-20T10:00:00+08:00"

    customers = client.fetch_customers("300750", "2025-01-01", ingested)
    suppliers = client.fetch_suppliers("300750", "2025-01-01", ingested)
    inquiries = client.fetch_inquiries("300750", "2025-01-01", ingested)
    measures = client.fetch_measures("300750", "2025-01-01", ingested)

    assert customers[0].top5_ratio == 0.62
    assert customers[0].top5_ratio_status is ObservationStatus.REPORTED
    # Null supplier ratio MUST stay None/NOT_DISCLOSED (never 0.0!)
    assert suppliers[0].top5_ratio is None
    assert suppliers[0].top5_ratio_status is ObservationStatus.NOT_DISCLOSED

    assert inquiries[0].severity == "high"
    assert measures[0].severity == "critical"

    tasks = build_governance_investigations(inquiries + measures, customers + suppliers)
    assert len(tasks) == 3  # 1 inquiry + 1 measure + 1 high customer concentration
    assert any(t["task_type"] == "high_customer_concentration" for t in tasks)
