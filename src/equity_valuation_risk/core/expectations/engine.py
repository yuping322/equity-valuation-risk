"""Expectations & Floor Valuation Engine (M2 Stage 3).

Pure stdlib + core.ledger/core.verdict module implementing:
1. Transparent deterministic WACC protocol (no noisy CAPM Beta)
2. Clean Asset Floor per share (conservative liquidation/replacement floor)
3. Clean EPV Floor per share with WACC sensitivity band
4. Reverse DCF Implied 5Y FCF CAGR via deterministic bisection
5. Survivorship-adjusted Base-Rate Feasibility & Regime Labeling
"""

from __future__ import annotations

import math
import statistics

from equity_valuation_risk.core.expectations.base_rates import BaseRateTable
from equity_valuation_risk.core.ledger import CanonicalFinancialLedger, FinancialPeriod
from equity_valuation_risk.core.verdict import (
    ExpectationsValuation,
    GateAction,
    GateResult,
    NormalizedFinancials,
)

WACC_FLOOR = 0.06
WACC_CEILING = 0.14
WACC_BAND_DELTA = 0.01
BISECTION_LOW_G = -0.40
BISECTION_HIGH_G = 0.80
BISECTION_MAX_ITER = 80
BISECTION_REL_TOL = 1e-10

AR_HAIRCUT_RATE = 0.15
INVENTORY_EXCESS_HAIRCUT_RATE = 0.20
DEBT_CREDIT_SPREAD = 0.02
STATUTORY_TAX_RATE = 0.25
MAX_DEBT_WEIGHT_ADJUSTMENT = 0.40


def compute_transparent_wacc(
    rf_10y: float,
    erp: float = 0.065,
    clean_debt: float = 0.0,
    market_cap: float = 0.0,
) -> tuple[float, str]:
    """Compute deterministic WACC without noisy CAPM Beta, clamped to [6%, 14%]."""
    ke = rf_10y + erp
    if clean_debt > 0.0 and market_cap > 0.0:
        raw_debt_weight = clean_debt / (market_cap + clean_debt)
        debt_weight = min(MAX_DEBT_WEIGHT_ADJUSTMENT, raw_debt_weight)
        kd_after_tax = (rf_10y + DEBT_CREDIT_SPREAD) * (1.0 - STATUTORY_TAX_RATE)
        blended = (1.0 - debt_weight) * ke + debt_weight * kd_after_tax
        wacc = max(WACC_FLOOR, min(WACC_CEILING, blended))
        note = (
            f"WACC={wacc:.4f} (rf={rf_10y:.4f}, erp={erp:.4f}, ke={ke:.4f}, "
            f"debt_weight={debt_weight:.4f}, kd_after_tax={kd_after_tax:.4f})"
        )
    else:
        wacc = max(WACC_FLOOR, min(WACC_CEILING, ke))
        note = f"WACC={wacc:.4f} (rf={rf_10y:.4f}, erp={erp:.4f}, unlevered)"
    return wacc, note


def forward_dcf_enterprise_value(
    base_fcf: float,
    growth_rate: float,
    wacc: float,
    fade_years: int = 5,
    terminal_growth: float = 0.02,
) -> float:
    """Compute forward Enterprise Value from 5Y growing FCF + Gordon terminal value."""
    if wacc <= terminal_growth:
        raise ValueError(f"wacc ({wacc}) must exceed terminal_growth ({terminal_growth})")
    pv = 0.0
    fcf_t = base_fcf
    for year in range(1, fade_years + 1):
        fcf_t = fcf_t * (1.0 + growth_rate)
        pv += fcf_t / ((1.0 + wacc) ** year)
    terminal_value = (fcf_t * (1.0 + terminal_growth)) / (wacc - terminal_growth)
    pv_terminal = terminal_value / ((1.0 + wacc) ** fade_years)
    return pv + pv_terminal


def solve_implied_fcf_cagr(
    target_ev: float,
    base_fcf: float,
    wacc: float,
    fade_years: int = 5,
    terminal_growth: float = 0.02,
    low_g: float = BISECTION_LOW_G,
    high_g: float = BISECTION_HIGH_G,
) -> tuple[float | None, str | None]:
    """Solve for implied FCF CAGR over fade_years via deterministic bisection."""
    if not all(math.isfinite(x) for x in (target_ev, base_fcf, wacc, terminal_growth, low_g, high_g)):
        return None, "Reverse DCF skipped: non-finite input parameter"
    if base_fcf <= 0.0:
        return None, f"Reverse DCF skipped: clean_fcf={base_fcf:.2f} <= 0"
    if target_ev <= 0.0:
        return None, f"Reverse DCF skipped: enterprise_value={target_ev:.2f} <= 0"
    if wacc <= terminal_growth:
        return (
            None,
            f"Reverse DCF skipped: wacc={wacc:.4f} <= terminal_growth={terminal_growth:.4f}",
        )

    ev_low = forward_dcf_enterprise_value(base_fcf, low_g, wacc, fade_years, terminal_growth)
    if target_ev <= ev_low:
        return (
            low_g,
            f"Reverse DCF floored at {low_g:.2%}: target EV ({target_ev:.2f}) <= EV at {low_g:.2%} ({ev_low:.2f})",
        )

    ev_high = forward_dcf_enterprise_value(base_fcf, high_g, wacc, fade_years, terminal_growth)
    if target_ev >= ev_high:
        return (
            high_g,
            f"Reverse DCF capped at {high_g:.2%}: target EV ({target_ev:.2f}) >= EV at {high_g:.2%} ({ev_high:.2f})",
        )

    lo = low_g
    hi = high_g
    mid = 0.5 * (lo + hi)
    for _ in range(BISECTION_MAX_ITER):
        mid = 0.5 * (lo + hi)
        ev_mid = forward_dcf_enterprise_value(base_fcf, mid, wacc, fade_years, terminal_growth)
        if abs(ev_mid - target_ev) <= BISECTION_REL_TOL * max(1.0, abs(target_ev)):
            break
        if ev_mid < target_ev:
            lo = mid
        else:
            hi = mid
    return mid, None


def _compute_ar_and_inventory_excess(periods: list[FinancialPeriod]) -> tuple[float, float]:
    """Extract latest PIT accounts receivable and excess inventory relative to prior periods."""
    if not periods:
        return 0.0, 0.0

    latest = periods[-1]
    ar = max(0.0, latest.accounts_receivable)
    latest_inv = max(0.0, latest.inventory)
    if latest_inv <= 0.0:
        return ar, 0.0

    if latest.revenue <= 0.0:
        return ar, latest_inv

    prior_ratios = [
        max(0.0, p.inventory) / p.revenue
        for p in periods[:-1]
        if p.revenue > 0.0 and p.inventory >= 0.0
    ]
    if not prior_ratios:
        return ar, 0.0

    prior_ratios.sort()
    n = len(prior_ratios)
    if n % 2 == 1:
        median_ratio = prior_ratios[n // 2]
    else:
        median_ratio = 0.5 * (prior_ratios[n // 2 - 1] + prior_ratios[n // 2])

    expected_inv = median_ratio * latest.revenue
    inventory_excess = max(0.0, latest_inv - expected_inv)
    return ar, inventory_excess


def evaluate_expectations(
    ledger: CanonicalFinancialLedger,
    normalized: NormalizedFinancials,
    gate_result: GateResult,
    base_rate_table: BaseRateTable | None = None,
    erp: float = 0.065,
    fade_years: int = 5,
    terminal_growth: float = 0.02,
    decision_at: str | None = None,
    fixed_wacc: float | None = None,
    allow_owner_earnings_fallback: bool = False,
) -> ExpectationsValuation:
    """Evaluate floor values (Asset & EPV), reverse-DCF implied growth, base rate, and regime."""
    notes: list[str] = []
    blocked_metrics: list[str] = []

    if not normalized.archetype_supported:
        notes.append(f"Archetype {ledger.archetype.value} is not supported by expectations engine")
        return ExpectationsValuation(
            clean_asset_floor_per_share=None,
            clean_epv_per_share=None,
            clean_epv_band={},
            implied_5y_fcf_cagr=None,
            base_rate_probability=None,
            base_rate_sample_size=0,
            regime_label="UNSUPPORTED",
            wacc_used=0.0,
            margin_of_safety_pct=None,
            notes=notes,
        )

    market = ledger.market_data
    if market is None or market.shares_outstanding <= 0.0:
        reason = "market_data is missing" if market is None else f"shares_outstanding={market.shares_outstanding} <= 0"
        notes.append(f"Expectations valuation unsupported: {reason}")
        return ExpectationsValuation(
            clean_asset_floor_per_share=None,
            clean_epv_per_share=None,
            clean_epv_band={},
            implied_5y_fcf_cagr=None,
            base_rate_probability=None,
            base_rate_sample_size=0,
            regime_label="UNSUPPORTED",
            wacc_used=0.0,
            margin_of_safety_pct=None,
            notes=notes,
        )

    shares = market.shares_outstanding
    price = market.price
    market_cap = market.market_cap if market.market_cap > 0.0 else price * shares
    if market.market_cap <= 0.0 and market_cap > 0.0:
        notes.append(f"market_cap derived from price * shares_outstanding = {market_cap:.2f}")
    if price <= 0.0 and market_cap > 0.0:
        price = market_cap / shares
        notes.append(f"price derived from market_cap / shares_outstanding = {price:.4f}")
    price_missing = price <= 0.0 and market_cap <= 0.0
    if price_missing:
        notes.append(
            "Market price missing (price and market_cap <= 0): disabled reverse DCF and "
            "margin of safety while preserving intrinsic Asset Floor and EPV."
        )
        blocked_metrics.extend(["implied_5y_fcf_cagr", "margin_of_safety_pct"])

    # Transparent deterministic WACC (or researcher-locked fixed_wacc for price-refresh invariance)
    if fixed_wacc is not None and fixed_wacc > 0.0:
        wacc = max(WACC_FLOOR, min(WACC_CEILING, float(fixed_wacc)))
        wacc_note = f"WACC={wacc:.4f} (fixed researcher-confirmed discount rate)"
    else:
        wacc, wacc_note = compute_transparent_wacc(
            rf_10y=market.risk_free_rate_10y,
            erp=erp,
            clean_debt=normalized.clean_debt,
            market_cap=market_cap,
        )
    notes.append(wacc_note)

    # 1. Clean Asset Floor per share
    effective_as_of = decision_at or ledger.as_of or market.as_of
    pit_periods = ledger.pit_periods(effective_as_of) if effective_as_of else []
    if not pit_periods:
        notes.append("Expectations valuation unsupported: no PIT financial periods available")
        return ExpectationsValuation(
            clean_asset_floor_per_share=None,
            clean_epv_per_share=None,
            clean_epv_band={},
            implied_5y_fcf_cagr=None,
            base_rate_probability=None,
            base_rate_sample_size=0,
            regime_label="UNSUPPORTED",
            wacc_used=wacc,
            margin_of_safety_pct=None,
            notes=notes,
        )
    ar, inventory_excess = _compute_ar_and_inventory_excess(pit_periods)
    ar_haircut = AR_HAIRCUT_RATE * ar
    inv_haircut = INVENTORY_EXCESS_HAIRCUT_RATE * inventory_excess
    raw_asset_floor = normalized.clean_tangible_equity - ar_haircut - inv_haircut
    clean_asset_floor_per_share = max(0.0, raw_asset_floor / shares)
    notes.append(
        f"Asset floor: tangible_equity={normalized.clean_tangible_equity:.2f} "
        f"- 15% AR ({ar_haircut:.2f}) - 20% excess_inv ({inv_haircut:.2f}) "
        f"= {raw_asset_floor:.2f} -> {clean_asset_floor_per_share:.4f}/sh"
    )

    # 2. Clean EPV Floor per share & WACC sensitivity band
    wacc_low = max(0.03, wacc - WACC_BAND_DELTA)
    wacc_high = wacc + WACC_BAND_DELTA
    epv_low = ((normalized.clean_nopat / wacc_low) - normalized.clean_net_debt) / shares
    epv_base = ((normalized.clean_nopat / wacc) - normalized.clean_net_debt) / shares
    epv_high = ((normalized.clean_nopat / wacc_high) - normalized.clean_net_debt) / shares
    clean_epv_per_share = epv_base
    clean_epv_band = {
        "wacc_low": epv_low,
        "wacc_base": epv_base,
        "wacc_high": epv_high,
    }

    # 3. Reverse DCF Implied 5Y FCF CAGR
    if price_missing:
        implied_5y_fcf_cagr = None
        dcf_note = None
    else:
        enterprise_value = market_cap + normalized.clean_net_debt
        implied_5y_fcf_cagr, dcf_note = solve_implied_fcf_cagr(
            target_ev=enterprise_value,
            base_fcf=normalized.clean_fcf,
            wacc=wacc,
            fade_years=fade_years,
            terminal_growth=terminal_growth,
        )
        if dcf_note:
            notes.append(dcf_note)
        if (
            implied_5y_fcf_cagr is None
            and allow_owner_earnings_fallback
            and normalized.clean_fcf <= 0.0
            and normalized.clean_nopat > 0.0
        ):
            implied_5y_fcf_cagr, fallback_note = solve_implied_fcf_cagr(
                target_ev=enterprise_value,
                base_fcf=normalized.clean_nopat,
                wacc=wacc,
                fade_years=fade_years,
                terminal_growth=terminal_growth,
            )
            notes.append(
                f"Owner-earnings fallback: clean_fcf ({normalized.clean_fcf:.2f}) <= 0 with positive "
                f"clean_nopat ({normalized.clean_nopat:.2f}); used clean_nopat as steady-state FCF proxy "
                f"(expansion Capex / WC growth excluded)."
            )
            if fallback_note:
                notes.append(fallback_note)
        if implied_5y_fcf_cagr is None and "implied_5y_fcf_cagr" not in blocked_metrics:
            blocked_metrics.append("implied_5y_fcf_cagr")

    # 4. Base-Rate Feasibility & Margin of Safety
    table = base_rate_table if base_rate_table is not None else BaseRateTable()
    industry_label = market.sw_l3_industry or market.sw_l3_code
    if implied_5y_fcf_cagr is not None:
        base_rate_probability, base_rate_sample_size = table.feasibility_probability(
            implied_5y_fcf_cagr,
            industry_label,
        )
    else:
        resolved = table.resolve_distribution(industry_label)
        base_rate_probability = None
        base_rate_sample_size = resolved.sample_size

    margin_of_safety_pct: float | None = None
    if not price_missing and clean_epv_per_share > 0.0:
        raw_mos = (clean_epv_per_share - price) / clean_epv_per_share
        if raw_mos < -2.0:
            margin_of_safety_pct = -2.0
            notes.append(
                f"EPV margin of safety floored at -200.0% (raw={raw_mos:.1%}) due to thin post-debt equity EPV."
            )
        else:
            margin_of_safety_pct = raw_mos
    if not price_missing and clean_asset_floor_per_share > clean_epv_per_share and clean_asset_floor_per_share > 0.0:
        af_mos = (clean_asset_floor_per_share - price) / clean_asset_floor_per_share
        notes.append(
            f"Asset floor ({clean_asset_floor_per_share:.2f}/sh) exceeds EPV ({clean_epv_per_share:.2f}/sh); "
            f"asset-floor MOS={af_mos:.1%}."
        )

    # 5. Regime Labeling
    pe_ttm = market.pe_ttm
    pb = market.pb
    looks_cheap = (pe_ttm is not None and 0.0 < pe_ttm <= 15.0) or (
        pb is not None and 0.0 < pb <= 1.5
    )
    epv_weak = clean_epv_per_share < price * 0.6

    expanding_earnings = False
    if len(pit_periods) >= 2:
        latest_ni = pit_periods[-1].net_profit_parent
        prev_ni = pit_periods[-2].net_profit_parent
        hist_pos_ni = [p.net_profit_parent for p in pit_periods[:-1] if p.net_profit_parent > 0.0]
        if (
            latest_ni > 0.0
            and prev_ni > 0.0
            and hist_pos_ni
            and latest_ni >= 1.25 * statistics.median(hist_pos_ni)
            and (latest_ni - prev_ni) / prev_ni >= 0.15
        ):
            expanding_earnings = True

    if price_missing:
        regime_label = "PRICE_MISSING"
    elif gate_result.action == GateAction.VETO or (looks_cheap and gate_result.action == GateAction.REDUCE):
        regime_label = "VALUE_TRAP"
    elif looks_cheap and epv_weak:
        if gate_result.action == GateAction.PASS and expanding_earnings:
            regime_label = "GROWTH_PRICED_IN"
            notes.append(
                "Regime GROWTH_PRICED_IN: EPV trails current price due to multi-year historical averaging, "
                "while latest earnings show strong expansion (>=1.25x historical median & >=15% YoY) with PASS gate."
            )
        else:
            regime_label = "VALUE_TRAP"
    elif (
        base_rate_probability is not None
        and base_rate_probability >= 0.70
        and gate_result.action == GateAction.PASS
        and margin_of_safety_pct is not None
        and margin_of_safety_pct > 0.0
    ):
        regime_label = "HIGH_CONVICTION_MOS"
    elif base_rate_probability is not None and base_rate_probability <= 0.15:
        regime_label = "EXPECTATION_CROWDED"
    else:
        regime_label = "FAIR"

    return ExpectationsValuation(
        clean_asset_floor_per_share=clean_asset_floor_per_share,
        clean_epv_per_share=clean_epv_per_share,
        clean_epv_band=clean_epv_band,
        implied_5y_fcf_cagr=implied_5y_fcf_cagr,
        base_rate_probability=base_rate_probability,
        base_rate_sample_size=base_rate_sample_size,
        regime_label=regime_label,
        wacc_used=wacc,
        margin_of_safety_pct=margin_of_safety_pct,
        notes=notes,
        blocked_metrics=blocked_metrics,
    )
