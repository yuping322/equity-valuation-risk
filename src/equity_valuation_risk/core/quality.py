"""Pure deterministic multi-year business quality & capital allocation engine (P2, §5.2).

Standard-library + ``core.*`` only (zero external or I/O dependencies).
Computes multi-year FY series of ROIC, 3Y/5Y ROIIC, cash conversion (with explicit
negative-earnings cash-shortfall handling), M&A goodwill jump annotations, financial
resilience, dividend quality, and management fulfillment—never collapsing distinct
risks into a single opaque composite score.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from equity_valuation_risk.core.capital_allocation.commitment_tracker import (
    CommitmentObservation,
    ManagementCommitment,
    evaluate_management_commitments,
)
from equity_valuation_risk.core.capital_allocation.dividend_quality import (
    AnnualCapitalFlowPoint,
    evaluate_dividend_quality,
)
from equity_valuation_risk.core.ledger import (
    AccountingArchetype,
    CanonicalFinancialLedger,
    FinancialPeriod,
)
from equity_valuation_risk.core.normalizer.engine import (
    _infer_period_end_and_basis,
    _to_tz_iso,
)
from equity_valuation_risk.core.verdict import NormalizedFinancials

_NEAR_ZERO_DENOM_RATIO = 0.02  # |delta_IC| < 2% of start IC -> near-zero denominator
_MA_GOODWILL_JUMP_RATIO = 0.10  # delta_goodwill >= 10% of equity or prior IC -> M&A flagged


def _finite(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        f = float(val)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


def _safe_ratio(num: float, den: float) -> float | None:
    if not (math.isfinite(num) and math.isfinite(den)) or den == 0.0:
        return None
    val = num / den
    return val if math.isfinite(val) else None


def _period_debt(p: FinancialPeriod) -> float:
    return (
        max(0.0, _finite(p.short_term_debt))
        + max(0.0, _finite(p.noncurrent_liab_1y))
        + max(0.0, _finite(p.long_term_debt))
        + max(0.0, _finite(p.bonds_payable))
        + max(0.0, _finite(p.lease_liabilities))
        + max(0.0, _finite(p.perpetual_bonds))
    )


def _period_invested_capital(p: FinancialPeriod) -> float:
    tangible_eq = _finite(p.parent_equity) - max(0.0, _finite(p.goodwill))
    net_debt = _period_debt(p) - max(0.0, _finite(p.monetary_funds))
    return tangible_eq + net_debt


def _period_working_capital(p: FinancialPeriod) -> float:
    return p.accounts_receivable + p.contract_assets + p.inventory + p.prepayments


@dataclass(frozen=True)
class AnnualQualityPoint:
    """Single fiscal-year operating quality & cash-conversion snapshot."""

    fiscal_year: int
    report_period: str
    revenue: float
    operating_profit: float
    net_profit_parent: float
    nopat: float
    ocf: float
    capex: float
    fcf: float
    invested_capital_end: float
    avg_invested_capital: float
    gross_margin: float | None
    operating_margin: float | None
    roic: float | None
    roic_status: str  # "ok" | "negative_or_zero_denominator"
    ocf_to_net_profit: float | None
    fcf_to_net_profit: float | None
    cash_conversion_status: str  # "ok" | "negative_earnings"
    cash_shortfall: float | None
    reinvestment_rate: float | None
    goodwill: float
    goodwill_delta: float
    ma_impact_flag: bool
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "fiscal_year": self.fiscal_year,
            "report_period": self.report_period,
            "revenue": self.revenue,
            "operating_profit": self.operating_profit,
            "net_profit_parent": self.net_profit_parent,
            "nopat": self.nopat,
            "ocf": self.ocf,
            "capex": self.capex,
            "fcf": self.fcf,
            "invested_capital_end": self.invested_capital_end,
            "avg_invested_capital": self.avg_invested_capital,
            "gross_margin": self.gross_margin,
            "operating_margin": self.operating_margin,
            "roic": self.roic,
            "roic_status": self.roic_status,
            "ocf_to_net_profit": self.ocf_to_net_profit,
            "fcf_to_net_profit": self.fcf_to_net_profit,
            "cash_conversion_status": self.cash_conversion_status,
            "cash_shortfall": self.cash_shortfall,
            "reinvestment_rate": self.reinvestment_rate,
            "goodwill": self.goodwill,
            "goodwill_delta": self.goodwill_delta,
            "ma_impact_flag": self.ma_impact_flag,
            "notes": list(self.notes),
        }


@dataclass(frozen=True)
class RoiicWindowResult:
    """Multi-year incremental return on invested capital (ROIIC) over k fiscal years."""

    window_years: int
    start_year: int | None
    end_year: int | None
    delta_nopat: float | None
    delta_invested_capital: float | None
    roiic: float | None
    status: str  # "ok" | "insufficient_cycle_coverage" | "negative_or_near_zero_denominator"
    ma_affected: bool
    notes: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_years": self.window_years,
            "start_year": self.start_year,
            "end_year": self.end_year,
            "delta_nopat": self.delta_nopat,
            "delta_invested_capital": self.delta_invested_capital,
            "roiic": self.roiic,
            "status": self.status,
            "ma_affected": self.ma_affected,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class FinancialResilienceSummary:
    """Balance-sheet liquidity, short-debt coverage, and interest coverage summary."""

    unrestricted_cash: float
    short_term_debt_total: float
    cash_to_short_debt: float | None
    operating_profit: float
    interest_expense: float
    interest_coverage: float | None
    interest_coverage_status: str  # "ok" | "no_interest_expense" | "negative_operating_profit"
    clean_net_debt: float
    net_debt_to_ebitda: float | None
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "unrestricted_cash": self.unrestricted_cash,
            "short_term_debt_total": self.short_term_debt_total,
            "cash_to_short_debt": self.cash_to_short_debt,
            "operating_profit": self.operating_profit,
            "interest_expense": self.interest_expense,
            "interest_coverage": self.interest_coverage,
            "interest_coverage_status": self.interest_coverage_status,
            "clean_net_debt": self.clean_net_debt,
            "net_debt_to_ebitda": self.net_debt_to_ebitda,
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class QualityAndCapitalAllocationReport:
    """Disaggregated multi-year quality & capital allocation report (zero opaque composite score)."""

    archetype: str
    applicable: bool
    years_evaluated: tuple[int, ...]
    cycle_coverage_years: int
    annual_series: tuple[AnnualQualityPoint, ...]
    roiic_3y: RoiicWindowResult
    roiic_5y: RoiicWindowResult
    resilience: FinancialResilienceSummary | None
    dividend_quality: dict[str, Any] | None
    management_track_record: dict[str, Any] | None
    ma_impacted_years: tuple[int, ...]
    blocked_metrics: tuple[str, ...]
    warnings: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "archetype": self.archetype,
            "applicable": self.applicable,
            "years_evaluated": list(self.years_evaluated),
            "cycle_coverage_years": self.cycle_coverage_years,
            "annual_series": [pt.to_dict() for pt in self.annual_series],
            "roiic_3y": self.roiic_3y.to_dict(),
            "roiic_5y": self.roiic_5y.to_dict(),
            "resilience": self.resilience.to_dict() if self.resilience is not None else None,
            "dividend_quality": self.dividend_quality,
            "management_track_record": self.management_track_record,
            "ma_impacted_years": list(self.ma_impacted_years),
            "blocked_metrics": list(self.blocked_metrics),
            "warnings": list(self.warnings),
        }


def _select_fy_periods(
    ledger: CanonicalFinancialLedger,
    decision_at: str | None,
) -> list[tuple[int, FinancialPeriod]]:
    eff_as_of = decision_at if decision_at is not None else (ledger.as_of or None)
    periods = ledger.pit_periods(eff_as_of) if eff_as_of else list(ledger.periods)

    fy_by_year: dict[int, FinancialPeriod] = {}
    for p in periods:
        period_end, basis = _infer_period_end_and_basis(p.report_period)
        if period_end is None or basis != "FY":
            continue
        yr = int(period_end[:4])
        prev = fy_by_year.get(yr)
        if prev is None or _to_tz_iso(prev.known_at or prev.published_date) <= _to_tz_iso(
            p.known_at or p.published_date
        ):
            fy_by_year[yr] = p
    return sorted(fy_by_year.items(), key=lambda kv: kv[0])


def _compute_roiic_window(
    series: list[AnnualQualityPoint],
    window_years: int,
) -> RoiicWindowResult:
    if len(series) < 2:
        return RoiicWindowResult(
            window_years=window_years,
            start_year=None,
            end_year=None,
            delta_nopat=None,
            delta_invested_capital=None,
            roiic=None,
            status="insufficient_cycle_coverage",
            ma_affected=False,
            notes=f"Requires at least {window_years + 1} FY periods for {window_years}Y ROIIC (available={len(series)}).",
        )

    by_year = {pt.fiscal_year: pt for pt in series}
    end_pt = series[-1]
    target_start_year = end_pt.fiscal_year - window_years
    start_pt = by_year.get(target_start_year)
    if start_pt is None:
        return RoiicWindowResult(
            window_years=window_years,
            start_year=series[0].fiscal_year,
            end_year=end_pt.fiscal_year,
            delta_nopat=None,
            delta_invested_capital=None,
            roiic=None,
            status="insufficient_cycle_coverage",
            ma_affected=any(pt.ma_impact_flag for pt in series),
            notes=(
                f"Missing base FY {target_start_year} required for {window_years}Y ROIIC "
                f"(available FYs: {[pt.fiscal_year for pt in series]})."
            ),
        )

    window_pts = [pt for pt in series if start_pt.fiscal_year < pt.fiscal_year <= end_pt.fiscal_year]
    ma_affected = any(pt.ma_impact_flag for pt in window_pts)
    delta_nopat = end_pt.nopat - start_pt.nopat
    delta_ic = end_pt.invested_capital_end - start_pt.invested_capital_end
    min_denom = max(1.0, abs(start_pt.invested_capital_end) * _NEAR_ZERO_DENOM_RATIO)

    if delta_ic <= 0.0 or abs(delta_ic) < min_denom:
        reason = (
            "Incremental invested capital is non-positive (capital shrinkage / negative denominator); "
            if delta_ic <= 0.0
            else "Incremental invested capital is near zero; "
        )
        return RoiicWindowResult(
            window_years=window_years,
            start_year=start_pt.fiscal_year,
            end_year=end_pt.fiscal_year,
            delta_nopat=delta_nopat,
            delta_invested_capital=delta_ic,
            roiic=None,
            status="negative_or_near_zero_denominator",
            ma_affected=ma_affected,
            notes=f"{reason}displaying raw delta_nopat={delta_nopat:.2f}, delta_ic={delta_ic:.2f}; ROIIC ranking disabled.",
        )

    roiic = delta_nopat / delta_ic
    note = f"{window_years}Y ROIIC = ({delta_nopat:.2f}) / ({delta_ic:.2f}) = {roiic:.2%}."
    if ma_affected:
        note += " M&A goodwill jump detected in window; separate organic vs acquired returns."
    return RoiicWindowResult(
        window_years=window_years,
        start_year=start_pt.fiscal_year,
        end_year=end_pt.fiscal_year,
        delta_nopat=delta_nopat,
        delta_invested_capital=delta_ic,
        roiic=roiic,
        status="ok",
        ma_affected=ma_affected,
        notes=note,
    )


def evaluate_quality_and_capital_allocation(
    ledger: CanonicalFinancialLedger,
    normalized: NormalizedFinancials,
    *,
    tax_rate: float = 0.25,
    decision_at: str | None = None,
    capital_flow_points: Sequence[AnnualCapitalFlowPoint] | None = None,
    commitments: Sequence[ManagementCommitment] | None = None,
    commitment_observations: Sequence[CommitmentObservation] = (),
) -> QualityAndCapitalAllocationReport:
    """Evaluate multi-year ROIC, 3Y/5Y ROIIC, cash conversion, resilience, dividends, and commitments."""
    if not math.isfinite(tax_rate) or not (0.0 <= tax_rate < 1.0):
        raise ValueError(f"tax_rate must be finite and in [0, 1); got {tax_rate!r}")
    archetype_str = (
        ledger.archetype.value if hasattr(ledger.archetype, "value") else str(ledger.archetype)
    )
    empty_3y = RoiicWindowResult(3, None, None, None, None, None, "insufficient_cycle_coverage", False, "Not applicable.")
    empty_5y = RoiicWindowResult(5, None, None, None, None, None, "insufficient_cycle_coverage", False, "Not applicable.")

    if ledger.archetype == AccountingArchetype.FINANCIAL or not normalized.archetype_supported:
        return QualityAndCapitalAllocationReport(
            archetype=archetype_str,
            applicable=False,
            years_evaluated=(),
            cycle_coverage_years=0,
            annual_series=(),
            roiic_3y=empty_3y,
            roiic_5y=empty_5y,
            resilience=None,
            dividend_quality=None,
            management_track_record=None,
            ma_impacted_years=(),
            blocked_metrics=("roic", "roiic_3y", "roiic_5y", "net_debt_to_ebitda"),
            warnings=(
                f"Archetype {archetype_str}: industrial ROIC/ROIIC and net-debt resilience formulas are not applicable.",
            ),
        )

    fy_items = _select_fy_periods(ledger, decision_at)
    warnings: list[str] = []
    blocked_metrics: list[str] = []

    if not fy_items:
        blocked_metrics.extend(["roic", "roiic_3y", "roiic_5y"])
        warnings.append("No complete FY periods available for multi-year quality evaluation.")

    annual_series: list[AnnualQualityPoint] = []
    ma_years: list[int] = []

    for idx, (yr, p) in enumerate(fy_items):
        prev_p = fy_items[idx - 1][1] if idx > 0 else None
        nopat = p.operating_profit * (1.0 - tax_rate)
        capex_out = abs(p.capex)
        fcf = p.ocf - capex_out
        ic_end = _period_invested_capital(p)
        ic_prev = _period_invested_capital(prev_p) if prev_p is not None else ic_end
        avg_ic = 0.5 * (ic_prev + ic_end)

        pt_notes: list[str] = []
        if avg_ic <= 0.0:
            roic = None
            roic_status = "negative_or_zero_denominator"
            pt_notes.append(f"Average invested capital <= 0 ({avg_ic:.2f}); ROIC suppressed.")
            if "roic" not in blocked_metrics:
                blocked_metrics.append("roic")
        else:
            roic = _safe_ratio(nopat, avg_ic)
            roic_status = "ok" if roic is not None else "negative_or_zero_denominator"

        if p.net_profit_parent <= 0.0:
            ocf_to_np = None
            fcf_to_np = None
            cash_conv_status = "negative_earnings"
            cash_shortfall = min(0.0, fcf)
            pt_notes.append(
                f"Non-positive net profit ({p.net_profit_parent:.2f}); cash conversion multiples disabled, "
                f"reporting cash shortfall={cash_shortfall:.2f}."
            )
        else:
            ocf_to_np = _safe_ratio(p.ocf, p.net_profit_parent)
            fcf_to_np = _safe_ratio(fcf, p.net_profit_parent)
            cash_conv_status = "ok"
            cash_shortfall = min(0.0, fcf) if fcf < 0.0 else 0.0

        delta_wc = (
            _period_working_capital(p) - _period_working_capital(prev_p)
            if prev_p is not None
            else 0.0
        )
        reinvestment_rate = (
            _safe_ratio((capex_out - max(0.0, p.da)) + delta_wc, nopat)
            if nopat > 0.0
            else None
        )

        gw = max(0.0, p.goodwill)
        prev_gw = max(0.0, prev_p.goodwill) if prev_p is not None else gw
        gw_delta = gw - prev_gw
        ma_base = max(abs(ic_prev), abs(p.parent_equity), 1.0)
        ma_flag = gw_delta > 0.0 and (gw_delta / ma_base) >= _MA_GOODWILL_JUMP_RATIO
        if ma_flag:
            ma_years.append(yr)
            pt_notes.append(
                f"M&A impact detected: goodwill increased by {gw_delta:.2f} "
                f"({gw_delta / ma_base:.1%} of capital base)."
            )

        gp_val: float | None = None
        if p.gross_profit is not None and math.isfinite(p.gross_profit):
            gp_val = p.gross_profit
        elif p.cost_of_revenue is not None and math.isfinite(p.cost_of_revenue):
            gp_val = p.revenue - p.cost_of_revenue
        gross_margin = (
            _safe_ratio(gp_val, p.revenue)
            if (gp_val is not None and p.revenue > 0.0)
            else None
        )

        annual_series.append(
            AnnualQualityPoint(
                fiscal_year=yr,
                report_period=p.report_period,
                revenue=p.revenue,
                operating_profit=p.operating_profit,
                net_profit_parent=p.net_profit_parent,
                nopat=nopat,
                ocf=p.ocf,
                capex=capex_out,
                fcf=fcf,
                invested_capital_end=ic_end,
                avg_invested_capital=avg_ic,
                gross_margin=gross_margin,
                operating_margin=_safe_ratio(p.operating_profit, p.revenue) if p.revenue > 0.0 else None,
                roic=roic,
                roic_status=roic_status,
                ocf_to_net_profit=ocf_to_np,
                fcf_to_net_profit=fcf_to_np,
                cash_conversion_status=cash_conv_status,
                cash_shortfall=cash_shortfall,
                reinvestment_rate=reinvestment_rate,
                goodwill=gw,
                goodwill_delta=gw_delta,
                ma_impact_flag=ma_flag,
                notes=tuple(pt_notes),
            )
        )

    roiic_3y = _compute_roiic_window(annual_series, 3)
    roiic_5y = _compute_roiic_window(annual_series, 5)
    if roiic_3y.status != "ok":
        blocked_metrics.append("roiic_3y")
    if roiic_5y.status != "ok":
        blocked_metrics.append("roiic_5y")
    if len(annual_series) < 5:
        warnings.append(
            f"Cycle coverage warning: only {len(annual_series)} complete FY(s) available (target >= 5 for full cycle)."
        )
    if ma_years:
        warnings.append(
            f"M&A goodwill expansion detected in FY {ma_years}; organic growth and ROIIC require acquisition adjustment."
        )

    # Financial resilience: align short-term debt with latest PIT balance sheet (same date as clean cash/net debt),
    # while keeping flow ratios (interest coverage, EBITDA) on latest complete FY.
    resilience: FinancialResilienceSummary | None = None
    if fy_items:
        latest_fy_p = fy_items[-1][1]
        eff_as_of = decision_at if decision_at is not None else (ledger.as_of or None)
        pit_all = ledger.pit_periods(eff_as_of) if eff_as_of else list(ledger.periods)
        latest_bs_p = (
            max(
                pit_all,
                key=lambda x: (
                    _infer_period_end_and_basis(x.report_period)[0] or "",
                    _to_tz_iso(x.known_at or x.published_date),
                ),
            )
            if pit_all
            else latest_fy_p
        )
        latest_p = latest_fy_p
        st_debt = max(0.0, _finite(latest_bs_p.short_term_debt)) + max(0.0, _finite(latest_bs_p.noncurrent_liab_1y))
        cash_to_st = _safe_ratio(normalized.clean_unrestricted_cash, st_debt) if st_debt > 0.0 else None
        res_warnings: list[str] = []
        if cash_to_st is not None and cash_to_st < 1.0:
            res_warnings.append(
                f"Short-term debt coverage below 1.0x ({cash_to_st:.2f}x); liquidity stress risk."
            )

        int_exp = max(0.0, latest_p.interest_expense)
        if int_exp <= 0.0:
            int_cov = None
            int_cov_status = "no_interest_expense"
        elif latest_p.operating_profit <= 0.0:
            int_cov = None
            int_cov_status = "negative_operating_profit"
            res_warnings.append("Operating profit is non-positive; interest coverage is impaired.")
        else:
            int_cov = _safe_ratio(latest_p.operating_profit, int_exp)
            int_cov_status = "ok"
            if int_cov is not None and int_cov < 3.0:
                res_warnings.append(f"Low interest coverage ({int_cov:.2f}x < 3.0x).")

        ebitda_proxy = latest_p.operating_profit + max(0.0, latest_p.da)
        nd_to_ebitda = (
            _safe_ratio(normalized.clean_net_debt, ebitda_proxy)
            if ebitda_proxy > 0.0
            else None
        )
        resilience = FinancialResilienceSummary(
            unrestricted_cash=normalized.clean_unrestricted_cash,
            short_term_debt_total=st_debt,
            cash_to_short_debt=cash_to_st,
            operating_profit=latest_p.operating_profit,
            interest_expense=int_exp,
            interest_coverage=int_cov,
            interest_coverage_status=int_cov_status,
            clean_net_debt=normalized.clean_net_debt,
            net_debt_to_ebitda=nd_to_ebitda,
            warnings=tuple(res_warnings),
        )
        warnings.extend(res_warnings)

    dividend_report_dict: dict[str, Any] | None = None
    if capital_flow_points is not None:
        div_rep = evaluate_dividend_quality(capital_flow_points)
        dividend_report_dict = div_rep.to_dict()
        for alert in div_rep.alerts:
            warnings.append(f"dividend_quality:{alert.code}: {alert.message}")

    mgmt_report_dict: dict[str, Any] | None = None
    if commitments is not None:
        mgmt_rep = evaluate_management_commitments(commitments, commitment_observations)
        mgmt_report_dict = mgmt_rep.to_dict()
        warnings.extend(mgmt_rep.warnings)

    return QualityAndCapitalAllocationReport(
        archetype=archetype_str,
        applicable=True,
        years_evaluated=tuple(pt.fiscal_year for pt in annual_series),
        cycle_coverage_years=len(annual_series),
        annual_series=tuple(annual_series),
        roiic_3y=roiic_3y,
        roiic_5y=roiic_5y,
        resilience=resilience,
        dividend_quality=dividend_report_dict,
        management_track_record=mgmt_report_dict,
        ma_impacted_years=tuple(ma_years),
        blocked_metrics=tuple(dict.fromkeys(blocked_metrics)),
        warnings=tuple(dict.fromkeys(warnings)),
    )


__all__ = [
    "AnnualQualityPoint",
    "FinancialResilienceSummary",
    "QualityAndCapitalAllocationReport",
    "RoiicWindowResult",
    "evaluate_quality_and_capital_allocation",
]
