"""P1.2 Automated 7-Step Quality-of-Earnings (QoE) Bridge & 4 Accounting Distortion Fixes.

Standalone, LLM-free, deterministic engine that converts a PIT-filtered
``CanonicalFinancialLedger`` into normalized core earnings, owner earnings,
SBC-adjusted free cash flow, clean cash/debt metrics, goodwill risk diagnostics,
and FQE-compatible ``adjustments.json`` records.
"""

from __future__ import annotations

from equity_valuation_risk.common.numerics import shanghai_today_iso
import math
import statistics
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from equity_valuation_risk.common.numerics import (
    period_sort_key,
    select_annual_periods,
    select_same_slot_periods,
)
from equity_valuation_risk.core.ledger import (
    CanonicalFinancialLedger,
    FinancialPeriod,
)

DEFAULT_TAX_RATE_BY_MARKET: dict[str, float] = {
    "CN": 0.25,
    "US": 0.21,
    "HK": 0.165,
    "UK": 0.25,
    "GB": 0.25,
}


def _finite_float(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _optional_finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _get_optional_attr(obj: Any, *names: str) -> float | None:
    first_zero: float | None = None
    for name in names:
        val = getattr(obj, name, None)
        num = _optional_finite_float(val)
        if num is not None:
            if num != 0.0:
                return num
            if first_zero is None:
                first_zero = num
    return first_zero


def _get_float_attr(obj: Any, *names: str, default: float = 0.0) -> float:
    num = _get_optional_attr(obj, *names)
    return default if num is None else num


def _safe_div(a: float | None, b: float | None) -> float | None:
    if a is None or b is None:
        return None
    if not math.isfinite(a) or not math.isfinite(b) or b == 0.0:
        return None
    res = a / b
    return res if math.isfinite(res) else None


def _sanitize_json(obj: Any) -> Any:
    """Recursively replace non-finite floats so JSON output is strictly RFC-8259 safe."""
    if isinstance(obj, bool) or obj is None or isinstance(obj, (str, int)):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, dict):
        return {str(k): _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(v) for v in obj]
    return obj


def _ensure_ledger(obj: CanonicalFinancialLedger | dict[str, Any]) -> CanonicalFinancialLedger:
    if isinstance(obj, CanonicalFinancialLedger):
        return obj
    if isinstance(obj, dict):
        ledger = CanonicalFinancialLedger.from_dict(obj)
        raw_periods = obj.get("periods") or []
        if len(raw_periods) == len(ledger.periods):
            for raw_p, period in zip(raw_periods, ledger.periods, strict=True):
                if isinstance(raw_p, dict):
                    for k, v in raw_p.items():
                        if not hasattr(period, k):
                            setattr(period, k, v)
        for extra_key in ("currency", "sub_archetype", "business_model"):
            if extra_key in obj and not hasattr(ledger, extra_key):
                setattr(ledger, extra_key, obj[extra_key])
        return ledger
    raise TypeError(f"Expected CanonicalFinancialLedger or dict, got {type(obj).__name__}")


def _infer_currency(ledger: CanonicalFinancialLedger) -> str:
    explicit = getattr(ledger, "currency", None)
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip().upper()
    market = str(getattr(ledger, "market", "CN") or "CN").strip().upper()
    return {
        "CN": "CNY",
        "US": "USD",
        "HK": "HKD",
        "UK": "GBP",
        "GB": "GBP",
        "EU": "EUR",
    }.get(market, "CNY")


def _default_tax_rate(ledger: CanonicalFinancialLedger) -> float:
    market = str(getattr(ledger, "market", "CN") or "CN").strip().upper()
    return DEFAULT_TAX_RATE_BY_MARKET.get(market, 0.25)


def _is_annual_period(period: FinancialPeriod) -> bool:
    from equity_valuation_risk.common.numerics import is_annual_period_tag
    return is_annual_period_tag(
        getattr(period, "period_type", ""),
        getattr(period, "report_period", ""),
    )


def _compute_period_pre_tax(period: FinancialPeriod, default_tax_rate: float) -> float | None:
    explicit = _get_optional_attr(period, "pre_tax_profit", "profit_before_tax", "ebt")
    if explicit is not None:
        return explicit
    tax_exp = _get_optional_attr(period, "income_tax_expense")
    if tax_exp is not None:
        return period.net_profit_parent + tax_exp
    if abs(period.operating_profit) > 0.0:
        return period.operating_profit
    if abs(period.net_profit_parent) > 0.0 and 0.0 <= default_tax_rate < 1.0:
        return period.net_profit_parent / (1.0 - default_tax_rate)
    return None


def _compute_period_etr(period: FinancialPeriod) -> float | None:
    direct = _get_optional_attr(period, "effective_tax_rate")
    if direct is not None and -0.50 <= direct <= 1.0:
        return direct
    tax_exp = _get_optional_attr(period, "income_tax_expense")
    if tax_exp is None:
        return None
    pre_tax = _get_optional_attr(period, "pre_tax_profit", "profit_before_tax", "ebt")
    if pre_tax is None:
        pre_tax = period.net_profit_parent + tax_exp
    if pre_tax <= 0.0:
        return None
    etr = tax_exp / pre_tax
    if not math.isfinite(etr) or etr < -0.50 or etr > 1.0:
        return None
    return etr


def _period_nwc(period: FinancialPeriod) -> float:
    ap = _get_float_attr(period, "accounts_payable", default=0.0)
    cl = _get_float_attr(period, "contract_liabilities", default=0.0)
    return (
        period.accounts_receivable
        + period.inventory
        + period.prepayments
        + period.contract_assets
        - ap
        - cl
    )


def _make_adjustment(
    *,
    adj_id: str,
    period: str,
    category: str,
    sub_category: str,
    direction: str,
    amount: float,
    currency: str,
    reason: str,
    source_refs: list[str],
    confidence: float = 0.85,
    impact_area: str = "net_income",
    unit: str = "raw",
) -> dict[str, Any]:
    return {
        "id": adj_id,
        "period": period,
        "category": category,
        "sub_category": sub_category,
        "direction": direction,
        "amount": round(abs(_finite_float(amount, 0.0)), 6),
        "currency": currency,
        "unit": unit,
        "impact_area": impact_area,
        "reason": reason,
        "source_refs": list(source_refs),
        "confidence": _finite_float(confidence, 0.85),
    }


def _make_red_flag(
    *,
    flag_id: str,
    severity: str,
    category: str,
    title: str,
    description: str,
    rule_id: str,
    evidence_refs: list[str],
    possible_explanations: list[str],
    status: str = "open",
) -> dict[str, Any]:
    return {
        "id": flag_id,
        "severity": severity,
        "category": category,
        "title": title,
        "description": description,
        "rule_id": rule_id,
        "evidence_refs": list(evidence_refs),
        "possible_explanations": list(possible_explanations),
        "status": status,
    }


def _normalize_manual_adjustment(
    item: dict[str, Any],
    *,
    default_period: str,
    currency: str,
    existing_ids: set[str],
    index: int,
) -> dict[str, Any]:
    raw_id = str(item.get("id") or f"adj_manual_{index + 1}")
    adj_id = raw_id
    if adj_id in existing_ids:
        suffix = 1
        while f"{raw_id}_manual_{suffix}" in existing_ids:
            suffix += 1
        adj_id = f"{raw_id}_manual_{suffix}"
    existing_ids.add(adj_id)

    direction = str(item.get("direction") or "subtract").strip().lower()
    if direction not in {"add", "subtract"}:
        direction = "subtract"
    amt = _finite_float(item.get("amount"), 0.0)
    if amt < 0.0:
        amt = abs(amt)
        direction = "add" if direction == "subtract" else "subtract"

    return {
        "id": adj_id,
        "period": str(item.get("period") or default_period),
        "category": str(item.get("category") or "manual"),
        "sub_category": str(item.get("sub_category") or ""),
        "direction": direction,
        "amount": round(amt, 6),
        "currency": str(item.get("currency") or currency),
        "unit": str(item.get("unit") or "raw"),
        "impact_area": str(item.get("impact_area") or "net_income"),
        "reason": str(item.get("reason") or ""),
        "source_refs": list(item.get("source_refs") or []),
        "confidence": _finite_float(item.get("confidence"), 0.6),
    }


@dataclass
class QoEBridgeResult:
    """Output of the P1.2 automated 7-step QoE bridge and 4 accounting fixes."""

    reported_net_income: float
    normalized_core_ni: float
    true_owner_earnings: float
    true_fcf_ex_sbc: float
    clean_unrestricted_cash_adj: float
    clean_financial_debt_ex_lease_abs: float
    net_debt_ex_lease: float
    goodwill_eval_metrics: dict[str, Any] = field(default_factory=dict)
    repurchase_adjusted_goodwill_mode: bool = False
    insurance_opat_anchored: bool = False
    adjustments: list[dict[str, Any]] = field(default_factory=list)
    red_flags: list[dict[str, Any]] = field(default_factory=list)
    data_gaps: list[str] = field(default_factory=list)
    net_debt_ex_lease_to_ebitda: float | None = None
    interest_coverage_ebit: float | None = None
    maintenance_capex: float = 0.0
    normalized_delta_nwc: float = 0.0
    effective_tax_rate: float | None = None
    median_3y_tax_rate: float | None = None
    company: str = ""
    period: str = ""
    as_of_date: str = ""
    currency: str = "CNY"

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "company": self.company,
            "period": self.period,
            "as_of_date": self.as_of_date,
            "currency": self.currency,
            "reported_net_income": _finite_float(self.reported_net_income, 0.0),
            "normalized_core_ni": _finite_float(self.normalized_core_ni, 0.0),
            "true_owner_earnings": _finite_float(self.true_owner_earnings, 0.0),
            "true_fcf_ex_sbc": _finite_float(self.true_fcf_ex_sbc, 0.0),
            "clean_unrestricted_cash_adj": _finite_float(self.clean_unrestricted_cash_adj, 0.0),
            "clean_financial_debt_ex_lease_abs": _finite_float(
                self.clean_financial_debt_ex_lease_abs, 0.0
            ),
            "net_debt_ex_lease": _finite_float(self.net_debt_ex_lease, 0.0),
            "net_debt_ex_lease_to_ebitda": _optional_finite_float(
                self.net_debt_ex_lease_to_ebitda
            ),
            "interest_coverage_ebit": _optional_finite_float(self.interest_coverage_ebit),
            "maintenance_capex": _finite_float(self.maintenance_capex, 0.0),
            "normalized_delta_nwc": _finite_float(self.normalized_delta_nwc, 0.0),
            "effective_tax_rate": _optional_finite_float(self.effective_tax_rate),
            "median_3y_tax_rate": _optional_finite_float(self.median_3y_tax_rate),
            "goodwill_eval_metrics": self.goodwill_eval_metrics,
            "repurchase_adjusted_goodwill_mode": bool(self.repurchase_adjusted_goodwill_mode),
            "insurance_opat_anchored": bool(self.insurance_opat_anchored),
            "adjustments": self.adjustments,
            "red_flags": self.red_flags,
            "data_gaps": self.data_gaps,
        }
        return _sanitize_json(payload)


def build_automated_qoe_bridge(
    ledger: CanonicalFinancialLedger | dict[str, Any],
    *,
    decision_at: str | None = None,
    peer_medians: dict[str, float] | None = None,
    manual_adjustments: list[dict[str, Any]] | None = None,
) -> QoEBridgeResult:
    """Run the 7-step QoE bridge and 4 real-world accounting distortion fixes."""
    canonical = _ensure_ledger(ledger)
    eff_as_of = decision_at or canonical.as_of or shanghai_today_iso()
    periods = (
        canonical.pit_periods(eff_as_of)
        if eff_as_of
        else sorted(canonical.periods, key=lambda p: period_sort_key(p.report_period))
    )
    if not periods:
        raise ValueError(
            f"No PIT-eligible financial periods found for {canonical.symbol} as of {eff_as_of}"
        )

    annual_periods = select_annual_periods(periods)
    if len(annual_periods) >= 2:
        periods = annual_periods

    latest = periods[-1]
    period_label = latest.report_period or "latest"
    currency = _infer_currency(canonical)
    default_tr = _default_tax_rate(canonical)
    peers = dict(peer_medians or {})

    adjustments: list[dict[str, Any]] = []
    red_flags: list[dict[str, Any]] = []
    data_gaps: list[str] = []

    reported_ni = _finite_float(latest.net_profit_parent, 0.0)

    # ------------------------------------------------------------------
    # Tax rate estimation (used for after-tax adjustments & Step 7)
    # ------------------------------------------------------------------
    current_etr = _compute_period_etr(latest)
    prior_etrs = [
        etr for p in periods[:-1][-3:] if (etr := _compute_period_etr(p)) is not None
    ]
    median_3y_etr = float(statistics.median(prior_etrs)) if prior_etrs else None
    working_tax_rate = (
        median_3y_etr
        if median_3y_etr is not None and 0.0 <= median_3y_etr <= 0.50
        else (
            current_etr
            if current_etr is not None and 0.0 <= current_etr <= 0.50
            else default_tr
        )
    )

    # ------------------------------------------------------------------
    # Fix A (ICE lesson): Unrestricted cash ex clearing client deposits & restricted cash
    # ------------------------------------------------------------------
    raw_cash = (
        latest.monetary_funds
        if latest.monetary_funds > 0.0
        else latest.cash_and_equivalents_end
    )
    clearing_client_deposits = max(
        0.0, _get_float_attr(latest, "clearing_client_deposits", default=0.0)
    )
    restricted_cash = max(0.0, _get_float_attr(latest, "restricted_cash", default=0.0))
    archetype_str = (
        canonical.archetype.value
        if isinstance(canonical.archetype, Enum)
        else str(canonical.archetype)
    ).upper()
    sub_archetype_str = str(getattr(canonical, "sub_archetype", "") or "").upper()
    is_fin_infra = (
        archetype_str == "FINANCIAL_INFRASTRUCTURE"
        or sub_archetype_str == "FINANCIAL_INFRASTRUCTURE"
        or clearing_client_deposits > 0.0
    )
    if is_fin_infra:
        clean_unrestricted_cash_adj = max(
            0.0, raw_cash - clearing_client_deposits - restricted_cash
        )
    else:
        clean_unrestricted_cash_adj = max(0.0, raw_cash - restricted_cash)

    # ------------------------------------------------------------------
    # Fix C (SHEL/VZ lesson): Financial debt ex operating leases & non-recourse ABS
    # ------------------------------------------------------------------
    st_debt = max(0.0, latest.short_term_debt) + max(0.0, latest.noncurrent_liab_1y)
    lt_debt = max(0.0, latest.long_term_debt) + max(0.0, latest.bonds_payable)
    gross_fin_debt_ex_lease = st_debt + lt_debt
    non_recourse_abs_debt = max(
        0.0, _get_float_attr(latest, "non_recourse_abs_debt", default=0.0)
    )
    if gross_fin_debt_ex_lease == 0.0:
        fallback_total_debt = _get_optional_attr(latest, "total_debt")
        if fallback_total_debt is not None and fallback_total_debt > 0.0:
            gross_fin_debt_ex_lease = max(
                0.0, fallback_total_debt - max(0.0, latest.lease_liabilities)
            )
    clean_financial_debt_ex_lease_abs = max(
        0.0, gross_fin_debt_ex_lease - non_recourse_abs_debt
    )
    net_debt_ex_lease = clean_financial_debt_ex_lease_abs - clean_unrestricted_cash_adj

    ebit_val = _get_optional_attr(latest, "ebit")
    if ebit_val is None and latest.operating_profit != 0.0:
        ebit_val = latest.operating_profit
    ebitda_val = _get_optional_attr(latest, "ebitda")
    if ebitda_val is None and (ebit_val is not None or latest.da != 0.0):
        ebitda_val = (ebit_val or 0.0) + latest.da

    net_debt_ex_lease_to_ebitda = (
        _safe_div(net_debt_ex_lease, ebitda_val)
        if (ebitda_val is not None and ebitda_val > 0.0)
        else None
    )
    interest_coverage_ebit = (
        _safe_div(ebit_val, abs(latest.interest_expense))
        if (ebit_val is not None and abs(latest.interest_expense) > 0.0)
        else None
    )

    # ------------------------------------------------------------------
    # Fix D (CPIC lesson): Insurance OPAT anchoring
    # ------------------------------------------------------------------
    opat_val = _get_optional_attr(latest, "operating_profit_after_tax_ins")
    insurance_opat_anchored = opat_val is not None
    if insurance_opat_anchored and opat_val is not None:
        opat_diff = opat_val - reported_ni
        if abs(opat_diff) > 1e-9:
            adjustments.append(
                _make_adjustment(
                    adj_id=f"adj_qoe_ins_opat_anchor_{period_label}",
                    period=period_label,
                    category="insurance_opat",
                    sub_category="opat_anchor",
                    direction="add" if opat_diff > 0.0 else "subtract",
                    amount=abs(opat_diff),
                    currency=currency,
                    reason=(
                        f"Anchor insurer earnings quality to OPAT ({opat_val:,.2f}) vs "
                        f"reported NI ({reported_ni:,.2f}) to strip short-term investment "
                        f"and discount-rate volatility"
                    ),
                    source_refs=[
                        f"operating_profit_after_tax_ins:{period_label}",
                        f"net_profit_parent:{period_label}",
                    ],
                    confidence=0.95,
                )
            )

    # ------------------------------------------------------------------
    # Step 1: Non-recurring gain stripping (>10% NI)
    # ------------------------------------------------------------------
    if not insurance_opat_anchored:
        nr_delta: float | None = None
        nr_refs: list[str] = []
        if abs(latest.deducted_net_profit) > 0.0:
            nr_delta = reported_ni - latest.deducted_net_profit
            nr_refs = [
                f"net_profit_parent:{period_label}",
                f"deducted_net_profit:{period_label}",
            ]
        else:
            combined_nr = latest.non_recurring_gain + latest.fair_value_change_gain
            if abs(combined_nr) > 0.0:
                nr_delta = combined_nr
                nr_refs = [
                    f"non_recurring_gain:{period_label}",
                    f"fair_value_change_gain:{period_label}",
                ]

        if nr_delta is not None:
            ni_base = abs(reported_ni)
            is_material = (
                (ni_base > 0.0 and abs(nr_delta) / ni_base > 0.10)
                or (ni_base == 0.0 and abs(nr_delta) > 0.0)
            )
            if is_material:
                direction = "subtract" if nr_delta > 0.0 else "add"
                adjustments.append(
                    _make_adjustment(
                        adj_id=f"adj_qoe_step1_non_recurring_{period_label}",
                        period=period_label,
                        category="non_recurring",
                        sub_category="non_recurring_gain_stripping",
                        direction=direction,
                        amount=abs(nr_delta),
                        currency=currency,
                        reason=(
                            f"Strip non-recurring/fair-value items ({nr_delta:,.2f}, "
                            f"{(abs(nr_delta) / ni_base):.1%} of reported NI)"
                            if ni_base > 0.0
                            else f"Strip non-recurring/fair-value items ({nr_delta:,.2f})"
                        ),
                        source_refs=nr_refs,
                        confidence=0.90,
                    )
                )

    # ------------------------------------------------------------------
    # Step 2: FX gain/loss normalization (abs(fx_gain_loss) > 5% pre-tax profit)
    # ------------------------------------------------------------------
    if not insurance_opat_anchored:
        fx_gain_loss = _get_optional_attr(latest, "fx_gain_loss")
        pre_tax_profit = _compute_period_pre_tax(latest, default_tr)
        if fx_gain_loss is None:
            data_gaps.append("fx_gain_loss missing; Step 2 FX normalization skipped")
        elif pre_tax_profit is None or abs(pre_tax_profit) == 0.0:
            data_gaps.append("pre_tax_profit unavailable; Step 2 FX normalization skipped")
        elif abs(fx_gain_loss) > 0.05 * abs(pre_tax_profit):
            after_tax_fx = abs(fx_gain_loss) * (1.0 - working_tax_rate)
            direction = "add" if fx_gain_loss < 0.0 else "subtract"
            fx_pct = abs(fx_gain_loss) / abs(pre_tax_profit)
            adjustments.append(
                _make_adjustment(
                    adj_id=f"adj_qoe_step2_fx_{period_label}",
                    period=period_label,
                    category="fx_normalization",
                    sub_category="fx_gain_loss",
                    direction=direction,
                    amount=after_tax_fx,
                    currency=currency,
                    reason=(
                        f"Normalize FX {'loss' if fx_gain_loss < 0 else 'gain'} "
                        f"({fx_gain_loss:,.2f}, {fx_pct:.1%} of pre-tax profit) "
                        f"after tax (tax rate {working_tax_rate:.1%})"
                    ),
                    source_refs=[f"fx_gain_loss:{period_label}"],
                    confidence=0.85,
                )
            )

    # ------------------------------------------------------------------
    # Step 3: Excess R&D capitalization deduction (> peer p80 or > 3Y mean + 15 pct, after-tax)
    # ------------------------------------------------------------------
    if not insurance_opat_anchored and latest.total_rd > 0.0 and latest.capitalized_rd > 0.0:
        cap_ratio = latest.capitalized_rd / latest.total_rd
        peer_p80 = _optional_finite_float(
            peers.get("rd_cap_ratio_p80")
            if peers.get("rd_cap_ratio_p80") is not None
            else (
                peers.get("rd_capitalization_p80")
                if peers.get("rd_capitalization_p80") is not None
                else peers.get("rd_cap_p80")
            )
        )
        prior_cap_ratios = [
            p.capitalized_rd / p.total_rd
            for p in periods[:-1][-3:]
            if p.total_rd > 0.0
        ]
        hist_threshold = (
            (sum(prior_cap_ratios) / len(prior_cap_ratios) + 0.15)
            if prior_cap_ratios
            else None
        )

        triggered_benchmarks: list[tuple[str, float]] = []
        if peer_p80 is not None and cap_ratio > peer_p80:
            triggered_benchmarks.append(("peer_p80", peer_p80))
        if hist_threshold is not None and cap_ratio > hist_threshold:
            triggered_benchmarks.append(("3y_mean_plus_15pct", hist_threshold))

        if triggered_benchmarks:
            bench_name, bench_ratio = min(triggered_benchmarks, key=lambda kv: kv[1])
            excess_cap_rd = (cap_ratio - bench_ratio) * latest.total_rd
            after_tax_deduction = excess_cap_rd * (1.0 - working_tax_rate)
            adjustments.append(
                _make_adjustment(
                    adj_id=f"adj_qoe_step3_excess_rd_cap_{period_label}",
                    period=period_label,
                    category="rd_capitalization",
                    sub_category="excess_rd_capitalization",
                    direction="subtract",
                    amount=after_tax_deduction,
                    currency=currency,
                    reason=(
                        f"Deduct excess R&D capitalization after tax: cap ratio {cap_ratio:.1%} "
                        f"exceeds {bench_name} ({bench_ratio:.1%})"
                    ),
                    source_refs=[
                        f"capitalized_rd:{period_label}",
                        f"total_rd:{period_label}",
                    ],
                    confidence=0.80,
                )
            )
            red_flags.append(
                _make_red_flag(
                    flag_id=f"flag_excess_rd_cap_{period_label}",
                    severity="high" if (cap_ratio - bench_ratio) > 0.20 else "medium",
                    category="earnings_quality",
                    title="Excess R&D capitalization inflating earnings",
                    description=(
                        f"{period_label} R&D capitalization ratio {cap_ratio:.1%} exceeds "
                        f"{bench_name} ({bench_ratio:.1%})"
                    ),
                    rule_id="fq_qoe_rd_001",
                    evidence_refs=[
                        f"capitalized_rd:{period_label}",
                        f"total_rd:{period_label}",
                    ],
                    possible_explanations=[
                        "Aggressive capitalization of development costs",
                        "Late-stage pipeline entering commercialization phase",
                    ],
                )
            )

    # ------------------------------------------------------------------
    # Step 4: AR / Inventory under-provisioning catch-up vs peer median
    # ------------------------------------------------------------------
    if not insurance_opat_anchored:
        # 4a. Accounts Receivable provisioning catch-up
        peer_ar_med = _optional_finite_float(
            peers.get("ar_provision_ratio")
            if peers.get("ar_provision_ratio") is not None
            else (
                peers.get("ar_bad_debt_ratio")
                if peers.get("ar_bad_debt_ratio") is not None
                else peers.get("ar_allowance_ratio")
            )
        )
        ar_ratio = _get_optional_attr(latest, "ar_provision_ratio", "ar_bad_debt_ratio")
        ar_allowance = _get_optional_attr(latest, "ar_bad_debt_reserve", "ar_allowance")
        if ar_ratio is None and ar_allowance is not None and latest.accounts_receivable > 0.0:
            gross_ar_calc = latest.accounts_receivable + max(0.0, ar_allowance)
            ar_ratio = max(0.0, ar_allowance) / gross_ar_calc if gross_ar_calc > 0.0 else None

        if peer_ar_med is not None and ar_ratio is not None and latest.accounts_receivable > 0.0:
            if ar_ratio < peer_ar_med:
                gross_ar = latest.accounts_receivable + max(0.0, ar_allowance or 0.0)
                shortfall = (peer_ar_med - ar_ratio) * gross_ar
                after_tax_ar = shortfall * (1.0 - working_tax_rate)
                adjustments.append(
                    _make_adjustment(
                        adj_id=f"adj_qoe_step4_ar_prov_{period_label}",
                        period=period_label,
                        category="provisioning",
                        sub_category="ar_under_provisioning",
                        direction="subtract",
                        amount=after_tax_ar,
                        currency=currency,
                        reason=(
                            f"AR bad-debt provision catch-up vs peer median: "
                            f"{ar_ratio:.2%} < {peer_ar_med:.2%}"
                        ),
                        source_refs=[f"accounts_receivable:{period_label}"],
                        confidence=0.75,
                    )
                )
        elif peer_ar_med is not None and ar_ratio is None:
            data_gaps.append("ar_provision_ratio/ar_allowance missing; Step 4 AR catch-up skipped")

        # 4b. Inventory provisioning catch-up
        peer_inv_med = _optional_finite_float(
            peers.get("inventory_provision_ratio")
            if peers.get("inventory_provision_ratio") is not None
            else (
                peers.get("inventory_write_down_ratio")
                if peers.get("inventory_write_down_ratio") is not None
                else peers.get("inventory_allowance_ratio")
            )
        )
        inv_ratio = _get_optional_attr(
            latest, "inventory_provision_ratio", "inventory_write_down_ratio"
        )
        inv_allowance = _get_optional_attr(
            latest, "inventory_write_down_reserve", "inventory_allowance"
        )
        if inv_ratio is None and inv_allowance is not None and latest.inventory > 0.0:
            gross_inv_calc = latest.inventory + max(0.0, inv_allowance)
            inv_ratio = max(0.0, inv_allowance) / gross_inv_calc if gross_inv_calc > 0.0 else None

        if peer_inv_med is not None and inv_ratio is not None and latest.inventory > 0.0:
            if inv_ratio < peer_inv_med:
                gross_inv = latest.inventory + max(0.0, inv_allowance or 0.0)
                shortfall = (peer_inv_med - inv_ratio) * gross_inv
                after_tax_inv = shortfall * (1.0 - working_tax_rate)
                adjustments.append(
                    _make_adjustment(
                        adj_id=f"adj_qoe_step4_inv_prov_{period_label}",
                        period=period_label,
                        category="provisioning",
                        sub_category="inventory_under_provisioning",
                        direction="subtract",
                        amount=after_tax_inv,
                        currency=currency,
                        reason=(
                            f"Inventory write-down provision catch-up vs peer median: "
                            f"{inv_ratio:.2%} < {peer_inv_med:.2%}"
                        ),
                        source_refs=[f"inventory:{period_label}"],
                        confidence=0.75,
                    )
                )
        elif peer_inv_med is not None and inv_ratio is None:
            data_gaps.append(
                "inventory_provision_ratio/inventory_allowance missing; "
                "Step 4 inventory catch-up skipped"
            )

    # ------------------------------------------------------------------
    # Step 7: One-off effective tax rate normalization (> 8 pct deviation from 3Y median)
    # ------------------------------------------------------------------
    if not insurance_opat_anchored:
        if current_etr is None or median_3y_etr is None:
            data_gaps.append(
                "effective_tax_rate or 3Y historical tax history missing; "
                "Step 7 tax normalization skipped"
            )
        else:
            etr_dev = current_etr - median_3y_etr
            pre_tax_for_etr = _compute_period_pre_tax(latest, default_tr)
            if abs(etr_dev) > 0.08 and pre_tax_for_etr is not None and pre_tax_for_etr > 0.0:
                tax_norm_delta = pre_tax_for_etr * etr_dev
                # If current_etr < median_3y_etr -> etr_dev < 0 -> subtract windfall tax benefit
                # If current_etr > median_3y_etr -> etr_dev > 0 -> add back excess one-off tax
                direction = "add" if tax_norm_delta > 0.0 else "subtract"
                adjustments.append(
                    _make_adjustment(
                        adj_id=f"adj_qoe_step7_etr_{period_label}",
                        period=period_label,
                        category="tax_normalization",
                        sub_category="one_off_effective_tax_rate",
                        direction=direction,
                        amount=abs(tax_norm_delta),
                        currency=currency,
                        reason=(
                            f"Normalize one-off ETR ({current_etr:.1%}) to 3Y median "
                            f"({median_3y_etr:.1%}, deviation {etr_dev:+.1%})"
                        ),
                        source_refs=[f"income_tax_expense:{period_label}"],
                        confidence=0.80,
                    )
                )

    # ------------------------------------------------------------------
    # Merge manual_adjustments without overwriting automated adjustments
    # ------------------------------------------------------------------
    existing_ids = {a["id"] for a in adjustments}
    for idx, manual_item in enumerate(manual_adjustments or []):
        if not isinstance(manual_item, dict):
            continue
        adjustments.append(
            _normalize_manual_adjustment(
                manual_item,
                default_period=period_label,
                currency=currency,
                existing_ids=existing_ids,
                index=idx,
            )
        )

    # Compute normalized_core_ni using exact fqe.py semantics
    normalized_core_ni = reported_ni
    for adj in adjustments:
        if adj.get("impact_area", "net_income") not in {"net_income", ""}:
            continue
        amt = _finite_float(adj.get("amount"), 0.0)
        if adj.get("direction") == "subtract":
            normalized_core_ni -= amt
        elif adj.get("direction") == "add":
            normalized_core_ni += amt

    # ------------------------------------------------------------------
    # Step 5: US/HK Tech SBC deduction & fq_us_sbc_001 red flag
    # ------------------------------------------------------------------
    sbc_raw = _get_optional_attr(latest, "sbc_expense", "stock_based_compensation")
    if sbc_raw is None:
        sbc_expense = 0.0
        if str(canonical.market or "").strip().upper() in {"US", "HK"}:
            data_gaps.append("sbc_expense missing for US/HK issuer; defaulted to 0.0")
    else:
        sbc_expense = max(0.0, sbc_raw)

    true_fcf_ex_sbc = latest.ocf - abs(latest.capex) - sbc_expense

    sbc_to_rev = _safe_div(sbc_expense, latest.revenue) if latest.revenue > 0.0 else None
    sbc_to_ocf = _safe_div(sbc_expense, latest.ocf) if latest.ocf > 0.0 else None
    sbc_rev_breach = sbc_to_rev is not None and sbc_to_rev > 0.10
    sbc_ocf_breach = sbc_to_ocf is not None and sbc_to_ocf > 0.35
    if sbc_rev_breach or sbc_ocf_breach:
        severity = (
            "high"
            if (
                (sbc_to_rev is not None and sbc_to_rev > 0.15)
                or (sbc_to_ocf is not None and sbc_to_ocf > 0.50)
            )
            else "medium"
        )
        parts: list[str] = []
        if sbc_to_rev is not None:
            parts.append(f"SBC/Revenue={sbc_to_rev:.1%}")
        if sbc_to_ocf is not None:
            parts.append(f"SBC/OCF={sbc_to_ocf:.1%}")
        red_flags.append(
            _make_red_flag(
                flag_id=f"flag_sbc_dilution_{period_label}",
                severity=severity,
                category="cash_quality",
                title="High stock-based compensation diluting true free cash flow",
                description=f"{period_label} {', '.join(parts)}",
                rule_id="fq_us_sbc_001",
                evidence_refs=[
                    f"sbc_expense:{period_label}",
                    f"revenue:{period_label}",
                    f"ocf:{period_label}",
                ],
                possible_explanations=[
                    "Heavy equity-based employee compensation in tech/SaaS model",
                    "Headline FCF overstates true owner cash flow before dilution",
                ],
            )
        )

    # ------------------------------------------------------------------
    # Step 6: Maintenance CapEx & Owner Earnings
    # ------------------------------------------------------------------
    explicit_maint_capex = _get_optional_attr(latest, "maintenance_capex")
    if explicit_maint_capex is not None:
        maintenance_capex = abs(explicit_maint_capex)
    elif latest.da > 0.0:
        maintenance_capex = latest.da
    else:
        maintenance_capex = abs(latest.capex)
        if abs(latest.capex) > 0.0:
            data_gaps.append("da missing/zero; maintenance_capex fell back to abs(capex)")

    explicit_delta_nwc = _get_optional_attr(latest, "normalized_delta_nwc", "delta_nwc")
    if explicit_delta_nwc is not None:
        normalized_delta_nwc = explicit_delta_nwc
    else:
        nwc_comparable = (
            annual_periods
            if len(annual_periods) >= 2
            else select_same_slot_periods(periods, latest)
        )
        if len(nwc_comparable) >= 2:
            nwc_window = nwc_comparable[-4:]
            deltas = [
                _period_nwc(nwc_window[i]) - _period_nwc(nwc_window[i - 1])
                for i in range(1, len(nwc_window))
            ]
            normalized_delta_nwc = sum(deltas) / len(deltas)
        else:
            normalized_delta_nwc = 0.0
            data_gaps.append("Insufficient comparable periods; normalized_delta_nwc defaulted to 0.0")

    true_owner_earnings = (
        normalized_core_ni + latest.da - maintenance_capex - normalized_delta_nwc
    )

    # ------------------------------------------------------------------
    # Fix B (ADBE/CRM lesson): Repurchase-adjusted goodwill evaluation
    # ------------------------------------------------------------------
    equity = latest.parent_equity
    goodwill = max(0.0, latest.goodwill)
    cum_treasury_stock = abs(
        _get_float_attr(latest, "cumulative_treasury_stock", default=0.0)
    )
    buyback_periods = annual_periods[-3:] if annual_periods else [latest]
    cum_3y_buybacks = sum(
        abs(
            _get_float_attr(
                p,
                "share_repurchase_spend",
                "share_repurchases",
                "buybacks",
                default=0.0,
            )
        )
        for p in buyback_periods
    )
    equity_floor = max(1.0, equity)
    repurchase_adjusted_goodwill_mode = (
        cum_treasury_stock > 0.30 * equity_floor
        or cum_3y_buybacks > 0.30 * equity_floor
    )

    raw_gw_to_equity = _safe_div(goodwill, equity) if equity > 0.0 else None
    buyback_addback = max(cum_treasury_stock, cum_3y_buybacks)
    adj_equity = equity + buyback_addback
    gw_to_adj_equity = _safe_div(goodwill, adj_equity) if adj_equity > 0.0 else None

    market_cap = (
        _finite_float(canonical.market_data.market_cap, 0.0)
        if canonical.market_data is not None
        else 0.0
    )
    ev: float | None = None
    gw_to_ev: float | None = None
    if market_cap > 0.0:
        ev_candidate = market_cap + net_debt_ex_lease
        if ev_candidate > 0.0:
            ev = ev_candidate
            gw_to_ev = _safe_div(goodwill, ev)
    elif repurchase_adjusted_goodwill_mode:
        data_gaps.append("market_cap missing; gw_to_ev not computable in repurchase-adjusted mode")

    fcf_series = [p.ocf - abs(p.capex) for p in periods[-5:]]
    avg_5y_fcf = (sum(fcf_series) / len(fcf_series)) if fcf_series else None
    gw_to_5y_avg_fcf = (
        _safe_div(goodwill, avg_5y_fcf)
        if (avg_5y_fcf is not None and avg_5y_fcf > 0.0)
        else None
    )

    if repurchase_adjusted_goodwill_mode:
        gw_risk_flagged = (
            gw_to_ev is not None
            and gw_to_ev > 0.25
            and gw_to_adj_equity is not None
            and gw_to_adj_equity > 0.40
            and gw_to_5y_avg_fcf is not None
            and gw_to_5y_avg_fcf > 6.0
        )
        if gw_risk_flagged:
            red_flags.append(
                _make_red_flag(
                    flag_id=f"flag_goodwill_repurchase_adj_{period_label}",
                    severity="high",
                    category="balance_sheet_quality",
                    title="Elevated goodwill risk confirmed under repurchase-adjusted mode",
                    description=(
                        f"{period_label} GW/EV={gw_to_ev:.1%} (>25%), "
                        f"GW/AdjEquity={gw_to_adj_equity:.1%} (>40%), "
                        f"GW/5YAvgFCF={gw_to_5y_avg_fcf:.1f}x (>6.0x)"
                    ),
                    rule_id="fq_bs_004_adj",
                    evidence_refs=[
                        f"goodwill:{period_label}",
                        f"parent_equity:{period_label}",
                    ],
                    possible_explanations=[
                        "Large serial M&A goodwill relative to enterprise value and cash generation",
                        "Impairment risk if acquired assets underperform",
                    ],
                )
            )
    else:
        gw_risk_flagged = raw_gw_to_equity is not None and raw_gw_to_equity > 0.30
        if raw_gw_to_equity is not None and raw_gw_to_equity > 0.30:
            red_flags.append(
                _make_red_flag(
                    flag_id=f"flag_goodwill_{period_label}",
                    severity="high" if raw_gw_to_equity > 0.50 else "medium",
                    category="balance_sheet_quality",
                    title="Elevated goodwill relative to book equity",
                    description=f"{period_label} Goodwill/Equity={raw_gw_to_equity:.1%}",
                    rule_id="fq_bs_004",
                    evidence_refs=[
                        f"goodwill:{period_label}",
                        f"parent_equity:{period_label}",
                    ],
                    possible_explanations=[
                        "Accumulated M&A goodwill",
                        "Potential goodwill impairment risk",
                    ],
                )
            )

    goodwill_eval_metrics = {
        "mode": "repurchase_adjusted" if repurchase_adjusted_goodwill_mode else "standard_book_equity",
        "goodwill": goodwill,
        "book_equity": equity,
        "cumulative_treasury_stock": cum_treasury_stock,
        "cum_3y_buybacks": cum_3y_buybacks,
        "adj_equity": adj_equity,
        "enterprise_value": ev,
        "avg_5y_fcf": avg_5y_fcf,
        "raw_goodwill_to_equity": raw_gw_to_equity,
        "gw_to_ev": gw_to_ev,
        "gw_to_adj_equity": gw_to_adj_equity,
        "gw_to_5y_avg_fcf": gw_to_5y_avg_fcf,
        "goodwill_risk_flagged": gw_risk_flagged,
    }

    return QoEBridgeResult(
        reported_net_income=reported_ni,
        normalized_core_ni=normalized_core_ni,
        true_owner_earnings=true_owner_earnings,
        true_fcf_ex_sbc=true_fcf_ex_sbc,
        clean_unrestricted_cash_adj=clean_unrestricted_cash_adj,
        clean_financial_debt_ex_lease_abs=clean_financial_debt_ex_lease_abs,
        net_debt_ex_lease=net_debt_ex_lease,
        goodwill_eval_metrics=goodwill_eval_metrics,
        repurchase_adjusted_goodwill_mode=repurchase_adjusted_goodwill_mode,
        insurance_opat_anchored=insurance_opat_anchored,
        adjustments=adjustments,
        red_flags=red_flags,
        data_gaps=data_gaps,
        net_debt_ex_lease_to_ebitda=net_debt_ex_lease_to_ebitda,
        interest_coverage_ebit=interest_coverage_ebit,
        maintenance_capex=maintenance_capex,
        normalized_delta_nwc=normalized_delta_nwc,
        effective_tax_rate=current_etr,
        median_3y_tax_rate=median_3y_etr,
        company=canonical.name or canonical.symbol,
        period=period_label,
        as_of_date=eff_as_of,
        currency=currency,
    )
