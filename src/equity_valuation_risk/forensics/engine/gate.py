"""Standardized downstream `forensics_gate` generator for strategy pre-rebalance filtering."""

from __future__ import annotations

from equity_valuation_risk.common.numerics import shanghai_today_iso
from typing import Any

from .scoring import SPECIALIZED_FINANCIAL_POINTS, band
from equity_valuation_risk.common.numerics import safe_float

PRESETS: dict[str, dict[str, float]] = {
    "standard": {
        "veto_score": 70.0,
        "reduce_score": 55.0,
        "watch_score": 40.0,
        "single_point_watch": 75.0,
        "single_point_min_score": 20.0,
    },
    "strict_smallcap": {
        "veto_score": 60.0,
        "reduce_score": 45.0,
        "watch_score": 32.0,
        "single_point_watch": 65.0,
        "single_point_min_score": 15.0,
    },
}



def is_cash_fortress(signals: dict[str, Any]) -> bool:
    """Return True when balance-sheet liquidity & leverage are indisputably fortress-grade."""
    if not signals:
        return False
    from equity_valuation_risk.common.numerics import finite_float as _ff

    csd = _ff(signals.get("cash_to_short_debt"))
    debt = _ff(signals.get("debt_to_assets_pct"))
    gw_raw = signals.get("goodwill_to_equity_pct")
    oth_raw = signals.get("other_receivables_to_assets_pct")
    gw = _ff(gw_raw) if gw_raw is not None else None
    oth = _ff(oth_raw) if oth_raw is not None else None
    if csd is None or debt is None:
        return False
    if (gw_raw is not None and gw is None) or (oth_raw is not None and oth is None):
        return False
    return (
        csd >= 5.0
        and debt < 35.0
        and (gw is None or gw < 25.0)
        and (oth is None or oth < 3.0)
    )


def build_forensics_gate(
    payload: dict[str, Any],
    score: float,
    details: dict[str, Any],
    preset: str = "standard",
) -> dict[str, Any]:
    """Translate fragility score & combo triggers into an actionable downstream gate contract."""
    cfg = PRESETS.get(preset, PRESETS["standard"])
    preset_name = preset if preset in PRESETS else "standard"

    as_of = payload.get("as_of_date") or shanghai_today_iso()
    points = details["point_scores"]
    combos: list[str] = list(details["combo_triggers"])
    veto_reasons: list[str] = []

    st_score = safe_float(points.get("st_risk"), 0.0)
    if st_score >= 70.0:
        veto_reasons.append(f"st_delist_redline (st_risk={st_score})")
    if score >= cfg["veto_score"]:
        veto_reasons.append(f"fragility_score >= {cfg['veto_score']} ({band(score)})")
    if len(combos) >= 2:
        veto_reasons.append(f"multi_combo_resonance ({', '.join(combos)})")
    signals_raw = payload.get("signals") or {}
    from equity_valuation_risk.common.numerics import finite_float as _ff_gate

    spread_v = _ff_gate(signals_raw.get("interest_yield_spread_pct"))
    ocf_ni_pt = safe_float(points.get("ocf_ni_risk"), 0.0)
    ocf_unverified_strict = preset_name == "strict_smallcap" and "ocf_ni_risk" not in points
    ocf_deteriorated = ocf_ni_pt >= 45.0 or ocf_unverified_strict
    if "cash_debt_paradox_combo" in combos and (
        (score >= cfg["reduce_score"] and ocf_deteriorated)
        or (
            score >= cfg["watch_score"]
            and spread_v is not None
            and float(spread_v) >= 2.5
            and ocf_deteriorated
        )
        or (score >= 45.0 and ocf_ni_pt >= 65.0)
    ):
        veto_reasons.append("combo: cash_debt_paradox_combo")

    _finite_pts = [v for v in (_ff_gate(x) for x in points.values()) if v is not None]
    max_point = max(_finite_pts) if _finite_pts else 0.0

    signals = payload.get("signals") or {}
    wc_only_fortress = (
        combos == ["working_capital_deterioration_combo"]
        and is_cash_fortress(signals)
        and score < cfg["reduce_score"]
    )

    if veto_reasons:
        action = "VETO"
        haircut = 40.0 if (score >= 85.0 or st_score >= 80.0 or len(combos) >= 3) else 25.0
    elif score >= cfg["reduce_score"] or (len(combos) >= 1 and not wc_only_fortress):
        action = "REDUCE"
        haircut = 15.0 if score >= cfg["reduce_score"] else 10.0
    elif score >= cfg["watch_score"] or (
        max_point >= cfg["single_point_watch"] and score >= cfg["single_point_min_score"]
    ):
        action = "WATCH"
        haircut = 5.0
    elif not points and safe_float(details.get("confidence"), 0.0 if "confidence" in details else 1.0) <= 0.25:
        action = "WATCH"
        haircut = 5.0
    else:
        action = "PASS"
        haircut = 0.0

    point_sorted = sorted(points.items(), key=lambda x: safe_float(x[1], -1e18), reverse=True)
    top_drivers = [name for name, val in point_sorted[:3] if safe_float(val, 0.0) > 0]

    if details.get("forensics_scope"):
        forensics_scope = details["forensics_scope"]
    elif details.get("sector_profile") == "FINANCIAL":
        has_specialized = any(k in SPECIALIZED_FINANCIAL_POINTS for k in points)
        forensics_scope = "FINANCIAL_SPECIALIZED" if has_specialized else "FINANCIAL_LIMITED"
    else:
        forensics_scope = "FULL_INDUSTRIAL"

    gate_out: dict[str, Any] = {
        "schema_version": "2.0.0",
        "as_of_date": as_of,
        "symbol": payload.get("symbol", "UNKNOWN"),
        "name": payload.get("name", ""),
        "market": payload.get("market", "CN"),
        "industry_name": payload.get("industry_name", ""),
        "sector_profile": details["sector_profile"],
        "preset": preset_name,
        "fragility_score": score,
        "band": band(score),
        "gate_action": action,
        "is_blacklisted": action == "VETO",
        "veto_reasons": veto_reasons,
        "valuation_haircut_pct": haircut,
        "subscores": details["subscores"],
        "combo_triggers": combos,
        "top_drivers": top_drivers,
        "confidence": details["confidence"],
        "missing_dimensions": details["missing_dimensions"],
        "data_source": payload.get("data_source", "manual_json"),
        "report_period": payload.get("report_period", ""),
        "forensics_scope": forensics_scope,
    }
    if details.get("financial_subtype"):
        gate_out["financial_subtype"] = details["financial_subtype"]
    return gate_out
