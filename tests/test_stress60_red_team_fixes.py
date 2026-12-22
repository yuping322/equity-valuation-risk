"""Regression tests for Stress-60 red-team engine fixes (post-2896db6)."""
from __future__ import annotations

import math

from equity_valuation_risk.valuation.core.analytics import calc_historical_valuation_anchor
from equity_valuation_risk.valuation.core.engine import _neg_clean, run_valuation
from equity_valuation_risk.valuation.core.model_router import (
    compute_mid_cycle_normalized_target,
    resolve_valuation_route,
)


def _base_payload(
    *,
    industry: str = "Technology",
    revenue: float = 1000.0,
    ebit: float = 200.0,
    net_income: float = 160.0,
    book_value: float = 800.0,
    current_price: float = 20.0,
    shares: float = 100.0,
    peers: list | None = None,
    historical_valuation: dict | None = None,
    historical_financials: list | None = None,
) -> dict:
    return {
        "meta": {
            "company": "TestCorp",
            "symbol": "TST",
            "industry": industry,
            "valuation_date": "2026-12-21",
            "currency": "USD",
            "unit_scale": "millions",
            "listing_market": "US",
        },
        "financials": {
            "revenue": revenue,
            "ebit": ebit,
            "ebitda": ebit + 40.0,
            "net_income": net_income,
            "da": 40.0,
            "capex": 50.0,
            "nwc_change": 10.0,
            "tax_rate": 0.20,
        },
        "balance_sheet": {
            "cash": 200.0,
            "debt": 100.0,
            "preferred": 0.0,
            "minority_interest": 0.0,
            "non_operating_assets": 0.0,
            "book_value": book_value,
        },
        "shares": {"basic": shares, "diluted": shares},
        "market": {"current_price": current_price, "listing_market": "US"},
        "comps": {"peers": peers or []},
        "historical_valuation": historical_valuation or {},
        "historical_financials": historical_financials or [],
    }


def test_p0_1_bridge_no_negative_zero_in_markdown() -> None:
    assert math.copysign(1.0, _neg_clean(0.0)) == 1.0
    assert math.copysign(1.0, _neg_clean(None)) == 1.0
    assert _neg_clean(50.0) == -50.0

    res, md = run_valuation(_base_payload())
    bridge = res["bridge"]
    assert math.copysign(1.0, bridge["Preferred"]) == 1.0
    assert math.copysign(1.0, bridge["Minority Interest"]) == 1.0
    assert "-0.00" not in md
    assert "| Preferred | 0.00 |" in md


def test_p0_2_reverse_dcf_dual_none_does_not_claim_zero_wacc() -> None:
    # Loss-making firm triggers NON_MONOTONIC for both implied_revenue_cagr and implied_wacc
    payload = _base_payload(
        revenue=1000.0,
        ebit=-120.0,
        net_income=-100.0,
        current_price=50.0,
        peers=[{"name": "P1", "pb": 2.0, "market": "US"}, {"name": "P2", "pb": 2.5, "market": "US"}],
    )
    res, _ = run_valuation(payload)
    mo = res["market_outputs"]
    reason = str(mo.get("valuation_aligned_reason") or "")
    assert "implied WACC (0.0%)" not in reason
    if res["reverse_dcf"].get("implied_wacc") is None and res["reverse_dcf"].get("implied_revenue_cagr") is None:
        assert mo["valuation_aligned"] is False


def test_p0_4_multi_multiple_comps_outlier_capped() -> None:
    # DCF equity ~1600-2000; PE peer 15x -> 2400 (clean), PB peer 12x -> 9600 (>4.5x DCF outlier!)
    payload = _base_payload()
    payload["comps"] = {
        "metrics": {"net_income": 160.0, "book_value": 800.0},
        "multiples": {
            "pe": {"p25": 14.0, "median": 15.0, "p75": 16.0},
            "pb": {"p25": 11.5, "median": 12.0, "p75": 12.5},
        },
        "peers": [
            {"name": "P1", "pe": 14.0, "pb": 11.5, "market": "US"},
            {"name": "P2", "pe": 15.0, "pb": 12.0, "market": "US"},
            {"name": "P3", "pe": 16.0, "pb": 12.5, "market": "US"},
        ],
    }
    res, _ = run_valuation(payload)
    summary = res["comps"]["summary"]
    assert summary.get("outlier_multiple_capped") is True
    warns = res["issues"]["warnings"]
    assert any("COMPS_OUTLIER_CAPPED" in w for w in warns)


def test_p1_5_mid_cycle_guardrail_handles_loss_making_cyclical() -> None:
    out = compute_mid_cycle_normalized_target(
        raw_target_price=8.99,
        current_margin=-0.04,
        hist_margins=[0.10, 0.12, 0.08, 0.11, 0.09],
    )
    assert out["applicable"] is True
    assert out["peak_cycle_warning"] is False
    assert out["trough_or_loss_warning"] is True
    assert out["current_margin"] == -0.04
    assert out["median_margin"] == 0.1


def test_p1_6_us_air_freight_routes_to_mid_cycle_dcf() -> None:
    route = resolve_valuation_route(meta={"industry": "Consumer Discretionary - Air Freight/Delivery Services"})
    assert route.primary_model == "mid_cycle_dcf"
    assert route.require_cyclical_norm is True


def test_p1_6_reit_emits_ffo_advisory_warning() -> None:
    payload = _base_payload(industry="Real Estate - Real Estate Investment Trusts")
    res, _ = run_valuation(payload)
    warns = res["issues"]["warnings"]
    assert any("REIT_FFO_MODEL_RECOMMENDED" in w for w in warns)


def test_p1_7_loss_making_company_skips_pe_ttm_in_historical_anchor() -> None:
    ha = calc_historical_valuation_anchor(
        data={
            "historical_valuation": {
                "window_years": 5,
                "pe_ttm": {"current": 15.0, "percentile": 50.0, "p25": 10.0, "p50": 15.0, "p75": 20.0, "p90": 25.0},
                "pb": {"current": 1.2, "percentile": 30.0, "p25": 1.0, "p50": 1.5, "p75": 2.0, "p90": 2.5},
            },
            "balance_sheet": {"book_value": 2000.0},
        },
        model_financials={"net_income": -500.0, "ebitda": -200.0},
        model_balance_sheet={"book_value": 2000.0, "cash": 300.0, "debt": 500.0},
        diluted_shares=100.0,
        dcf_target_price=10.0,
        target_price=12.0,
    )
    assert "pe_ttm" not in ha["metrics"]
    assert "pb" in ha["metrics"]


def test_p1_7_qc_fail_clears_prudent_target_and_marks_not_actionable() -> None:
    payload = _base_payload(revenue=0.0, ebit=0.0, net_income=0.0, book_value=0.0)
    res, _ = run_valuation(payload)
    assert res["qc_status"] == "FAIL"
    mo = res["market_outputs"]
    assert mo["actionable"] is False
    assert mo["prudent_target_price"] is None
    assert mo["prudent_upside"] is None


def test_p1_5_loss_making_cyclical_engine_emits_trough_warning() -> None:
    payload = _base_payload(
        industry="Airlines",
        revenue=1000.0,
        ebit=-60.0,
        net_income=-80.0,
        current_price=10.0,
        historical_financials=[
            {"revenue": 900.0, "ebit": 90.0},
            {"revenue": 950.0, "ebit": 104.5},
            {"revenue": 1000.0, "ebit": 80.0},
            {"revenue": 1050.0, "ebit": 115.5},
            {"revenue": 980.0, "ebit": 98.0},
        ],
    )
    res, _ = run_valuation(payload)
    mcg = res["mid_cycle_guardrail"]
    assert mcg["applicable"] is True
    assert mcg["trough_or_loss_warning"] is True
    assert any("CYCLICAL_TROUGH_OR_LOSS_WARNING" in w for w in res["issues"]["warnings"])
