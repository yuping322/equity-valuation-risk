"""Valuation model routing and historical multiple sanity guardrails.

Routes equities to the appropriate primary valuation framework with explicit
priority ordering:
1. Financial Infrastructure (exchanges, ratings, market data) -> Owner Earnings DCF
   with P/B-ROE explicitly disabled.
2. Banks & Insurance (balance-sheet Financials) -> P/B-ROE.
3. Cyclical Commodity (archetype, industry keywords, or 10Y op-margin std > 0.08)
   -> Mid-Cycle DCF with cyclical normalization required.
4. Default Non-Financial -> Owner Earnings DCF.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

FIN_INFRA_WHITELIST: frozenset[str] = frozenset(
    {
        "ICE",
        "CME",
        "NDAQ",
        "SPGI",
        "MCO",
        "MSCI",
        "FDS",
        "LSEG",
        "DB1",
        "00388.HK",
        "00388",
    }
)

FIN_INFRA_INDUSTRY_KEYWORDS: tuple[str, ...] = (
    "financial exchanges",
    "financial exchange",
    "stock exchange",
    "derivatives exchange",
    "securities exchange",
    "exchange operator",
    "clearing house",
    "clearinghouse",
    "credit rating",
    "rating agency",
    "ratings agency",
    "financial data",
    "market data",
    "index provider",
    "financial infrastructure",
    "交易所",
    "评级机构",
    "信用评级",
    "金融基础设施",
    "金融数据",
)

FINANCIAL_INDUSTRY_KEYWORDS: tuple[str, ...] = (
    "bank",
    "banking",
    "banks",
    "insurance",
    "insurer",
    "reinsurance",
    "consumer finance",
    "diversified financials",
    "financial services",
    "thrifts",
    "mortgage",
    "brokerage",
    "securities firm",
    "asset management",
    "银行",
    "保险",
    "证券",
    "多元金融",
    "金融",
)

CYCLICAL_COMMODITY_KEYWORDS: tuple[str, ...] = (
    "oil",
    "gas",
    "petroleum",
    "energy",
    "exploration & production",
    "integrated oil",
    "coal",
    "mining",
    "metals",
    "aluminum",
    "aluminium",
    "copper",
    "gold",
    "silver",
    "iron ore",
    "steel",
    "lithium",
    "nickel",
    "zinc",
    "commodity chemicals",
    "petrochemical",
    "fertilizer",
    "basic materials",
    "materials",
    "paper & forest",
    "dry bulk",
    "tanker",
    "shipping",
    "石油",
    "油气",
    "煤炭",
    "有色",
    "有色金属",
    "电解铝",
    "铝",
    "铜",
    "黄金",
    "钢铁",
    "化工",
    "基础化工",
    "采掘",
    "矿业",
    "锂",
    "稀土",
    "贵金属",
    "工业金属",
    "小金属",
    "能源金属",
    "普钢",
    "特钢",
    "炼化",
    "油服",
    "农化",
    "化肥",
    "化纤",
    "航运",
    "水泥",
    "聚氨酯",
    "化学原料",
    "天然气",
    "船舶",
    "船舶制造",
    "建材",
    "玻璃",
    "造纸",
    "shipbuilding",
    "homebuilder",
    "homebuilding",
    "房地产",
    "房地产开发",
    "地产开发",
    "real estate development",
    "property development",
    "畜牧",
    "养殖",
    "生猪",
    "livestock",
    "poultry",
    "hog",
    "航空机场",
    "民航",
    "航空",
    "airline",
    "airlines",
    "air transport",
    "air freight",
    "aviation",
    "工程机械",
    "construction machinery",
    "heavy machinery",
    "原材料",
    "能源",
    "金属",
    "矿石",
    "一般金属",
    "工用运输",
    "海运",
    "油气开采",
)

NON_CYCLICAL_EXCLUSION_KEYWORDS: tuple[str, ...] = (
    "化学制药",
    "生物制品",
    "医疗器械",
    "医疗服务",
    "中药",
    "医药商业",
    "制药",
    "pharmaceutical",
    "biotechnology",
    "medical devices",
    "health care",
    "航空航天",
    "航空装备",
    "aerospace & defense",
    "aerospace and defense",
    "房地产服务",
    "物业",
    "retail",
    "零售",
    "新能源",
    "新能源汽车",
    "清洁能源",
    "绿色能源",
    "金属制品",
)

CYCLICAL_OP_MARGIN_STD_THRESHOLD: float = 0.08
P90_WARNING_BUFFER: float = 1.10


@dataclass
class ValuationRoute:
    """Routing decision for primary/secondary valuation models and guardrails."""

    primary_model: str
    secondary_models: list[str] = field(default_factory=list)
    display_label: str = ""
    disable_pb_roe: bool = False
    require_cyclical_norm: bool = False
    rationale: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "primary_model": self.primary_model,
            "secondary_models": list(self.secondary_models),
            "display_label": self.display_label,
            "disable_pb_roe": self.disable_pb_roe,
            "require_cyclical_norm": self.require_cyclical_norm,
            "rationale": self.rationale,
        }


def _safe_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _get_field(obj: Any, key: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, Mapping):
        return obj.get(key)
    return getattr(obj, key, None)


def _normalize_enum_upper(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, Enum):
        return str(value.value).strip().upper()
    return str(value).strip().upper()


def _extract_symbol_candidates(meta: Mapping[str, Any] | None, ledger: Any = None) -> set[str]:
    raw_values: list[Any] = []
    for source in (meta, ledger):
        if source is None:
            continue
        for key in ("symbol", "ticker", "instrument_id", "code"):
            val = _get_field(source, key)
            if val:
                raw_values.append(val)

    candidates: set[str] = set()
    for raw in raw_values:
        text = str(raw).strip().upper()
        if not text:
            continue
        candidates.add(text)
        # Handle exchange-prefixed identifiers like "NYSE:ICE" or "HKEX:00388"
        if ":" in text:
            _, rhs = text.rsplit(":", 1)
            rhs = rhs.strip()
            if rhs:
                candidates.add(rhs)
                text = rhs
        # Handle exchange-suffixed identifiers like "00388.HK", "LSEG.L", "DB1.DE"
        if "." in text:
            base, suffix = text.split(".", 1)
            base = base.strip()
            suffix = suffix.strip()
            if base:
                candidates.add(base)
                if suffix == "HK" and base.isdigit():
                    padded = base.zfill(5)
                    candidates.add(padded)
                    candidates.add(f"{padded}.HK")
        elif text.isdigit() and len(text) <= 5:
            candidates.add(text.zfill(5))

    return candidates


def _extract_archetypes(meta: Mapping[str, Any] | None, ledger: Any = None) -> set[str]:
    archetypes: set[str] = set()
    for source in (meta, ledger):
        if source is None:
            continue
        for key in ("archetype", "accounting_archetype", "valuation_archetype"):
            val = _normalize_enum_upper(_get_field(source, key))
            if val:
                archetypes.add(val)
    return archetypes


def _extract_industry_text(meta: Mapping[str, Any] | None, ledger: Any = None) -> str:
    parts: list[str] = []
    keys = (
        "gics_sector",
        "gics_industry_group",
        "gics_industry",
        "gics_sub_industry",
        "sector",
        "industry",
        "sub_industry",
        "sw_l1_industry",
        "sw_l2_industry",
        "sw_l3_industry",
        "business_model",
    )
    market_data = _get_field(ledger, "market_data")
    for source in (meta, ledger, market_data):
        if source is None:
            continue
        for key in keys:
            val = _get_field(source, key)
            if val:
                parts.append(str(val).strip())
    return " | ".join(parts).lower()


def _matches_keywords(text: str, keywords: tuple[str, ...]) -> str | None:
    if not text:
        return None
    for kw in keywords:
        if kw in text:
            return kw
    return None


def _compute_10y_op_margin_std(meta: Mapping[str, Any] | None, ledger: Any = None) -> float | None:
    for source in (meta, ledger):
        if source is None:
            continue
        for key in ("op_margin_10y_std", "op_margin_std_10y", "op_margin_std"):
            val = _safe_float(_get_field(source, key))
            if val is not None:
                return val

    if ledger is None:
        return None

    periods: list[Any] = []
    pit_fn = getattr(ledger, "pit_periods", None)
    as_of = _get_field(ledger, "as_of")
    if callable(pit_fn) and as_of:
        try:
            periods = list(pit_fn(as_of))
        except (TypeError, ValueError, AttributeError):
            periods = []
    if not periods:
        raw_periods = _get_field(ledger, "periods")
        if raw_periods:
            periods = list(raw_periods)

    if not periods:
        return None

    # Strictly use full-year (-12-31 / FY / YYYY) periods to avoid YTD/seasonal distortion
    fy_margins_by_year: dict[str, float] = {}
    for p in periods:
        rev = _safe_float(_get_field(p, "revenue"))
        op = _safe_float(_get_field(p, "operating_profit"))
        if rev is None or op is None or rev <= 0:
            continue
        rp = str(_get_field(p, "report_period") or "").strip()
        basis = str(_get_field(p, "basis") or _get_field(p, "period_basis") or "").strip().upper()
        is_full_year = (
            rp.endswith("-12-31")
            or "FY" in rp.upper()
            or (len(rp) == 4 and rp.isdigit())
            or basis in {"FY", "FULL_YEAR", "ANNUAL"}
        )
        if not is_full_year:
            continue
        year_key = rp[:4] if len(rp) >= 4 and rp[:4].isdigit() else rp
        if not year_key:
            continue
        fy_margins_by_year[year_key] = op / rev

    if not fy_margins_by_year:
        return None

    sorted_years = sorted(fy_margins_by_year.keys())[-10:]
    margins = [fy_margins_by_year[yr] for yr in sorted_years]
    # Require >= 5 full fiscal years to distinguish true multi-year cyclicality from short-term noise
    if len(margins) < 5:
        return None

    # Exclude monotonic operating-leverage margin expansion or one-way trend from cyclical swings
    diffs = [margins[i + 1] - margins[i] for i in range(len(margins) - 1)]
    is_monotonic_up = all(d >= -0.01 for d in diffs)
    is_monotonic_down = all(d <= 0.01 for d in diffs)
    if is_monotonic_up or is_monotonic_down:
        return None

    return statistics.stdev(margins)


def resolve_valuation_route(meta: dict[str, Any] | None, ledger: Any = None) -> ValuationRoute:
    """Resolve the primary valuation model and guardrails for an equity.

    Priority order:
    1. Financial Infrastructure whitelist / archetype / exchange-ratings-data industry.
    2. Banks & Insurance (non-infrastructure FINANCIAL).
    3. Cyclical Commodity (archetype, commodity keywords, or 10Y op_margin std > 0.08).
    4. Default Non-Financial.
    """
    meta_map: Mapping[str, Any] = meta if isinstance(meta, Mapping) else {}
    symbols = _extract_symbol_candidates(meta_map, ledger)
    archetypes = _extract_archetypes(meta_map, ledger)
    industry_text = _extract_industry_text(meta_map, ledger)

    # Priority 1: Financial Infrastructure
    matched_whitelist = sorted(symbols & FIN_INFRA_WHITELIST)
    matched_infra_kw = _matches_keywords(industry_text, FIN_INFRA_INDUSTRY_KEYWORDS)
    if (
        matched_whitelist
        or "FINANCIAL_INFRASTRUCTURE" in archetypes
        or matched_infra_kw is not None
    ):
        reasons: list[str] = []
        if matched_whitelist:
            reasons.append(f"whitelist ticker {matched_whitelist[0]}")
        if "FINANCIAL_INFRASTRUCTURE" in archetypes:
            reasons.append("archetype=FINANCIAL_INFRASTRUCTURE")
        if matched_infra_kw is not None:
            reasons.append(f"industry match '{matched_infra_kw}'")
        return ValuationRoute(
            primary_model="owner_earnings_dcf",
            secondary_models=["ev_ebitda", "pe_relative", "fcf_yield"],
            display_label="DCF (Fin-Infra)",
            disable_pb_roe=True,
            require_cyclical_norm=False,
            rationale=(
                "Financial infrastructure franchise ("
                + ", ".join(reasons)
                + "): asset-light fee/data economics make P/B-ROE misleading; "
                "routing to Owner Earnings DCF with P/B-ROE disabled."
            ),
        )

    # Priority 2: Banks & Insurance (non-infrastructure FINANCIAL)
    is_financial_flag = bool(_get_field(meta_map, "is_financial"))
    matched_fin_kw = _matches_keywords(industry_text, FINANCIAL_INDUSTRY_KEYWORDS)
    if (
        is_financial_flag
        or bool(archetypes & {"FINANCIAL", "FINANCIALS", "BANK", "INSURANCE"})
        or matched_fin_kw is not None
    ):
        reasons = []
        if bool(archetypes & {"FINANCIAL", "FINANCIALS", "BANK", "INSURANCE"}):
            reasons.append(f"archetype={min(archetypes)}")
        if is_financial_flag:
            reasons.append("is_financial=True")
        if matched_fin_kw is not None:
            reasons.append(f"industry match '{matched_fin_kw}'")
        return ValuationRoute(
            primary_model="pb_roe",
            secondary_models=["ddm", "excess_return", "pe_relative"],
            display_label="P/B-ROE",
            disable_pb_roe=False,
            require_cyclical_norm=False,
            rationale=(
                "Balance-sheet financial institution ("
                + ", ".join(reasons)
                + "): leverage is operating capital; routing to P/B-ROE primary model."
            ),
        )

    # Priority 3: Cyclical Commodity
    is_non_cyclical_excluded = _matches_keywords(industry_text, NON_CYCLICAL_EXCLUSION_KEYWORDS) is not None
    matched_comm_kw = (
        None
        if is_non_cyclical_excluded
        else _matches_keywords(industry_text, CYCLICAL_COMMODITY_KEYWORDS)
    )
    op_margin_std = _compute_10y_op_margin_std(meta_map, ledger)
    high_margin_vol = (
        (not is_non_cyclical_excluded)
        and op_margin_std is not None
        and op_margin_std > CYCLICAL_OP_MARGIN_STD_THRESHOLD
    )
    if (
        bool(archetypes & {"CYCLICAL_COMMODITY", "COMMODITY", "CYCLICAL"})
        or matched_comm_kw is not None
        or high_margin_vol
    ):
        reasons = []
        if bool(archetypes & {"CYCLICAL_COMMODITY", "COMMODITY", "CYCLICAL"}):
            reasons.append("archetype=CYCLICAL_COMMODITY")
        if matched_comm_kw is not None:
            reasons.append(f"industry match '{matched_comm_kw}'")
        if high_margin_vol and op_margin_std is not None:
            reasons.append(
                f"10Y op_margin std={op_margin_std:.4f} > {CYCLICAL_OP_MARGIN_STD_THRESHOLD:.2f}"
            )
        return ValuationRoute(
            primary_model="mid_cycle_dcf",
            secondary_models=["ev_ebitda_mid_cycle", "pb_cycle", "dividend_floor"],
            display_label="Mid-Cycle DCF",
            disable_pb_roe=False,
            require_cyclical_norm=True,
            rationale=(
                "Cyclical / commodity profile ("
                + ", ".join(reasons)
                + "): routing to Mid-Cycle DCF with mandatory earnings normalization."
            ),
        )

    # Priority 4: Default Non-Financial
    return ValuationRoute(
        primary_model="owner_earnings_dcf",
        secondary_models=["ev_ebitda", "pe_relative", "fcf_yield"],
        display_label="DCF",
        disable_pb_roe=False,
        require_cyclical_norm=False,
        rationale="Default non-financial operating business: routing to Owner Earnings DCF.",
    )


def apply_historical_sanity_guardrail(
    raw_target_price: float,
    current_price: float,
    *,
    hist_p50: float | None = None,
    hist_p90: float | None = None,
    metric_per_share: float | None = None,
    metric_name: str = "PE",
) -> dict[str, Any]:
    """Check whether a raw target price implies an excessive historical multiple.

    Flags ``over_p90_warning=True`` when the implied multiple exceeds
    ``hist_p90 * 1.10``, and caps ``prudent_target_price`` at
    ``hist_p90 * metric_per_share``.
    """
    raw_tp = _safe_float(raw_target_price)
    curr_px = _safe_float(current_price)
    p50 = _safe_float(hist_p50)
    p90 = _safe_float(hist_p90)
    mps = _safe_float(metric_per_share)

    if raw_tp is None:
        raise ValueError(f"raw_target_price must be a finite number, got {raw_target_price!r}")
    if curr_px is None:
        raise ValueError(f"current_price must be a finite number, got {current_price!r}")

    implied_multiple: float | None = None
    current_multiple: float | None = None
    if mps is not None and mps > 0:
        implied_multiple = raw_tp / mps
        if curr_px > 0:
            current_multiple = curr_px / mps

    p90_warning_threshold: float | None = (
        p90 * P90_WARNING_BUFFER if (p90 is not None and p90 > 0) else None
    )
    p50_anchor_price: float | None = (
        p50 * mps if (p50 is not None and p50 > 0 and mps is not None and mps > 0) else None
    )
    p90_cap_price: float | None = (
        p90 * mps if (p90 is not None and p90 > 0 and mps is not None and mps > 0) else None
    )

    over_p90_warning = bool(
        implied_multiple is not None
        and p90_warning_threshold is not None
        and implied_multiple > p90_warning_threshold
    )

    if over_p90_warning and p90_cap_price is not None:
        prudent_target_price = p90_cap_price
        warning_message = (
            f"Raw target price {raw_tp:.2f} implies {metric_name} of {implied_multiple:.2f}x, "
            f"exceeding 1.10x historical P90 ({p90_warning_threshold:.2f}x; P90={p90:.2f}x). "
            f"Capping prudent target price at P90 anchor ({prudent_target_price:.2f})."
        )
    else:
        prudent_target_price = raw_tp
        warning_message = ""

    haircut_pct = (
        max(0.0, (raw_tp - prudent_target_price) / raw_tp) if raw_tp > 0 else 0.0
    )
    raw_upside_pct = (raw_tp / curr_px - 1.0) if curr_px > 0 else None
    prudent_upside_pct = (prudent_target_price / curr_px - 1.0) if curr_px > 0 else None

    return {
        "metric_name": metric_name,
        "raw_target_price": round(raw_tp, 2),
        "current_price": round(curr_px, 4),
        "prudent_target_price": round(prudent_target_price, 2),
        "metric_per_share": mps,
        "implied_multiple": implied_multiple,
        "current_multiple": current_multiple,
        "hist_p50": p50,
        "hist_p90": p90,
        "p90_warning_threshold": p90_warning_threshold,
        "p50_anchor_price": p50_anchor_price,
        "p90_cap_price": p90_cap_price,
        "over_p90_warning": over_p90_warning,
        "haircut_pct": haircut_pct,
        "raw_upside_pct": raw_upside_pct,
        "prudent_upside_pct": prudent_upside_pct,
        "warning_message": warning_message,
    }


__all__ = [
    "CYCLICAL_COMMODITY_KEYWORDS",
    "CYCLICAL_OP_MARGIN_STD_THRESHOLD",
    "FINANCIAL_INDUSTRY_KEYWORDS",
    "FIN_INFRA_INDUSTRY_KEYWORDS",
    "FIN_INFRA_WHITELIST",
    "P90_WARNING_BUFFER",
    "ValuationRoute",
    "apply_historical_sanity_guardrail",
    "compute_mid_cycle_normalized_target",
    "resolve_valuation_route",
]


def compute_mid_cycle_normalized_target(
    raw_target_price: float | None,
    current_margin: float | None,
    hist_margins: list[float] | tuple[float, ...] | None,
    peak_ratio_threshold: float = 1.25,
) -> dict[str, Any]:
    """Compute mid-cycle normalized target price when cyclical current margin exceeds 5Y median."""
    raw_tp_f = _safe_float(raw_target_price)
    cur_m_f = _safe_float(current_margin)
    valid_m = [
        val
        for x in (hist_margins or [])
        if (val := _safe_float(x)) is not None and math.isfinite(val) and val > 0
    ]
    has_pos_tp = raw_tp_f is not None and math.isfinite(raw_tp_f) and raw_tp_f > 0
    if len(valid_m) >= 3 and cur_m_f is not None and math.isfinite(cur_m_f) and cur_m_f <= 0:
        med_m = float(statistics.median(valid_m))
        return {
            "applicable": True,
            "peak_cycle_warning": False,
            "trough_or_loss_warning": True,
            "median_margin": round(med_m, 4),
            "current_margin": round(cur_m_f, 4),
            "peak_ratio": round(cur_m_f / med_m, 2) if med_m > 0 else None,
            "mid_cycle_target_price": round(raw_tp_f, 2) if has_pos_tp and raw_tp_f is not None else None,
        }
    if not has_pos_tp or raw_tp_f is None:
        return {
            "applicable": False,
            "peak_cycle_warning": False,
            "trough_or_loss_warning": False,
            "median_margin": round(statistics.median(valid_m), 4) if valid_m else None,
            "current_margin": cur_m_f,
            "peak_ratio": None,
            "mid_cycle_target_price": None,
        }
    if len(valid_m) < 3 or cur_m_f is None or not math.isfinite(cur_m_f):
        return {
            "applicable": False,
            "peak_cycle_warning": False,
            "trough_or_loss_warning": False,
            "median_margin": round(statistics.median(valid_m), 4) if valid_m else None,
            "current_margin": round(cur_m_f, 4) if cur_m_f is not None else None,
            "peak_ratio": None,
            "mid_cycle_target_price": round(raw_tp_f, 2),
        }
    med_m = float(statistics.median(valid_m))
    ratio = cur_m_f / med_m if med_m > 0 else 1.0
    is_peak = ratio > peak_ratio_threshold
    norm_tp = round(raw_tp_f / ratio, 2) if is_peak else round(raw_tp_f, 2)
    return {
        "applicable": True,
        "peak_cycle_warning": is_peak,
        "trough_or_loss_warning": False,
        "median_margin": round(med_m, 4),
        "current_margin": round(cur_m_f, 4),
        "peak_ratio": round(ratio, 2),
        "mid_cycle_target_price": norm_tp,
    }
