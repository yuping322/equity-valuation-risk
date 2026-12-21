"""Regression tests for v3.1.7 valuation hard-fail QC guards and US name-based macro bucketing."""

from __future__ import annotations

import pytest

from equity_valuation_risk.deep_research.portfolio_overlay import (
    MACRO_AI_SEMI_CAPEX,
    MACRO_GLOBAL_CONSUMER,
    MACRO_INDUSTRIAL_METALS,
    MACRO_LONG_DURATION_GROWTH,
    MACRO_OIL_GAS,
    MACRO_US_RATES_FIN,
    infer_macro_buckets,
)
from equity_valuation_risk.valuation.core.engine import run_valuation


def _base_payload(
    *,
    company_name: str = "Test Corp",
    market: str = "HK",
    currency: str = "HKD",
    price: float = 0.05,
    revenue: float = 100.0,
    ebit: float = -50.0,
    net_income: float = -80.0,
    cash: float = 10.0,
    debt: float = 5000.0,
    equity: float = 500.0,
    shares: float = 100.0,
) -> dict:
    return {
        "meta": {
            "company_name": company_name,
            "symbol": "TEST",
            "industry": "Real Estate",
            "market": market,
            "currency": currency,
            "unit_scale": "millions",
        },
        "market": {"listing_market": market, "current_price": price, "trading_currency": currency},
        "shares": {"basic": shares, "diluted": shares},
        "financials": {
            "revenue": revenue,
            "ebit": ebit,
            "net_income": net_income,
            "ebitda": ebit + 5.0,
            "operating_cash_flow": -60.0 if ebit < 0 else ebit * 0.9,
            "capex": 10.0,
            "da": 5.0,
            "nwc_change": 0.0,
        },
        "balance_sheet": {
            "cash": cash,
            "debt": debt,
            "preferred": 0.0,
            "minority_interest": 0.0,
            "non_operating_assets": 0.0,
            "equity": equity,
        },
        "assumptions": {
            "wacc": 0.10,
            "terminal_growth": 0.02,
            "tax_rate": 0.20,
            "revenue_growth": [0.05, 0.05, 0.04, 0.03, 0.02],
            "ebit_margin": [0.15, 0.15, 0.15, 0.15, 0.15] if ebit > 0 else [-0.2, -0.15, -0.1, -0.05, -0.05],
        },
        "historical_valuation": {
            "PB": {"current": 0.05, "p10": 0.5, "p25": 0.8, "p50": 1.2, "p75": 1.6, "p90": 2.0, "percentile": 5.0},
        },
        "comps": {
            "multiples": {"pb": {"median": 1.2, "mean": 1.3}},
            "peers": [
                {"name": "PeerA", "pe_ttm": 12.0, "pb": 1.2, "ps_ttm": 2.0},
                {"name": "PeerB", "pe_ttm": 15.0, "pb": 1.5, "ps_ttm": 2.5},
            ],
        },
    }


def test_v3_1_7_negative_dcf_penny_extreme_upside_hard_fails() -> None:
    res, _ = run_valuation(_base_payload(company_name="Distressed Dev", market="HK", currency="HKD", price=0.03, revenue=100.0, ebit=10.0, net_income=5.0, debt=10.0, equity=500.0))
    assert res["qc_status"] == "FAIL"
    assert any("EXTREME_UPSIDE_HARD_FAIL" in e for e in res["issues"]["errors"])


def test_v3_1_7_zero_revenue_distortion_hard_fails() -> None:
    res, _ = run_valuation(_base_payload(company_name="ZeroRev Shell", market="US", currency="USD", price=0.01, revenue=0.0, ebit=10.0, net_income=5.0, debt=0.0, equity=300.0))
    assert res["qc_status"] == "FAIL"
    assert any("ZERO_REVENUE_DISTORTION" in e for e in res["issues"]["errors"])


def test_v3_1_7_hdr_share_ratio_mismatch_hard_fails() -> None:
    res, _ = run_valuation(
        _base_payload(
            company_name="迅销有限公司-预托证券",
            market="HK",
            currency="HKD",
            price=35.0,
            revenue=10000.0,
            ebit=1500.0,
            net_income=1200.0,
            cash=2000.0,
            debt=100.0,
            equity=8000.0,
            shares=10.0,
        )
    )
    assert res["qc_status"] == "FAIL"
    assert any("HDR_SHARE_RATIO_MISMATCH" in e for e in res["issues"]["errors"])


@pytest.mark.parametrize(
    ("company_name", "expected_bucket"),
    [
        ("Vertex Therapeutics Inc", MACRO_LONG_DURATION_GROWTH),
        ("Acme Biosciences Corp", MACRO_LONG_DURATION_GROWTH),
        ("First National Bancorp", MACRO_US_RATES_FIN),
        ("Midstream Energy Partners", MACRO_OIL_GAS),
        ("Gold Royalty & Minerals Corp", MACRO_INDUSTRIAL_METALS),
        ("Apex Photonics Systems Inc", MACRO_AI_SEMI_CAPEX),
        ("Global Brands Foods Inc", MACRO_GLOBAL_CONSUMER),
    ],
)
def test_v3_1_7_us_company_name_macro_bucketing(company_name: str, expected_bucket: str) -> None:
    buckets = infer_macro_buckets("", "US", company_name=company_name)
    assert expected_bucket in buckets
