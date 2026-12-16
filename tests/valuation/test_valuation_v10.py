"""Unit tests for v10 Valuation Hardening:
1. Blended target vs DCF method divergence (single-multiple capping, METHOD_DIVERGENCE, valuation_aligned)
2. Cyclical peak & recent IPO blind spots (LIMITED_HISTORY_IPO, limited-history growth cap,
   TARGET_VS_HIST_ANCHOR_DIVERGENCE, High-Upside QC Gate)
"""

from __future__ import annotations

import copy
import pytest

from equity_valuation_risk.valuation.core.analytics import (
    apply_target_vs_historical_cross_check,
    calc_historical_valuation_anchor,
)
from equity_valuation_risk.valuation.core.engine import run_valuation


def _base_payload() -> dict:
    """Clean steady-state baseline fixture that passes QC cleanly."""
    return {
        "meta": {
            "company": "稳健基准测试 (600100)",
            "symbol": "600100",
            "currency": "CNY",
            "unit_scale": "millions",
            "valuation_date": "2026-12-14",
        },
        "market": {
            "current_price": 20.0,
            "listing_market": "A",
            "trading_currency": "CNY",
        },
        "financials": {
            "revenue": 10000.0,
            "ebit": 2000.0,
            "net_income": 1500.0,
            "depreciation_amortization": 400.0,
        },
        "balance_sheet": {
            "cash": 2000.0,
            "debt": 1000.0,
            "preferred": 0.0,
            "minority_interest": 0.0,
            "non_operating_assets": 0.0,
            "book_value": 8000.0,
        },
        "shares": {
            "basic": 1000.0,
            "diluted": 1000.0,
        },
        "assumptions": {
            "projection_years": 5,
            "revenue_growth": [0.06, 0.055, 0.05, 0.045, 0.04],
            "ebit_margin": [0.20] * 5,
            "tax_rate": 0.25,
            "da_pct_revenue": 0.04,
            "capex_pct_revenue": 0.04,
            "nwc_pct_revenue": 0.02,
            "wacc": 0.09,
            "terminal_growth": 0.02,
        },
        "comps": {
            "metrics": {"net_income": 1500.0, "book_value": 8000.0},
            "multiples": {
                "pe": {"p25": 13.0, "median": 15.0, "p75": 17.0},
                "pb": {"p25": 2.4, "median": 2.8, "p75": 3.2},
            },
        },
        "historical_valuation": {
            "window_years": 5,
            "pe_ttm": {"current": 13.3, "percentile": 35.0, "p25": 12.0, "p50": 15.0, "p75": 18.0, "p90": 22.0},
            "pb": {"current": 2.5, "percentile": 35.0, "p25": 2.2, "p50": 2.8, "p75": 3.4, "p90": 4.0},
        },
        "model_weights": {"dcf": 0.6, "comps": 0.4},
    }


def test_v10_single_multiple_comps_upside_cap_and_method_divergence():
    """Single-PB speculative comps >> 2x DCF must be capped at 2.0x DCF, emit METHOD_DIVERGENCE, and downgrade QC."""
    data = _base_payload()
    # Set current price so DCF (~25B) is below market cap (~35B), while single PB = 25x gives 200B (8x DCF)
    data["market"]["current_price"] = 35.0
    data["comps"] = {
        "metrics": {"book_value": 8000.0},
        "multiples": {"pb": {"p25": 20.0, "median": 25.0, "p75": 30.0}},
    }
    data["model_weights"] = {"dcf": 0.55, "comps": 0.45}

    summary, report_md = run_valuation(data, generate_charts=False)
    dcf_eq = summary["dcf"]["equity_value"]
    comps_sum = summary["comps"]["summary"]

    assert comps_sum["equity_median"] == pytest.approx(200000.0)
    assert comps_sum["single_multiple_capped"] is True
    assert comps_sum["effective_equity_median"] == pytest.approx(2.0 * dcf_eq)

    # Blended equity uses effective capped comps, not raw 200,000
    expected_blended = 0.55 * dcf_eq + 0.45 * (2.0 * dcf_eq)
    assert summary["weighted_equity_value"] == pytest.approx(expected_blended)
    assert f"{expected_blended:,.2f}" in report_md

    # METHOD_DIVERGENCE emitted and QC downgraded from PASS
    assert summary["qc_status"] == "PASS_WITH_ISSUES"
    assert any("METHOD_DIVERGENCE" in w for w in summary["issues"]["warnings"])
    assert summary["market_outputs"]["method_divergence_ratio"] > 2.5


def test_v10_single_multiple_comps_downside_floor():
    """Single-multiple comps < 0.5x DCF must be floored at 0.5x DCF."""
    data = _base_payload()
    # DCF ~24,800; single PB=0.5 gives 4,000 (< 0.5 * dcf_eq)
    data["comps"] = {
        "metrics": {"book_value": 8000.0},
        "multiples": {"pb": {"p25": 0.3, "median": 0.5, "p75": 0.7}},
    }

    summary, _ = run_valuation(data, generate_charts=False)
    dcf_eq = summary["dcf"]["equity_value"]
    comps_sum = summary["comps"]["summary"]

    assert comps_sum["single_multiple_capped"] is True
    assert comps_sum["effective_equity_median"] == pytest.approx(0.5 * dcf_eq)
    assert summary["qc_status"] == "PASS_WITH_ISSUES"
    assert any("METHOD_DIVERGENCE" in w for w in summary["issues"]["warnings"])


def test_v10_multi_multiple_method_divergence_ratio_and_valuation_unaligned():
    """Multi-multiple comps > 2.5x DCF triggers METHOD_DIVERGENCE; blended upside > 0 vs high Reverse DCF sets valuation_aligned=False."""
    data = _base_payload()
    # Current price = 35 -> mcap = 35,000 > DCF (~24,800), so Reverse DCF requires much higher growth (> base + 5pct)
    # Two multiples both very high -> comps median = 80,000 (~3.2x DCF), no single-multiple cap -> blended upside > 0
    data["market"]["current_price"] = 35.0
    data["comps"] = {
        "metrics": {"net_income": 1500.0, "book_value": 8000.0},
        "multiples": {
            "pe": {"p25": 45.0, "median": 55.0, "p75": 65.0},
            "pb": {"p25": 8.0, "median": 10.0, "p75": 12.0},
        },
    }
    data["model_weights"] = {"dcf": 0.5, "comps": 0.5}

    summary, _ = run_valuation(data, generate_charts=False)
    mo = summary["market_outputs"]

    assert "single_multiple_capped" not in (summary["comps"]["summary"] or {})
    assert mo["upside"] > 0.0
    assert mo["valuation_aligned"] is False
    assert "Reverse DCF" in mo["valuation_aligned_reason"]
    assert any("METHOD_DIVERGENCE" in w for w in summary["issues"]["warnings"])
    assert summary["qc_status"] == "PASS_WITH_ISSUES"


def test_v10_sharp_opposite_direction_divergence_and_neutral_pass():
    """Sharp opposite direction (DCF >+15% vs Comps <-15% with directional blended call) emits METHOD_DIVERGENCE;
    neutral fair-value blend (like blue-chip Moutai) stays PASS."""
    # Case 1: DCF ~24.8B (+30% vs mcap 19B), Comps ~15.2B (-20% vs mcap 19B), ratio ~1.63x, blended ~21.0B (+10.5% > 5%)
    data_div = _base_payload()
    data_div["market"]["current_price"] = 19.0
    data_div["comps"] = {
        "metrics": {"net_income": 1500.0, "book_value": 8000.0},
        "multiples": {
            "pe": {"p25": 8.5, "median": 10.0, "p75": 11.5},
            "pb": {"p25": 1.6, "median": 1.9, "p75": 2.2},
        },
    }
    summ_div, _ = run_valuation(data_div, generate_charts=False)
    assert any("METHOD_DIVERGENCE" in w for w in summ_div["issues"]["warnings"])
    assert summ_div["qc_status"] == "PASS_WITH_ISSUES"

    # Case 2: Neutral fair-value blend (blended upside ~0%, ratio ~1.65x) stays PASS
    data_neutral = _base_payload()
    data_neutral["market"]["current_price"] = 21.0
    data_neutral["comps"] = {
        "metrics": {"net_income": 1500.0, "book_value": 8000.0},
        "multiples": {
            "pe": {"p25": 8.5, "median": 10.0, "p75": 11.5},
            "pb": {"p25": 1.6, "median": 1.9, "p75": 2.2},
        },
    }
    summ_neutral, _ = run_valuation(data_neutral, generate_charts=False)
    assert abs(summ_neutral["market_outputs"]["upside"]) < 0.05
    assert not any("METHOD_DIVERGENCE" in w for w in summ_neutral["issues"]["warnings"])
    assert summ_neutral["qc_status"] == "PASS"


def test_v10_valuation_aligned_for_financials_not_applicable():
    """When Reverse DCF is NOT_APPLICABLE_FINANCIALS, valuation_aligned defaults to True."""
    data = _base_payload()
    data["industry_model"] = {
        "type": "financials",
        "inputs": {
            "book_value": 8000.0,
            "roe": [0.12] * 5,
            "cost_of_equity": 0.10,
            "pb_multiple": {"p25": 1.0, "median": 1.2, "p75": 1.4},
        },
    }
    data["model_weights"] = {"industry": 0.6, "comps": 0.4}
    summary, _ = run_valuation(data, generate_charts=False)
    assert summary["reverse_dcf"]["status"] == "NOT_APPLICABLE_FINANCIALS"
    assert summary["market_outputs"]["valuation_aligned"] is True


def test_v10_limited_history_ipo_guard_and_growth_cap():
    """Recent IPO with empty historical_valuation caps aggressive revenue_growth <=12%, keeps monotonic scenarios,
    and emits LIMITED_HISTORY_IPO when upside > +100%."""
    data = _base_payload()
    data["market"]["current_price"] = 10.0  # mcap 10,000 vs target ~25,000 -> upside > +100%
    data["historical_valuation"] = {"window_years": 5}  # Empty metrics / avg_percentile is None
    data["assumptions"]["revenue_growth"] = [0.22, 0.20, 0.18, 0.16, 0.14]
    data["scenarios"] = {
        "upside": {"revenue_growth": [0.25, 0.23, 0.21, 0.19, 0.17], "ebit_margin": [0.22] * 5},
        "downside": {"revenue_growth": [0.19, 0.17, 0.15, 0.13, 0.11], "ebit_margin": [0.18] * 5},
    }

    summary, _ = run_valuation(data, generate_charts=False)
    applied_g = summary["assumptions_applied"]["revenue_growth"]
    assert applied_g[0] == pytest.approx(0.12)
    assert max(applied_g) <= 0.12
    assert "limited_history_growth_cap" in summary["assumption_notes"]
    # Scenarios remain strictly monotonic without scenario ordering warnings
    assert summary["scenarios"]["upside"]["equity_value"] > summary["scenarios"]["base"]["equity_value"] > summary["scenarios"]["downside"]["equity_value"]
    assert not any("Scenario ordering" in w for w in summary["issues"]["warnings"])

    assert summary["historical_anchor"]["avg_percentile"] is None
    assert summary["market_outputs"]["upside"] > 1.0
    assert any("LIMITED_HISTORY_IPO" in w for w in summary["issues"]["warnings"])
    assert summary["qc_status"] == "PASS_WITH_ISSUES"


def test_v10_full_history_does_not_cap_revenue_growth():
    """Company with valid historical_valuation (>=3 annuals / valid percentiles) keeps growth > 12% uncapped."""
    data = _base_payload()
    data["assumptions"]["revenue_growth"] = [0.18, 0.16, 0.14, 0.12, 0.10]

    summary, _ = run_valuation(data, generate_charts=False)
    assert summary["assumptions_applied"]["revenue_growth"][0] == pytest.approx(0.18)
    assert "limited_history_growth_cap" not in summary["assumption_notes"]


def test_v10_historical_anchor_hard_cross_check():
    """Target price > 1.8x historical mid_p50 populates cross_check_warning, emits TARGET_VS_HIST_ANCHOR_DIVERGENCE, and downgrades QC."""
    # 1. Direct analytics helper check
    ha = calc_historical_valuation_anchor(
        {
            "balance_sheet": {"book_value": 10000.0},
            "historical_valuation": {
                "window_years": 5,
                "pe_ttm": {"current": 10.0, "percentile": 25.0, "p25": 8.0, "p50": 10.0, "p75": 14.0, "p90": 18.0},
                "pb": {"current": 1.5, "percentile": 25.0, "p25": 1.2, "p50": 1.5, "p75": 2.0, "p90": 2.5},
            },
        },
        model_financials={"net_income": 1500.0},
        model_balance_sheet={"book_value": 10000.0},
        diluted_shares=1000.0,
        target_price=30.0,  # mid_p50 = (15.0 + 15.0) / 2 = 15.0; 30.0 / 15.0 = 2.0x > 1.8x
    )
    assert ha["composite_price_range"]["mid_p50"] == pytest.approx(15.0)
    assert ha["cross_check_warning"] is not None
    assert "TARGET_VS_HIST_ANCHOR_DIVERGENCE" in ha["cross_check_warning"]

    # Helper returns None when target <= 1.8x mid_p50
    ha_ok = copy.deepcopy(ha)
    ha_ok["cross_check_warning"] = None
    assert apply_target_vs_historical_cross_check(ha_ok, 25.0) is None

    # 2. End-to-end run_valuation check (cyclical peak like 002648)
    data = _base_payload()
    # Set historical P50 to low multiples -> mid_p50 ~ 10.0, while blended target_price ~ 23.6 (> 1.8 * 10.0 = 18.0)
    data["historical_valuation"] = {
        "window_years": 5,
        "pe_ttm": {"current": 13.3, "percentile": 25.0, "p25": 5.0, "p50": 6.5, "p75": 9.0, "p90": 12.0},
        "pb": {"current": 2.5, "percentile": 25.0, "p25": 1.0, "p50": 1.25, "p75": 1.6, "p90": 2.0},
    }
    summary, _ = run_valuation(data, generate_charts=False)
    assert summary["historical_anchor"]["cross_check_warning"] is not None
    assert "TARGET_VS_HIST_ANCHOR_DIVERGENCE" in summary["historical_anchor"]["cross_check_warning"]
    assert any("TARGET_VS_HIST_ANCHOR_DIVERGENCE" in w for w in summary["issues"]["warnings"])
    assert summary["qc_status"] == "PASS_WITH_ISSUES"


def test_v10_high_upside_qc_gate():
    """Upside > +150% disallows QC=PASS unless avg_percentile < 40, no METHOD_DIVERGENCE, and target <= 1.8x mid_p50."""
    # Case A: Upside > +150%, valid low hist anchor (P20 < 40), no METHOD_DIVERGENCE, target <= 1.8x mid_p50 -> PASS allowed
    data_pass = _base_payload()
    data_pass["market"]["current_price"] = 9.0  # target ~24.6 -> upside ~+173% (within +150%~+200%)
    data_pass["historical_valuation"] = {
        "window_years": 5,
        "pe_ttm": {"current": 5.3, "percentile": 20.0, "p25": 12.0, "p50": 15.0, "p75": 18.0, "p90": 22.0},
        "pb": {"current": 1.0, "percentile": 20.0, "p25": 2.2, "p50": 2.8, "p75": 3.4, "p90": 4.0},
    }
    summ_pass, _ = run_valuation(data_pass, generate_charts=False)
    assert summ_pass["market_outputs"]["upside"] > 1.5
    assert summ_pass["qc_status"] == "PASS"
    assert not any("HIGH_UPSIDE_QC_GATE" in w for w in summ_pass["issues"]["warnings"])

    # Case B: Same high upside (> +150%), but avg_percentile = 55 (>= 40) -> gate blocks PASS
    data_block = copy.deepcopy(data_pass)
    data_block["historical_valuation"]["pe_ttm"]["percentile"] = 55.0
    data_block["historical_valuation"]["pb"]["percentile"] = 55.0
    summ_block, _ = run_valuation(data_block, generate_charts=False)
    assert summ_block["market_outputs"]["upside"] > 1.5
    assert summ_block["qc_status"] == "PASS_WITH_ISSUES"
    assert any("HIGH_UPSIDE_QC_GATE" in w for w in summ_block["issues"]["warnings"])


# ---------------------------------------------------------------------------
# v10.3 Live-Audit Bug Fixes: Financials OCF suppression, >+200% gate, US penny
# ---------------------------------------------------------------------------

def test_v10_3_financials_suppresses_industrial_ocf_and_owner_earnings_warnings() -> None:
    """Banks/brokers/insurers must NOT get industrial OCF/Owner Earnings warnings."""
    from equity_valuation_risk.valuation.core.engine import run_valuation

    payload = {
        "meta": {"company": "Test Bank", "symbol": "JPM", "industry": "银行", "currency": "USD", "unit_scale": "millions", "listing_market": "US"},
        "market": {"current_price": 100.0, "listing_market": "US", "trading_currency": "USD"},
        "financials": {
            "revenue": 150000.0,
            "ebit": 60000.0,
            "net_income": 45000.0,
            "operating_cash_flow": -12000.0,  # structurally negative for banks due to loan/deposit flows
            "capex": 3000.0,
            "da": 2000.0,
            "book_value_equity": 300000.0,
            "roe": 0.15,
        },
        "balance_sheet": {"cash": 50000.0, "total_debt": 200000.0, "book_value_equity": 300000.0},
        "shares": {"basic": 3000.0, "diluted": 3000.0},
        "assumptions": {"wacc": 0.09, "terminal_growth": 0.025, "revenue_growth": [0.05] * 5, "ebit_margin": [0.35] * 5},
        "industry_model": {"type": "financials", "book_value_equity": 300000.0, "roe": 0.15, "cost_of_equity": 0.10, "growth": 0.03},
        "model_weights": {"industry": 0.65, "comps": 0.35},
        "comps": {
            "peers": [{"name": f"P{i}", "pb": 1.3, "pe": 10.0} for i in range(6)],
            "multiples": {"pb": {"median": 1.3, "p25": 1.1, "p75": 1.5}, "pe": {"median": 10.0, "p25": 8.0, "p75": 12.0}},
        },
    }
    res, _ = run_valuation(payload)
    warns = (res.get("issues") or {}).get("warnings") or []
    assert not any("Operating cash flow is negative" in w for w in warns)
    assert not any("Operating cash conversion is below 80%" in w for w in warns)
    assert not any("Owner earnings are negative" in w for w in warns)


def test_v10_3_us_penny_liquidity_risk_flags_sub_5_usd() -> None:
    """US stocks priced under $5 or market cap under $300M must trigger US_PENNY_LIQUIDITY_RISK."""
    from equity_valuation_risk.valuation.core.engine import run_valuation

    payload = {
        "meta": {"company": "Micro US Corp", "symbol": "TOPS", "industry": "航运", "currency": "USD", "unit_scale": "millions", "listing_market": "US"},
        "market": {"current_price": 2.50, "listing_market": "US", "trading_currency": "USD"},
        "financials": {"revenue": 100.0, "ebit": 20.0, "net_income": 15.0, "operating_cash_flow": 18.0, "capex": 5.0, "da": 5.0, "book_value_equity": 80.0},
        "balance_sheet": {"cash": 10.0, "total_debt": 20.0, "book_value_equity": 80.0},
        "shares": {"basic": 50.0, "diluted": 50.0},
        "assumptions": {"wacc": 0.10, "terminal_growth": 0.02, "revenue_growth": [0.05] * 5, "ebit_margin": [0.20] * 5},
        "model_weights": {"dcf": 0.6, "comps": 0.4},
        "comps": {
            "peers": [{"name": f"P{i}", "pe": 12.0, "pb": 1.5} for i in range(6)],
            "multiples": {"pe": {"median": 12.0, "p25": 10.0, "p75": 15.0}, "pb": {"median": 1.5, "p25": 1.2, "p75": 1.8}},
        },
    }
    res, _ = run_valuation(payload)
    warns = (res.get("issues") or {}).get("warnings") or []
    assert any("US_PENNY_LIQUIDITY_RISK" in w for w in warns)
    assert res["qc_status"] != "PASS"


def test_v10_3_extreme_upside_over_200_always_triggers_high_upside_qc_gate() -> None:
    """Even if historical P50 is high (crashed stock), upside > +200% must NEVER get clean QC=PASS."""
    from equity_valuation_risk.valuation.core.engine import run_valuation

    payload = {
        "meta": {"company": "Crashed Co", "symbol": "CRSH", "industry": "工业", "currency": "USD", "unit_scale": "millions", "listing_market": "US"},
        "market": {"current_price": 10.0, "listing_market": "US", "trading_currency": "USD"},
        "financials": {"revenue": 1000.0, "ebit": 200.0, "net_income": 150.0, "operating_cash_flow": 160.0, "capex": 30.0, "da": 30.0, "book_value_equity": 800.0},
        "balance_sheet": {"cash": 100.0, "total_debt": 50.0, "book_value_equity": 800.0},
        "shares": {"basic": 50.0, "diluted": 50.0},
        "assumptions": {"wacc": 0.09, "terminal_growth": 0.025, "revenue_growth": [0.08] * 5, "ebit_margin": [0.20] * 5},
        "model_weights": {"dcf": 0.6, "comps": 0.4},
        "historical_valuation": {
            "pe": {"current": 3.3, "p25": 12.0, "p50": 18.0, "p75": 24.0, "percentile": 5.0},
            "pb": {"current": 0.6, "p25": 1.8, "p50": 2.5, "p75": 3.2, "percentile": 5.0},
        },
        "comps": {
            "peers": [{"name": f"P{i}", "pe": 14.0, "pb": 2.2} for i in range(6)],
            "multiples": {"pe": {"median": 14.0, "p25": 12.0, "p75": 16.0}, "pb": {"median": 2.2, "p25": 1.8, "p75": 2.6}},
        },
    }
    res, _ = run_valuation(payload)
    assert res["market_outputs"]["upside"] > 2.0
    warns = (res.get("issues") or {}).get("warnings") or []
    assert any("HIGH_UPSIDE_QC_GATE" in w for w in warns)
    assert res["qc_status"] != "PASS"
