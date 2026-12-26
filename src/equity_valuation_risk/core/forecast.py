"""Pure deterministic P3 manufacturing 3-scenario operating forecast & FCFF bridge (§5.3).

Standard-library + ``core.*`` only (zero external or I/O dependencies).
Supports:
- Versioned assumptions separating historical baseline, guidance, consensus,
  auto-generated drafts, and researcher-confirmed assumptions
- Volume × ASP × Unit Cost segment build-up with automatic revenue-growth fallback
  when volume is missing, capacity utilization feasibility checks, and intersegment
  elimination reconciliation
- Explicit FCFF bridge: Segment Revenue -> Consolidated Revenue -> Gross Profit
  -> Operating Profit -> NOPAT -> FCFF = NOPAT + D&A - Total Operating CapEx - ΔNWC
- Bear / Base / Bull 3-to-5-year DCF valuation with WACC × g sensitivity grid
- Pre-disclosure forecast locking vs actual variance analysis
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from equity_valuation_risk.core.ledger import AccountingArchetype
from equity_valuation_risk.common.numerics import safe_float


@dataclass(frozen=True)
class ForecastAssumption:
    """Auditable versioned assumption record (§5.3)."""

    assumption_id: str
    metric: str
    scope: str
    period: str
    scenario: str  # "bear" | "base" | "bull"
    value: float
    unit: str
    source_type: str  # "historical_baseline" | "management_guidance" | "consensus" | "researcher_confirmed" | "auto_draft"
    rationale: str
    author: str
    confirmed_at: str | None = None
    version: int = 1
    is_confirmed: bool = False

    def __post_init__(self) -> None:
        if not math.isfinite(self.value):
            raise ValueError(f"ForecastAssumption.value must be finite; got {self.value!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "assumption_id": self.assumption_id,
            "metric": self.metric,
            "scope": self.scope,
            "period": self.period,
            "scenario": self.scenario,
            "value": self.value,
            "unit": self.unit,
            "source_type": self.source_type,
            "rationale": self.rationale,
            "author": self.author,
            "confirmed_at": self.confirmed_at,
            "version": self.version,
            "is_confirmed": self.is_confirmed,
        }


@dataclass(frozen=True)
class SegmentDriverYear:
    """Single forecast year operating drivers for one manufacturing segment."""

    year: int
    volume: float | None = None
    asp: float | None = None
    unit_cost: float | None = None
    revenue_growth_fallback: float | None = None
    gross_margin_fallback: float | None = None
    capacity: float | None = None

    def __post_init__(self) -> None:
        for fname in ("volume", "asp", "unit_cost", "capacity"):
            val = getattr(self, fname)
            if val is not None and (not math.isfinite(val) or val < 0.0):
                    raise ValueError(f"SegmentDriverYear.{fname} must be finite and >= 0; got {val!r}")
        for fname in ("revenue_growth_fallback", "gross_margin_fallback"):
            val = getattr(self, fname)
            if val is not None and not math.isfinite(val):
                raise ValueError(f"SegmentDriverYear.{fname} must be finite; got {val!r}")


@dataclass(frozen=True)
class SegmentForecastInput:
    """Segment baseline and multi-year volume/price/cost drivers."""

    segment_id: str
    name: str
    base_revenue: float
    base_gross_margin: float
    drivers: tuple[SegmentDriverYear, ...]

    def __post_init__(self) -> None:
        if not math.isfinite(self.base_revenue) or self.base_revenue < 0.0:
            raise ValueError(f"base_revenue must be finite and >= 0; got {self.base_revenue!r}")
        if not math.isfinite(self.base_gross_margin):
            raise ValueError(f"base_gross_margin must be finite; got {self.base_gross_margin!r}")


@dataclass(frozen=True)
class ScenarioForecastInput:
    """Complete input specification for one forecast scenario (bear/base/bull)."""

    scenario: str  # "bear" | "base" | "bull"
    base_year: int
    segments: tuple[SegmentForecastInput, ...]
    opex_ratio_by_year: dict[int, float]
    tax_rate: float
    da_ratio_of_revenue: float
    total_capex_by_year: dict[int, float]
    nwc_ratio_of_revenue: float
    base_nwc: float
    base_net_debt: float
    diluted_shares: float
    wacc: float
    terminal_growth: float
    intersegment_elimination_by_year: dict[int, float] = field(default_factory=dict)
    unallocated_revenue_by_year: dict[int, float] = field(default_factory=dict)
    minority_interest: float = 0.0
    non_operating_assets: float = 0.0
    assumptions: tuple[ForecastAssumption, ...] = ()

    def __post_init__(self) -> None:
        for fname in (
            "da_ratio_of_revenue",
            "nwc_ratio_of_revenue",
            "base_nwc",
            "base_net_debt",
            "minority_interest",
            "non_operating_assets",
        ):
            val = getattr(self, fname)
            if isinstance(val, bool) or not math.isfinite(val):
                raise ValueError(f"ScenarioForecastInput.{fname} must be finite; got {val!r}")
        for mname in (
            "opex_ratio_by_year",
            "total_capex_by_year",
            "intersegment_elimination_by_year",
            "unallocated_revenue_by_year",
        ):
            mapping = getattr(self, mname)
            for yr, val in mapping.items():
                if isinstance(val, bool) or not math.isfinite(val):
                    raise ValueError(
                        f"ScenarioForecastInput.{mname}[{yr}] must be finite; got {val!r}"
                    )


@dataclass(frozen=True)
class SegmentYearOutput:
    """Computed annual revenue, cost, gross profit, and utilization for one segment."""

    segment_id: str
    name: str
    year: int
    revenue: float
    cost: float
    gross_profit: float
    gross_margin: float | None
    volume_price_mode: bool
    fallback_used: bool
    utilization_rate: float | None
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "segment_id": self.segment_id,
            "name": self.name,
            "year": self.year,
            "revenue": self.revenue,
            "cost": self.cost,
            "gross_profit": self.gross_profit,
            "gross_margin": self.gross_margin,
            "volume_price_mode": self.volume_price_mode,
            "fallback_used": self.fallback_used,
            "utilization_rate": self.utilization_rate,
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class ForecastYearOutput:
    """Consolidated annual P&L and FCFF bridge output for one forecast year."""

    year: int
    segment_revenue_sum: float
    intersegment_elimination: float
    unallocated_revenue: float
    consolidated_revenue: float
    gross_profit: float
    gross_margin: float | None
    operating_expenses: float
    operating_profit: float
    operating_margin: float | None
    nopat: float
    da: float
    total_operating_capex: float
    ending_nwc: float
    delta_nwc: float
    fcff: float
    segment_outputs: tuple[SegmentYearOutput, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "year": self.year,
            "segment_revenue_sum": self.segment_revenue_sum,
            "intersegment_elimination": self.intersegment_elimination,
            "unallocated_revenue": self.unallocated_revenue,
            "consolidated_revenue": self.consolidated_revenue,
            "gross_profit": self.gross_profit,
            "gross_margin": self.gross_margin,
            "operating_expenses": self.operating_expenses,
            "operating_profit": self.operating_profit,
            "operating_margin": self.operating_margin,
            "nopat": self.nopat,
            "da": self.da,
            "total_operating_capex": self.total_operating_capex,
            "ending_nwc": self.ending_nwc,
            "delta_nwc": self.delta_nwc,
            "fcff": self.fcff,
            "segment_outputs": [s.to_dict() for s in self.segment_outputs],
        }


@dataclass(frozen=True)
class ScenarioValuationOutput:
    """Complete multi-year forecast and DCF intrinsic value for one scenario."""

    scenario: str
    status: str  # "ok" | "blocked" | "not_applicable"
    years: tuple[ForecastYearOutput, ...]
    pv_explicit_fcff: float | None
    terminal_value: float | None
    pv_terminal_value: float | None
    terminal_value_share_pct: float | None
    enterprise_value: float | None
    equity_value: float | None
    intrinsic_value_per_share: float | None
    wacc: float
    terminal_growth: float
    sensitivity_grid: dict[str, dict[str, float | None]]
    fallback_segments: tuple[str, ...]
    confirmed_assumptions_count: int
    draft_assumptions_count: int
    warnings: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario": self.scenario,
            "status": self.status,
            "years": [y.to_dict() for y in self.years],
            "pv_explicit_fcff": self.pv_explicit_fcff,
            "terminal_value": self.terminal_value,
            "pv_terminal_value": self.pv_terminal_value,
            "terminal_value_share_pct": self.terminal_value_share_pct,
            "enterprise_value": self.enterprise_value,
            "equity_value": self.equity_value,
            "intrinsic_value_per_share": self.intrinsic_value_per_share,
            "wacc": self.wacc,
            "terminal_growth": self.terminal_growth,
            "sensitivity_grid": self.sensitivity_grid,
            "fallback_segments": list(self.fallback_segments),
            "confirmed_assumptions_count": self.confirmed_assumptions_count,
            "draft_assumptions_count": self.draft_assumptions_count,
            "warnings": list(self.warnings),
        }


def _discount_fcffs(
    fcffs: Sequence[float],
    wacc: float,
    terminal_growth: float,
    net_debt: float,
    minority_interest: float,
    non_operating_assets: float,
    diluted_shares: float,
) -> tuple[float, float, float, float, float, float] | None:
    """Return (pv_explicit, tv, pv_tv, ev, equity_val, per_share) or None if invalid."""
    if (
        not (math.isfinite(wacc) and math.isfinite(terminal_growth) and math.isfinite(diluted_shares))
        or wacc <= 0.0
        or wacc <= terminal_growth
        or diluted_shares <= 0.0
        or not fcffs
    ):
        return None
    pv_explicit = sum(cf / ((1.0 + wacc) ** idx) for idx, cf in enumerate(fcffs, start=1))
    last_cf = fcffs[-1]
    # Floor terminal value at 0 when final explicit FCFF <= 0 (limited liability; no perpetual cash burn)
    tv = (last_cf * (1.0 + terminal_growth)) / (wacc - terminal_growth) if last_cf > 0.0 else 0.0
    pv_tv = tv / ((1.0 + wacc) ** len(fcffs))
    ev = pv_explicit + pv_tv
    # Cash already deducted inside net_debt; never add cash back twice (§5.4 #2)
    equity_val = ev - net_debt - minority_interest + non_operating_assets
    per_share = equity_val / diluted_shares
    if not all(math.isfinite(x) for x in (pv_explicit, tv, pv_tv, ev, equity_val, per_share)):
        return None
    return pv_explicit, tv, pv_tv, ev, equity_val, per_share


def run_scenario_forecast(
    spec: ScenarioForecastInput,
    *,
    archetype: AccountingArchetype | str = AccountingArchetype.INDUSTRIAL,
) -> ScenarioValuationOutput:
    """Run one deterministic manufacturing scenario forecast and FCFF DCF bridge."""
    arch_str = archetype.value if isinstance(archetype, AccountingArchetype) else str(archetype)
    confirmed_cnt = sum(1 for a in spec.assumptions if a.is_confirmed)
    draft_cnt = sum(1 for a in spec.assumptions if not a.is_confirmed)

    if arch_str == AccountingArchetype.FINANCIAL.value:
        return ScenarioValuationOutput(
            scenario=spec.scenario,
            status="not_applicable",
            years=(),
            pv_explicit_fcff=None,
            terminal_value=None,
            pv_terminal_value=None,
            terminal_value_share_pct=None,
            enterprise_value=None,
            equity_value=None,
            intrinsic_value_per_share=None,
            wacc=spec.wacc,
            terminal_growth=spec.terminal_growth,
            sensitivity_grid={},
            fallback_segments=(),
            confirmed_assumptions_count=confirmed_cnt,
            draft_assumptions_count=draft_cnt,
            warnings=("Financial archetype: industrial manufacturing FCFF model is not applicable.",),
        )

    if not math.isfinite(spec.tax_rate) or not (0.0 <= spec.tax_rate < 1.0):
        raise ValueError(f"tax_rate must be finite and in [0, 1); got {spec.tax_rate!r}")
    seen_seg_ids: set[str] = set()
    for seg in spec.segments:
        if seg.segment_id in seen_seg_ids:
            raise ValueError(f"Duplicate segment_id in forecast: {seg.segment_id!r}")
        seen_seg_ids.add(seg.segment_id)

    if not spec.segments:
        return ScenarioValuationOutput(
            scenario=spec.scenario,
            status="blocked",
            years=(),
            pv_explicit_fcff=None,
            terminal_value=None,
            pv_terminal_value=None,
            terminal_value_share_pct=None,
            enterprise_value=None,
            equity_value=None,
            intrinsic_value_per_share=None,
            wacc=spec.wacc,
            terminal_growth=spec.terminal_growth,
            sensitivity_grid={},
            fallback_segments=(),
            confirmed_assumptions_count=confirmed_cnt,
            draft_assumptions_count=draft_cnt,
            warnings=("Blocked: no segments provided for forecast.",),
        )

    all_years = sorted({d.year for seg in spec.segments for d in seg.drivers})
    if not all_years:
        return ScenarioValuationOutput(
            scenario=spec.scenario,
            status="blocked",
            years=(),
            pv_explicit_fcff=None,
            terminal_value=None,
            pv_terminal_value=None,
            terminal_value_share_pct=None,
            enterprise_value=None,
            equity_value=None,
            intrinsic_value_per_share=None,
            wacc=spec.wacc,
            terminal_growth=spec.terminal_growth,
            sensitivity_grid={},
            fallback_segments=(),
            confirmed_assumptions_count=confirmed_cnt,
            draft_assumptions_count=draft_cnt,
            warnings=("Blocked: no forecast years found in segment drivers.",),
        )

    warnings: list[str] = []
    fallback_segments: list[str] = []
    prev_seg_rev: dict[str, float] = {seg.segment_id: seg.base_revenue for seg in spec.segments}
    prev_nwc = spec.base_nwc
    year_outputs: list[ForecastYearOutput] = []

    for yr in all_years:
        seg_outs: list[SegmentYearOutput] = []
        seg_rev_sum = 0.0
        seg_gp_sum = 0.0

        for seg in spec.segments:
            drv = next((d for d in seg.drivers if d.year == yr), None)
            seg_warns: list[str] = []
            if drv is not None and drv.volume is not None and drv.asp is not None and drv.unit_cost is not None:
                rev = drv.volume * drv.asp
                cost = drv.volume * drv.unit_cost
                gp = rev - cost
                gm = (gp / rev) if rev > 0.0 else None
                util = (drv.volume / drv.capacity) if (drv.capacity is not None and drv.capacity > 0.0) else None
                if util is not None and util > 1.0:
                    msg = f"Segment '{seg.name}' FY{yr} volume exceeds stated capacity (utilization={util:.1%})."
                    seg_warns.append(msg)
                    warnings.append(msg)
                vol_mode = True
                fb_used = False
            else:
                g_fb = drv.revenue_growth_fallback if (drv is not None and drv.revenue_growth_fallback is not None) else 0.0
                gm_fb = drv.gross_margin_fallback if (drv is not None and drv.gross_margin_fallback is not None) else seg.base_gross_margin
                rev = prev_seg_rev[seg.segment_id] * (1.0 + g_fb)
                gp = rev * gm_fb
                cost = rev - gp
                gm = gm_fb
                util = None
                vol_mode = False
                fb_used = True
                if seg.name not in fallback_segments:
                    fallback_segments.append(seg.name)
                msg = f"Segment '{seg.name}' FY{yr} missing volume/price/cost drivers; fell back to revenue growth ({g_fb:.1%})."
                seg_warns.append(msg)
                warnings.append(msg)

            prev_seg_rev[seg.segment_id] = rev
            seg_rev_sum += rev
            seg_gp_sum += gp
            seg_outs.append(
                SegmentYearOutput(
                    segment_id=seg.segment_id,
                    name=seg.name,
                    year=yr,
                    revenue=rev,
                    cost=cost,
                    gross_profit=gp,
                    gross_margin=gm,
                    volume_price_mode=vol_mode,
                    fallback_used=fb_used,
                    utilization_rate=util,
                    warnings=tuple(seg_warns),
                )
            )

        elim = safe_float(spec.intersegment_elimination_by_year.get(yr), 0.0)
        unalloc = safe_float(spec.unallocated_revenue_by_year.get(yr), 0.0)
        consol_rev = seg_rev_sum - elim + unalloc
        gp_ratio = (seg_gp_sum / seg_rev_sum) if seg_rev_sum > 0.0 else 0.0
        # Apply segment gross profit plus unallocated contribution conservatively at blended GM
        consol_gp = seg_gp_sum + (unalloc - elim) * gp_ratio
        consol_gm = (consol_gp / consol_rev) if consol_rev > 0.0 else None

        opex_ratio = safe_float(spec.opex_ratio_by_year.get(yr), 0.0)
        opex = consol_rev * opex_ratio
        op = consol_gp - opex
        op_margin = (op / consol_rev) if consol_rev > 0.0 else None
        nopat = op * (1.0 - spec.tax_rate)
        da = consol_rev * max(0.0, spec.da_ratio_of_revenue)
        if yr in spec.total_capex_by_year:
            total_capex = abs(float(spec.total_capex_by_year[yr]))
        else:
            total_capex = da
            warnings.append(f"FY{yr} total_capex_by_year not provided; fell back to D&A ({da:.2f}).")
        ending_nwc = consol_rev * spec.nwc_ratio_of_revenue
        delta_nwc = ending_nwc - prev_nwc
        prev_nwc = ending_nwc

        fcff = nopat + da - total_capex - delta_nwc
        year_outputs.append(
            ForecastYearOutput(
                year=yr,
                segment_revenue_sum=seg_rev_sum,
                intersegment_elimination=elim,
                unallocated_revenue=unalloc,
                consolidated_revenue=consol_rev,
                gross_profit=consol_gp,
                gross_margin=consol_gm,
                operating_expenses=opex,
                operating_profit=op,
                operating_margin=op_margin,
                nopat=nopat,
                da=da,
                total_operating_capex=total_capex,
                ending_nwc=ending_nwc,
                delta_nwc=delta_nwc,
                fcff=fcff,
                segment_outputs=tuple(seg_outs),
            )
        )

    if min(all_years) <= spec.base_year:
        warnings.append(
            f"Forecast year {min(all_years)} is not strictly after base_year {spec.base_year}."
        )
    if len(all_years) >= 2 and any(b - a != 1 for a, b in itertools.pairwise(all_years)):
        warnings.append(f"Non-contiguous forecast years detected: {all_years}.")

    fcffs = [y.fcff for y in year_outputs]
    if fcffs and fcffs[-1] <= 0.0:
        warnings.append(
            "Final explicit year FCFF <= 0; terminal value floored at 0 (no perpetual negative cash burn assumed)."
        )
    safe_wacc = spec.wacc if math.isfinite(spec.wacc) else 0.0
    safe_g = spec.terminal_growth if math.isfinite(spec.terminal_growth) else 0.0
    if (
        not (math.isfinite(spec.wacc) and math.isfinite(spec.terminal_growth))
        or spec.wacc <= 0.0
        or spec.wacc <= spec.terminal_growth
    ):
        warnings.append(
            f"Blocked DCF: wacc ({safe_wacc:.4f}) must be finite, positive, and exceed terminal_growth ({safe_g:.4f})."
        )
        return ScenarioValuationOutput(
            scenario=spec.scenario,
            status="blocked",
            years=tuple(year_outputs),
            pv_explicit_fcff=None,
            terminal_value=None,
            pv_terminal_value=None,
            terminal_value_share_pct=None,
            enterprise_value=None,
            equity_value=None,
            intrinsic_value_per_share=None,
            wacc=safe_wacc,
            terminal_growth=safe_g,
            sensitivity_grid={},
            fallback_segments=tuple(fallback_segments),
            confirmed_assumptions_count=confirmed_cnt,
            draft_assumptions_count=draft_cnt,
            warnings=tuple(dict.fromkeys(warnings)),
        )

    disc = _discount_fcffs(
        fcffs,
        spec.wacc,
        spec.terminal_growth,
        spec.base_net_debt,
        spec.minority_interest,
        spec.non_operating_assets,
        spec.diluted_shares,
    )
    if disc is None:
        warnings.append("Blocked DCF: invalid shares or non-finite valuation output.")
        return ScenarioValuationOutput(
            scenario=spec.scenario,
            status="blocked",
            years=tuple(year_outputs),
            pv_explicit_fcff=None,
            terminal_value=None,
            pv_terminal_value=None,
            terminal_value_share_pct=None,
            enterprise_value=None,
            equity_value=None,
            intrinsic_value_per_share=None,
            wacc=safe_wacc,
            terminal_growth=safe_g,
            sensitivity_grid={},
            fallback_segments=tuple(fallback_segments),
            confirmed_assumptions_count=confirmed_cnt,
            draft_assumptions_count=draft_cnt,
            warnings=tuple(dict.fromkeys(warnings)),
        )

    pv_explicit, tv, pv_tv, ev, eq_val, per_sh = disc
    tv_share = (pv_tv / ev) if (ev > 0.0 and pv_tv >= 0.0) else None

    # WACC (±1%) × terminal_growth (±0.5%) sensitivity grid
    sensitivity: dict[str, dict[str, float | None]] = {}
    for dw in (-0.01, 0.0, 0.01):
        w = spec.wacc + dw
        row_key = f"wacc_{w:.3f}"
        sensitivity[row_key] = {}
        for dg in (-0.005, 0.0, 0.005):
            g = spec.terminal_growth + dg
            col_key = f"g_{g:.3f}"
            res = _discount_fcffs(
                fcffs,
                w,
                g,
                spec.base_net_debt,
                spec.minority_interest,
                spec.non_operating_assets,
                spec.diluted_shares,
            )
            sensitivity[row_key][col_key] = res[5] if res is not None else None

    return ScenarioValuationOutput(
        scenario=spec.scenario,
        status="ok",
        years=tuple(year_outputs),
        pv_explicit_fcff=pv_explicit,
        terminal_value=tv,
        pv_terminal_value=pv_tv,
        terminal_value_share_pct=tv_share,
        enterprise_value=ev,
        equity_value=eq_val,
        intrinsic_value_per_share=per_sh,
        wacc=spec.wacc,
        terminal_growth=spec.terminal_growth,
        sensitivity_grid=sensitivity,
        fallback_segments=tuple(fallback_segments),
        confirmed_assumptions_count=confirmed_cnt,
        draft_assumptions_count=draft_cnt,
        warnings=tuple(dict.fromkeys(warnings)),
    )


def run_three_scenario_forecast(
    scenarios: Sequence[ScenarioForecastInput],
    *,
    archetype: AccountingArchetype | str = AccountingArchetype.INDUSTRIAL,
) -> dict[str, Any]:
    """Run Bear / Base / Bull scenarios and return structured comparison bundle."""
    results: dict[str, ScenarioValuationOutput] = {}
    for sc in scenarios:
        results[sc.scenario] = run_scenario_forecast(sc, archetype=archetype)

    values = {
        name: out.intrinsic_value_per_share
        for name, out in results.items()
        if out.intrinsic_value_per_share is not None
    }
    return {
        "scenarios": {name: out.to_dict() for name, out in results.items()},
        "value_range_per_share": {
            "min": min(values.values()) if values else None,
            "max": max(values.values()) if values else None,
            "by_scenario": values,
        },
    }


def compare_forecast_vs_actual(
    forecast_year: ForecastYearOutput,
    *,
    actual_revenue: float,
    actual_operating_profit: float,
    actual_fcff: float,
    stage_label: str = "pre_official",
) -> dict[str, Any]:
    """Compare a locked pre-disclosure forecast year against reported actuals."""

    for label, val in (
        ("actual_revenue", actual_revenue),
        ("actual_operating_profit", actual_operating_profit),
        ("actual_fcff", actual_fcff),
    ):
        if not math.isfinite(val):
            raise ValueError(f"{label} must be finite; got {val!r}")

    def _var(act: float, fc: float) -> dict[str, float | None]:
        diff = act - fc
        pct = (diff / abs(fc)) if abs(fc) > 1e-9 else None
        return {"forecast": fc, "actual": act, "variance": diff, "variance_pct": pct}

    return {
        "year": forecast_year.year,
        "stage_label": stage_label,
        "revenue": _var(actual_revenue, forecast_year.consolidated_revenue),
        "operating_profit": _var(actual_operating_profit, forecast_year.operating_profit),
        "fcff": _var(actual_fcff, forecast_year.fcff),
    }


__all__ = [
    "ForecastAssumption",
    "ForecastYearOutput",
    "ScenarioForecastInput",
    "ScenarioValuationOutput",
    "SegmentDriverYear",
    "SegmentForecastInput",
    "SegmentYearOutput",
    "compare_forecast_vs_actual",
    "run_scenario_forecast",
    "run_three_scenario_forecast",
]
