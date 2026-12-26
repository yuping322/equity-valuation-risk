"""Financial Quality Engine (FQE) — normalized earnings bridge, red flags, and quality verdict.

Migrated from lixinger-openapi deep-research plugin (v0.3) as a standalone,
LLM-free Python engine module.
"""

from __future__ import annotations

from equity_valuation_risk.common.numerics import (
    atomic_write_text,
    atomic_write_json,
    finite_float as _common_finite_float,
    safe_float,
    safe_int,
    strict_json_dumps,
)

from collections.abc import Sequence

from equity_valuation_risk.common.paths import deep_research_rules_dir
from equity_valuation_risk.deep_research.case import ResearchCase, record_module_status

FQE_SCHEMA_VERSION = "0.3.0"
DEFAULT_FQE_RULES_VERSION = "0.3.0"

import argparse
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, TypeGuard


def _parse_iso_date(val: Any) -> Optional[Tuple[int, int, int]]:
    if not val:
        return None
    s = str(val).strip()
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        try:
            return (int(s[0:4]), int(s[5:7]), int(s[8:10]))
        except ValueError:
            return None
    if len(s) == 4 and s.isdigit():
        return (int(s), 12, 31)
    if len(s) == 6 and s[:4].isdigit() and s[4:6].upper() in {"Q1", "Q2", "Q3", "Q4", "H1", "H2"}:
        yr = int(s[:4])
        tag = s[4:6].upper()
        md = {"Q1": (3, 31), "Q2": (6, 30), "H1": (6, 30), "Q3": (9, 30), "Q4": (12, 31), "H2": (12, 31)}[tag]
        return (yr, md[0], md[1])
    return None


def _days_between(older: Optional[Tuple[int, int, int]], newer: Optional[Tuple[int, int, int]]) -> Optional[int]:
    if not older or not newer:
        return None
    from datetime import date as _date
    try:
        return (_date(*newer) - _date(*older)).days
    except ValueError:
        return None


def _annualize_factor(period_str: str) -> Optional[float]:
    s = str(period_str or "").strip().upper()
    if s.endswith(("-03-31", "Q1")):
        return 4.0
    if s.endswith(("-06-30", "H1", "Q2")):
        return 2.0
    if s.endswith(("-09-30", "Q3")):
        return 4.0 / 3.0
    return None


def _num(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        out = float(val)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _is_fin_num(v: Any) -> TypeGuard[int | float]:
    return _common_finite_float(v) is not None


def _safe_div(a: Any, b: Any) -> Optional[float]:
    fa = _num(a)
    fb = _num(b)
    if fa is None or fb is None or fb == 0:
        return None
    return fa / fb


def _pct_change(curr: Optional[float], prev: Optional[float]) -> Optional[float]:
    if curr is None or prev is None:
        return None
    if prev == 0:
        return None
    return (curr - prev) / prev


def _clamp(x: float, lo: float, hi: float) -> float:
    if isinstance(x, bool) or not math.isfinite(x):
        return lo
    return max(lo, min(hi, x))


def _score_from_ratio(r: Optional[float], good: Tuple[float, float], bad: Tuple[float, float]) -> float:
    """Map a ratio to [0,1]. Supports both higher-is-better (good[1] > bad[0]) and lower-is-better (good[1] <= bad[0])."""
    if r is None or isinstance(r, bool) or not math.isfinite(r):
        return 0.5
    # Lower-is-better (e.g., goodwill/equity: good=(0.0, 0.05), bad=(0.35, 0.6))
    if good[1] <= bad[0]:
        if r <= good[1]:
            return 1.0
        if r >= bad[0]:
            return 0.0
        return _clamp((bad[0] - r) / (bad[0] - good[1]), 0.0, 1.0)
    # Higher-is-better (e.g., OCF/NI: good=(0.9, 1.2), bad=(0.3, 0.7))
    if r >= good[1]:
        return 1.0
    if r <= bad[0]:
        return 0.0
    return _clamp((r - bad[0]) / (good[1] - bad[0]), 0.0, 1.0)


@dataclass
class RedFlag:
    id: str
    severity: str
    category: str
    title: str
    description: str
    rule_id: str
    evidence_refs: List[str]
    possible_explanations: List[str]
    status: str = "open"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "severity": self.severity,
            "category": self.category,
            "title": self.title,
            "description": self.description,
            "rule_id": self.rule_id,
            "evidence_refs": self.evidence_refs,
            "possible_explanations": self.possible_explanations,
            "status": self.status,
        }


@dataclass
class EvidenceItem:
    id: str
    source: str
    as_of_date: str
    confidence: float
    notes: str
    payload: Dict[str, Any]

    def to_jsonl(self) -> str:
        return strict_json_dumps(
            {
                "id": self.id,
                "source": self.source,
                "as_of_date": self.as_of_date,
                "confidence": self.confidence,
                "notes": self.notes,
                "payload": self.payload,
            },
            ensure_ascii=False,
        )


def _load_rules(rules_path: Optional[Path]) -> Dict[str, Any]:
    if rules_path is None or not rules_path.exists():
        return {}
    payload = json.loads(rules_path.read_text(encoding="utf-8"))
    return payload.get("rules") or {}


def _rule_num(rules: Dict[str, Any], rule_id: str, path: List[str], default: Optional[float]) -> Optional[float]:
    cur: Any = rules.get(rule_id)
    for key in path:
        if not isinstance(cur, dict) or key not in cur:
            return default
        cur = cur[key]
    if cur is None:
        return default
    try:
        return float(cur)
    except Exception:
        return default


def _latest_period(periods: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not periods:
        raise ValueError("periods is empty")
    return periods[-1]


def _build_adjustments(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    adjs = []
    for item in payload.get("one_off_adjustments", []) or []:
        adjs.append(
            {
                "id": item.get("id") or "adj_manual",
                "period": item.get("period") or (payload.get("periods") or [{}])[-1].get("period") or "",
                "category": item.get("category") or "manual",
                "sub_category": item.get("sub_category") or "",
                "direction": item.get("direction") or "subtract",
                "amount": item.get("amount") or 0,
                "currency": payload.get("currency", ""),
                "unit": payload.get("unit", ""),
                "impact_area": item.get("impact_area") or "net_income",
                "reason": item.get("reason") or "",
                "source_refs": item.get("source_refs") or [],
                "confidence": item.get("confidence") if item.get("confidence") is not None else 0.6,
            }
        )
    return adjs


def _apply_adjustments_to_net_income(reported_ni: float, adjustments: List[Dict[str, Any]]) -> float:
    adjusted = reported_ni
    for a in adjustments:
        direction = a.get("direction")
        amt = safe_float(a.get("amount"), 0)
        if direction == "subtract":
            adjusted -= amt
        elif direction == "add":
            adjusted += amt
    return adjusted


# ---------------------------------------------------------------------------
# Trend helpers
# ---------------------------------------------------------------------------

def _ocf_ni_series(periods: List[Dict[str, Any]]) -> List[Optional[float]]:
    """Return OCF/NI ratio for each period (None if not computable or NI <= 0)."""
    out: List[Optional[float]] = []
    for p in periods:
        ni_val = _num(p.get("net_income"))
        if ni_val is not None and ni_val > 0:
            out.append(_safe_div(p.get("operating_cash_flow"), ni_val))
        else:
            out.append(None)
    return out


def _count_below_in_window(series: List[Optional[float]], threshold: float, tail: int) -> int:
    """Count how many of the last `tail` values are below threshold (skip None)."""
    window = [v for v in series[-tail:] if v is not None]
    return sum(1 for v in window if v < threshold)


def _latest_run_length_below(series: List[Optional[float]], threshold: float) -> int:
    """Count the length of the trailing run of values below threshold (skip None)."""
    run = 0
    for v in reversed(series):
        if v is None:
            continue
        if v < threshold:
            run += 1
        else:
            break
    return run


def _compute_red_flags(payload: Dict[str, Any], rules: Dict[str, Any]) -> List["RedFlag"]:
    periods = payload.get("periods") or []
    if len(periods) < 2:
        return []

    latest = periods[-1]
    prev = periods[-2]
    latest_period = latest.get("period", "latest")
    archetype = str(payload.get("archetype") or "INDUSTRIAL").upper()

    # Core metrics (latest period)
    rev = latest.get("revenue")
    rev_prev = prev.get("revenue")
    ni = latest.get("net_income")
    ocf = latest.get("operating_cash_flow")
    capex = latest.get("capex")
    ar = latest.get("accounts_receivable")
    ar_prev = prev.get("accounts_receivable")
    inv = latest.get("inventory")
    inv_prev = prev.get("inventory")
    goodwill = latest.get("goodwill")
    equity = latest.get("equity")
    cash = latest.get("cash")
    st_debt = latest.get("short_term_debt")
    total_debt = latest.get("total_debt")
    other_ar = latest.get("other_receivables")
    total_assets = latest.get("total_assets")

    rev_yoy = _pct_change(rev, rev_prev)
    ar_yoy = _pct_change(ar, ar_prev)
    inv_yoy = _pct_change(inv, inv_prev)

    ocf_to_ni = _safe_div(ocf, ni) if (ni is not None and ni > 0) else None
    fcf = (ocf - abs(capex)) if (ocf is not None and capex is not None) else None
    fcf_to_ni = _safe_div(fcf, ni) if (ni is not None and ni > 0) else None

    goodwill_to_equity = _safe_div(goodwill, equity) if (equity is not None and equity > 0) else None
    st_debt_to_cash = _safe_div(st_debt, cash) if (cash is not None and cash > 0) else None
    net_debt = (total_debt - cash) if (total_debt is not None and cash is not None) else None
    net_debt_to_equity = _safe_div(net_debt, equity) if (equity is not None and equity > 0) else None
    other_ar_to_assets = (
        _safe_div(other_ar, total_assets)
        if (other_ar is not None and total_assets is not None and total_assets > 0)
        else None
    )

    flags: List[RedFlag] = []

    # fq_earn_001: net income <= 0 (loss-making)
    if ni is not None and ni <= 0:
        both_neg = ocf is not None and ocf <= 0
        flags.append(
            RedFlag(
                id=f"flag_negative_ni_{latest_period}",
                severity="high" if both_neg else "medium",
                category="earnings_quality",
                title="当期归母净利润为负（亏损）",
                description=f"{latest_period} NetIncome={ni:.2f}" + (f"，且 OCF={ocf:.2f}<=0" if both_neg else ""),
                rule_id="fq_earn_001",
                evidence_refs=[f"net_income:{latest_period}", f"operating_cash_flow:{latest_period}"],
                possible_explanations=["主业亏损或周期下行", "大额资产减值", "高研发投入期尚未盈利"],
            )
        )

    # fq_bs_005: negative equity (insolvency)
    if equity is not None and equity <= 0:
        flags.append(
            RedFlag(
                id=f"flag_negative_equity_{latest_period}",
                severity="high",
                category="balance_sheet_quality",
                title="归母净资产为负（资不抵债）",
                description=f"{latest_period} Equity={equity:.2f}<=0",
                rule_id="fq_bs_005",
                evidence_refs=[f"equity:{latest_period}"],
                possible_explanations=["持续巨额亏损侵蚀所有者权益", "严重偿债与退市风险"],
            )
        )

    # fq_bs_006: other_receivables / total_assets high (tunneling risk)
    oar_med = _rule_num(rules, "fq_bs_006", ["params", "other_ar_to_assets_gt", "medium"], 0.10)
    oar_high = _rule_num(rules, "fq_bs_006", ["params", "other_ar_to_assets_gt", "high"], 0.15)
    if other_ar_to_assets is not None and oar_med is not None and other_ar_to_assets > oar_med:
        flags.append(
            RedFlag(
                id=f"flag_other_ar_assets_{latest_period}",
                severity="high" if (oar_high is not None and other_ar_to_assets > oar_high) else "medium",
                category="balance_sheet_quality",
                title="其他应收款占总资产比例偏高（潜在资金占用风险）",
                description=f"{latest_period} OtherReceivables/TotalAssets={other_ar_to_assets:.1%}",
                rule_id="fq_bs_006",
                evidence_refs=[f"other_receivables:{latest_period}", f"total_assets:{latest_period}"],
                possible_explanations=["关联方或大股东资金占用", "大额拆借/往来款回收不确定性"],
            )
        )

    # ------------------------------------------------------------------
    # fq_cash_003: OCF/NI low (single period)
    # ------------------------------------------------------------------
    ocf_med = _rule_num(rules, "fq_cash_003", ["severity", "medium", "ocf_to_ni_lt"], 0.8)
    ocf_high = _rule_num(rules, "fq_cash_003", ["severity", "high", "ocf_to_ni_lt"], 0.5)
    if archetype != "FINANCIAL" and ocf_to_ni is not None and ocf_med is not None and ocf_to_ni < ocf_med:
        flags.append(
            RedFlag(
                id=f"flag_ocf_support_{latest_period}",
                severity="high" if (ocf_high is not None and ocf_to_ni < ocf_high) else "medium",
                category="cash_quality",
                title="经营现金流无法支撑报告净利润",
                description=f"{latest_period} OCF/NI={ocf_to_ni:.2f}，低于 {ocf_med:.2f}",
                rule_id="fq_cash_003",
                evidence_refs=[f"operating_cash_flow:{latest_period}", f"net_income:{latest_period}"],
                possible_explanations=["营运资本占用上升", "收入确认与回款错配", "一次性利润或应计偏高"],
            )
        )

    # ------------------------------------------------------------------
    # fq_cash_003t: OCF/NI 连续 N 期偏低（真正的连续 run，不是计数）
    # min_run: 触发所需的最短连续期数
    # ------------------------------------------------------------------
    trend_min_run = (safe_int(_rule_num(rules, "fq_cash_003t", ["params", "min_run"], 2), 2) or 2)
    trend_threshold = _rule_num(rules, "fq_cash_003t", ["params", "ocf_to_ni_lt"], 0.85)
    if archetype != "FINANCIAL" and trend_threshold is not None and len(periods) >= trend_min_run:
        ocf_ni_series = _ocf_ni_series(periods)
        run_len = _latest_run_length_below(ocf_ni_series, trend_threshold)
        if run_len >= trend_min_run:
            run_periods = periods[-run_len:]
            period_labels = [p.get("period", "?") for p in run_periods]
            flags.append(
                RedFlag(
                    id=f"flag_ocf_trend_{latest_period}",
                    severity="high",
                    category="cash_quality",
                    title=f"OCF/NI 连续 {run_len} 期低于 {trend_threshold:.0%}（持续恶化）",
                    description=f"连续 {run_len} 期（{', '.join(period_labels)}）OCF/NI 均 < {trend_threshold:.2f}",
                    rule_id="fq_cash_003t",
                    evidence_refs=[f"operating_cash_flow:{p.get('period', '?')}" for p in run_periods]
                               + [f"net_income:{p.get('period', '?')}" for p in run_periods],
                    possible_explanations=["盈利质量系统性下滑", "应计利润持续累积", "营运资本管理恶化"],
                )
            )

    # ------------------------------------------------------------------
    # fq_cash_005: FCF/NI low
    # ------------------------------------------------------------------
    fcf_med = _rule_num(rules, "fq_cash_005", ["severity", "medium", "fcf_to_ni_lt"], 0.6)
    fcf_high = _rule_num(rules, "fq_cash_005", ["severity", "high", "fcf_to_ni_lt"], 0.3)
    if archetype != "FINANCIAL" and fcf_to_ni is not None and fcf_med is not None and fcf_to_ni < fcf_med:
        flags.append(
            RedFlag(
                id=f"flag_fcf_support_{latest_period}",
                severity="high" if (fcf_high is not None and fcf_to_ni < fcf_high) else "medium",
                category="cash_quality",
                title="自由现金流覆盖不足",
                description=f"{latest_period} FCF/NI={fcf_to_ni:.2f}，低于 {fcf_med:.2f}（FCF=OCF-Capex）",
                rule_id="fq_cash_005",
                evidence_refs=[f"operating_cash_flow:{latest_period}", f"capex:{latest_period}", f"net_income:{latest_period}"],
                possible_explanations=["高资本开支阶段", "营运资本拖累", "利润质量偏弱"],
            )
        )

    # ------------------------------------------------------------------
    # fq_rev_001: AR growth >> revenue growth
    # ------------------------------------------------------------------
    ar_med = _rule_num(rules, "fq_rev_001", ["params", "delta_yoy_gt", "medium"], 0.20)
    ar_high = _rule_num(rules, "fq_rev_001", ["params", "delta_yoy_gt", "high"], 0.35)
    if ar_yoy is not None and rev_yoy is not None and ar_med is not None and (ar_yoy - rev_yoy) > ar_med:
        flags.append(
            RedFlag(
                id=f"flag_ar_vs_rev_{latest_period}",
                severity="high" if (ar_high is not None and (ar_yoy - rev_yoy) > ar_high) else "medium",
                category="revenue_quality",
                title="应收增速显著快于收入增速",
                description=f"{latest_period} AR YoY={ar_yoy:.1%}，Revenue YoY={rev_yoy:.1%}，差值={ar_yoy - rev_yoy:.1%}",
                rule_id="fq_rev_001",
                evidence_refs=[f"accounts_receivable:{latest_period}", f"revenue:{latest_period}"],
                possible_explanations=["渠道压货", "账期拉长", "回款风险上升", "确认节奏前置"],
            )
        )

    # ------------------------------------------------------------------
    # fq_rev_001t: AR/Revenue 比率连续上升（trailing run，语义对齐）
    # min_run: 触发所需的最短连续上升期数
    # ------------------------------------------------------------------
    ar_rev_min_run = (safe_int(_rule_num(rules, "fq_rev_001t", ["params", "min_run"], 2), 2) or 2)
    if len(periods) >= ar_rev_min_run + 1:
        # 需要 n+1 个点才能算 n 个变化方向
        ar_rev_ratios = [_safe_div(p.get("accounts_receivable"), p.get("revenue")) for p in periods]
        # 计算 trailing run of rising
        run = 0
        for i in range(len(ar_rev_ratios) - 1, 0, -1):
            curr, prev_r = ar_rev_ratios[i], ar_rev_ratios[i - 1]
            if curr is None or prev_r is None:
                break
            if curr > prev_r:
                run += 1
            else:
                break
        if run >= ar_rev_min_run:
            run_periods = periods[-(run + 1):]  # +1 因为 run 个变化需要 run+1 个点
            period_labels = [p.get("period", "?") for p in run_periods]
            flags.append(
                RedFlag(
                    id=f"flag_ar_rev_trend_{latest_period}",
                    severity="medium",
                    category="revenue_quality",
                    title=f"应收/收入比率连续 {run} 期上升（持续恶化）",
                    description=f"连续 {run} 期（{', '.join(period_labels[1:])}）应收占收入比逐期扩大",
                    rule_id="fq_rev_001t",
                    evidence_refs=[f"accounts_receivable:{p.get('period', '?')}" for p in run_periods[1:]]
                               + [f"revenue:{p.get('period', '?')}" for p in run_periods[1:]],
                    possible_explanations=["回款周期系统性拉长", "收入质量下降", "客户信用风险累积"],
                )
            )

    # ------------------------------------------------------------------
    # fq_bs_002: inventory growth >> revenue growth
    # ------------------------------------------------------------------
    inv_med = _rule_num(rules, "fq_bs_002", ["params", "delta_yoy_gt", "medium"], 0.20)
    inv_high = _rule_num(rules, "fq_bs_002", ["params", "delta_yoy_gt", "high"], 0.35)
    if inv_yoy is not None and rev_yoy is not None and inv_med is not None and (inv_yoy - rev_yoy) > inv_med:
        flags.append(
            RedFlag(
                id=f"flag_inv_vs_rev_{latest_period}",
                severity="high" if (inv_high is not None and (inv_yoy - rev_yoy) > inv_high) else "medium",
                category="balance_sheet_quality",
                title="存货增长显著快于收入增长",
                description=f"{latest_period} Inventory YoY={inv_yoy:.1%}，Revenue YoY={rev_yoy:.1%}，差值={inv_yoy - rev_yoy:.1%}",
                rule_id="fq_bs_002",
                evidence_refs=[f"inventory:{latest_period}", f"revenue:{latest_period}"],
                possible_explanations=["需求不及预期导致积压", "扩产备货", "跌价计提滞后"],
            )
        )

    # ------------------------------------------------------------------
    # fq_bs_004: goodwill / equity high
    # ------------------------------------------------------------------
    gw_med = _rule_num(rules, "fq_bs_004", ["params", "goodwill_to_equity_gt", "medium"], 0.30)
    gw_high = _rule_num(rules, "fq_bs_004", ["params", "goodwill_to_equity_gt", "high"], 0.50)
    if goodwill_to_equity is not None and gw_med is not None and goodwill_to_equity > gw_med:
        flags.append(
            RedFlag(
                id=f"flag_goodwill_{latest_period}",
                severity="high" if (gw_high is not None and goodwill_to_equity > gw_high) else "medium",
                category="balance_sheet_quality",
                title="商誉占净资产比例偏高",
                description=f"{latest_period} Goodwill/Equity={goodwill_to_equity:.1%}",
                rule_id="fq_bs_004",
                evidence_refs=[f"goodwill:{latest_period}", f"equity:{latest_period}"],
                possible_explanations=["并购扩张导致商誉累积", "被并购资产盈利不达预期引发减值风险"],
            )
        )

    # ------------------------------------------------------------------
    # fq_debt_001: short-term debt pressure vs cash
    # ------------------------------------------------------------------
    st_med = _rule_num(rules, "fq_debt_001", ["params", "st_debt_to_cash_gt", "medium"], 0.80)
    st_high = _rule_num(rules, "fq_debt_001", ["params", "st_debt_to_cash_gt", "high"], 1.20)
    if st_debt_to_cash is not None and st_med is not None and st_debt_to_cash > st_med:
        flags.append(
            RedFlag(
                id=f"flag_st_debt_cash_{latest_period}",
                severity="high" if (st_high is not None and st_debt_to_cash > st_high) else "medium",
                category="liability_structure",
                title="短债对现金压力偏高",
                description=f"{latest_period} ShortDebt/Cash={st_debt_to_cash:.2f}",
                rule_id="fq_debt_001",
                evidence_refs=[f"short_term_debt:{latest_period}", f"cash:{latest_period}"],
                possible_explanations=["短期再融资依赖", "经营现金流波动", "债务期限结构不合理"],
            )
        )

    # ------------------------------------------------------------------
    # fq_leverage_002: net debt / equity high
    # ------------------------------------------------------------------
    nd_med = _rule_num(rules, "fq_leverage_002", ["params", "net_debt_to_equity_gt", "medium"], 0.60)
    nd_high = _rule_num(rules, "fq_leverage_002", ["params", "net_debt_to_equity_gt", "high"], 1.00)
    if net_debt_to_equity is not None and nd_med is not None and net_debt_to_equity > nd_med:
        flags.append(
            RedFlag(
                id=f"flag_net_debt_equity_{latest_period}",
                severity="high" if (nd_high is not None and net_debt_to_equity > nd_high) else "medium",
                category="liability_structure",
                title="净负债占净资产比例偏高",
                description=f"{latest_period} NetDebt/Equity={net_debt_to_equity:.1%}",
                rule_id="fq_leverage_002",
                evidence_refs=[f"total_debt:{latest_period}", f"cash:{latest_period}", f"equity:{latest_period}"],
                possible_explanations=["资产负债表杠杆偏高", "利率上行敏感", "盈利下行时抗压能力下降"],
            )
        )

    # ------------------------------------------------------------------
    # Governance overlay
    # ------------------------------------------------------------------
    gov = payload.get("governance") or {}
    if gov.get("audit_opinion") not in (None, "", "unqualified"):
        flags.append(
            RedFlag(
                id=f"flag_audit_opinion_{latest_period}",
                severity="high",
                category="governance_quality",
                title="审计意见非标准",
                description=f"{latest_period} audit_opinion={gov.get('audit_opinion')}",
                rule_id="fq_gov_001",
                evidence_refs=["governance:audit_opinion"],
                possible_explanations=["会计处理存在重大不确定性", "持续经营或内控风险"],
            )
        )
    if gov.get("restatement_in_last_5y") is True:
        flags.append(
            RedFlag(
                id=f"flag_restatement_{latest_period}",
                severity="high",
                category="governance_quality",
                title="近 5 年存在财务重述",
                description="restatement_in_last_5y=true",
                rule_id="fq_gov_002",
                evidence_refs=["governance:restatement_in_last_5y"],
                possible_explanations=["会计差错更正", "收入确认/成本结转口径调整", "历史数据可比性下降"],
            )
        )
    if gov.get("regulatory_inquiry_in_last_3y") is True:
        flags.append(
            RedFlag(
                id=f"flag_reg_inquiry_{latest_period}",
                severity="medium",
                category="governance_quality",
                title="近 3 年存在监管问询/关注函",
                description="regulatory_inquiry_in_last_3y=true",
                rule_id="fq_gov_003",
                evidence_refs=["governance:regulatory_inquiry_in_last_3y"],
                possible_explanations=["信息披露质量需核查", "交易真实性或会计处理被关注"],
            )
        )

    # v10.5 dynamic red-flag guards: interim marginal deterioration & peak-earnings cycle risk
    archetype = str(payload.get("archetype") or "INDUSTRIAL").upper()
    interim = payload.get("latest_interim_period")
    if isinstance(interim, dict) and archetype != "FINANCIAL":
        i_ni = interim.get("net_income")
        i_ocf = interim.get("operating_cash_flow")
        i_per = str(interim.get("period") or "latest_interim")
        if _is_fin_num(i_ni) and _is_fin_num(i_ocf) and i_ni > 0 and i_ocf < 0:
            flags.append(
                RedFlag(
                    id=f"rf_interim_ocf_neg_{i_per}",
                    severity="medium",
                    category="cash_flow",
                    title="最新中报/季报经营现金流转负（边际恶化预警）",
                    description=f"最新报告期 {i_per} 净利润为正（{i_ni:,.0f}），但经营现金流净额为负（{i_ocf:,.0f}），存在近期回款或营运资金边际恶化信号。",
                    rule_id="fq_interim_001",
                    evidence_refs=[f"interim:{i_per}:operating_cash_flow"],
                    possible_explanations=["季节性备货/回款节奏", "下游信用收紧或应收账款加速堆积"],
                )
            )
        # v10.7 / v3.1.2: Working-capital surge vs latest FY (distinguish benign cash-rich deleveraging)
        ar_chg = interim.get("ar_vs_fy_pct")
        inv_chg = interim.get("inv_vs_fy_pct")
        pay_chg = interim.get("payables_vs_fy_pct")
        ar_to_ann_rev: float | None = None
        raw_ar_ratio = interim.get("ar_to_ann_rev_pct")
        if _is_fin_num(raw_ar_ratio):
            ar_to_ann_rev = float(raw_ar_ratio)
        else:
            i_ar = interim.get("accounts_receivable")
            i_rev = interim.get("revenue")
            if _is_fin_num(i_ar) and _is_fin_num(i_rev) and i_rev > 0:
                p_str = str(i_per or "")
                ann_mult = _annualize_factor(p_str) or 1.0
                ar_to_ann_rev = float(i_ar) / (float(i_rev) * ann_mult) * 100.0
        # Materiality gate: suppress small-base AR noise when AR / annualized revenue < 10%
        ar_material = ar_to_ann_rev is None or ar_to_ann_rev >= 10.0
        wc_notes = []
        if _is_fin_num(ar_chg) and ar_chg >= 35.0 and ar_material:
            ar_note = f"应收账款较上年末增长 +{ar_chg:.1f}%"
            if ar_to_ann_rev is not None:
                ar_note += f"（AR/年化营收 {ar_to_ann_rev:.1f}%）"
            wc_notes.append(ar_note)
        if _is_fin_num(inv_chg) and inv_chg >= 35.0:
            wc_notes.append(f"存货较上年末增长 +{inv_chg:.1f}%")
        if wc_notes:
            i_cash = interim.get("cash")
            i_debt = interim.get("total_debt")
            benign_wc = (
                _is_fin_num(inv_chg) and inv_chg <= 0.0
                and _is_fin_num(i_ocf) and _is_fin_num(i_ni)
                and i_ni > 0 and i_ocf >= i_ni
                and _is_fin_num(i_cash) and _is_fin_num(i_debt)
                and i_cash > i_debt
            )
            flags.append(
                RedFlag(
                    id=f"rf_interim_wc_surge_{i_per}",
                    severity="low" if benign_wc else "medium",
                    category="working_capital",
                    title=(
                        "最新中报/季报良性营运资金变动（现金充裕且存货下降）"
                        if benign_wc
                        else "最新中报/季报应收或存货大幅攀升（营运资金与减值风险）"
                    ),
                    description=(
                        f"最新报告期 {i_per} 出现应收扩张（{'；'.join(wc_notes)}），但存货同步下降且 OCF/NI ≥ 1.0、净现金充裕，属良性变动，仍建议核查回款节奏。"
                        if benign_wc
                        else f"最新报告期 {i_per} 出现营运资金快速扩张（{'；'.join(wc_notes)}），需核查下游回款周期拉长及原材料降价周期下的存货跌价减值风险，避免单边解读为“主动备货”。"
                    ),
                    rule_id="fq_interim_003",
                    evidence_refs=[f"interim:{i_per}:working_capital"],
                    possible_explanations=["现金充裕期主动压降票据或价格上涨" if benign_wc else "订单旺季备货与交付错配", "信用放宽冲营收或高价原材料存货跌价风险"],
                )
            )
        # v3.1.2: Payables collapse + negative OCF spiral (e.g. Seres -31B payables & -14.5B OCF)
        if _is_fin_num(pay_chg) and pay_chg <= -25.0 and _is_fin_num(i_ocf) and i_ocf < 0:
            flags.append(
                RedFlag(
                    id=f"rf_interim_payables_spiral_{i_per}",
                    severity="high",
                    category="cash_flow",
                    title="应付账款/票据剧烈收缩并抽干经营现金流（负向营运资金螺旋）",
                    description=f"最新报告期 {i_per} 应付账款及票据较上年末收缩 {pay_chg:.1f}%，同步拖累经营现金流转负（{i_ocf:,.0f}），存在供应链信用收紧与现金失血风险。",
                    rule_id="fq_interim_004",
                    evidence_refs=[f"interim:{i_per}:accounts_payable", f"interim:{i_per}:operating_cash_flow"],
                    possible_explanations=["销量下滑触发应付账期反噬", "供应商收紧信用账期"],
                )
            )

    # v10.7: Single-quarter standalone OCF cliff guard (catches Q3 OCF collapse masked by H1 cumulative OCF)
    single_q = payload.get("latest_single_quarter")
    if isinstance(single_q, dict) and archetype != "FINANCIAL":
        sq_ni = single_q.get("net_income")
        sq_ocf = single_q.get("operating_cash_flow")
        sq_per = str(single_q.get("period") or "latest_quarter")
        if _is_fin_num(sq_ni) and _is_fin_num(sq_ocf) and sq_ni > 0:
            sq_ratio = sq_ocf / sq_ni
            if sq_ratio < 0.35:
                # Calibrate severity by cumulative YTD cash conversion: if YTD OCF/NI remains
                # healthy (>= 0.85x), treat a single-quarter dip as medium working-capital timing
                # rather than a high-severity cash cliff.
                has_wc_surge = any(rf.rule_id == "fq_interim_003" for rf in flags)
                ytd_healthy = False
                if not has_wc_surge and isinstance(interim, dict):
                    i_ni_ytd = interim.get("net_income")
                    i_ocf_ytd = interim.get("operating_cash_flow")
                    if (
                        _is_fin_num(i_ni_ytd)
                        and _is_fin_num(i_ocf_ytd)
                        and i_ni_ytd > 0
                        and (i_ocf_ytd / i_ni_ytd) >= 0.85
                    ):
                        ytd_healthy = True
                flags.append(
                    RedFlag(
                        id=f"rf_single_q_ocf_cliff_{sq_per}",
                        severity="medium" if ytd_healthy else "high",
                        category="cash_flow",
                        title="最新单季经营现金流断崖（单季 OCF/NI < 0.35x）",
                        description=(
                            f"最新单季 {sq_per} 归母净利润 {sq_ni:,.0f}，但单季经营现金流仅 {sq_ocf:,.0f}"
                            f"（单季 OCF/NI = {sq_ratio:.2f}x），边际现金回款质量显著弱于历史年报，存在盈利质量滞后失真风险。"
                        ),
                        rule_id="fq_interim_002",
                        evidence_refs=[f"single_quarter:{sq_per}:operating_cash_flow"],
                        possible_explanations=["单季大额采购/备货或票据贴现节奏变化", "应收账款恶化或下游客户回款延期"],
                    )
                )

    if len(periods) >= 3 and archetype != "FINANCIAL":
        prior_nis = [ni for p in periods[:-1] if (ni := _num(p.get("net_income"))) is not None and ni > 0]
        latest_ni = _num(periods[-1].get("net_income"))
        cycle_triggered = False
        if prior_nis and latest_ni is not None and latest_ni > 0:
            sorted_p = sorted(prior_nis)
            med_ni = sorted_p[len(sorted_p) // 2]
            if med_ni > 0 and (latest_ni / med_ni) >= 1.65:
                cycle_triggered = True
                flags.append(
                    RedFlag(
                        id=f"rf_peak_earnings_cycle_{periods[-1].get('period', '')}",
                        severity="medium",
                        category="cyclicality",
                        title="盈利显著高于历史中枢（周期高点/景气顶部风险）",
                        description=f"最新期净利润（{latest_ni:,.0f}）达到前序年度中位数（{med_ni:,.0f}）的 {latest_ni/med_ni:.2f} 倍，若属周期品需采用中枢盈利（Mid-Cycle）重估，防范高点接盘。",
                        rule_id="fq_cycle_001",
                        evidence_refs=[f"period:{periods[-1].get('period', '')}:net_income"],
                        possible_explanations=["大宗商品/周期景气顶部", "新产品放量或结构性盈利上台阶"],
                    )
                )
        # v3.1.2: Also check annualized interim net_income vs historical annual median
        if not cycle_triggered and isinstance(interim, dict):
            interim_ann_mult = _annualize_factor(str(interim.get("period") or ""))
            i_ni_val = _num(interim.get("net_income"))
            all_fy_nis = [ni for p in periods if (ni := _num(p.get("net_income"))) is not None and ni > 0]
            if interim_ann_mult and i_ni_val is not None and i_ni_val > 0 and all_fy_nis:
                ann_ni = i_ni_val * interim_ann_mult
                sorted_all = sorted(all_fy_nis)
                med_all = sorted_all[len(sorted_all) // 2]
                if med_all > 0 and (ann_ni / med_all) >= 1.65:
                    flags.append(
                        RedFlag(
                            id=f"rf_peak_earnings_cycle_{interim.get('period', 'interim')}",
                            severity="medium",
                            category="cyclicality",
                            title="最新年化盈利显著高于历史中枢（周期高点/景气顶部风险）",
                            description=f"最新期 {interim.get('period', '')} 年化净利润（{ann_ni:,.0f}）达到历史年度中位数（{med_all:,.0f}）的 {ann_ni/med_all:.2f} 倍，须防范周期景气极值外推。",
                            rule_id="fq_cycle_001",
                            evidence_refs=[f"interim:{interim.get('period', '')}:net_income"],
                            possible_explanations=["大宗商品/周期景气极值剪刀差", "阶段性盈利脉冲不可持续"],
                        )
                    )

    # v3.1.2 Guard 1: Stale financial snapshot (missing interim/quarterly data > 210 days)
    as_of_dt = _parse_iso_date(payload.get("as_of_date"))
    candidate_dates = []
    if periods:
        d = _parse_iso_date(periods[-1].get("period"))
        if d:
            candidate_dates.append((d, str(periods[-1].get("period"))))
    if isinstance(interim, dict):
        d = _parse_iso_date(interim.get("period"))
        if d:
            candidate_dates.append((d, str(interim.get("period"))))
    if isinstance(single_q, dict):
        d = _parse_iso_date(single_q.get("report_period") or single_q.get("period"))
        if d:
            candidate_dates.append((d, str(single_q.get("period"))))
    if as_of_dt and candidate_dates:
        newest_dt, newest_lbl = max(candidate_dates, key=lambda x: x[0])
        lag_days = _days_between(newest_dt, as_of_dt)
        if lag_days is not None and lag_days > 210:
            flags.append(
                RedFlag(
                    id=f"rf_stale_financials_{newest_lbl}",
                    severity="medium",
                    category="data_freshness",
                    title="财报快照滞后（缺失最新中报/季报，严禁高评级放行）",
                    description=f"评估基准日 {payload.get('as_of_date')} 距最新财务期 {newest_lbl} 已滞后 {lag_days} 天（>210天），缺失最新中报/季报边际变化，存在基本面断崖未被捕获的风险。",
                    rule_id="fq_stale_001",
                    evidence_refs=[f"period:{newest_lbl}:staleness"],
                    possible_explanations=["快照未同步最新中报或三季报", "港股/美股财报披露节奏差异"],
                )
            )

    # Inspect latest active period (prefer interim when present for timely QoE checks)
    active_p = interim if isinstance(interim, dict) else (periods[-1] if periods else {})
    active_lbl = str(active_p.get("period") or latest_period)

    # v3.1.2 Guard 2: SBC / FCF dilution guard (catches COIN 102.7% SBC/FCF)
    if archetype != "FINANCIAL":
        sbc_src_p = active_p
        sbc_lbl = active_lbl
        sbc_val = _num(active_p.get("sbc_expense"))
        if sbc_val is None:
            sbc_val = _num(active_p.get("stock_based_compensation"))
        if sbc_val is None and periods:
            fy_sbc = _num(periods[-1].get("sbc_expense"))
            if fy_sbc is None:
                fy_sbc = _num(periods[-1].get("stock_based_compensation"))
            if fy_sbc is not None:
                sbc_val = fy_sbc
                sbc_src_p = periods[-1]
                sbc_lbl = str(periods[-1].get("period") or latest_period)
        act_ocf = _num(sbc_src_p.get("operating_cash_flow"))
        act_capex = _num(sbc_src_p.get("capex")) or 0.0
        act_fcf = (act_ocf - abs(act_capex)) if act_ocf is not None else None
        if sbc_val is not None and sbc_val > 0 and act_fcf is not None:
            if act_fcf <= 0 or (sbc_val / act_fcf) >= 0.50:
                ratio_txt = "FCF≤0" if act_fcf <= 0 else f"{sbc_val / act_fcf * 100:.1f}%"
                flags.append(
                    RedFlag(
                        id=f"rf_sbc_dilution_{sbc_lbl}",
                        severity="high",
                        category="earnings_quality",
                        title="股权激励严重吞噬自由现金流（SBC/FCF ≥ 50%）",
                        description=f"报告期 {sbc_lbl} 股权激励费用 {sbc_val:,.0f}，占自由现金流比例高达 {ratio_txt}，扣除 SBC 后真实股东自由现金流严重恶化。",
                        rule_id="fq_sbc_001",
                        evidence_refs=[f"period:{sbc_lbl}:sbc_expense"],
                        possible_explanations=["高稀释科技/加密平台激励结构", "周期下行期现金流缩水导致SBC占比失控"],
                    )
                )
            elif (sbc_val / act_fcf) >= 0.25:
                flags.append(
                    RedFlag(
                        id=f"rf_sbc_dilution_{sbc_lbl}",
                        severity="medium",
                        category="earnings_quality",
                        title="股权激励占自由现金流偏高（SBC/FCF 25%–50%）",
                        description=f"报告期 {sbc_lbl} 股权激励费用占自由现金流 {sbc_val / act_fcf * 100:.1f}%，估值须按扣除 SBC 后的真实 FCF 折算。",
                        rule_id="fq_sbc_001",
                        evidence_refs=[f"period:{sbc_lbl}:sbc_expense"],
                        possible_explanations=["SaaS/成长型企业常态股权激励"],
                    )
                )

    # v3.1.2 Guard 3: Core operating / deducted profit vs GAAP NI illusion (COIN, Seres, CM Port)
    if archetype != "FINANCIAL":
        check_slices = [(active_lbl, active_p)]
        if isinstance(single_q, dict):
            check_slices.append((str(single_q.get("period") or "single_q"), single_q))
        qoe_flagged = False
        for sl_lbl, sl in check_slices:
            if qoe_flagged:
                break
            sl_ni = sl.get("net_income")
            if not _is_fin_num(sl_ni) or sl_ni <= 0:
                continue
            sl_op = sl.get("operating_profit")
            sl_ded = sl.get("deducted_net_profit")
            sl_fv = sl.get("fair_value_change_gain")
            sl_nr = sl.get("non_recurring_gain")
            sl_assoc = sl.get("associate_profit")
            if (_is_fin_num(sl_op) and sl_op < 0) or (_is_fin_num(sl_ded) and sl_ded < 0):
                qoe_flagged = True
                flags.append(
                    RedFlag(
                        id=f"rf_qoe_core_loss_{sl_lbl}",
                        severity="high",
                        category="earnings_quality",
                        title="主业亏损但表观盈利（非经常项或公允价值重估粉饰）",
                        description=f"报告期 {sl_lbl} 表观归母净利润为正（{sl_ni:,.0f}），但核心营业利润或扣非净利润为负，盈利完全依赖一次性处置或公允价值重估。",
                        rule_id="fq_qoe_001",
                        evidence_refs=[f"period:{sl_lbl}:operating_profit"],
                        possible_explanations=["加密/金融资产公允价值重估收益", "处置子公司一次性投资收益"],
                    )
                )
            elif (
                (_is_fin_num(sl_fv) and sl_fv / sl_ni >= 0.50)
                or (_is_fin_num(sl_nr) and sl_nr / sl_ni >= 0.50)
                or (_is_fin_num(sl_assoc) and sl_assoc / sl_ni >= 0.60)
            ):
                qoe_flagged = True
                flags.append(
                    RedFlag(
                        id=f"rf_qoe_noncore_heavy_{sl_lbl}",
                        severity="medium",
                        category="earnings_quality",
                        title="盈利高度依赖非经常项、公允价值重估或非并表联营利润",
                        description=f"报告期 {sl_lbl} 超过半数表观净利润来自非主业重估、非经常性收益或非并表联营企业，需按实收现金分红与扣非口径折价重估。",
                        rule_id="fq_qoe_001",
                        evidence_refs=[f"period:{sl_lbl}:non_recurring_gain"],
                        possible_explanations=["参股联营企业（如港口/金融）权益法利润占比高", "阶段性非经常性损益波动"],
                    )
                )

    # v3.1.2/3.1.3 Guard 4: Short-term debt maturity wall using unrestricted usable cash
    if archetype != "FINANCIAL":
        td_val = _num(active_p.get("total_debt"))
        if td_val is None:
            td_val = _num(total_debt)
        sd_val = _num(active_p.get("short_term_debt"))
        if sd_val is None:
            sd_val = _num(st_debt)
        raw_ca = _num(active_p.get("cash"))
        if raw_ca is None:
            raw_ca = _num(cash)
        restr_ca = _num(active_p.get("restricted_cash")) or 0.0
        client_dep = _num(active_p.get("clearing_client_deposits")) or 0.0
        ca_val = (
            max(0.0, raw_ca - max(0.0, restr_ca) - max(0.0, client_dep))
            if raw_ca is not None
            else None
        )
        cr_val = _num(active_p.get("current_ratio"))
        if (
            td_val is not None and td_val > 0
            and sd_val is not None and (sd_val / td_val) >= 0.65
            and ca_val is not None and ca_val < sd_val
        ):
            severe_wall = (ca_val < 0.60 * sd_val) and (cr_val is not None and cr_val < 1.0)
            flags.append(
                RedFlag(
                    id=f"rf_st_debt_wall_{active_lbl}",
                    severity="high" if severe_wall else "medium",
                    category="balance_sheet",
                    title="短期债务集中到期（1年内到期债务占比 ≥ 65% 且非受限现金不足覆盖）",
                    description=f"报告期 {active_lbl} 短期有息债占比达 {sd_val / td_val * 100:.1f}%，扣除受限资金及客户备付金后可用现金无法覆盖短债，存在再融资与利率重定价风险。",
                    rule_id="fq_debt_002",
                    evidence_refs=[f"period:{active_lbl}:short_term_debt"],
                    possible_explanations=["集团债务期限结构短化", "依赖银行授信滚续到期债务"],
                )
            )

    # v3.1.2/3.1.3 Guard 5: Debt-funded dividend deficit using unrestricted usable cash
    if archetype != "FINANCIAL":
        div_src_p = active_p
        div_lbl = active_lbl
        div_val = _num(active_p.get("cash_dividend_paid"))
        if div_val is None and periods:
            fy_div = _num(periods[-1].get("cash_dividend_paid"))
            if fy_div is not None:
                div_val = fy_div
                div_src_p = periods[-1]
                div_lbl = str(periods[-1].get("period") or latest_period)
        act_ocf2 = _num(div_src_p.get("operating_cash_flow"))
        act_capex2 = _num(div_src_p.get("capex")) or 0.0
        act_fcf2 = (act_ocf2 - abs(act_capex2)) if act_ocf2 is not None else _num(fcf)
        raw_ca2 = _num(div_src_p.get("cash"))
        restr_ca2 = _num(div_src_p.get("restricted_cash")) or 0.0
        client_dep2 = _num(div_src_p.get("clearing_client_deposits")) or 0.0
        usable_ca2 = (
            max(0.0, raw_ca2 - max(0.0, restr_ca2) - max(0.0, client_dep2))
            if raw_ca2 is not None
            else None
        )
        td2 = _num(div_src_p.get("total_debt"))
        act_nd = (
            (td2 - usable_ca2)
            if td2 is not None and usable_ca2 is not None
            else _num(net_debt)
        )
        if (
            div_val is not None and div_val > 0
            and act_nd is not None and act_nd > 0
            and act_fcf2 is not None and act_fcf2 < div_val
        ):
            severe_div = act_fcf2 <= 0 or (act_nd / max(1.0, act_fcf2)) > 4.0
            flags.append(
                RedFlag(
                    id=f"rf_div_fcf_deficit_{div_lbl}",
                    severity="high" if severe_div else "medium",
                    category="capital_allocation",
                    title="自由现金流无法覆盖现金分红（高杠杆耗现/借债分红风险）",
                    description=f"报告期 {div_lbl} 现金分红 {div_val:,.0f} 高于同期自由现金流 {act_fcf2:,.0f}，且存在净债务 {act_nd:,.0f}，高股息可持续性存疑。",
                    rule_id="fq_div_001",
                    evidence_refs=[f"period:{div_lbl}:cash_dividend_paid"],
                    possible_explanations=["专利悬崖或资本开支高峰期维持名义分红", "依靠资产处置或发债维持派息"],
                )
            )

    # v3.1.2 Guard 6: Financial / Insurance OCI divergence & thin capital/solvency
    if archetype == "FINANCIAL":
        comp_inc = active_p.get("comprehensive_income")
        fin_ni = active_p.get("net_income")
        if _is_fin_num(comp_inc) and _is_fin_num(fin_ni) and fin_ni > 0 and comp_inc < 0:
            flags.append(
                RedFlag(
                    id=f"rf_fin_oci_divergence_{active_lbl}",
                    severity="high",
                    category="earnings_quality",
                    title="金融/险企净利润与综合收益严重背离（净资产侵蚀风险）",
                    description=f"报告期 {active_lbl} 归母净利润为正（{fin_ni:,.0f}），但归母综合收益总额为负（{comp_inc:,.0f}），OCI 浮亏正在侵蚀净资产与内含价值。",
                    rule_id="fq_fin_001",
                    evidence_refs=[f"period:{active_lbl}:comprehensive_income"],
                    possible_explanations=["权益/债券公允价值大额浮亏计入OCI", "通过兑现浮盈粉饰利润表"],
                )
            )
        cet1 = active_p.get("cet1_ratio")
        solv = active_p.get("comprehensive_solvency_ratio")
        if (_is_fin_num(cet1) and cet1 < 0.085) or (_is_fin_num(solv) and solv < 1.65):
            flags.append(
                RedFlag(
                    id=f"rf_fin_thin_capital_{active_lbl}",
                    severity="medium",
                    category="balance_sheet",
                    title="金融/险企核心资本或偿付能力安全垫偏薄",
                    description=f"报告期 {active_lbl} 核心一级资本充足率或综合偿付能力偏低，存在外源补血稀释或业务扩张受限风险。",
                    rule_id="fq_fin_002",
                    evidence_refs=[f"period:{active_lbl}:capital_adequacy"],
                    possible_explanations=["风险加权资产扩张快于内生留存", "利率下行压低寿险偿付能力"],
                )
            )

    # v3.1.3 Guard 7: Equity dilution surge (e.g. EQT all-stock M&A ~27% dilution, heavy SBC share expansion)
    sh_curr = _num(active_p.get("diluted_shares"))
    sh_prev = None
    if sh_curr is not None and sh_curr > 0:
        if isinstance(interim, dict) and periods:
            sh_prev = _num(periods[-1].get("diluted_shares"))
        elif len(periods) >= 2:
            sh_prev = _num(periods[-2].get("diluted_shares"))
    if sh_curr is not None and sh_prev is not None and sh_prev > 0:
        dil_pct = (sh_curr - sh_prev) / sh_prev
        if dil_pct >= 0.10:
            flags.append(
                RedFlag(
                    id=f"rf_equity_dilution_{active_lbl}",
                    severity="high" if dil_pct >= 0.20 else "medium",
                    category="capital_allocation",
                    title="股本显著扩张/摊薄风险（稀释股本增幅 ≥ 10%）",
                    description=f"报告期 {active_lbl} 稀释股本较上期扩张 {dil_pct * 100:.1f}%，每股内在价值与盈利存在显著摊薄风险。",
                    rule_id="fq_dil_001",
                    evidence_refs=[f"period:{active_lbl}:diluted_shares"],
                    possible_explanations=["全股并购换股摊薄", "大规模股权激励行权或增发配股"],
                )
            )

    # v3.1.3 Guard 8: Material asset / credit impairment shock (e.g. PFE Seagen impairment, TTE Q3 impairment)
    if archetype != "FINANCIAL":
        imp_asset = abs(_num(active_p.get("asset_impairment_loss")) or 0.0)
        imp_credit = abs(_num(active_p.get("credit_impairment_loss")) or 0.0)
        total_imp = imp_asset + imp_credit
        act_ni_imp = _num(active_p.get("net_income"))
        act_op_imp = _num(active_p.get("operating_profit"))
        act_eq_imp = _num(active_p.get("equity"))
        if act_eq_imp is None:
            act_eq_imp = _num(equity)
        profit_base = max(
            abs(act_op_imp) if act_op_imp is not None else 0.0,
            abs(act_ni_imp) if act_ni_imp is not None else 0.0,
        )
        imp_vs_profit = (total_imp / profit_base) if profit_base > 0 else 0.0
        imp_vs_eq = (total_imp / act_eq_imp) if (act_eq_imp is not None and act_eq_imp > 0) else 0.0
        if total_imp > 0 and (imp_vs_profit >= 0.30 or imp_vs_eq >= 0.05):
            severe_imp = imp_vs_profit >= 0.50 or imp_vs_eq >= 0.10
            flags.append(
                RedFlag(
                    id=f"rf_material_impairment_{active_lbl}",
                    severity="high" if severe_imp else "medium",
                    category="earnings_quality",
                    title="大额资产或信用减值冲击（历史并购/存货/应收质量承压）",
                    description=f"报告期 {active_lbl} 资产与信用减值合计 {total_imp:,.0f}（占盈利基数 {imp_vs_profit * 100:.1f}%、占净资产 {imp_vs_eq * 100:.1f}%），反映并购商誉、存货或应收资产质量承压。",
                    rule_id="fq_imp_001",
                    evidence_refs=[f"period:{active_lbl}:asset_impairment_loss"],
                    possible_explanations=["并购管线或资产大额减值", "原材料跌价引发存货减值或客户信用恶化"],
                )
            )

    # v3.1.3 Guard 9: Extreme customer / supplier concentration (e.g. Seres top supplier >70%)
    top5_cust = _num(active_p.get("top5_customer_ratio"))
    top5_supp = _num(active_p.get("top5_supplier_ratio"))
    if (top5_cust is not None and top5_cust >= 0.70) or (top5_supp is not None and top5_supp >= 0.70):
        max_conc = max(top5_cust or 0.0, top5_supp or 0.0)
        flags.append(
            RedFlag(
                id=f"rf_counterparty_concentration_{active_lbl}",
                severity="high" if max_conc >= 0.85 else "medium",
                category="governance",
                title="前五大客户或供应商极度集中（占比 ≥ 70%）",
                description=f"报告期 {active_lbl} 前五大客户/供应商集中度最高达 {max_conc * 100:.1f}%，存在议价权失衡、关联采购依赖或单一主体断供风险。",
                rule_id="fq_conc_001",
                evidence_refs=[f"period:{active_lbl}:concentration"],
                possible_explanations=["高度依赖单一生态合作伙伴或大客户", "垂直行业头部客户天然集中"],
            )
        )

    # v3.1.8 High-growth benign working-capital expansion guard (e.g. NVDA hyper-growth with healthy OCF/NI)
    if archetype != "FINANCIAL" and rev_yoy is not None and rev_yoy >= 0.40 and ocf_to_ni is not None and ocf_to_ni >= 0.80:
        op_now = _num(latest.get("operating_profit"))
        op_prv = _num(prev.get("operating_profit"))
        rev_f = _num(rev)
        rev_prev_f = _num(rev_prev)
        margin_ok = True
        if op_now is not None and op_prv is not None and rev_f is not None and rev_prev_f is not None and rev_f > 0 and rev_prev_f > 0:
            margin_ok = (op_now / rev_f) >= (op_prv / rev_prev_f) - 0.03
        if margin_ok:
            _wc_rules = {"fq_rev_001", "fq_rev_001t", "fq_bs_002", "fq_cycle_001"}
            for fl in flags:
                if fl.rule_id in _wc_rules:
                    fl.severity = "low"
                    if "良性扩产备货" not in fl.title:
                        fl.title = f"{fl.title}（高增长期良性扩产备货候选，需人工核验）"

    return flags


def _build_min_evidence(payload: Dict[str, Any], red_flags: List[RedFlag]) -> List[EvidenceItem]:
    company = payload.get("company", "")
    as_of_date = payload.get("as_of_date", "")
    source = payload.get("source") or "user_provided_or_sample"

    evidence: List[EvidenceItem] = []
    evidence.append(
        EvidenceItem(
            id=f"evi_financial_facts_{company}_{as_of_date}",
            source=source,
            as_of_date=as_of_date,
            confidence=0.75,
            notes="结构化财务事实（MVP），用于红旗与评分计算",
            payload={"company": company, "period_count": len(payload.get("periods") or [])},
        )
    )

    seen = set()
    for rf in red_flags:
        for ref in rf.evidence_refs:
            if isinstance(ref, str) and ref.startswith("evi_"):
                evi_id = ref
                ref_payload: Dict[str, Any] = {"ref": ref}
            else:
                evi_id = f"evi_metric_{company}_{as_of_date}_{ref}".replace(":", "_")
                ref_payload = {"ref": ref}
            if evi_id in seen:
                continue
            seen.add(evi_id)
            evidence.append(
                EvidenceItem(
                    id=evi_id,
                    source=source,
                    as_of_date=as_of_date,
                    confidence=0.6,
                    notes="指标级证据占位（MVP）：后续可映射到具体报表行/附注/公告来源",
                    payload=ref_payload,
                )
            )
    return evidence


def _evidence_id(company: str, as_of_date: str, ref: str) -> str:
    return f"evi_metric_{company}_{as_of_date}_{ref}".replace(":", "_")


def _rewrite_red_flag_refs_to_evidence_ids(payload: Dict[str, Any], red_flags: List[RedFlag]) -> None:
    company = payload.get("company", "")
    as_of_date = payload.get("as_of_date", "")
    for rf in red_flags:
        rf.evidence_refs = [_evidence_id(company, as_of_date, r) for r in rf.evidence_refs]


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

def _compute_accrual_quality(periods: List[Dict[str, Any]]) -> float:
    """
    应计质量（Accrual Quality）：基于 Sloan (1996) 思路的简化版。
    公式：accrual_ratio = (NI - OCF) / avg_total_assets
    - 优先用 total_assets；若缺失则 fallback 到 equity（需在 notes 中标注）
    - 应计比率越低（甚至为负）越好：OCF > NI 说明利润有现金支撑
    - 返回 [0,1]，1 = 应计比率低（质量好）
    """
    if len(periods) < 2:
        return 0.5  # 数据不足，中性

    accrual_ratios = []
    for i in range(1, len(periods)):
        p = periods[i]
        p_prev = periods[i - 1]
        ni = p.get("net_income")
        ocf = p.get("operating_cash_flow")
        # 优先 total_assets，fallback equity
        assets = p.get("total_assets")
        assets_prev = p_prev.get("total_assets")
        if assets is None or assets_prev is None:
            assets = p.get("equity")
            assets_prev = p_prev.get("equity")
        if ni is None or ocf is None or assets is None or assets_prev is None:
            continue
        avg_assets = (assets + assets_prev) / 2
        if avg_assets == 0:
            continue
        accrual_ratio = (ni - ocf) / avg_assets
        accrual_ratios.append(accrual_ratio)

    if not accrual_ratios:
        return 0.5

    avg_accrual = sum(accrual_ratios) / len(accrual_ratios)
    # 应计比率越低越好（lower-is-better）：
    #   avg_accrual <= -0.02 → score=1.0（OCF 显著超过 NI，现金质量好）
    #   avg_accrual == 0.00  → score=0.80（利润与现金匹配）
    #   avg_accrual >= +0.08 → score=0.0（NI 显著超过 OCF，应计堆积）
    score = _score_from_ratio(avg_accrual, good=(-0.05, -0.02), bad=(0.08, 0.12))
    return round(score, 4)


def _compute_scores(payload: Dict[str, Any], red_flags: List[RedFlag]) -> Dict[str, float]:
    periods = payload.get("periods") or []
    if not periods:
        return {
            "earnings_quality": 0.0,
            "accrual_quality": 0.0,
            "cash_quality": 0.0,
            "balance_sheet_quality": 0.0,
            "governance_quality": 0.0,
            "overall": 0.0,
        }

    latest = _latest_period(periods)
    ni = _num(latest.get("net_income"))
    ocf = _num(latest.get("operating_cash_flow"))
    capex = _num(latest.get("capex"))
    equity = _num(latest.get("equity"))
    goodwill = _num(latest.get("goodwill"))
    cash = _num(latest.get("cash"))
    total_debt = _num(latest.get("total_debt"))
    other_ar = _num(latest.get("other_receivables"))
    total_assets = _num(latest.get("total_assets"))

    ocf_to_ni = _safe_div(ocf, ni) if (ni is not None and ni > 0) else None
    fcf = (ocf - abs(capex)) if (ocf is not None and capex is not None) else None
    fcf_to_ni = _safe_div(fcf, ni) if (ni is not None and ni > 0) else None

    goodwill_to_equity = _safe_div(goodwill, equity) if (equity is not None and equity > 0) else None
    net_debt = (total_debt - cash) if (total_debt is not None and cash is not None) else None
    net_debt_to_equity = _safe_div(net_debt, equity) if (equity is not None and equity > 0) else None
    other_ar_to_assets = (
        _safe_div(other_ar, total_assets)
        if (other_ar is not None and total_assets is not None and total_assets > 0)
        else None
    )

    archetype = str(payload.get("archetype") or "INDUSTRIAL").upper()
    if ni is not None and ni <= 0:
        cash_score = 0.0 if (ocf is not None and ocf <= 0) else 0.35
    elif archetype == "FINANCIAL":
        # Banks/insurers carry deposits, loans, and policy float inside OCF; industrial OCF/FCF ratios do not apply.
        cash_score = 0.75
    else:
        cash_score = (
            0.55 * _score_from_ratio(ocf_to_ni, good=(0.9, 1.2), bad=(0.3, 0.7))
            + 0.45 * _score_from_ratio(fcf_to_ni, good=(0.7, 1.0), bad=(0.1, 0.5))
        )
    rf_rule_ids = {rf.rule_id for rf in red_flags}
    if "fq_interim_001" in rf_rule_ids:
        cash_score = min(0.55, cash_score - 0.40)
    elif "fq_interim_002" in rf_rule_ids:
        fq2_high = any(rf.rule_id == "fq_interim_002" and rf.severity == "high" for rf in red_flags)
        cash_score = min(0.65, cash_score - 0.35) if fq2_high else (cash_score - 0.15)
    cash_score = _clamp(cash_score, 0.0, 1.0)

    if equity is not None and equity <= 0:
        bs_score = 0.0
    elif archetype == "FINANCIAL":
        bs_score = _clamp(
            0.7 * _score_from_ratio(goodwill_to_equity, good=(0.0, 0.05), bad=(0.35, 0.6))
            + 0.3 * 0.85,
            0.0, 1.0,
        )
    else:
        bs_score = _clamp(
            0.5 * _score_from_ratio(goodwill_to_equity, good=(0.0, 0.05), bad=(0.35, 0.6))
            + 0.5 * _score_from_ratio(net_debt_to_equity, good=(-0.2, 0.0), bad=(0.6, 1.2)),
            0.0, 1.0,
        )

    gov = payload.get("governance") or {}
    gov_score = 1.0
    if gov.get("audit_opinion") not in (None, "", "unqualified"):
        gov_score -= 0.5
    if gov.get("restatement_in_last_5y") is True:
        gov_score -= 0.25
    if gov.get("cfo_turnover_in_last_3y") is True:
        gov_score -= 0.10
    if gov.get("regulatory_inquiry_in_last_3y") is True:
        gov_score -= 0.10
    if gov.get("related_party_transactions_flag") is True:
        gov_score -= 0.10
    if gov.get("equity_pledge_flag") is True:
        gov_score -= 0.10
    if gov.get("auditor_changed_recently") is True:
        gov_score -= 0.15
    if gov.get("is_st") is True:
        gov_score -= 0.30
    gov_score = _clamp(gov_score, 0.0, 1.0)

    # 独立应计质量维度（Sloan 简化版）
    accrual_score = (0.75 if (ni is None or ni > 0) else 0.35) if archetype == "FINANCIAL" else _compute_accrual_quality(periods)

    has_high_sbc = any(r.rule_id == "fq_sbc_001" and r.severity == "high" for r in red_flags)
    if has_high_sbc:
        cash_score = min(0.40, cash_score)

    # earnings_quality = 应计质量 + 现金转化 + 治理基础的加权合成
    earnings_score = _clamp(0.40 * accrual_score + 0.40 * cash_score + 0.20 * gov_score, 0.0, 1.0)

    # red flag penalty（上限 0.25）
    penalty = min(
        0.25,
        sum(0.08 if r.severity == "high" else (0.04 if r.severity == "medium" else 0.02) for r in red_flags),
    )

    overall = _clamp(
        0.25 * earnings_score + 0.20 * accrual_score + 0.25 * cash_score + 0.20 * bs_score + 0.10 * gov_score - penalty,
        0.0, 1.0,
    )
    # Structural caps for insolvency, dual-negative loss, stale snapshots, SBC/QoE/Financial defects
    if (equity is not None and equity <= 0) or (ni is not None and ni <= 0 and ocf is not None and ocf <= 0):
        overall = min(0.40, overall)
    if "fq_interim_004" in rf_rule_ids:
        overall = min(0.48, overall)
    if any(r.rule_id in {"fq_qoe_001", "fq_fin_001"} and r.severity == "high" for r in red_flags):
        overall = min(0.55, overall)
    if has_high_sbc:
        overall = min(0.58, overall)
    if any(r.rule_id == "fq_imp_001" and r.severity == "high" for r in red_flags):
        overall = min(0.60, overall)
    if any(r.rule_id == "fq_dil_001" and r.severity == "high" for r in red_flags):
        overall = min(0.62, overall)
    if "fq_stale_001" in rf_rule_ids:
        overall = min(0.74, overall)
    if archetype == "FINANCIAL":
        interim_p = payload.get("latest_interim_period")
        fin_sources = [p for p in (interim_p, latest) if isinstance(p, dict)]
        has_fin_metrics = any(
            _num(src.get(k)) is not None
            for src in fin_sources
            for k in ("cet1_ratio", "comprehensive_solvency_ratio", "comprehensive_income")
        )
        if not has_fin_metrics:
            overall = min(0.74, overall)
    if (ni is not None and ni <= 0) or (other_ar_to_assets is not None and other_ar_to_assets > 0.15):
        overall = min(0.60, overall)

    return {
        "earnings_quality": round(earnings_score, 4),
        "accrual_quality": round(accrual_score, 4),
        "cash_quality": round(cash_score, 4),
        "balance_sheet_quality": round(bs_score, 4),
        "governance_quality": round(gov_score, 4),
        "overall": round(overall, 4),
    }


def _grade_from_overall(overall: float) -> str:
    if overall >= 0.80:
        return "A"
    if overall >= 0.65:
        return "B"
    if overall >= 0.45:
        return "C"
    return "D"


def _build_verdict(payload: Dict[str, Any], scores: Dict[str, float], red_flags: List[RedFlag]) -> Dict[str, Any]:
    overall = safe_float(scores.get("overall"), 0.0)
    grade = _grade_from_overall(overall)

    key_uncertainties = []
    if len(payload.get("periods") or []) < 5:
        key_uncertainties.append("历史期间不足 5 年，部分红旗与趋势判断可能失真")

    if any(r.category == "revenue_quality" and r.severity in ("high", "medium") for r in red_flags):
        key_uncertainties.append("收入确认与回款匹配关系需进一步核验（应收与收入增速差异）")

    if any(r.rule_id in ("fq_cash_003t",) for r in red_flags):
        key_uncertainties.append("OCF/NI 趋势性下滑，需核查是否为结构性盈利质量问题")

    summary = "以应计质量、现金转化、资产负债表风险与治理基础信号为核心的 FQE MVP 结论。"
    if red_flags:
        summary += f" 当前命中红旗 {len(red_flags)} 项（含趋势），整体评分={overall:.2f}，等级={grade}。"

    confidence = 0.75
    if not payload.get("governance"):
        confidence -= 0.15
    high_cnt = sum(1 for r in red_flags if r.severity == "high")
    confidence -= min(0.20, 0.05 * high_cnt)
    confidence = _clamp(confidence, 0.3, 0.9)

    return {
        "key_strengths": [],
        "key_uncertainties": key_uncertainties,
        "verdict": {"grade": grade, "summary": summary, "confidence": round(confidence, 4)},
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def default_fqe_rules_path() -> Path:
    """Return the packaged default FQE rules JSON path."""
    return deep_research_rules_dir() / "fqe_mvp_rules.json"


def _load_rules_with_version(rules_path: Optional[Path]) -> Tuple[Dict[str, Any], str]:
    eff_path = rules_path if rules_path is not None else default_fqe_rules_path()
    if not eff_path.exists():
        return {}, DEFAULT_FQE_RULES_VERSION
    payload = json.loads(eff_path.read_text(encoding="utf-8"))
    version = str(payload.get("rules_version") or payload.get("version") or DEFAULT_FQE_RULES_VERSION)
    return (payload.get("rules") or {}), version


def evaluate_fqe(
    payload: Dict[str, Any],
    *,
    rules_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Run FQE scoring, red-flag detection, and normalized earnings bridge in-memory."""
    rules, rules_version = _load_rules_with_version(rules_path)
    company = payload.get("company", "")
    as_of_date = payload.get("as_of_date", "")

    periods = payload.get("periods") or []
    if not periods:
        raise ValueError("Input missing periods[]")

    latest = _latest_period(periods)
    reported_ni = _num(latest.get("net_income")) or 0.0

    adjustments = _build_adjustments(payload)
    adjusted_ni = _apply_adjustments_to_net_income(reported_ni, adjustments)

    red_flags = _compute_red_flags(payload, rules)
    _rewrite_red_flag_refs_to_evidence_ids(payload, red_flags)
    scores = _compute_scores(payload, red_flags)
    verdict_pack = _build_verdict(payload, scores, red_flags)
    evidence = _build_min_evidence(payload, red_flags)

    adjustments_out = {
        "company": company,
        "as_of_date": as_of_date,
        "reported_net_income": reported_ni,
        "adjusted_net_income": adjusted_ni,
        "adjustments": adjustments,
    }

    red_flags_out = {
        "company": company,
        "as_of_date": as_of_date,
        "red_flags": [r.to_dict() for r in red_flags],
    }

    verdict_out = {
        "company": company,
        "as_of_date": as_of_date,
        "normalized_earnings": {
            "reported_net_income": reported_ni,
            "adjusted_net_income": adjusted_ni,
            "adjustments": adjustments,
        },
        "scores": scores,
        "score_metadata": {
            "accrual_quality": {
                "formula": "(NI - OCF) / avg_total_assets，均值后取反映射到 [0,1]",
                "denominator_priority": "total_assets > equity（fallback）",
                "good_anchor": "avg_accrual_ratio <= -0.02",
                "bad_anchor": "avg_accrual_ratio >= 0.08",
            },
            "cash_quality": {"formula": "0.55 * score(OCF/NI) + 0.45 * score(FCF/NI)"},
            "balance_sheet_quality": {
                "formula": "0.5 * (1 - score(goodwill/equity)) + 0.5 * (1 - score(net_debt/equity))"
            },
            "earnings_quality": {
                "formula": "0.40 * accrual_quality + 0.40 * cash_quality + 0.20 * governance_quality"
            },
            "overall": {
                "formula": "0.25*earnings + 0.20*accrual + 0.25*cash + 0.20*bs + 0.10*gov - penalty",
                "penalty_cap": 0.25,
                "penalty_per_high_flag": 0.08,
                "penalty_per_medium_flag": 0.04,
            },
        },
        "red_flags": [r.to_dict() for r in red_flags],
        "key_strengths": verdict_pack["key_strengths"],
        "key_uncertainties": verdict_pack["key_uncertainties"],
        "verdict": {
            **verdict_pack["verdict"],
            "grade_thresholds": {"A": 0.80, "B": 0.65, "C": 0.45, "D": 0.0},
        },
        "schema_version": FQE_SCHEMA_VERSION,
        "rules_version": rules_version,
    }

    def _sanitize_json(obj: Any) -> Any:
        if isinstance(obj, float):
            return obj if math.isfinite(obj) else None
        if isinstance(obj, dict):
            return {k: _sanitize_json(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [_sanitize_json(x) for x in obj]
        return obj

    return {
        "financial_facts": _sanitize_json(payload),
        "adjustments": adjustments_out,
        "red_flags": red_flags_out,
        "verdict": verdict_out,
        "evidence_lines": [e.to_jsonl() for e in evidence],
    }


def run_fqe(
    *,
    input_path: Optional[str | Path] = None,
    payload: Optional[Dict[str, Any]] = None,
    case_dir: Optional[str | Path] = None,
    outdir: Optional[str | Path] = None,
    rules_path: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """Run FQE and materialize standard JSON/JSONL artifacts to a case directory or outdir."""
    if payload is None:
        if input_path is None:
            raise ValueError("Either input_path or payload must be provided")
        payload = json.loads(Path(input_path).read_text(encoding="utf-8"))

    eff_rules = Path(rules_path) if rules_path is not None else default_fqe_rules_path()
    result = evaluate_fqe(payload, rules_path=eff_rules)

    if case_dir is not None:
        case = ResearchCase(Path(case_dir))
        case.ensure_base_dirs()
        out_adjustments = case.fq_adjustments_path
        out_red_flags = case.fq_red_flags_path
        out_verdict = case.fq_verdict_path
        out_evidence = case.evidence_path
        out_normalized_financial_facts = case.financial_facts_path
    elif outdir is not None:
        out_root = Path(outdir)
        out_root.mkdir(parents=True, exist_ok=True)
        out_adjustments = out_root / "adjustments.json"
        out_red_flags = out_root / "red_flags.json"
        out_verdict = out_root / "verdict.json"
        out_evidence = out_root / "evidence.jsonl"
        out_normalized_financial_facts = out_root / "financial_facts.json"
    else:
        raise ValueError("Either case_dir or outdir must be provided")

    atomic_write_json(out_normalized_financial_facts, result["financial_facts"])
    atomic_write_json(out_adjustments, result["adjustments"])
    atomic_write_json(out_red_flags, result["red_flags"])
    atomic_write_json(out_verdict, result["verdict"])
    evidence_lines = result["evidence_lines"]
    atomic_write_text(
        out_evidence,
        "\n".join(evidence_lines) + ("\n" if evidence_lines else ""),
    )

    if case_dir is not None:
        verdict = result["verdict"]
        record_module_status(
            case_dir,
            "fqe",
            status="completed",
            artifacts={
                "financial_facts": str(out_normalized_financial_facts),
                "evidence": str(out_evidence),
                "adjustments": str(out_adjustments),
                "red_flags": str(out_red_flags),
                "verdict": str(out_verdict),
            },
            summary={
                "grade": verdict["verdict"].get("grade"),
                "overall_score": verdict["scores"].get("overall"),
                "red_flag_count": len(verdict.get("red_flags") or []),
            },
        )

    return result


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="evr research fqe",
        description="FQE: generate adjustments, red_flags, evidence, and verdict JSON from financial facts.",
    )
    ap.add_argument("--input", required=True, help="Path to financial facts JSON.")
    ap.add_argument("--rules", default=None, help="Optional path to FQE rules JSON.")
    ap.add_argument("--case", default=None, help="Research case directory path.")
    ap.add_argument("--outdir", default=None, help="Legacy output directory (ignored if --case is set).")
    args = ap.parse_args(list(argv) if argv is not None else None)

    run_fqe(
        input_path=args.input,
        case_dir=args.case,
        outdir=args.outdir,
        rules_path=args.rules,
    )
    return 0
