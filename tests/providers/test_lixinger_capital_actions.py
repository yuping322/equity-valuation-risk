"""Unit tests for Lixinger capital actions adapters (dividend, allotment, equity change)."""

from __future__ import annotations

from typing import Any

import pytest

from equity_valuation_risk.core.observations import ObservationStatus
from equity_valuation_risk.providers.lixinger_capital_actions import (
    LixingerCapitalActionsClient,
    align_dividends_by_fiscal_year,
    summarize_share_dilution,
)


def _mock_post(endpoint: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    if endpoint == "cn/company/dividend":
        return [
            {
                "date": "2026-03-20",
                "fsEndDate": "2025-12-31",
                "dividend": 5.0,
                "dividendAmount": 500_000_000,
                "currency": "CNY",
                "exDate": "2026-06-10",
                "paymentDate": "2026-06-10",
            },
            {
                "date": "2025-08-25",
                "fsEndDate": "2025-06-30",
                "dividend": 0.0,
                "dividendAmount": None,
                "currency": "CNY",
            },
        ]
    if endpoint == "cn/company/equity-change":
        return [
            {
                "date": "2024-01-10",
                "declarationDate": "2024-01-08",
                "changeReason": "期初",
                "capitalization": 100_000_000,
            },
            {
                "date": "2025-06-01",
                "declarationDate": "2025-05-29",
                "changeReason": "回购注销",
                "capitalization": 95_000_000,
            },
        ]
    return []


def test_capital_actions_dividends_and_dilution_summary() -> None:
    client = LixingerCapitalActionsClient(post_fn=_mock_post)
    ingested = "2026-06-15T10:00:00+08:00"

    divs = client.fetch_dividends("600519", "2024-01-01", ingested)
    assert divs[1].dividend_per_share == 0.0
    assert divs[1].dividend_per_share_status is ObservationStatus.REPORTED
    assert divs[1].dividend_amount is None
    assert divs[1].dividend_amount_status is ObservationStatus.NOT_DISCLOSED

    aligned = align_dividends_by_fiscal_year(divs)
    assert aligned[2025]["total_dividend_amount"] == pytest.approx(500_000_000.0)
    assert aligned[2025]["executed_count"] == 1
    assert aligned[2025]["proposed_only_count"] == 1

    eq_changes = client.fetch_equity_changes("600519", "2024-01-01", ingested)
    summary = summarize_share_dilution(eq_changes, "2024-01-01", "2025-12-31")
    assert summary["classification"] == "net_buyback_cancellation"
    assert summary["net_change_pct"] == pytest.approx(-0.05)
