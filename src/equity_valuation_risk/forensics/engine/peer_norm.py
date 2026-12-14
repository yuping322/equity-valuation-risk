"""Industry cross-sectional percentile normalization (peer-relative forensics) for v2.3.

Computes within-industry mid-rank percentiles and robust MAD z-scores across endogenous
forensic metrics, producing a transparent `peer_context` and `peer_adjusted_score` that:
- Distinguishes sector leaders from sector laggards in naturally high-AR or high-debt sectors
  (e.g., software, semiconductors, construction, auto/EV).
- Never overrides hard absolute VETO redlines (ST/negative equity, acute solvency crunch,
  or multi-combo resonance) when an entire industry is distressed.
"""

from __future__ import annotations

import statistics
from typing import Any, Dict, List, Optional, Tuple

from .scoring import band, clamp


# (metric_key, source_dict: 'signals'|'point_scores', higher_is_riskier, weight)
PEER_METRICS: List[Tuple[str, str, bool, float]] = [
    ("receivables_to_revenue_pct", "signals", True, 1.0),
    ("ar_rev_scissors_pct", "signals", True, 0.8),
    ("ocf_ni_risk", "point_scores", True, 1.3),
    ("sloan_accrual_ratio_pct", "signals", True, 0.9),
    ("inventory_growth_yoy_pct", "signals", True, 0.7),
    ("inv_rev_scissors_pct", "signals", True, 0.8),
    ("goodwill_to_equity_pct", "signals", True, 0.9),
    ("other_receivables_to_assets_pct", "signals", True, 1.0),
    ("cash_to_short_debt", "signals", False, 1.2),
    ("debt_to_assets_pct", "signals", True, 0.9),
]


def canonical_peer_group(industry_name: str = "", sector_profile: str = "STANDARD") -> str:
    """Map EastMoney / Shenwan industry labels into 12 economically coherent peer groups."""
    prof = str(sector_profile or "STANDARD").upper()
    if prof == "FINANCIAL":
        return "金融"
    if prof == "DEFENSE_SEASONAL":
        return "国防军工"
    if prof == "AIRLINE_LEASE":
        return "航空运输"

    ind = str(industry_name or "")
    rules: List[Tuple[str, Tuple[str, ...]]] = [
        ("金融", ("银行", "保险", "证券", "券商", "非银行金融", "多元金融")),
        ("国防军工", ("国防", "航空装备", "航天装备", "船舶", "军工", "防务")),
        ("交运与公用事业", ("机场",)),
        ("航空运输", ("航空", "民航")),
        ("房地产与工程建筑", ("房地产", "地产", "建筑", "基建", "装饰", "工程")),
        ("建筑材料", ("建材", "水泥", "玻璃", "防水", "管材")),
        ("农林牧渔与大宗加工", ("农林牧渔", "农产品加工", "农业", "养殖", "饲料", "种植", "畜牧", "粮油")),
        ("半导体与电子", ("半导体", "集成电路", "芯片", "电子", "光学", "元件", "显示", "消费电子", "PCB")),
        ("软件AI与通信", ("软件", "计算机", "信息技术", "通信", "互联网", "人工智能", "云计算")),
        ("医药生物", ("医药", "生物", "医疗", "中药", "制药", "器械", "疫苗", "CXO")),
        ("电力设备与新能源", ("电气设备", "电力设备", "光伏", "太阳能", "储能", "电池", "电网", "风电", "电源设备")),
        ("汽车与高端机械", ("汽车", "机械", "通用设备", "专用设备", "自动化", "工控", "轨交", "轨道交通", "交运设备", "重工", "液压")),
        ("食品饮料与家电消费", ("食品", "饮料", "白酒", "啤酒", "乳品", "家电", "轻工", "美容", "纺织")),
        ("化工有色与能源资源", ("化工", "化学", "有色", "煤炭", "石油", "石化", "钢铁", "采掘", "化石能源", "黄金", "铝", "铜", "锂")),
        ("交运与公用事业", ("交通运输", "航运", "港口", "铁路", "机场", "物流", "快递", "公用事业", "电力", "水电", "核电", "火电", "水务")),
        ("商贸传媒与综合服务", ("商贸", "零售", "超市", "百货", "传媒", "影视", "动漫", "游戏", "旅游", "免税", "酒店", "休闲服务", "专业服务", "景区", "餐饮", "会展", "人服")),
    ]
    for grp, kws in rules:
        if any(k in ind for k in kws):
            return grp
    if prof == "CONTRACT_HEAVY":
        return "房地产与工程建筑"
    return "综合制造与服务"


def _midrank_percentile(value: float, values: List[float], higher_is_riskier: bool = True) -> float:
    """Compute exact mid-rank percentile in [0, 100] where 100 = riskiest in peer group."""
    n = len(values)
    if n <= 1:
        return 50.0
    if higher_is_riskier:
        less = sum(1 for v in values if v < value)
        equal = sum(1 for v in values if v == value)
    else:
        less = sum(1 for v in values if v > value)
        equal = sum(1 for v in values if v == value)
    rank = less + 0.5 * (equal - 1)
    return round(clamp(rank / (n - 1) * 100.0, 0.0, 100.0), 1)


def _robust_zscore(value: float, values: List[float], higher_is_riskier: bool = True) -> float:
    """Compute MAD-based robust z-score clipped to [-3, +3] (positive = riskier than peer median)."""
    if len(values) < 3:
        return 0.0
    med = statistics.median(values)
    abs_devs = [abs(v - med) for v in values]
    mad = statistics.median(abs_devs)
    scale = 1.4826 * mad
    if scale < 1e-6:
        try:
            scale = statistics.pstdev(values)
        except Exception:
            scale = 0.0
    if scale < 1e-6:
        return 0.0
    z = (value - med) / scale
    if not higher_is_riskier:
        z = -z
    return round(max(-3.0, min(3.0, z)), 2)


def _extract_val(rec: Dict[str, Any], key: str, source: str) -> Optional[float]:
    container = rec.get(source) or {}
    v = container.get(key)
    if v is None:
        return None
    try:
        f = float(v)
        return None if f != f else f
    except (TypeError, ValueError):
        return None


def apply_cross_sectional_peer_normalization(
    records: List[Dict[str, Any]],
    min_peers: int = 5,
    preset: str = "standard",
) -> List[Dict[str, Any]]:
    """Enrich a batch of evaluated forensics records with industry cross-sectional peer normalization.

    Each item in `records` should contain:
      - `symbol`, `industry_name`, `sector_profile`
      - `signals`: raw forensics input signals dict
      - `point_scores`: computed point scores dict
      - `fragility_score`: absolute fragility score
      - `gate_action`, `is_blacklisted`, `combo_triggers` (from `build_forensics_gate`)
    Returns the same list with `peer_context`, `peer_adjusted_score`, `peer_adjusted_band`,
    and `peer_adjusted_gate` attached to every record.
    """
    from .gate import PRESETS, is_cash_fortress

    cfg = PRESETS.get(preset, PRESETS["standard"])
    if not records:
        return records

    # 1. Assign canonical peer groups & handle small-group fallback
    raw_groups: Dict[str, List[int]] = {}
    for idx, rec in enumerate(records):
        grp = canonical_peer_group(rec.get("industry_name", ""), rec.get("sector_profile", "STANDARD"))
        raw_groups.setdefault(grp, []).append(idx)

    effective_group: List[Tuple[str, bool]] = [("", False)] * len(records)
    final_groups: Dict[str, List[int]] = {}
    for grp, idxs in raw_groups.items():
        if len(idxs) >= min_peers or grp in ("金融", "航空运输"):
            for i in idxs:
                effective_group[i] = (grp, False)
            final_groups.setdefault(grp, []).extend(idxs)
        else:
            for i in idxs:
                fb = f"PROFILE:{records[i].get('sector_profile', 'STANDARD')}"
                effective_group[i] = (fb, True)
                final_groups.setdefault(fb, []).append(i)

    # 2. Pre-collect metric distributions per peer group
    group_metric_vals: Dict[str, Dict[str, List[float]]] = {}
    group_abs_scores: Dict[str, List[float]] = {}
    for grp, idxs in final_groups.items():
        group_abs_scores[grp] = [float(records[i].get("fragility_score", 0.0)) for i in idxs]
        m_dict: Dict[str, List[float]] = {}
        for m_key, m_src, _, _ in PEER_METRICS:
            vals = [v for i in idxs if (v := _extract_val(records[i], m_key, m_src)) is not None]
            m_dict[m_key] = vals
        group_metric_vals[grp] = m_dict

    # 3. Score each company relative to its peer group
    for idx, rec in enumerate(records):
        grp, fallback_used = effective_group[idx]
        idxs = final_groups[grp]
        n_peers = len(idxs)
        abs_score = float(rec.get("fragility_score", 0.0))
        abs_scores_grp = group_abs_scores[grp]
        peer_frag_pct = _midrank_percentile(abs_score, abs_scores_grp, higher_is_riskier=True)

        # Rank 1 = cleanest (lowest fragility), Rank N = riskiest
        sorted_scores = sorted(abs_scores_grp)
        rank_cleanest = sorted_scores.index(abs_score) + 1

        metric_pcts: Dict[str, float] = {}
        metric_zs: Dict[str, float] = {}
        weighted_pct_sum = 0.0
        weight_sum = 0.0

        prof = str(rec.get("sector_profile", "STANDARD")).upper()
        if prof != "FINANCIAL" and n_peers >= 2:
            for m_key, m_src, higher_risk, w in PEER_METRICS:
                val = _extract_val(rec, m_key, m_src)
                dist = group_metric_vals[grp].get(m_key) or []
                if val is None or len(dist) < 2:
                    continue
                pct = _midrank_percentile(val, dist, higher_is_riskier=higher_risk)
                z = _robust_zscore(val, dist, higher_is_riskier=higher_risk)
                metric_pcts[m_key] = pct
                metric_zs[m_key] = z
                weighted_pct_sum += pct * w
                weight_sum += w

        peer_risk_index = round(weighted_pct_sum / weight_sum, 1) if weight_sum > 0 else 50.0

        if prof == "FINANCIAL" or fallback_used or n_peers < 3 or weight_sum == 0:
            peer_delta = 0.0
        else:
            reliability = min(1.0, n_peers / 8.0)
            raw_delta = (peer_risk_index - 50.0) * 0.24 * reliability
            peer_delta = round(max(-10.0, min(12.0, raw_delta)), 2)

        # Hard safety guards:
        # 1. Never let peer relief rescue a hard absolute VETO redline
        # 2. Never let peer relief rescue extreme insolvency (debt >= 90% + net loss) out of REDUCE
        is_hard_veto = bool(rec.get("is_blacklisted")) or rec.get("gate_action") == "VETO"
        sig_d = rec.get("signals") or {}
        is_extreme_debt_loss = (
            prof not in ("FINANCIAL", "AIRLINE_LEASE", "DEFENSE_SEASONAL")
            and sig_d.get("debt_to_assets_pct") is not None and float(sig_d["debt_to_assets_pct"]) >= 90.0
            and sig_d.get("net_income_ltm") is not None and float(sig_d["net_income_ltm"]) < 0
        )
        if (is_hard_veto or is_extreme_debt_loss) and peer_delta < 0:
            peer_delta = 0.0

        adj_score = round(clamp(abs_score + peer_delta, 0.0, 100.0), 2)
        # Hard safety guard (v2.5): peer_delta is relative-ranking only; NEVER promote a non-VETO stock to hard VETO
        if (not is_hard_veto) and adj_score >= cfg["veto_score"]:
            adj_score = round(cfg["veto_score"] - 0.1, 2)
        adj_band = band(adj_score)

        # Re-evaluate peer-adjusted gate with full parity to engine/gate.py
        combos = rec.get("combo_triggers") or []
        pts = rec.get("point_scores") or {}
        max_pt = max(pts.values()) if pts else 0.0
        wc_only_fortress = (
            combos == ["working_capital_deterioration_combo"]
            and is_cash_fortress(rec.get("signals") or {})
            and adj_score < cfg["reduce_score"]
        )
        if is_hard_veto:
            adj_gate = "VETO"
        elif adj_score >= cfg["reduce_score"] or (len(combos) >= 1 and not wc_only_fortress):
            adj_gate = "REDUCE"
        elif adj_score >= cfg["watch_score"] or (
            max_pt >= cfg["single_point_watch"] and adj_score >= cfg["single_point_min_score"]
        ):
            adj_gate = "WATCH"
        else:
            adj_gate = "PASS"

        rec["peer_context"] = {
            "peer_group": grp,
            "peer_count": n_peers,
            "peer_fallback_used": fallback_used,
            "peer_rank_cleanest": f"{rank_cleanest}/{n_peers}",
            "peer_fragility_pct": peer_frag_pct,
            "peer_risk_index": peer_risk_index,
            "peer_delta": peer_delta,
            "metric_percentiles": metric_pcts,
            "metric_zscores": metric_zs,
        }
        rec["peer_adjusted_score"] = adj_score
        rec["peer_adjusted_band"] = adj_band
        rec["peer_adjusted_gate"] = adj_gate

    return records
