"""Regression tests for post-a0d4e3a red-team fixes (P0-1..P0-4, P1-1, P2)."""

from __future__ import annotations

from unittest.mock import MagicMock

from equity_valuation_risk.deep_research.source_authority import (
    SourceAuthorityTier,
    classify_source_url,
)
from equity_valuation_risk.valuation.adapters.data_builder import build_valuation_input
from equity_valuation_risk.valuation.adapters.eastmoney_global_adapter import EastMoneyGlobalAdapter
from equity_valuation_risk.valuation.core.analytics import calc_historical_valuation_anchor
from equity_valuation_risk.valuation.core.engine import run_valuation
from equity_valuation_risk.valuation.core.model_router import resolve_valuation_route


def _minimal_payload(
    *,
    industry: str = "交通运输-港口航运-航运",
    hist_val: dict | None = None,
    historical_financials: list[dict] | None = None,
) -> dict:
    payload = {
        "meta": {
            "company_name": "Test Cyclical Corp",
            "symbol": "601919",
            "market": "CN",
            "industry": industry,
            "currency": "CNY",
            "unit_scale": "millions",
            "price_date": "2026-12-21",
        },
        "market": {"current_price": 15.0},
        "basis": "LTM",
        "financials": {
            "revenue": 200000.0,
            "ebit": 40000.0,
            "net_income": 32000.0,
            "da": 10000.0,
            "capex": 12000.0,
            "operating_cash_flow": 45000.0,
        },
        "balance_sheet": {
            "cash": 150000.0,
            "debt": 50000.0,
            "book_value": 210000.0,
            "minority_interest": 10000.0,
            "preferred": 0.0,
            "non_operating_assets": 0.0,
        },
        "shares": {"basic": 15000.0, "diluted": 15000.0},
        "assumptions": {
            "projection_years": 5,
            "tax_rate": 0.20,
            "terminal_growth": 0.02,
            "revenue_growth": [0.03, 0.03, 0.03, 0.02, 0.02],
            "ebit_margin": [0.18, 0.16, 0.15, 0.14, 0.14],
            "da_pct_revenue": 0.05,
            "maintenance_capex_pct_revenue": 0.04,
            "expansion_capex_pct_revenue": 0.02,
            "cost_of_capital": {
                "risk_free_rate": 0.025,
                "equity_risk_premium": 0.055,
                "beta": 1.0,
                "cost_of_debt": 0.04,
                "target_debt_weight": 0.20,
            },
        },
        "comps": {"peers": [], "metrics": {"net_income": 32000.0, "book_value": 210000.0, "revenue": 200000.0}},
    }
    if hist_val is not None:
        payload["historical_valuation"] = hist_val
    if historical_financials is not None:
        payload["historical_financials"] = historical_financials
    return payload


def test_p0_1_historical_sanity_guardrail_matches_lowercase_anchor_keys():
    """P0-1: engine.py must match lowercase 'pe_ttm'/'pb' keys in historical_anchor.metrics."""
    payload = _minimal_payload(
        hist_val={
            "window_years": 5,
            "pe_ttm": {"current": 7.5, "percentile": 80.0, "p25": 3.0, "p50": 4.5, "p75": 7.0, "p90": 8.5},
            "pb": {"current": 1.1, "percentile": 90.0, "p25": 0.5, "p50": 0.75, "p75": 0.95, "p90": 1.15},
        }
    )
    res, _ = run_valuation(payload)
    hsg = res["historical_sanity_guardrail"]
    assert hsg is not None
    assert hsg["metric_name"] == "PE"
    assert hsg["over_p90_warning"] is True
    assert res["market_outputs"]["prudent_target_price"] == hsg["prudent_target_price"]
    assert any("PRUDENT_P90_CAP" in w for w in res["issues"]["warnings"])


def test_p0_2_data_builder_passes_historical_financials_for_mid_cycle_guardrail():
    """P0-2: build_valuation_input must emit historical_financials so mid_cycle_guardrail activates."""
    bundle = {
        "provider": "akshare",
        "market": "CN",
        "symbol": "601919",
        "company_name": "中远海控",
        "industry_name": "交通运输-港口航运-航运",
        "latest_candle": {"date": "2026-12-21", "close": 15.0},
        "profile": {"total_shares": 15_000_000_000.0, "currency": "CNY"},
        "fs_history": [
            {"date": "2021-12-31", "revenue": 100e9, "ebit": 8e9, "net_income": 6e9, "book_value": 150e9, "cash": 50e9},
            {"date": "2022-12-31", "revenue": 120e9, "ebit": 12e9, "net_income": 9e9, "book_value": 160e9, "cash": 60e9},
            {"date": "2023-12-31", "revenue": 110e9, "ebit": 9e9, "net_income": 7e9, "book_value": 170e9, "cash": 70e9},
            {"date": "2024-12-31", "revenue": 150e9, "ebit": 30e9, "net_income": 24e9, "book_value": 190e9, "cash": 100e9},
            {"date": "2025-12-31", "revenue": 180e9, "ebit": 45e9, "net_income": 36e9, "book_value": 210e9, "cash": 120e9},
        ],
        "fundamental_history": [],
        "peers_raw": [],
    }
    payload = build_valuation_input(bundle)
    assert "historical_financials" in payload
    assert len(payload["historical_financials"]) == 5

    res, _ = run_valuation(payload)
    mcg = res["mid_cycle_guardrail"]
    assert mcg is not None
    assert mcg["applicable"] is True
    assert mcg["median_margin"] is not None
    assert mcg["peak_cycle_warning"] is True
    assert any("PEAK_CYCLE_EARNINGS_WARNING" in w for w in res["issues"]["warnings"])


def test_p0_3_empty_historical_anchor_status_unavailable_and_tencent_fallback():
    """P0-3: Empty historical_anchor must not report status='OK', and Tencent fallback parses monthly bars."""
    empty_anchor = calc_historical_valuation_anchor(
        {"historical_valuation": {"window_years": 5}},
        {"net_income": 100.0},
        {"book_value": 500.0},
        diluted_shares=100.0,
    )
    assert empty_anchor["status"] == "UNAVAILABLE"

    adapter = EastMoneyGlobalAdapter()
    mock_session = MagicMock()
    # First call (EastMoney push2his) fails with 503; second call (Tencent fqkline) succeeds
    em_resp = MagicMock()
    em_resp.raise_for_status.side_effect = RuntimeError("503")
    tc_resp = MagicMock()
    tc_resp.raise_for_status.return_value = None
    tc_resp.json.return_value = {
        "data": {
            "hk01919": {
                "qfqmonth": [[f"2022-{m:02d}-28", "10.0", f"{10 + m * 0.5:.2f}", "12.0", "9.0", "1000"] for m in range(1, 13)]
            }
        }
    }
    mock_session.get.side_effect = lambda url, **kw: tc_resp if "gtimg.cn" in url else em_resp
    pts = adapter.fetch_historical_monthly_prices(mock_session, "116.01919", months=65)
    assert len(pts) == 12
    assert pts[0] == ("2022-01-28", 10.5)


def test_p0_4_model_router_hk_us_chinese_cyclical_keywords():
    """P0-4: HK/US Chinese cyclical labels ('能源', '一般金属及矿石', '工用运输') must route to mid_cycle_dcf."""
    for ind in ("能源", "一般金属及矿石", "工用运输"):
        route = resolve_valuation_route({"industry": ind})
        assert route.primary_model == "mid_cycle_dcf", f"Failed for {ind}: {route}"
        assert route.require_cyclical_norm is True


def test_p2_source_authority_q4_news_details_and_wires():
    """P2: Q4 IR /news-details/.../default.aspx must not be flagged as generic portal; wires are T2."""
    c_sfm = classify_source_url(
        "https://investors.sprouts.com/news/news-details/2026/Sprouts-Farmers-Market-Reports-Third-Quarter-2026-Results/default.aspx"
    )
    assert c_sfm.tier == SourceAuthorityTier.TIER_1_PRIMARY
    assert c_sfm.is_generic_portal is False

    c_bw = classify_source_url("https://www.businesswire.com/news/home/20261105136711/en/Perdoceo-Reports-Q3-2026")
    assert c_bw.tier == SourceAuthorityTier.TIER_2_SECONDARY

    c_prn = classify_source_url("https://www.prnewswire.com/news-releases/telus-reports-q2-2026-302839766.html")
    assert c_prn.tier == SourceAuthorityTier.TIER_2_SECONDARY

    c_alv = classify_source_url("https://www.autoliv.com/press/financial-report-july-september-2026-2491834")
    assert c_alv.tier == SourceAuthorityTier.TIER_1_PRIMARY

    c_tu = classify_source_url("https://www.telus.com/about/news-and-events/media-releases/telus-reports-q3-2026")
    assert c_tu.tier == SourceAuthorityTier.TIER_1_PRIMARY


def test_blocker1_reverse_dcf_unsolved_wacc_none_stays_unaligned(monkeypatch):
    """BLOCKER-1: Missing implied_wacc must NOT coerce to 0.0 and falsely mark negative upside as aligned."""
    from equity_valuation_risk.valuation.core import analytics

    def _fake_rdcf(*_args, **_kwargs):
        return {
            "status": "OK",
            "implied_revenue_cagr": None,
            "implied_revenue_cagr_status": "UNSOLVED",
            "base_avg_revenue_growth": 0.05,
            "implied_wacc": None,
            "base_wacc": 0.09,
        }

    monkeypatch.setattr(analytics, "calc_reverse_dcf", _fake_rdcf)
    payload = _minimal_payload()
    payload["market"]["current_price"] = 100.0  # force negative upside < -0.10
    res, _ = run_valuation(payload)
    assert res["market_outputs"]["upside"] < -0.10
    assert res["market_outputs"]["valuation_aligned"] is False
    assert "unavailable" in res["market_outputs"]["valuation_aligned_reason"].lower()


def test_warning1_non_cyclical_clean_energy_and_metal_products_excluded():
    """WARNING-1: 新能源 / 新能源汽车 / 清洁能源 / 金属制品 must not misroute to mid_cycle_dcf."""
    for ind in ("新能源", "新能源汽车", "清洁能源", "绿色能源", "金属制品"):
        route = resolve_valuation_route({"industry": ind})
        assert route.primary_model != "mid_cycle_dcf", f"Unexpected cyclical routing for {ind}: {route}"
