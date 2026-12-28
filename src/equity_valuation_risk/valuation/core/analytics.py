#!/usr/bin/env python3
"""
Advanced practical valuation analytics (v2):
- Reverse DCF (auto-detecting monotonicity + grid-bracketed bisection for implied revenue CAGR & implied WACC)
- 2D Sensitivity Matrices (WACC x Terminal Growth, Revenue Growth x EBIT Margin)
- Longitudinal Historical Valuation Percentile Anchor (PE/PB/EV-EBITDA 5Y/10Y bands)
"""

from __future__ import annotations

import copy
import math
from typing import Any, Callable, Dict, List, Optional, Tuple
from equity_valuation_risk.common.numerics import safe_float, safe_int


def _eval_dcf_per_share(
    model_financials: Dict[str, Any],
    model_balance_sheet: Dict[str, Any],
    base_assumptions: Dict[str, Any],
    diluted_shares: float,
    calc_dcf_fn: Callable,
    issues_cls: type,
    override_growth: Optional[float] = None,
    override_wacc: Optional[float] = None,
    override_terminal_growth: Optional[float] = None,
    override_margin_shift: Optional[float] = None,
    override_growth_shift: Optional[float] = None,
) -> Optional[float]:
    """Run calc_dcf on a cloned assumptions dict and return implied price per share."""
    from equity_valuation_risk.common.numerics import finite_float as _ff

    _shares = _ff(diluted_shares)
    if _shares is None or _shares <= 0:
        return None

    assump = copy.deepcopy(base_assumptions)
    years = (safe_int(assump.get("projection_years", 5), 5) or 5)

    if override_growth is not None:
        assump["revenue_growth"] = [override_growth] * years
    elif override_growth_shift is not None:
        base_g = assump.get("revenue_growth")
        if base_g is None:
            base_g = 0.05
        if isinstance(base_g, list):
            assump["revenue_growth"] = [(float(x) if x is not None else 0.05) + override_growth_shift for x in base_g]
        else:
            assump["revenue_growth"] = [float(base_g) + override_growth_shift] * years

    if override_margin_shift is not None:
        base_m = assump.get("ebit_margin")
        if base_m is None:
            base_m = 0.15
        if isinstance(base_m, list):
            assump["ebit_margin"] = [(float(x) if x is not None else 0.15) + override_margin_shift for x in base_m]
        else:
            assump["ebit_margin"] = [float(base_m) + override_margin_shift] * years

    if override_wacc is not None:
        assump["wacc"] = override_wacc
        assump.pop("cost_of_capital", None)
        assump.pop("wacc_components", None)

    if override_terminal_growth is not None:
        assump["terminal_growth"] = override_terminal_growth

    wacc_val = _ff(assump.get("wacc"))
    tg_val = _ff(assump.get("terminal_growth", 0.025))
    if assump.get("wacc") is not None and wacc_val is None:
        return None
    if assump.get("terminal_growth") is not None and tg_val is None:
        return None
    if wacc_val is not None and tg_val is not None and wacc_val <= tg_val + 0.0025:
        return None

    issues = issues_cls()
    res = calc_dcf_fn(model_financials, model_balance_sheet, assump, issues)
    eq = _ff(res.get("equity_value"))
    if eq is None:
        return None
    px = eq / _shares
    return px if math.isfinite(px) else None


def _bisect_bracket(
    fn: Callable[[float], Optional[float]],
    target: float,
    a: float,
    b: float,
    va: float,
    vb: float,
    tol: float = 1e-5,
    max_iter: int = 60,
) -> Tuple[Optional[float], str]:
    """Bisect within a guaranteed sign-change bracket [a, b] where (va-target)*(vb-target) <= 0."""
    fa = va - target
    fb = vb - target
    if abs(fa) <= max(1e-4, abs(target) * 1e-5):
        return a, "SOLVED"
    if abs(fb) <= max(1e-4, abs(target) * 1e-5):
        return b, "SOLVED"

    for _ in range(max_iter):
        mid = 0.5 * (a + b)
        vm = fn(mid)
        if vm is None or not math.isfinite(vm):
            return None, "UNSOLVABLE"
        fm = vm - target
        if abs(fm) <= max(1e-4, abs(target) * 1e-5) or abs(b - a) <= tol:
            return mid, "SOLVED"
        if (fa <= 0 and fm <= 0) or (fa >= 0 and fm >= 0):
            a, fa = mid, fm
        else:
            b, fb = mid, fm
    mid_final = 0.5 * (a + b)
    vm_final = fn(mid_final)
    if vm_final is None or not math.isfinite(vm_final):
        return None, "UNSOLVABLE"
    if abs(vm_final - target) <= max(1e-3, abs(target) * 1e-3):
        return mid_final, "SOLVED"
    return None, "UNCONVERGED"


def _bisect_solve(
    fn: Callable[[float], Optional[float]],
    target: float,
    lo: float,
    hi: float,
    increasing: Optional[bool] = None,
    tol: float = 1e-5,
    max_iter: int = 60,
    grid_points: int = 12,
) -> Tuple[Optional[float], str]:
    """
    Auto-monotonicity & grid-bracketed solver returning (solution, status).
    Detects increasing, decreasing, or non-monotonic curves across [lo, hi]
    instead of failing when high NWC / negative FCF inverts d(DCF)/dg.
    """
    xs = [lo + (hi - lo) * i / grid_points for i in range(grid_points + 1)]
    pts: List[Tuple[float, float]] = []
    for x in xs:
        v = fn(x)
        if v is not None:
            pts.append((x, v))

    if len(pts) < 2:
        return None, "UNSOLVABLE"

    # Search for any bracket [x_i, x_{i+1}] crossing target (preferring bracket closest to center)
    brackets: List[Tuple[float, float, float, float]] = []
    for idx in range(len(pts) - 1):
        x0, v0 = pts[idx]
        x1, v1 = pts[idx + 1]
        if (v0 - target) * (v1 - target) <= 0:
            brackets.append((x0, x1, v0, v1))

    if brackets:
        mid_domain = 0.5 * (lo + hi)
        brackets.sort(key=lambda br: abs(0.5 * (br[0] + br[1]) - mid_domain))
        x0, x1, v0, v1 = brackets[0]
        return _bisect_bracket(fn, target, x0, x1, v0, v1, tol=tol, max_iter=max_iter)

    # No crossing found in [lo, hi]: diagnose direction and boundary clearly
    vals = [v for _, v in pts]
    v_first, v_last = vals[0], vals[-1]
    v_min, v_max = min(vals), max(vals)

    # Detect non-monotonicity or inverted slope when caller expected a specific direction
    diffs = [vals[i + 1] - vals[i] for i in range(len(vals) - 1)]
    has_pos = any(d > 1e-6 for d in diffs)
    has_neg = any(d < -1e-6 for d in diffs)
    is_non_monotonic = has_pos and has_neg
    effective_inc = (v_last >= v_first) if increasing is None else increasing

    if is_non_monotonic and (target > v_max or target < v_min):
        return None, "NON_MONOTONIC"

    # If curve is strictly decreasing when we searched growth (higher g -> lower value)
    if increasing is None and v_last < v_first:
        if target > v_max:
            return None, "BELOW_RANGE"
        if target < v_min:
            return None, "ABOVE_RANGE"

    if effective_inc:
        if target < v_min:
            return None, "BELOW_RANGE"
        if target > v_max:
            return None, "ABOVE_RANGE"
    else:
        if target > v_max:
            return None, "BELOW_RANGE"
        if target < v_min:
            return None, "ABOVE_RANGE"
    return None, "UNSOLVABLE"


def calc_reverse_dcf(
    model_financials: Dict[str, Any],
    model_balance_sheet: Dict[str, Any],
    assumptions: Dict[str, Any],
    diluted_shares: Optional[float],
    current_price: Optional[float],
    dcf_res: Dict[str, Any],
    calc_dcf_fn: Callable,
    issues_cls: type,
) -> Dict[str, Any]:
    """
    Reverse DCF: solve for what constant revenue CAGR (and separately what WACC)
    is currently implied by current_price.
    """
    if (
        current_price is None
        or isinstance(current_price, bool)
        or not math.isfinite(float(current_price))
        or float(current_price) <= 0
        or diluted_shares is None
        or isinstance(diluted_shares, bool)
        or not math.isfinite(float(diluted_shares))
        or float(diluted_shares) <= 0
    ):
        return {"status": "SKIPPED", "reason": "Missing or non-positive current_price / diluted_shares"}

    cp = float(current_price)
    shares = float(diluted_shares)
    from equity_valuation_risk.common.numerics import finite_float

    base_g_raw = assumptions.get("revenue_growth", 0.05)
    if isinstance(base_g_raw, list) and base_g_raw:
        _valid_g = [g for g in (finite_float(x) for x in base_g_raw) if g is not None]
        base_avg_growth = (sum(_valid_g) / len(_valid_g)) if _valid_g else 0.05
    else:
        _g_scalar = finite_float(base_g_raw)
        base_avg_growth = _g_scalar if _g_scalar is not None else 0.05

    base_wacc = dcf_res.get("wacc") if dcf_res.get("wacc") is not None else assumptions.get("wacc")
    raw_tg = dcf_res.get("terminal_growth")
    if raw_tg is None:
        raw_tg = assumptions.get("terminal_growth")
    tg = float(raw_tg) if raw_tg is not None else 0.025

    locked_assump = copy.deepcopy(assumptions)
    if base_wacc is not None:
        locked_assump["wacc"] = float(base_wacc)
        locked_assump.pop("cost_of_capital", None)
        locked_assump.pop("wacc_components", None)

    # Auto-detect monotonicity (increasing=None) across [-35%, +100%]
    implied_g, g_status = _bisect_solve(
        lambda g: _eval_dcf_per_share(
            model_financials, model_balance_sheet, locked_assump, shares, calc_dcf_fn, issues_cls, override_growth=g
        ),
        target=cp,
        lo=-0.35,
        hi=1.00,
        increasing=None,
    )

    implied_wacc, w_status = _bisect_solve(
        lambda w: _eval_dcf_per_share(
            model_financials, model_balance_sheet, locked_assump, shares, calc_dcf_fn, issues_cls, override_wacc=w
        ),
        target=cp,
        lo=tg + 0.005,
        hi=0.35,
        increasing=None,
    )

    growth_gap = (implied_g - base_avg_growth) if implied_g is not None else None
    wacc_gap = (implied_wacc - float(base_wacc)) if (implied_wacc is not None and base_wacc is not None) else None

    interpretation = "无法反推隐含预期"
    if implied_g is not None and growth_gap is not None:
        if growth_gap <= -0.02:
            interpretation = (
                f"当前股价隐含营收增速 {implied_g*100:.2f}%，低于基准假设 {base_avg_growth*100:.2f}% "
                f"（低 {abs(growth_gap)*100:.2f}pct），市场定价偏保守，具备安全边际。"
            )
        elif growth_gap >= 0.02:
            interpretation = (
                f"当前股价隐含营收增速 {implied_g*100:.2f}%，高于基准假设 {base_avg_growth*100:.2f}% "
                f"（高 {growth_gap*100:.2f}pct），市场已提前计入较高成长预期。"
            )
        else:
            interpretation = (
                f"当前股价隐含营收增速 {implied_g*100:.2f}%，与基准假设 {base_avg_growth*100:.2f}% 基本一致，定价相对合理。"
            )
    elif g_status == "BELOW_RANGE":
        interpretation = "当前股价隐含营收增速低于 -35%，市场按极度悲观或资产清算情景定价。"
    elif g_status == "ABOVE_RANGE":
        interpretation = "当前股价隐含营收增速高于 +100%，市场计入了极高成长预期或存在明显估值泡沫。"
    elif g_status == "NON_MONOTONIC":
        interpretation = "因高营运资金占用或负利润率导致 DCF 估值对营收增速非单调，无法唯一反推隐含营收增速。"

    return {
        "status": "OK",
        "current_price": cp,
        "base_avg_revenue_growth": round(base_avg_growth, 6),
        "implied_revenue_cagr": round(implied_g, 6) if implied_g is not None else None,
        "implied_revenue_cagr_status": g_status,
        "growth_gap_vs_base": round(growth_gap, 6) if growth_gap is not None else None,
        "base_wacc": round(float(base_wacc), 6) if base_wacc is not None else None,
        "implied_wacc": round(implied_wacc, 6) if implied_wacc is not None else None,
        "implied_wacc_status": w_status,
        "wacc_gap_vs_base": round(wacc_gap, 6) if wacc_gap is not None else None,
        "interpretation": interpretation,
    }


def calc_sensitivity_matrices(
    model_financials: Dict[str, Any],
    model_balance_sheet: Dict[str, Any],
    assumptions: Dict[str, Any],
    diluted_shares: Optional[float],
    current_price: Optional[float],
    dcf_res: Dict[str, Any],
    calc_dcf_fn: Callable,
    issues_cls: type,
) -> Dict[str, Any]:
    """
    Build two 5x5 sensitivity matrices for per-share DCF equity value:
    1) WACC x Terminal Growth (g)
    2) Revenue Growth Shift x EBIT Margin Shift
    """
    base_wacc = dcf_res.get("wacc") if dcf_res.get("wacc") is not None else assumptions.get("wacc")
    raw_base_tg = dcf_res.get("terminal_growth")
    if raw_base_tg is None:
        raw_base_tg = assumptions.get("terminal_growth", 0.025)
    base_tg = raw_base_tg if raw_base_tg is not None else 0.025
    cp = (
        float(current_price)
        if current_price is not None
        and not isinstance(current_price, bool)
        and math.isfinite(float(current_price))
        and float(current_price) > 0
        else None
    )

    if (
        base_wacc is None
        or isinstance(base_wacc, bool)
        or not math.isfinite(float(base_wacc))
        or diluted_shares is None
        or isinstance(diluted_shares, bool)
        or not math.isfinite(float(diluted_shares))
        or float(diluted_shares) <= 0
    ):
        return {"status": "SKIPPED", "reason": "Missing base WACC or diluted_shares"}

    base_wacc = float(base_wacc)
    base_tg = float(base_tg)
    shares = float(diluted_shares)

    locked_assump = copy.deepcopy(assumptions)
    locked_assump["wacc"] = base_wacc
    locked_assump.pop("cost_of_capital", None)
    locked_assump.pop("wacc_components", None)

    wacc_steps = [-0.01, -0.005, 0.0, 0.005, 0.01]
    tg_steps = [-0.01, -0.005, 0.0, 0.005, 0.01]
    wacc_axis = [round(max(0.03, base_wacc + d), 4) for d in wacc_steps]
    tg_axis = [round(max(0.0, base_tg + d), 4) for d in tg_steps]

    wacc_tg_prices: List[List[Optional[float]]] = []
    wacc_tg_upsides: List[List[Optional[float]]] = []
    for w in wacc_axis:
        p_row: List[Optional[float]] = []
        u_row: List[Optional[float]] = []
        for g in tg_axis:
            px = _eval_dcf_per_share(
                model_financials, model_balance_sheet, locked_assump, shares,
                calc_dcf_fn, issues_cls, override_wacc=w, override_terminal_growth=g
            )
            p_row.append(round(px, 2) if px is not None else None)
            u_row.append(round((px / cp) - 1.0, 4) if (px is not None and cp) else None)
        wacc_tg_prices.append(p_row)
        wacc_tg_upsides.append(u_row)

    g_shifts = [-0.04, -0.02, 0.0, 0.02, 0.04]
    m_shifts = [-0.04, -0.02, 0.0, 0.02, 0.04]
    gm_prices: List[List[Optional[float]]] = []
    gm_upsides: List[List[Optional[float]]] = []
    for gs in g_shifts:
        p_row = []
        u_row = []
        for ms in m_shifts:
            px = _eval_dcf_per_share(
                model_financials, model_balance_sheet, locked_assump, shares,
                calc_dcf_fn, issues_cls, override_growth_shift=gs, override_margin_shift=ms
            )
            p_row.append(round(px, 2) if px is not None else None)
            u_row.append(round((px / cp) - 1.0, 4) if (px is not None and cp) else None)
        gm_prices.append(p_row)
        gm_upsides.append(u_row)

    return {
        "status": "OK",
        "current_price": cp,
        "wacc_vs_terminal_growth": {
            "wacc_axis": wacc_axis,
            "terminal_growth_axis": tg_axis,
            "prices": wacc_tg_prices,
            "upsides": wacc_tg_upsides,
        },
        "growth_vs_margin": {
            "growth_shift_axis": g_shifts,
            "margin_shift_axis": m_shifts,
            "prices": gm_prices,
            "upsides": gm_upsides,
        },
    }


def apply_target_vs_historical_cross_check(
    historical_anchor: Dict[str, Any],
    target_price: Optional[float],
    max_ratio: float = 1.8,
) -> Optional[str]:
    """Cross-check blended target_price against historical composite P50 anchor."""
    if not isinstance(historical_anchor, dict) or target_price is None:
        return None
    mid_p50 = (historical_anchor.get("composite_price_range") or {}).get("mid_p50")
    if mid_p50 is None or float(mid_p50) <= 0.0:
        return None
    tp = float(target_price)
    mid = float(mid_p50)
    if tp > max_ratio * mid:
        ratio = tp / mid
        warn_msg = (
            f"TARGET_VS_HIST_ANCHOR_DIVERGENCE: Target price ({tp:.2f}) exceeds "
            f"{max_ratio:.1f}x historical P50 anchor ({mid:.2f}, ratio={ratio:.2f}x); "
            "review cyclical peak or aggressive assumptions."
        )
        existing = historical_anchor.get("cross_check_warning")
        if not existing:
            historical_anchor["cross_check_warning"] = warn_msg
        elif "TARGET_VS_HIST_ANCHOR_DIVERGENCE" not in existing:
            historical_anchor["cross_check_warning"] = f"{existing} | {warn_msg}"
        return warn_msg
    return None


def calc_historical_valuation_anchor(
    data: Dict[str, Any],
    model_financials: Dict[str, Any],
    model_balance_sheet: Dict[str, Any],
    diluted_shares: Optional[float],
    dcf_target_price: Optional[float] = None,
    target_price: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Evaluate longitudinal historical valuation percentiles (PE-TTM, PB, EV/EBITDA, Dividend Yield)
    and translate P25 / P50 / P75 historical multiples into implied per-share price anchors.
    """
    hist = data.get("historical_valuation")
    if not isinstance(hist, dict) or not hist:
        return {"status": "SKIPPED", "reason": "No historical_valuation block in input"}

    net_income = model_financials.get("net_income")
    ebitda = model_financials.get("ebitda")
    from equity_valuation_risk.common.numerics import first_finite as _first_finite

    raw_bs = data.get("balance_sheet") or {}
    book_value = _first_finite(
        raw_bs.get("book_value"),
        raw_bs.get("shareholders_equity"),
        model_balance_sheet.get("book_value"),
    )
    cash = safe_float(model_balance_sheet.get("cash"), 0.0)
    debt = safe_float(model_balance_sheet.get("debt"), 0.0)
    preferred = safe_float(model_balance_sheet.get("preferred"), 0.0)
    minority = safe_float(model_balance_sheet.get("minority_interest"), 0.0)
    non_op = safe_float(model_balance_sheet.get("non_operating_assets"), 0.0)
    net_debt = debt - cash

    anchors: Dict[str, Any] = {}
    all_lows: List[float] = []
    all_mids: List[float] = []
    all_highs: List[float] = []
    percentiles: List[float] = []

    def _band_price_from_metric(metric_key: str, stats: Dict[str, Any]) -> Dict[str, Any]:
        entry = {
            "current": stats.get("current"),
            "percentile": stats.get("percentile"),
            "p25": stats.get("p25"),
            "p50": stats.get("p50"),
            "p75": stats.get("p75"),
            "p90": stats.get("p90"),
            "implied_price_p25": None,
            "implied_price_p50": None,
            "implied_price_p75": None,
            "implied_price_p90": None,
        }
        from equity_valuation_risk.common.numerics import finite_float as _ff

        _pct_val = _ff(stats.get("percentile"))
        if _pct_val is not None:
            percentiles.append(_pct_val)

        _shares = _ff(diluted_shares)
        if _shares is None or _shares <= 0:
            return entry

        _ni_val = _ff(net_income)
        _bv_val = _ff(book_value)
        _ebitda_val = _ff(ebitda)
        for q in ("p25", "p50", "p75", "p90"):
            mult = _ff(stats.get(q))
            if mult is None or mult <= 0:
                continue
            px = None
            if metric_key == "pe_ttm" and _ni_val is not None and _ni_val > 0:
                px = (_ni_val * mult) / _shares
            elif metric_key == "pb" and _bv_val is not None and _bv_val > 0:
                px = (_bv_val * mult) / _shares
            elif metric_key == "ev_ebitda" and _ebitda_val is not None and _ebitda_val > 0:
                ev = _ebitda_val * mult
                eq = ev - net_debt - preferred - minority + non_op
                px = eq / _shares
            if px is not None and math.isfinite(px) and px > 0:
                entry[f"implied_price_{q}"] = round(px, 2)

        return entry

    for key in ("pe_ttm", "pb", "ev_ebitda"):
        if (
            key == "pe_ttm"
            and isinstance(net_income, (int, float))
            and not isinstance(net_income, bool)
            and (not math.isfinite(float(net_income)) or float(net_income) <= 0)
        ):
            continue
        if isinstance(hist.get(key), dict):
            anchors[key] = _band_price_from_metric(key, hist[key])

    # Fix v8: Exclude distorted pe_ttm (e.g. thin-margin trader p50 > 50 or p90 > 80) from composite anchor when another valid anchor exists
    anchor_keys = [k for k in ("pe_ttm", "pb", "ev_ebitda") if isinstance(anchors.get(k), dict) and anchors[k].get("implied_price_p50")]
    clean_keys = []
    for k in anchor_keys:
        if k == "pe_ttm":
            h_pe = hist.get("pe_ttm") or {}
            pe_p50 = h_pe.get("p50")
            pe_p90 = h_pe.get("p90")
            if (pe_p50 is not None and float(pe_p50) > 50.0) or (pe_p90 is not None and float(pe_p90) > 80.0):
                continue
        clean_keys.append(k)
    use_keys = clean_keys if clean_keys else anchor_keys
    for k in use_keys:
        a = anchors[k]
        if a.get("implied_price_p25"):
            all_lows.append(a["implied_price_p25"])
        if a.get("implied_price_p50"):
            all_mids.append(a["implied_price_p50"])
        if a.get("implied_price_p75"):
            all_highs.append(a["implied_price_p75"])

    if isinstance(hist.get("dividend_yield"), dict):
        anchors["dividend_yield"] = hist["dividend_yield"]

    avg_pct = (sum(percentiles) / len(percentiles)) if percentiles else None
    regime = "未知"
    if avg_pct is not None:
        if avg_pct < 25:
            regime = "历史低估 (<P25)"
        elif avg_pct < 50:
            regime = "历史偏低 (P25-P50)"
        elif avg_pct < 75:
            regime = "历史偏高 (P50-P75)"
        else:
            regime = "历史高估 (>P75)"

    cross_check_warning = None
    raw_p90 = [
        (k, a["implied_price_p90"], (hist.get(k) or {}).get("p90"))
        for k, a in anchors.items()
        if isinstance(a, dict) and a.get("implied_price_p90")
    ]
    filtered_p90 = [px for k, px, m_p90 in raw_p90 if not (k == "pe_ttm" and m_p90 is not None and float(m_p90) > 60.0)]
    p90_prices = filtered_p90 if filtered_p90 else [px for _, px, _ in raw_p90]
    if dcf_target_price is not None and p90_prices:
        max_p90 = max(p90_prices)
        if dcf_target_price > max_p90 * 1.25:
            cross_check_warning = (
                f"DCF 目标价 ({dcf_target_price:.2f}) 高出历史 P90 隐含价格上限 ({max_p90:.2f}) 超过 25%，"
                "请复核永续增长率或利润率假设是否过于乐观。"
            )

    has_valid_metrics = any(
        isinstance(v, dict) and v.get("p50") is not None
        for k, v in anchors.items()
        if k != "dividend_yield"
    )
    result = {
        "status": "OK" if has_valid_metrics else "UNAVAILABLE",
        "window_years": hist.get("window_years", 5),
        "avg_percentile": round(avg_pct, 1) if avg_pct is not None else None,
        "regime": regime,
        "metrics": anchors,
        "composite_price_range": {
            "low_p25": round(sum(all_lows) / len(all_lows), 2) if all_lows else None,
            "mid_p50": round(sum(all_mids) / len(all_mids), 2) if all_mids else None,
            "high_p75": round(sum(all_highs) / len(all_highs), 2) if all_highs else None,
        },
        "cross_check_warning": cross_check_warning,
    }
    if target_price is not None:
        apply_target_vs_historical_cross_check(result, target_price)
    return result
