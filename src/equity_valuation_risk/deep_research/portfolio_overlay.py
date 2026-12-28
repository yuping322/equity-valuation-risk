"""P3.1 Portfolio Decorrelation & 8 Macro Factor Risk Budget overlay."""

from __future__ import annotations

from equity_valuation_risk.common.numerics import strip_exchange_suffix

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

MACRO_OIL_GAS = "MACRO_OIL_GAS"
MACRO_INDUSTRIAL_METALS = "MACRO_INDUSTRIAL_METALS"
MACRO_CN_RATES_SOE = "MACRO_CN_RATES_SOE"
MACRO_US_RATES_FIN = "MACRO_US_RATES_FIN"
MACRO_AI_SEMI_CAPEX = "MACRO_AI_SEMI_CAPEX"
MACRO_GLOBAL_CONSUMER = "MACRO_GLOBAL_CONSUMER"
MACRO_GEOPOLITICS_TARIFF = "MACRO_GEOPOLITICS_TARIFF"
MACRO_LONG_DURATION_GROWTH = "MACRO_LONG_DURATION_GROWTH"

MACRO_RISK_BUCKETS: tuple[str, ...] = (
    MACRO_OIL_GAS,
    MACRO_INDUSTRIAL_METALS,
    MACRO_CN_RATES_SOE,
    MACRO_US_RATES_FIN,
    MACRO_AI_SEMI_CAPEX,
    MACRO_GLOBAL_CONSUMER,
    MACRO_GEOPOLITICS_TARIFF,
    MACRO_LONG_DURATION_GROWTH,
)

_CN_HK_MARKETS = frozenset(
    {
        "cn",
        "china",
        "a",
        "a-share",
        "ashare",
        "sh",
        "sse",
        "sz",
        "szse",
        "bj",
        "bse",
        "hk",
        "hkex",
        "hong kong",
        "cn_a",
        "cn_hk",
    }
)

_US_MARKETS = frozenset(
    {
        "us",
        "usa",
        "nyse",
        "nasdaq",
        "amex",
        "us_equity",
    }
)

_OIL_GAS_KEYWORDS = (
    "oil",
    "gas",
    "petroleum",
    "energy",
    "upstream",
    "refining",
    "refinery",
    "lng",
    "petrochem",
    "coal",
    "oilfield",
    "offshore",
    "crude",
    "石油",
    "油气",
    "能源",
    "煤炭",
    "石化",
    "炼化",
    "海油",
    "油服",
    "midstream",
    "drilling",
)

_INDUSTRIAL_METALS_KEYWORDS = (
    "metal",
    "mining",
    "copper",
    "aluminum",
    "aluminium",
    "steel",
    "iron",
    "gold",
    "lithium",
    "nickel",
    "zinc",
    "cobalt",
    "rare earth",
    "materials",
    "basic materials",
    "smelting",
    "金属",
    "有色",
    "铜",
    "铝",
    "钢铁",
    "矿业",
    "锂",
    "黄金",
    "稀土",
    "基础化工",
    "化学原料",
    "聚氨酯",
    "化肥",
    "建材",
    "化工",
    "原材料",
    "造纸",
    "resources",
    "minerals",
    "royalty",
)

_RATE_FIN_UTILITY_KEYWORDS = (
    "bank",
    "banking",
    "financial",
    "financials",
    "insurance",
    "insurer",
    "utility",
    "utilities",
    "power",
    "telecom",
    "telecommunications",
    "reit",
    "real estate",
    "broker",
    "capital markets",
    "asset management",
    "mortgage",
    "credit",
    "infrastructure",
    "highway",
    "railway",
    "port",
    "toll",
    "银行",
    "保险",
    "金融",
    "公用事业",
    "电力",
    "水电",
    "核电",
    "电信",
    "电讯",
    "通讯服务",
    "通信",
    "铁塔",
    "运营商",
    "交运",
    "工用运输",
    "港口",
    "高速",
    "基建",
    "地产",
    "建筑",
    "基础建设",
    "房屋建筑",
    "专业工程",
    "路桥",
    "水利",
    "城轨",
    "工程建设",
    "铁路",
    "公路",
    "机场",
    "燃气",
    "水务",
    "construction",
    "engineering",
    "rail",
    "railroad",
    "airport",
    "water",
    "综合",
    "综合企业",
    "bancorp",
    "bancshares",
    "properties",
    "realty",
)

_CN_SOE_EXPLICIT_KEYWORDS = (
    "soe",
    "state-owned",
    "state owned",
    "cn_rates",
    "cn_soe",
    "china_rates",
    "soe_dividend",
    "央企",
    "国企",
    "中特估",
)

_US_FIN_EXPLICIT_KEYWORDS = (
    "us_rates",
    "us_fin",
    "us_financials",
    "fed_rates",
    "regional_bank",
    "money_center",
)

_AI_SEMI_KEYWORDS = (
    "semiconductor",
    "semiconductors",
    "semi",
    "foundry",
    "chip",
    "gpu",
    "ai",
    "artificial intelligence",
    "datacenter",
    "data center",
    "cloud",
    "server",
    "optical",
    "hbm",
    "eda",
    "lithography",
    "capex",
    "hardware",
    "information technology",
    "tech hardware",
    "半导体",
    "芯片",
    "算力",
    "光模块",
    "服务器",
    "数据中心",
    "人工智能",
    "云计算",
    "信息技术",
    "资讯科技",
    "电子元件",
    "电子设备",
    "半导体设备",
    "电子制造",
    "semiconductor equipment",
    "electronic equipment",
    "electronics",
    "systems",
    "networks",
    "photonics",
)

_GLOBAL_CONSUMER_KEYWORDS = (
    "consumer",
    "retail",
    "apparel",
    "luxury",
    "beverage",
    "food",
    "staples",
    "discretionary",
    "fmcg",
    "restaurant",
    "hospitality",
    "travel",
    "e-commerce",
    "ecommerce",
    "auto",
    "automotive",
    "household",
    "personal care",
    "tobacco",
    "liquor",
    "baijiu",
    "消费",
    "零售",
    "白酒",
    "食品",
    "饮料",
    "家电",
    "家庭电器",
    "家庭用品",
    "媒体及娱乐",
    "啤酒",
    "汽车",
    "电商",
    "纺织",
    "旅游",
    "农林牧渔",
    "畜牧",
    "养殖",
    "农业",
    "农产品",
    "饲料",
    "种业",
    "物流",
    "快递",
    "航空",
    "餐饮",
    "酒店",
    "博彩",
    "娱乐",
    "服饰",
    "鞋服",
    "agriculture",
    "livestock",
    "farming",
    "agribusiness",
    "logistics",
    "courier",
    "delivery",
    "airline",
    "airlines",
    "aviation",
    "communication services",
    "media",
    "entertainment",
    "gaming",
    "casino",
    "hotel",
    "hotels",
    "grocery",
    "supermarket",
    "packaged foods",
    "轻工制造",
    "包装印刷",
    "家具",
    "珠宝首饰",
    "文娱用品",
    "文化用品",
    "文化传媒",
    "平面媒体",
    "营销服务",
    "影视",
    "动漫",
    "广播电视",
    "教育",
    "体育",
    "专业服务",
    "休闲服务",
    "景区",
    "食物饮品",
    "支援服务",
    "brands",
    "foods",
    "stores",
    "restaurants",
)

_GEOPOLITICS_TARIFF_KEYWORDS = (
    "tariff",
    "export",
    "exporter",
    "shipping",
    "freight",
    "container",
    "defense",
    "defence",
    "aerospace",
    "military",
    "cross-border",
    "cross border",
    "supply chain",
    "geopolitics",
    "geopolitical",
    "sanctions",
    "trade",
    "industrials",
    "航运",
    "出口",
    "关税",
    "军工",
    "国防",
    "航空航天",
    "跨境",
    "外贸",
    "地缘",
    "机械",
    "机械设备",
    "工程机械",
    "专用设备",
    "通用设备",
    "仪器仪表",
    "重工",
    "液压",
    "工业工程",
    "工用支援",
    "工业",
    "machinery",
    "industrial equipment",
    "automation",
    "equipment",
    "manufacturing",
)

_LONG_DURATION_GROWTH_KEYWORDS = (
    "biotech",
    "biotechnology",
    "pharma",
    "pharmaceutical",
    "healthcare",
    "health care",
    "medtech",
    "saas",
    "software",
    "internet",
    "fintech",
    "clean energy",
    "solar",
    "wind",
    "ev",
    "battery",
    "robotics",
    "long duration",
    "long_duration",
    "high duration",
    "growth",
    "创新药",
    "医药",
    "软件",
    "互联网",
    "新能源",
    "光伏",
    "电池",
    "储能",
    "电气设备",
    "电源设备",
    "机器人",
    "成长",
    "医疗",
    "器械",
    "药品",
    "生物科技",
    "medical",
    "devices",
    "diagnostics",
    "life sciences",
    "therapeutics",
    "biosciences",
    "bioscience",
    "biotherapeutics",
    "oncology",
    "health",
    "genomics",
    "biopharma",
    "technologies",
    "technology",
    "quantum",
    "digital",
    "education",
    "科技",
)


def _contains_any(haystack: str, keywords: tuple[str, ...]) -> bool:
    padded = f" {haystack} "
    for sep in ("/", "-", "_", ",", ";", "(", ")", ".", "&"):
        padded = padded.replace(sep, " ")
    for kw in keywords:
        if kw.isascii() and len(kw) <= 4 and " " not in kw:
            # Word-boundary check for short ASCII tokens (e.g. "ai", "ev", "oil", "port", "toll")
            if f" {kw} " in padded or f" {kw}s " in padded:
                return True
        elif kw in haystack:
            return True
    return False


_TICKER_MACRO_FALLBACK: dict[str, tuple[str, ...]] = {
    "EQT": (MACRO_OIL_GAS,),
    "TTE": (MACRO_OIL_GAS,),
    "E": (MACRO_OIL_GAS,),
    "COP": (MACRO_OIL_GAS,),
    "SHEL": (MACRO_OIL_GAS,),
    "CNQ": (MACRO_OIL_GAS,),
    "XOM": (MACRO_OIL_GAS,),
    "CVX": (MACRO_OIL_GAS,),
    "KGC": (MACRO_INDUSTRIAL_METALS,),
    "NEM": (MACRO_INDUSTRIAL_METALS,),
    "FCX": (MACRO_INDUSTRIAL_METALS,),
    "00728": (MACRO_CN_RATES_SOE,),
    "00941": (MACRO_CN_RATES_SOE,),
    "600050": (MACRO_CN_RATES_SOE,),
    "DHI": (MACRO_GLOBAL_CONSUMER,),
    "RYAAY": (MACRO_GLOBAL_CONSUMER,),
    "ADBE": (MACRO_LONG_DURATION_GROWTH,),
    "COIN": (MACRO_LONG_DURATION_GROWTH,),
    "NTES": (MACRO_LONG_DURATION_GROWTH,),
    "PFE": (MACRO_LONG_DURATION_GROWTH,),
    "06936": (MACRO_GEOPOLITICS_TARIFF,),
    "00144": (MACRO_GEOPOLITICS_TARIFF,),
    "AMRZ": (MACRO_INDUSTRIAL_METALS,),
    "NTR": (MACRO_INDUSTRIAL_METALS,),
    "AMX": (MACRO_US_RATES_FIN,),
    "VZ": (MACRO_US_RATES_FIN,),
    "BUD": (MACRO_GLOBAL_CONSUMER,),
    "KDP": (MACRO_GLOBAL_CONSUMER,),
    "FANG": (MACRO_OIL_GAS,),
}


def infer_macro_buckets(
    industry: str,
    market: str,
    tags: Sequence[str] | None = None,
    company_name: str | None = None,
    ticker: str | None = None,
) -> list[str]:
    """Deterministically infer one or more of the 8 macro risk buckets for a security."""
    industry_norm = str(industry or "").strip().lower()
    market_norm = str(market or "").strip().lower()
    tags_norm = " ".join(str(t).strip().lower() for t in (tags or ()) if str(t).strip())
    generic_ind = industry_norm in {"", "industrial", "other", "unknown", "n/a"}
    name_norm = str(company_name or "").strip().lower() if generic_ind else ""
    combined = " ".join(part for part in (industry_norm, tags_norm, name_norm) if part)

    if not combined:
        if ticker:
            clean_tk = strip_exchange_suffix(str(ticker).strip().upper())
            return [b for b in MACRO_RISK_BUCKETS if b in _TICKER_MACRO_FALLBACK.get(clean_tk, ())]
        return []

    is_cn_hk = market_norm in _CN_HK_MARKETS or any(
        tok in market_norm for tok in ("cn", "china", "hk", "sh", "sz")
    )
    is_us = market_norm in _US_MARKETS or any(
        tok in market_norm for tok in ("us", "nyse", "nasdaq")
    )

    matched: set[str] = set()

    if _contains_any(combined, _OIL_GAS_KEYWORDS):
        matched.add(MACRO_OIL_GAS)

    if _contains_any(combined, _INDUSTRIAL_METALS_KEYWORDS):
        matched.add(MACRO_INDUSTRIAL_METALS)

    has_rate_fin = _contains_any(combined, _RATE_FIN_UTILITY_KEYWORDS)
    if _contains_any(combined, _CN_SOE_EXPLICIT_KEYWORDS) or (has_rate_fin and is_cn_hk):
        matched.add(MACRO_CN_RATES_SOE)

    has_us_fin_explicit = _contains_any(combined, _US_FIN_EXPLICIT_KEYWORDS)
    if has_us_fin_explicit or (has_rate_fin and (is_us or not is_cn_hk)):
        matched.add(MACRO_US_RATES_FIN)

    if _contains_any(combined, _AI_SEMI_KEYWORDS):
        matched.add(MACRO_AI_SEMI_CAPEX)

    if _contains_any(combined, _GLOBAL_CONSUMER_KEYWORDS):
        matched.add(MACRO_GLOBAL_CONSUMER)

    if _contains_any(combined, _GEOPOLITICS_TARIFF_KEYWORDS):
        matched.add(MACRO_GEOPOLITICS_TARIFF)

    if _contains_any(combined, _LONG_DURATION_GROWTH_KEYWORDS):
        matched.add(MACRO_LONG_DURATION_GROWTH)

    if not matched and ticker:
        clean_tk = strip_exchange_suffix(str(ticker).strip().upper())
        for fb in _TICKER_MACRO_FALLBACK.get(clean_tk, ()):
            matched.add(fb)
    return [bucket for bucket in MACRO_RISK_BUCKETS if bucket in matched]


def _safe_float(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if math.isfinite(parsed) else default


def compute_composite_score(candidate: Mapping[str, Any]) -> float:
    """Compute composite ranking score: 0.35*conviction + 0.25*fqe + 0.25*upside_capped + 0.15*moat."""
    conviction = _safe_float(candidate.get("conviction"))
    fqe = _safe_float(candidate.get("fqe", candidate.get("fqe_score")))
    moat = _safe_float(candidate.get("moat", candidate.get("moat_score")))

    if "upside_capped" in candidate and candidate["upside_capped"] is not None:
        upside_capped = _safe_float(candidate["upside_capped"])
    else:
        raw_upside = _safe_float(candidate.get("upside"))
        scale_is_100 = max(abs(conviction), abs(fqe), abs(moat)) > 1.5
        cap = 100.0 if scale_is_100 else 1.0
        upside_capped = max(-cap, min(cap, raw_upside))

    return round(0.35 * conviction + 0.25 * fqe + 0.25 * upside_capped + 0.15 * moat, 6)


def pearson_correlation(series_a: Sequence[float], series_b: Sequence[float]) -> float | None:
    """Compute pairwise Pearson correlation over finite overlapping observations."""
    n = min(len(series_a), len(series_b))
    if n < 2:
        return None

    xs: list[float] = []
    ys: list[float] = []
    for i in range(n):
        a = series_a[i]
        b = series_b[i]
        if (
            isinstance(a, (int, float))
            and not isinstance(a, bool)
            and isinstance(b, (int, float))
            and not isinstance(b, bool)
            and math.isfinite(a)
            and math.isfinite(b)
        ):
            xs.append(float(a))
            ys.append(float(b))

    m = len(xs)
    if m < 2:
        return None

    mean_x = sum(xs) / m
    mean_y = sum(ys) / m

    cov = 0.0
    var_x = 0.0
    var_y = 0.0
    for x, y in zip(xs, ys, strict=True):
        dx = x - mean_x
        dy = y - mean_y
        cov += dx * dy
        var_x += dx * dx
        var_y += dy * dy

    if var_x <= 0.0 or var_y <= 0.0:
        return None

    corr = cov / math.sqrt(var_x * var_y)
    if not math.isfinite(corr):
        return None
    return max(-1.0, min(1.0, corr))


def _resolve_ticker(candidate: Mapping[str, Any], index: int) -> str:
    for key in ("ticker", "instrument_id", "symbol", "id"):
        val = candidate.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return f"CANDIDATE_{index}"


def _resolve_track(candidate: Mapping[str, Any]) -> str:
    raw = str(candidate.get("track") or "").strip().upper()
    if raw in {"A", "B", "C"}:
        return raw
    if raw.startswith("TRACK_") and raw[-1] in {"A", "B", "C"}:
        return raw[-1]
    return "UNASSIGNED"


def _resolve_buckets(candidate: Mapping[str, Any]) -> list[str]:
    explicit = candidate.get("macro_buckets")
    if isinstance(explicit, (list, tuple)) and explicit:
        cleaned = [str(b).strip() for b in explicit if str(b).strip()]
        seen: set[str] = set()
        ordered: list[str] = []
        for bucket in MACRO_RISK_BUCKETS:
            if bucket in cleaned and bucket not in seen:
                ordered.append(bucket)
                seen.add(bucket)
        for bucket in cleaned:
            if bucket not in seen:
                ordered.append(bucket)
                seen.add(bucket)
        return ordered
    return infer_macro_buckets(
        industry=str(candidate.get("industry") or ""),
        market=str(candidate.get("market") or ""),
        tags=candidate.get("tags"),
        company_name=str(candidate.get("name") or candidate.get("company") or ""),
        ticker=str(candidate.get("ticker") or candidate.get("symbol") or ""),
    )


def construct_decorrelated_portfolio(
    candidates: Sequence[Mapping[str, Any]],
    *,
    returns_matrix: dict[str, list[float]] | None = None,
    target_n: int = 20,
    max_bucket_share: float = 0.25,
    corr_threshold: float = 0.75,
    max_per_cluster: int = 2,
) -> dict[str, Any]:
    """Construct a decorrelated portfolio enforcing pairwise correlation clusters and macro risk budgets."""
    if target_n < 1:
        raise ValueError("target_n must be >= 1")
    if not (0.0 < max_bucket_share <= 1.0):
        raise ValueError("max_bucket_share must be in (0, 1]")
    if not (0.0 <= corr_threshold <= 1.0):
        raise ValueError("corr_threshold must be in [0, 1]")
    if max_per_cluster < 1:
        raise ValueError("max_per_cluster must be >= 1")

    def _sanitize_json_val(v: Any) -> Any:
        if isinstance(v, float):
            return v if math.isfinite(v) else None
        if isinstance(v, dict):
            return {k: _sanitize_json_val(val) for k, val in v.items()}
        if isinstance(v, (list, tuple)):
            return [_sanitize_json_val(x) for x in v]
        return v

    enriched: list[dict[str, Any]] = []
    for idx, raw in enumerate(candidates):
        ticker = _resolve_ticker(raw, idx)
        score = compute_composite_score(raw)
        buckets = _resolve_buckets(raw)
        track = _resolve_track(raw)
        item = _sanitize_json_val(dict(raw))
        item["ticker"] = ticker
        item["composite_score"] = score
        item["macro_buckets"] = buckets
        item["track"] = track
        enriched.append(item)

    enriched.sort(key=lambda x: (-x["composite_score"], x["ticker"]))

    bench_substitutes: list[dict[str, Any]] = []
    correlation_clusters: list[dict[str, Any]] = []
    cluster_pruned_tickers: set[str] = set()

    # Step 1: Pairwise Pearson correlation clustering
    if returns_matrix:
        by_ticker: dict[str, dict[str, Any]] = {}
        for c in enriched:
            t_key = c["ticker"]
            if t_key not in by_ticker:
                by_ticker[t_key] = c
        tickers = list(by_ticker.keys())
        parent = {t: t for t in tickers}

        def find(x: str) -> str:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(a: str, b: str) -> None:
            ra, rb = find(a), find(b)
            if ra != rb:
                if ra < rb:
                    parent[rb] = ra
                else:
                    parent[ra] = rb

        pairwise_corrs: dict[tuple[str, str], float] = {}
        for i in range(len(tickers)):
            ti = tickers[i]
            ri = returns_matrix.get(ti)
            if ri is None:
                continue
            for j in range(i + 1, len(tickers)):
                tj = tickers[j]
                rj = returns_matrix.get(tj)
                if rj is None:
                    continue
                corr = pearson_correlation(ri, rj)
                if corr is None:
                    continue
                pairwise_corrs[(ti, tj)] = corr
                pairwise_corrs[(tj, ti)] = corr
                if corr > corr_threshold:
                    union(ti, tj)

        components: dict[str, list[str]] = defaultdict(list)
        for t in tickers:
            components[find(t)].append(t)

        for cluster_idx, members in enumerate(
            sorted(
                (m for m in components.values() if len(m) > 1),
                key=lambda m: (-by_ticker[m[0]]["composite_score"], m[0]),
            ),
            start=1,
        ):
            cluster_id = f"CORR_CLUSTER_{cluster_idx:02d}"
            ordered_members = sorted(
                members,
                key=lambda t: (-by_ticker[t]["composite_score"], t),
            )
            kept = ordered_members[:max_per_cluster]
            pruned = ordered_members[max_per_cluster:]

            member_corrs = [
                pairwise_corrs[(a, b)]
                for idx_a, a in enumerate(ordered_members)
                for b in ordered_members[idx_a + 1 :]
                if (a, b) in pairwise_corrs
            ]
            max_cluster_corr = round(max(member_corrs), 4) if member_corrs else 0.0

            correlation_clusters.append(
                {
                    "cluster_id": cluster_id,
                    "members": ordered_members,
                    "kept": kept,
                    "pruned": pruned,
                    "max_pairwise_corr": max_cluster_corr,
                }
            )

            for t in pruned:
                cluster_pruned_tickers.add(t)
                kept_corrs = [
                    pairwise_corrs[(t, k)] for k in kept if (t, k) in pairwise_corrs
                ]
                max_corr_with_kept = round(max(kept_corrs), 4) if kept_corrs else max_cluster_corr
                benched = dict(by_ticker[t])
                benched["reason_code"] = "CORRELATION_CLUSTER_PRUNED"
                benched["cluster_id"] = cluster_id
                benched["kept_leaders"] = kept
                benched["max_corr_with_kept"] = max_corr_with_kept
                benched["reason"] = (
                    f"Pruned from {cluster_id} (corr>{corr_threshold:.2f}, "
                    f"max_corr={max_corr_with_kept:.4f}): exceeded max_per_cluster={max_per_cluster}; "
                    f"kept higher-scoring leaders {', '.join(kept)}."
                )
                bench_substitutes.append(benched)

    # Step 2: Greedy selection enforcing bucket_count / target_n <= max_bucket_share
    max_bucket_count = max(1, math.floor(target_n * max_bucket_share + 1e-12)) if (target_n > 0 and max_bucket_share > 0) else 0
    bucket_counts: dict[str, int] = defaultdict(int)
    bucket_tickers: dict[str, list[str]] = defaultdict(list)

    selected: list[dict[str, Any]] = []
    bucket_capped_count = 0
    target_n_pruned_count = 0

    for item in enriched:
        if item["ticker"] in cluster_pruned_tickers:
            continue

        if len(selected) >= target_n:
            target_n_pruned_count += 1
            benched = dict(item)
            benched["reason_code"] = "TARGET_N_REACHED"
            benched["reason"] = (
                f"Portfolio target_n={target_n} already filled by higher-scoring eligible candidates."
            )
            bench_substitutes.append(benched)
            continue

        breached = [
            b
            for b in item["macro_buckets"]
            if (bucket_counts[b] + 1) > max_bucket_count
        ]
        if breached:
            bucket_capped_count += 1
            benched = dict(item)
            benched["reason_code"] = "MACRO_BUCKET_CAP_EXCEEDED"
            benched["breached_buckets"] = breached
            benched["reason"] = (
                f"Macro bucket cap exceeded for {', '.join(breached)} "
                f"(cap={max_bucket_count}/{target_n}, max_bucket_share={max_bucket_share:.2f})."
            )
            bench_substitutes.append(benched)
            continue

        chosen = dict(item)
        chosen["selection_rank"] = len(selected) + 1
        selected.append(chosen)
        for b in chosen["macro_buckets"]:
            bucket_counts[b] += 1
            bucket_tickers[b].append(chosen["ticker"])

    # Build macro bucket exposure report
    all_bucket_keys: list[str] = list(MACRO_RISK_BUCKETS)
    for b in bucket_counts:
        if b not in all_bucket_keys:
            all_bucket_keys.append(b)

    selected_count = len(selected)
    bucket_exposure: dict[str, dict[str, Any]] = {}
    for b in all_bucket_keys:
        cnt = bucket_counts.get(b, 0)
        share_of_target = round(cnt / target_n, 4)
        share_of_selected = round(cnt / selected_count, 4) if selected_count > 0 else 0.0
        bucket_exposure[b] = {
            "count": cnt,
            "share_of_target": share_of_target,
            "share_of_selected": share_of_selected,
            "cap_count": max_bucket_count,
            "cap_share": max_bucket_share,
            "within_budget": (cnt / target_n) <= max_bucket_share + 1e-12,
            "tickers": list(bucket_tickers.get(b, [])),
        }

    # Build track A/B/C distribution report
    track_buckets: dict[str, list[str]] = {"A": [], "B": [], "C": []}
    for item in selected:
        tr = item["track"]
        track_buckets.setdefault(tr, []).append(item["ticker"])

    track_distribution: dict[str, dict[str, Any]] = {}
    for tr, t_list in track_buckets.items():
        track_distribution[tr] = {
            "count": len(t_list),
            "share": round(len(t_list) / selected_count, 4) if selected_count > 0 else 0.0,
            "tickers": t_list,
        }

    return {
        "selected": selected,
        "bench_substitutes": bench_substitutes,
        "bucket_exposure": bucket_exposure,
        "track_distribution": track_distribution,
        "correlation_clusters": correlation_clusters,
        "summary": {
            "input_count": len(enriched),
            "selected_count": selected_count,
            "bench_count": len(bench_substitutes),
            "target_n": target_n,
            "max_bucket_share": max_bucket_share,
            "max_bucket_count": max_bucket_count,
            "corr_threshold": corr_threshold,
            "max_per_cluster": max_per_cluster,
            "cluster_pruned_count": len(cluster_pruned_tickers),
            "bucket_capped_count": bucket_capped_count,
            "target_n_pruned_count": target_n_pruned_count,
            "all_buckets_within_budget": all(
                entry["within_budget"] for entry in bucket_exposure.values()
            ),
        },
    }


__all__ = [
    "MACRO_AI_SEMI_CAPEX",
    "MACRO_CN_RATES_SOE",
    "MACRO_GEOPOLITICS_TARIFF",
    "MACRO_GLOBAL_CONSUMER",
    "MACRO_INDUSTRIAL_METALS",
    "MACRO_LONG_DURATION_GROWTH",
    "MACRO_OIL_GAS",
    "MACRO_RISK_BUCKETS",
    "MACRO_US_RATES_FIN",
    "compute_composite_score",
    "construct_decorrelated_portfolio",
    "infer_macro_buckets",
    "pearson_correlation",
]
