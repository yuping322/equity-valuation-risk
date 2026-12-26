"""Dynamic causal red-flag graph, scorecard, and 90-day monitor plan builders."""

from __future__ import annotations

from equity_valuation_risk.common.numerics import shanghai_today_iso
from typing import Any, Dict, List

from equity_valuation_risk.common.numerics import finite_float as _ff

from .scoring import band


SIGNAL_META: Dict[str, Dict[str, str]] = {
    "receivables_risk": {"label": "应收账款占比偏高", "state": "n_quality"},
    "ar_rev_scissors_risk": {"label": "应收增速显著快于营收", "state": "n_quality"},
    "ocf_ni_risk": {"label": "经营现金流与利润背离", "state": "n_quality"},
    "sloan_accrual_risk": {"label": "应计利润占比偏高(Sloan)", "state": "n_quality"},
    "inventory_risk": {"label": "存货同比大幅攀升", "state": "n_quality"},
    "inv_rev_scissors_risk": {"label": "存货增速显著快于营收", "state": "n_quality"},
    "financial_loss_risk": {"label": "金融主体归母净利润亏损", "state": "n_quality"},
    "goodwill_risk": {"label": "商誉占净资产比例偏高", "state": "n_balance_sheet"},
    "other_rece_risk": {"label": "其他应收款占比异常(占款风险)", "state": "n_balance_sheet"},
    "cash_short_debt_risk": {"label": "货币资金对短债覆盖不足", "state": "n_balance_sheet"},
    "debt_assets_risk": {"label": "资产负债率高位承压", "state": "n_balance_sheet"},
    "cash_debt_paradox_risk": {"label": "存贷双高异常", "state": "n_balance_sheet"},
    "pledge_risk": {"label": "大股东股权质押风险", "state": "n_governance"},
    "insider_risk": {"label": "重要股东/高管净减持", "state": "n_governance"},
    "st_risk": {"label": "ST/退市合规红线风险", "state": "n_governance"},
    "hype_gap_risk": {"label": "叙事热度与基本面兑现背离", "state": "n_narrative"},
}

STATE_META: Dict[str, str] = {
    "n_quality": "盈利质量恶化",
    "n_balance_sheet": "资产负债表与资金链承压",
    "n_governance": "治理与合规风险累积",
    "n_narrative": "预期与现实错位",
}

MONITOR_TEMPLATES: Dict[str, Dict[str, str]] = {
    "receivables_risk": {
        "name": "应收周转与账龄结构",
        "frequency": "quarterly",
        "trigger": "应收/营收 > 30% 或应收增速持续跑赢营收 > 15pct",
        "action": "上调 FQ 风险权重并核查坏账计提比例",
    },
    "ar_rev_scissors_risk": {
        "name": "应收-营收剪刀差",
        "frequency": "quarterly",
        "trigger": "连续两期 (应收YoY - 营收YoY) > 15pct",
        "action": "核查渠道压货与信用政策放宽",
    },
    "ocf_ni_risk": {
        "name": "经营现金流/净利润含金量",
        "frequency": "quarterly",
        "trigger": "TTM OCF/NI < 0.7 或经营现金流转负",
        "action": "触发估值折价情景并复核收入确认质量",
    },
    "sloan_accrual_risk": {
        "name": "Sloan 应计项占比",
        "frequency": "quarterly",
        "trigger": "(NI - OCF)/总资产 > 6%",
        "action": "复核非现金收益与营运资本变动",
    },
    "inventory_risk": {
        "name": "存货积压与跌价计提",
        "frequency": "quarterly",
        "trigger": "存货增速 > 营收增速 + 15pct 且毛利率下滑",
        "action": "预警存货减值冲击，下调下季毛利率假设",
    },
    "inv_rev_scissors_risk": {
        "name": "存货-营收剪刀差",
        "frequency": "quarterly",
        "trigger": "连续两期存货增速快于营收 > 15pct",
        "action": "检查产成品周转天数与跌价准备覆盖率",
    },
    "goodwill_risk": {
        "name": "商誉减值传导测试",
        "frequency": "semi-annual",
        "trigger": "商誉/净资产 > 30% 且标的子业务现金流下滑",
        "action": "年报窗口期前提前计提估值折价或规避",
    },
    "other_rece_risk": {
        "name": "其他应收款与关联方往来",
        "frequency": "quarterly",
        "trigger": "其他应收款/总资产 > 5% 或环比异常抬升",
        "action": "核查财报附注前五大欠款方及关联占款风险",
    },
    "cash_short_debt_risk": {
        "name": "现金短债比与再融资压力",
        "frequency": "quarterly",
        "trigger": "货币资金/短期有息负债 < 1.0",
        "action": "跟踪债券到期兑付日与授信额度变动",
    },
    "cash_debt_paradox_risk": {
        "name": "存贷双高与受限资金核查",
        "frequency": "semi-annual",
        "trigger": "高货币资金并存高有息负债且利息收益率 < 1.0%",
        "action": "重点审计受限货币资金、大额定期存单质押情况",
    },
    "debt_assets_risk": {
        "name": "资产负债率与利息保障",
        "frequency": "quarterly",
        "trigger": "资产负债率突破行业警戒线且净负债攀升",
        "action": "控制仓位上限并关注信用利差",
    },
    "pledge_risk": {
        "name": "大股东股权质押比例",
        "frequency": "event-driven",
        "trigger": "新增质押 > 3pct 或触及平仓线",
        "action": "联动 Risk-Monitor 触发治理专项预警",
    },
    "insider_risk": {
        "name": "重要股东及高管增减持",
        "frequency": "event-driven",
        "trigger": "大股东连续发布减持计划",
        "action": "下调治理评分并收紧止损位",
    },
    "st_risk": {
        "name": "ST/退市合规与审计意见",
        "frequency": "event-driven",
        "trigger": "非标审计意见、净资产转负或触发面值/营收退市指标",
        "action": "立即列入策略硬黑名单 (VETO)",
    },
    "hype_gap_risk": {
        "name": "叙事热度与业绩兑现跟踪",
        "frequency": "monthly",
        "trigger": "主题拥挤度高位但业绩预告不及预期",
        "action": "防范杀估值风险，兑现浮盈",
    },
}


def build_red_flag_graph(payload: Dict[str, Any], score: float, details: Dict[str, Any]) -> Dict[str, Any]:
    """Dynamically assemble causal DAG of active evidence -> risk states -> valuation impact."""
    points = details["point_scores"]
    as_of = payload.get("as_of_date") or shanghai_today_iso()

    nodes: List[Dict[str, Any]] = []
    edges: List[Dict[str, Any]] = []
    active_states: Dict[str, List[float]] = {}

    # Mount all active evidence nodes (score >= 35, or top 3 if all mild)
    sorted_pts = sorted(points.items(), key=lambda x: x[1], reverse=True)
    selected = [(k, v) for k, v in sorted_pts if v >= 35.0]
    if not selected:
        selected = sorted_pts[:3]

    for sig_name, sig_score in selected:
        meta = SIGNAL_META.get(sig_name, {"label": sig_name, "state": "n_quality"})
        ev_id = f"ev_{sig_name}"
        state_id = meta["state"]
        nodes.append({
            "id": ev_id,
            "type": "EVIDENCE",
            "signal": sig_name,
            "label": meta["label"],
            "score": sig_score,
        })
        active_states.setdefault(state_id, []).append(sig_score)
        edges.append({
            "from": ev_id,
            "to": state_id,
            "relation": "supports",
            "weight": round(sig_score / 100.0, 2),
        })

    # Add active intermediate risk states
    for state_id, sc_list in active_states.items():
        st_score = round(sum(sc_list) / len(sc_list), 2)
        nodes.append({
            "id": state_id,
            "type": "RISK_STATE",
            "label": STATE_META.get(state_id, state_id),
            "score": st_score,
        })
        edges.append({
            "from": state_id,
            "to": "n_impact_valuation",
            "relation": "amplifies",
            "weight": round(st_score / 100.0, 2),
        })

    # Add mitigants as `invalidates` edges when present
    mitigants = payload.get("mitigants") or {}
    mit_notes = mitigants.get("notes") or []
    mit_credit = _ff(mitigants.get("credit"), 0.0) or 0.0
    if mit_credit > 0 or mit_notes:
        nodes.append({
            "id": "ev_mitigants",
            "type": "MITIGANT",
            "label": "; ".join(mit_notes) if mit_notes else "对冲缓释证据",
            "score": round(mit_credit, 2),
        })
        edges.append({
            "from": "ev_mitigants",
            "to": "n_impact_valuation",
            "relation": "invalidates",
            "weight": round(min(0.5, mit_credit / 20.0), 2),
        })

    nodes.append({
        "id": "n_impact_valuation",
        "type": "IMPACT",
        "label": "估值压缩与排雷风险",
        "score": score,
    })

    return {
        "schema_version": "2.0.0",
        "as_of_date": as_of,
        "symbol": payload.get("symbol", "UNKNOWN"),
        "name": payload.get("name", ""),
        "market": payload.get("market", "CN"),
        "sector_profile": details["sector_profile"],
        "nodes": nodes,
        "edges": edges,
        "combo_triggers": details["combo_triggers"],
        "chain_confidence": round(min(0.95, 0.40 + (score / 200.0) * details["confidence"]), 2),
        "invalidators": payload.get("invalidators", []),
    }


def build_scorecard(payload: Dict[str, Any], score: float, details: Dict[str, Any]) -> Dict[str, Any]:
    as_of = payload.get("as_of_date") or shanghai_today_iso()
    trend = payload.get("trend") or {}

    point_sorted = sorted(details["point_scores"].items(), key=lambda x: x[1], reverse=True)
    top = [name for name, val in point_sorted[:3] if val > 0]

    return {
        "schema_version": "2.0.0",
        "as_of_date": as_of,
        "symbol": payload.get("symbol", "UNKNOWN"),
        "name": payload.get("name", ""),
        "market": payload.get("market", "CN"),
        "industry_name": payload.get("industry_name", ""),
        "sector_profile": details["sector_profile"],
        "report_period": payload.get("report_period", ""),
        "data_source": payload.get("data_source", "manual_json"),
        "fragility_score": score,
        "band": band(score),
        "subscores": details["subscores"],
        "point_scores": details["point_scores"],
        "combo_score": details["combo_score"],
        "combo_triggers": details["combo_triggers"],
        "missing_dimensions": details["missing_dimensions"],
        "delta_30d": _ff(trend.get("delta_30d"), 0.0) or 0.0,
        "delta_90d": _ff(trend.get("delta_90d"), 0.0) or 0.0,
        "fragility_trend": trend.get("fragility_trend", "stable"),
        "top_drivers": top,
        "mitigants": payload.get("mitigants", {}),
        "invalidators": payload.get("invalidators", []),
        "confidence": details["confidence"],
    }


def build_monitor_plan(
    payload: Dict[str, Any],
    score: float,
    details: Dict[str, Any],
) -> Dict[str, Any]:
    """Generate driver-tailored 90-day monitoring plan."""
    as_of = payload.get("as_of_date") or shanghai_today_iso()
    points = details["point_scores"]
    point_sorted = sorted(points.items(), key=lambda x: x[1], reverse=True)

    watch_items: List[Dict[str, Any]] = []
    seen = set()
    for sig_name, sig_score in point_sorted:
        if sig_name in MONITOR_TEMPLATES and (sig_score >= 30.0 or len(watch_items) < 3):
            tpl = dict(MONITOR_TEMPLATES[sig_name])
            tpl["signal"] = sig_name
            tpl["current_score"] = sig_score
            watch_items.append(tpl)
            seen.add(sig_name)
        if len(watch_items) >= 5:
            break

    if not watch_items:
        for fallback_key in ("ocf_ni_risk", "receivables_risk", "cash_short_debt_risk"):
            if fallback_key not in seen:
                tpl = dict(MONITOR_TEMPLATES[fallback_key])
                tpl["signal"] = fallback_key
                tpl["current_score"] = points.get(fallback_key, 0.0)
                watch_items.append(tpl)

    escalation = {
        "yellow": "fragility_score >= 45 or any core point_score >= 70",
        "orange": "fragility_score >= 60 or delta_30d >= 10 or >=1 combo_trigger",
        "red": "fragility_score >= 70 or >=2 combo_triggers or ST/delist risk triggered",
    }

    return {
        "schema_version": "2.0.0",
        "as_of_date": as_of,
        "symbol": payload.get("symbol", "UNKNOWN"),
        "name": payload.get("name", ""),
        "sector_profile": details["sector_profile"],
        "monitor_horizon_days": 90,
        "risk_band": band(score),
        "watch_items": watch_items,
        "escalation_rules": escalation,
    }
