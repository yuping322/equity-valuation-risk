"""Combination-abnormality (multi-signal resonance) engine for Fundamental Forensics v2.0."""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple
from equity_valuation_risk.common.numerics import safe_float


def _clamp(value: float, lo: float = 0.0, hi: float = 100.0) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value != value:
        return lo
    if value == float("inf"):
        return hi
    if value == float("-inf"):
        return lo
    return max(lo, min(hi, float(value)))


def compute_combo_score(
    point_scores: Dict[str, float],
    point_weights: Optional[Dict[str, float]] = None,
    hedge_offset: float = 0.0,
) -> Tuple[float, List[str]]:
    """Detect multi-signal forensic resonance combos and compute weighted combo_score."""
    triggers: List[str] = []
    bonus = 0.0

    def _s(key: str) -> float:
        return safe_float(point_scores.get(key), 0.0)

    # 1. Working capital deterioration (v1 rule revived now that ocf_ni_risk works, enhanced with scissors)
    ar_stress = max(_s("receivables_risk"), _s("ar_rev_scissors_risk"))
    inv_stress = max(_s("inventory_risk"), _s("inv_rev_scissors_risk"))
    if ar_stress >= 60.0 and _s("ocf_ni_risk") >= 60.0 and (inv_stress >= 50.0 or _s("sloan_accrual_risk") >= 55.0):
        triggers.append("working_capital_deterioration_combo")
        bonus += 10.0

    # 2. Governance & liquidity stress (v1 rule)
    if _s("pledge_risk") >= 60.0 and _s("insider_risk") >= 55.0:
        triggers.append("governance_liquidity_combo")
        bonus += 8.0

    # 3. Goodwill impairment pressure (v1 rule revived + accounting-loss / liquidity stress alignment)
    if _s("goodwill_risk") >= 55.0 and (_s("ocf_ni_risk") >= 45.0 or _s("cash_short_debt_risk") >= 75.0 or (_s("goodwill_risk") >= 100.0 and _s("debt_assets_risk") >= 80.0)):
        triggers.append("impairment_pressure_combo")
        bonus += 8.0

    # 4. Narrative vs reality gap (v1 rule revived)
    if _s("hype_gap_risk") >= 60.0 and _s("ocf_ni_risk") >= 55.0:
        triggers.append("narrative_reality_combo")
        bonus += 7.0

    # 5. NEW A-share combo: Cash-Debt Paradox ("存贷双高") + solvency or cash-conversion stress
    if _s("cash_debt_paradox_risk") >= 55.0 and (
        _s("cash_short_debt_risk") >= 50.0 or _s("ocf_ni_risk") >= 55.0 or _s("debt_assets_risk") >= 60.0
    ):
        triggers.append("cash_debt_paradox_combo")
        bonus += 11.0

    # 6. NEW A-share combo: Controlling shareholder tunneling proxy + leverage/governance pressure
    if _s("other_rece_risk") >= 55.0 and (
        _s("pledge_risk") >= 50.0 or _s("cash_short_debt_risk") >= 55.0 or _s("debt_assets_risk") >= 60.0
    ):
        triggers.append("tunneling_stress_combo")
        bonus += 9.0

    # 7. NEW A-share combo: Acute short-term solvency crunch + leverage/loss pressure
    if _s("cash_short_debt_risk") >= 75.0 and (_s("debt_assets_risk") >= 50.0 and _s("ocf_ni_risk") >= 45.0):
        triggers.append("solvency_liquidity_crunch_combo")
        bonus += 10.0

    if not point_scores:
        return 0.0, triggers

    from equity_valuation_risk.common.numerics import finite_float as _ff_c

    clean_scores = {k: fv for k, v in point_scores.items() if (fv := _ff_c(v)) is not None}
    if not clean_scores:
        return 0.0, triggers
    if point_weights:
        total_w = sum(max(0.0, _ff_c(point_weights.get(k, 1.0)) or 0.0) for k in clean_scores)
        base = sum(v * max(0.0, _ff_c(point_weights.get(k, 1.0)) or 0.0) for k, v in clean_scores.items()) / max(1e-9, total_w)
    else:
        base = sum(clean_scores.values()) / len(clean_scores)

    combo = _clamp(base + bonus - max(0.0, hedge_offset))
    return round(combo, 2), triggers
