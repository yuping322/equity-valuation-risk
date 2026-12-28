"""Cyclical earnings normalization and forward guidance / LOE cliff detection.

Reuses ``equity_valuation_risk.core.periods.build_fy_normalization_window`` for
point-in-time (PIT) safe, non-overlapping fiscal-year extraction without YTD/FY
mixing. All optional attributes on ``ledger`` are accessed defensively via
``getattr`` so no schema modifications are required on core ledger models.
"""

from __future__ import annotations

from equity_valuation_risk.common.numerics import finite_float

import math
import re
import statistics
from collections.abc import Mapping, Sequence
from typing import Any

from equity_valuation_risk.core.periods import (
    PeriodObservation,
    build_fy_normalization_window,
)

DEFAULT_CLIFF_TERMINAL_MULTIPLE_HAIRCUT_PCT: float = 0.25
DEFAULT_LOE_CLIFF_THRESHOLD_PCT: float = 0.20
DEFAULT_GUIDANCE_DECELERATION_RATIO: float = 0.50
DEFAULT_LOE_ONLY_GROWTH_CAP: float = 0.02
MIN_RECOMMENDED_CYCLE_YEARS: int = 7
MAX_CYCLE_YEARS: int = 10

_COST_CURVE_LABELS: dict[int, str] = {
    1: "Q1_LOW_COST_LEADER",
    2: "Q2_COMPETITIVE",
    3: "Q3_MID_HIGH_COST",
    4: "Q4_MARGINAL_PRODUCER",
}

_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_YEAR_ONLY_RE = re.compile(r"^\d{4}$")
_FY_LABEL_RE = re.compile(r"^(?:FY)?(\d{4})(?:FY)?$", re.IGNORECASE)
_Q_LABEL_RE = re.compile(r"^(\d{4})[- ]?Q([1-4])$", re.IGNORECASE)
_H1_LABEL_RE = re.compile(r"^(\d{4})[- ]?H1$", re.IGNORECASE)
_9M_LABEL_RE = re.compile(r"^(\d{4})[- ]?9M$", re.IGNORECASE)


def _safe_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _get_attr(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _get_nested_optional_float(ledger: Any, *keys: str) -> float | None:
    """Defensively read an optional numeric field from ledger or common nested containers."""
    containers: list[Any] = [ledger]
    for container_name in ("market_data", "forward_guidance", "guidance", "meta", "metadata", "extra", "extensions"):
        sub = _get_attr(ledger, container_name)
        if sub is not None:
            containers.append(sub)
    for container in containers:
        for key in keys:
            val = _safe_float(_get_attr(container, key))
            if val is not None:
                return val
    return None


def _to_utc_iso(ts: str | None, *, end_of_day: bool) -> str | None:
    if not ts:
        return None
    text = str(ts).strip()
    if not text:
        return None
    if _DATE_ONLY_RE.match(text):
        suffix = "T23:59:59Z" if end_of_day else "T00:00:00Z"
        return f"{text}{suffix}"
    if text.endswith(("z", "Z")) or "+" in text[10:] or "-" in text[10:]:
        return text
    return f"{text}Z"


def _parse_report_period(report_period: str, *, default_annual: bool = False) -> tuple[str, str]:
    """Return ``(period_end, basis)`` normalized for ``build_fy_normalization_window``."""
    text = str(report_period or "").strip()
    if not text:
        return "", "FY"

    m_fy = _FY_LABEL_RE.match(text)
    if m_fy:
        return f"{m_fy.group(1)}-12-31", "FY"

    m_q = _Q_LABEL_RE.match(text)
    if m_q:
        yr, q = m_q.group(1), int(m_q.group(2))
        md = {1: "03-31", 2: "06-30", 3: "09-30", 4: "12-31"}[q]
        return f"{yr}-{md}", ("FY" if q == 4 else "YTD")

    m_h1 = _H1_LABEL_RE.match(text)
    if m_h1:
        return f"{m_h1.group(1)}-06-30", "YTD"

    m_9m = _9M_LABEL_RE.match(text)
    if m_9m:
        return f"{m_9m.group(1)}-09-30", "YTD"

    if _DATE_ONLY_RE.match(text):
        month_day = text[5:]
        if month_day == "12-31" or default_annual:
            return text, "FY"
        if month_day in {"03-31", "06-30", "09-30"}:
            return text, "YTD"
        return text, "FY"

    if _YEAR_ONLY_RE.match(text):
        return f"{text}-12-31", "FY"

    return text, "FY"


def _percentile(values: Sequence[float], pct: float) -> float:
    """Linear-interpolated percentile (matching numpy default ``method='linear'``)."""
    if not values:
        raise ValueError("Cannot compute percentile of empty sequence")
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return ordered[lo]
    weight = rank - lo
    return ordered[lo] + weight * (ordered[hi] - ordered[lo])


def _extract_fy_windows(
    ledger: Any,
    *,
    decision_at: str | None = None,
    max_years: int = MAX_CYCLE_YEARS,
) -> tuple[dict[str, Any], dict[str, Any], str, list[str]]:
    """Build PIT-safe FY windows for revenue and operating_profit via periods.py."""
    warnings: list[str] = []
    raw_decision = decision_at or _get_attr(ledger, "as_of")
    decision_utc = _to_utc_iso(raw_decision, end_of_day=True)
    if decision_utc is None:
        decision_utc = "2099-12-31T23:59:59Z"
        warnings.append("No decision_at or ledger.as_of provided; using unfiltered PIT cutoff.")

    raw_periods = list(_get_attr(ledger, "periods") or [])
    instrument_id = str(_get_attr(ledger, "instrument_id") or _get_attr(ledger, "symbol") or "UNKNOWN")

    # Detect whether periods are exclusively annual (e.g. non-calendar fiscal year like 11-30)
    year_counts: dict[str, int] = {}
    for p in raw_periods:
        rp = str(_get_attr(p, "report_period") or "").strip()
        if len(rp) >= 4 and rp[:4].isdigit():
            year_counts[rp[:4]] = year_counts.get(rp[:4], 0) + 1
    single_per_year = bool(year_counts) and all(cnt == 1 for cnt in year_counts.values())

    rev_obs: list[PeriodObservation] = []
    ebit_obs: list[PeriodObservation] = []

    for idx, p in enumerate(raw_periods):
        rp_raw = str(_get_attr(p, "report_period") or "").strip()
        period_end, basis = _parse_report_period(rp_raw, default_annual=single_per_year)
        if not period_end or not _DATE_ONLY_RE.match(period_end):
            continue

        known_raw = _get_attr(p, "known_at") or _get_attr(p, "published_date") or period_end
        known_utc = _to_utc_iso(str(known_raw), end_of_day=False)
        pub_raw = _get_attr(p, "published_date")
        pub_utc = _to_utc_iso(str(pub_raw), end_of_day=False) if pub_raw else known_utc

        rev = _safe_float(_get_attr(p, "revenue"))
        op = _safe_float(_get_attr(p, "operating_profit"))

        if rev is not None:
            rev_obs.append(
                PeriodObservation(
                    observation_id=f"rev:{instrument_id}:{period_end}:{basis}:{idx}",
                    instrument_id=instrument_id,
                    metric="revenue",
                    scope="consolidated",
                    period_end=period_end,
                    basis=basis,
                    value=rev,
                    status="reported",
                    published_at=pub_utc,
                    known_at=known_utc,
                    source_ref="ledger",
                )
            )
        if op is not None:
            ebit_obs.append(
                PeriodObservation(
                    observation_id=f"ebit:{instrument_id}:{period_end}:{basis}:{idx}",
                    instrument_id=instrument_id,
                    metric="operating_profit",
                    scope="consolidated",
                    period_end=period_end,
                    basis=basis,
                    value=op,
                    status="reported",
                    published_at=pub_utc,
                    known_at=known_utc,
                    source_ref="ledger",
                )
            )

    rev_window = build_fy_normalization_window(
        rev_obs,
        decision_utc,
        max_years=max_years,
        scope="consolidated",
    )
    ebit_window = build_fy_normalization_window(
        ebit_obs,
        decision_utc,
        max_years=max_years,
        scope="consolidated",
    )
    return rev_window, ebit_window, decision_utc, warnings


def _evaluate_commodity_scenarios(
    commodity_scenarios: Mapping[str, Mapping[str, float]] | None,
    *,
    current_rev: float | None,
    ledger: Any,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Compute Bear/Base/Bull scenario FCF and dividend floor coverage."""
    if not commodity_scenarios:
        return {}, {
            "evaluated": False,
            "bear_fcf": None,
            "bear_fcf_positive": None,
            "bear_dividend_covered": None,
            "dividend_floor_holds": None,
            "all_scenarios_fcf_positive": None,
        }

    default_div = _get_nested_optional_float(
        ledger,
        "annual_dividend",
        "dividends_paid",
        "dividend_paid",
        "cash_dividend",
    )
    market_data = _get_attr(ledger, "market_data")
    default_mcap = _safe_float(_get_attr(market_data, "market_cap"))
    default_shares = _safe_float(_get_attr(market_data, "shares_outstanding"))

    evaluated: dict[str, dict[str, Any]] = {}
    bear_key: str | None = None

    for raw_name, params in commodity_scenarios.items():
        name = str(raw_name)
        lower_name = name.strip().lower()
        if lower_name == "bear":
            bear_key = name

        p = params if isinstance(params, Mapping) else {}
        tax_rate = _safe_float(p.get("tax_rate"))
        if tax_rate is None:
            tax_rate = 0.25
        from equity_valuation_risk.common.numerics import first_finite

        da = first_finite(p.get("da"), default=0.0) or 0.0
        capex = abs(first_finite(p.get("capex"), p.get("sustaining_capex"), default=0.0) or 0.0)

        fcf = _safe_float(p.get("fcf"))
        ebit_est: float | None = None
        if fcf is None:
            ocf = _safe_float(p.get("ocf"))
            if ocf is not None:
                fcf = ocf - capex
        if fcf is None:
            ebit_val = _safe_float(p.get("ebit"))
            if ebit_val is not None:
                ebit_est = ebit_val
                fcf = ebit_val * (1.0 - tax_rate) + da - capex
        if fcf is None:
            price = _safe_float(p.get("commodity_price"))
            if price is None:
                price = _safe_float(p.get("price"))
            unit_cost = _safe_float(p.get("unit_cost"))
            if unit_cost is None:
                unit_cost = _safe_float(p.get("all_in_cost"))
            if unit_cost is None:
                unit_cost = _safe_float(p.get("breakeven_price"))
            volume = _safe_float(p.get("volume"))
            fixed_costs = _safe_float(p.get("fixed_costs")) or 0.0
            if price is not None and unit_cost is not None and volume is not None:
                ebit_est = (price - unit_cost) * volume - fixed_costs
                fcf = ebit_est * (1.0 - tax_rate) + da - capex
        if fcf is None:
            margin = _safe_float(p.get("margin"))
            if margin is None:
                margin = _safe_float(p.get("op_margin"))
            rev = _safe_float(p.get("revenue"))
            if rev is None:
                rev = current_rev
            if margin is not None and rev is not None:
                ebit_est = rev * margin
                fcf = ebit_est * (1.0 - tax_rate) + da - capex

        annual_div = _safe_float(p.get("annual_dividend"))
        if annual_div is None:
            annual_div = _safe_float(p.get("dividend"))
        if annual_div is None:
            dps = _safe_float(p.get("dividend_per_share"))
            shares = _safe_float(p.get("shares")) or default_shares
            if dps is not None and shares is not None and shares > 0:
                annual_div = dps * shares
        if annual_div is None:
            annual_div = default_div

        mcap = _safe_float(p.get("market_cap")) or default_mcap
        fcf_positive = bool(fcf > 0) if fcf is not None else False
        dividend_coverage = (
            (fcf / annual_div)
            if (fcf is not None and annual_div is not None and annual_div > 0)
            else None
        )
        if fcf is None:
            dividend_covered: bool | None = None
        elif annual_div is not None and annual_div > 0:
            dividend_covered = bool(fcf >= annual_div)
        else:
            dividend_covered = fcf_positive

        fcf_yield = (
            (fcf / mcap) if (fcf is not None and mcap is not None and mcap > 0) else None
        )

        evaluated[name] = {
            "fcf": fcf,
            "ebit_estimate": ebit_est,
            "annual_dividend": annual_div,
            "dividend_coverage": dividend_coverage,
            "dividend_covered": dividend_covered,
            "fcf_positive": fcf_positive,
            "fcf_yield": fcf_yield,
        }

    bear_data = evaluated.get(bear_key) if bear_key is not None else None
    bear_fcf = bear_data["fcf"] if bear_data is not None else None
    bear_fcf_positive = bear_data["fcf_positive"] if bear_data is not None else None
    bear_div_covered = bear_data["dividend_covered"] if bear_data is not None else None

    all_positive = all(
        item["fcf_positive"] for item in evaluated.values() if item["fcf"] is not None
    )
    dividend_floor_holds = bear_div_covered if bear_data is not None else all_positive

    floor_check = {
        "evaluated": True,
        "bear_scenario_key": bear_key,
        "bear_fcf": bear_fcf,
        "bear_fcf_positive": bear_fcf_positive,
        "bear_dividend_covered": bear_div_covered,
        "dividend_floor_holds": dividend_floor_holds,
        "all_scenarios_fcf_positive": all_positive,
    }
    return evaluated, floor_check


def normalize_cyclical_earnings(
    ledger: Any,
    *,
    decision_at: str | None = None,
    commodity_scenarios: dict[str, dict[str, float]] | None = None,
    cost_curve_quartile: int | None = None,
) -> dict[str, Any]:
    """Normalize cyclical operating earnings over a 7-10Y PIT fiscal-year window.

    Computes:
    - ``mid_cycle_margin`` (7-10Y median operating margin)
    - ``p80_margin`` (80th percentile operating margin)
    - ``peak_earnings_flag`` (``current_margin > p80_margin``)
    - ``mid_cycle_ebit`` (``min(current_ebit, current_rev * mid_cycle_margin)``)
    - Bear/Base/Bull commodity scenario FCF and dividend floor check.
    """
    rev_window, ebit_window, decision_utc, warnings = _extract_fy_windows(
        ledger,
        decision_at=decision_at,
        max_years=MAX_CYCLE_YEARS,
    )

    rev_by_yr: dict[int, float] = {
        int(obs["period_end"][:4]): float(obs["value"])
        for obs in rev_window.get("fy_observations", [])
        if obs.get("value") is not None and obs.get("period_end")
    }
    ebit_by_yr: dict[int, float] = {
        int(obs["period_end"][:4]): float(obs["value"])
        for obs in ebit_window.get("fy_observations", [])
        if obs.get("value") is not None and obs.get("period_end")
    }

    common_years = sorted(set(rev_by_yr.keys()) & set(ebit_by_yr.keys()))[-MAX_CYCLE_YEARS:]
    fy_margins: dict[int, float] = {}
    for yr in common_years:
        rev = rev_by_yr[yr]
        if rev > 0:
            fy_margins[yr] = ebit_by_yr[yr] / rev

    margins_list = [fy_margins[yr] for yr in sorted(fy_margins.keys())]
    years_used = sorted(fy_margins.keys())

    if len(margins_list) < MIN_RECOMMENDED_CYCLE_YEARS:
        warnings.append(
            f"Cyclical window coverage warning: {len(margins_list)} complete FY(s) available "
            f"(recommended 7-10Y)."
        )

    mid_cycle_margin: float | None = statistics.median(margins_list) if margins_list else None
    p80_margin: float | None = _percentile(margins_list, 80.0) if margins_list else None
    op_margin_std: float | None = (
        statistics.stdev(margins_list) if len(margins_list) >= 2 else None
    )

    # Determine current revenue & EBIT: prefer reconciled TTM if both available, else latest FY
    ttm_rev_obj = rev_window.get("latest_ttm")
    ttm_ebit_obj = ebit_window.get("latest_ttm")
    ttm_rev = _safe_float(ttm_rev_obj.get("value")) if isinstance(ttm_rev_obj, Mapping) else None
    ttm_ebit = (
        _safe_float(ttm_ebit_obj.get("value")) if isinstance(ttm_ebit_obj, Mapping) else None
    )

    current_basis = "unavailable"
    current_rev: float | None = None
    current_ebit: float | None = None
    if ttm_rev is not None and ttm_ebit is not None and ttm_rev > 0:
        current_rev = ttm_rev
        current_ebit = ttm_ebit
        current_basis = "TTM"
    elif years_used:
        latest_yr = years_used[-1]
        current_rev = rev_by_yr[latest_yr]
        current_ebit = ebit_by_yr[latest_yr]
        current_basis = f"FY{latest_yr}"

    current_margin: float | None = (
        (current_ebit / current_rev)
        if (current_ebit is not None and current_rev is not None and current_rev > 0)
        else None
    )

    peak_earnings_flag = bool(
        current_margin is not None and p80_margin is not None and current_margin > p80_margin
    )

    mid_cycle_ebit: float | None = None
    if current_ebit is not None and current_rev is not None and mid_cycle_margin is not None:
        mid_cycle_ebit = min(current_ebit, current_rev * mid_cycle_margin)

    ebit_haircut_pct: float = (
        max(0.0, (current_ebit - mid_cycle_ebit) / current_ebit)
        if (current_ebit is not None and mid_cycle_ebit is not None and current_ebit > 0)
        else 0.0
    )

    resolved_quartile = cost_curve_quartile
    if resolved_quartile is None:
        raw_q = _get_attr(ledger, "cost_curve_quartile")
        if isinstance(raw_q, int) and not isinstance(raw_q, bool):
            resolved_quartile = raw_q
    if resolved_quartile is not None and resolved_quartile not in _COST_CURVE_LABELS:
        warnings.append(
            f"Invalid cost_curve_quartile={resolved_quartile!r}; expected integer in 1..4."
        )
        cost_curve_label = "UNKNOWN"
    elif resolved_quartile is not None:
        cost_curve_label = _COST_CURVE_LABELS[resolved_quartile]
    else:
        cost_curve_label = None

    scenarios_out, dividend_floor_check = _evaluate_commodity_scenarios(
        commodity_scenarios,
        current_rev=current_rev,
        ledger=ledger,
    )

    return {
        "decision_at": decision_utc,
        "fy_years": years_used,
        "fy_count": len(years_used),
        "fy_margins": {str(yr): fy_margins[yr] for yr in years_used},
        "current_basis": current_basis,
        "current_rev": current_rev,
        "current_ebit": current_ebit,
        "current_margin": current_margin,
        "mid_cycle_margin": mid_cycle_margin,
        "p80_margin": p80_margin,
        "op_margin_std": op_margin_std,
        "peak_earnings_flag": peak_earnings_flag,
        "mid_cycle_ebit": mid_cycle_ebit,
        "ebit_haircut_pct": ebit_haircut_pct,
        "cost_curve_quartile": resolved_quartile,
        "cost_curve_label": cost_curve_label,
        "commodity_scenarios": scenarios_out,
        "dividend_floor_check": dividend_floor_check,
        "warnings": warnings,
    }


def evaluate_forward_cliff(
    ledger: Any,
    *,
    decision_at: str | None = None,
) -> dict[str, Any]:
    """Detect forward guidance cliffs and 5Y LOE patent cliffs for DCF haircuts.

    Triggers:
    - ``forward_guidance_cliff``: ``guidance_next_fy_rev_growth < 0`` OR
      ``guidance_next_fy_rev_growth < hist_3y_rev_cagr * 0.50`` (when
      ``hist_3y_rev_cagr > 0``).
    - ``loe_cliff_warning``: ``loe_5y_revenue_at_risk_pct >= 0.20``.

    When either cliff is detected, recommends a 25% terminal multiple haircut
    (``terminal_multiple_haircut_pct=0.25``) and an ``explicit_growth_cap``.
    """
    rev_window, _, decision_utc, warnings = _extract_fy_windows(
        ledger,
        decision_at=decision_at,
        max_years=MAX_CYCLE_YEARS,
    )

    fy_obs: list[tuple[int, float]] = []
    for obs in rev_window.get("fy_observations", []):
        pe = str(obs.get("period_end") or "").strip()
        val_f = finite_float(obs.get("value"))
        if len(pe) >= 4 and pe[:4].isdigit() and val_f is not None:
            fy_obs.append((int(pe[:4]), val_f))
    fy_obs.sort(key=lambda pair: pair[0])

    hist_3y_rev_cagr: float | None = None
    cagr_span_years: int | None = None
    if len(fy_obs) >= 4:
        yr_start, rev_start = fy_obs[-4]
        yr_end, rev_end = fy_obs[-1]
        span = yr_end - yr_start
        if span > 0 and rev_start > 0 and rev_end > 0:
            hist_3y_rev_cagr = (rev_end / rev_start) ** (1.0 / span) - 1.0
            cagr_span_years = span
    elif len(fy_obs) >= 2:
        yr_start, rev_start = fy_obs[0]
        yr_end, rev_end = fy_obs[-1]
        span = yr_end - yr_start
        if span > 0 and rev_start > 0 and rev_end > 0:
            hist_3y_rev_cagr = (rev_end / rev_start) ** (1.0 / span) - 1.0
            cagr_span_years = span
            warnings.append(
                f"Fewer than 4 FY periods available; computed {span}Y revenue CAGR instead of 3Y."
            )

    if hist_3y_rev_cagr is None:
        hist_3y_rev_cagr = _get_nested_optional_float(ledger, "hist_3y_rev_cagr")

    guidance_next_fy_rev_growth = _get_nested_optional_float(
        ledger,
        "guidance_next_fy_rev_growth",
        "guidance_next_fy_arr_growth",
        "next_fy_rev_growth_guidance",
    )
    loe_5y_revenue_at_risk_pct = _get_nested_optional_float(
        ledger,
        "loe_5y_revenue_at_risk_pct",
        "loe_revenue_at_risk_5y_pct",
    )

    reasons: list[str] = []
    forward_guidance_cliff = False
    if guidance_next_fy_rev_growth is not None:
        if guidance_next_fy_rev_growth < 0.0:
            forward_guidance_cliff = True
            reasons.append(
                f"Forward revenue contraction guided ({guidance_next_fy_rev_growth:.2%} < 0%)."
            )
        elif (
            hist_3y_rev_cagr is not None
            and hist_3y_rev_cagr > 0.0
            and guidance_next_fy_rev_growth < hist_3y_rev_cagr * DEFAULT_GUIDANCE_DECELERATION_RATIO
        ):
            forward_guidance_cliff = True
            reasons.append(
                f"Forward growth ({guidance_next_fy_rev_growth:.2%}) fell below 50% of "
                f"historical 3Y CAGR ({hist_3y_rev_cagr:.2%}; "
                f"threshold={hist_3y_rev_cagr * DEFAULT_GUIDANCE_DECELERATION_RATIO:.2%})."
            )

    loe_cliff_warning = False
    if (
        loe_5y_revenue_at_risk_pct is not None
        and loe_5y_revenue_at_risk_pct >= DEFAULT_LOE_CLIFF_THRESHOLD_PCT
    ):
        loe_cliff_warning = True
        reasons.append(
            f"5Y LOE revenue at risk ({loe_5y_revenue_at_risk_pct:.2%}) >= "
            f"{DEFAULT_LOE_CLIFF_THRESHOLD_PCT:.0%} threshold."
        )

    any_cliff = forward_guidance_cliff or loe_cliff_warning
    terminal_multiple_haircut_pct = (
        DEFAULT_CLIFF_TERMINAL_MULTIPLE_HAIRCUT_PCT if any_cliff else 0.0
    )

    explicit_growth_cap: float | None = None
    if forward_guidance_cliff and guidance_next_fy_rev_growth is not None:
        explicit_growth_cap = guidance_next_fy_rev_growth
    elif loe_cliff_warning:
        if guidance_next_fy_rev_growth is not None:
            explicit_growth_cap = min(guidance_next_fy_rev_growth, DEFAULT_LOE_ONLY_GROWTH_CAP)
        elif hist_3y_rev_cagr is not None and hist_3y_rev_cagr > 0.0:
            explicit_growth_cap = min(
                hist_3y_rev_cagr * DEFAULT_GUIDANCE_DECELERATION_RATIO,
                DEFAULT_LOE_ONLY_GROWTH_CAP,
            )
        else:
            explicit_growth_cap = DEFAULT_LOE_ONLY_GROWTH_CAP

    return {
        "decision_at": decision_utc,
        "hist_3y_rev_cagr": hist_3y_rev_cagr,
        "cagr_span_years": cagr_span_years,
        "guidance_next_fy_rev_growth": guidance_next_fy_rev_growth,
        "loe_5y_revenue_at_risk_pct": loe_5y_revenue_at_risk_pct,
        "forward_guidance_cliff": forward_guidance_cliff,
        "loe_cliff_warning": loe_cliff_warning,
        "any_cliff_detected": any_cliff,
        "terminal_multiple_haircut_pct": terminal_multiple_haircut_pct,
        "explicit_growth_cap": explicit_growth_cap,
        "dcf_haircut_recommendations": {
            "terminal_multiple_haircut_pct": terminal_multiple_haircut_pct,
            "explicit_growth_cap": explicit_growth_cap,
            "reasons": list(reasons),
        },
        "reasons": reasons,
        "warnings": warnings,
    }


__all__ = [
    "DEFAULT_CLIFF_TERMINAL_MULTIPLE_HAIRCUT_PCT",
    "DEFAULT_GUIDANCE_DECELERATION_RATIO",
    "DEFAULT_LOE_CLIFF_THRESHOLD_PCT",
    "evaluate_forward_cliff",
    "normalize_cyclical_earnings",
]
