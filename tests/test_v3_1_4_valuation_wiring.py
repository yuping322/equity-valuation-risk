"""Regression tests for v3.1.4 valuation engine wiring (model_router, P90 prudent cap, 2-decimal precision)."""

from __future__ import annotations

from equity_valuation_risk.valuation.core.engine import run_valuation
from equity_valuation_risk.valuation.core.model_router import (
    apply_historical_sanity_guardrail,
    resolve_valuation_route,
)


def test_cyclical_keywords_route_polyurethane_shipbuilding_oil_homebuilders() -> None:
    for ind in (
        "基础化工-化学原料-聚氨酯",
        "国防与装备-船舶与海洋装备-船舶制造",
        "石油及天然气",
        "Homebuilding",
    ):
        route = resolve_valuation_route({"industry": ind})
        assert route.primary_model == "mid_cycle_dcf", f"{ind} -> {route.primary_model}"


def test_guardrail_rounds_target_prices_to_two_decimals() -> None:
    res = apply_historical_sanity_guardrail(
        raw_target_price=473.73082180551256,
        current_price=206.123456,
        hist_p50=15.0,
        hist_p90=25.0,
        metric_per_share=12.3456789,
        metric_name="PE",
    )
    assert res["raw_target_price"] == 473.73
    assert res["over_p90_warning"] is True
    assert res["prudent_target_price"] == round(25.0 * 12.3456789, 2)


def test_run_valuation_wires_route_and_prudent_p90_guardrail() -> None:
    data = {
        "meta": {
            "company_name": "云铝股份",
            "symbol": "000807.SZ",
            "industry": "有色金属-基本金属-铝",
            "market": "CN",
            "currency": "CNY",
            "unit_scale": 1.0,
        },
        "market": {
            "current_price": 18.50,
            "trading_currency": "CNY",
        },
        "shares": {
            "basic": 3468.0,
            "diluted": 3468.0,
        },
        "financials": {
            "revenue": 68000.0,
            "ebit": 13500.0,
            "net_income": 11600.0,
            "ebitda": 15800.0,
            "da": 2300.0,
            "capex": 1700.0,
            "nwc_change": 100.0,
        },
        "balance_sheet": {
            "cash": 12000.0,
            "debt": 4000.0,
            "preferred": 0.0,
            "minority_interest": 1000.0,
            "non_operating_assets": 0.0,
            "equity": 32000.0,
        },
        "assumptions": {
            "wacc": 0.09,
            "terminal_growth": 0.02,
            "tax_rate": 0.15,
            "revenue_growth": [0.08, 0.06, 0.05, 0.04, 0.03],
            "ebit_margin": [0.19, 0.19, 0.19, 0.19, 0.19],
        },
        "historical_valuation": {
            "PE": {"current": 5.5, "p10": 6.0, "p25": 7.5, "p50": 9.5, "p75": 11.5, "p90": 13.0, "percentile": 8.0},
        },
    }
    res = run_valuation(data, outdir=None)
    summary = res[0]
    assert summary["valuation_route"]["primary_model"] == "mid_cycle_dcf"
    mkt = summary["market_outputs"]
    if mkt.get("raw_target_price") is not None:
        assert mkt["raw_target_price"] == round(mkt["raw_target_price"], 2)
    warns = summary["issues"]["warnings"]
    assert any("CYCLICAL_MID_CYCLE_REQUIRED" in w for w in warns)
