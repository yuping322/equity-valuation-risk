#!/usr/bin/env python3
"""
Auto Valuation Engine (DCF + Comps + Scenarios + EV/Equity Bridge)

This script turns normalized inputs into computed valuation outputs.
It is designed to sit under the valuation plugin execution layer and
can be fed by MCP data pipelines or user-provided inputs.
"""

from __future__ import annotations

from equity_valuation_risk.common.numerics import shanghai_today
import argparse
import copy
import json

import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from typing import Any, Dict, List, Optional, Tuple
from equity_valuation_risk.common.numerics import atomic_write_json, atomic_write_text, first_finite, safe_int, sanitize_json_value

_CN_ST_NAME_RE = re.compile(r"(?:^|\s)(?:\*ST|S\*ST|SST|ST(?![A-Z]))", re.IGNORECASE)


def _neg_clean(value: Any) -> float:
    """Negate a balance-sheet deduction without producing IEEE-754 negative zero (-0.0)."""
    v = -safe_float(value)
    return 0.0 if abs(v) < 1e-12 else v


def _is_st_company(meta: Optional[Dict[str, Any]], market: Optional[Dict[str, Any]] = None) -> bool:
    """Detect A-share ST/*ST risk warning names without false-matching English names like Starbucks."""
    listing_mkt = ""
    if isinstance(market, dict) and market.get("listing_market"):
        listing_mkt = str(market.get("listing_market")).upper()
    elif isinstance(meta, dict) and meta.get("listing_market"):
        listing_mkt = str(meta.get("listing_market")).upper()
    if listing_mkt and listing_mkt not in ("A", "CN", "SH", "SZ", "BJ"):
        return False
    comp_name = str((meta or {}).get("company") or "").strip()
    if not comp_name:
        return False
    return bool(_CN_ST_NAME_RE.search(comp_name))


@dataclass
class Issues:
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    info: List[str] = field(default_factory=list)

    def add_error(self, msg: str) -> None:
        if msg not in self.errors:
            self.errors.append(msg)

    def add_warning(self, msg: str) -> None:
        if msg not in self.warnings:
            self.warnings.append(msg)

    def add_info(self, msg: str) -> None:
        if msg not in self.info:
            self.info.append(msg)


def load_input(path: Path) -> Dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def ensure_list(values: Any, length: int, default: float) -> List[float]:
    if values is None:
        return [default for _ in range(length)]
    if isinstance(values, list):
        if len(values) == 0:
            return [default for _ in range(length)]
        cleaned = [safe_float(v, default) for v in values]
        if len(cleaned) < length:
            cleaned = cleaned + [cleaned[-1]] * (length - len(cleaned))
        return cleaned[:length]
    scalar = safe_float(values, default)
    return [scalar for _ in range(length)]


def safe_float(value: Any, fallback: float = 0.0) -> float:
    try:
        if value is None or isinstance(value, bool):
            return fallback
        out = float(value)
        return out if math.isfinite(out) else fallback
    except (TypeError, ValueError):
        return fallback


def _opt_finite_float(value: Any) -> Optional[float]:
    try:
        if value is None or isinstance(value, bool):
            return None
        out = float(value)
        return out if math.isfinite(out) else None
    except (TypeError, ValueError):
        return None


def fmt_number(value: Optional[float], decimals: int = 2) -> str:
    if value is None or isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return "N/A"
    return f"{value:,.{decimals}f}"


def fmt_percent(value: Optional[float]) -> str:
    if value is None or isinstance(value, bool) or (isinstance(value, float) and not math.isfinite(value)):
        return "N/A"
    return f"{value * 100:.2f}%"


def discount_cash_flows(cash_flows: List[float], rate: float, start_at_zero: bool = False) -> float:
    if not cash_flows:
        return 0.0
    if isinstance(rate, bool) or not math.isfinite(float(rate)) or float(rate) <= -1.0:
        return float("nan")
    npv = 0.0
    for idx, cf in enumerate(cash_flows):
        if isinstance(cf, bool) or not isinstance(cf, (int, float)) or not math.isfinite(float(cf)):
            return float("nan")
        t = idx if start_at_zero else idx + 1
        npv += float(cf) / ((1 + float(rate)) ** t)
    return npv


def compute_irr(cash_flows: List[float]) -> Optional[float]:
    if not cash_flows:
        return None
    if any(isinstance(cf, bool) or not isinstance(cf, (int, float)) or not math.isfinite(float(cf)) for cf in cash_flows):
        return None
    if all(cf >= 0 for cf in cash_flows) or all(cf <= 0 for cf in cash_flows):
        return None

    low, high = -0.9, 5.0
    npv_low = discount_cash_flows(cash_flows, low, start_at_zero=True)
    npv_high = discount_cash_flows(cash_flows, high, start_at_zero=True)
    if not (math.isfinite(npv_low) and math.isfinite(npv_high)) or npv_low * npv_high > 0:
        return None

    for _ in range(100):
        mid = (low + high) / 2
        npv_mid = discount_cash_flows(cash_flows, mid, start_at_zero=True)
        if not math.isfinite(npv_mid):
            return None
        if abs(npv_mid) < 1e-7:
            return mid
        if npv_low * npv_mid < 0:
            high = mid
            npv_high = npv_mid
        else:
            low = mid
            npv_low = npv_mid
    return (low + high) / 2


def deep_merge(base: Dict[str, Any], overrides: Dict[str, Any]) -> Dict[str, Any]:
    merged = copy.deepcopy(sanitize_json_value(base))
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def safe_ratio(numerator: float, denominator: float) -> Optional[float]:
    if isinstance(numerator, bool) or isinstance(denominator, bool):
        return None
    try:
        num = float(numerator)
        den = float(denominator)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(num) and math.isfinite(den)) or abs(den) < 1e-10:
        return None
    res = num / den
    return res if math.isfinite(res) else None


def sum_mapping_values(values: Any) -> float:
    if not isinstance(values, dict):
        return 0.0
    return sum(safe_float(value) for value in values.values())


def build_qoe_adjustments(adjustments: Dict[str, Any]) -> Dict[str, Any]:
    qoe = adjustments.get("qoe", {}) or {}
    ebit_remove_components = ((qoe.get("ebit") or {}).get("remove")) or {}
    ebit_add_back_components = ((qoe.get("ebit") or {}).get("add_back")) or {}
    ebitda_remove_components = ((qoe.get("ebitda") or {}).get("remove")) or {}
    ebitda_add_back_components = ((qoe.get("ebitda") or {}).get("add_back")) or {}
    net_income_remove_components = ((qoe.get("net_income") or {}).get("remove")) or {}
    net_income_add_back_components = ((qoe.get("net_income") or {}).get("add_back")) or {}

    ebit_remove = sum_mapping_values(ebit_remove_components)
    ebit_add_back = sum_mapping_values(ebit_add_back_components)
    ebitda_remove = sum_mapping_values(ebitda_remove_components)
    ebitda_add_back = sum_mapping_values(ebitda_add_back_components)
    net_income_remove = sum_mapping_values(net_income_remove_components)
    net_income_add_back = sum_mapping_values(net_income_add_back_components)

    return {
        "components": {
            "ebit_remove": ebit_remove_components,
            "ebit_add_back": ebit_add_back_components,
            "ebitda_remove": ebitda_remove_components,
            "ebitda_add_back": ebitda_add_back_components,
            "net_income_remove": net_income_remove_components,
            "net_income_add_back": net_income_add_back_components,
        },
        "ebit_remove": ebit_remove,
        "ebit_add_back": ebit_add_back,
        "ebit_adjustment": ebit_remove - ebit_add_back,
        "ebitda_remove": ebitda_remove,
        "ebitda_add_back": ebitda_add_back,
        "ebitda_adjustment": ebitda_remove - ebitda_add_back,
        "net_income_remove": net_income_remove,
        "net_income_add_back": net_income_add_back,
        "net_income_adjustment": net_income_remove - net_income_add_back,
    }


def derive_nwc_pct_from_days(financials: Dict[str, Any], assumptions: Dict[str, Any]) -> Optional[float]:
    dso = assumptions.get("dso")
    dio = assumptions.get("dio")
    dpo = assumptions.get("dpo")
    if dso is None and dio is None and dpo is None:
        return None

    revenue = safe_float(financials.get("revenue"))
    if revenue <= 0:
        return None

    cogs = safe_float(financials.get("cost_of_revenue"), revenue * 0.6)
    ar = revenue * safe_float(dso) / 365 if dso is not None else 0.0
    inventory = cogs * safe_float(dio) / 365 if dio is not None else 0.0
    ap = cogs * safe_float(dpo) / 365 if dpo is not None else 0.0
    raw_nwc_pct = (ar + inventory - ap) / revenue
    # Allow negative NWC (supplier/customer float) down to -10%, cap high-inventory distortion at +35%
    return max(-0.10, min(0.35, raw_nwc_pct))


def derive_capex_pct_revenue(financials: Dict[str, Any], assumptions: Dict[str, Any]) -> Optional[float]:
    maintenance_capex_pct = assumptions.get("maintenance_capex_pct_revenue")
    expansion_capex_pct = assumptions.get("expansion_capex_pct_revenue")
    if maintenance_capex_pct is None and expansion_capex_pct is None:
        return None
    return max(0.0, safe_float(maintenance_capex_pct) + safe_float(expansion_capex_pct))


def derive_wacc_components(
    meta: Dict[str, Any],
    balance_sheet: Dict[str, Any],
    shares: Dict[str, Any],
    market: Dict[str, Any],
    assumptions: Dict[str, Any],
) -> Optional[Dict[str, float]]:
    if assumptions.get("wacc") not in (None, 0, 0.0):
        return None

    cost_of_capital = (assumptions.get("cost_of_capital") or assumptions.get("wacc_components") or {})
    listing_market = (market or {}).get("listing_market") or (meta or {}).get("listing_market")
    currency = meta.get("currency")
    is_a_share = listing_market == "A" or currency == "CNY"

    risk_free_rate = safe_float(
        cost_of_capital.get("risk_free_rate"),
        0.022 if is_a_share else 0.035,
    )
    equity_risk_premium = safe_float(
        cost_of_capital.get("equity_risk_premium"),
        0.065 if is_a_share else 0.055,
    )
    beta = safe_float(cost_of_capital.get("beta"), 1.0)
    cost_of_debt = safe_float(
        cost_of_capital.get("cost_of_debt"),
        0.035 if is_a_share else 0.045,
    )
    tax_rate = safe_float(assumptions.get("tax_rate"), 0.25)

    target_debt_weight = cost_of_capital.get("target_debt_weight")
    if target_debt_weight is None:
        current_price = safe_float((market or {}).get("current_price"))
        diluted_shares = safe_float((shares or {}).get("diluted"))
        market_cap = current_price * diluted_shares if current_price and diluted_shares else 0.0
        debt = safe_float((balance_sheet or {}).get("debt"))
        if market_cap > 0:
            target_debt_weight = min(0.6, max(0.0, debt / (debt + market_cap)))
        else:
            target_debt_weight = 0.18 if is_a_share else 0.2
    else:
        target_debt_weight = min(0.8, max(0.0, safe_float(target_debt_weight)))

    cost_of_equity = risk_free_rate + beta * equity_risk_premium
    wacc = cost_of_equity * (1 - target_debt_weight) + cost_of_debt * (1 - tax_rate) * target_debt_weight
    return {
        "risk_free_rate": risk_free_rate,
        "equity_risk_premium": equity_risk_premium,
        "beta": beta,
        "cost_of_equity": cost_of_equity,
        "cost_of_debt": cost_of_debt,
        "target_debt_weight": target_debt_weight,
        "wacc": wacc,
    }


def normalize_inputs(
    financials: Dict[str, Any],
    balance_sheet: Dict[str, Any],
    shares: Dict[str, Any],
    adjustments: Dict[str, Any],
    issues: Issues,
) -> Dict[str, Any]:
    adjustments = adjustments or {}

    reported_revenue = safe_float(financials.get("revenue"))
    reported_ebit = safe_float(financials.get("ebit"))
    reported_net_income = safe_float(financials.get("net_income"))
    reported_ebitda = safe_float(
        financials.get("ebitda"),
        reported_ebit + safe_float(financials.get("depreciation_amortization")),
    )
    qoe_summary = build_qoe_adjustments(adjustments)

    one_off_raw = adjustments.get("one_off_items")
    one_off = one_off_raw if isinstance(one_off_raw, dict) else {}
    revenue_adjustment = safe_float(adjustments.get("revenue_adjustment")) + safe_float(one_off.get("revenue"))
    base_ebit_adjustment = safe_float(adjustments.get("ebit_adjustment")) + safe_float(one_off.get("ebit"))
    base_ebitda_adjustment_raw = adjustments.get("ebitda_adjustment")
    base_ebitda_adjustment = base_ebit_adjustment if base_ebitda_adjustment_raw is None else safe_float(base_ebitda_adjustment_raw)
    base_net_income_adjustment = safe_float(adjustments.get("net_income_adjustment")) + safe_float(one_off.get("net_income"))

    ebit_adjustment = base_ebit_adjustment + qoe_summary["ebit_adjustment"]
    ebitda_adjustment = base_ebitda_adjustment + qoe_summary["ebitda_adjustment"]
    net_income_adjustment = base_net_income_adjustment + qoe_summary["net_income_adjustment"]

    normalized_financials = copy.deepcopy(sanitize_json_value(financials or {}))
    normalized_financials["revenue"] = reported_revenue - revenue_adjustment
    normalized_financials["ebit"] = reported_ebit - ebit_adjustment
    normalized_financials["ebitda"] = reported_ebitda - ebitda_adjustment
    normalized_financials["net_income"] = reported_net_income - net_income_adjustment

    depreciation_amortization = safe_float(
        adjustments.get("depreciation_amortization"),
        safe_float(financials.get("depreciation_amortization"), normalized_financials["ebitda"] - normalized_financials["ebit"]),
    )
    normalized_financials["depreciation_amortization"] = depreciation_amortization

    operating_cash_flow_raw = financials.get("operating_cash_flow")
    operating_cash_flow = safe_float(operating_cash_flow_raw) if operating_cash_flow_raw is not None else None
    if operating_cash_flow is not None:
        normalized_financials["operating_cash_flow"] = operating_cash_flow

    maintenance_capex = adjustments.get("maintenance_capex")
    if maintenance_capex is None and adjustments.get("maintenance_capex_pct_revenue") is not None:
        maintenance_capex = normalized_financials["revenue"] * safe_float(adjustments.get("maintenance_capex_pct_revenue"))
    maintenance_capex_value = safe_float(maintenance_capex)
    owner_earnings = normalized_financials["net_income"] + depreciation_amortization - maintenance_capex_value

    qoe_summary["reported_ebit"] = reported_ebit
    qoe_summary["normalized_ebit"] = normalized_financials["ebit"]
    qoe_summary["reported_net_income"] = reported_net_income
    qoe_summary["normalized_net_income"] = normalized_financials["net_income"]
    qoe_summary["ebit_remove_ratio"] = safe_ratio(abs(qoe_summary["ebit_remove"]), abs(reported_ebit)) if reported_ebit else None
    qoe_summary["ebit_adjustment_ratio"] = safe_ratio(abs(qoe_summary["ebit_adjustment"]), abs(reported_ebit)) if reported_ebit else None
    qoe_summary["net_income_adjustment_ratio"] = safe_ratio(abs(qoe_summary["net_income_adjustment"]), abs(reported_net_income)) if reported_net_income else None
    qoe_summary["operating_cash_flow"] = operating_cash_flow
    qoe_summary["cash_conversion"] = (
        safe_ratio(operating_cash_flow, normalized_financials["net_income"])
        if operating_cash_flow is not None and normalized_financials["net_income"] != 0
        else None
    )

    restricted_cash = safe_float(adjustments.get("restricted_cash"))
    lease_liabilities = safe_float(adjustments.get("lease_liabilities"))
    debt_like_items = safe_float(adjustments.get("debt_like_items"))
    associate_investments = safe_float(adjustments.get("associate_investments"))
    non_operating_assets_adjustment = safe_float(adjustments.get("non_operating_assets_adjustment"))
    minority_interest_adjustment = safe_float(adjustments.get("minority_interest_adjustment"))

    normalized_balance_sheet = copy.deepcopy(sanitize_json_value(balance_sheet or {}))
    normalized_balance_sheet["cash"] = safe_float(balance_sheet.get("cash")) - restricted_cash
    normalized_balance_sheet["debt"] = safe_float(balance_sheet.get("debt")) + lease_liabilities + debt_like_items
    normalized_balance_sheet["minority_interest"] = safe_float(balance_sheet.get("minority_interest")) + minority_interest_adjustment
    # Restricted cash is encumbered and deducted from bridge cash; do NOT add it back to non_operating_assets.
    normalized_balance_sheet["non_operating_assets"] = (
        safe_float(balance_sheet.get("non_operating_assets"))
        + associate_investments
        + non_operating_assets_adjustment
    )

    option_dilution = safe_float(adjustments.get("option_dilution"))
    rsu_dilution = safe_float(adjustments.get("rsu_dilution"))
    convertible_dilution = safe_float(adjustments.get("convertible_dilution"))
    buyback_shares = safe_float(adjustments.get("buyback_shares"))

    basic_shares = safe_float(shares.get("basic"))
    reported_diluted_shares = safe_float(shares.get("diluted"), basic_shares)
    bridged_diluted_shares = max(
        basic_shares + option_dilution + rsu_dilution + convertible_dilution - buyback_shares,
        basic_shares,
    ) if basic_shares else reported_diluted_shares
    diluted_shares = max(reported_diluted_shares, bridged_diluted_shares)

    normalized_shares = copy.deepcopy(sanitize_json_value(shares or {}))
    normalized_shares["basic"] = basic_shares
    normalized_shares["diluted"] = diluted_shares

    normalized_net_debt = (
        safe_float(normalized_balance_sheet.get("debt"))
        + safe_float(normalized_balance_sheet.get("preferred"))
        + safe_float(normalized_balance_sheet.get("minority_interest"))
        - safe_float(normalized_balance_sheet.get("cash"))
        - safe_float(normalized_balance_sheet.get("non_operating_assets"))
    )

    if reported_ebit and abs(normalized_financials["ebit"] - reported_ebit) / abs(reported_ebit) > 0.2:
        issues.add_warning("Normalized EBIT differs from reported EBIT by more than 20%; review one-off adjustments.")
    if diluted_shares and basic_shares and diluted_shares < basic_shares:
        issues.add_warning("Diluted shares are below basic shares after share bridge; review dilution inputs.")

    return {
        "financials": normalized_financials,
        "balance_sheet": normalized_balance_sheet,
        "shares": normalized_shares,
        "owner_earnings": owner_earnings,
        "normalized_net_debt": normalized_net_debt,
        "qoe": qoe_summary,
        "bridges": {
            "income_statement": {
                "reported_revenue": reported_revenue,
                "revenue_adjustment": -revenue_adjustment,
                "normalized_revenue": normalized_financials["revenue"],
                "reported_ebit": reported_ebit,
                "qoe_ebit_remove": -qoe_summary["ebit_remove"],
                "qoe_ebit_add_back": qoe_summary["ebit_add_back"],
                "ebit_adjustment": -ebit_adjustment,
                "normalized_ebit": normalized_financials["ebit"],
                "reported_net_income": reported_net_income,
                "qoe_net_income_remove": -qoe_summary["net_income_remove"],
                "qoe_net_income_add_back": qoe_summary["net_income_add_back"],
                "net_income_adjustment": -net_income_adjustment,
                "normalized_net_income": normalized_financials["net_income"],
                "depreciation_amortization": depreciation_amortization,
                "maintenance_capex": -maintenance_capex_value,
                "owner_earnings": owner_earnings,
            },
            "capital_structure": {
                "reported_cash": safe_float(balance_sheet.get("cash")),
                "restricted_cash": -restricted_cash,
                "bridge_cash": normalized_balance_sheet["cash"],
                "reported_debt": safe_float(balance_sheet.get("debt")),
                "lease_liabilities": lease_liabilities,
                "debt_like_items": debt_like_items,
                "bridge_debt": normalized_balance_sheet["debt"],
                "associate_investments": associate_investments,
                "non_operating_assets_adjustment": non_operating_assets_adjustment,
                "bridge_non_operating_assets": normalized_balance_sheet["non_operating_assets"],
                "normalized_net_debt": normalized_net_debt,
            },
            "shares": {
                "basic_shares": basic_shares,
                "option_dilution": option_dilution,
                "rsu_dilution": rsu_dilution,
                "convertible_dilution": convertible_dilution,
                "buyback_shares": -buyback_shares,
                "reported_diluted_shares": reported_diluted_shares,
                "bridge_diluted_shares": diluted_shares,
            },
        },
    }


def apply_assumption_engine(
    meta: Dict[str, Any],
    financials: Dict[str, Any],
    balance_sheet: Dict[str, Any],
    shares: Dict[str, Any],
    market: Dict[str, Any],
    assumptions: Dict[str, Any],
    issues: Issues,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    assumptions = copy.deepcopy(sanitize_json_value(assumptions or {}))
    notes: Dict[str, Any] = {}

    derived_capex_pct = derive_capex_pct_revenue(financials, assumptions)
    if assumptions.get("capex_pct_revenue") is None and derived_capex_pct is not None:
        assumptions["capex_pct_revenue"] = derived_capex_pct
        notes["capex_pct_revenue"] = derived_capex_pct
        issues.add_info("Derived capex_pct_revenue from maintenance and expansion capex assumptions.")

    derived_nwc_pct = derive_nwc_pct_from_days(financials, assumptions)
    if assumptions.get("nwc_pct_revenue") is None and derived_nwc_pct is not None:
        assumptions["nwc_pct_revenue"] = derived_nwc_pct
        notes["nwc_pct_revenue"] = derived_nwc_pct
        issues.add_info("Derived nwc_pct_revenue from DSO/DIO/DPO assumptions.")

    has_explicit_coc = bool(assumptions.get("cost_of_capital") or assumptions.get("wacc_components"))
    wacc_components = derive_wacc_components(meta, balance_sheet, shares, market, assumptions)
    if wacc_components is not None:
        assumptions["wacc"] = wacc_components["wacc"]
        notes["cost_of_capital"] = wacc_components
        if has_explicit_coc:
            issues.add_info("Derived WACC from provided cost_of_capital components.")
        else:
            issues.add_warning("WACC was missing; derived WACC from cost_of_capital inputs and market defaults.")
    elif assumptions.get("cost_of_capital"):
        notes["cost_of_capital"] = assumptions.get("cost_of_capital")

    return assumptions, notes


def determine_qc_status(issues: Issues) -> str:
    if issues.errors:
        return "FAIL"
    if issues.warnings:
        return "PASS_WITH_ISSUES"
    return "PASS"


def run_additional_qc(
    dcf: Dict[str, Any],
    raw_comps: Dict[str, Any],
    scenarios: Dict[str, Any],
    normalized_inputs: Dict[str, Any],
    shares: Dict[str, Any],
    issues: Issues,
    *,
    is_financial: bool = False,
) -> None:
    peers = raw_comps.get("peers", []) if isinstance(raw_comps, dict) else []
    min_peer_th = safe_int(raw_comps.get("min_peer_threshold"), 5) if isinstance(raw_comps, dict) else 5
    if isinstance(peers, list) and peers and len(peers) < min_peer_th:
        issues.add_warning(f"Peer set has fewer than {min_peer_th} names; explain comparability limits.")

    base_equity = (scenarios.get("base") or {}).get("equity_value")
    upside_equity = (scenarios.get("upside") or {}).get("equity_value")
    downside_equity = (scenarios.get("downside") or {}).get("equity_value")
    if (
        isinstance(base_equity, (int, float))
        and isinstance(upside_equity, (int, float))
        and isinstance(downside_equity, (int, float))
        and not any(isinstance(v, bool) for v in (base_equity, upside_equity, downside_equity))
        and all(math.isfinite(float(v)) for v in (base_equity, upside_equity, downside_equity))
    ):
        if float(base_equity) > 0 and not (float(upside_equity) > float(base_equity) > float(downside_equity)):
            issues.add_warning("Scenario ordering is inconsistent; expected upside > base > downside.")

    projections = dcf.get("projections") or {}
    terminal_value = dcf.get("terminal_value")
    if terminal_value is not None and projections.get("ebit") and projections.get("da"):
        last_ebitda = projections["ebit"][-1] + projections["da"][-1]
        implied_terminal_multiple = safe_ratio(terminal_value, last_ebitda)
        if implied_terminal_multiple is not None:
            dcf["implied_terminal_ev_ebitda"] = implied_terminal_multiple
            ev_ebitda_stats = ((raw_comps or {}).get("multiples") or {}).get("ev_ebitda", {})
            p25 = safe_float(ev_ebitda_stats.get("p25"))
            p75 = safe_float(ev_ebitda_stats.get("p75"))
            if p75 > 0 and implied_terminal_multiple > p75 * 1.25:
                issues.add_warning("Implied terminal EV/EBITDA is materially above peer range.")
            if p25 > 0 and implied_terminal_multiple < p25 * 0.75:
                issues.add_warning("Implied terminal EV/EBITDA is materially below peer range.")

    income_bridge = (normalized_inputs.get("bridges") or {}).get("income_statement", {})
    owner_earnings = income_bridge.get("owner_earnings")
    if not is_financial and owner_earnings is not None and owner_earnings < 0 and income_bridge.get("normalized_net_income", 0) > 0:
        issues.add_warning("Owner earnings are negative while normalized net income is positive; maintenance capex assumptions may be aggressive.")

    qoe_summary = normalized_inputs.get("qoe", {}) or {}
    ebit_remove_ratio = qoe_summary.get("ebit_remove_ratio")
    ebit_adjustment_ratio = qoe_summary.get("ebit_adjustment_ratio")
    net_income_adjustment_ratio = qoe_summary.get("net_income_adjustment_ratio")
    cash_conversion = qoe_summary.get("cash_conversion")
    operating_cash_flow = qoe_summary.get("operating_cash_flow")
    normalized_net_income = income_bridge.get("normalized_net_income")

    if ebit_remove_ratio is not None and ebit_remove_ratio > 0.1:
        issues.add_warning("Non-core EBIT removals exceed 10% of reported EBIT; normalized earnings rely materially on QoE adjustments.")
    if ebit_adjustment_ratio is not None and ebit_adjustment_ratio > 0.15:
        issues.add_warning("QoE EBIT adjustments exceed 15% of reported EBIT; review normalization support.")
    if net_income_adjustment_ratio is not None and net_income_adjustment_ratio > 0.2:
        issues.add_warning("QoE net income adjustments exceed 20% of reported net income; review non-core items and tax effects.")
    if not is_financial and operating_cash_flow is not None and safe_float(normalized_net_income) > 0:
        if operating_cash_flow < 0:
            issues.add_warning("Operating cash flow is negative while normalized net income is positive; review accrual quality.")
        elif cash_conversion is not None and cash_conversion < 0.8:
            issues.add_warning("Operating cash conversion is below 80% of normalized net income; review accrual quality.")

    basic_shares = safe_float((shares or {}).get("basic"))
    diluted_shares = safe_float((shares or {}).get("diluted"))
    if basic_shares and diluted_shares and diluted_shares < basic_shares:
        issues.add_warning("Diluted shares are below basic shares; review share bridge assumptions.")


def ev_to_equity(
    enterprise_value: float,
    balance_sheet: Dict[str, Any],
) -> float:
    cash = safe_float(balance_sheet.get("cash"))
    debt = safe_float(balance_sheet.get("debt"))
    preferred = safe_float(balance_sheet.get("preferred"))
    minority = safe_float(balance_sheet.get("minority_interest"))
    non_op = safe_float(balance_sheet.get("non_operating_assets"))
    bv_raw = balance_sheet.get("book_value")
    bv = safe_float(bv_raw) if bv_raw is not None else None
    if bv is not None and bv <= 0.0 and minority < 0.0:
        minority = 0.0
    total_consolidated_eq = enterprise_value + cash + non_op - debt - preferred
    if bv is not None and bv > 0.0 and minority > 0.0 and (minority / bv) >= 0.25:
        total_bv = bv + minority
        if total_consolidated_eq > total_bv:
            minority = max(minority, total_consolidated_eq * (minority / total_bv))
    return total_consolidated_eq - minority


def build_projections(
    financials: Dict[str, Any],
    assumptions: Dict[str, Any],
    issues: Issues,
) -> Dict[str, List[float]]:
    projection_years = safe_int(assumptions.get("projection_years"), 5)
    revenue_base = safe_float(financials.get("revenue"))
    if revenue_base <= 0:
        issues.add_warning("Revenue is missing or non-positive; defaulting revenue to 1.0 for projections.")
        revenue_base = 1.0

    revenue_growth = ensure_list(
        assumptions.get("revenue_growth"),
        projection_years,
        default=0.03,
    )
    if assumptions.get("revenue_growth") is None:
        issues.add_warning("Missing revenue_growth; defaulted to 3% per year.")

    ebit_margin_default = safe_float(financials.get("ebit")) / revenue_base if revenue_base else 0.12
    ebit_margin = ensure_list(
        assumptions.get("ebit_margin"),
        projection_years,
        default=ebit_margin_default,
    )
    if assumptions.get("ebit_margin") is None:
        issues.add_warning("Missing ebit_margin; defaulted to current EBIT margin.")

    tax_rate = safe_float(assumptions.get("tax_rate"), 0.25)
    if tax_rate < 0.0 or tax_rate >= 1.0:
        issues.add_error(f"Invalid tax_rate ({tax_rate}); expected decimal in [0, 1).")
        tax_rate = 0.25
    da_pct = safe_float(assumptions.get("da_pct_revenue"), 0.04)
    capex_pct = safe_float(assumptions.get("capex_pct_revenue"), 0.05)
    nwc_pct = safe_float(assumptions.get("nwc_pct_revenue"), 0.01)

    projections: Dict[str, List[float]] = {
        "revenue": [],
        "ebit": [],
        "nopat": [],
        "da": [],
        "capex": [],
        "delta_nwc": [],
        "fcf": [],
    }

    # Fix 4 (v4): Progressive Year 1->5 Capex convergence toward steady-state D&A
    # Prevents heavy expansion-phase Capex from making explicit-period FCF deeply negative (TV/EV > 100%).
    maint_capex_pct = safe_float(assumptions.get("maintenance_capex_pct_revenue"), da_pct)
    if capex_pct > da_pct * 1.15:
        steady_target = max(da_pct * 1.05, min(maint_capex_pct, da_pct * 1.20)) if da_pct > 0 else maint_capex_pct
        capex_end_pct = min(capex_pct, steady_target)
    elif da_pct > 0 and capex_pct < da_pct * 0.85:
        capex_end_pct = da_pct * 0.95
    else:
        capex_end_pct = capex_pct

    revenue_prev = revenue_base
    nwc_prev = revenue_base * nwc_pct  # NWC balance at t=0 (base year)
    for year in range(projection_years):
        revenue = revenue_prev * (1 + revenue_growth[year])
        ebit = revenue * ebit_margin[year]
        tax = max(0.0, ebit) * tax_rate
        nopat = ebit - tax
        da = revenue * da_pct
        # Start converging smoothly from Year 1 (frac = (year + 1) / projection_years)
        frac = (year + 1) / max(1, projection_years)
        yr_capex_pct = capex_pct + (capex_end_pct - capex_pct) * frac
        capex = revenue * yr_capex_pct
        nwc = revenue * nwc_pct
        delta_nwc = nwc - nwc_prev  # change in NWC, not the balance
        # Guard against shrinking-revenue artificial cash windfall (e.g., distressed real estate liquidating inventory at 100%)
        if revenue_growth[year] < 0 and delta_nwc < 0:
            delta_nwc = max(delta_nwc, -0.05 * revenue_prev)
        fcf = nopat + da - capex - delta_nwc

        projections["revenue"].append(revenue)
        projections["ebit"].append(ebit)
        projections["nopat"].append(nopat)
        projections["da"].append(da)
        projections["capex"].append(capex)
        projections["delta_nwc"].append(delta_nwc)
        projections["fcf"].append(fcf)

        revenue_prev = revenue
        nwc_prev = nwc

    return projections


def calc_dcf(
    financials: Dict[str, Any],
    balance_sheet: Dict[str, Any],
    assumptions: Dict[str, Any],
    issues: Issues,
) -> Dict[str, Any]:
    projections = build_projections(financials, assumptions, issues)
    projection_years = len(projections["fcf"])

    wacc = safe_float(assumptions.get("wacc"), 0.10)
    terminal_growth = safe_float(assumptions.get("terminal_growth"), 0.02)
    if wacc <= 0:
        issues.add_error(f"WACC ({fmt_percent(wacc)}) must be positive for DCF discounting.")
        return {
            "wacc": wacc,
            "terminal_growth": terminal_growth,
            "projections": projections,
            "pv_fcf": None,
            "terminal_value": None,
            "pv_terminal": None,
            "enterprise_value": None,
            "equity_value": None,
        }
    if terminal_growth >= wacc:
        issues.add_error(
            f"Terminal growth ({fmt_percent(terminal_growth)}) must be less than WACC ({fmt_percent(wacc)})."
        )
        return {
            "wacc": wacc,
            "terminal_growth": terminal_growth,
            "projections": projections,
            "pv_fcf": None,
            "terminal_value": None,
            "pv_terminal": None,
            "terminal_share": None,
            "enterprise_value": None,
            "equity_value": None,
        }

    pv_fcf = 0.0
    for idx, fcf in enumerate(projections["fcf"], start=1):
        pv_fcf += fcf / ((1 + wacc) ** (idx - 0.5))  # mid-year convention

    da_pct = safe_float(assumptions.get("da_pct_revenue"), 0.04)
    capex_pct = safe_float(assumptions.get("capex_pct_revenue"), 0.05)
    raw_terminal_fcf = projections["fcf"][-1] * (1 + terminal_growth)
    last_nopat = projections["nopat"][-1]

    # Steady-state terminal reinvestment convergence (McKinsey Value Driver Formula):
    # Prevent capitalizing temporary expansion-phase capex/NWC drag into a perpetual negative terminal value.
    if assumptions.get("terminal_fcf_method") == "raw":
        terminal_fcf = raw_terminal_fcf
    elif (capex_pct > da_pct * 1.15 or raw_terminal_fcf <= 0) and last_nopat > 0:
        roic_term = max(0.12, wacc + 0.03)
        reinvest_rate = min(0.65, max(0.0, terminal_growth / roic_term))
        steady_terminal_fcf = last_nopat * (1 + terminal_growth) * (1.0 - reinvest_rate)
        terminal_fcf = max(raw_terminal_fcf, steady_terminal_fcf)
    else:
        terminal_fcf = raw_terminal_fcf

    terminal_value = None
    pv_terminal = None
    if terminal_growth < wacc:
        if terminal_fcf <= 0:
            issues.add_error("Terminal FCF is non-positive; Gordon Growth terminal value is invalid.")
            terminal_value = 0.0
            pv_terminal = 0.0
        else:
            terminal_value = terminal_fcf / (wacc - terminal_growth)
            pv_terminal = terminal_value / ((1 + wacc) ** projection_years)  # terminal value discounted at year-end

    enterprise_value = pv_fcf + (pv_terminal or 0.0)
    if enterprise_value <= 0:
        issues.add_error("DCF Enterprise Value is non-positive; DCF valuation is not meaningful.")

    terminal_share = None
    if enterprise_value and enterprise_value > 0:
        terminal_share = (pv_terminal or 0.0) / enterprise_value
        if terminal_share < 0 or terminal_share > 1.0:
            issues.add_warning("Terminal value share is outside [0%, 100%]; check negative explicit-period FCF.")
        else:
            tv_thresh = 0.85 if wacc < 0.075 else 0.75
            if terminal_share > tv_thresh:
                issues.add_warning(f"Terminal value exceeds {int(tv_thresh * 100)}% of enterprise value.")

    equity_value = ev_to_equity(enterprise_value, balance_sheet)
    if equity_value < 0:
        issues.add_error("DCF Equity Value is negative (net debt exceeds enterprise value).")

    return {
        "projections": projections,
        "wacc": wacc,
        "terminal_growth": terminal_growth,
        "terminal_value": terminal_value,
        "pv_terminal": pv_terminal,
        "enterprise_value": enterprise_value,
        "equity_value": equity_value,
        "terminal_share": terminal_share,
    }


# Explicit mapping: multiple key → (metric field, is_ev_based)
# Mirrors build_comps.py MULTIPLE_DEFINITIONS for consistency.
_MULTIPLE_TO_METRIC: Dict[str, tuple] = {
    "ev_ebitda":  ("ebitda",    True),
    "ev_ebit":    ("ebit",      True),
    "ev_revenue": ("revenue",   True),
    "ev_sales":   ("revenue",   True),
    "ev_arr":     ("arr",       True),
    "pe":         ("net_income", False),
    "p_e":        ("net_income", False),
    "pb":         ("book_value", False),
    "p_b":        ("book_value", False),
    "ps":         ("revenue",   False),
    "p_s":        ("revenue",   False),
}


def multiple_metric_name(multiple_key: str) -> str:
    """Return the metric field name for a given multiple key."""
    key = multiple_key.lower().replace("/", "_")
    entry = _MULTIPLE_TO_METRIC.get(key)
    if entry:
        return entry[0]
    # Fallback heuristic for unknown multiples
    if key.startswith("ev_"):
        return key[3:]
    if key.startswith("p_"):
        return key[2:]
    return key


def _multiple_is_ev_based(multiple_key: str) -> bool:
    """Return True if the multiple is EV-based (requires EV→equity bridge)."""
    key = multiple_key.lower().replace("/", "_")
    entry = _MULTIPLE_TO_METRIC.get(key)
    if entry:
        return entry[1]
    return key.startswith("ev_")


def calc_comps(
    financials: Dict[str, Any],
    balance_sheet: Dict[str, Any],
    comps: Dict[str, Any],
    shares: Dict[str, Any],
    issues: Issues,
) -> Dict[str, Any]:
    multiples = comps.get("multiples", {})
    metrics = comps.get("metrics", {})
    if not multiples:
        issues.add_warning("No comps multiples provided; comps valuation skipped.")
        return {"items": [], "summary": None}

    results = []
    equity_medians = []
    equity_p25 = []
    equity_p75 = []

    for multiple_key, stats in multiples.items():
        metric_key = multiple_metric_name(multiple_key)
        metric_value = safe_float(metrics.get(metric_key))
        if metric_value == 0.0:
            metric_value = safe_float(financials.get(metric_key))
        if metric_value <= 0.0:
            issues.add_warning(f"Missing or non-positive metric for {multiple_key}; skipped.")
            continue

        p25 = safe_float(stats.get("p25"))
        p50 = safe_float(stats.get("median"))
        p75 = safe_float(stats.get("p75"))

        if p25 == 0.0 or p50 == 0.0 or p75 == 0.0:
            issues.add_warning(f"Incomplete multiple stats for {multiple_key}; skipped.")
            continue

        def to_equity(value: float, _mkey: str = multiple_key) -> float:
            if _multiple_is_ev_based(_mkey):
                return ev_to_equity(value, balance_sheet)
            return value

        pb_adj = 1.0
        if multiple_key.lower().replace("/", "_") in ("pb", "p_b"):
            bv_chk = safe_float(balance_sheet.get("book_value")) or metric_value
            ni_chk = safe_float(financials.get("net_income"))
            if bv_chk > 0.0:
                roe_chk = ni_chk / bv_chk
                if roe_chk < 0.04:
                    pb_adj = max(0.30, roe_chk / 0.08)
        ev_p25 = p25 * pb_adj * metric_value
        ev_p50 = p50 * pb_adj * metric_value
        ev_p75 = p75 * pb_adj * metric_value
        eq_p25 = to_equity(ev_p25)
        eq_p50 = to_equity(ev_p50)
        eq_p75 = to_equity(ev_p75)

        equity_p25.append(eq_p25)
        equity_medians.append(eq_p50)
        equity_p75.append(eq_p75)

        diluted_shares = safe_float(shares.get("diluted"))
        per_share = eq_p50 / diluted_shares if diluted_shares else None

        results.append(
            {
                "multiple": multiple_key,
                "metric": metric_key,
                "metric_value": metric_value,
                "p25": p25,
                "median": p50,
                "p75": p75,
                "equity_p25": eq_p25,
                "equity_median": eq_p50,
                "equity_p75": eq_p75,
                "per_share_median": per_share,
            }
        )

    summary = None
    if equity_medians:
        summary = {
            "equity_p25": median(equity_p25),
            "equity_median": median(equity_medians),
            "equity_p75": median(equity_p75),
        }
    return {"items": results, "summary": summary}


def calc_financials_model(inputs: Dict[str, Any], issues: Issues) -> Dict[str, Any]:
    book_value = safe_float(inputs.get("book_value"))
    if book_value <= 0:
        issues.add_warning("Financials model missing or non-positive book_value; skipped.")
        return {"type": "financials", "value": None, "value_type": "equity", "details": {}}

    pb = inputs.get("pb_multiple", {})
    if isinstance(pb, dict):
        p25 = safe_float(pb.get("p25"))
        p50 = safe_float(pb.get("median"))
        p75 = safe_float(pb.get("p75"))
    else:
        p25 = p50 = p75 = safe_float(pb)

    pb_equity = book_value * p50 if p50 > 0 else None

    projection_years = safe_int(inputs.get("projection_years"), 5)
    roe_input = inputs.get("roe")
    net_income = safe_float(inputs.get("net_income"))
    if roe_input is None:
        roe_base = net_income / book_value if book_value else 0.0
        if roe_base <= 0:
            roe_base = 0.12
            issues.add_warning("Financials model missing ROE; defaulted to 12%.")
        roe_series = ensure_list(roe_base, projection_years, roe_base)
    elif isinstance(roe_input, list):
        roe_series = ensure_list(roe_input, projection_years, safe_float(roe_input[-1] if roe_input else 0.12))
    else:
        roe_series = ensure_list(safe_float(roe_input), projection_years, safe_float(roe_input))

    cost_of_equity = safe_float(inputs.get("cost_of_equity"), 0.12)
    if inputs.get("cost_of_equity") is None:
        issues.add_warning("Financials model missing cost_of_equity; defaulted to 12%.")
    elif cost_of_equity <= 0:
        issues.add_warning("Financials model cost_of_equity <= 0; defaulted to 12%.")
        cost_of_equity = 0.12

    growth_input = inputs.get("growth")
    payout_ratio = inputs.get("payout_ratio")
    retention_ratio = inputs.get("retention_ratio")
    if growth_input is None:
        if retention_ratio is None:
            if payout_ratio is not None:
                retention_ratio = 1 - safe_float(payout_ratio)
            else:
                retention_ratio = 0.4
                issues.add_warning("Financials model missing growth; defaulted retention_ratio to 40%.")
        growth_series = [roe * retention_ratio for roe in roe_series]
    else:
        if isinstance(growth_input, list):
            growth_series = ensure_list(growth_input, projection_years, safe_float(growth_input[-1] if growth_input else 0.0))
        else:
            growth_series = ensure_list(safe_float(growth_input), projection_years, safe_float(growth_input))

    residuals = []
    book_values = [book_value]
    for idx in range(projection_years):
        roe = roe_series[idx]
        residual_income = (roe - cost_of_equity) * book_values[-1]
        residuals.append(residual_income)
        next_bv = book_values[-1] * (1 + growth_series[idx])
        book_values.append(next_bv)

    pv_residuals = discount_cash_flows(residuals, cost_of_equity)
    # Ohlson residual income persistence model (default omega=0.65) prevents Gordon denominator explosion
    # when retained-earnings growth (ROE * retention) approaches cost_of_equity.
    terminal_residual = (roe_series[-1] - cost_of_equity) * book_values[-1]
    explicit_tg = inputs.get("terminal_growth")
    persistence_factor = inputs.get("persistence_factor")
    terminal_value = None
    pv_terminal = None
    if explicit_tg is not None and persistence_factor is None:
        terminal_growth = max(0.0, min(safe_float(explicit_tg), 0.03, cost_of_equity - 0.03))
        if terminal_growth < cost_of_equity - 0.01:
            terminal_value = terminal_residual * (1 + terminal_growth) / (cost_of_equity - terminal_growth)
            pv_terminal = terminal_value / ((1 + cost_of_equity) ** projection_years)
        else:
            issues.add_warning("Financials model terminal growth too close to cost_of_equity; terminal value skipped.")
    else:
        omega = min(0.90, max(0.0, safe_float(persistence_factor, 0.65)))
        denom = max(0.15, 1.0 + cost_of_equity - omega)
        terminal_value = terminal_residual * omega / denom
        pv_terminal = terminal_value / ((1 + cost_of_equity) ** projection_years)

    residual_income_value = book_value + pv_residuals + (pv_terminal or 0.0)

    method = (inputs.get("method") or "blend").lower()
    method_weights = inputs.get("method_weights", {"residual_income": 0.6, "pb": 0.4})
    value = None
    if method == "pb":
        if pb_equity is None:
            issues.add_warning("Financials model method=pb but pb_multiple is missing.")
        value = pb_equity
    elif method == "residual_income":
        if residual_income_value is None:
            issues.add_warning("Financials model method=residual_income but inputs are insufficient.")
        value = residual_income_value
    else:
        total = 0.0
        weight_sum = 0.0
        if residual_income_value is not None:
            total += residual_income_value * safe_float(method_weights.get("residual_income"), 0.6)
            weight_sum += safe_float(method_weights.get("residual_income"), 0.6)
        if pb_equity is not None:
            total += pb_equity * safe_float(method_weights.get("pb"), 0.4)
            weight_sum += safe_float(method_weights.get("pb"), 0.4)
        value = total / weight_sum if weight_sum else residual_income_value or pb_equity

    details = {
        "method": method,
        "book_value": book_value,
        "roe_series": roe_series,
        "cost_of_equity": cost_of_equity,
        "growth_series": growth_series,
        "residual_income_value": residual_income_value,
        "pv_residuals": pv_residuals,
        "terminal_value": terminal_value,
        "pb_p25": p25,
        "pb_median": p50,
        "pb_p75": p75,
        "pb_equity": pb_equity,
    }
    return {"type": "financials", "value": value, "value_type": "equity", "details": details}


def calc_industry_model(industry_model: Dict[str, Any], issues: Issues) -> Optional[Dict[str, Any]]:
    if not industry_model:
        return None
    model_type = (industry_model.get("type") or "").lower()
    inputs = industry_model.get("inputs", {})

    if model_type in {"financials", "bank", "insurance", "broker"}:
        return calc_financials_model(inputs, issues)

    issues.add_warning(f"Unsupported industry_model type: {model_type}")
    return None


def calc_scenarios(
    base_assumptions: Dict[str, Any],
    financials: Dict[str, Any],
    balance_sheet: Dict[str, Any],
    scenarios: Dict[str, Any],
    issues: Issues,
) -> Dict[str, Any]:
    outputs = {}
    for name in ["base", "upside", "downside"]:
        overrides = scenarios.get(name)
        if name != "base" and not overrides:
            continue
        if overrides:
            eff_overrides = (
                overrides["assumptions"]
                if (isinstance(overrides, dict) and isinstance(overrides.get("assumptions"), dict) and len(overrides) == 1)
                else overrides
            )
            scenario_assumptions = deep_merge(base_assumptions, eff_overrides)
        else:
            scenario_assumptions = base_assumptions
        scen_issues = Issues()
        scenario_result = calc_dcf(financials, balance_sheet, scenario_assumptions, scen_issues)
        if scen_issues.errors:
            scenario_result["scenario_errors"] = list(scen_issues.errors)
            issues.add_warning(f"Scenario '{name}' produced {len(scen_issues.errors)} error(s): {scen_issues.errors[0]}")
        outputs[name] = scenario_result
    return outputs


def check_comps_markets(comps: Dict[str, Any], listing_market: Optional[str], issues: Issues) -> None:
    if not listing_market:
        return
    peers = comps.get("peers", [])
    if not isinstance(peers, list) or not peers:
        return
    peer_markets = {p.get("listing_market") for p in peers if isinstance(p, dict) and p.get("listing_market")}
    if peer_markets and any(market != listing_market for market in peer_markets):
        issues.add_warning("Comps peers include markets different from listing_market; consider liquidity/valuation adjustments.")
    if listing_market in {"A", "HK"} and ("A" in peer_markets and "HK" in peer_markets):
        issues.add_warning("A/H cross-market comps detected; consider A/H premium/discount adjustment.")


def normalize_weights(
    weights: Dict[str, Any],
    available_values: Dict[str, Optional[float]],
    issues: Issues,
) -> Dict[str, float]:
    available = {k: v for k, v in available_values.items() if v is not None}
    if not available:
        return {}

    if not weights:
        if "industry" in available:
            weights = {"dcf": 0.5, "comps": 0.3, "industry": 0.2}
        else:
            weights = {"dcf": 0.6, "comps": 0.4}

    filtered = {}
    for k, v in weights.items():
        if k in available:
            wv = safe_float(v)
            if wv < 0:
                issues.add_warning(f"Negative model weight for '{k}' ({wv}) clamped to 0.0.")
                wv = 0.0
            filtered[k] = wv
    if not filtered:
        issues.add_warning("Provided weights do not match available models; defaulted to equal weights.")
        return {k: 1.0 / len(available) for k in available}

    total = sum(filtered.values())
    if total <= 0:
        issues.add_warning("Model weights sum to zero; defaulted to equal weights.")
        return {k: 1.0 / len(filtered) for k in filtered}

    return {k: v / total for k, v in filtered.items()}


def compute_weighted_value(weights: Dict[str, float], values: Dict[str, Optional[float]]) -> Optional[float]:
    total = 0.0
    used = False
    for key, value in values.items():
        if value is None or isinstance(value, bool) or not math.isfinite(float(value)):
            continue
        weight = weights.get(key)
        if weight is None or isinstance(weight, bool) or not math.isfinite(float(weight)):
            continue
        total += float(value) * float(weight)
        used = True
    return total if (used and math.isfinite(total)) else None


def compute_market_outputs(
    meta: Dict[str, Any],
    shares: Dict[str, Any],
    market: Dict[str, Any],
    weighted_equity: Optional[float],
    issues: Issues,
) -> Dict[str, Any]:
    market = market or {}
    valuation_currency = meta.get("currency")
    trading_currency = market.get("trading_currency") or valuation_currency
    listing_market = market.get("listing_market")
    accounting_standard = market.get("accounting_standard")

    current_price = safe_float(market.get("current_price"))
    price_date = market.get("price_date")
    fx_to_valuation = market.get("fx_to_valuation")
    fx_val = safe_float(fx_to_valuation, 0.0)
    fx_missing = bool(trading_currency and valuation_currency and trading_currency != valuation_currency and fx_val <= 0.0)
    if fx_missing:
        issues.add_error(
            f"Trading currency ({trading_currency}) differs from valuation currency ({valuation_currency}) "
            "but valid fx_to_valuation (> 0) is missing."
        )

    adjustment = market.get("valuation_adjustment_pct")
    adjustment_pct = safe_float(adjustment) if adjustment is not None else None

    diluted_shares = safe_float(shares.get("diluted"))
    target_equity_trading = None
    if weighted_equity is not None and not fx_missing:
        target_equity_trading = weighted_equity
        if trading_currency != valuation_currency and fx_val > 0.0:
            target_equity_trading = weighted_equity / fx_val
        if adjustment_pct is not None:
            target_equity_trading = target_equity_trading * (1 + adjustment_pct)

    target_price = None
    raw_target_price = None
    if target_equity_trading is not None and diluted_shares:
        raw_tp = target_equity_trading / diluted_shares
        raw_target_price = round(raw_tp, 2)
        if raw_tp < 0:
            issues.add_error("Weighted equity value is negative; target price floored at 0.0.")
            target_price = 0.0
        else:
            target_price = round(raw_tp, 2)
    elif weighted_equity is not None and not diluted_shares:
        issues.add_warning("Diluted shares missing; target price cannot be computed.")

    upside = None
    if target_price is not None and current_price:
        upside = round(target_price / current_price - 1, 4)

    return {
        "current_price": round(current_price, 4) if current_price else None,
        "price_date": price_date,
        "listing_market": listing_market,
        "accounting_standard": accounting_standard,
        "trading_currency": trading_currency,
        "valuation_currency": valuation_currency,
        "fx_to_valuation": safe_float(fx_to_valuation) if fx_to_valuation is not None else None,
        "valuation_adjustment_pct": adjustment_pct,
        "target_equity_trading": target_equity_trading,
        "raw_target_price": raw_target_price,
        "target_price": target_price,
        "upside": upside,
    }


def classify_valuation_method(
    weights: Dict[str, float],
    industry_output: Optional[Dict[str, Any]],
) -> Tuple[str, str]:
    """Return (primary_method_code, human_readable_label) reflecting active valuation weights."""
    active = {k: v for k, v in (weights or {}).items() if v is not None and float(v) > 0.0}
    has_ind = "industry" in active
    has_dcf = "dcf" in active
    has_comps = "comps" in active
    has_hist = "historical" in active
    ind_type = str((industry_output or {}).get("type") or "").strip().lower()

    if has_ind and ind_type == "financials":
        if has_comps:
            return "PB_ROE_BLENDED", "P/B-ROE + Residual Income + Comps"
        return "PB_ROE_ONLY", "P/B-ROE + Residual Income"
    if has_ind:
        if has_comps:
            return "INDUSTRY_COMPS_BLENDED", f"{ind_type or 'Industry'} + Comps"
        return "INDUSTRY_ONLY", ind_type or "Industry"
    if has_dcf and has_comps:
        return "DCF_COMPS_BLENDED", "DCF + Comps"
    if has_dcf:
        return "DCF_ONLY", "DCF"
    if has_comps and has_hist:
        return "COMPS_HISTORICAL_BLENDED", "Comps + Historical Anchor"
    if has_comps:
        return "COMPS_ONLY", "Comps"
    if has_hist:
        return "HISTORICAL_ONLY", "Historical Anchor"
    return "CUSTOM", "+".join(sorted(active.keys())) or "Unclassified"


def build_report(
    meta: Dict[str, Any],
    basis: str,
    dcf: Dict[str, Any],
    comps: Dict[str, Any],
    scenarios: Dict[str, Any],
    industry_output: Optional[Dict[str, Any]],
    industry_equity: Optional[float],
    bridge: Dict[str, Any],
    weights: Dict[str, float],
    market_outputs: Dict[str, Any],
    normalized_inputs: Dict[str, Any],
    assumption_notes: Dict[str, Any],
    qc_status: str,
    issues: Issues,
    currency: str,
    unit_scale: str,
) -> str:
    company = meta.get("company", "Unknown Company")
    valuation_date = meta.get("valuation_date", "N/A")

    dcf_equity = dcf.get("equity_value")
    comps_summary = comps.get("summary") or {}
    comps_equity = comps_summary.get("effective_equity_median", comps_summary.get("equity_median"))

    weighted_equity = compute_weighted_value(
        weights,
        {
            "dcf": dcf_equity,
            "comps": comps_equity,
            "industry": industry_equity,
        },
    )

    income_bridge = (normalized_inputs.get("bridges") or {}).get("income_statement", {})
    capital_bridge = (normalized_inputs.get("bridges") or {}).get("capital_structure", {})
    shares_bridge = (normalized_inputs.get("bridges") or {}).get("shares", {})
    cost_of_capital = assumption_notes.get("cost_of_capital", {})
    qoe = normalized_inputs.get("qoe", {}) or {}

    report = []
    report.append("# Valuation Report")
    report.append("")
    report.append("## 1. Summary")
    report.append(f"- Company: {company}")
    report.append(f"- Valuation Date: {valuation_date}")
    report.append(f"- Currency / Unit: {currency} / {unit_scale}")
    report.append(f"- Basis: {basis}")
    report.append(f"- QC Status: {qc_status}")
    if market_outputs:
        if market_outputs.get("listing_market"):
            report.append(f"- Listing Market: {market_outputs.get('listing_market')}")
        if market_outputs.get("accounting_standard"):
            report.append(f"- Accounting Standard: {market_outputs.get('accounting_standard')}")
        if market_outputs.get("current_price"):
            price_date = market_outputs.get("price_date") or "N/A"
            report.append(f"- Current Price: {fmt_number(market_outputs.get('current_price'))} ({price_date})")
    report.append(f"- DCF Equity Value: {fmt_number(dcf_equity)}")
    report.append(f"- Comps Equity Value (Median): {fmt_number(comps_equity)}")
    if industry_output:
        report.append(f"- Industry Model Value: {fmt_number(industry_equity)}")
    report.append(f"- Weighted Equity Value: {fmt_number(weighted_equity)}")
    if market_outputs and market_outputs.get("target_price") is not None:
        report.append(
            f"- Target Price: {fmt_number(market_outputs.get('target_price'))} "
            f"({market_outputs.get('trading_currency') or currency})"
        )
    if market_outputs and market_outputs.get("upside") is not None:
        report.append(f"- Upside/Downside: {fmt_percent(market_outputs.get('upside'))}")
    report.append("")

    report.append("## 2. Normalization Summary")
    report.append(f"- Reported EBIT: {fmt_number(income_bridge.get('reported_ebit'))}")
    report.append(f"- Normalized EBIT: {fmt_number(income_bridge.get('normalized_ebit'))}")
    report.append(f"- QoE EBIT Remove / Add-back / Net: {fmt_number(qoe.get('ebit_remove'))} / {fmt_number(qoe.get('ebit_add_back'))} / {fmt_number(qoe.get('ebit_adjustment'))}")
    report.append(f"- Normalized Net Income: {fmt_number(income_bridge.get('normalized_net_income'))}")
    report.append(f"- QoE Net Income Remove / Add-back / Net: {fmt_number(qoe.get('net_income_remove'))} / {fmt_number(qoe.get('net_income_add_back'))} / {fmt_number(qoe.get('net_income_adjustment'))}")
    report.append(f"- Owner Earnings: {fmt_number(income_bridge.get('owner_earnings'))}")
    if qoe.get("operating_cash_flow") is not None:
        report.append(f"- Operating Cash Flow: {fmt_number(qoe.get('operating_cash_flow'))}")
        report.append(f"- Cash Conversion (OCF / Normalized NI): {fmt_number(qoe.get('cash_conversion'))}")
    report.append(f"- Bridge Cash: {fmt_number(capital_bridge.get('bridge_cash'))}")
    report.append(f"- Bridge Debt: {fmt_number(capital_bridge.get('bridge_debt'))}")
    report.append(f"- Normalized Net Debt: {fmt_number(capital_bridge.get('normalized_net_debt'))}")
    report.append(f"- Basic Shares: {fmt_number(shares_bridge.get('basic_shares'))}")
    report.append(f"- Diluted Shares: {fmt_number(shares_bridge.get('bridge_diluted_shares'))}")
    report.append("")

    report.append("## 3. DCF Summary")
    report.append(f"- WACC: {fmt_percent(dcf.get('wacc'))}")
    report.append(f"- Terminal Growth: {fmt_percent(dcf.get('terminal_growth'))}")
    report.append(f"- Enterprise Value: {fmt_number(dcf.get('enterprise_value'))}")
    report.append(f"- Equity Value: {fmt_number(dcf_equity)}")
    report.append(f"- Terminal Value Share: {fmt_percent(dcf.get('terminal_share'))}")
    report.append(f"- Implied Terminal EV/EBITDA: {fmt_number(dcf.get('implied_terminal_ev_ebitda'))}")
    if cost_of_capital:
        report.append(f"- Cost of Equity: {fmt_percent(cost_of_capital.get('cost_of_equity'))}")
        report.append(f"- Cost of Debt: {fmt_percent(cost_of_capital.get('cost_of_debt'))}")
        report.append(f"- Risk-free Rate: {fmt_percent(cost_of_capital.get('risk_free_rate'))}")
        report.append(f"- Equity Risk Premium: {fmt_percent(cost_of_capital.get('equity_risk_premium'))}")
        report.append(f"- Beta: {fmt_number(cost_of_capital.get('beta'))}")
        report.append(f"- Target Debt Weight: {fmt_percent(cost_of_capital.get('target_debt_weight'))}")
    if assumption_notes.get("capex_pct_revenue") is not None:
        report.append(f"- Derived Capex / Revenue: {fmt_percent(assumption_notes.get('capex_pct_revenue'))}")
    if assumption_notes.get("nwc_pct_revenue") is not None:
        report.append(f"- Derived NWC / Revenue: {fmt_percent(assumption_notes.get('nwc_pct_revenue'))}")
    report.append("")

    report.append("## 4. Comps Summary")
    if comps.get("items"):
        report.append("| Multiple | Metric | Median Multiple | Equity Median |")
        report.append("|---|---|---|---|")
        for item in comps["items"]:
            report.append(
                f"| {item['multiple']} | {item['metric']} | {fmt_number(item['median'])} | {fmt_number(item['equity_median'])} |"
            )
    else:
        report.append("- No comps valuation computed.")
    report.append("")

    report.append("## 5. Industry Model")
    if industry_output:
        report.append(f"- Type: {industry_output.get('type')}")
        report.append(f"- Value Type: {industry_output.get('value_type')}")
        report.append(f"- Value: {fmt_number(industry_output.get('value'))}")
        details = industry_output.get("details", {})
        if industry_output.get("type") == "financials":
            roe_series = details.get("roe_series") or []
            growth_series = details.get("growth_series") or []
            report.append(f"- Method: {details.get('method')}")
            report.append(f"- Book Value: {fmt_number(details.get('book_value'))}")
            report.append(f"- ROE (Yr1): {fmt_percent(roe_series[0]) if roe_series else 'N/A'}")
            report.append(f"- ROE (Yr{len(roe_series)}): {fmt_percent(roe_series[-1]) if roe_series else 'N/A'}")
            report.append(f"- Cost of Equity: {fmt_percent(details.get('cost_of_equity'))}")
            report.append(f"- Growth (Yr1): {fmt_percent(growth_series[0]) if growth_series else 'N/A'}")
            report.append(f"- Residual Income Value: {fmt_number(details.get('residual_income_value'))}")
            report.append(f"- P/B Median: {fmt_number(details.get('pb_median'))}")
            report.append(f"- P/B Equity: {fmt_number(details.get('pb_equity'))}")
        report.append("")
    else:
        report.append("- No industry model computed.")
        report.append("")

    report.append("## 6. Scenarios (DCF)")
    if scenarios:
        report.append("| Scenario | Enterprise Value | Equity Value |")
        report.append("|---|---|---|")
        for name, result in scenarios.items():
            if not isinstance(result, dict):
                continue
            report.append(
                f"| {name} | {fmt_number(result.get('enterprise_value'))} | {fmt_number(result.get('equity_value'))} |"
            )
    else:
        report.append("- No scenario outputs generated.")
    report.append("")

    report.append("## 7. EV to Equity Bridge")
    report.append("| Item | Value |")
    report.append("|---|---|")
    for key, value in bridge.items():
        report.append(f"| {key} | {fmt_number(value)} |")
    report.append("")

    report.append("## 8. Model Weights")
    report.append(f"- DCF Weight: {fmt_percent(weights.get('dcf'))}")
    report.append(f"- Comps Weight: {fmt_percent(weights.get('comps'))}")
    if "industry" in weights:
        report.append(f"- Industry Weight: {fmt_percent(weights.get('industry'))}")
    report.append("")

    report.append("## 9. QA Notes")
    if issues.errors:
        report.append("### Errors")
        for msg in issues.errors:
            report.append(f"- {msg}")
    if issues.warnings:
        report.append("### Warnings")
        for msg in issues.warnings:
            report.append(f"- {msg}")
    if issues.info:
        report.append("### Info")
        for msg in issues.info:
            report.append(f"- {msg}")
    if not issues.errors and not issues.warnings and not issues.info:
        report.append("- No issues flagged.")

    return "\n".join(report)


def main() -> int:
    parser = argparse.ArgumentParser(description="Auto valuation engine")
    parser.add_argument("--input", required=True, help="Path to input JSON file")
    parser.add_argument("--outdir", default=None, help="Output directory")
    args = parser.parse_args()

    input_path = Path(args.input).resolve()
    if not input_path.exists():
        raise FileNotFoundError(f"Input file not found: {input_path}")

    output_dir = Path(args.outdir).resolve() if args.outdir else input_path.parent / "outputs"
    output_dir.mkdir(parents=True, exist_ok=True)

    data = load_input(input_path)
    issues = Issues(errors=[], warnings=[], info=[])

    meta = data.get("meta", {})
    basis = data.get("basis", "LTM")
    currency = meta.get("currency", "USD")
    unit_scale = meta.get("unit_scale", "millions")

    financials = data.get("financials", {})
    balance_sheet = data.get("balance_sheet", {})
    shares = data.get("shares", {})
    assumptions = data.get("assumptions", {})
    adjustments = data.get("adjustments", {})
    comps = data.get("comps", {})
    scenarios = data.get("scenarios", {})
    market = data.get("market", {})

    normalized_inputs = normalize_inputs(financials, balance_sheet, shares, adjustments, issues)
    model_financials = normalized_inputs["financials"]
    model_balance_sheet = normalized_inputs["balance_sheet"]
    model_shares = normalized_inputs["shares"]

    assumptions, assumption_notes = apply_assumption_engine(
        meta=meta,
        financials=model_financials,
        balance_sheet=model_balance_sheet,
        shares=model_shares,
        market=market,
        assumptions=assumptions,
        issues=issues,
    )

    raw_weights = data.get("model_weights") or {}
    ind_model_input = data.get("industry_model") or {}
    dcf_excluded = bool(raw_weights and "dcf" not in raw_weights and ind_model_input)

    dcf_issues = Issues() if dcf_excluded else issues
    dcf = calc_dcf(model_financials, model_balance_sheet, assumptions, dcf_issues)
    comps_output = calc_comps(model_financials, model_balance_sheet, comps, model_shares, issues)
    scenario_output = calc_scenarios(assumptions, model_financials, model_balance_sheet, scenarios, dcf_issues)
    industry_output = calc_industry_model(ind_model_input, issues)

    run_additional_qc(
        dcf if not dcf_excluded else {},
        comps,
        scenario_output if not dcf_excluded else {},
        normalized_inputs,
        model_shares,
        issues,
        is_financial=bool((ind_model_input or {}).get("type") == "financials"),
    )

    industry_equity = None
    if industry_output and industry_output.get("value") is not None:
        if industry_output.get("value_type") == "enterprise":
            industry_equity = ev_to_equity(industry_output["value"], model_balance_sheet)
        else:
            industry_equity = industry_output["value"]

    comps_equity = (comps_output.get("summary") or {}).get("equity_median")
    model_weights = normalize_weights(
        data.get("model_weights", {}),
        {
            "dcf": dcf.get("equity_value"),
            "comps": comps_equity,
            "industry": industry_equity,
        },
        issues,
    )
    weighted_equity = compute_weighted_value(
        model_weights,
        {
            "dcf": dcf.get("equity_value"),
            "comps": comps_equity,
            "industry": industry_equity,
        },
    )

    check_comps_markets(comps, market.get("listing_market") if isinstance(market, dict) else None, issues)
    market_outputs = compute_market_outputs(meta, model_shares, market, weighted_equity, issues)

    basic_shares = safe_float(model_shares.get("basic"))
    diluted_shares = safe_float(model_shares.get("diluted"))
    bridge = {
        "Enterprise Value": dcf.get("enterprise_value"),
        "Cash": safe_float(model_balance_sheet.get("cash")),
        "Non-operating Assets": safe_float(model_balance_sheet.get("non_operating_assets")),
        "Debt": _neg_clean(model_balance_sheet.get("debt")),
        "Preferred": _neg_clean(model_balance_sheet.get("preferred")),
        "Minority Interest": _neg_clean(model_balance_sheet.get("minority_interest")),
        "Equity Value": dcf.get("equity_value"),
        "Basic Shares": basic_shares,
        "Diluted Shares": diluted_shares,
        "DCF Value / Basic Share": safe_ratio(safe_float(dcf.get("equity_value")), basic_shares) if basic_shares else None,
        "DCF Value / Diluted Share": safe_ratio(safe_float(dcf.get("equity_value")), diluted_shares) if diluted_shares else None,
    }

    if _is_st_company(meta, market):
        issues.add_warning("Target carries ST/*ST risk warning; standalone valuation assumes going-concern and must be gated by Forensics.")
    mid_cycle_guardrail = None
    qc_status = _apply_final_qc_guards(
        issues=issues,
        basis=basis,
        model_financials=model_financials,
        model_balance_sheet=model_balance_sheet,
        market_outputs=market_outputs,
        dcf=dcf,
        meta=meta,
        market=market,
    )
    summary = {
        "meta": meta,
        "basis": basis,
        "currency": currency,
        "unit_scale": unit_scale,
        "market": market,
        "normalized_inputs": normalized_inputs,
        "assumptions_applied": assumptions,
        "assumption_notes": assumption_notes,
        "dcf": dcf,
        "comps": comps_output,
        "scenarios": scenario_output,
        "industry_model": industry_output,
        "industry_equity_value": industry_equity,
        "bridge": bridge,
        "weights": model_weights,
        "market_outputs": market_outputs,
        "mid_cycle_guardrail": mid_cycle_guardrail,
        "qc_status": qc_status,
        "issues": {
            "errors": issues.errors,
            "warnings": issues.warnings,
            "info": issues.info,
        },
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }

    report = build_report(
        meta=meta,
        basis=basis,
        dcf=dcf,
        comps=comps_output,
        scenarios=scenario_output,
        industry_output=industry_output,
        industry_equity=industry_equity,
        bridge=bridge,
        weights=model_weights,
        market_outputs=market_outputs,
        normalized_inputs=normalized_inputs,
        assumption_notes=assumption_notes,
        qc_status=qc_status,
        issues=issues,
        currency=currency,
        unit_scale=unit_scale,
    )

    json_path = output_dir / "valuation_summary.json"
    md_path = output_dir / "valuation_report.md"

    atomic_write_json(json_path, summary)
    atomic_write_text(md_path, report)

    print(f"Wrote: {json_path}")
    print(f"Wrote: {md_path}")
    print(f"Status: {qc_status}")
    return 1 if qc_status == "FAIL" else 0




def _has_limited_history(data: Dict[str, Any]) -> bool:
    """Return True when historical financial periods (<3 annuals) or longitudinal valuation history are missing."""
    hist_records = data.get("historical")
    if isinstance(hist_records, list) and len(hist_records) < 3:
        return True
    hist_val = data.get("historical_valuation")
    if not isinstance(hist_val, dict) or not hist_val:
        return True
    for k in ("pe_ttm", "pb", "ev_ebitda"):
        metric = hist_val.get(k)
        if isinstance(metric, dict) and (metric.get("percentile") is not None or metric.get("p50") is not None):
            return False
    return True


def _apply_limited_history_growth_cap(
    assumptions: Dict[str, Any],
    scenarios: Dict[str, Any],
    assumption_notes: Dict[str, Any],
    issues: Issues,
    cap: float = 0.12,
) -> Dict[str, Any]:
    """Cap aggressive base revenue_growth (<=12%) when historical track record is missing/short, preserving scenario spread."""
    raw_g = assumptions.get("revenue_growth")
    if raw_g is None:
        return scenarios

    updated_scenarios = copy.deepcopy(sanitize_json_value(scenarios or {}))
    if isinstance(raw_g, list):
        if not raw_g:
            return updated_scenarios
        orig_g = [safe_float(x) for x in raw_g]
        if max(orig_g) <= cap:
            return updated_scenarios
        g0 = orig_g[0]
        if g0 > cap and g0 > 0:
            scale = cap / g0
            capped_g = [round(min(cap, x * scale), 4) for x in orig_g]
        else:
            capped_g = [round(min(cap, x), 4) for x in orig_g]
        assumptions["revenue_growth"] = capped_g
        deltas = [c - o for c, o in zip(capped_g, orig_g, strict=True)]
        for sk in ("upside", "downside"):
            sc = updated_scenarios.get(sk)
            if not isinstance(sc, dict):
                continue
            target_dict = sc["assumptions"] if (isinstance(sc.get("assumptions"), dict) and len(sc) == 1) else sc
            sc_g = target_dict.get("revenue_growth")
            if isinstance(sc_g, list) and len(sc_g) == len(deltas):
                target_dict["revenue_growth"] = [round(safe_float(v) + d, 4) for v, d in zip(sc_g, deltas, strict=True)]
        assumption_notes["limited_history_growth_cap"] = {"original": orig_g, "capped": capped_g}
        issues.add_info(f"Limited/missing historical data: capped aggressive base revenue_growth at {cap * 100:.1f}%.")
    else:
        g_val = safe_float(raw_g)
        if g_val > cap:
            assumptions["revenue_growth"] = cap
            assumption_notes["limited_history_growth_cap"] = {"original": g_val, "capped": cap}
            issues.add_info(f"Limited/missing historical data: capped aggressive base revenue_growth at {cap * 100:.1f}%.")
    return updated_scenarios



def _apply_final_qc_guards(
    issues: Any,
    basis: Any,
    model_financials: Dict[str, Any],
    model_balance_sheet: Dict[str, Any],
    market_outputs: Dict[str, Any],
    dcf: Optional[Dict[str, Any]] = None,
    meta: Optional[Dict[str, Any]] = None,
    market: Optional[Dict[str, Any]] = None,
) -> str:
    """Enforce hard QC FAIL gates and synchronize market_outputs.valuation_aligned with qc_status."""
    _core_rev = safe_float(model_financials.get("revenue"))
    _core_ni = safe_float(model_financials.get("net_income"))
    _core_eq = first_finite(
        model_balance_sheet.get("total_equity"),
        model_balance_sheet.get("shareholders_equity"),
        model_balance_sheet.get("book_value"),
        default=0.0,
    ) or 0.0
    _rev_defaulted = any("defaulting revenue to 1." in str(w) for w in (issues.warnings or []))
    if (
        str(basis or "").strip().upper() == "MISSING"
        or _rev_defaulted
        or (_core_rev <= 0 and _core_ni == 0 and _core_eq <= 0)
    ):
        issues.add_error(
            "MISSING_FINANCIAL_STATEMENTS: Core financial statements (revenue/net_income/equity) are missing; "
            "valuation output is not actionable."
        )

    # Stale financial statements gate: >2 fiscal years old -> FAIL; 2 fiscal years old -> WARNING
    _basis_str = str(basis or "").strip()
    _yr_match = re.search(r"(?:FY|LTM\s*\(|YTD\s*\()(\d{4})", _basis_str)
    if _yr_match:
        _basis_yr = int(_yr_match.group(1))
        _ref_date_raw = (
            (meta.get("as_of_date") or meta.get("valuation_date"))
            if isinstance(meta, dict)
            else None
        ) or (market.get("price_date") if isinstance(market, dict) else None)
        _ref_yr_match = re.match(r"^(\d{4})", str(_ref_date_raw or "").strip())
        _cur_yr = int(_ref_yr_match.group(1)) if _ref_yr_match else shanghai_today().year
        if _basis_yr <= _cur_yr - 3:
            issues.add_error(
                f"STALE_FINANCIAL_STATEMENTS: Latest financial basis ({_basis_str}) is {_cur_yr - _basis_yr} years old; "
                "valuation is stale and not actionable."
            )
        elif _basis_yr == _cur_yr - 2:
            issues.add_warning(
                f"STALE_FINANCIAL_STATEMENTS: Latest financial basis ({_basis_str}) lags current year by 2 fiscal years; "
                "verify recent filings."
            )

    # High minority-interest JV consolidation distortion check (e.g. BAIC 01958 consolidating Beijing Benz)
    _mi = safe_float(model_balance_sheet.get("minority_interest"))
    _ebit = safe_float(model_financials.get("ebit"))
    if (
        _mi > 0
        and _core_eq > 0
        and (_mi / (_core_eq + _mi)) >= 0.22
        and _ebit > 0
        and _core_ni > 0
        and (_core_ni / _ebit) < 0.15
    ):
        issues.add_warning(
            "HIGH_MINORITY_INTEREST_DISTORTION: Minority interest exceeds 22% of total equity while parent net income "
            "is <15% of consolidated EBIT; consolidated FCFF likely overstates parent-attributable value."
        )

    # Extreme upside hard FAIL gate (>+500% indicates reverse-split, share-count, currency, or JV distortion)
    _upside = market_outputs.get("upside") if isinstance(market_outputs, dict) else None
    if _upside is not None and safe_float(_upside) > 5.0:
        issues.add_error(
            f"EXTREME_UPSIDE_DATA_ANOMALY: Implied upside ({fmt_percent(safe_float(_upside))}) exceeds +500%; "
            "likely reverse-split, share-count, currency, or minority-interest distortion."
        )

    # Non-positive target price gate (checks BOTH raw and 2-decimal rounded target_price)
    _final_tp = market_outputs.get("target_price") if isinstance(market_outputs, dict) else None
    if _final_tp is not None and (safe_float(_final_tp) <= 0 or round(safe_float(_final_tp), 2) <= 0):
        issues.add_error(
            f"NON_POSITIVE_TARGET_PRICE: Computed target_price ({_final_tp}) is non-positive; "
            "check missing financials, distress, or unit scale."
        )

    # Ensure terminal_share outside [0%, 100%] also marks terminal_share_elevated
    if isinstance(dcf, dict) and isinstance(market_outputs, dict):
        _ts = dcf.get("terminal_share")
        if _ts is not None and (safe_float(_ts) > 1.0 or safe_float(_ts) < 0.0):
            market_outputs["terminal_share_elevated"] = True

    qc_status = determine_qc_status(issues)
    # Invariant: FAIL QC can NEVER claim valuation_aligned=True
    if qc_status == "FAIL" and isinstance(market_outputs, dict):
        market_outputs["actionable"] = False
        market_outputs["prudent_target_price"] = None
        market_outputs["prudent_upside"] = None
        market_outputs["valuation_aligned"] = False
        _reason = str(market_outputs.get("valuation_aligned_reason") or "")
        if not _reason or "agree" in _reason.lower():
            market_outputs["valuation_aligned_reason"] = (
                "Valuation failed QC checks; target price is not actionable."
            )
    elif isinstance(market_outputs, dict):
        market_outputs.setdefault("actionable", True)
    return qc_status

def run_valuation(
    data: Dict[str, Any],
    outdir: Optional[Path] = None,
    generate_charts: bool = True,
    archive_cases_root: Optional[Path] = None,
) -> Tuple[Dict[str, Any], str]:
    """
    Unified high-level valuation pipeline:
    1. Core normalization, assumption engine, DCF, Comps, Industry Model, Scenarios, Market Outputs, QC
    2. Reverse DCF (implied revenue CAGR & implied WACC)
    3. 2D Sensitivity Matrices (WACC x g, Revenue Growth x EBIT Margin)
    4. Historical Valuation Percentile Anchor & cross-check
    5. Optional Football Field & Sensitivity Heatmap PNG charts + Markdown report + Case Archiving
    """
    from equity_valuation_risk.valuation.core.analytics import (
        apply_target_vs_historical_cross_check,
        calc_historical_valuation_anchor,
        calc_reverse_dcf,
        calc_sensitivity_matrices,
    )
    from equity_valuation_risk.valuation.core.model_router import (
        apply_historical_sanity_guardrail,
        compute_mid_cycle_normalized_target,
        resolve_valuation_route,
    )
    from equity_valuation_risk.valuation.reporting.charts import (
        generate_football_field_chart,
        generate_sensitivity_heatmap,
    )
    from equity_valuation_risk.valuation.reporting.markdown_report import render_analytics_markdown
    from equity_valuation_risk.valuation.reporting.snapshot import archive_case

    issues = Issues()
    meta = data.get("meta", {})
    basis = data.get("basis", "LTM")
    currency = meta.get("currency", "USD")
    unit_scale = meta.get("unit_scale", "millions")

    financials = data.get("financials", {})
    balance_sheet = data.get("balance_sheet", {})
    shares = data.get("shares", {})
    assumptions = data.get("assumptions", {})
    adjustments = data.get("adjustments", {})
    comps = data.get("comps", {})
    scenarios = data.get("scenarios", {})
    market = data.get("market", {})

    normalized_inputs = normalize_inputs(financials, balance_sheet, shares, adjustments, issues)
    model_financials = normalized_inputs["financials"]
    model_balance_sheet = normalized_inputs["balance_sheet"]
    model_shares = normalized_inputs["shares"]

    assumptions, assumption_notes = apply_assumption_engine(
        meta=meta,
        financials=model_financials,
        balance_sheet=model_balance_sheet,
        shares=model_shares,
        market=market,
        assumptions=assumptions,
        issues=issues,
    )

    if _has_limited_history(data):
        scenarios = _apply_limited_history_growth_cap(assumptions, scenarios, assumption_notes, issues)

    # Forward guidance override: prevent stale historical CAGR from overriding explicit downward guidance (>5pct lower)
    fg_raw = assumptions.get("forward_guidance_revenue_growth")
    if fg_raw is not None:
        fg_val = safe_float(fg_raw)
        rg_raw = assumptions.get("revenue_growth")
        if isinstance(rg_raw, (int, float)) and not isinstance(rg_raw, bool):
            rg_list: Optional[List[Any]] = [float(rg_raw)] * max(1, safe_int(assumptions.get("projection_years"), 5))
        elif isinstance(rg_raw, list):
            rg_list = rg_raw
        else:
            rg_list = None
        if rg_list and safe_float(rg_list[0]) > fg_val + 0.05:
            orig_y1 = safe_float(rg_list[0])
            updated_rg = [safe_float(x) for x in rg_list]
            updated_rg[0] = round(fg_val, 4)
            if len(updated_rg) > 1 and updated_rg[1] > fg_val + 0.05:
                updated_rg[1] = round(0.5 * fg_val + 0.5 * updated_rg[1], 4)
            assumptions["revenue_growth"] = updated_rg
            assumption_notes["forward_guidance_override"] = (
                f"Year-1 revenue growth overridden from {orig_y1 * 100:.1f}% to {fg_val * 100:.1f}% "
                "based on explicit forward guidance (>5pct below historical base)."
            )
            issues.add_info(
                f"FORWARD_GUIDANCE_OVERRIDE: Phase-1 revenue growth adjusted from {orig_y1 * 100:.1f}% "
                f"to {fg_val * 100:.1f}% to align with management/consensus forward guidance."
            )

    raw_weights = data.get("model_weights") or {}
    ind_model_input = data.get("industry_model") or {}
    dcf_excluded = bool(raw_weights and "dcf" not in raw_weights and ind_model_input)

    dcf_issues = Issues() if dcf_excluded else issues
    dcf = calc_dcf(model_financials, model_balance_sheet, assumptions, dcf_issues)
    comps_output = calc_comps(model_financials, model_balance_sheet, comps, model_shares, issues)
    scenario_output = calc_scenarios(assumptions, model_financials, model_balance_sheet, scenarios, dcf_issues)
    industry_output = calc_industry_model(ind_model_input, issues)

    run_additional_qc(
        dcf if not dcf_excluded else {},
        comps,
        scenario_output if not dcf_excluded else {},
        normalized_inputs,
        model_shares,
        issues,
        is_financial=bool((ind_model_input or {}).get("type") == "financials"),
    )

    industry_equity = None
    if industry_output and industry_output.get("value") is not None:
        if industry_output.get("value_type") == "enterprise":
            industry_equity = ev_to_equity(industry_output["value"], model_balance_sheet)
        else:
            industry_equity = industry_output["value"]

    basic_shares = safe_float(model_shares.get("basic"))
    diluted_shares = safe_float(model_shares.get("diluted"))
    current_price = market.get("current_price") if isinstance(market, dict) else None
    dcf_equity_raw = dcf.get("equity_value")
    dcf_target_px = safe_ratio(safe_float(dcf_equity_raw), diluted_shares) if (diluted_shares and dcf_equity_raw is not None) else None

    is_financials_model = bool(industry_output and industry_output.get("type") == "financials")
    raw_mw = data.get("model_weights")
    dcf_disabled_by_weights = isinstance(raw_mw, dict) and bool(raw_mw) and ("dcf" not in raw_mw)
    dcf_px_for_cross_check = None if (is_financials_model or dcf_disabled_by_weights) else dcf_target_px

    # Compute historical anchor BEFORE blended target so non-positive DCF can degrade cleanly to Comps + Historical P50
    historical_anchor = calc_historical_valuation_anchor(
        data, model_financials, model_balance_sheet, diluted_shares, dcf_target_price=dcf_px_for_cross_check
    )
    if historical_anchor.get("cross_check_warning"):
        issues.warnings.append(historical_anchor["cross_check_warning"])

    from equity_valuation_risk.common.numerics import finite_float as _ff_blend

    hist_mid_px = _ff_blend((historical_anchor.get("composite_price_range") or {}).get("mid_p50"))
    hist_equity = (hist_mid_px * diluted_shares) if (hist_mid_px is not None and hist_mid_px > 0 and diluted_shares > 0) else None
    comps_equity = _ff_blend((comps_output.get("summary") or {}).get("equity_median"))
    _dcf_eq_fin = _ff_blend(dcf_equity_raw)
    _ind_eq_fin = _ff_blend(industry_equity)

    # Fix 1 (v4): Equity limited liability — NEVER blend a negative/non-finite DCF equity value with positive anchors
    dcf_is_non_positive = (_dcf_eq_fin is not None and _dcf_eq_fin <= 0.0) or (dcf_equity_raw is not None and _dcf_eq_fin is None)
    pos_comps = comps_equity if (comps_equity is not None and comps_equity > 0.0) else None
    pos_industry = _ind_eq_fin if (_ind_eq_fin is not None and _ind_eq_fin > 0.0) else None
    pos_hist = hist_equity if (hist_equity is not None and math.isfinite(hist_equity) and hist_equity > 0.0) else None

    if dcf_is_non_positive and (pos_industry is not None or pos_comps is not None or pos_hist is not None):
        issues.add_warning("DCF equity value non-positive; excluded from blended target.")
        # Downgrade DCF-only negative EV/equity errors to warnings when valid positive fallback anchors take over
        downgraded = []
        remaining_errors = []
        for err in issues.errors:
            if ("DCF Equity Value is negative" in err) or ("DCF Enterprise Value is non-positive" in err) or ("Terminal FCF is non-positive" in err):
                downgraded.append(err)
            else:
                remaining_errors.append(err)
        issues.errors = remaining_errors
        for msg in downgraded:
            if msg not in issues.warnings:
                issues.warnings.append(msg)

        if pos_industry is not None:
            model_weights = normalize_weights(
                data.get("model_weights", {}),
                {"dcf": None, "comps": pos_comps, "industry": pos_industry},
                issues,
            )
            weighted_equity = compute_weighted_value(
                model_weights,
                {"dcf": None, "comps": pos_comps, "industry": pos_industry},
            )
        elif pos_comps is not None and pos_hist is not None:
            ni_check = safe_float(model_financials.get("net_income"))
            comps_items_list = comps_output.get("items") or []
            is_pb_only_comps = bool(comps_items_list) and all(
                str(it.get("multiple", "")).lower() == "pb" for it in comps_items_list
            )
            bs_bv = safe_float(model_balance_sheet.get("book_value"))
            bs_net_debt = safe_float(model_balance_sheet.get("debt")) - safe_float(model_balance_sheet.get("cash"))
            is_heavy_leverage_distress = bool(bs_bv > 0.0 and bs_net_debt > bs_bv and pos_comps > 2.0 * pos_hist)
            if (ni_check <= 0.0 and is_pb_only_comps) or is_heavy_leverage_distress:
                model_weights = {"comps": 0.25, "historical": 0.75}
                weighted_equity = 0.25 * pos_comps + 0.75 * pos_hist
                reason = "Loss-making PB-only" if (ni_check <= 0.0 and is_pb_only_comps) else "Heavy-leverage negative-DCF"
                issues.add_warning(f"{reason} fallback: shifted blend weights to 25% Comps / 75% Historical.")
            else:
                model_weights = {"comps": 0.6, "historical": 0.4}
                weighted_equity = 0.6 * pos_comps + 0.4 * pos_hist
        elif pos_comps is not None:
            model_weights = {"comps": 1.0}
            weighted_equity = pos_comps
        else:
            model_weights = {"historical": 1.0}
            weighted_equity = pos_hist
    else:
        effective_comps_equity = comps_equity
        if (
            not dcf_excluded
            and dcf_equity_raw is not None
            and float(dcf_equity_raw) > 0.0
            and comps_equity is not None
            and float(comps_equity) > 0.0
        ):
            dcf_eq_pos = float(dcf_equity_raw)
            raw_comps_pos = float(comps_equity)
            comps_items_list = comps_output.get("items") or []
            if len(comps_items_list) == 1:
                if raw_comps_pos > 2.0 * dcf_eq_pos:
                    effective_comps_equity = 2.0 * dcf_eq_pos
                    if isinstance(comps_output.get("summary"), dict):
                        comps_output["summary"]["effective_equity_median"] = effective_comps_equity
                        comps_output["summary"]["single_multiple_capped"] = True
                    issues.add_info(
                        f"Single-multiple Comps ({comps_items_list[0].get('multiple')}) capped at 2.0x DCF equity "
                        f"({fmt_number(effective_comps_equity)} vs raw {fmt_number(raw_comps_pos)})."
                    )
                elif raw_comps_pos < 0.5 * dcf_eq_pos:
                    effective_comps_equity = 0.5 * dcf_eq_pos
                    if isinstance(comps_output.get("summary"), dict):
                        comps_output["summary"]["effective_equity_median"] = effective_comps_equity
                        comps_output["summary"]["single_multiple_capped"] = True
                    issues.add_info(
                        f"Single-multiple Comps ({comps_items_list[0].get('multiple')}) floored at 0.5x DCF equity "
                        f"({fmt_number(effective_comps_equity)} vs raw {fmt_number(raw_comps_pos)})."
                    )
            elif len(comps_items_list) >= 2 and any(
                (_v := _opt_finite_float(_it.get("equity_median"))) is not None and _v > 2.5 * dcf_eq_pos
                for _it in comps_items_list
            ):
                capped_vals: List[float] = []
                outlier_names: List[str] = []
                cap_bound = 2.0 * dcf_eq_pos
                for _it in comps_items_list:
                    _eq_f = _opt_finite_float(_it.get("equity_median"))
                    if _eq_f is None:
                        continue
                    if _eq_f > 2.5 * dcf_eq_pos:
                        capped_vals.append(cap_bound)
                        outlier_names.append(str(_it.get("multiple") or "multiple").upper())
                    elif _eq_f > 0.0:
                        capped_vals.append(_eq_f)
                if outlier_names and capped_vals:
                    effective_comps_equity = sum(capped_vals) / len(capped_vals)
                    if isinstance(comps_output.get("summary"), dict):
                        comps_output["summary"]["effective_equity_median"] = effective_comps_equity
                        comps_output["summary"]["outlier_multiple_capped"] = True
                    issues.add_warning(
                        f"COMPS_OUTLIER_CAPPED: Comps multiple(s) {', '.join(outlier_names)} exceeded 2.5x DCF equity; "
                        f"capped outlier(s) at 2.0x DCF ({fmt_number(effective_comps_equity)} vs raw {fmt_number(raw_comps_pos)})."
                    )
        model_weights = normalize_weights(
            data.get("model_weights", {}),
            {"dcf": dcf_equity_raw, "comps": effective_comps_equity, "industry": industry_equity},
            issues,
        )
        weighted_equity = compute_weighted_value(
            model_weights,
            {"dcf": dcf_equity_raw, "comps": effective_comps_equity, "industry": industry_equity},
        )

    # Fix 3 (v4): Negative-equity scenarios limited-liability handling (prevent downside > base inversion on loss-making firms)
    if dcf_is_non_positive and isinstance(scenario_output, dict):
        for sk in ("downside", "base", "upside"):
            if sk in scenario_output and isinstance(scenario_output[sk], dict):
                raw_eq = scenario_output[sk].get("equity_value")
                scenario_output[sk]["raw_equity_value"] = raw_eq
                scenario_output[sk]["equity_value"] = max(0.0, safe_float(raw_eq)) if raw_eq is not None else 0.0

    # Fix v8: Insolvent (negative book value) loss-making firms with no comps/historical/industry anchor must not emit positive DCF targets
    raw_bv_val = model_balance_sheet.get("book_value")
    if (
        raw_bv_val is not None
        and safe_float(raw_bv_val) <= 0.0
        and pos_comps is None
        and pos_hist is None
        and pos_industry is None
        and (safe_float(model_financials.get("net_income")) <= 0.0 or safe_float(model_financials.get("ebit")) <= 0.0)
    ):
        weighted_equity = 0.0
        issues.add_error("Insolvent balance sheet (negative book value) with operating loss; equity value floored to 0.")

    # Fix v9: ST loss-making distressed cap when DCF <= 0 (prevents penny-ST historical PB value traps)
    is_st_target = _is_st_company(meta, market)
    if (
        is_st_target
        and dcf_is_non_positive
        and (safe_float(model_financials.get("net_income")) <= 0.0 or safe_float(model_financials.get("ebit")) <= 0.0)
        and current_price is not None
        and float(current_price) > 0.0
        and diluted_shares > 0.0
        and weighted_equity is not None
    ):
        cap_mult = 0.50 if float(current_price) < 1.5 else 0.85
        max_distressed_eq = float(current_price) * diluted_shares * cap_mult
        if float(weighted_equity) > max_distressed_eq:
            weighted_equity = max_distressed_eq
            issues.add_warning("ST loss-making distressed cap applied to prevent historical PB value-trap distortion.")

    listing_market = market.get("listing_market") if isinstance(market, dict) else None
    check_comps_markets(comps, listing_market, issues)
    market_outputs = compute_market_outputs(meta, model_shares, market, weighted_equity, issues)
    primary_method, method_label = classify_valuation_method(model_weights, industry_output)
    market_outputs["primary_method"] = primary_method
    market_outputs["valuation_method_label"] = method_label
    ts_val = dcf.get("terminal_share") if isinstance(dcf, dict) else None
    market_outputs["terminal_share_elevated"] = bool(
        not dcf_excluded and ts_val is not None and float(ts_val) > 0.75
    )

    # Conservative stress-tested target price (WACC +100bp, terminal growth -50bp) for DCF-weighted valuations
    if (
        not dcf_excluded
        and not dcf_is_non_positive
        and diluted_shares > 0.0
        and isinstance(dcf, dict)
        and dcf.get("wacc") is not None
    ):
        cons_assump = dict(assumptions)
        cons_wacc = safe_float(dcf.get("wacc"), 0.09) + 0.01
        cons_tg = max(0.0, safe_float(dcf.get("terminal_growth"), 0.02) - 0.005)
        if cons_tg < cons_wacc:
            cons_assump["wacc"] = cons_wacc
            cons_assump["terminal_growth"] = cons_tg
            cons_dcf = calc_dcf(model_financials, model_balance_sheet, cons_assump, Issues())
            cons_dcf_eq = cons_dcf.get("equity_value")
            if cons_dcf_eq is not None and float(cons_dcf_eq) > 0.0:
                _eff_comps_for_cons = (comps_output.get("summary") or {}).get("effective_equity_median", comps_equity)
                cons_weighted_eq = compute_weighted_value(
                    model_weights,
                    {"dcf": float(cons_dcf_eq), "comps": _eff_comps_for_cons, "industry": industry_equity},
                )
                if cons_weighted_eq is not None and cons_weighted_eq > 0.0:
                    cons_mkt = compute_market_outputs(meta, model_shares, market, cons_weighted_eq, Issues())
                    if cons_mkt.get("target_price") is not None:
                        market_outputs["conservative_target_price"] = round(float(cons_mkt["target_price"]), 2)
                    if cons_mkt.get("upside") is not None:
                        market_outputs["conservative_upside"] = round(float(cons_mkt["upside"]), 4)
    if market_outputs.get("target_price") is None or (
        market_outputs.get("current_price") is None and listing_market in ("A", "HK", "US")
    ):
        issues.add_error("Missing current market price or computed target price; valuation incomplete.")

    # Fix v10 (1b): Method divergence check between DCF and Comps (ratio > 2.5x or sharp opposite-direction call)
    effective_comps_for_div = (comps_output.get("summary") or {}).get("effective_equity_median", comps_equity)
    if (
        not dcf_excluded
        and not dcf_is_non_positive
        and dcf_equity_raw is not None
        and float(dcf_equity_raw) > 0.0
        and comps_equity is not None
        and float(comps_equity) > 0.0
    ):
        dcf_eq_v = float(dcf_equity_raw)
        raw_comps_v = float(comps_equity)
        eff_comps_v = float(effective_comps_for_div) if effective_comps_for_div is not None and float(effective_comps_for_div) > 0.0 else raw_comps_v
        raw_div_ratio = max(dcf_eq_v, raw_comps_v) / min(dcf_eq_v, raw_comps_v)
        eff_div_ratio = max(dcf_eq_v, eff_comps_v) / min(dcf_eq_v, eff_comps_v)
        market_outputs["method_divergence_ratio"] = round(raw_div_ratio, 4)

        ratio_divergent = (raw_div_ratio > 2.0) or (eff_div_ratio > 2.0)
        direction_divergent = False
        dcf_up = None
        raw_comps_up = None
        if current_price is not None and float(current_price) > 0.0 and diluted_shares > 0.0:
            mcap = float(current_price) * diluted_shares
            dcf_up = dcf_eq_v / mcap - 1.0
            raw_comps_up = raw_comps_v / mcap - 1.0
            eff_comps_up = eff_comps_v / mcap - 1.0
            blended_up = market_outputs.get("upside")
            raw_opp = (dcf_up > 0.15 and raw_comps_up < -0.15) or (raw_comps_up > 0.15 and dcf_up < -0.15)
            eff_opp = (dcf_up > 0.15 and eff_comps_up < -0.15) or (eff_comps_up > 0.15 and dcf_up < -0.15)
            if (raw_opp or eff_opp) and (raw_div_ratio > 2.0 or (blended_up is not None and abs(blended_up) > 0.05)):
                direction_divergent = True

        if ratio_divergent or direction_divergent:
            div_reasons = []
            if ratio_divergent:
                div_reasons.append(f"ratio={raw_div_ratio:.2f}x > 2.0x")
            if direction_divergent and dcf_up is not None and raw_comps_up is not None:
                div_reasons.append(f"DCF ({dcf_up * 100:+.1f}%) vs Comps ({raw_comps_up * 100:+.1f}%) disagree sharply on direction")
            issues.add_warning(
                f"METHOD_DIVERGENCE: DCF equity ({fmt_number(dcf_eq_v)}) and Comps equity ({fmt_number(raw_comps_v)}) "
                f"diverge ({'; '.join(div_reasons)})."
            )

    # v3.1.4: Resolve deterministic valuation model route (financial / cyclical / industrial)
    valuation_route = resolve_valuation_route(meta)
    valuation_route_dict = valuation_route.to_dict()
    if (
        valuation_route.primary_model == "mid_cycle_dcf"
        and market_outputs.get("upside") is not None
        and float(market_outputs["upside"]) > 0.30
    ):
        issues.add_warning(
            f"CYCLICAL_MID_CYCLE_REQUIRED: 周期品分型（{valuation_route.primary_model}），"
            "须采用中枢盈利（Mid-Cycle）与历史 PB/EV-EBITDA 锚点核验，严禁将景气顶部盈利线性外推为 DCF 目标价。"
        )

    # Fix v10 (2): Historical anchor hard cross-check against blended target_price (> 1.8x mid_p50)
    blended_tp = market_outputs.get("target_price")
    hard_hist_warn = apply_target_vs_historical_cross_check(historical_anchor, blended_tp)
    if hard_hist_warn:
        issues.add_warning(hard_hist_warn)

    # v3.1.4 / v3.1.10: Wire P90 historical sanity guardrail to compute prudent_target_price
    # Support both canonical lowercase anchor keys (pe_ttm, pb, ps_ttm, ev_ebitda) and uppercase aliases
    historical_sanity_guardrail = None
    if blended_tp is not None and current_price and isinstance(historical_anchor, dict):
        anchor_metrics = historical_anchor.get("metrics") or {}
        candidate_specs = (
            ("pe_ttm", "PE"),
            ("PE", "PE"),
            ("pb", "PB"),
            ("PB", "PB"),
            ("ev_ebitda", "EV_EBITDA"),
            ("EV_EBITDA", "EV_EBITDA"),
            ("ps_ttm", "PS"),
            ("PS", "PS"),
        )
        valid_candidates = []
        for raw_key, display_name in candidate_specs:
            m_obj = anchor_metrics.get(raw_key)
            if isinstance(m_obj, dict) and m_obj.get("p90") and m_obj.get("implied_price_p90"):
                p90_val = _opt_finite_float(m_obj.get("p90"))
                p90_px = _opt_finite_float(m_obj.get("implied_price_p90"))
                p50_val = _opt_finite_float(m_obj.get("p50"))
                if p90_val and p90_val > 0 and p90_px and p90_px > 0:
                    is_distorted_pe = display_name == "PE" and (
                        (p50_val is not None and p50_val > 50.0) or p90_val > 80.0
                    )
                    valid_candidates.append((is_distorted_pe, display_name, p50_val, p90_val, p90_px))
        if valid_candidates:
            # Prefer non-distorted multiples over extreme PE outliers
            chosen = next((c for c in valid_candidates if not c[0]), valid_candidates[0])
            _, m_name, p50_val, p90_val, p90_px = chosen
            mps = p90_px / p90_val
            historical_sanity_guardrail = apply_historical_sanity_guardrail(
                float(blended_tp),
                float(current_price),
                hist_p50=p50_val,
                hist_p90=p90_val,
                metric_per_share=mps,
                metric_name=m_name,
            )
            market_outputs["prudent_target_price"] = historical_sanity_guardrail["prudent_target_price"]
            if historical_sanity_guardrail.get("prudent_upside_pct") is not None:
                market_outputs["prudent_upside"] = round(
                    float(historical_sanity_guardrail["prudent_upside_pct"]), 4
                )
            if historical_sanity_guardrail.get("over_p90_warning") and historical_sanity_guardrail.get("warning_message"):
                issues.add_warning(f"PRUDENT_P90_CAP: {historical_sanity_guardrail['warning_message']}")

    # Fix v10 (2a): Recent IPO / limited history guard when historical_anchor.avg_percentile is None and upside > +100%
    hist_avg_pct = historical_anchor.get("avg_percentile") if isinstance(historical_anchor, dict) else None
    hist_metrics = historical_anchor.get("metrics") if isinstance(historical_anchor, dict) else None
    upside_val = market_outputs.get("upside")
    if (hist_avg_pct is None or not hist_metrics) and upside_val is not None and upside_val > 1.0:
        issues.add_warning(
            f"LIMITED_HISTORY_IPO: Implied upside ({fmt_percent(upside_val)}) exceeds +100% "
            "without a longitudinal historical valuation anchor (recent IPO or limited history)."
        )

    bridge = {
        "Enterprise Value": dcf.get("enterprise_value"),
        "Cash": safe_float(model_balance_sheet.get("cash")),
        "Non-operating Assets": safe_float(model_balance_sheet.get("non_operating_assets")),
        "Debt": _neg_clean(model_balance_sheet.get("debt")),
        "Preferred": _neg_clean(model_balance_sheet.get("preferred")),
        "Minority Interest": _neg_clean(model_balance_sheet.get("minority_interest")),
        "Equity Value": dcf_equity_raw,
        "Basic Shares": basic_shares,
        "Diluted Shares": diluted_shares,
        "DCF Value / Basic Share": safe_ratio(safe_float(dcf_equity_raw), basic_shares) if basic_shares else None,
        "DCF Value / Diluted Share": safe_ratio(safe_float(dcf_equity_raw), diluted_shares) if diluted_shares else None,
    }

    # Fix 5 (v4): Skip FCFF Reverse DCF for financials (use dedicated NOT_APPLICABLE_FINANCIALS marker)
    if is_financials_model:
        reverse_dcf = {
            "status": "NOT_APPLICABLE_FINANCIALS",
            "implied_revenue_cagr_status": "NOT_APPLICABLE_FINANCIALS",
            "current_price": current_price,
            "interpretation": "金融行业采用剩余收益与 P/B 估值模型，不适用普通企业 FCFF Reverse DCF 反推。",
        }
    else:
        reverse_dcf = calc_reverse_dcf(
            model_financials, model_balance_sheet, assumptions, diluted_shares, current_price, dcf, calc_dcf, Issues
        )
    if is_financials_model:
        sensitivity = {
            "status": "NOT_APPLICABLE_FINANCIALS",
            "wacc_vs_growth": None,
            "growth_vs_margin": None,
        }
    else:
        sensitivity = calc_sensitivity_matrices(
            model_financials, model_balance_sheet, assumptions, diluted_shares, current_price, dcf, calc_dcf, Issues
        )

    # Fix v10 (1): Valuation alignment check between blended target upside and Reverse DCF implied growth
    rdcf_status = reverse_dcf.get("status") if isinstance(reverse_dcf, dict) else None
    implied_cagr = reverse_dcf.get("implied_revenue_cagr") if isinstance(reverse_dcf, dict) else None
    implied_cagr_status = reverse_dcf.get("implied_revenue_cagr_status") if isinstance(reverse_dcf, dict) else None
    base_avg_g = reverse_dcf.get("base_avg_revenue_growth") if isinstance(reverse_dcf, dict) else None
    if upside_val is None or rdcf_status != "OK":
        val_aligned = True
        val_aligned_reason = "Reverse DCF not applicable or unavailable."
    elif upside_val > 0.0 and (
        (implied_cagr is not None and base_avg_g is not None and implied_cagr > base_avg_g + 0.05)
        or implied_cagr_status == "ABOVE_RANGE"
    ):
        val_aligned = False
        if implied_cagr is not None and base_avg_g is not None:
            val_aligned_reason = (
                f"Blended target implies {upside_val * 100:+.1f}% upside while Reverse DCF implied CAGR "
                f"({implied_cagr * 100:.1f}%) exceeds base growth ({base_avg_g * 100:.1f}%) by >5pct."
            )
        else:
            val_aligned_reason = (
                f"Blended target implies {upside_val * 100:+.1f}% upside while Reverse DCF implied CAGR exceeds +100% range."
            )
    elif upside_val < -0.10 and (
        (implied_cagr is not None and base_avg_g is not None and implied_cagr < base_avg_g - 0.05)
        or implied_cagr_status == "BELOW_RANGE"
    ):
        val_aligned = False
        if implied_cagr is not None and base_avg_g is not None:
            val_aligned_reason = (
                f"Blended target implies {upside_val * 100:+.1f}% downside while Reverse DCF implied CAGR "
                f"({implied_cagr * 100:.1f}%) is >5pct below base growth ({base_avg_g * 100:.1f}%)."
            )
        else:
            val_aligned_reason = (
                f"Blended target implies {upside_val * 100:+.1f}% downside while Reverse DCF implied CAGR is below -35% range."
            )
    elif implied_cagr is None and implied_cagr_status not in ("ABOVE_RANGE", "BELOW_RANGE"):
        _iw_status = reverse_dcf.get("implied_wacc_status") if isinstance(reverse_dcf, dict) else None
        implied_wacc_val = (
            _opt_finite_float(reverse_dcf.get("implied_wacc"))
            if (isinstance(reverse_dcf, dict) and _iw_status in (None, "OK"))
            else None
        )
        base_wacc_val = _opt_finite_float(reverse_dcf.get("base_wacc")) if isinstance(reverse_dcf, dict) else None
        if (
            implied_wacc_val is not None
            and base_wacc_val is not None
            and implied_wacc_val > 0.0
            and base_wacc_val > 0.0
        ):
            if upside_val > 0.0 and implied_wacc_val > base_wacc_val:
                val_aligned = True
                val_aligned_reason = (
                    f"Reverse DCF revenue CAGR is {implied_cagr_status or 'UNSOLVED'}; "
                    f"implied WACC ({implied_wacc_val * 100:.1f}%) exceeds base WACC ({base_wacc_val * 100:.1f}%), "
                    "directionally consistent with positive upside."
                )
            elif upside_val < -0.10 and implied_wacc_val < base_wacc_val:
                val_aligned = True
                val_aligned_reason = (
                    f"Reverse DCF revenue CAGR is {implied_cagr_status or 'UNSOLVED'}; "
                    f"implied WACC ({implied_wacc_val * 100:.1f}%) is below base WACC ({base_wacc_val * 100:.1f}%), "
                    "directionally consistent with downside."
                )
            elif -0.10 <= upside_val <= 0.0 and abs(implied_wacc_val - base_wacc_val) <= 0.015:
                val_aligned = True
                val_aligned_reason = (
                    f"Reverse DCF revenue CAGR is {implied_cagr_status or 'UNSOLVED'}; "
                    f"implied WACC ({implied_wacc_val * 100:.1f}%) is within ±1.5pct of base WACC ({base_wacc_val * 100:.1f}%), "
                    "consistent with near-fair-value band."
                )
            else:
                val_aligned = False
                val_aligned_reason = (
                    f"Reverse DCF revenue CAGR is {implied_cagr_status or 'UNSOLVED'} and implied WACC "
                    f"({implied_wacc_val * 100:.1f}% vs base {base_wacc_val * 100:.1f}%) does not confirm target direction."
                )
        else:
            val_aligned = False
            val_aligned_reason = (
                f"Reverse DCF implied revenue CAGR is {implied_cagr_status or 'UNSOLVED'} and implied WACC is unavailable; "
                "cannot verify directional alignment."
            )
    else:
        val_aligned = True
        val_aligned_reason = "Blended target upside and Reverse DCF implied growth direction agree."
    market_outputs["valuation_aligned"] = val_aligned
    market_outputs["valuation_aligned_reason"] = val_aligned_reason

    # Fix v10 / v10.3: High-Upside QC Gate
    # - Above +200% (>2.0): ALWAYS require manual review (prevents crashed/reverse-split outliers from passing cleanly).
    # - Between +150% and +200%: require all cross-check gates (valid historical anchor <P40, no METHOD_DIVERGENCE, target <= 1.8x hist P50).
    if upside_val is not None and upside_val > 2.0:
        issues.add_warning(
            f"HIGH_UPSIDE_QC_GATE: Extreme implied upside ({fmt_percent(upside_val)}) exceeds +200%; "
            "requires manual verification for distress, reverse-split, or data anomaly before passing."
        )
    elif upside_val is not None and upside_val > 1.5:
        hist_mid_p50_val = (
            (historical_anchor.get("composite_price_range") or {}).get("mid_p50")
            if isinstance(historical_anchor, dict)
            else None
        )
        valid_low_hist = hist_avg_pct is not None and float(hist_avg_pct) < 40.0
        no_method_div = not any("METHOD_DIVERGENCE" in w for w in issues.warnings)
        within_hist_cap = (
            hist_mid_p50_val is not None
            and float(hist_mid_p50_val) > 0.0
            and blended_tp is not None
            and float(blended_tp) <= 1.8 * float(hist_mid_p50_val)
        )
        if not (valid_low_hist and no_method_div and within_hist_cap):
            issues.add_warning(
                f"HIGH_UPSIDE_QC_GATE: Implied upside ({fmt_percent(upside_val)}) exceeds +150% without meeting "
                "all cross-check gates (valid historical anchor <P40, no METHOD_DIVERGENCE, and target <= 1.8x historical P50)."
            )

    if is_st_target:
        issues.add_warning("Target carries ST/*ST risk warning; standalone valuation assumes going-concern and must be gated by Forensics.")

    # v10.2 / v10.3 HK & US penny / micro-cap liquidity risk guards
    mkt_raw = (market.get("listing_market") if isinstance(market, dict) else market) or (meta.get("listing_market") if isinstance(meta, dict) else "")
    mkt_upper = str(mkt_raw or "").upper()
    cur_upper = str(currency or "").upper()
    is_hk_market = mkt_upper == "HK" or cur_upper == "HKD"
    is_us_market = mkt_upper == "US"
    cur_px = market_outputs.get("current_price")
    raw_norm_shares = normalized_inputs.get("shares")
    norm_shares: Dict[str, Any] = raw_norm_shares if isinstance(raw_norm_shares, dict) else {}
    cur_sh = norm_shares.get("diluted") or norm_shares.get("basic")
    _cur_px_opt = _opt_finite_float(cur_px)
    _cur_sh_opt = _opt_finite_float(cur_sh)
    _scale_key = str(unit_scale or "millions").strip().lower()
    _mcap_to_millions = {
        "billions": 1000.0,
        "millions": 1.0,
        "thousands": 1e-3,
        "units": 1e-6,
        "ones": 1e-6,
        "raw": 1e-6,
    }.get(_scale_key, 1.0)
    if is_hk_market and _cur_px_opt is not None and _cur_px_opt > 0:
        hk_px_f = _cur_px_opt
        hk_mcap_m = (
            (hk_px_f * _cur_sh_opt * _mcap_to_millions)
            if (_cur_sh_opt is not None and _cur_sh_opt > 0)
            else None
        )
        if hk_px_f < 1.0 or (hk_mcap_m is not None and hk_mcap_m < 500.0):
            issues.add_warning(
                f"HK_PENNY_LIQUIDITY_RISK: HK penny/micro-cap stock (price={hk_px_f:.2f} HKD"
                + (f", mcap={hk_mcap_m:.1f}M HKD" if hk_mcap_m is not None else "")
                + "); deep book-value discount may reflect liquidity or governance trap."
            )
    elif is_us_market and _cur_px_opt is not None and _cur_px_opt > 0:
        us_px_f = _cur_px_opt
        us_mcap_m = (
            (us_px_f * _cur_sh_opt * _mcap_to_millions)
            if (_cur_sh_opt is not None and _cur_sh_opt > 0)
            else None
        )
        if us_px_f < 5.0 or (us_mcap_m is not None and us_mcap_m < 300.0):
            issues.add_warning(
                f"US_PENNY_LIQUIDITY_RISK: US penny/micro-cap stock (price={us_px_f:.2f} USD"
                + (f", mcap={us_mcap_m:.1f}M USD" if us_mcap_m is not None else "")
                + "); elevated dilution, reverse-split, or delisting risk."
            )
    # v3.1.7 Hard-Fail Valuation QC Guards (distressed negative-DCF fallback, zero-revenue shell, HDR share-ratio mismatch)
    _comp_name_low = str(
        (meta.get("company_name") or meta.get("company") or meta.get("name") or "")
        if isinstance(meta, dict)
        else ""
    ).lower()
    _is_hdr_dr = any(k in _comp_name_low for k in ("预托证券", "depositary receipt", "hdr"))
    _rev_base_qc = safe_float(financials.get("revenue"))
    _cur_px_val = safe_float(cur_px, 0.0)
    _cur_sh_val = safe_float(cur_sh, 0.0)
    _cur_px_qc = _cur_px_val if _cur_px_val > 0 else None
    _mcap_m_qc = (
        (_cur_px_qc * _cur_sh_val * _mcap_to_millions)
        if (_cur_px_qc is not None and _cur_sh_val > 0)
        else None
    )
    _is_penny_micro = (_cur_px_qc is not None and _cur_px_qc < 1.0) or (_mcap_m_qc is not None and _mcap_m_qc < 50.0)
    if _is_hdr_dr and upside_val is not None and upside_val > 2.0:
        issues.add_error(
            f"HDR_SHARE_RATIO_MISMATCH: Depositary receipt / HDR implied upside ({fmt_percent(upside_val)}) exceeds +200%; "
            "likely ordinary-to-DR share ratio mismatch."
        )
    if _rev_base_qc <= 0.0 and upside_val is not None and upside_val > 1.0:
        issues.add_error(
            f"ZERO_REVENUE_DISTORTION: Non-positive base revenue ({_rev_base_qc}) with implied upside ({fmt_percent(upside_val)}) > +100%; "
            "blended valuation is unreliable."
        )
    if upside_val is not None and upside_val > 5.0 and (dcf_is_non_positive or _rev_base_qc <= 0.0 or _is_penny_micro or _is_hdr_dr):
        issues.add_error(
            f"EXTREME_UPSIDE_HARD_FAIL: Implied upside ({fmt_percent(upside_val)}) exceeds +500% alongside distress/data anomaly "
            f"(dcf_non_positive={dcf_is_non_positive}, rev_non_positive={_rev_base_qc <= 0.0}, penny_micro={_is_penny_micro}, hdr={_is_hdr_dr})."
        )
    mid_cycle_guardrail = None
    if isinstance(valuation_route_dict, dict) and valuation_route_dict.get("primary_model") == "mid_cycle_dcf":
        _hist_fin_rows = data.get("historical_financials") or data.get("fs_history") or []
        _hist_margins = []
        for _hr in _hist_fin_rows:
            if isinstance(_hr, dict):
                _hr_rev = safe_float(_hr.get("revenue"))
                _hr_op_opt = _opt_finite_float(_hr.get("ebit"))
                if _hr_op_opt is None:
                    _hr_op_opt = _opt_finite_float(_hr.get("operating_profit"))
                if _hr_op_opt is None:
                    _hr_op_opt = _opt_finite_float(_hr.get("net_income"))
                if _hr_rev > 0 and _hr_op_opt is not None:
                    _hist_margins.append(_hr_op_opt / _hr_rev)
        _cur_rev_mc = safe_float(financials.get("revenue"))
        _cur_op_mc = _opt_finite_float(financials.get("ebit"))
        if _cur_op_mc is None:
            _cur_op_mc = _opt_finite_float(financials.get("operating_profit"))
        if _cur_op_mc is None:
            _cur_op_mc = _opt_finite_float(financials.get("net_income"))
        _cur_m_mc = (_cur_op_mc / _cur_rev_mc) if (_cur_rev_mc > 0 and _cur_op_mc is not None) else None
        mid_cycle_guardrail = compute_mid_cycle_normalized_target(
            raw_target_price=market_outputs.get("raw_target_price") or market_outputs.get("target_price"),
            current_margin=_cur_m_mc,
            hist_margins=_hist_margins,
        )
        if mid_cycle_guardrail.get("peak_cycle_warning"):
            issues.add_warning(
                f"PEAK_CYCLE_EARNINGS_WARNING: Cyclical current margin ({mid_cycle_guardrail['current_margin']:.1%}) is "
                f"{mid_cycle_guardrail['peak_ratio']:.2f}x 5Y median ({mid_cycle_guardrail['median_margin']:.1%}); "
                f"mid-cycle normalized target price is {mid_cycle_guardrail['mid_cycle_target_price']:.2f}."
            )
        elif mid_cycle_guardrail.get("trough_or_loss_warning"):
            issues.add_warning(
                f"CYCLICAL_TROUGH_OR_LOSS_WARNING: Cyclical current margin ({mid_cycle_guardrail['current_margin']:.1%}) is "
                f"negative vs 5Y median ({mid_cycle_guardrail['median_margin']:.1%}); DCF may understate/distort mid-cycle earnings."
            )
    _ind_lower = str(meta.get("industry") or "").lower()
    if (
        (
            "real estate investment trusts" in _ind_lower
            or "房产基金" in _ind_lower
            or re.search(r"\breits?\b", _ind_lower) is not None
        )
        and valuation_route.primary_model == "owner_earnings_dcf"
    ):
        issues.add_warning(
            "REIT_FFO_MODEL_RECOMMENDED: Subject is a REIT routed to standard FCFF DCF; "
            "non-cash real-estate depreciation may understate intrinsic value — cross-check with P/FFO, AFFO yield, and NAV."
        )
    qc_status = _apply_final_qc_guards(
        issues=issues,
        basis=basis,
        model_financials=model_financials,
        model_balance_sheet=model_balance_sheet,
        market_outputs=market_outputs,
        dcf=dcf,
        meta=meta,
        market=market,
    )
    summary = {
        "meta": meta,
        "basis": basis,
        "currency": currency,
        "unit_scale": unit_scale,
        "market": market,
        "normalized_inputs": normalized_inputs,
        "assumptions_applied": assumptions,
        "assumption_notes": assumption_notes,
        "dcf": dcf,
        "comps": comps_output,
        "scenarios": scenario_output,
        "industry_model": industry_output,
        "industry_equity_value": industry_equity,
        "bridge": bridge,
        "weights": model_weights,
        "weighted_equity_value": weighted_equity,
        "market_outputs": market_outputs,
        "reverse_dcf": reverse_dcf,
        "sensitivity": sensitivity,
        "valuation_route": valuation_route_dict,
        "historical_sanity_guardrail": historical_sanity_guardrail,
        "mid_cycle_guardrail": mid_cycle_guardrail,
        "historical_anchor": historical_anchor,
        "qc_status": qc_status,
        "issues": {"errors": issues.errors, "warnings": issues.warnings, "info": issues.info},
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }

    base_report = build_report(
        meta=meta,
        basis=basis,
        dcf=dcf,
        comps=comps_output,
        scenarios=scenario_output,
        industry_output=industry_output,
        industry_equity=industry_equity,
        bridge=bridge,
        weights=model_weights,
        market_outputs=market_outputs,
        normalized_inputs=normalized_inputs,
        assumption_notes=assumption_notes,
        qc_status=qc_status,
        issues=issues,
        currency=currency,
        unit_scale=unit_scale,
    )

    ff_name = None
    hm_name = None
    extra_files = []
    if outdir is not None:
        outdir = Path(outdir)
        outdir.mkdir(parents=True, exist_ok=True)
        if generate_charts:
            ff_path = generate_football_field_chart(summary, outdir / "football_field.png")
            if ff_path:
                ff_name = ff_path.name
                extra_files.append(ff_path)
            hm_path = generate_sensitivity_heatmap(summary, outdir / "sensitivity_heatmap.png")
            if hm_path:
                hm_name = hm_path.name
                extra_files.append(hm_path)

    full_report = base_report + render_analytics_markdown(summary, ff_name, hm_name)

    if outdir is not None:
        atomic_write_json(outdir / "valuation_summary.json", summary)
        atomic_write_text(outdir / "valuation_report.md", full_report)

    if archive_cases_root is not None:
        sym = meta.get("symbol") or meta.get("company") or "UNKNOWN"
        archive_case(sym, data, summary, full_report, Path(archive_cases_root), extra_files=extra_files)

    summary = sanitize_json_value(summary)
    return summary, full_report


if __name__ == "__main__":
    raise SystemExit(main())
