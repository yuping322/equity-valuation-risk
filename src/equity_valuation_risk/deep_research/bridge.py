"""Unified subjective research orchestrator and EVR-to-DeepResearch bridges.

``deep_research`` acts as the unified research workbench entry point while
preserving complete independence of every underlying EVR module (``core``,
``forensics``, ``risk_monitor``, ``valuation``, ``fqe``, ``cpe``, ``qa``).
"""

from __future__ import annotations

from equity_valuation_risk.common.numerics import shanghai_today_iso
from equity_valuation_risk.common.numerics import (
    atomic_write_json,
    finite_float,
    infer_period_slot,
    is_cn_st_name,
    normalize_period_tag,
    period_annualize_factor,
    period_sort_key,
    select_annual_periods,
    select_same_slot_periods,
    strip_exchange_suffix,
)

import json
import re
from pathlib import Path
from typing import Any

from equity_valuation_risk.agent_bridge.dossier import generate_investigation_dossier
from equity_valuation_risk.core.ledger import (
    AccountingArchetype,
    AuditOpinionType,
    CanonicalFinancialLedger,
    FinancialPeriod,
)
from equity_valuation_risk.core.pipeline import evaluate_ledger
from equity_valuation_risk.deep_research.case import (
    ResearchCase,
    init_case,
    record_module_status,
)
from equity_valuation_risk.deep_research.cpe import scaffold_cpe, seed_cpe_from_ledgers
from equity_valuation_risk.deep_research.fqe import run_fqe
from equity_valuation_risk.deep_research.kill_switch import aggregate_kill_switch
from equity_valuation_risk.deep_research.market_forensics import (
    evaluate_market_and_offbs_forensics,
)
from equity_valuation_risk.deep_research.qa import run_qa
from equity_valuation_risk.deep_research.qoe_bridge import build_automated_qoe_bridge
from equity_valuation_risk.deep_research.quarterly_drift import (
    evaluate_quarterly_drift,
    extract_quarterly_drift_from_ledger,
)
from equity_valuation_risk.deep_research.red_team import scaffold_red_team_memo
from equity_valuation_risk.deep_research.variant_perception import (
    build_variant_perception,
)
from equity_valuation_risk.forensics.adapters.financial_fetcher import (
    merge_risk_monitor_signals,
)
from equity_valuation_risk.forensics.cli import (
    run_single_payload as run_forensics_payload,
)
from equity_valuation_risk.forensics.engine.scoring import (
    classify_financial_subtype,
    classify_sector_profile,
)
from equity_valuation_risk.risk_monitor.engine.evaluator import (
    SEVERITY_RANK,
    RuleEvaluator,
)
from equity_valuation_risk.risk_monitor.engine.registry import (
    FeatureRegistry,
    FeatureValue,
)
from equity_valuation_risk.risk_monitor.orchestrator.runner import (
    filter_rules_by_profile,
    load_active_rules,
)
from equity_valuation_risk.valuation.core.cyclical_normalizer import (
    evaluate_forward_cliff,
    normalize_cyclical_earnings,
)
from equity_valuation_risk.valuation.core.model_router import resolve_valuation_route

_CN_ST_NAME_RE = re.compile(r"(?:^|\s)(?:\*ST|S\*ST|SST|ST(?![A-Z]))", re.IGNORECASE)


def _ensure_ledger(obj: CanonicalFinancialLedger | dict[str, Any]) -> CanonicalFinancialLedger:
    if isinstance(obj, CanonicalFinancialLedger):
        return obj
    if isinstance(obj, dict):
        return CanonicalFinancialLedger.from_dict(obj)
    raise TypeError(f"Expected CanonicalFinancialLedger or dict, got {type(obj).__name__}")


def _map_audit_opinion(opinion: AuditOpinionType | str) -> str:
    val = opinion.value if isinstance(opinion, AuditOpinionType) else str(opinion)
    mapping = {
        "STANDARD_UNQUALIFIED": "unqualified",
        "UNQUALIFIED_WITH_EMPHASIS": "emphasis_of_matter",
        "QUALIFIED": "qualified",
        "ADVERSE": "adverse",
        "DISCLAIMER": "disclaimer",
    }
    return mapping.get(val.strip().upper(), "unqualified")


def _infer_market_from_symbol(symbol: str, instrument_id: str = "") -> str:
    s = str(symbol or instrument_id or "").strip().upper()
    if s.endswith((".SH", ".SZ", ".BJ")) or (len(s) == 6 and s.isdigit()):
        return "CN"
    if s.endswith(".HK") or (len(s) == 5 and s.isdigit()):
        return "HK"
    if s and any(ch.isalpha() for ch in s):
        return "US"
    return "CN"


def _select_pit_periods(
    canonical: CanonicalFinancialLedger,
    decision_at: str | None = None,
) -> tuple[str, list[FinancialPeriod], list[FinancialPeriod]]:
    eff_as_of = decision_at or canonical.as_of or shanghai_today_iso()
    periods = canonical.pit_periods(eff_as_of) if eff_as_of else sorted(
        canonical.periods, key=lambda p: period_sort_key(p.report_period)
    )
    if not periods:
        raise ValueError(
            f"No PIT-eligible financial periods found for {canonical.symbol} as of {eff_as_of}"
        )
    annual_periods = select_annual_periods(periods)
    return eff_as_of, periods, annual_periods


def _period_to_fqe_dict(period: FinancialPeriod) -> dict[str, Any]:
    cash_val = period.monetary_funds if period.monetary_funds else period.cash_and_equivalents_end
    st_debt = period.short_term_debt + period.noncurrent_liab_1y
    total_debt = (
        st_debt
        + period.long_term_debt
        + period.bonds_payable
        + period.lease_liabilities
        + max(0.0, period.perpetual_bonds)
    )
    return {
        "period": period.report_period,
        "revenue": period.revenue,
        "net_income": period.net_profit_parent,
        "operating_cash_flow": period.ocf,
        "capex": abs(period.capex),
        "cash": cash_val,
        "accounts_receivable": period.accounts_receivable,
        "other_receivables": period.other_receivables,
        "inventory": period.inventory,
        "goodwill": period.goodwill,
        "total_debt": total_debt,
        "short_term_debt": st_debt,
        "equity": period.parent_equity,
        "total_assets": period.total_assets,
        "total_liabilities": period.total_liabilities,
        "operating_profit": period.operating_profit,
        "deducted_net_profit": period.deducted_net_profit,
        "fair_value_change_gain": period.fair_value_change_gain,
        "non_recurring_gain": period.non_recurring_gain,
        "sbc_expense": period.sbc_expense,
        "cash_dividend_paid": abs(period.cash_dividend_paid),
        "accounts_payable": period.accounts_payable,
        "notes_payable": period.notes_payable,
        "restricted_cash": period.restricted_cash,
        "clearing_client_deposits": period.clearing_client_deposits,
        "perpetual_bonds": period.perpetual_bonds,
        "diluted_shares": period.diluted_shares,
        "asset_impairment_loss": period.asset_impairment_loss,
        "credit_impairment_loss": period.credit_impairment_loss,
        "top5_customer_ratio": period.top5_customer_ratio,
        "top5_supplier_ratio": period.top5_supplier_ratio,
        "minority_profit": period.minority_profit,
        "period_type": period.period_type,
        "source": f"EVR CanonicalFinancialLedger (published {period.published_date or period.known_at})",
    }


def ledger_to_fqe_facts(
    ledger: CanonicalFinancialLedger | dict[str, Any],
    *,
    decision_at: str | None = None,
    currency: str = "CNY",
    unit: str = "raw",
    manual_adjustments: list[dict[str, Any]] | None = None,
    annual_only: bool = True,
) -> dict[str, Any]:
    """Convert an EVR ``CanonicalFinancialLedger`` into an FQE ``financial_facts.json`` payload."""
    canonical = _ensure_ledger(ledger)
    eff_as_of, periods, annual_periods = _select_pit_periods(canonical, decision_at)
    latest_interim_dict: dict[str, Any] | None = None
    latest_single_q_dict: dict[str, Any] | None = None
    if annual_only and len(annual_periods) >= 2:
        if period_sort_key(periods[-1].report_period) > period_sort_key(annual_periods[-1].report_period):
            lat_int = periods[-1]
            latest_interim_dict = _period_to_fqe_dict(lat_int)
            # Compute YTD AR / Inventory change vs latest full fiscal year
            fy_ref = annual_periods[-1]
            if fy_ref.accounts_receivable > 0:
                latest_interim_dict["ar_vs_fy_pct"] = round(
                    (lat_int.accounts_receivable - fy_ref.accounts_receivable) / fy_ref.accounts_receivable * 100.0, 2
                )
            # Annualized AR/Revenue ratio for interim working-capital materiality gating
            ann_factor = period_annualize_factor(
                getattr(lat_int, "period_type", ""),
                lat_int.report_period,
                getattr(lat_int, "fiscal_year_end_month", 12),
            )
            if lat_int.revenue > 0 and lat_int.accounts_receivable >= 0:
                latest_interim_dict["ar_to_ann_rev_pct"] = round(
                    lat_int.accounts_receivable / (lat_int.revenue * ann_factor) * 100.0, 2
                )
            if fy_ref.inventory > 0:
                latest_interim_dict["inv_vs_fy_pct"] = round(
                    (lat_int.inventory - fy_ref.inventory) / fy_ref.inventory * 100.0, 2
                )
            has_fy_payables = fy_ref.accounts_payable is not None or fy_ref.notes_payable is not None
            has_int_payables = lat_int.accounts_payable is not None or lat_int.notes_payable is not None
            if has_fy_payables and has_int_payables:
                fy_payables = (fy_ref.accounts_payable or 0.0) + (fy_ref.notes_payable or 0.0)
                int_payables = (lat_int.accounts_payable or 0.0) + (lat_int.notes_payable or 0.0)
                if fy_payables > 0:
                    latest_interim_dict["payables_vs_fy_pct"] = round(
                        (int_payables - fy_payables) / fy_payables * 100.0, 2
                    )
            # Derive standalone single-quarter delta (Q1 standalone, Q2=H1-Q1, Q3=9M-H1)
            rp_raw = str(lat_int.report_period)
            rp_norm = normalize_period_tag(rp_raw)
            lat_slot = infer_period_slot(
                getattr(lat_int, "period_type", ""),
                rp_raw,
                getattr(lat_int, "fiscal_year_end_month", 12),
            )
            if lat_slot == "Q1":
                latest_single_q_dict = {
                    "period": f"{rp_norm[:4]}Q1",
                    "report_period": rp_raw,
                    "revenue": lat_int.revenue,
                    "net_income": lat_int.net_profit_parent,
                    "operating_cash_flow": lat_int.ocf,
                }
            else:
                prev_target = (
                    f"{rp_norm[:4]}-06-30" if lat_slot == "Q3"
                    else (f"{rp_norm[:4]}-03-31" if lat_slot == "H1" else None)
                )
                if prev_target:
                    prev_same_yr = [
                        p for p in periods if normalize_period_tag(p.report_period) == prev_target
                    ]
                    if prev_same_yr:
                        p0 = prev_same_yr[-1]
                        q_label = f"{rp_norm[:4]}Q3" if lat_slot == "Q3" else f"{rp_norm[:4]}Q2"
                        latest_single_q_dict = {
                            "period": q_label,
                            "report_period": rp_raw,
                            "prior_period": str(p0.report_period),
                            "revenue": round(lat_int.revenue - p0.revenue, 2),
                            "net_income": round(lat_int.net_profit_parent - p0.net_profit_parent, 2),
                            "operating_cash_flow": round(lat_int.ocf - p0.ocf, 2),
                        }
        periods = annual_periods

    latest = periods[-1]
    gov = canonical.governance
    has_restatement = any(
        abs(p.restatement_net_profit_diff) > 0 or abs(p.restatement_equity_diff) > 0
        for p in periods[-5:]
    )
    has_inquiry = bool(gov.inquiry_letters or gov.regulatory_measures)
    pledge_flag = gov.pledge_ratio_pct >= 30.0 or gov.pledge_near_liquidation_pct > 0.0

    auto_adjustments: list[dict[str, Any]] = list(manual_adjustments or [])
    if not auto_adjustments and latest.net_profit_parent:
        non_rec = latest.non_recurring_gain
        if non_rec == 0.0 and latest.deducted_net_profit not in (0.0, latest.net_profit_parent):
            non_rec = latest.net_profit_parent - latest.deducted_net_profit
        if abs(non_rec) >= abs(latest.net_profit_parent) * 0.01:
            auto_adjustments.append({
                "id": f"adj_auto_non_recurring_{latest.report_period}",
                "period": latest.report_period,
                "category": "non_recurring",
                "sub_category": "non_recurring_gain_loss",
                "direction": "subtract" if non_rec > 0 else "add",
                "amount": round(abs(non_rec), 2),
                "impact_area": "net_income",
                "reason": "自动剥离非经常性损益（归母净利润与扣非归母净利润差额）",
                "source": "EVR CanonicalFinancialLedger",
            })
        elif abs(latest.fair_value_change_gain) >= abs(latest.net_profit_parent) * 0.02:
            fv = latest.fair_value_change_gain
            auto_adjustments.append({
                "id": f"adj_auto_fv_change_{latest.report_period}",
                "period": latest.report_period,
                "category": "non_recurring",
                "sub_category": "fair_value_change",
                "direction": "subtract" if fv > 0 else "add",
                "amount": round(abs(fv), 2),
                "impact_area": "net_income",
                "reason": "自动剥离公允价值变动损益",
                "source": "EVR CanonicalFinancialLedger",
            })

    clean_ticker = strip_exchange_suffix(canonical.symbol) if canonical.symbol else canonical.instrument_id
    payload_out: dict[str, Any] = {
        "company": canonical.name or clean_ticker,
        "ticker": clean_ticker,
        "instrument_id": canonical.instrument_id,
        "archetype": canonical.archetype.value,
        "as_of_date": eff_as_of,
        "currency": currency,
        "unit": unit,
        "source": ", ".join(canonical.data_sources) if canonical.data_sources else "EVR CanonicalFinancialLedger",
        "periods": [_period_to_fqe_dict(p) for p in periods],
        "governance": {
            "audit_opinion": _map_audit_opinion(latest.audit_opinion),
            "restatement_in_last_5y": has_restatement,
            "cfo_turnover_in_last_3y": None,
            "regulatory_inquiry_in_last_3y": has_inquiry,
            "related_party_transactions_flag": None,
            "equity_pledge_flag": pledge_flag,
        },
        "one_off_adjustments": auto_adjustments,
    }
    if latest_interim_dict is not None:
        payload_out["latest_interim_period"] = latest_interim_dict
    if latest_single_q_dict is not None:
        payload_out["latest_single_quarter"] = latest_single_q_dict
    return payload_out


def ledger_to_risk_monitor_features(
    ledger: CanonicalFinancialLedger | dict[str, Any],
    *,
    decision_at: str | None = None,
    extra_features: dict[str, Any] | None = None,
) -> dict[str, FeatureValue]:
    """Derive deterministic Risk Monitor features from a PIT ``CanonicalFinancialLedger``."""
    canonical = _ensure_ledger(ledger)
    eff_as_of, periods, annual_periods = _select_pit_periods(canonical, decision_at)
    if len(annual_periods) >= 2:
        eval_periods = annual_periods
        latest = eval_periods[-1]
        prev = eval_periods[-2]
    elif annual_periods:
        eval_periods = annual_periods
        latest = eval_periods[-1]
        prev = None
    else:
        same_slot = select_same_slot_periods(periods, periods[-1])
        eval_periods = same_slot if same_slot else [periods[-1]]
        latest = eval_periods[-1]
        prev = eval_periods[-2] if len(eval_periods) >= 2 else None
    gov = canonical.governance
    src = "EVR CanonicalFinancialLedger"
    market = _infer_market_from_symbol(canonical.symbol, canonical.instrument_id)

    def _fv(val: Any, source: str = src) -> FeatureValue:
        return FeatureValue(
            value=val,
            as_of=eff_as_of,
            source=source,
            quality="missing" if val is None else "ok",
        )

    clean_name = str(canonical.name or "").strip()
    is_st_flag = bool(
        gov.is_st
        or is_cn_st_name(clean_name)
        or "退" in clean_name
    )

    neg_profit_streak = 0
    for p in reversed(eval_periods):
        np_p = finite_float(p.net_profit_parent)
        ded_p = finite_float(p.deducted_net_profit)
        if np_p is None and ded_p is None:
            break
        if np_p is not None and ded_p is not None and ded_p != 0.0:
            eff_ni = min(np_p, ded_p)
        else:
            eff_ni = np_p if np_p is not None else (ded_p if ded_p is not None else 0.0)
        if eff_ni < 0:
            neg_profit_streak += 1
        else:
            break

    features: dict[str, FeatureValue] = {
        "st_flag": _fv(is_st_flag),
        "net_profit_negative_years": _fv(neg_profit_streak),
        "auditor_changed": _fv(bool(gov.auditor_changed_recently)),
        "major_violation_case": _fv(bool(gov.regulatory_measures)),
        "audit_opinion_adverse": _fv(
            latest.audit_opinion in (
                AuditOpinionType.ADVERSE,
                AuditOpinionType.DISCLAIMER,
                AuditOpinionType.QUALIFIED,
            )
        ),
        "pledge_ratio_controller": _fv(
            round(max(0.0, finite_float(gov.pledge_ratio_pct) or 0.0) / 100.0, 4)
            if finite_float(gov.pledge_ratio_pct) is not None
            else None
        ),
    }

    ta_val = finite_float(latest.total_assets)
    peq_val = finite_float(latest.parent_equity)
    if ta_val is not None and ta_val > 0 and peq_val is not None:
        features["net_assets_negative"] = _fv(bool(peq_val <= 0))

    rev_val = finite_float(latest.revenue)
    if rev_val is not None and rev_val > 0:
        rev_ann = rev_val * period_annualize_factor(
            getattr(latest, "period_type", ""),
            latest.report_period,
            getattr(latest, "fiscal_year_end_month", 12),
        )
        sym_up = str(canonical.symbol or canonical.instrument_id or "").strip().upper()
        digits = "".join(ch for ch in sym_up.split(".")[0] if ch.isdigit())
        if sym_up.endswith(".BJ") or (len(digits) == 6 and digits.startswith(("43", "83", "87", "92"))):
            cn_rev_floor = 5e7
        elif len(digits) == 6 and digits.startswith(("300", "301", "688", "689")):
            cn_rev_floor = 1e8
        else:
            cn_rev_floor = 3e8
        rev_below = bool(market == "CN" and rev_ann < cn_rev_floor)
        features["operating_revenue_below_threshold"] = _fv(rev_below)

    gw_val = finite_float(latest.goodwill)
    if peq_val is not None and peq_val > 0 and gw_val is not None:
        features["goodwill_to_equity"] = _fv(round(max(0.0, gw_val) / peq_val, 4))
    elif gw_val is not None and gw_val > 0:
        features["goodwill_to_equity"] = _fv(1.0)

    latest_np = finite_float(latest.net_profit_parent)
    prev_np = finite_float(prev.net_profit_parent) if prev is not None else None
    if latest_np is not None and prev_np is not None and abs(prev_np) > 0:
        features["profit_growth_yoy"] = _fv(
            round((latest_np - prev_np) / abs(prev_np), 4)
        )

    ocf_val = finite_float(latest.ocf)
    if latest_np is not None and latest_np > 0 and ocf_val is not None:
        features["cashflow_to_netprofit_ttm"] = _fv(
            round(ocf_val / latest_np, 4)
        )

    near_liq = finite_float(gov.pledge_near_liquidation_pct)
    if near_liq is not None and near_liq > 0:
        features["distance_to_margin_call"] = _fv(
            round(max(0.01, 0.12 - near_liq / 100.0), 4)
        )

    mkt = canonical.market_data
    if mkt is not None:
        adv_20d = finite_float(mkt.adv_20d)
        if adv_20d is not None and adv_20d > 0:
            features["avg_turnover_value_20d"] = _fv(round(adv_20d, 2))
            features["adv20"] = _fv(round(adv_20d, 2))
        float_mcap = finite_float(mkt.float_market_cap)
        mcap = finite_float(mkt.market_cap)
        if float_mcap is not None and float_mcap > 0:
            features["current_float_mktcap"] = _fv(round(float_mcap, 2))
            if mcap is not None and mcap > 0:
                features["free_float_ratio"] = _fv(round(min(1.0, float_mcap / mcap), 4))
        pr5 = finite_float(mkt.price_return_5d)
        if pr5 is not None:
            features["price_return_5d"] = _fv(round(pr5, 4))
            features["pledge_warning_announcement"] = _fv(
                bool(near_liq is not None and near_liq > 0.0)
            )

    unlock_90 = finite_float(gov.lockup_unlock_90d_pct)
    unlock_adv = finite_float(gov.lockup_unlock_adv_multiple)
    if gov.lockup_data_verified or (unlock_90 is not None and unlock_90 > 0):
        if unlock_90 is not None:
            features["unlock_ratio_90d"] = _fv(round(max(0.0, unlock_90) / 100.0, 4))
        if unlock_adv is not None:
            features["unlock_value_to_adv20"] = _fv(round(max(0.0, unlock_adv), 4))
        days_unlock = (
            gov.days_to_next_unlock
            if gov.days_to_next_unlock is not None
            else (999 if (unlock_90 is None or unlock_90 <= 0) else 30)
        )
        days_unlock_f = finite_float(days_unlock)
        if days_unlock_f is not None:
            features["days_to_unlock"] = _fv(int(days_unlock_f))
    elif unlock_adv is not None and unlock_adv > 0:
        features["unlock_value_to_adv20"] = _fv(round(unlock_adv, 4))

    holder_red = finite_float(gov.major_holder_reduction_pct)
    if gov.holdertrade_data_verified or (holder_red is not None and holder_red > 0):
        if holder_red is not None:
            red_ratio = round(max(0.0, holder_red) / 100.0, 4)
            features["planned_reduction_ratio"] = _fv(red_ratio)
            features["major_holder_reduction_plan_ratio"] = _fv(red_ratio)
        red_days = finite_float(gov.reduction_pressure_days)
        features["reduction_pressure_days"] = _fv(
            round(max(0.0, red_days if red_days is not None else 0.0), 2)
        )

    ctrl_gap = finite_float(gov.controller_stability_gap)
    if ctrl_gap is not None:
        features["controller_stability_gap"] = _fv(round(ctrl_gap, 4))
    top10_turn = finite_float(gov.top10_holder_turnover_4q)
    if top10_turn is not None:
        features["top10_holder_turnover_4q"] = _fv(round(top10_turn, 4))
    inst_chg = finite_float(gov.institutional_holder_ratio_change_4q)
    if inst_chg is not None:
        features["institutional_holder_ratio_change_4q"] = _fv(round(inst_chg, 4))

    if extra_features:
        for k, v in extra_features.items():
            features[k] = v if isinstance(v, FeatureValue) else _fv(v, source="external_input")

    return features


def run_ledger_risk_monitor(
    ledger: CanonicalFinancialLedger | dict[str, Any],
    *,
    decision_at: str | None = None,
    extra_features: dict[str, Any] | None = None,
    event_flags: set[str] | None = None,
    rule_profile: str = "full",
) -> dict[str, Any]:
    """Evaluate active Risk Monitor rules deterministically against ledger + external features."""
    canonical = _ensure_ledger(ledger)
    eff_as_of = decision_at or canonical.as_of or shanghai_today_iso()
    security_id = canonical.symbol or canonical.instrument_id or "UNKNOWN"

    registry = FeatureRegistry()
    raw_features = ledger_to_risk_monitor_features(
        canonical,
        decision_at=eff_as_of,
        extra_features=extra_features,
    )
    expanded = registry.expand_feature_map(raw_features)
    evaluator = RuleEvaluator(registry=registry)
    rules = [
        r for r in filter_rules_by_profile(load_active_rules(), rule_profile)
        if r.get("rule_type") in {"single_dimension", "event_only", "cross_dimension"}
    ]

    triggered_alerts: list[dict[str, Any]] = []
    clear_count = 0
    degraded_count = 0
    max_sev = "clear"
    max_rank = -1

    for rule in rules:
        res = evaluator.evaluate_rule(
            rule=rule,
            security_id=security_id,
            as_of_date=eff_as_of,
            raw_features=expanded,
            event_flags=event_flags,
            pre_expanded=True,
        )
        if res.status == "triggered":
            alert = res.to_alert_dict()
            triggered_alerts.append(alert)
            rank = SEVERITY_RANK.get(res.severity, 0)
            if rank > max_rank:
                max_rank = rank
                max_sev = res.severity
        elif res.status == "clear":
            clear_count += 1
        else:
            degraded_count += 1

    degraded_ratio = round(degraded_count / max(len(rules), 1), 4)
    if max_sev == "critical":
        gate_action = "VETO"
    elif max_sev == "high" or (max_sev == "medium" and len(triggered_alerts) >= 2):
        gate_action = "WATCH"
    elif len(rules) > 0 and degraded_ratio >= 0.50:
        gate_action = "DEGRADED"
    else:
        gate_action = "PASS"

    # Build normalized risk signals for downstream Forensics ingestion
    gov = canonical.governance
    st_triggered = any(a.get("rule_id", "").startswith("ST_") for a in triggered_alerts)
    st_score = 90.0 if (st_triggered or gov.is_st) else (70.0 if gov.delist_risk_flags else 0.0)
    pledge_fv = expanded.get("pledge_ratio_controller")
    pledge_pct = round(float(pledge_fv.value) * 100.0, 2) if (pledge_fv and pledge_fv.value is not None) else gov.pledge_ratio_pct
    red_fv = expanded.get("planned_reduction_ratio") or expanded.get("major_holder_reduction_plan_ratio")
    insider_intensity = round(min(100.0, float(red_fv.value) * 1000.0), 2) if (red_fv and red_fv.value is not None) else 0.0

    signals: dict[str, float] = {
        "equity_pledge_ratio_pct": pledge_pct,
        "st_delist_risk_score": st_score,
    }
    if insider_intensity > 0:
        signals["insider_net_sell_intensity"] = insider_intensity

    return {
        "schema_version": "1.0.0",
        "symbol": security_id,
        "name": canonical.name,
        "as_of_date": eff_as_of,
        "evaluated_rules_count": len(rules),
        "triggered_count": len(triggered_alerts),
        "clear_count": clear_count,
        "degraded_count": degraded_count,
        "degraded_ratio": degraded_ratio,
        "max_severity": max_sev,
        "has_medium_warnings": bool(max_sev == "medium" and len(triggered_alerts) > 0),
        "gate_action": gate_action,
        "triggered_rule_ids": [a["rule_id"] for a in triggered_alerts],
        "triggered_alerts": triggered_alerts,
        "signals": signals,
    }


def ledger_to_forensics_payload(
    ledger: CanonicalFinancialLedger | dict[str, Any],
    *,
    decision_at: str | None = None,
    risk_monitor_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Convert an EVR ``CanonicalFinancialLedger`` into a Fundamental Forensics v2.0 payload."""
    canonical = _ensure_ledger(ledger)
    eff_as_of, periods, annual_periods = _select_pit_periods(canonical, decision_at)
    prev: FinancialPeriod | None
    if len(annual_periods) >= 2:
        eval_periods = annual_periods
        latest = eval_periods[-1]
        prev = eval_periods[-2]
    else:
        same_slot = select_same_slot_periods(periods, periods[-1])
        eval_periods = same_slot if same_slot else [periods[-1]]
        latest = eval_periods[-1]
        prev = eval_periods[-2] if len(eval_periods) >= 2 else None
    gov = canonical.governance

    archetype_map = {
        AccountingArchetype.FINANCIAL: "FINANCIAL",
        AccountingArchetype.REAL_ESTATE: "CONTRACT_HEAVY",
        AccountingArchetype.CONTRACT_HEAVY: "CONTRACT_HEAVY",
        AccountingArchetype.DEFENSE_SEASONAL: "DEFENSE_SEASONAL",
    }
    profile = archetype_map.get(canonical.archetype) or classify_sector_profile(
        "", canonical.name or ""
    )
    fin_subtype = (
        classify_financial_subtype("", canonical.name or "")
        if profile == "FINANCIAL"
        else None
    )

    cash = latest.monetary_funds if latest.monetary_funds else latest.cash_and_equivalents_end
    ta = latest.total_assets
    tl = latest.total_liabilities
    eq = latest.parent_equity
    short_debt = latest.short_term_debt + latest.noncurrent_liab_1y
    interest_debt = short_debt + latest.long_term_debt + latest.bonds_payable + latest.lease_liabilities

    def _yoy_pct(cur_val: float, prev_val: float | None) -> float | None:
        if prev_val is None or prev_val <= 0:
            return None
        return round((cur_val - prev_val) / prev_val * 100.0, 2)

    rev_yoy = _yoy_pct(latest.revenue, prev.revenue if prev else None)
    ar_yoy = _yoy_pct(latest.accounts_receivable, prev.accounts_receivable if prev else None)
    inv_yoy = _yoy_pct(latest.inventory, prev.inventory if prev else None)

    signals: dict[str, float | None] = {
        "ocf_ltm": round(latest.ocf, 2),
        "net_income_ltm": round(latest.net_profit_parent, 2),
        "ocf_to_net_income": (
            round(latest.ocf / latest.net_profit_parent, 4)
            if latest.net_profit_parent > 0
            else None
        ),
        "revenue_growth_yoy_pct": rev_yoy,
        "receivables_to_revenue_pct": (
            round(latest.accounts_receivable / latest.revenue * 100.0, 2)
            if latest.revenue > 0
            else None
        ),
        "ar_rev_scissors_pct": (
            round(ar_yoy - rev_yoy, 2)
            if (ar_yoy is not None and rev_yoy is not None)
            else None
        ),
        "sloan_accrual_ratio_pct": (
            round((latest.net_profit_parent - latest.ocf) / ta * 100.0, 2)
            if ta > 0
            else None
        ),
        "inventory_to_assets_pct": (
            round(latest.inventory / ta * 100.0, 2)
            if ta > 0
            else None
        ),
        "inventory_growth_yoy_pct": inv_yoy,
        "inv_rev_scissors_pct": (
            round(inv_yoy - rev_yoy, 2)
            if (inv_yoy is not None and rev_yoy is not None)
            else None
        ),
        "goodwill_to_equity_pct": (
            (100.0 if latest.goodwill > 0 else 0.0)
            if eq <= 0
            else round(latest.goodwill / eq * 100.0, 2)
        ),
        "other_receivables_to_assets_pct": (
            round(latest.other_receivables / ta * 100.0, 2)
            if ta > 0
            else None
        ),
        "cash_to_short_debt": (
            round(cash / short_debt, 3)
            if short_debt > 0
            else (9.99 if cash > 0 else None)
        ),
        "cash_to_assets_pct": (
            round(cash / ta * 100.0, 2)
            if ta > 0
            else None
        ),
        "interest_debt_to_assets_pct": (
            round(interest_debt / ta * 100.0, 2)
            if ta > 0
            else None
        ),
        "interest_yield_spread_pct": (
            round((latest.interest_expense / interest_debt - latest.interest_income / cash) * 100.0, 2)
            if (interest_debt > 0 and cash > 0 and (latest.interest_expense > 0 or latest.interest_income > 0))
            else None
        ),
        "debt_to_assets_pct": (
            round(tl / ta * 100.0, 2)
            if ta > 0
            else None
        ),
    }

    if profile == "FINANCIAL":
        if ta > 0:
            signals["equity_to_assets_pct"] = round(eq / ta * 100.0, 2)
        ni_yoy = _yoy_pct(latest.net_profit_parent, prev.net_profit_parent if prev else None)
        if ni_yoy is not None:
            signals["net_income_growth_yoy_pct"] = ni_yoy

    clean_name = str(canonical.name or "").strip()
    if gov.is_st or bool(_CN_ST_NAME_RE.search(clean_name)) or "退" in clean_name:
        signals["st_delist_risk_score"] = 90.0
    elif eq <= 0 and ta > 0:
        signals["st_delist_risk_score"] = 85.0
    elif gov.delist_risk_flags:
        signals["st_delist_risk_score"] = 70.0
    else:
        signals["st_delist_risk_score"] = 0.0

    if gov.pledge_ratio_pct > 0:
        signals["equity_pledge_ratio_pct"] = round(gov.pledge_ratio_pct, 2)

    mit_notes: list[str] = []
    mit_credit = 0.0
    if profile != "FINANCIAL":
        csd = signals.get("cash_to_short_debt")
        if csd is not None and csd >= 3.0 and (signals.get("cash_to_assets_pct") or 0.0) < 35.0:
            mit_credit += 2.5
            mit_notes.append("现金对短债覆盖充裕 (>=3x)")
        if latest.net_profit_parent > 0 and latest.ocf >= latest.net_profit_parent * 1.05:
            mit_credit += 2.5
            mit_notes.append("经营现金流完整覆盖归母净利润")

    payload: dict[str, Any] = {
        "schema_version": "2.0.0",
        "as_of_date": eff_as_of,
        "symbol": canonical.symbol or canonical.instrument_id or "UNKNOWN",
        "name": canonical.name or canonical.symbol,
        "market": _infer_market_from_symbol(canonical.symbol, canonical.instrument_id),
        "industry_name": "",
        "sector_profile": profile,
        "report_period": latest.report_period,
        "data_source": ", ".join(canonical.data_sources) if canonical.data_sources else "EVR CanonicalFinancialLedger",
        "signals": signals,
        "mitigants": {"credit": round(mit_credit, 2), "notes": mit_notes},
        "invalidators": [
            "连续两个报告期经营现金流净额/归母净利润回升至 1.0 以上",
            "应收与存货同比增速回落至营收增速以下且现金短债比恢复至 1.5 以上",
        ],
    }
    if fin_subtype:
        payload["financial_subtype"] = fin_subtype
    if risk_monitor_payload:
        payload = merge_risk_monitor_signals(payload, risk_monitor_payload)
    return payload


def run_research_workbench(
    *,
    ticker: str | None = None,
    company_name: str = "",
    as_of_date: str | None = None,
    case_dir: str | Path | None = None,
    base_dir: str | Path | None = None,
    ledger: CanonicalFinancialLedger | dict[str, Any] | None = None,
    qualitative_facts: dict[str, Any] | None = None,
    fqe_input_path: str | Path | None = None,
    fqe_rules_path: str | Path | None = None,
    manual_adjustments: list[dict[str, Any]] | None = None,
    peer_ledgers: list[CanonicalFinancialLedger | dict[str, Any]] | None = None,
    run_evr_core: bool = True,
    run_risk_monitor: bool = True,
    risk_rule_profile: str = "full",
    risk_monitor_features: dict[str, Any] | None = None,
    risk_monitor_report: dict[str, Any] | None = None,
    run_forensics: bool = True,
    forensics_preset: str = "standard",
    forensics_payload: dict[str, Any] | None = None,
    run_fqe_engine: bool = True,
    init_cpe_scaffold: bool = False,
    run_qa_audit: bool = True,
    skip_cpe_in_qa: bool = False,
    render_memo: bool = False,
    run_v3_forensics: bool = False,
    run_valuation_routing: bool = False,
    init_red_team_scaffold: bool = False,
    variant_perception_input: dict[str, Any] | None = None,
    include_quarterly_drift: bool = False,
    current_price: float | None = None,
    high_52w: float | None = None,
) -> dict[str, Any]:
    """Unified subjective research workbench entry point.

    Orchestrates independent modules into a single Research Case workspace while
    allowing each module to be toggled on or off independently.
    """
    canonical: CanonicalFinancialLedger | None = _ensure_ledger(ledger) if ledger is not None else None
    fqe_payload: dict[str, Any] | None = None
    if fqe_input_path is not None:
        fqe_payload = json.loads(Path(fqe_input_path).read_text(encoding="utf-8"))

    resolved_ticker = (
        ticker
        or (canonical.symbol if canonical is not None else None)
        or (fqe_payload.get("ticker") if isinstance(fqe_payload, dict) else None)
        or (fqe_payload.get("company") if isinstance(fqe_payload, dict) else None)
        or "unknown"
    )
    resolved_name = (
        company_name
        or (canonical.name if canonical is not None else "")
        or (str(fqe_payload.get("company") or "") if isinstance(fqe_payload, dict) else "")
        or str(resolved_ticker)
    )
    resolved_as_of = (
        as_of_date
        or (canonical.as_of if canonical is not None else None)
        or (str(fqe_payload.get("as_of_date") or "") if isinstance(fqe_payload, dict) else None)
        or shanghai_today_iso()
    )

    case: ResearchCase = init_case(
        str(resolved_ticker),
        company_name=resolved_name,
        as_of_date=resolved_as_of,
        base_dir=base_dir,
        case_dir=case_dir,
    )

    results: dict[str, Any] = {
        "case_dir": str(case.root),
        "subject": {
            "ticker": str(resolved_ticker),
            "name": resolved_name,
            "as_of_date": resolved_as_of,
        },
        "modules": {},
    }

    # 1. Optional EVR deterministic 3-stage core pipeline + investigation dossier
    evr_verdict_dict: dict[str, Any] | None = None
    if canonical is not None and run_evr_core:
        atomic_write_json(case.evr_ledger_path, canonical.to_dict())
        verdict = evaluate_ledger(
            canonical,
            qualitative_facts=qualitative_facts,
            decision_at=resolved_as_of,
        )
        evr_verdict_dict = verdict.to_dict()
        dossier = generate_investigation_dossier(canonical, verdict)

        atomic_write_json(case.evr_verdict_path, evr_verdict_dict)
        atomic_write_json(case.evr_dossier_path, dossier)
        record_module_status(
            case.root,
            "evr_core",
            status="completed",
            artifacts={
                "ledger": str(case.evr_ledger_path),
                "verdict": str(case.evr_verdict_path),
                "dossier": str(case.evr_dossier_path),
            },
            summary={
                "quant_gate": evr_verdict_dict.get("quant_only_gate", {}).get("action"),
                "augmented_gate": evr_verdict_dict.get("augmented_gate", {}).get("action"),
                "trigger_count": len(dossier.get("quantitative_triggers") or []),
            },
        )
        results["modules"]["evr_core"] = {
            "verdict": evr_verdict_dict,
            "dossier": dossier,
        }

    # 2. Optional Risk Monitor deterministic rule evaluation (runs before Forensics so signals feed forward)
    rm_assessment: dict[str, Any] | None = None
    if run_risk_monitor and (risk_monitor_report is not None or canonical is not None):
        if risk_monitor_report is not None:
            rm_assessment = dict(risk_monitor_report)
        elif canonical is not None:
            rm_assessment = run_ledger_risk_monitor(
                canonical,
                decision_at=resolved_as_of,
                extra_features=risk_monitor_features,
                rule_profile=risk_rule_profile,
            )
        if rm_assessment is not None:
            case.risk_monitor_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_json(case.risk_assessment_path, rm_assessment)
            record_module_status(
                case.root,
                "risk_monitor",
                status="completed",
                artifacts={"risk_assessment": str(case.risk_assessment_path)},
                summary={
                    "gate_action": rm_assessment.get("gate_action"),
                    "max_severity": rm_assessment.get("max_severity"),
                    "triggered_count": rm_assessment.get("triggered_count", 0),
                    "triggered_rule_ids": rm_assessment.get("triggered_rule_ids") or [],
                },
            )
            results["modules"]["risk_monitor"] = rm_assessment

    # 3. Optional Fundamental Forensics v2.0 (combos, fragility scorecard, red-flag graph, gate)
    forensics_gate_dict: dict[str, Any] | None = None
    if run_forensics and (forensics_payload is not None or canonical is not None):
        f_payload = (
            merge_risk_monitor_signals(forensics_payload, rm_assessment)
            if (forensics_payload is not None and rm_assessment is not None)
            else (
                dict(forensics_payload)
                if forensics_payload is not None
                else ledger_to_forensics_payload(
                    canonical,  # type: ignore[arg-type]
                    decision_at=resolved_as_of,
                    risk_monitor_payload=rm_assessment,
                )
            )
        )
        forensics_res = run_forensics_payload(
            f_payload,
            case.root,
            preset=forensics_preset,
        )
        forensics_gate_dict = forensics_res["forensics_gate"]
        record_module_status(
            case.root,
            "forensics",
            status="completed",
            artifacts={
                "forensics_gate": str(case.forensics_gate_path),
                "fragility_scorecard": str(case.forensics_scorecard_path),
                "red_flag_graph": str(case.forensics_graph_path),
                "monitor_plan": str(case.forensics_monitor_plan_path),
            },
            summary={
                "gate_action": forensics_gate_dict.get("gate_action"),
                "fragility_score": forensics_gate_dict.get("fragility_score"),
                "band": forensics_gate_dict.get("band"),
                "combo_triggers": forensics_gate_dict.get("combo_triggers") or [],
                "valuation_haircut_pct": forensics_gate_dict.get("valuation_haircut_pct", 0.0),
            },
        )
        results["modules"]["forensics"] = forensics_res

    # 4. Optional FQE engine
    if run_fqe_engine:
        if fqe_payload is None and canonical is not None:
            fqe_payload = ledger_to_fqe_facts(
                canonical,
                decision_at=resolved_as_of,
                manual_adjustments=manual_adjustments,
            )
        if fqe_payload is not None:
            fqe_res = run_fqe(
                payload=fqe_payload,
                case_dir=case.root,
                rules_path=fqe_rules_path,
            )
            fqe_verdict = fqe_res["verdict"]
            fqe_overall = (fqe_verdict.get("scores") or {}).get("overall")
            fqe_grade = fqe_verdict.get("grade") or fqe_verdict.get("quality_grade")
            if fqe_grade is None and fqe_overall is not None:
                s_val = float(fqe_overall)
                fqe_grade = "A" if s_val >= 0.85 else ("B" if s_val >= 0.70 else ("C" if s_val >= 0.55 else "D"))
            record_module_status(
                case.root,
                "financial_quality",
                status="completed",
                artifacts={
                    "verdict": str(case.fq_verdict_path),
                    "adjustments": str(case.fq_adjustments_path),
                    "red_flags": str(case.fq_red_flags_path),
                },
                summary={
                    "grade": fqe_grade,
                    "overall_score": round(float(fqe_overall), 4) if fqe_overall is not None else None,
                    "red_flag_count": len((fqe_res.get("red_flags") or {}).get("flags") or []),
                },
            )
            results["modules"]["fqe"] = fqe_verdict

    # 4b. Optional v3.1 L1 Forensics (Quarterly Drift + QoE Bridge + Market Forensics + KillSwitch)
    if canonical is not None and run_v3_forensics:
        qd_res = evaluate_quarterly_drift(canonical, decision_at=resolved_as_of)
        atomic_write_json(case.fq_quarterly_drift_path, qd_res)
        qoe_obj = build_automated_qoe_bridge(
            canonical,
            decision_at=resolved_as_of,
            manual_adjustments=manual_adjustments,
        )
        qoe_dict = qoe_obj.to_dict() if hasattr(qoe_obj, "to_dict") else dict(qoe_obj.__dict__)
        atomic_write_json(case.fq_qoe_bridge_path, qoe_dict)
        mf_res = evaluate_market_and_offbs_forensics(
            canonical,
            qoe_result=qoe_dict,
            decision_at=resolved_as_of,
        )
        atomic_write_json(case.fq_market_forensics_path, mf_res)
        evr_aug_gate = (
            evr_verdict_dict.get("augmented_gate")
            if isinstance(evr_verdict_dict, dict)
            else None
        )
        ks_res = aggregate_kill_switch(
            evr_gate=evr_aug_gate,
            fqe_verdict=results["modules"].get("fqe"),
            quarterly_drift=qd_res,
            market_forensics=mf_res,
        )
        atomic_write_json(case.kill_switch_path, ks_res)
        record_module_status(
            case.root,
            "v3_forensics",
            status="completed",
            artifacts={
                "quarterly_drift": str(case.fq_quarterly_drift_path),
                "qoe_bridge": str(case.fq_qoe_bridge_path),
                "market_forensics": str(case.fq_market_forensics_path),
                "kill_switch": str(case.kill_switch_path),
            },
            summary={
                "kill_switch_action": ks_res.get("action"),
                "quarterly_drift_status": qd_res.get("status"),
                "market_forensics_action": mf_res.get("action"),
            },
        )
        results["modules"]["v3_forensics"] = {
            "quarterly_drift": qd_res,
            "qoe_bridge": qoe_dict,
            "market_forensics": mf_res,
            "kill_switch": ks_res,
        }

    # 4c. Optional v3.1 Valuation Model Routing & Cyclical Normalization
    if canonical is not None and run_valuation_routing:
        case.raw_valuation_dir.mkdir(parents=True, exist_ok=True)
        route = resolve_valuation_route(
            {
                "symbol": canonical.symbol,
                "name": canonical.name,
                "market": canonical.market,
                "archetype": canonical.archetype.value,
            },
            ledger=canonical,
        )
        route_dict = route.to_dict() if hasattr(route, "to_dict") else dict(route.__dict__)
        atomic_write_json(case.valuation_route_path, route_dict)
        cyc_norm = normalize_cyclical_earnings(canonical, decision_at=resolved_as_of)
        fwd_cliff = evaluate_forward_cliff(canonical, decision_at=resolved_as_of)
        cyc_payload = {
            "cyclical_normalization": cyc_norm,
            "forward_cliff": fwd_cliff,
        }
        atomic_write_json(case.cyclical_norm_path, cyc_payload)
        record_module_status(
            case.root,
            "valuation_routing",
            status="completed",
            artifacts={
                "route": str(case.valuation_route_path),
                "cyclical_norm": str(case.cyclical_norm_path),
            },
            summary={
                "primary_model": route_dict.get("primary_model"),
                "cliff_detected": bool(fwd_cliff.get("cliff_detected")),
            },
        )
        results["modules"]["valuation_routing"] = {
            "route": route_dict,
            "cyclical_normalization": cyc_norm,
            "forward_cliff": fwd_cliff,
        }

    # 4d. Optional v3.1 Red-Team scaffold & Variant Perception card
    if init_red_team_scaffold:
        rt_path = scaffold_red_team_memo(
            case.root,
            ticker=str(resolved_ticker),
            company_name=resolved_name,
            as_of_date=resolved_as_of,
            overwrite=False,
        )
        results["modules"]["red_team"] = {"memo_path": str(rt_path)}

    if variant_perception_input is not None:
        vp_doc = build_variant_perception(
            ticker=str(resolved_ticker),
            company_name=resolved_name,
            as_of_date=resolved_as_of,
            priced_in_assumptions=variant_perception_input.get("priced_in_assumptions"),
            variant_view=variant_perception_input.get("variant_view"),
            catalysts=variant_perception_input.get("catalysts"),
            case_dir=case.root,
            overwrite=True,
        )
        results["modules"]["variant_perception"] = vp_doc

    # 5. Optional CPE scaffolding or peer seeding
    if peer_ledgers and canonical is not None:
        seed_res = seed_cpe_from_ledgers(
            case.root,
            canonical,
            peer_ledgers,
            as_of_date=resolved_as_of,
        )
        results["modules"]["cpe"] = seed_res
    elif init_cpe_scaffold:
        paths = scaffold_cpe(
            case.root,
            ticker=str(resolved_ticker),
            company_name=resolved_name,
            as_of_date=resolved_as_of,
            overwrite=False,
        )
        results["modules"]["cpe"] = {k: str(v) for k, v in paths.items()}

    # 5b. Optional Single-Quarter Deterioration & Drawdown Drift Check
    if include_quarterly_drift and canonical is not None:
        drift_summary = extract_quarterly_drift_from_ledger(
            canonical,
            decision_at=resolved_as_of,
            current_price=current_price,
            high_52w=high_52w,
        )
        drift_path = case.normalized_dir / "quarterly_drift.json"
        atomic_write_json(drift_path, drift_summary)
        results["modules"]["quarterly_drift"] = drift_summary

    # 6. Optional Deep Research QA (automatically cross-checks EVR, Forensics, and Risk Monitor)
    if run_qa_audit and case.fq_verdict_path.exists():
        qa_report = run_qa(
            case.root,
            skip_cpe=skip_cpe_in_qa,
            evr_verdict=evr_verdict_dict,
            write_report=True,
        )
        results["modules"]["qa"] = qa_report

    # 7. Optional IC Memo Markdown rendering
    if render_memo:
        from equity_valuation_risk.presentation.research_memo import render_case_memo

        memo_text = render_case_memo(case.root, out_path=case.ic_memo_path, write_file=True)
        record_module_status(
            case.root,
            "memo",
            status="completed",
            artifacts={"ic_memo": str(case.ic_memo_path)},
            summary={"char_count": len(memo_text)},
        )
        results["modules"]["memo"] = {
            "path": str(case.ic_memo_path),
            "char_count": len(memo_text),
        }

    return results
