from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from equity_valuation_risk.common.numerics import (
    infer_period_slot,
    period_annualize_factor,
    period_sort_key,
    select_annual_periods,
    select_prior_fy_period,
    select_same_slot_periods,
)
from equity_valuation_risk.core.ledger import (
    AccountingArchetype,
    AuditOpinionType,
    CanonicalFinancialLedger,
    FinancialPeriod,
    GovernanceSnapshot,
    is_pit_available,
)
from equity_valuation_risk.core.verdict import GateAction

RULE_CASH_DEBT_PARADOX = "CASH_DEBT_PARADOX_RESONANCE"
RULE_PROFIT_OCF_SCISSORS = "PROFIT_OCF_SCISSORS"
RULE_AUDIT_RESTATEMENT_REGULATORY = "AUDIT_RESTATEMENT_REGULATORY"
RULE_BALANCE_SHEET_ST_REDLINE = "BALANCE_SHEET_ST_REDLINE"
RULE_PLEDGE_LOCKUP_GOVERNANCE = "PLEDGE_LOCKUP_GOVERNANCE"

ACTION_SEVERITY: dict[GateAction, int] = {
    GateAction.PASS: 0,
    GateAction.WATCH: 1,
    GateAction.REDUCE: 2,
    GateAction.VETO: 3,
}

BENIGN_RESTATEMENT_REASONS: tuple[str, ...] = (
    "common_control_merger",
    "common_control",
    "accounting_standard_change",
    "new_accounting_standard",
    "同一控制",
    "会计准则变更",
    "新会计准则",
)

VETO_REGULATORY_KEYWORDS: tuple[str, ...] = (
    "public_condemnation",
    "condemnation",
    "filing_investigation",
    "csrc_investigation",
    "investigation",
    "administrative_penalty",
    "market_ban",
    "fraud",
    "公开谴责",
    "立案调查",
    "行政处罚",
    "市场禁入",
    "财务造假",
)


@dataclass(frozen=True)
class RuleOutcome:
    """Deterministic evaluation output for a single survival/governance rule."""

    rule_id: str
    triggered: bool
    action: GateAction = GateAction.PASS
    fragility_points: float = 0.0
    warnings: tuple[str, ...] = ()
    veto_reasons: tuple[str, ...] = ()
    metrics: dict[str, Any] = field(default_factory=dict)


def max_action(a: GateAction, b: GateAction) -> GateAction:
    return a if ACTION_SEVERITY[a] >= ACTION_SEVERITY[b] else b


def _is_financial_archetype(archetype: AccountingArchetype | str) -> bool:
    if isinstance(archetype, AccountingArchetype):
        return archetype == AccountingArchetype.FINANCIAL
    return str(archetype).upper() == AccountingArchetype.FINANCIAL.value


def _normalize_audit_opinion(opinion: AuditOpinionType | str | None) -> AuditOpinionType:
    if isinstance(opinion, AuditOpinionType):
        return opinion
    if opinion is None:
        return AuditOpinionType.UNKNOWN
    try:
        return AuditOpinionType(str(opinion).upper())
    except ValueError:
        return AuditOpinionType.UNKNOWN


def _is_benign_restatement_reason(reason: str | None) -> bool:
    if not reason:
        return False
    normalized = reason.strip().lower()
    return any(token in normalized for token in BENIGN_RESTATEMENT_REASONS)


def _flatten_item_text(item: Any) -> str:
    if isinstance(item, str):
        return item.lower()
    if isinstance(item, dict):
        parts = [str(v) for v in item.values() if v is not None]
        return " ".join(parts).lower()
    return str(item).lower()


def _short_term_interest_debt(period: FinancialPeriod) -> float:
    return max(0.0, float(period.short_term_debt)) + max(0.0, float(period.noncurrent_liab_1y))


def evaluate_cash_debt_paradox(
    periods: Sequence[FinancialPeriod],
    archetype: AccountingArchetype,
) -> RuleOutcome:
    """Rule 1: 存贷双高共振 (CASH_DEBT_PARADOX_RESONANCE).

    Detects high monetary funds coexisting with high short-term interest-bearing debt,
    abnormally low implied interest yield (< 1.2%), and a high non-cash-equivalent gap.
    Anti-false-positive guard: cash-rich companies with 6m+ time deposits have high
    implied interest yield (>= 1.5%) and low short-term debt and MUST NOT trigger.
    """
    if _is_financial_archetype(archetype) or not periods:
        return RuleOutcome(rule_id=RULE_CASH_DEBT_PARADOX, triggered=False)

    latest = periods[-1]
    latest_slot = infer_period_slot(
        getattr(latest, "period_type", ""),
        getattr(latest, "report_period", ""),
        getattr(latest, "fiscal_year_end_month", 12),
    )
    if latest_slot in {"Q1", "H1", "Q3"}:
        prev = select_prior_fy_period(periods, latest) or (periods[-2] if len(periods) >= 2 else None)
    else:
        prev = periods[-2] if len(periods) >= 2 else None

    monetary_funds = float(latest.monetary_funds)
    total_assets = float(latest.total_assets)
    if monetary_funds <= 0.0 or total_assets <= 0.0:
        return RuleOutcome(rule_id=RULE_CASH_DEBT_PARADOX, triggered=False)

    short_debt = _short_term_interest_debt(latest)
    cash_to_assets = monetary_funds / total_assets
    short_debt_to_assets = short_debt / total_assets
    short_debt_to_cash = short_debt / monetary_funds

    if prev is not None and float(prev.monetary_funds) > 0.0:
        avg_monetary_funds = (monetary_funds + float(prev.monetary_funds)) / 2.0
    else:
        avg_monetary_funds = monetary_funds

    ytd_annualize = period_annualize_factor(
        getattr(latest, "period_type", ""),
        getattr(latest, "report_period", ""),
        getattr(latest, "fiscal_year_end_month", 12),
    )

    annualized_interest = float(latest.interest_income) * ytd_annualize
    implied_yield = annualized_interest / avg_monetary_funds if avg_monetary_funds > 0.0 else 0.0
    cash_eq_end = float(latest.cash_and_equivalents_end)
    if cash_eq_end > 0.0:
        non_cash_gap = max(0.0, (monetary_funds - cash_eq_end) / monetary_funds)
    elif float(latest.restricted_cash) > 0.0:
        non_cash_gap = min(1.0, max(0.0, float(latest.restricted_cash) / monetary_funds))
    else:
        non_cash_gap = 0.0

    metrics = {
        "cash_to_assets": round(cash_to_assets, 4),
        "short_debt_to_assets": round(short_debt_to_assets, 4),
        "short_debt_to_cash": round(short_debt_to_cash, 4),
        "implied_interest_yield": round(implied_yield, 4),
        "non_cash_equivalent_gap": round(non_cash_gap, 4),
    }

    # Anti-false-positive guard: healthy cash-rich firms holding 6m+ time deposits
    # earn >= 1.5% implied yield and/or carry low short-term debt.
    if implied_yield >= 0.015:
        return RuleOutcome(rule_id=RULE_CASH_DEBT_PARADOX, triggered=False, metrics=metrics)

    high_cash = cash_to_assets >= 0.20
    high_short_debt = short_debt_to_assets >= 0.15 or short_debt_to_cash >= 0.50
    if not (high_cash and high_short_debt):
        return RuleOutcome(rule_id=RULE_CASH_DEBT_PARADOX, triggered=False, metrics=metrics)

    low_yield = implied_yield < 0.012
    high_gap = non_cash_gap >= 0.25

    if low_yield and high_gap:
        severe = implied_yield < 0.008 and non_cash_gap >= 0.40 and short_debt_to_cash >= 0.70
        msg = (
            f"Cash-debt paradox resonance: cash/assets={cash_to_assets:.1%}, "
            f"short_debt/cash={short_debt_to_cash:.1%}, implied_yield={implied_yield:.2%}, "
            f"non_cash_gap={non_cash_gap:.1%}"
        )
        if severe:
            return RuleOutcome(
                rule_id=RULE_CASH_DEBT_PARADOX,
                triggered=True,
                action=GateAction.VETO,
                fragility_points=35.0,
                veto_reasons=(msg,),
                metrics=metrics,
            )
        return RuleOutcome(
            rule_id=RULE_CASH_DEBT_PARADOX,
            triggered=True,
            action=GateAction.REDUCE,
            fragility_points=25.0,
            warnings=(msg,),
            metrics=metrics,
        )

    if low_yield:
        msg = (
            f"Cash-debt paradox warning: high cash ({cash_to_assets:.1%} of assets) and "
            f"short-term debt ({short_debt_to_cash:.1%} of cash) with low implied yield ({implied_yield:.2%})"
        )
        return RuleOutcome(
            rule_id=RULE_CASH_DEBT_PARADOX,
            triggered=True,
            action=GateAction.WATCH,
            fragility_points=15.0,
            warnings=(msg,),
            metrics=metrics,
        )

    return RuleOutcome(rule_id=RULE_CASH_DEBT_PARADOX, triggered=False, metrics=metrics)


def evaluate_profit_ocf_scissors(
    periods: Sequence[FinancialPeriod],
    archetype: AccountingArchetype,
) -> RuleOutcome:
    """Rule 2: 利润现金流背离 + 应收/存货剪刀差 (PROFIT_OCF_SCISSORS).

    Triggers when deducted net profit is positive/growing while multi-period
    OCF / deducted_net_profit < 0.5 AND (AR + contract_assets + inventory)
    growth significantly exceeds revenue growth.
    """
    if _is_financial_archetype(archetype) or len(periods) < 2:
        return RuleOutcome(rule_id=RULE_PROFIT_OCF_SCISSORS, triggered=False)

    annual_periods = select_annual_periods(periods)
    if len(annual_periods) >= 2:
        comparable = annual_periods
    else:
        comparable = select_same_slot_periods(periods, periods[-1])
        if len(comparable) < 2:
            return RuleOutcome(rule_id=RULE_PROFIT_OCF_SCISSORS, triggered=False)
    window = comparable[-3:] if len(comparable) >= 3 else comparable[-2:]
    curr = comparable[-1]
    prev = comparable[-2]

    curr_dnp = float(curr.deducted_net_profit)
    if curr_dnp <= 0.0:
        return RuleOutcome(rule_id=RULE_PROFIT_OCF_SCISSORS, triggered=False)

    sum_dnp = sum(float(p.deducted_net_profit) for p in window)
    sum_ocf = sum(float(p.ocf) for p in window)
    if sum_dnp <= 0.0:
        return RuleOutcome(rule_id=RULE_PROFIT_OCF_SCISSORS, triggered=False)

    ocf_to_dnp = sum_ocf / sum_dnp

    wc_curr = (
        max(0.0, float(curr.accounts_receivable))
        + max(0.0, float(curr.contract_assets))
        + max(0.0, float(curr.inventory))
    )
    wc_prev = (
        max(0.0, float(prev.accounts_receivable))
        + max(0.0, float(prev.contract_assets))
        + max(0.0, float(prev.inventory))
    )
    rev_curr = float(curr.revenue)
    rev_prev = float(prev.revenue)

    if wc_prev <= 0.0 or rev_prev <= 0.0:
        return RuleOutcome(rule_id=RULE_PROFIT_OCF_SCISSORS, triggered=False)

    wc_growth = (wc_curr - wc_prev) / wc_prev
    rev_growth = (rev_curr - rev_prev) / rev_prev
    scissors_gap = wc_growth - rev_growth

    metrics = {
        "multi_period_ocf_to_deducted_np": round(ocf_to_dnp, 4),
        "wc_growth": round(wc_growth, 4),
        "revenue_growth": round(rev_growth, 4),
        "scissors_gap": round(scissors_gap, 4),
    }

    if ocf_to_dnp < 0.50 and scissors_gap >= 0.15 and wc_growth > 0.10:
        severe = ocf_to_dnp < 0.25 or scissors_gap >= 0.30
        msg = (
            f"Profit-OCF divergence with AR/inventory scissors: "
            f"OCF/deducted_NP={ocf_to_dnp:.2f}, WC growth={wc_growth:.1%} vs "
            f"revenue growth={rev_growth:.1%} (gap={scissors_gap:+.1%})"
        )
        return RuleOutcome(
            rule_id=RULE_PROFIT_OCF_SCISSORS,
            triggered=True,
            action=GateAction.REDUCE if severe else GateAction.WATCH,
            fragility_points=25.0 if severe else 15.0,
            warnings=(msg,),
            metrics=metrics,
        )

    return RuleOutcome(rule_id=RULE_PROFIT_OCF_SCISSORS, triggered=False, metrics=metrics)


def _filter_pit_governance_items(
    items: Sequence[Any] | None,
    decision_at: str | None,
) -> list[Any]:
    if not items:
        return []
    if not decision_at:
        return list(items)
    eligible: list[Any] = []
    for item in items:
        if isinstance(item, dict):
            item_dt = (
                item.get("known_at")
                or item.get("published_at")
                or item.get("date")
                or item.get("announcement_date")
                or item.get("announcementDate")
                or item.get("NOTICE_DATE")
            )
            if item_dt and not is_pit_available(str(item_dt), decision_at):
                continue
        eligible.append(item)
    return eligible


def evaluate_audit_restatement_regulatory(
    periods: Sequence[FinancialPeriod],
    governance: GovernanceSnapshot,
    decision_at: str | None = None,
) -> RuleOutcome:
    """Rule 3: 审计、重述与监管红线 (AUDIT_RESTATEMENT_REGULATORY).

    Checks non-standard audit opinions, non-benign negative financial restatements
    (ignoring common_control_merger / accounting_standard_change), recent auditor
    changes, exchange inquiry letters, and regulatory measures.
    """
    action = GateAction.PASS
    fragility = 0.0
    warnings: list[str] = []
    veto_reasons: list[str] = []
    metrics: dict[str, Any] = {}

    if periods:
        latest = periods[-1]
        opinion = _normalize_audit_opinion(latest.audit_opinion)
        metrics["audit_opinion"] = opinion.value

        if opinion in {
            AuditOpinionType.QUALIFIED,
            AuditOpinionType.ADVERSE,
            AuditOpinionType.DISCLAIMER,
        }:
            action = max_action(action, GateAction.VETO)
            fragility += 40.0
            veto_reasons.append(f"Non-standard audit opinion: {opinion.value}")
        elif opinion == AuditOpinionType.UNQUALIFIED_WITH_EMPHASIS:
            action = max_action(action, GateAction.WATCH)
            fragility += 15.0
            warnings.append("Audit opinion includes emphasis-of-matter paragraph")

        # Check negative restatements across recent periods (latest 2)
        for p in periods[-2:]:
            eq_diff = float(p.restatement_equity_diff)
            np_diff = float(p.restatement_net_profit_diff)
            if eq_diff < 0.0 or np_diff < 0.0:
                if _is_benign_restatement_reason(p.restatement_reason):
                    metrics["benign_restatement_ignored"] = p.restatement_reason
                    continue

                eq_ratio = abs(eq_diff) / abs(float(p.parent_equity)) if float(p.parent_equity) != 0.0 else 0.0
                np_ratio = abs(np_diff) / abs(float(p.net_profit_parent)) if float(p.net_profit_parent) != 0.0 else 0.0
                metrics["restatement_equity_diff"] = eq_diff
                metrics["restatement_net_profit_diff"] = np_diff

                severe_restatement = (
                    (eq_diff < 0.0 and eq_ratio >= 0.20)
                    or (np_diff < 0.0 and np_ratio >= 0.30)
                )
                material_restatement = (
                    (eq_diff < 0.0 and (eq_ratio >= 0.05 or float(p.parent_equity) == 0.0))
                    or (np_diff < 0.0 and (np_ratio >= 0.10 or float(p.net_profit_parent) == 0.0))
                )
                reason_note = p.restatement_reason or "unspecified"
                msg = (
                    f"Negative financial restatement in {p.report_period} "
                    f"(equity_diff={eq_diff:.2f}, net_profit_diff={np_diff:.2f}, reason={reason_note})"
                )
                if severe_restatement:
                    action = max_action(action, GateAction.VETO)
                    fragility += 35.0
                    veto_reasons.append(msg)
                elif material_restatement:
                    action = max_action(action, GateAction.REDUCE)
                    fragility += 25.0
                    warnings.append(msg)
                else:
                    action = max_action(action, GateAction.WATCH)
                    fragility += 10.0
                    warnings.append(msg)

    if governance.auditor_changed_recently:
        metrics["auditor_changed_recently"] = True
        if action == GateAction.WATCH:
            action = max_action(action, GateAction.REDUCE)
        else:
            action = max_action(action, GateAction.WATCH)
        fragility += 12.0
        warnings.append("Auditor changed recently")

    pit_inquiries = _filter_pit_governance_items(governance.inquiry_letters, decision_at)
    inquiry_count = len(pit_inquiries)
    if inquiry_count > 0:
        metrics["inquiry_letters_count"] = inquiry_count
        if inquiry_count >= 2:
            action = max_action(action, GateAction.REDUCE)
            fragility += 20.0
        else:
            action = max_action(action, GateAction.WATCH)
            fragility += 10.0
        warnings.append(f"Exchange inquiry letters received ({inquiry_count})")

    measures = _filter_pit_governance_items(governance.regulatory_measures, decision_at)
    if measures:
        metrics["regulatory_measures_count"] = len(measures)
        severe_measures: list[str] = []
        other_measures: list[str] = []
        for item in measures:
            text = _flatten_item_text(item)
            item_type = str(item.get("type", "")).strip().lower() if isinstance(item, dict) else ""
            _is_negated_inv = any(
                neg in text
                for neg in (
                    "no investigation",
                    "not under investigation",
                    "closed investigation",
                    "investigation closed",
                    "no regulatory action",
                    "未立案",
                    "不予立案",
                    "撤销立案",
                )
            )
            if item_type == "pcar" or (
                not _is_negated_inv and any(kw in text for kw in VETO_REGULATORY_KEYWORDS)
            ):
                severe_measures.append(text)
            else:
                other_measures.append(text)

        if severe_measures:
            action = max_action(action, GateAction.VETO)
            fragility += 40.0
            veto_reasons.append(
                f"Severe regulatory measure (public condemnation / filing investigation): "
                f"{'; '.join(severe_measures[:2])}"
            )
        if other_measures:
            if len(other_measures) >= 2:
                action = max_action(action, GateAction.REDUCE)
                fragility += 20.0
            else:
                action = max_action(action, GateAction.WATCH)
                fragility += 12.0
            warnings.append(f"Regulatory supervisory measures on record ({len(other_measures)})")

    triggered = action != GateAction.PASS
    return RuleOutcome(
        rule_id=RULE_AUDIT_RESTATEMENT_REGULATORY,
        triggered=triggered,
        action=action,
        fragility_points=fragility,
        warnings=tuple(warnings),
        veto_reasons=tuple(veto_reasons),
        metrics=metrics,
    )


def evaluate_balance_sheet_st_redline(
    periods: Sequence[FinancialPeriod],
    governance: GovernanceSnapshot,
    archetype: AccountingArchetype,
) -> RuleOutcome:
    """Rule 4: 表内破产与 *ST 退市红线 (BALANCE_SHEET_ST_REDLINE).

    Triggers VETO on *ST / delisting risk flags or negative parent equity.
    For non-financial archetypes, also detects cash-to-short-debt collapse (< 0.35)
    combined with high debt-to-assets (> 75%).
    """
    action = GateAction.PASS
    fragility = 0.0
    warnings: list[str] = []
    veto_reasons: list[str] = []
    metrics: dict[str, Any] = {}

    if governance.is_st:
        metrics["is_st"] = True
        action = max_action(action, GateAction.VETO)
        fragility += 45.0
        veto_reasons.append("Stock carries ST/*ST delisting risk designation")

    if governance.delist_risk_flags:
        metrics["delist_risk_flags"] = list(governance.delist_risk_flags)
        action = max_action(action, GateAction.VETO)
        fragility += 45.0
        veto_reasons.append(f"Delisting risk flags active: {', '.join(governance.delist_risk_flags)}")

    if periods:
        latest = periods[-1]
        if float(latest.parent_equity) < 0.0:
            metrics["parent_equity"] = float(latest.parent_equity)
            action = max_action(action, GateAction.VETO)
            fragility += 45.0
            veto_reasons.append(f"Negative parent equity ({float(latest.parent_equity):.2f})")

        # Skip industrial debt-to-assets and cash-to-short-debt checks for FINANCIAL archetype
        if not _is_financial_archetype(archetype):
            total_assets = float(latest.total_assets)
            total_liabilities = float(latest.total_liabilities)
            short_debt = _short_term_interest_debt(latest)
            debt_to_assets = (total_liabilities / total_assets) if total_assets > 0.0 else 0.0
            if total_assets > 0.0:
                metrics["debt_to_assets"] = round(debt_to_assets, 4)

            if total_assets > 0.0 and short_debt > 0.0:
                cash_available = (
                    float(latest.cash_and_equivalents_end)
                    if float(latest.cash_and_equivalents_end) > 0.0
                    else float(latest.monetary_funds)
                )
                cash_to_short_debt = cash_available / short_debt
                metrics["cash_to_short_debt"] = round(cash_to_short_debt, 4)

                if cash_to_short_debt < 0.35 and debt_to_assets > 0.75:
                    msg = (
                        f"Balance sheet liquidity collapse: cash/short_debt={cash_to_short_debt:.2f}, "
                        f"debt/assets={debt_to_assets:.1%}"
                    )
                    if cash_to_short_debt < 0.15 or debt_to_assets > 0.85:
                        action = max_action(action, GateAction.VETO)
                        fragility += 40.0
                        veto_reasons.append(msg)
                    else:
                        action = max_action(action, GateAction.REDUCE)
                        fragility += 28.0
                        warnings.append(msg)

            # High-leverage loss fallback when short-term debt detail is unavailable
            if (
                total_assets > 0.0
                and short_debt <= 0.0
                and debt_to_assets >= 0.85
                and float(latest.net_profit_parent) < 0.0
                and float(latest.ocf) < 0.0
            ):
                msg = (
                    f"Severe leverage distress without short-debt disclosure: "
                    f"debt/assets={debt_to_assets:.1%}, net_profit={float(latest.net_profit_parent):.2f}, "
                    f"ocf={float(latest.ocf):.2f}"
                )
                action = max_action(action, GateAction.REDUCE)
                fragility += 25.0
                warnings.append(msg)

            # Non-ST distressed multi-year loss + rapid parent equity erosion / revenue collapse
            fy_periods = select_annual_periods(periods)
            if len(fy_periods) >= 2:
                fy_prev, fy_curr = fy_periods[-2], fy_periods[-1]
                latest_is_newer_interim = (
                    period_sort_key(latest.report_period) > period_sort_key(fy_curr.report_period)
                )
                consec_2y_loss = (
                    float(fy_prev.net_profit_parent) < 0.0
                    and float(fy_curr.net_profit_parent) < 0.0
                )
                ongoing_loss = (not latest_is_newer_interim) or float(latest.net_profit_parent) < 0.0

                if consec_2y_loss and ongoing_loss:
                    eq_candidates = [
                        float(p.parent_equity)
                        for p in periods[-4:]
                        if float(p.parent_equity) > 0.0
                    ]
                    peak_eq = max(eq_candidates) if eq_candidates else 0.0
                    latest_eq = float(latest.parent_equity)
                    eq_drawdown = (
                        max(0.0, (peak_eq - latest_eq) / peak_eq)
                        if peak_eq > 0.0 and latest_eq >= 0.0
                        else 0.0
                    )

                    fy_revs = [float(p.revenue) for p in fy_periods[-3:] if float(p.revenue) > 0.0]
                    peak_fy_rev = max(fy_revs) if fy_revs else 0.0
                    curr_fy_rev = float(fy_curr.revenue)
                    rev_drawdown = (
                        max(0.0, (peak_fy_rev - curr_fy_rev) / peak_fy_rev)
                        if peak_fy_rev > 0.0
                        else 0.0
                    )

                    cum_2y_loss = abs(float(fy_prev.net_profit_parent) + float(fy_curr.net_profit_parent))
                    loss_to_equity = (cum_2y_loss / latest_eq) if latest_eq > 0.0 else 0.0
                    ocf_distressed = float(latest.ocf) <= 0.0 or float(fy_curr.ocf) <= 0.0

                    metrics["consecutive_fy_loss"] = True
                    metrics["equity_drawdown_from_peak"] = round(eq_drawdown, 4)
                    metrics["revenue_drawdown_from_peak"] = round(rev_drawdown, 4)
                    metrics["cum_2y_loss_to_equity"] = round(loss_to_equity, 4)

                    severe_distress = (
                        (eq_drawdown >= 0.40 and (ocf_distressed or rev_drawdown >= 0.35))
                        or (debt_to_assets >= 0.75 and eq_drawdown >= 0.30 and ocf_distressed)
                    )
                    material_distress = (
                        eq_drawdown >= 0.25
                        or (loss_to_equity >= 0.35 and (ocf_distressed or rev_drawdown >= 0.20))
                        or (debt_to_assets >= 0.70 and ocf_distressed and rev_drawdown >= 0.20)
                    )

                    if severe_distress:
                        msg = (
                            f"Non-ST severe financial distress: consecutive FY losses with "
                            f"equity drawdown={eq_drawdown:.1%}, rev drawdown={rev_drawdown:.1%}, "
                            f"debt/assets={debt_to_assets:.1%}"
                        )
                        action = max_action(action, GateAction.VETO)
                        fragility += 38.0
                        veto_reasons.append(msg)
                    elif material_distress:
                        msg = (
                            f"Non-ST sustained loss distress: consecutive FY losses with "
                            f"equity drawdown={eq_drawdown:.1%}, 2Y loss/equity={loss_to_equity:.1%}, "
                            f"rev drawdown={rev_drawdown:.1%}"
                        )
                        action = max_action(action, GateAction.REDUCE)
                        fragility += 25.0
                        warnings.append(msg)
                    elif ocf_distressed and rev_drawdown >= 0.10:
                        msg = (
                            f"Consecutive FY losses with negative OCF and revenue contraction "
                            f"(rev drawdown={rev_drawdown:.1%})"
                        )
                        action = max_action(action, GateAction.WATCH)
                        fragility += 14.0
                        warnings.append(msg)

    triggered = action != GateAction.PASS
    return RuleOutcome(
        rule_id=RULE_BALANCE_SHEET_ST_REDLINE,
        triggered=triggered,
        action=action,
        fragility_points=fragility,
        warnings=tuple(warnings),
        veto_reasons=tuple(veto_reasons),
        metrics=metrics,
    )


def evaluate_pledge_lockup_governance(
    periods: Sequence[FinancialPeriod],
    governance: GovernanceSnapshot,
    archetype: AccountingArchetype,
) -> RuleOutcome:
    """Rule 5: 股东治理与流动性冲击 (PLEDGE_LOCKUP_GOVERNANCE).

    Detects:
    - High share pledge (>= 50% or >= 20% near liquidation) with 60d drawdown feedback loop
    - Massive 30d/90d lockup unlock (>= 20% float or >= 15x ADV) + major holder reduction
    - High other receivables / total_assets >= 10% (shareholder tunneling signal)
    """
    action = GateAction.PASS
    fragility = 0.0
    warnings: list[str] = []
    veto_reasons: list[str] = []
    metrics: dict[str, Any] = {}

    pledge_pct = float(governance.pledge_ratio_pct)
    near_liq_pct = float(governance.pledge_near_liquidation_pct)
    dd_60d = abs(float(governance.price_drawdown_60d_pct))

    high_pledge = pledge_pct >= 50.0 or near_liq_pct >= 20.0
    if high_pledge:
        metrics["pledge_ratio_pct"] = pledge_pct
        metrics["pledge_near_liquidation_pct"] = near_liq_pct
        metrics["price_drawdown_60d_pct"] = dd_60d

        if (near_liq_pct >= 20.0 and dd_60d >= 25.0) or (pledge_pct >= 70.0 and dd_60d >= 30.0):
            action = max_action(action, GateAction.VETO)
            fragility += 35.0
            veto_reasons.append(
                f"Share pledge liquidation spiral: pledge={pledge_pct:.1f}%, "
                f"near_liquidation={near_liq_pct:.1f}%, 60d_drawdown={dd_60d:.1f}%"
            )
        elif dd_60d >= 20.0:
            action = max_action(action, GateAction.REDUCE)
            fragility += 25.0
            warnings.append(
                f"High pledge with drawdown feedback loop: pledge={pledge_pct:.1f}%, "
                f"near_liquidation={near_liq_pct:.1f}%, 60d_drawdown={dd_60d:.1f}%"
            )
        else:
            action = max_action(action, GateAction.WATCH)
            fragility += 15.0
            warnings.append(
                f"Elevated shareholder pledge ratio: pledge={pledge_pct:.1f}%, "
                f"near_liquidation={near_liq_pct:.1f}%"
            )

    unlock_30d = float(governance.lockup_unlock_30d_pct)
    unlock_90d = float(governance.lockup_unlock_90d_pct)
    unlock_adv = float(governance.lockup_unlock_adv_multiple)
    holder_reduction = float(governance.major_holder_reduction_pct)

    massive_unlock = unlock_30d >= 20.0 or unlock_90d >= 20.0 or unlock_adv >= 15.0
    if massive_unlock:
        metrics["lockup_unlock_30d_pct"] = unlock_30d
        metrics["lockup_unlock_90d_pct"] = unlock_90d
        metrics["lockup_unlock_adv_multiple"] = unlock_adv
        metrics["major_holder_reduction_pct"] = holder_reduction

        if holder_reduction >= 2.0:
            action = max_action(action, GateAction.REDUCE)
            fragility += 22.0
            warnings.append(
                f"Massive lockup unlock (30d={unlock_30d:.1f}%, 90d={unlock_90d:.1f}%, "
                f"ADV={unlock_adv:.1f}x) compounded by major holder reduction ({holder_reduction:.1f}%)"
            )
        else:
            action = max_action(action, GateAction.WATCH)
            fragility += 12.0
            warnings.append(
                f"Massive lockup unlock overhang (30d={unlock_30d:.1f}%, 90d={unlock_90d:.1f}%, "
                f"ADV={unlock_adv:.1f}x)"
            )
    elif holder_reduction >= 5.0:
        metrics["major_holder_reduction_pct"] = holder_reduction
        action = max_action(action, GateAction.WATCH)
        fragility += 10.0
        warnings.append(f"Significant major holder reduction ({holder_reduction:.1f}%)")

    if periods and not _is_financial_archetype(archetype):
        latest = periods[-1]
        total_assets = float(latest.total_assets)
        other_rec = max(0.0, float(latest.other_receivables))
        if total_assets > 0.0:
            other_rec_ratio = other_rec / total_assets
            metrics["other_receivables_to_assets"] = round(other_rec_ratio, 4)
            if other_rec_ratio >= 0.20:
                action = max_action(action, GateAction.VETO)
                fragility += 35.0
                veto_reasons.append(
                    f"Severe shareholder tunneling signal: other_receivables/assets={other_rec_ratio:.1%}"
                )
            elif other_rec_ratio >= 0.10:
                action = max_action(action, GateAction.REDUCE)
                fragility += 22.0
                warnings.append(
                    f"Elevated other receivables (tunneling risk): other_receivables/assets={other_rec_ratio:.1%}"
                )

    triggered = action != GateAction.PASS
    return RuleOutcome(
        rule_id=RULE_PLEDGE_LOCKUP_GOVERNANCE,
        triggered=triggered,
        action=action,
        fragility_points=fragility,
        warnings=tuple(warnings),
        veto_reasons=tuple(veto_reasons),
        metrics=metrics,
    )


def run_all_quant_rules(
    ledger: CanonicalFinancialLedger,
    periods: Sequence[FinancialPeriod],
    decision_at: str | None = None,
) -> list[RuleOutcome]:
    """Execute all 5 quantitative survival & governance rules deterministically."""
    return [
        evaluate_cash_debt_paradox(periods, ledger.archetype),
        evaluate_profit_ocf_scissors(periods, ledger.archetype),
        evaluate_audit_restatement_regulatory(periods, ledger.governance, decision_at=decision_at),
        evaluate_balance_sheet_st_redline(periods, ledger.governance, ledger.archetype),
        evaluate_pledge_lockup_governance(periods, ledger.governance, ledger.archetype),
    ]
