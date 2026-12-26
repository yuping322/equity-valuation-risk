"""Market-specific (CN/HK/US) and Off-BS/Governance forensic rules engine (TDD v3.1).

Pure deterministic Python module:
- Loads versioned JSON market rule packs (`market_rules_{cn,hk,us}.json`) dynamically
  based on ``ledger.market``.
- Evaluates cross-market Off-BS & Governance killer rules (disguised debt via minority
  equity, CIP stagnation, supply-chain payable surge, auditor tier downgrade, CFO
  turnover, M&A earnout cliff).
- Reuses ``core.capital_allocation.dividend_quality.evaluate_dividend_quality`` for
  ``hk_004`` (debt-funded dividend trap) without duplicating dividend FCF coverage math.
- Applies the Haier/Dongpeng cross-border cash pool / spread-management anti-false-positive
  whitelist to downgrade benign cash-debt paradox / short-debt alerts to ``info``.
"""

from __future__ import annotations

from equity_valuation_risk.common.numerics import shanghai_today_iso
import json
import math
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from equity_valuation_risk.common.paths import deep_research_rules_dir
from equity_valuation_risk.core.capital_allocation.dividend_quality import (
    AnnualCapitalFlowPoint,
    evaluate_dividend_quality,
)
from equity_valuation_risk.common.numerics import (
    period_sort_key,
    select_annual_periods,
    select_same_slot_periods,
)
from equity_valuation_risk.core.ledger import (
    CanonicalFinancialLedger,
    is_pit_available,
)
from equity_valuation_risk.common.numerics import safe_float, safe_int

MARKET_FORENSICS_SCHEMA_VERSION = "3.1.0"
WHITELIST_REASON_CASH_POOL = "cross_border_cash_pool_or_spread_mgmt"

ACTION_RANK: dict[str, int] = {
    "PASS": 0,
    "WATCH": 1,
    "DEGRADED": 1,
    "NOT_EVALUATED": 1,
    "REDUCE": 2,
    "VETO": 3,
}

AUDITOR_TIER_RANK: dict[str, int] = {
    "big4": 1,
    "tier1": 1,
    "tier_1": 1,
    "1": 1,
    "tier2": 2,
    "tier_2": 2,
    "top10": 2,
    "2": 2,
    "tier3": 3,
    "tier_3": 3,
    "small": 3,
    "local": 3,
    "3": 3,
    "tier4": 4,
    "4": 4,
}

CASH_DEBT_FLAG_TOKENS: tuple[str, ...] = (
    "cash_debt_paradox",
    "short_debt",
    "st_debt",
    "fq_debt_001",
    "存贷双高",
    "短债",
)


def _max_action(a: str, b: str) -> str:
    na = str(a or "PASS").strip().upper() or "PASS"
    nb = str(b or "PASS").strip().upper() or "PASS"
    ra = ACTION_RANK.get(na, 1)
    rb = ACTION_RANK.get(nb, 1)
    return na if ra >= rb else nb


def _safe_div(num: float | None, den: float | None) -> float | None:
    if num is None or den is None or den == 0.0:
        return None
    val = num / den
    return val if math.isfinite(val) else None


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return math.isfinite(float(value)) and float(value) != 0.0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y"}
    return False


def _get_attr(obj: Any, *names: str, default: Any = None) -> Any:
    """Defensively read attribute/key from dataclass, object, dict, or nested extra/metadata."""
    if obj is None:
        return default

    for name in names:
        if isinstance(obj, dict):
            if name in obj and obj[name] is not None:
                return obj[name]
        else:
            val = getattr(obj, name, None)
            if val is not None:
                return val

    for container_name in ("extra", "metadata", "market_signals", "extensions"):
        container = (
            obj.get(container_name)
            if isinstance(obj, dict)
            else getattr(obj, container_name, None)
        )
        if isinstance(container, dict):
            for name in names:
                if name in container and container[name] is not None:
                    return container[name]
    return default


def _get_float(obj: Any, *names: str, default: float | None = None) -> float | None:
    raw = _get_attr(obj, *names, default=None)
    val = _to_float(raw)
    return val if val is not None else default


def _period_cash(period: Any) -> float | None:
    mf = _get_float(period, "monetary_funds", "cash")
    ce = _get_float(period, "cash_and_equivalents_end", "cash_and_equivalents")
    if mf is not None and mf > 0:
        return mf
    if ce is not None and ce > 0:
        return ce
    return mf if mf is not None else ce


def _period_short_debt(period: Any) -> float:
    st = max(0.0, _get_float(period, "short_term_debt", default=0.0) or 0.0)
    nc1y = max(0.0, _get_float(period, "noncurrent_liab_1y", default=0.0) or 0.0)
    return st + nc1y


def _period_total_debt(period: Any) -> float:
    explicit = _get_float(period, "total_debt")
    if explicit is not None and explicit > 0:
        return explicit
    return (
        _period_short_debt(period)
        + max(0.0, _get_float(period, "long_term_debt", default=0.0) or 0.0)
        + max(0.0, _get_float(period, "bonds_payable", default=0.0) or 0.0)
        + max(0.0, _get_float(period, "lease_liabilities", default=0.0) or 0.0)
    )


def _extract_year(date_str: str | None) -> int | None:
    if not date_str:
        return None
    text = str(date_str).strip()
    if len(text) >= 4 and text[:4].isdigit():
        return int(text[:4])
    return None


def _flatten_text(items: Any) -> str:
    if items is None:
        return ""
    if isinstance(items, str):
        return items.lower()
    if isinstance(items, dict):
        return " ".join(_flatten_text(v) for v in items.values())
    if isinstance(items, (list, tuple, set)):
        return " ".join(_flatten_text(v) for v in items)
    return str(items).lower()


def _load_market_rules(market: str, rules_dir: Path | None = None) -> tuple[dict[str, Any], str]:
    base_dir = rules_dir if rules_dir is not None else deep_research_rules_dir()
    normalized = str(market or "CN").strip().upper()
    path = base_dir / f"market_rules_{normalized.lower()}.json"
    if not path.exists():
        return {}, MARKET_FORENSICS_SCHEMA_VERSION
    payload = json.loads(path.read_text(encoding="utf-8"))
    version = str(payload.get("rules_version") or MARKET_FORENSICS_SCHEMA_VERSION)
    return dict(payload.get("rules") or {}), version


def _select_pit_periods(ledger: Any, decision_at: str | None) -> list[Any]:
    effective_as_of = decision_at or _get_attr(ledger, "as_of")
    if isinstance(ledger, CanonicalFinancialLedger) and effective_as_of:
        return ledger.pit_periods(str(effective_as_of))

    raw_periods = _get_attr(ledger, "periods", default=[]) or []
    eligible: list[Any] = []
    for p in raw_periods:
        known_at = str(_get_attr(p, "known_at", default="") or "")
        if effective_as_of and known_at and not is_pit_available(known_at, str(effective_as_of)):
            continue
        eligible.append(p)
    return sorted(
        eligible,
        key=lambda p: period_sort_key(_get_attr(p, "report_period", "period", default="")),
    )


def _select_annual_periods(periods: Sequence[Any]) -> list[Any]:
    annual = select_annual_periods(periods)
    if len(annual) >= 2:
        return annual
    if periods:
        same_slot = select_same_slot_periods(periods, periods[-1])
        if len(same_slot) >= 2:
            return same_slot
    return annual


def _make_flag(
    *,
    rule_id: str,
    source: str,
    market: str,
    category: str,
    title: str,
    severity: str,
    action: str,
    description: str,
    evidence: dict[str, Any],
    whitelist_reason: str | None = None,
) -> dict[str, Any]:
    flag: dict[str, Any] = {
        "rule_id": rule_id,
        "source": source,
        "market": market,
        "category": category,
        "title": title,
        "severity": severity,
        "action": action,
        "description": description,
        "evidence": evidence,
    }
    if whitelist_reason is not None:
        flag["whitelist_reason"] = whitelist_reason
    return flag


def _is_earnout_expiring(
    ledger: Any,
    gov: Any,
    latest: Any,
    effective_decision_at: str | None,
    window_months: int = 12,
) -> tuple[bool, dict[str, Any]]:
    for obj in (gov, latest, ledger):
        if _to_bool(_get_attr(obj, "ma_earnout_expiring_window", "earnout_expiring_within_12m")):
            return True, {"trigger": "explicit_earnout_window_flag"}
        months_rem = _get_float(obj, "earnout_months_remaining", "ma_earnout_months_remaining")
        if months_rem is not None and -6.0 <= months_rem <= float(window_months):
            return True, {"earnout_months_remaining": months_rem}
        end_year = _get_float(obj, "ma_earnout_end_year", "earnout_end_year")
        as_of_year = _extract_year(effective_decision_at) or _extract_year(
            _get_attr(latest, "report_period")
        )
        if (
            end_year is not None
            and as_of_year is not None
            and int(as_of_year) <= int(end_year) <= int(as_of_year) + 1
        ):
            return True, {"ma_earnout_end_year": int(end_year), "as_of_year": int(as_of_year)}
    return False, {}


def _evaluate_offbs_and_governance(
    ledger: Any,
    periods: Sequence[Any],
    annual_periods: Sequence[Any],
    *,
    market: str,
    effective_decision_at: str | None,
) -> list[dict[str, Any]]:
    flags: list[dict[str, Any]] = []
    gov = _get_attr(ledger, "governance")
    latest = periods[-1] if periods else None

    # 1. Disguised debt via minority equity (明股实债):
    # minority_equity / total_equity >= 0.20 AND minority_profit / total_ni <= 0.05 for 2Y
    if len(annual_periods) >= 2:
        tail2 = annual_periods[-2:]
        disguised_points: list[dict[str, Any]] = []
        for p in tail2:
            min_eq = _get_float(p, "minority_equity", "non_controlling_interest")
            min_ni = _get_float(p, "minority_profit", "minority_net_income", "nci_net_income")
            parent_eq = _get_float(p, "parent_equity", "equity")
            parent_ni = _get_float(p, "net_profit_parent", "net_income")
            tot_eq = _get_float(p, "total_equity")
            if tot_eq is None and parent_eq is not None and min_eq is not None:
                tot_eq = parent_eq + min_eq
            tot_ni = _get_float(p, "total_net_income", "total_ni")
            if tot_ni is None and parent_ni is not None and min_ni is not None:
                tot_ni = parent_ni + min_ni

            if (
                min_eq is not None
                and min_ni is not None
                and tot_eq is not None
                and tot_eq > 0
                and tot_ni is not None
                and tot_ni > 0
            ):
                eq_ratio = min_eq / tot_eq
                ni_ratio = min_ni / tot_ni
                if eq_ratio >= 0.20 and ni_ratio <= 0.05:
                    disguised_points.append(
                        {
                            "period": _get_attr(p, "report_period", "period", default=""),
                            "minority_equity_ratio": round(eq_ratio, 4),
                            "minority_profit_ratio": round(ni_ratio, 4),
                        }
                    )
        if len(disguised_points) == 2:
            flags.append(
                _make_flag(
                    rule_id="offbs_001",
                    source="offbs_governance",
                    market=market,
                    category="off_balance_sheet_debt",
                    title="疑似明股实债（少数股东权益高但损益占比极低）",
                    severity="high",
                    action="REDUCE",
                    description=(
                        "连续2年少数股东权益占比 >= 20% 且少数股东损益占比 <= 5%，"
                        "存在表外明股实债融资风险。"
                    ),
                    evidence={"periods": disguised_points},
                )
            )

    # 2. CIP stagnation: cip / fixed_assets > 0.40
    if latest is not None:
        cip = _get_float(latest, "cip", "construction_in_progress")
        fixed_assets = _get_float(latest, "fixed_assets", "ppe", "property_plant_equipment")
        cip_ratio = _safe_div(cip, fixed_assets) if (fixed_assets is not None and fixed_assets > 0) else None
        if cip_ratio is not None and cip_ratio > 0.40:
            flags.append(
                _make_flag(
                    rule_id="offbs_002",
                    source="offbs_governance",
                    market=market,
                    category="asset_quality_capex",
                    title="在建工程滞留异常（CIP/固定资产 > 40%）",
                    severity="high",
                    action="REDUCE",
                    description=(
                        f"最新报告期 CIP/固定资产 = {cip_ratio:.1%}（阈值 > 40%），"
                        "需核查延迟转固少计折旧或虚增资产风险。"
                    ),
                    evidence={
                        "period": _get_attr(latest, "report_period", "period", default=""),
                        "cip": cip,
                        "fixed_assets": fixed_assets,
                        "cip_to_fixed_assets": round(cip_ratio, 4),
                    },
                )
            )

    # 3. Supply-chain payable surge: (notes_payable + accounts_payable) / cogs +20pct YoY
    if len(annual_periods) >= 2:
        prev_p, curr_p = annual_periods[-2], annual_periods[-1]
        np_curr = _get_float(curr_p, "notes_payable")
        ap_curr = _get_float(curr_p, "accounts_payable")
        cogs_curr = _get_float(curr_p, "cogs", "operating_cost", "cost_of_revenue")
        np_prev = _get_float(prev_p, "notes_payable")
        ap_prev = _get_float(prev_p, "accounts_payable")
        cogs_prev = _get_float(prev_p, "cogs", "operating_cost", "cost_of_revenue")

        if (
            (np_curr is not None or ap_curr is not None)
            and (np_prev is not None or ap_prev is not None)
            and cogs_curr is not None
            and cogs_curr > 0
            and cogs_prev is not None
            and cogs_prev > 0
        ):
            ratio_curr = ((np_curr or 0.0) + (ap_curr or 0.0)) / cogs_curr
            ratio_prev = ((np_prev or 0.0) + (ap_prev or 0.0)) / cogs_prev
            delta = ratio_curr - ratio_prev
            if delta >= 0.20:
                flags.append(
                    _make_flag(
                        rule_id="offbs_003",
                        source="offbs_governance",
                        market=market,
                        category="supply_chain_financing",
                        title="供应链应付账款/票据占营业成本激增（+20pct YoY）",
                        severity="high",
                        action="REDUCE",
                        description=(
                            f"(应付票据+应付账款)/营业成本同比上升 {delta * 100:.1f} 个百分点"
                            f"（{ratio_prev:.1%} -> {ratio_curr:.1%}），存在隐性供应链融资或拖欠货款风险。"
                        ),
                        evidence={
                            "prior_period": _get_attr(prev_p, "report_period", "period", default=""),
                            "current_period": _get_attr(curr_p, "report_period", "period", default=""),
                            "prior_ratio": round(ratio_prev, 4),
                            "current_ratio": round(ratio_curr, 4),
                            "delta_pct_points": round(delta * 100.0, 2),
                        },
                    )
                )

    # 4. Auditor tier downgrade (HIGH)
    auditor_downgrade = _to_bool(_get_attr(gov, "auditor_tier_downgrade")) or _to_bool(
        _get_attr(ledger, "auditor_tier_downgrade")
    )
    prior_tier = _get_attr(gov, "prior_auditor_tier") or _get_attr(ledger, "prior_auditor_tier")
    curr_tier = _get_attr(gov, "current_auditor_tier") or _get_attr(ledger, "current_auditor_tier")
    if not auditor_downgrade and prior_tier is not None and curr_tier is not None:
        p_rank = AUDITOR_TIER_RANK.get(str(prior_tier).strip().lower())
        c_rank = AUDITOR_TIER_RANK.get(str(curr_tier).strip().lower())
        if p_rank is not None and c_rank is not None and c_rank > p_rank:
            auditor_downgrade = True
    if auditor_downgrade:
        flags.append(
            _make_flag(
                rule_id="gov_001",
                source="offbs_governance",
                market=market,
                category="governance_audit",
                title="审计机构降级更换（Auditor Tier Downgrade）",
                severity="high",
                action="REDUCE",
                description="公司由高等级审计机构降级更换至低等级事务所，财报独立性风险上升。",
                evidence={
                    "prior_auditor_tier": prior_tier,
                    "current_auditor_tier": curr_tier,
                },
            )
        )

    # 5. CFO turnover >= 2 in 24m (CRITICAL)
    cfo_turnover = _get_float(gov, "cfo_turnover_24m", "cfo_changes_24m")
    if cfo_turnover is None:
        cfo_turnover = _get_float(ledger, "cfo_turnover_24m", "cfo_changes_24m")
    if cfo_turnover is None:
        cfo_dates = _get_attr(gov, "cfo_change_dates") or _get_attr(ledger, "cfo_change_dates")
        if isinstance(cfo_dates, (list, tuple)):
            cfo_turnover = float(len(cfo_dates))
    if cfo_turnover is not None and cfo_turnover >= 2:
        flags.append(
            _make_flag(
                rule_id="gov_002",
                source="offbs_governance",
                market=market,
                category="governance_management",
                title="24个月内频繁更换 CFO（>= 2次）",
                severity="critical",
                action="VETO",
                description=f"近24个月 CFO 变更 {int(cfo_turnover)} 次，财务内控与治理存在重大异常。",
                evidence={"cfo_turnover_24m": int(cfo_turnover)},
            )
        )

    # 6. M&A earnout expiring window with goodwill > 25% equity (non-CN fallback; CN handled by cn_002)
    if market != "CN" and latest is not None:
        gw = _get_float(latest, "goodwill", default=0.0) or 0.0
        eq = _get_float(latest, "parent_equity", "equity")
        gw_ratio = _safe_div(gw, eq) if (eq is not None and eq > 0) else None
        earnout_hit, earnout_ev = _is_earnout_expiring(ledger, gov, latest, effective_decision_at)
        if gw_ratio is not None and gw_ratio > 0.25 and earnout_hit:
            flags.append(
                _make_flag(
                    rule_id="offbs_004",
                    source="offbs_governance",
                    market=market,
                    category="balance_sheet_goodwill",
                    title="并购业绩对赌到期窗口叠加高商誉（Goodwill/Equity > 25%）",
                    severity="high",
                    action="REDUCE",
                    description=(
                        f"商誉占净资产 {gw_ratio:.1%}（> 25%）且处于并购业绩承诺到期窗口，"
                        "商誉减值风险显著提升。"
                    ),
                    evidence={"goodwill_to_equity": round(gw_ratio, 4), **earnout_ev},
                )
            )

    return flags


def _evaluate_cn_rules(
    ledger: Any,
    periods: Sequence[Any],
    annual_periods: Sequence[Any],
    rules: dict[str, Any],
    *,
    effective_decision_at: str | None,
    risk_monitor_report: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    flags: list[dict[str, Any]] = []
    gov = _get_attr(ledger, "governance")
    latest = periods[-1] if periods else None
    rm_text = _flatten_text(risk_monitor_report)
    reg_text = _flatten_text(_get_attr(gov, "regulatory_measures")) + " " + _flatten_text(
        _get_attr(gov, "inquiry_letters")
    )
    combined_text = f"{reg_text} {rm_text}".strip()

    # cn_001: Related-party fund occupation / non-operating other receivables
    r1 = rules.get("cn_001") or {}
    p1 = r1.get("params") or {}
    oth_high = safe_float(p1.get("other_receivables_to_assets_high"), 0.08)
    oth_crit = safe_float(p1.get("other_receivables_to_assets_critical"), 0.15)
    keywords_1 = [str(k).lower() for k in (p1.get("keywords") or ("资金占用", "违规担保"))]

    rp_occ_flag = (
        _to_bool(_get_attr(gov, "related_party_occupation_flag", "illegal_guarantee_flag"))
        or _to_bool(_get_attr(ledger, "related_party_occupation_flag", "illegal_guarantee_flag"))
        or (_get_float(gov, "related_party_occupation_amount", default=0.0) or 0.0) > 0.0
        or any(kw in combined_text for kw in keywords_1)
    )
    oth_ratio: float | None = None
    if latest is not None:
        oth_rec = _get_float(latest, "other_receivables", default=0.0) or 0.0
        tot_assets = _get_float(latest, "total_assets")
        if tot_assets is not None and tot_assets > 0:
            oth_ratio = oth_rec / tot_assets

    if rp_occ_flag or (oth_ratio is not None and oth_ratio >= oth_high):
        is_crit = rp_occ_flag or (oth_ratio is not None and oth_ratio >= oth_crit)
        flags.append(
            _make_flag(
                rule_id="cn_001",
                source="market_rule",
                market="CN",
                category=str(r1.get("category") or "governance_tunneling"),
                title=str(r1.get("name") or "A股关联方资金占用与非经营性往来风险"),
                severity="critical" if is_crit else "high",
                action="VETO" if is_crit else "REDUCE",
                description=(
                    "检测到关联方资金占用/违规担保信号或其他应收款占总资产比例异常偏高。"
                ),
                evidence={
                    "related_party_occupation_flag": rp_occ_flag,
                    "other_receivables_to_assets": round(oth_ratio, 4) if oth_ratio is not None else None,
                },
            )
        )

    # cn_002: Goodwill earnout clock (e.g. CR Sanjiu / Kunyao)
    r2 = rules.get("cn_002") or {}
    p2 = r2.get("params") or {}
    gw_thresh = safe_float(p2.get("goodwill_to_equity_gt"), 0.25)
    win_months = safe_int(p2.get("earnout_window_months"), 12)
    if latest is not None:
        gw = _get_float(latest, "goodwill", default=0.0) or 0.0
        eq = _get_float(latest, "parent_equity", "equity")
        gw_ratio = _safe_div(gw, eq) if (eq is not None and eq > 0) else None
        earnout_hit, earnout_ev = _is_earnout_expiring(
            ledger, gov, latest, effective_decision_at, window_months=win_months
        )
        if gw_ratio is not None and gw_ratio > gw_thresh and earnout_hit:
            flags.append(
                _make_flag(
                    rule_id="cn_002",
                    source="market_rule",
                    market="CN",
                    category=str(r2.get("category") or "balance_sheet_goodwill"),
                    title=str(r2.get("name") or "并购商誉业绩承诺（对赌）到期减值窗口"),
                    severity="high",
                    action="REDUCE",
                    description=(
                        f"商誉占归母净资产 {gw_ratio:.1%}（> {gw_thresh:.0%}）且处于并购业绩承诺到期窗口，"
                        "存在商誉减值悬崖风险。"
                    ),
                    evidence={
                        "goodwill_to_equity": round(gw_ratio, 4),
                        "threshold": gw_thresh,
                        **earnout_ev,
                    },
                )
            )

    # cn_003: ST / *ST / delisting redline
    r3 = rules.get("cn_003") or {}
    p3 = r3.get("params") or {}
    veto_kws = [str(k).lower() for k in (p3.get("veto_keywords") or ("立案调查", "退市风险"))]
    is_st = _to_bool(_get_attr(gov, "is_st")) or _to_bool(_get_attr(ledger, "is_st"))
    delist_flags = list(_get_attr(gov, "delist_risk_flags", default=[]) or [])
    neg_equity = (
        latest is not None
        and _get_float(latest, "parent_equity") is not None
        and (_get_float(latest, "parent_equity") or 0.0) < 0.0
    )
    reg_veto_hit = any(kw in combined_text for kw in veto_kws)
    if is_st or delist_flags or neg_equity or reg_veto_hit:
        flags.append(
            _make_flag(
                rule_id="cn_003",
                source="market_rule",
                market="CN",
                category=str(r3.get("category") or "regulatory_delisting"),
                title=str(r3.get("name") or "ST/*ST退市红线与监管立案调查"),
                severity="critical",
                action="VETO",
                description="触发A股ST/*ST退市警示、净资产为负或监管立案调查红线。",
                evidence={
                    "is_st": is_st,
                    "delist_risk_flags": delist_flags,
                    "negative_parent_equity": neg_equity,
                    "regulatory_veto_signal": reg_veto_hit,
                },
            )
        )

    # cn_004: Refinancing dilution & high pledge/reduction resonance
    r4 = rules.get("cn_004") or {}
    p4 = r4.get("params") or {}
    dil_thresh = safe_float(p4.get("share_dilution_3y_gt"), 0.15)
    refin_cnt_thresh = safe_int(p4.get("refinancing_count_3y_gte"), 2)
    pledge_high = safe_float(p4.get("pledge_ratio_pct_high"), 50.0)
    pledge_liq_veto = safe_float(p4.get("pledge_near_liquidation_pct_veto"), 5.0)
    red_high = safe_float(p4.get("major_holder_reduction_pct_high"), 5.0)

    share_dilution = _get_float(ledger, "share_dilution_3y")
    if share_dilution is None:
        share_dilution = _get_float(gov, "share_dilution_3y")
    if share_dilution is None and len(annual_periods) >= 2:
        s0 = _get_float(annual_periods[max(0, len(annual_periods) - 3)], "shares_outstanding")
        s1 = _get_float(annual_periods[-1], "shares_outstanding")
        if s0 is not None and s0 > 0 and s1 is not None:
            share_dilution = (s1 - s0) / s0

    refin_count = _get_float(gov, "refinancing_count_3y") or _get_float(ledger, "refinancing_count_3y") or 0.0
    pledge_pct = _get_float(gov, "pledge_ratio_pct", default=0.0) or 0.0
    pledge_liq = _get_float(gov, "pledge_near_liquidation_pct", default=0.0) or 0.0
    holder_red = _get_float(gov, "major_holder_reduction_pct", default=0.0) or 0.0

    dilution_hit = (share_dilution is not None and share_dilution > dil_thresh) or (
        refin_count >= refin_cnt_thresh
    )
    pledge_stress = pledge_pct >= pledge_high or pledge_liq >= pledge_liq_veto
    if dilution_hit or (pledge_stress and holder_red >= red_high) or pledge_liq >= pledge_liq_veto:
        is_veto = pledge_liq >= pledge_liq_veto and (dilution_hit or pledge_pct >= pledge_high)
        flags.append(
            _make_flag(
                rule_id="cn_004",
                source="market_rule",
                market="CN",
                category=str(r4.get("category") or "capital_dilution_governance"),
                title=str(r4.get("name") or "A股再融资摊薄与高质押减持共振"),
                severity="critical" if is_veto else "high",
                action="VETO" if is_veto else "REDUCE",
                description="检测到显著再融资股本摊薄或大股东高质押平仓/减持风险。",
                evidence={
                    "share_dilution_3y": round(share_dilution, 4) if share_dilution is not None else None,
                    "refinancing_count_3y": int(refin_count),
                    "pledge_ratio_pct": pledge_pct,
                    "pledge_near_liquidation_pct": pledge_liq,
                    "major_holder_reduction_pct": holder_red,
                },
            )
        )

    return flags


def _evaluate_hk_rules(
    ledger: Any,
    periods: Sequence[Any],
    annual_periods: Sequence[Any],
    rules: dict[str, Any],
    *,
    risk_monitor_report: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    flags: list[dict[str, Any]] = []
    gov = _get_attr(ledger, "governance")
    mkt = _get_attr(ledger, "market_data")
    latest = periods[-1] if periods else None
    rm_text = _flatten_text(risk_monitor_report)

    # hk_001: Rights issue / share consolidation trap (VETO)
    r1 = rules.get("hk_001") or {}
    p1 = r1.get("params") or {}
    ri_disc_thresh = safe_float(p1.get("rights_issue_discount_pct_gte"), 0.30)
    ri_cnt_thresh = safe_int(p1.get("rights_issue_count_3y_gte"), 2)
    consol_thresh = safe_int(p1.get("share_consolidation_count_3y_gte"), 1)
    dil_thresh = safe_float(p1.get("share_dilution_3y_gte"), 0.30)

    ri_discount = _get_float(gov, "rights_issue_discount_pct")
    if ri_discount is None:
        ri_discount = _get_float(ledger, "rights_issue_discount_pct")
    ri_count = _get_float(gov, "rights_issue_count_3y") or _get_float(ledger, "rights_issue_count_3y") or 0.0
    consol_count = (
        _get_float(gov, "share_consolidation_count_3y")
        or _get_float(ledger, "share_consolidation_count_3y")
        or 0.0
    )
    consol_flag = _to_bool(_get_attr(gov, "share_consolidation_flag")) or _to_bool(
        _get_attr(ledger, "share_consolidation_flag")
    )
    share_dil = _get_float(gov, "share_dilution_3y")
    if share_dil is None:
        share_dil = _get_float(ledger, "share_dilution_3y")

    if (
        (ri_discount is not None and ri_discount >= ri_disc_thresh)
        or ri_count >= ri_cnt_thresh
        or consol_count >= consol_thresh
        or consol_flag
        or (share_dil is not None and share_dil >= dil_thresh)
    ):
        flags.append(
            _make_flag(
                rule_id="hk_001",
                source="market_rule",
                market="HK",
                category=str(r1.get("category") or "capital_structure_trap"),
                title=str(r1.get("name") or "港股供股/合股/大折价配售陷阱"),
                severity="critical",
                action="VETO",
                description="触发港股大折价供股、合股或剧烈稀释红线（老千股特征），执行一票否决。",
                evidence={
                    "rights_issue_discount_pct": ri_discount,
                    "rights_issue_count_3y": int(ri_count),
                    "share_consolidation_count_3y": int(consol_count),
                    "share_consolidation_flag": consol_flag,
                    "share_dilution_3y": share_dil,
                },
            )
        )

    # hk_002: Controlling shareholder tunneling
    r2 = rules.get("hk_002") or {}
    p2 = r2.get("params") or {}
    ct_rev_thresh = safe_float(p2.get("connected_transaction_to_revenue_gte"), 0.20)
    ct_eq_thresh = safe_float(p2.get("connected_transaction_to_equity_gte"), 0.15)
    prep_thresh = safe_float(p2.get("prepayments_to_assets_gte"), 0.15)

    tunnel_flag = _to_bool(_get_attr(gov, "controlling_shareholder_tunneling_flag")) or _to_bool(
        _get_attr(ledger, "controlling_shareholder_tunneling_flag")
    )
    ct_rev = _get_float(latest, "connected_transaction_to_revenue") or _get_float(
        gov, "connected_transaction_to_revenue"
    )
    ct_eq = _get_float(latest, "connected_transaction_to_equity") or _get_float(
        gov, "connected_transaction_to_equity"
    )
    prep_ratio: float | None = None
    if latest is not None:
        prep = _get_float(latest, "prepayments", default=0.0) or 0.0
        assets = _get_float(latest, "total_assets")
        if assets is not None and assets > 0:
            prep_ratio = prep / assets

    if (
        tunnel_flag
        or (ct_rev is not None and ct_rev >= ct_rev_thresh)
        or (ct_eq is not None and ct_eq >= ct_eq_thresh)
        or (prep_ratio is not None and prep_ratio >= prep_thresh)
    ):
        flags.append(
            _make_flag(
                rule_id="hk_002",
                source="market_rule",
                market="HK",
                category=str(r2.get("category") or "governance_tunneling"),
                title=str(r2.get("name") or "港股控股股东关联交易掏空风险"),
                severity="critical" if tunnel_flag else "high",
                action="VETO" if tunnel_flag else "REDUCE",
                description="检测到港股控股股东持续性关联交易过高或利益输送信号。",
                evidence={
                    "controlling_shareholder_tunneling_flag": tunnel_flag,
                    "connected_transaction_to_revenue": ct_rev,
                    "connected_transaction_to_equity": ct_eq,
                    "prepayments_to_assets": round(prep_ratio, 4) if prep_ratio is not None else None,
                },
            )
        )

    # hk_003: SFC high concentration / low liquidity
    r3 = rules.get("hk_003") or {}
    p3 = r3.get("params") or {}
    top20_thresh = safe_float(p3.get("top20_shareholder_pct_gte"), 90.0)
    min_adv = safe_float(p3.get("min_adv_20d_hkd"), 1_000_000.0)

    sfc_warn = (
        _to_bool(_get_attr(gov, "sfc_high_concentration_warning"))
        or _to_bool(_get_attr(ledger, "sfc_high_concentration_warning"))
        or "股权高度集中" in rm_text
        or "high shareholding concentration" in rm_text
    )
    top20_pct = _get_float(gov, "top20_shareholder_pct") or _get_float(ledger, "top20_shareholder_pct")
    adv_20d = _get_float(mkt, "adv_20d")
    low_liq = adv_20d is not None and 0.0 <= adv_20d < min_adv

    if sfc_warn or (top20_pct is not None and top20_pct >= top20_thresh) or low_liq:
        is_veto = sfc_warn or (top20_pct is not None and top20_pct >= top20_thresh)
        flags.append(
            _make_flag(
                rule_id="hk_003",
                source="market_rule",
                market="HK",
                category=str(r3.get("category") or "market_structure_liquidity"),
                title=str(r3.get("name") or "香港证监会股权高度集中与极端低流动性陷阱"),
                severity="critical" if is_veto else "high",
                action="VETO" if is_veto else "REDUCE",
                description="触发香港证监会股权高度集中警示或极端低流动性风险。",
                evidence={
                    "sfc_high_concentration_warning": sfc_warn,
                    "top20_shareholder_pct": top20_pct,
                    "adv_20d": adv_20d,
                    "low_liquidity": low_liq,
                },
            )
        )

    # hk_004: Debt-funded dividend trap — MUST REUSE evaluate_dividend_quality
    r4 = rules.get("hk_004") or {}
    p4 = r4.get("params") or {}
    div_report_dict: dict[str, Any] | None = None
    cap_points: list[AnnualCapitalFlowPoint] = []
    for p in annual_periods:
        fy = _extract_year(_get_attr(p, "report_period", "period"))
        if fy is None:
            continue
        div_paid = _get_float(p, "cash_dividends_paid", "dividends_paid", "cash_dividend")
        capex_raw = _get_float(p, "capex")
        capex_pos = abs(capex_raw) if capex_raw is not None else None
        cap_points.append(
            AnnualCapitalFlowPoint(
                fiscal_year=fy,
                operating_cash_flow=_get_float(p, "ocf", "operating_cash_flow"),
                capex=capex_pos,
                cash_dividends_paid=div_paid,
                net_profit_parent=_get_float(p, "net_profit_parent", "net_income"),
                total_debt=_period_total_debt(p),
                short_term_debt=_period_short_debt(p),
                cash_and_equivalents=_period_cash(p),
                shares_outstanding=_get_float(p, "shares_outstanding"),
                buyback_amount=_get_float(p, "buyback_amount"),
                equity_financing_amount=_get_float(p, "equity_financing_amount"),
            )
        )

    if cap_points and any(pt.cash_dividends_paid is not None and pt.cash_dividends_paid > 0 for pt in cap_points):
        div_report = evaluate_dividend_quality(cap_points, rules=p4)
        div_report_dict = div_report.to_dict()
        for alert in div_report.alerts:
            sev = str(alert.severity).lower()
            action = "VETO" if sev == "critical" else ("REDUCE" if sev == "high" else "WATCH")
            flags.append(
                _make_flag(
                    rule_id="hk_004",
                    source="market_rule",
                    market="HK",
                    category=str(r4.get("category") or "dividend_sustainability"),
                    title=f"{r4.get('name') or '港股借债分红陷阱'} ({alert.code})",
                    severity=sev,
                    action=action,
                    description=alert.message,
                    evidence={
                        "dividend_alert_code": alert.code,
                        "cumulative_3y_fcf_dividend_coverage": div_report.cumulative_3y_fcf_dividend_coverage,
                        **alert.evidence,
                    },
                )
            )

    return flags, div_report_dict


def _evaluate_us_rules(
    ledger: Any,
    periods: Sequence[Any],
    annual_periods: Sequence[Any],
    rules: dict[str, Any],
    *,
    risk_monitor_report: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    flags: list[dict[str, Any]] = []
    gov = _get_attr(ledger, "governance")
    latest = periods[-1] if periods else None
    rm_text = _flatten_text(risk_monitor_report)
    reg_text = _flatten_text(_get_attr(gov, "regulatory_measures")) + " " + _flatten_text(
        _get_attr(gov, "inquiry_letters")
    )
    combined_text = f"{reg_text} {rm_text}".strip()

    # us_001: Non-GAAP / SBC magic
    r1 = rules.get("us_001") or {}
    p1 = r1.get("params") or {}
    sbc_rev_med = safe_float(p1.get("sbc_to_revenue_medium"), 0.10)
    sbc_rev_high = safe_float(p1.get("sbc_to_revenue_high"), 0.15)
    sbc_ocf_high = safe_float(p1.get("sbc_to_ocf_high"), 0.50)
    gap_high = safe_float(p1.get("nongaap_gaap_gap_ratio_high"), 0.40)

    if latest is not None:
        sbc = _get_float(latest, "sbc", "stock_based_compensation")
        rev = _get_float(latest, "revenue")
        ocf = _get_float(latest, "ocf", "operating_cash_flow")
        gaap_ni = _get_float(latest, "net_profit_parent", "gaap_net_income", "net_income")
        nongaap_ni = _get_float(latest, "non_gaap_net_income", "adjusted_net_income")

        sbc_to_rev = _safe_div(sbc, rev) if (rev is not None and rev > 0) else None
        sbc_to_ocf = _safe_div(sbc, ocf) if (ocf is not None and ocf > 0) else None
        gap_ratio: float | None = None
        if nongaap_ni is not None and gaap_ni is not None and abs(nongaap_ni) > 0:
            gap_ratio = abs(nongaap_ni - gaap_ni) / abs(nongaap_ni)

        high_hit = (
            (sbc_to_rev is not None and sbc_to_rev >= sbc_rev_high)
            or (sbc_to_ocf is not None and sbc_to_ocf >= sbc_ocf_high)
            or (gap_ratio is not None and gap_ratio >= gap_high and (gaap_ni or 0.0) < (nongaap_ni or 0.0))
        )
        med_hit = sbc_to_rev is not None and sbc_to_rev >= sbc_rev_med
        if high_hit or med_hit:
            flags.append(
                _make_flag(
                    rule_id="us_001",
                    source="market_rule",
                    market="US",
                    category=str(r1.get("category") or "earnings_quality_sbc"),
                    title=str(r1.get("name") or "美股 Non-GAAP 盈利魔术与过高 SBC 摊薄"),
                    severity="high" if high_hit else "medium",
                    action="REDUCE" if high_hit else "WATCH",
                    description="SBC 占收入/OCF比例偏高或 Non-GAAP 与 GAAP 净利润差异显著。",
                    evidence={
                        "sbc_to_revenue": round(sbc_to_rev, 4) if sbc_to_rev is not None else None,
                        "sbc_to_ocf": round(sbc_to_ocf, 4) if sbc_to_ocf is not None else None,
                        "nongaap_gaap_gap_ratio": round(gap_ratio, 4) if gap_ratio is not None else None,
                    },
                )
            )

    # us_002: SEC NT 10-K / NT 10-Q & ICFR material weakness
    r2 = rules.get("us_002") or {}
    nt_flag = (
        _to_bool(_get_attr(gov, "sec_nt_10k_flag", "sec_nt_10q_flag", "sec_late_filing_flag"))
        or _to_bool(_get_attr(ledger, "sec_nt_10k_flag", "sec_nt_10q_flag", "sec_late_filing_flag"))
        or "nt 10-k" in combined_text
        or "nt 10-q" in combined_text
        or "form 12b-25" in combined_text
    )
    icfr_mw = (
        _to_bool(_get_attr(gov, "icfr_material_weakness", "material_weakness_flag"))
        or _to_bool(_get_attr(ledger, "icfr_material_weakness", "material_weakness_flag"))
        or "material weakness" in combined_text
    )
    if nt_flag or icfr_mw:
        is_veto = nt_flag
        flags.append(
            _make_flag(
                rule_id="us_002",
                source="market_rule",
                market="US",
                category=str(r2.get("category") or "regulatory_internal_control"),
                title=str(r2.get("name") or "SEC 延迟披露（NT 10-K/10-Q）与 ICFR 内控重大缺陷"),
                severity="critical" if is_veto else "high",
                action="VETO" if is_veto else "REDUCE",
                description=(
                    "触发 SEC Form NT 10-K/10-Q 延迟申报一票否决红线。"
                    if is_veto
                    else "披露 SOX 404 ICFR 财务报告内部控制重大缺陷。"
                ),
                evidence={
                    "sec_nt_filing_flag": nt_flag,
                    "icfr_material_weakness": icfr_mw,
                },
            )
        )

    # us_003: Unrebutted short-seller report
    r3 = rules.get("us_003") or {}
    short_unrebutted = _to_bool(
        _get_attr(gov, "short_seller_report_unrebutted")
    ) or _to_bool(_get_attr(ledger, "short_seller_report_unrebutted"))
    short_reports = _get_attr(gov, "short_seller_reports") or _get_attr(ledger, "short_seller_reports") or []
    if not short_unrebutted and isinstance(short_reports, list):
        short_unrebutted = any(
            isinstance(item, dict) and not _to_bool(item.get("rebutted", False))
            for item in short_reports
        )
    sec_subpoena = _to_bool(_get_attr(gov, "sec_subpoena_flag")) or _to_bool(
        _get_attr(ledger, "sec_subpoena_flag")
    )
    auditor_resigned = _to_bool(_get_attr(gov, "auditor_resigned_flag")) or _to_bool(
        _get_attr(ledger, "auditor_resigned_flag")
    )
    if short_unrebutted:
        is_veto = sec_subpoena or auditor_resigned
        flags.append(
            _make_flag(
                rule_id="us_003",
                source="market_rule",
                market="US",
                category=str(r3.get("category") or "external_forensic_challenge"),
                title=str(r3.get("name") or "未获有效反驳的做空机构报告"),
                severity="critical" if is_veto else "high",
                action="VETO" if is_veto else "REDUCE",
                description="存在未获有效反驳的做空机构报告，需核查独立审计证据。",
                evidence={
                    "short_seller_report_unrebutted": True,
                    "sec_subpoena_flag": sec_subpoena,
                    "auditor_resigned_flag": auditor_resigned,
                },
            )
        )

    # us_004: SaaS unbilled AR / cRPO divergence
    r4 = rules.get("us_004") or {}
    p4 = r4.get("params") or {}
    unbilled_ar_thresh = safe_float(p4.get("unbilled_ar_to_ar_gte"), 0.30)
    unbilled_delta_thresh = safe_float(p4.get("unbilled_ar_minus_rev_yoy_gte"), 0.25)
    crpo_div_thresh = safe_float(p4.get("rev_minus_crpo_yoy_gte"), 0.15)

    if latest is not None:
        unbilled = _get_float(latest, "unbilled_ar", "unbilled_receivables")
        ar = _get_float(latest, "accounts_receivable")
        unbilled_ratio = _safe_div(unbilled, ar) if (ar is not None and ar > 0) else None

        rev_yoy: float | None = None
        crpo_yoy: float | None = None
        unbilled_yoy: float | None = None
        if len(annual_periods) >= 2:
            prev_p, curr_p = annual_periods[-2], annual_periods[-1]
            r_prev, r_curr = _get_float(prev_p, "revenue"), _get_float(curr_p, "revenue")
            if r_prev and r_prev > 0 and r_curr is not None:
                rev_yoy = (r_curr - r_prev) / r_prev
            c_prev = _get_float(prev_p, "crpo", "current_rpo", "deferred_revenue")
            c_curr = _get_float(curr_p, "crpo", "current_rpo", "deferred_revenue")
            if c_prev and c_prev > 0 and c_curr is not None:
                crpo_yoy = (c_curr - c_prev) / c_prev
            u_prev = _get_float(prev_p, "unbilled_ar", "unbilled_receivables")
            u_curr = _get_float(curr_p, "unbilled_ar", "unbilled_receivables")
            if u_prev and u_prev > 0 and u_curr is not None:
                unbilled_yoy = (u_curr - u_prev) / u_prev

        if rev_yoy is None:
            rev_yoy = _get_float(latest, "revenue_yoy")
        if crpo_yoy is None:
            crpo_yoy = _get_float(latest, "crpo_yoy")

        ratio_hit = unbilled_ratio is not None and unbilled_ratio >= unbilled_ar_thresh
        unbilled_div_hit = (
            unbilled_yoy is not None
            and rev_yoy is not None
            and (unbilled_yoy - rev_yoy) >= unbilled_delta_thresh
        )
        crpo_div_hit = (
            rev_yoy is not None
            and crpo_yoy is not None
            and (rev_yoy - crpo_yoy) >= crpo_div_thresh
        )
        if ratio_hit or unbilled_div_hit or crpo_div_hit:
            flags.append(
                _make_flag(
                    rule_id="us_004",
                    source="market_rule",
                    market="US",
                    category=str(r4.get("category") or "saas_revenue_quality"),
                    title=str(r4.get("name") or "SaaS 未开票应收（Unbilled AR）与 cRPO 增速背离"),
                    severity="high",
                    action="REDUCE",
                    description="检测到未开票应收占比偏高或确认收入增速显著快于 cRPO/订单增速。",
                    evidence={
                        "unbilled_ar_to_ar": round(unbilled_ratio, 4) if unbilled_ratio is not None else None,
                        "revenue_yoy": round(rev_yoy, 4) if rev_yoy is not None else None,
                        "crpo_yoy": round(crpo_yoy, 4) if crpo_yoy is not None else None,
                        "unbilled_ar_yoy": round(unbilled_yoy, 4) if unbilled_yoy is not None else None,
                    },
                )
            )

    return flags


def _evaluate_cash_pool_whitelist(
    ledger: Any,
    annual_periods: Sequence[Any],
    qoe_result: dict[str, Any] | None,
) -> dict[str, Any]:
    """Evaluate Haier/Dongpeng cross-border cash pool / spread-management whitelist.

    Eligible iff:
      1. net_cash > 0
      2. cum 3Y OCF / NI >= 1.0
      3. implied cash yield >= 1.2%
      4. overseas_revenue_ratio >= 0.35 OR low-cost short-debt spread
    """
    if not annual_periods:
        return {"eligible": False, "whitelist_reason": None, "metrics": {}}

    latest = annual_periods[-1]
    cash = _period_cash(latest) or 0.0
    total_debt = _period_total_debt(latest)
    net_cash = cash - total_debt

    # 3Y cumulative OCF/NI
    recent_3 = annual_periods[-3:]
    cum_3y_ocf_to_ni: float | None = None
    if len(recent_3) >= 2:
        ocf_vals = [_get_float(p, "ocf", "operating_cash_flow") for p in recent_3]
        ni_vals = [_get_float(p, "net_profit_parent", "net_income") for p in recent_3]
        if all(v is not None for v in ocf_vals) and all(v is not None for v in ni_vals):
            sum_ocf = sum(float(v) for v in ocf_vals if v is not None)
            sum_ni = sum(float(v) for v in ni_vals if v is not None)
            if sum_ni > 0:
                cum_3y_ocf_to_ni = sum_ocf / sum_ni
    if cum_3y_ocf_to_ni is None and isinstance(qoe_result, dict):
        cum_3y_ocf_to_ni = _to_float(qoe_result.get("cum_3y_ocf_to_ni"))

    # Implied cash yield
    implied_cash_yield = _get_float(latest, "implied_cash_yield")
    if implied_cash_yield is None:
        int_inc = _get_float(latest, "interest_income")
        if int_inc is not None:
            if len(annual_periods) >= 2:
                prev_cash = _period_cash(annual_periods[-2]) or cash
                avg_cash = (cash + prev_cash) / 2.0
            else:
                avg_cash = cash
            implied_cash_yield = _safe_div(int_inc, avg_cash)

    # Overseas revenue ratio
    overseas_ratio = _get_float(latest, "overseas_revenue_ratio")
    if overseas_ratio is None:
        overseas_ratio = _get_float(ledger, "overseas_revenue_ratio")

    # Low-cost short-debt spread (Dongpeng / spread management)
    explicit_spread = _to_bool(_get_attr(latest, "low_cost_short_debt_spread")) or _to_bool(
        _get_attr(ledger, "low_cost_short_debt_spread")
    )
    implied_debt_cost = _get_float(latest, "short_debt_interest_rate", "implied_debt_cost")
    if implied_debt_cost is None:
        int_exp = _get_float(latest, "interest_expense")
        if int_exp is not None and total_debt > 0:
            if len(annual_periods) >= 2:
                prev_debt = _period_total_debt(annual_periods[-2])
                avg_debt = (total_debt + prev_debt) / 2.0 if prev_debt > 0 else total_debt
            else:
                avg_debt = total_debt
            implied_debt_cost = _safe_div(int_exp, avg_debt)

    low_cost_spread = explicit_spread
    if (
        not low_cost_spread
        and implied_debt_cost is not None
        and implied_debt_cost > 0.0
        and implied_cash_yield is not None
        and (implied_debt_cost <= 0.030 or (implied_debt_cost - implied_cash_yield) <= 0.015)
    ):
        # Spread management: cheap short-term debt (<= 3.0% or spread over cash yield <= 1.5%)
        low_cost_spread = True

    overseas_ok = overseas_ratio is not None and overseas_ratio >= 0.35
    eligible = (
        net_cash > 0.0
        and cum_3y_ocf_to_ni is not None
        and cum_3y_ocf_to_ni >= 1.0
        and implied_cash_yield is not None
        and implied_cash_yield >= 0.012
        and (overseas_ok or low_cost_spread)
    )

    return {
        "eligible": eligible,
        "whitelist_reason": WHITELIST_REASON_CASH_POOL if eligible else None,
        "metrics": {
            "net_cash": round(net_cash, 2),
            "cum_3y_ocf_to_ni": round(cum_3y_ocf_to_ni, 4) if cum_3y_ocf_to_ni is not None else None,
            "implied_cash_yield": round(implied_cash_yield, 4) if implied_cash_yield is not None else None,
            "overseas_revenue_ratio": round(overseas_ratio, 4) if overseas_ratio is not None else None,
            "implied_debt_cost": round(implied_debt_cost, 4) if implied_debt_cost is not None else None,
            "low_cost_short_debt_spread": low_cost_spread,
        },
    }


def _is_cash_debt_flag(item: dict[str, Any]) -> bool:
    id_blob = " ".join(
        str(item.get(k) or "")
        for k in ("rule_id", "code", "id", "category")
    ).lower()
    if any(tok in id_blob for tok in CASH_DEBT_FLAG_TOKENS):
        return True
    # Never allow free-text substring whitelisting on critical/VETO alerts lacking a cash-debt rule ID
    if str(item.get("severity") or "").lower() == "critical" or str(item.get("action") or "").upper() == "VETO":
        return False
    title_blob = str(item.get("title") or "").lower()
    return any(tok in title_blob for tok in CASH_DEBT_FLAG_TOKENS)


def _extract_external_cash_debt_flags(
    qoe_result: dict[str, Any] | None,
    risk_monitor_report: dict[str, Any] | None,
    market: str,
) -> list[dict[str, Any]]:
    """Collect incoming cash-debt paradox / short-debt flags from QoE or risk monitor for whitelisting."""
    collected: list[dict[str, Any]] = []
    if isinstance(qoe_result, dict):
        for rf in qoe_result.get("red_flags") or []:
            if isinstance(rf, dict) and _is_cash_debt_flag(rf):
                collected.append(
                    _make_flag(
                        rule_id=str(rf.get("rule_id") or rf.get("id") or "fq_debt_001"),
                        source="qoe_result",
                        market=market,
                        category=str(rf.get("category") or "liability_structure"),
                        title=str(rf.get("title") or "短债/存贷双高预警"),
                        severity=str(rf.get("severity") or "high").lower(),
                        action="REDUCE" if str(rf.get("severity") or "").lower() == "high" else "WATCH",
                        description=str(rf.get("description") or ""),
                        evidence={"original_flag": rf},
                    )
                )
    if isinstance(risk_monitor_report, dict):
        raw_alerts = list(risk_monitor_report.get("alerts") or [])
        for sa in risk_monitor_report.get("security_assessments") or []:
            if isinstance(sa, dict):
                raw_alerts.extend(sa.get("triggered_alerts") or [])
        for al in raw_alerts:
            if isinstance(al, dict) and _is_cash_debt_flag(al):
                collected.append(
                    _make_flag(
                        rule_id=str(al.get("rule_id") or al.get("code") or "rm_cash_debt"),
                        source="risk_monitor",
                        market=market,
                        category="liability_structure",
                        title=str(al.get("title") or al.get("rule_name") or "存贷双高风险监测告警"),
                        severity=str(al.get("severity") or "high").lower(),
                        action="REDUCE",
                        description=str(al.get("message") or al.get("reason") or ""),
                        evidence={"original_alert": al},
                    )
                )
    return collected


def evaluate_market_and_offbs_forensics(
    ledger: CanonicalFinancialLedger | dict[str, Any],
    qoe_result: dict[str, Any] | None = None,
    *,
    decision_at: str | None = None,
    risk_monitor_report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate market-specific (CN/HK/US) and Off-BS/Governance forensic rules."""
    market = str(_get_attr(ledger, "market", default="CN") or "CN").strip().upper()
    effective_decision_at = (
        decision_at or _get_attr(ledger, "as_of") or shanghai_today_iso()
    )
    periods = _select_pit_periods(ledger, effective_decision_at)
    annual_periods = _select_annual_periods(periods)

    rules, rules_version = _load_market_rules(market)

    # 1. Cross-market Off-BS & Governance killer rules
    raw_flags = _evaluate_offbs_and_governance(
        ledger,
        periods,
        annual_periods,
        market=market,
        effective_decision_at=effective_decision_at,
    )

    # 2. Dynamic market rule pack execution
    dividend_quality_report: dict[str, Any] | None = None
    if market == "CN":
        raw_flags.extend(
            _evaluate_cn_rules(
                ledger,
                periods,
                annual_periods,
                rules,
                effective_decision_at=effective_decision_at,
                risk_monitor_report=risk_monitor_report,
            )
        )
    elif market == "HK":
        hk_flags, dividend_quality_report = _evaluate_hk_rules(
            ledger,
            periods,
            annual_periods,
            rules,
            risk_monitor_report=risk_monitor_report,
        )
        raw_flags.extend(hk_flags)
    elif market == "US":
        raw_flags.extend(
            _evaluate_us_rules(
                ledger,
                periods,
                annual_periods,
                rules,
                risk_monitor_report=risk_monitor_report,
            )
        )

    # 3. Cross-border cash pool / spread-management whitelist (Haier / Dongpeng lesson)
    whitelist_eval = _evaluate_cash_pool_whitelist(ledger, annual_periods, qoe_result)
    external_cash_flags = _extract_external_cash_debt_flags(qoe_result, risk_monitor_report, market)

    active_flags: list[dict[str, Any]] = []
    whitelisted_flags: list[dict[str, Any]] = []

    if whitelist_eval["eligible"]:
        for flag in raw_flags:
            if _is_cash_debt_flag(flag):
                downgraded = dict(flag)
                downgraded["original_severity"] = flag["severity"]
                downgraded["original_action"] = flag["action"]
                downgraded["severity"] = "info"
                downgraded["action"] = "PASS"
                downgraded["whitelist_reason"] = WHITELIST_REASON_CASH_POOL
                whitelisted_flags.append(downgraded)
            else:
                active_flags.append(flag)

        for ext_flag in external_cash_flags:
            downgraded = dict(ext_flag)
            downgraded["original_severity"] = ext_flag["severity"]
            downgraded["original_action"] = ext_flag["action"]
            downgraded["severity"] = "info"
            downgraded["action"] = "PASS"
            downgraded["whitelist_reason"] = WHITELIST_REASON_CASH_POOL
            whitelisted_flags.append(downgraded)
    else:
        active_flags.extend(raw_flags)

    overall_action = "PASS"
    for flag in active_flags:
        overall_action = _max_action(overall_action, str(flag.get("action") or "PASS"))

    all_flags = [*active_flags, *whitelisted_flags]
    return {
        "schema_version": MARKET_FORENSICS_SCHEMA_VERSION,
        "market": market,
        "rules_version": rules_version,
        "decision_at": str(effective_decision_at),
        "action": overall_action,
        "flags": all_flags,
        "active_flags": active_flags,
        "whitelisted_flags": whitelisted_flags,
        "whitelist_evaluation": whitelist_eval,
        "dividend_quality_report": dividend_quality_report,
        "summary": {
            "active_flag_count": len(active_flags),
            "whitelisted_flag_count": len(whitelisted_flags),
            "critical_count": sum(1 for f in active_flags if f.get("severity") == "critical"),
            "high_count": sum(1 for f in active_flags if f.get("severity") == "high"),
            "medium_count": sum(1 for f in active_flags if f.get("severity") == "medium"),
        },
    }


__all__ = [
    "MARKET_FORENSICS_SCHEMA_VERSION",
    "WHITELIST_REASON_CASH_POOL",
    "evaluate_market_and_offbs_forensics",
]
