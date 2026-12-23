"""Pure deterministic P4 valuation anchors, stress tests, and attribution waterfall (§5.4, §7.2).

Standard-library + ``core.*`` only (zero external or I/O dependencies).
Implements:
- Unified valuation anchors with named Margin of Safety (separated from price upside)
  and independent 3-column expectations (market implied vs consensus vs researcher)
- Single & combined operating/financing stress tests (cash gap & debt service coverage)
- Fixed-order sequential valuation attribution waterfall (§7.2) with strict residual
  reconciliation check (pauses auto-publish when residual exceeds tolerance)
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from equity_valuation_risk.core.forecast import (
    ScenarioForecastInput,
    SegmentDriverYear,
    SegmentForecastInput,
    run_scenario_forecast,
)
from equity_valuation_risk.core.ledger import AccountingArchetype


def _named_margin_of_safety(anchor: float | None, price: float | None) -> float | None:
    """Margin of safety = (anchor - price) / anchor when anchor > 0 (§5.4 #3)."""
    if (
        anchor is None
        or price is None
        or not (math.isfinite(anchor) and math.isfinite(price))
        or anchor <= 0.0
        or price <= 0.0
    ):
        return None
    val = (anchor - price) / anchor
    return val if math.isfinite(val) else None


def _price_upside(anchor: float | None, price: float | None) -> float | None:
    """Relative price upside = (anchor - price) / price (strictly separated from MoS)."""
    if (
        anchor is None
        or price is None
        or not (math.isfinite(anchor) and math.isfinite(price))
        or price <= 0.0
    ):
        return None
    val = (anchor - price) / price
    return val if math.isfinite(val) else None


@dataclass(frozen=True)
class ValuationAnchorSummary:
    """Side-by-side valuation anchors, named margins of safety, and 3-column expectations."""

    current_price: float | None
    asset_floor_per_share: float | None
    epv_per_share: float | None
    dcf_bear_per_share: float | None
    dcf_base_per_share: float | None
    dcf_bull_per_share: float | None
    comparable_per_share: float | None
    margin_of_safety_by_anchor: dict[str, float | None]
    price_upside_by_anchor: dict[str, float | None]
    expectation_tri_column: dict[str, float | None]
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "current_price": self.current_price,
            "asset_floor_per_share": self.asset_floor_per_share,
            "epv_per_share": self.epv_per_share,
            "dcf_bear_per_share": self.dcf_bear_per_share,
            "dcf_base_per_share": self.dcf_base_per_share,
            "dcf_bull_per_share": self.dcf_bull_per_share,
            "comparable_per_share": self.comparable_per_share,
            "margin_of_safety_by_anchor": dict(self.margin_of_safety_by_anchor),
            "price_upside_by_anchor": dict(self.price_upside_by_anchor),
            "expectation_tri_column": dict(self.expectation_tri_column),
            "notes": list(self.notes),
        }


def _opt_finite(val: float | None) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def build_valuation_anchor_summary(
    *,
    current_price: float | None,
    asset_floor_per_share: float | None,
    epv_per_share: float | None,
    dcf_bear_per_share: float | None = None,
    dcf_base_per_share: float | None = None,
    dcf_bull_per_share: float | None = None,
    comparable_per_share: float | None = None,
    market_implied_growth: float | None = None,
    consensus_growth: float | None = None,
    researcher_growth: float | None = None,
) -> ValuationAnchorSummary:
    """Assemble §5.4 valuation anchors with separated MoS vs upside and 3-column expectations."""
    current_price = _opt_finite(current_price)
    asset_floor_per_share = _opt_finite(asset_floor_per_share)
    epv_per_share = _opt_finite(epv_per_share)
    dcf_bear_per_share = _opt_finite(dcf_bear_per_share)
    dcf_base_per_share = _opt_finite(dcf_base_per_share)
    dcf_bull_per_share = _opt_finite(dcf_bull_per_share)
    comparable_per_share = _opt_finite(comparable_per_share)
    market_implied_growth = _opt_finite(market_implied_growth)
    consensus_growth = _opt_finite(consensus_growth)
    researcher_growth = _opt_finite(researcher_growth)
    anchors = {
        "asset_floor": asset_floor_per_share,
        "epv": epv_per_share,
        "dcf_bear": dcf_bear_per_share,
        "dcf_base": dcf_base_per_share,
        "dcf_bull": dcf_bull_per_share,
        "comparable": comparable_per_share,
    }
    mos = {f"mos_vs_{k}": _named_margin_of_safety(v, current_price) for k, v in anchors.items()}
    upside = {f"upside_vs_{k}": _price_upside(v, current_price) for k, v in anchors.items()}
    tri_col = {
        "market_implied": market_implied_growth,
        "consensus": consensus_growth,
        "researcher_confirmed": researcher_growth,
    }
    notes = (
        "Asset floor and EPV are reference anchors and do not guarantee market price floors.",
        "Margin of safety uses (anchor - price) / anchor; price upside uses (anchor - price) / price.",
    )
    return ValuationAnchorSummary(
        current_price=current_price,
        asset_floor_per_share=asset_floor_per_share,
        epv_per_share=epv_per_share,
        dcf_bear_per_share=dcf_bear_per_share,
        dcf_base_per_share=dcf_base_per_share,
        dcf_bull_per_share=dcf_bull_per_share,
        comparable_per_share=comparable_per_share,
        margin_of_safety_by_anchor=mos,
        price_upside_by_anchor=upside,
        expectation_tri_column=tri_col,
        notes=notes,
    )


@dataclass(frozen=True)
class StressShock:
    """Single or combined operating & financing stress shock specification (§5.4 #6)."""

    shock_id: str
    name: str
    volume_shock_pct: float = 0.0  # e.g. -0.20 for -20% volume
    unit_cost_shock_pct: float = 0.0  # e.g. +0.10 for +10% unit cost
    nwc_ratio_delta: float = 0.0  # e.g. +0.05 for slower receivables collection
    wacc_delta: float = 0.0  # e.g. +0.015 for higher financing cost
    refinancing_blocked: bool = False
    source_note: str = "researcher_stress_assumption"


@dataclass(frozen=True)
class StressTestOutcome:
    """Evaluated outcome for one stress shock."""

    shock_id: str
    name: str
    base_value_per_share: float | None
    stressed_value_per_share: float | None
    value_change_pct: float | None
    year1_fcff: float | None
    cash_gap: float
    debt_service_coverage: float | None
    source_note: str
    double_counting_note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "shock_id": self.shock_id,
            "name": self.name,
            "base_value_per_share": self.base_value_per_share,
            "stressed_value_per_share": self.stressed_value_per_share,
            "value_change_pct": self.value_change_pct,
            "year1_fcff": self.year1_fcff,
            "cash_gap": self.cash_gap,
            "debt_service_coverage": self.debt_service_coverage,
            "source_note": self.source_note,
            "double_counting_note": self.double_counting_note,
        }


def _apply_shock(base: ScenarioForecastInput, shock: StressShock) -> ScenarioForecastInput:
    shocked_segs: list[SegmentForecastInput] = []
    for seg in base.segments:
        new_drivers: list[SegmentDriverYear] = []
        for drv in seg.drivers:
            new_vol = (
                max(0.0, drv.volume * (1.0 + shock.volume_shock_pct))
                if drv.volume is not None
                else None
            )
            new_uc = (
                max(0.0, drv.unit_cost * (1.0 + shock.unit_cost_shock_pct))
                if drv.unit_cost is not None
                else None
            )
            new_g_fb = (
                (drv.revenue_growth_fallback or 0.0) + shock.volume_shock_pct
                if drv.volume is None
                else drv.revenue_growth_fallback
            )
            _base_gm = drv.gross_margin_fallback if drv.gross_margin_fallback is not None else seg.base_gross_margin
            new_gm_fb = (
                max(-1.0, _base_gm - (1.0 - _base_gm) * shock.unit_cost_shock_pct)
                if drv.unit_cost is None
                else drv.gross_margin_fallback
            )
            new_drivers.append(
                replace(
                    drv,
                    volume=new_vol,
                    unit_cost=new_uc,
                    revenue_growth_fallback=new_g_fb,
                    gross_margin_fallback=new_gm_fb,
                )
            )
        shocked_segs.append(replace(seg, drivers=tuple(new_drivers)))

    return replace(
        base,
        segments=tuple(shocked_segs),
        nwc_ratio_of_revenue=max(0.0, base.nwc_ratio_of_revenue + shock.nwc_ratio_delta),
        wacc=base.wacc + shock.wacc_delta,
    )


def run_stress_tests(
    base_scenario: ScenarioForecastInput,
    shocks: Sequence[StressShock],
    *,
    unrestricted_cash: float,
    short_term_debt: float,
    include_combined: bool = True,
    archetype: AccountingArchetype | str = AccountingArchetype.INDUSTRIAL,
) -> list[StressTestOutcome]:
    """Run individual shocks plus optional combined shock against a base forecast."""
    if not (math.isfinite(unrestricted_cash) and math.isfinite(short_term_debt)):
        raise ValueError("unrestricted_cash and short_term_debt must be finite")
    unrestricted_cash = max(0.0, float(unrestricted_cash))
    short_term_debt = max(0.0, float(short_term_debt))
    base_out = run_scenario_forecast(base_scenario, archetype=archetype)
    base_val = base_out.intrinsic_value_per_share

    all_shocks = list(shocks)
    if include_combined and len(shocks) >= 2:
        all_shocks.append(
            StressShock(
                shock_id="combined_stress",
                name="Combined Downside Stress",
                volume_shock_pct=sum(s.volume_shock_pct for s in shocks),
                unit_cost_shock_pct=sum(s.unit_cost_shock_pct for s in shocks),
                nwc_ratio_delta=sum(s.nwc_ratio_delta for s in shocks),
                wacc_delta=sum(s.wacc_delta for s in shocks),
                refinancing_blocked=any(s.refinancing_blocked for s in shocks),
                source_note="combined_from_individual_shocks",
            )
        )

    outcomes: list[StressTestOutcome] = []
    for shock in all_shocks:
        shocked_spec = _apply_shock(base_scenario, shock)
        out = run_scenario_forecast(shocked_spec, archetype=archetype)
        s_val = out.intrinsic_value_per_share
        val_chg = (
            (s_val - base_val) / abs(base_val)
            if (s_val is not None and base_val is not None and abs(base_val) > 1e-9)
            else None
        )
        from equity_valuation_risk.common.numerics import finite_float

        y1_fcff = out.years[0].fcff if out.years else None
        y1_fcff_safe = finite_float(y1_fcff, default=0.0) or 0.0
        uc_safe = finite_float(unrestricted_cash, default=0.0) or 0.0
        st_safe = finite_float(short_term_debt, default=0.0) or 0.0
        avail_liquidity = uc_safe + y1_fcff_safe
        debt_due = st_safe if shock.refinancing_blocked else (st_safe * 0.25)
        cash_gap = max(0.0, debt_due - avail_liquidity)
        dsc = (avail_liquidity / debt_due) if debt_due > 0.0 else None

        overlap_note = (
            "Both operating cash-flow shock and WACC risk-premium delta applied; review for partial overlap."
            if (shock.wacc_delta != 0.0 and (shock.volume_shock_pct != 0.0 or shock.unit_cost_shock_pct != 0.0))
            else "Single-channel shock; no cash-flow vs discount-rate double counting."
        )
        outcomes.append(
            StressTestOutcome(
                shock_id=shock.shock_id,
                name=shock.name,
                base_value_per_share=base_val,
                stressed_value_per_share=s_val,
                value_change_pct=val_chg,
                year1_fcff=y1_fcff,
                cash_gap=cash_gap,
                debt_service_coverage=dsc,
                source_note=shock.source_note,
                double_counting_note=overlap_note,
            )
        )
    return outcomes


@dataclass(frozen=True)
class AttributionStep:
    """Single step in the fixed-order sequential valuation attribution waterfall (§7.2)."""

    step_key: str
    label: str
    step_impact: float
    value_after_step: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_key": self.step_key,
            "label": self.label,
            "step_impact": self.step_impact,
            "value_after_step": self.value_after_step,
        }


@dataclass(frozen=True)
class ValuationAttributionReport:
    """Full §7.2 valuation change attribution waterfall with reconciliation guard."""

    prior_value_per_share: float
    current_value_per_share: float
    total_change: float
    steps: tuple[AttributionStep, ...]
    sum_of_step_impacts: float
    unexplained_residual: float
    reconciled: bool
    auto_publish_paused: bool
    price_change_mos_impact: float | None
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "prior_value_per_share": self.prior_value_per_share,
            "current_value_per_share": self.current_value_per_share,
            "total_change": self.total_change,
            "steps": [s.to_dict() for s in self.steps],
            "sum_of_step_impacts": self.sum_of_step_impacts,
            "unexplained_residual": self.unexplained_residual,
            "reconciled": self.reconciled,
            "auto_publish_paused": self.auto_publish_paused,
            "price_change_mos_impact": self.price_change_mos_impact,
            "notes": list(self.notes),
        }


def _carry_forward_year_map(
    prior_map: dict[int, float],
    target_years: Sequence[int],
) -> dict[int, float]:
    """Carry forward prior terminal-year assumption onto newly rolled-out forecast years."""
    if not prior_map:
        return {}
    last_val = prior_map[max(prior_map)]
    out = dict(prior_map)
    for yr in target_years:
        if yr not in out:
            out[yr] = last_val
    return out


def compute_valuation_attribution(
    prior: ScenarioForecastInput,
    current: ScenarioForecastInput,
    *,
    prior_price: float | None = None,
    current_price: float | None = None,
    tolerance: float = 1e-4,
    archetype: AccountingArchetype | str = AccountingArchetype.INDUSTRIAL,
) -> ValuationAttributionReport:
    """Compute §7.2 fixed-order sequential valuation attribution waterfall.

    Order (interaction effects assigned to the later-substituted step):
    1. Roll valuation date & actuals (segments + base_year + base_nwc + eliminations)
    2. Operating margin assumptions (opex_ratio_by_year + tax_rate)
    3. CapEx & working capital assumptions (total_capex_by_year + nwc_ratio_of_revenue + da_ratio)
    4. Discount rate & terminal growth (wacc + terminal_growth)
    5. Net debt & diluted shares (base_net_debt + diluted_shares + minority + non_op)
    """
    v0 = run_scenario_forecast(prior, archetype=archetype).intrinsic_value_per_share
    v_final = run_scenario_forecast(current, archetype=archetype).intrinsic_value_per_share
    if v0 is None or v_final is None:
        raise ValueError("Both prior and current scenarios must yield finite intrinsic values for attribution.")

    # When valuation date rolls forward, carry prior terminal opex/capex onto newly added years
    # so Step 1 does not silently drop rolled-out years to 0% opex or default CapEx.
    curr_years = sorted({d.year for seg in current.segments for d in seg.drivers})
    rolled_opex = _carry_forward_year_map(prior.opex_ratio_by_year, curr_years)
    rolled_capex = _carry_forward_year_map(prior.total_capex_by_year, curr_years)

    # Step 1: Roll date, segments, eliminations, base_nwc
    s1 = replace(
        prior,
        base_year=current.base_year,
        segments=current.segments,
        intersegment_elimination_by_year=current.intersegment_elimination_by_year,
        unallocated_revenue_by_year=current.unallocated_revenue_by_year,
        base_nwc=current.base_nwc,
        opex_ratio_by_year=rolled_opex,
        total_capex_by_year=rolled_capex,
    )
    # Step 2: Operating margin & tax assumptions
    s2 = replace(s1, opex_ratio_by_year=current.opex_ratio_by_year, tax_rate=current.tax_rate)
    # Step 3: CapEx & working capital intensity
    s3 = replace(
        s2,
        total_capex_by_year=current.total_capex_by_year,
        nwc_ratio_of_revenue=current.nwc_ratio_of_revenue,
        da_ratio_of_revenue=current.da_ratio_of_revenue,
    )
    # Step 4: WACC & terminal growth
    s4 = replace(s3, wacc=current.wacc, terminal_growth=current.terminal_growth)
    # Step 5: Net debt & diluted shares
    s5 = replace(
        s4,
        base_net_debt=current.base_net_debt,
        diluted_shares=current.diluted_shares,
        minority_interest=current.minority_interest,
        non_operating_assets=current.non_operating_assets,
    )

    step_specs = [
        ("roll_date_and_actuals", "滚动估值日期与实际业绩", s1),
        ("operating_margin_assumption", "更新未来经营利润率假设", s2),
        ("capex_and_nwc_assumption", "更新资本开支和营运资本", s3),
        ("wacc_and_terminal_growth", "更新折现率与长期增长假设", s4),
        ("net_debt_and_shares", "更新净债务与股本", s5),
    ]

    steps: list[AttributionStep] = []
    prev_val = v0
    for key, label, spec in step_specs:
        val = run_scenario_forecast(spec, archetype=archetype).intrinsic_value_per_share
        if val is None:
            raise ValueError(f"Intermediate attribution step '{key}' produced invalid valuation.")
        steps.append(
            AttributionStep(
                step_key=key,
                label=label,
                step_impact=val - prev_val,
                value_after_step=val,
            )
        )
        prev_val = val

    total_change = v_final - v0
    sum_impacts = sum(st.step_impact for st in steps)
    residual = total_change - sum_impacts
    reconciled = abs(residual) <= tolerance
    auto_paused = not reconciled

    mos_price_impact: float | None = None
    if prior_price is not None and current_price is not None and v_final > 0.0:
        mos_at_prior_price = _named_margin_of_safety(v_final, prior_price)
        mos_at_curr_price = _named_margin_of_safety(v_final, current_price)
        if mos_at_prior_price is not None and mos_at_curr_price is not None:
            mos_price_impact = mos_at_curr_price - mos_at_prior_price

    notes: list[str] = [
        "Interaction effects are assigned to the later-substituted step in fixed order (§7.2)."
    ]
    if prior.scenario != current.scenario:
        notes.append(
            f"Scenario label changed from {prior.scenario!r} to {current.scenario!r}; confirm comparable basis."
        )
    if auto_paused:
        notes.append(
            f"Unexplained residual ({residual:.6f}) exceeds tolerance ({tolerance}); auto-publish paused."
        )

    return ValuationAttributionReport(
        prior_value_per_share=v0,
        current_value_per_share=v_final,
        total_change=total_change,
        steps=tuple(steps),
        sum_of_step_impacts=sum_impacts,
        unexplained_residual=residual,
        reconciled=reconciled,
        auto_publish_paused=auto_paused,
        price_change_mos_impact=mos_price_impact,
        notes=tuple(notes),
    )


__all__ = [
    "AttributionStep",
    "StressShock",
    "StressTestOutcome",
    "ValuationAnchorSummary",
    "ValuationAttributionReport",
    "build_valuation_anchor_summary",
    "compute_valuation_attribution",
    "run_stress_tests",
]
