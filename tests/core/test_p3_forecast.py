"""P3 acceptance tests: manufacturing volume/price/cost 3-scenario forecast & FCFF bridge."""

from __future__ import annotations

import json

import pytest

from equity_valuation_risk.core.forecast import (
    ForecastAssumption,
    ScenarioForecastInput,
    SegmentDriverYear,
    SegmentForecastInput,
    compare_forecast_vs_actual,
    run_scenario_forecast,
    run_three_scenario_forecast,
)
from equity_valuation_risk.core.ledger import AccountingArchetype


def _make_scenario(
    scenario: str,
    *,
    vol_mult: float = 1.0,
    asp: float = 100.0,
    unit_cost: float = 60.0,
    wacc: float = 0.09,
    terminal_growth: float = 0.02,
    missing_volume_seg2: bool = False,
) -> ScenarioForecastInput:
    seg1 = SegmentForecastInput(
        segment_id="core_mfg",
        name="核心制造分部",
        base_revenue=1000.0,
        base_gross_margin=0.40,
        drivers=(
            SegmentDriverYear(2026, volume=11.0 * vol_mult, asp=asp, unit_cost=unit_cost, capacity=15.0),
            SegmentDriverYear(2027, volume=12.0 * vol_mult, asp=asp, unit_cost=unit_cost, capacity=15.0),
            SegmentDriverYear(2028, volume=13.0 * vol_mult, asp=asp, unit_cost=unit_cost, capacity=15.0),
        ),
    )
    seg2_drivers = (
        (
            SegmentDriverYear(2026, revenue_growth_fallback=0.08, gross_margin_fallback=0.30),
            SegmentDriverYear(2027, revenue_growth_fallback=0.06, gross_margin_fallback=0.30),
            SegmentDriverYear(2028, revenue_growth_fallback=0.05, gross_margin_fallback=0.30),
        )
        if missing_volume_seg2
        else (
            SegmentDriverYear(2026, volume=5.0 * vol_mult, asp=50.0, unit_cost=35.0, capacity=6.0),
            SegmentDriverYear(2027, volume=5.5 * vol_mult, asp=50.0, unit_cost=35.0, capacity=6.0),
            SegmentDriverYear(2028, volume=6.0 * vol_mult, asp=50.0, unit_cost=35.0, capacity=6.0),
        )
    )
    seg2 = SegmentForecastInput(
        segment_id="parts",
        name="配套零部件",
        base_revenue=250.0,
        base_gross_margin=0.30,
        drivers=seg2_drivers,
    )
    return ScenarioForecastInput(
        scenario=scenario,
        base_year=2025,
        segments=(seg1, seg2),
        intersegment_elimination_by_year={2026: 20.0, 2027: 20.0, 2028: 20.0},
        opex_ratio_by_year={2026: 0.15, 2027: 0.15, 2028: 0.15},
        tax_rate=0.25,
        da_ratio_of_revenue=0.04,
        total_capex_by_year={2026: 80.0, 2027: 70.0, 2028: 60.0},
        nwc_ratio_of_revenue=0.12,
        base_nwc=140.0,
        base_net_debt=-100.0,
        diluted_shares=100.0,
        wacc=wacc,
        terminal_growth=terminal_growth,
        assumptions=(
            ForecastAssumption(
                assumption_id="a1",
                metric="volume",
                scope="core_mfg",
                period="2026FY",
                scenario=scenario,
                value=11.0 * vol_mult,
                unit="万台",
                source_type="researcher_confirmed",
                rationale="扩产爬坡",
                author="analyst",
                confirmed_at="2026-01-10T10:00:00+08:00",
                is_confirmed=True,
            ),
        ),
    )


def test_p3_three_scenarios_segment_reconciliation_and_fcff_bridge() -> None:
    """Bear < Base < Bull ordering, exact segment-to-consolidated reconciliation, and sensitivity grid."""
    bear = _make_scenario("bear", vol_mult=0.85, asp=95.0)
    base = _make_scenario("base", vol_mult=1.00, asp=100.0)
    bull = _make_scenario("bull", vol_mult=1.15, asp=105.0)

    bundle = run_three_scenario_forecast([bear, base, bull])
    vals = bundle["value_range_per_share"]["by_scenario"]
    assert vals["bear"] < vals["base"] < vals["bull"]

    base_y1 = bundle["scenarios"]["base"]["years"][0]
    # Segment sum = 11*100 + 5*50 = 1350; elimination = 20 -> consolidated = 1330
    assert base_y1["segment_revenue_sum"] == pytest.approx(1350.0)
    assert base_y1["consolidated_revenue"] == pytest.approx(1330.0)
    # FCFF = NOPAT + DA - TotalCapEx - delta_NWC
    expected_fcff = base_y1["nopat"] + base_y1["da"] - base_y1["total_operating_capex"] - base_y1["delta_nwc"]
    assert base_y1["fcff"] == pytest.approx(expected_fcff, rel=1e-12)
    assert len(bundle["scenarios"]["base"]["sensitivity_grid"]) == 3
    json.dumps(bundle, allow_nan=False)


def test_p3_volume_fallback_wacc_guard_financial_na_and_variance() -> None:
    """Missing volume falls back with flag; wacc<=g blocked; FINANCIAL N/A; forecast vs actual variance."""
    fb_spec = _make_scenario("base", missing_volume_seg2=True)
    fb_out = run_scenario_forecast(fb_spec)
    assert fb_out.status == "ok"
    assert "配套零部件" in fb_out.fallback_segments

    bad_wacc = _make_scenario("base", wacc=0.02, terminal_growth=0.03)
    bad_out = run_scenario_forecast(bad_wacc)
    assert bad_out.status == "blocked"
    assert bad_out.intrinsic_value_per_share is None

    fin_out = run_scenario_forecast(fb_spec, archetype=AccountingArchetype.FINANCIAL)
    assert fin_out.status == "not_applicable"

    var = compare_forecast_vs_actual(
        fb_out.years[0],
        actual_revenue=1400.0,
        actual_operating_profit=300.0,
        actual_fcff=210.0,
        stage_label="pre_guidance",
    )
    assert var["stage_label"] == "pre_guidance"
    assert var["revenue"]["variance"] == pytest.approx(1400.0 - fb_out.years[0].consolidated_revenue)
