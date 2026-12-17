"""P4 acceptance tests: valuation anchors, stress testing, and §7.2 sequential attribution waterfall."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from equity_valuation_risk.core.forecast import (
    ScenarioForecastInput,
    SegmentDriverYear,
    SegmentForecastInput,
)
from equity_valuation_risk.core.valuation_attribution import (
    StressShock,
    build_valuation_anchor_summary,
    compute_valuation_attribution,
    run_stress_tests,
)


def _base_spec() -> ScenarioForecastInput:
    seg = SegmentForecastInput(
        segment_id="main",
        name="主营制造",
        base_revenue=1000.0,
        base_gross_margin=0.40,
        drivers=(
            SegmentDriverYear(2026, volume=11.0, asp=100.0, unit_cost=60.0),
            SegmentDriverYear(2027, volume=12.0, asp=100.0, unit_cost=60.0),
            SegmentDriverYear(2028, volume=13.0, asp=100.0, unit_cost=60.0),
        ),
    )
    return ScenarioForecastInput(
        scenario="base",
        base_year=2025,
        segments=(seg,),
        opex_ratio_by_year={2026: 0.14, 2027: 0.14, 2028: 0.14},
        tax_rate=0.25,
        da_ratio_of_revenue=0.04,
        total_capex_by_year={2026: 60.0, 2027: 60.0, 2028: 60.0},
        nwc_ratio_of_revenue=0.10,
        base_nwc=100.0,
        base_net_debt=0.0,
        diluted_shares=100.0,
        wacc=0.09,
        terminal_growth=0.02,
    )


def test_p4_valuation_anchors_named_mos_and_tri_column() -> None:
    """Verify MoS vs price upside separation and independent 3-column expectations."""
    summary = build_valuation_anchor_summary(
        current_price=20.0,
        asset_floor_per_share=12.0,
        epv_per_share=25.0,
        dcf_bear_per_share=22.0,
        dcf_base_per_share=30.0,
        dcf_bull_per_share=38.0,
        comparable_per_share=28.0,
        market_implied_growth=0.06,
        consensus_growth=0.12,
        researcher_growth=0.10,
    )
    # MoS vs EPV = (25 - 20) / 25 = 0.20; upside vs EPV = (25 - 20) / 20 = 0.25
    assert summary.margin_of_safety_by_anchor["mos_vs_epv"] == pytest.approx(0.20)
    assert summary.price_upside_by_anchor["upside_vs_epv"] == pytest.approx(0.25)
    assert summary.expectation_tri_column["market_implied"] == pytest.approx(0.06)
    assert summary.expectation_tri_column["consensus"] == pytest.approx(0.12)
    assert summary.expectation_tri_column["researcher_confirmed"] == pytest.approx(0.10)
    json.dumps(summary.to_dict(), allow_nan=False)


def test_p4_single_and_combined_stress_tests_with_cash_gap() -> None:
    """Volume/cost/refinancing shocks report value impact, cash gap, and overlap notes."""
    spec = _base_spec()
    shocks = [
        StressShock("vol_drop", "销量下降20%", volume_shock_pct=-0.20),
        StressShock("cost_up", "成本上涨15%", unit_cost_shock_pct=0.15),
        StressShock("refi_freeze", "再融资冻结+利率上行", wacc_delta=0.015, refinancing_blocked=True),
    ]
    outcomes = run_stress_tests(
        spec,
        shocks,
        unrestricted_cash=80.0,
        short_term_debt=400.0,
        include_combined=True,
    )
    assert len(outcomes) == 4  # 3 single + 1 combined
    combined = outcomes[-1]
    assert combined.shock_id == "combined_stress"
    assert combined.stressed_value_per_share is not None
    assert combined.base_value_per_share is not None
    assert combined.stressed_value_per_share < combined.base_value_per_share
    assert combined.cash_gap > 0.0  # 80 cash + stressed Y1 FCFF < 400 short-term debt due
    assert "overlap" in combined.double_counting_note.lower()


def test_p4_sequential_valuation_attribution_reconciles_exactly() -> None:
    """§7.2 fixed-order sequential attribution reconciles sum(steps) == total_change within tolerance."""
    prior = _base_spec()
    updated_seg = SegmentForecastInput(
        segment_id="main",
        name="主营制造",
        base_revenue=950.0,
        base_gross_margin=0.38,
        drivers=(
            SegmentDriverYear(2026, volume=10.5, asp=98.0, unit_cost=61.0),
            SegmentDriverYear(2027, volume=11.0, asp=98.0, unit_cost=61.0),
            SegmentDriverYear(2028, volume=11.5, asp=98.0, unit_cost=61.0),
        ),
    )
    current = replace(
        prior,
        segments=(updated_seg,),
        opex_ratio_by_year={2026: 0.16, 2027: 0.16, 2028: 0.16},
        total_capex_by_year={2026: 90.0, 2027: 90.0, 2028: 80.0},
        nwc_ratio_of_revenue=0.14,
        wacc=0.095,
        terminal_growth=0.018,
        base_net_debt=50.0,
        diluted_shares=102.0,
    )

    report = compute_valuation_attribution(prior, current, prior_price=22.0, current_price=19.0)
    assert len(report.steps) == 5
    assert report.reconciled is True
    assert report.auto_publish_paused is False
    assert abs(report.unexplained_residual) <= 1e-9
    assert report.sum_of_step_impacts == pytest.approx(report.total_change, rel=1e-12)
    assert report.total_change < 0.0
    assert report.price_change_mos_impact is not None and report.price_change_mos_impact > 0.0
    json.dumps(report.to_dict(), allow_nan=False)
