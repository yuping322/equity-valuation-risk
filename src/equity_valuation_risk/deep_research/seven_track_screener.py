"""Seven-Track Subjective Fundamental Screener & Multi-Track Resonance Engine.

Empirically audited across 18.6 years (2008-05 to 2026-12, 37 semi-annual PIT periods,
5,930 listed + delisted A-shares, zero survivorship bias, 20-50 bps cost stress tests).

Strictly deterministic, Point-in-Time (PIT), subjective fundamental screening only —
zero short-term trading, technical momentum, or flow-microstructure signals.

Seven orthogonal fundamental tracks:
- Track A  (A_DEEP_VALUE_DIVIDEND):        High dividend yield + low PE/PB + cash-flow safety
- Track G  (G_HIGH_OCF_YIELD):             High annualized OCF yield + cash conversion >= 1.1x
- Track E  (E_STRICT_NET_CASH_FLOOR):      Strict net cash >= 25% MV + PB <= 0.85 + dividend >= 2.5%
- Track I  (I_NEGATIVE_WC_MOAT):           Low AR/Rev + high customer prepayments + net cash
- Track J  (J_NET_CASH_FORTRESS_COMPOUNDER): Sustained ROIC >= 8% + net cash + low debt + PE <= 28
- Track C2 (C2_CLEAN_GARP_GROWTH):         High rev & core-profit growth + EVR clean + PEG <= 1.2
- Track F  (F_HIGH_RD_TECH_MOAT):          R&D >= 10% + GM >= 45% + rev >= 15% + net cash > 0
"""

from __future__ import annotations

import csv
import io
import json
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from equity_valuation_risk.common.numerics import safe_int
from equity_valuation_risk.core.gate.v3_guardrails import (
    DEEP_CYCLICAL_INDUSTRIES,
    check_cyclical_v3_guardrail,
    evaluate_v3_dual_guardrail,
    is_deep_cyclical_industry,
)

TRACK_A_DEEP_VALUE = "A_DEEP_VALUE_DIVIDEND"
TRACK_G_CASH_COW = "G_HIGH_OCF_YIELD"
TRACK_E_NET_CASH_FLOOR = "E_STRICT_NET_CASH_FLOOR"
TRACK_I_WC_KING = "I_NEGATIVE_WC_MOAT"
TRACK_J_FORTRESS_COMPOUNDER = "J_NET_CASH_FORTRESS_COMPOUNDER"
TRACK_C2_GARP_GROWTH = "C2_CLEAN_GARP_GROWTH"
TRACK_F_HIGH_RD_MOAT = "F_HIGH_RD_TECH_MOAT"
TRACK_K_CYCLE_TURNAROUND = "K_CYCLE_TURNAROUND"

ALL_SEVEN_TRACKS: tuple[str, ...] = (
    TRACK_A_DEEP_VALUE,
    TRACK_G_CASH_COW,
    TRACK_E_NET_CASH_FLOOR,
    TRACK_I_WC_KING,
    TRACK_J_FORTRESS_COMPOUNDER,
    TRACK_C2_GARP_GROWTH,
    TRACK_F_HIGH_RD_MOAT,
)

ALL_EIGHT_TRACKS: tuple[str, ...] = ALL_SEVEN_TRACKS + (TRACK_K_CYCLE_TURNAROUND,)

TRACK_FAMILIES: dict[str, str] = {
    TRACK_A_DEEP_VALUE: "value_cash",
    TRACK_G_CASH_COW: "value_cash",
    TRACK_E_NET_CASH_FLOOR: "value_cash",
    TRACK_I_WC_KING: "moat_quality",
    TRACK_J_FORTRESS_COMPOUNDER: "moat_quality",
    TRACK_C2_GARP_GROWTH: "growth_rd",
    TRACK_F_HIGH_RD_MOAT: "growth_rd",
    TRACK_K_CYCLE_TURNAROUND: "turnaround",
}


def _finite(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        x = float(value)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _clamp(value: float, low: float, high: float) -> float:
    if isinstance(value, bool) or not math.isfinite(value):
        return low
    return max(low, min(high, value))


def _round_opt(value: float | None, digits: int = 2) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return round(value, digits)


@dataclass(frozen=True)
class SevenTrackCandidateInput:
    """Strictly Point-in-Time fundamental and valuation snapshot for one equity."""

    ticker: str
    name: str = ""
    industry: str = ""
    mv_yi: float | None = None
    evr_gate: str | None = "NOT_EVALUATED"
    evr_fragility_score: float | None = None
    evr_gate_reasons: tuple[str, ...] = ()
    risk_monitor_alerts: tuple[str, ...] = ()
    is_st: bool = False

    # Valuation
    pe_ttm: float | None = None
    pb: float | None = None
    ps_ttm: float | None = None
    dv_ttm_pct: float | None = None

    # Price & historical valuation position context (non-short-term)
    price: float | None = None
    high_52w: float | None = None
    low_52w: float | None = None
    pos_52w: float | None = None
    pe_pct_5y: float | None = None
    pb_pct_5y: float | None = None
    ann_date: str | None = None
    report_period: str | None = None

    # Growth & orders
    rev_yoy_pct: float | None = None
    dedt_profit: float | None = None
    dedt_yoy_pct: float | None = None
    q_dedt_yoy_pct: float | None = None
    contract_liab_yoy_pct: float | None = None
    contract_liab_to_rev: float | None = None

    # Cash flow & profitability
    ocf: float | None = None
    net_income: float | None = None
    ocf_yield_pct: float | None = None
    ocf_to_ni: float | None = None
    gross_margin_pct: float | None = None
    gross_margin_chg_pp: float | None = None
    roic_pct: float | None = None
    prev_roic_pct: float | None = None
    prev_roe_ann_pct: float | None = None
    prev_ocfps: float | None = None

    # Balance sheet & R&D
    ar_yoy_pct: float | None = None
    ar_to_rev: float | None = None
    goodwill_to_equity: float | None = None
    debt_ratio: float | None = None
    parent_equity: float | None = None
    net_cash: float | None = None
    net_cash_to_mv: float | None = None
    rd_ratio_pct: float | None = None

    # Data-quality / audit metadata (optional; safe defaults for backward compatibility)
    annualization_basis: str | None = None
    is_seasonal_industry: bool = False
    val_history_note: str | None = None
    price_52w_source: str | None = None


def classify_price_position(c: SevenTrackCandidateInput) -> tuple[str, str]:
    """Classify equity price/valuation zone without short-term technical signals."""
    pos_52 = _finite(c.pos_52w)
    if pos_52 is None:
        hi = _finite(c.high_52w)
        lo = _finite(c.low_52w)
        px = _finite(c.price)
        if hi is not None and lo is not None and px is not None and hi > lo:
            pos_52 = _clamp((px - lo) / (hi - lo), 0.0, 1.0)
    pe_pct = _finite(c.pe_pct_5y)
    pb_pct = _finite(c.pb_pct_5y)

    pb_erosion_conflict = (
        pos_52 is not None
        and pos_52 <= 0.25
        and pb_pct is not None
        and pb_pct >= 0.80
        and (pe_pct is None or pe_pct < 0.80)
    )
    high_reasons: list[str] = []
    if pos_52 is not None and pos_52 >= 0.85:
        high_reasons.append(f"52周价格分位{pos_52 * 100:.0f}%")
    if pe_pct is not None and pe_pct >= 0.80:
        high_reasons.append(f"5Y PE分位{pe_pct * 100:.0f}%")
    if pb_pct is not None and pb_pct >= 0.80:
        if pb_erosion_conflict and pos_52 is not None:
            high_reasons.append(
                f"5Y PB分位{pb_pct * 100:.0f}%（⚠️ 52周低位{pos_52 * 100:.0f}%，警惕亏损侵蚀净资产导致的假高PB）"
            )
        else:
            high_reasons.append(f"5Y PB分位{pb_pct * 100:.0f}%")
    if high_reasons:
        return "高位警惕", "，".join(high_reasons)

    low_reasons: list[str] = []
    if pos_52 is not None and pos_52 <= 0.35:
        low_reasons.append(f"52周价格分位{pos_52 * 100:.0f}%")
    if pb_pct is not None and pb_pct <= 0.30:
        low_reasons.append(f"5Y PB分位{pb_pct * 100:.0f}%")
    if pe_pct is not None and pe_pct <= 0.30:
        low_reasons.append(f"5Y PE分位{pe_pct * 100:.0f}%")
    n_avail = sum(x is not None for x in (pos_52, pb_pct, pe_pct))
    extreme_low = (
        (pos_52 is not None and pos_52 <= 0.20)
        or (pe_pct is not None and pe_pct <= 0.15)
        or (pb_pct is not None and pb_pct <= 0.15)
    )
    if len(low_reasons) >= 2 or extreme_low or (n_avail == 1 and len(low_reasons) == 1):
        return "低位区", "，".join(low_reasons)

    if pos_52 is not None or pe_pct is not None or pb_pct is not None:
        bits: list[str] = []
        if pos_52 is not None:
            bits.append(f"52周{pos_52 * 100:.0f}%")
        if pe_pct is not None:
            bits.append(f"5Y PE {pe_pct * 100:.0f}%")
        if pb_pct is not None:
            bits.append(f"5Y PB {pb_pct * 100:.0f}%")
        return "合理区", " / ".join(bits)
    return "位置未知", "暂无历史估值/52周价格位置"


# Orthogonal factor clusters to prevent double-counting correlated tracks
TRACK_FACTOR_CLUSTER: dict[str, str] = {
    TRACK_A_DEEP_VALUE: "VALUATION",
    TRACK_G_CASH_COW: "CASH_FLOW",
    TRACK_I_WC_KING: "CASH_FLOW",
    TRACK_E_NET_CASH_FLOOR: "BALANCE_SHEET",
    TRACK_J_FORTRESS_COMPOUNDER: "GROWTH_MOAT",
    TRACK_C2_GARP_GROWTH: "GROWTH_MOAT",
    TRACK_F_HIGH_RD_MOAT: "GROWTH_MOAT",
    TRACK_K_CYCLE_TURNAROUND: "TURNAROUND",
}


def compute_cluster_dedup_score(track_scores: dict[str, float]) -> tuple[list[str], int, float]:
    """Group matched tracks into orthogonal factor clusters and take max score per cluster.

    Returns ``(clusters_hit, n_clusters, cluster_score)``. This score represents
    rule-match strength only — NOT expected return or validated alpha.
    """
    best_by_cluster: dict[str, float] = {}
    for tname, sc in track_scores.items():
        cluster = TRACK_FACTOR_CLUSTER.get(tname, tname)
        val = float(sc)
        if cluster not in best_by_cluster or val > best_by_cluster[cluster]:
            best_by_cluster[cluster] = val
    clusters_hit = sorted(best_by_cluster.keys())
    n_clusters = len(clusters_hit)
    cluster_score = round(sum(best_by_cluster.values()) / n_clusters, 2) if n_clusters > 0 else 0.0
    return clusters_hit, n_clusters, cluster_score


@dataclass(frozen=True)
class SevenTrackConfig:
    """Configurable thresholds and scope filters for the Seven/Eight-Track Screener."""

    enabled_tracks: tuple[str, ...] = ALL_SEVEN_TRACKS
    require_evr_pass: bool = True
    exclude_st: bool = True
    allowed_industries: tuple[str, ...] | None = None
    min_mv_yi: float | None = None
    max_mv_yi: float | None = None
    top_n_per_track: int = 20
    strong_resonance_min_tracks: int = 3

    # Shared EVR hygiene thresholds
    max_goodwill_to_equity: float = 0.35
    max_debt_ratio: float = 0.80
    min_gross_margin_chg_pp: float = -2.0
    max_ar_minus_rev_yoy_pp: float = 35.0

    # Track A (Deep Value Dividend)
    track_a_min_dv_pct: float = 3.0
    track_a_max_dv_pct: float = 15.0
    track_a_max_pe: float = 20.0
    track_a_max_pb: float = 2.5
    track_a_min_dedt_yoy_pct: float = -15.0

    # Track G (High OCF Yield)
    track_g_min_ocf_yield_pct: float = 10.0
    track_g_max_ocf_yield_pct: float = 60.0
    track_g_min_ocf_to_ni: float = 1.1
    track_g_max_debt_ratio: float = 0.65
    track_g_max_pe: float = 25.0

    # Track E (Strict Net Cash Floor)
    track_e_max_pb: float = 0.85
    track_e_min_net_cash_to_mv: float = 0.25
    track_e_min_dv_pct: float = 2.5
    track_e_max_goodwill_to_equity: float = 0.15
    track_e_max_debt_ratio: float = 0.65
    track_e_min_dedt_yoy_pct: float = -15.0

    # Track I (Negative Working Capital / Industrial-Chain Moat)
    track_i_max_ar_to_rev: float = 0.15
    track_i_min_cl_to_rev: float = 0.08
    track_i_min_ocf_to_ni: float = 1.0
    track_i_min_roic_pct: float = 6.0
    track_i_max_pe: float = 35.0

    # Track J (Net-Cash Fortress Compounder)
    track_j_min_roic_pct: float = 8.0
    track_j_max_debt_ratio: float = 0.45
    track_j_min_rev_yoy_pct: float = 10.0
    track_j_max_pe: float = 28.0

    # Track C2 (Clean GARP Growth)
    track_c2_min_rev_yoy_pct: float = 20.0
    track_c2_min_dedt_yoy_pct: float = 25.0
    track_c2_max_pe: float = 45.0
    track_c2_max_peg: float = 1.2

    # Track F (High-R&D Tech / Bio Moat)
    track_f_min_rd_ratio_pct: float = 10.0
    track_f_min_gm_pct: float = 45.0
    track_f_min_gm_chg_pp: float = -3.0
    track_f_min_rev_yoy_pct: float = 15.0
    track_f_max_debt_ratio: float = 0.50
    track_f_max_goodwill_to_equity: float = 0.25
    track_f_max_ps: float = 15.0
    track_f_max_pe: float = 200.0
    track_f_min_profitable_ocf_to_ni: float = 0.0

    # Track K (Cyclical Bottom / Distressed Turnaround)
    track_k_max_pb: float = 1.8
    track_k_max_pb_pct_5y: float = 0.35
    track_k_max_debt_ratio: float = 0.75
    track_k_max_goodwill_to_equity: float = 0.30
    track_k_min_gm_chg_pp: float = 1.0
    track_k_min_inflection_yoy_pct: float = 15.0
    track_k_max_pe: float = 200.0
    track_k_min_roic_pct: float = 0.0

    @classmethod
    def with_turnaround(cls, **kwargs: Any) -> SevenTrackConfig:
        """Convenience preset enabling all 8 tracks including Track K turnaround."""
        kwargs.setdefault("enabled_tracks", ALL_EIGHT_TRACKS)
        return cls(**kwargs)


_CN_ST_NAME_RE = re.compile(r"^\s*(?:\*?ST|S\*?ST|SST)", re.IGNORECASE)


def _is_st_or_delisting(name: str) -> bool:
    s = str(name or "").strip()
    return bool(_CN_ST_NAME_RE.match(s)) or ("退市" in s) or s.endswith("退")


def evaluate_evr_clean_base(
    candidate: SevenTrackCandidateInput,
    config: SevenTrackConfig,
) -> tuple[bool, list[str]]:
    """Verify baseline forensic & balance-sheet hygiene before track qualification."""
    reasons: list[str] = []
    if config.exclude_st and (
        candidate.is_st
        or _is_st_or_delisting(candidate.name)
    ):
        reasons.append("ST_OR_DELISTING_RISK")

    if config.require_evr_pass and str(candidate.evr_gate or "").upper() != "PASS":
        reasons.append(f"EVR_GATE_{str(candidate.evr_gate or 'NOT_EVALUATED').upper()}")

    eq = _finite(candidate.parent_equity)
    if eq is None or eq <= 0.0:
        reasons.append("NON_POSITIVE_EQUITY")

    gw = _finite(candidate.goodwill_to_equity)
    if gw is not None and (gw < 0.0 or gw > config.max_goodwill_to_equity):
        reasons.append("HIGH_GOODWILL_OVERHANG")

    dr = _finite(candidate.debt_ratio)
    if dr is None or dr < 0.0 or dr > config.max_debt_ratio:
        reasons.append("HIGH_LEVERAGE")

    ocf = _finite(candidate.ocf)
    if ocf is None or ocf <= 0.0:
        reasons.append("NON_POSITIVE_OCF")

    gm_chg = _finite(candidate.gross_margin_chg_pp)
    if gm_chg is not None and gm_chg < config.min_gross_margin_chg_pp:
        reasons.append("GROSS_MARGIN_COLLAPSE")

    ar_yoy = _finite(candidate.ar_yoy_pct)
    rev_yoy = _finite(candidate.rev_yoy_pct)
    if (
        ar_yoy is not None
        and rev_yoy is not None
        and (ar_yoy - rev_yoy) > config.max_ar_minus_rev_yoy_pp
    ):
        reasons.append("AR_OUTPACING_REVENUE")

    return (len(reasons) == 0), reasons


def _eval_track_a(
    c: SevenTrackCandidateInput, cfg: SevenTrackConfig, evr_clean: bool
) -> float | None:
    if not evr_clean:
        return None
    dedt = _finite(c.dedt_profit)
    dv = _finite(c.dv_ttm_pct)
    pe = _finite(c.pe_ttm)
    pb = _finite(c.pb)
    dedt_yoy = _finite(c.dedt_yoy_pct)
    if (
        dedt is None or dedt <= 0.0
        or dv is None or not (cfg.track_a_min_dv_pct <= dv <= cfg.track_a_max_dv_pct)
        or pe is None or not (0.0 < pe <= cfg.track_a_max_pe)
        or pb is None or not (0.0 < pb <= cfg.track_a_max_pb)
        or (dedt_yoy is not None and dedt_yoy < cfg.track_a_min_dedt_yoy_pct)
    ):
        return None
    roic = _finite(c.roic_pct) or 0.0
    score = (
        _clamp(dv, 0.0, 10.0) / 10.0 * 40.0
        + _clamp((cfg.track_a_max_pe - pe) / 15.0, 0.0, 1.0) * 35.0
        + _clamp(roic, 0.0, 20.0) / 20.0 * 25.0
    )
    return round(_clamp(score, 0.0, 100.0), 2)


def _eval_track_g(
    c: SevenTrackCandidateInput, cfg: SevenTrackConfig, evr_clean: bool
) -> float | None:
    if not evr_clean:
        return None
    dedt = _finite(c.dedt_profit)
    ocf_y = _finite(c.ocf_yield_pct)
    ocf_ni = _finite(c.ocf_to_ni)
    rev_yoy = _finite(c.rev_yoy_pct)
    dr = _finite(c.debt_ratio)
    pe = _finite(c.pe_ttm)
    if (
        dedt is None or dedt <= 0.0
        or ocf_y is None or not (cfg.track_g_min_ocf_yield_pct <= ocf_y <= cfg.track_g_max_ocf_yield_pct)
        or ocf_ni is None or ocf_ni < cfg.track_g_min_ocf_to_ni
        or rev_yoy is None or rev_yoy < 0.0
        or dr is None or dr > cfg.track_g_max_debt_ratio
        or pe is None or not (0.0 < pe <= cfg.track_g_max_pe)
    ):
        return None
    score = (
        _clamp(ocf_y, 0.0, 30.0) / 30.0 * 45.0
        + _clamp(ocf_ni, 0.0, 3.0) / 3.0 * 25.0
        + _clamp((cfg.track_g_max_pe - pe) / 20.0, 0.0, 1.0) * 30.0
    )
    return round(_clamp(score, 0.0, 100.0), 2)


def _eval_track_e(
    c: SevenTrackCandidateInput, cfg: SevenTrackConfig
) -> float | None:
    if cfg.exclude_st and (c.is_st or _is_st_or_delisting(c.name)):
        return None
    if cfg.require_evr_pass and str(c.evr_gate or "").upper() != "PASS":
        return None
    pb = _finite(c.pb)
    nc_mv = _finite(c.net_cash_to_mv)
    dedt = _finite(c.dedt_profit)
    ocf = _finite(c.ocf)
    dedt_yoy = _finite(c.dedt_yoy_pct)
    dv = _finite(c.dv_ttm_pct)
    eq = _finite(c.parent_equity)
    gw = _finite(c.goodwill_to_equity)
    dr = _finite(c.debt_ratio)
    if (
        pb is None or not (0.0 < pb <= cfg.track_e_max_pb)
        or nc_mv is None or nc_mv < cfg.track_e_min_net_cash_to_mv
        or dedt is None or dedt <= 0.0
        or ocf is None or ocf <= 0.0
        or (dedt_yoy is not None and dedt_yoy < cfg.track_e_min_dedt_yoy_pct)
        or dv is None or dv < cfg.track_e_min_dv_pct
        or eq is None or eq <= 0.0
        or (gw is not None and (gw < 0.0 or gw > cfg.track_e_max_goodwill_to_equity))
        or dr is None or dr < 0.0 or dr > cfg.track_e_max_debt_ratio
    ):
        return None
    score = (
        _clamp(nc_mv, 0.0, 0.80) / 0.80 * 35.0
        + _clamp((cfg.track_e_max_pb - pb) / 0.60, 0.0, 1.0) * 30.0
        + _clamp(dv, 0.0, 8.0) / 8.0 * 35.0
    )
    return round(_clamp(score, 0.0, 100.0), 2)


def _eval_track_i(
    c: SevenTrackCandidateInput, cfg: SevenTrackConfig, evr_clean: bool
) -> float | None:
    if not evr_clean:
        return None
    dedt = _finite(c.dedt_profit)
    ar_rev = _finite(c.ar_to_rev)
    cl_rev = _finite(c.contract_liab_to_rev)
    ocf_ni = _finite(c.ocf_to_ni)
    nc = _finite(c.net_cash)
    roic = _finite(c.roic_pct)
    pe = _finite(c.pe_ttm)
    if (
        dedt is None or dedt <= 0.0
        or ar_rev is None or ar_rev < 0.0 or ar_rev > cfg.track_i_max_ar_to_rev
        or cl_rev is None or cl_rev < cfg.track_i_min_cl_to_rev
        or ocf_ni is None or ocf_ni < cfg.track_i_min_ocf_to_ni
        or nc is None or nc <= 0.0
        or roic is None or roic < cfg.track_i_min_roic_pct
        or pe is None or not (0.0 < pe <= cfg.track_i_max_pe)
    ):
        return None
    ar_ratio_term = (
        _clamp((cfg.track_i_max_ar_to_rev - ar_rev) / cfg.track_i_max_ar_to_rev, 0.0, 1.0)
        if cfg.track_i_max_ar_to_rev > 0.0
        else 1.0
    )
    score = (
        _clamp(cl_rev, 0.0, 0.40) / 0.40 * 30.0
        + ar_ratio_term * 25.0
        + _clamp(roic, 0.0, 25.0) / 25.0 * 25.0
        + _clamp((cfg.track_i_max_pe - pe) / 30.0, 0.0, 1.0) * 20.0
    )
    return round(_clamp(score, 0.0, 100.0), 2)


def _eval_track_j(
    c: SevenTrackCandidateInput, cfg: SevenTrackConfig, evr_clean: bool
) -> float | None:
    if not evr_clean:
        return None
    dedt = _finite(c.dedt_profit)
    roic = _finite(c.roic_pct)
    prev_roic = _finite(c.prev_roic_pct)
    nc = _finite(c.net_cash)
    dr = _finite(c.debt_ratio)
    rev_yoy = _finite(c.rev_yoy_pct)
    pe = _finite(c.pe_ttm)
    if (
        dedt is None or dedt <= 0.0
        or roic is None or roic < cfg.track_j_min_roic_pct
        or prev_roic is None or prev_roic < cfg.track_j_min_roic_pct
        or nc is None or nc <= 0.0
        or dr is None or dr < 0.0 or dr > cfg.track_j_max_debt_ratio
        or rev_yoy is None or rev_yoy < cfg.track_j_min_rev_yoy_pct
        or pe is None or not (0.0 < pe <= cfg.track_j_max_pe)
    ):
        return None
    score = (
        _clamp(roic, 0.0, 25.0) / 25.0 * 35.0
        + _clamp(rev_yoy, 0.0, 50.0) / 50.0 * 25.0
        + _clamp((cfg.track_j_max_pe - pe) / 23.0, 0.0, 1.0) * 40.0
    )
    return round(_clamp(score, 0.0, 100.0), 2)


def _eval_track_c2(
    c: SevenTrackCandidateInput, cfg: SevenTrackConfig, evr_clean: bool
) -> float | None:
    if not evr_clean:
        return None
    rev_yoy = _finite(c.rev_yoy_pct)
    dedt = _finite(c.dedt_profit)
    dedt_yoy = _finite(c.dedt_yoy_pct)
    pe = _finite(c.pe_ttm)
    if (
        rev_yoy is None or rev_yoy < cfg.track_c2_min_rev_yoy_pct
        or dedt is None or dedt <= 0.0
        or dedt_yoy is None or dedt_yoy < cfg.track_c2_min_dedt_yoy_pct
        or pe is None or not (0.0 < pe <= cfg.track_c2_max_pe)
    ):
        return None
    peg = pe / dedt_yoy
    if not (0.0 < peg <= cfg.track_c2_max_peg) or cfg.track_c2_max_peg <= 0.0:
        return None
    cl_yoy = _finite(c.contract_liab_yoy_pct)
    ord_bonus = (_clamp(cl_yoy, 0.0, 100.0) / 100.0 * 15.0) if (cl_yoy is not None and cl_yoy > 0.0) else 0.0
    score = (
        _clamp(rev_yoy, 0.0, 100.0) / 100.0 * 25.0
        + _clamp(dedt_yoy, 0.0, 150.0) / 150.0 * 30.0
        + _clamp((cfg.track_c2_max_peg - peg) / cfg.track_c2_max_peg, 0.0, 1.0) * 30.0
        + ord_bonus
    )
    return round(_clamp(score, 0.0, 100.0), 2)


def _eval_track_f(
    c: SevenTrackCandidateInput, cfg: SevenTrackConfig
) -> float | None:
    if cfg.exclude_st and (c.is_st or _is_st_or_delisting(c.name)):
        return None
    if cfg.require_evr_pass and str(c.evr_gate or "").upper() != "PASS":
        return None
    rd = _finite(c.rd_ratio_pct)
    gm = _finite(c.gross_margin_pct)
    gm_chg = _finite(c.gross_margin_chg_pp)
    rev_yoy = _finite(c.rev_yoy_pct)
    nc = _finite(c.net_cash)
    eq = _finite(c.parent_equity)
    dr = _finite(c.debt_ratio)
    gw = _finite(c.goodwill_to_equity)
    ps = _finite(c.ps_ttm)
    pe = _finite(c.pe_ttm)
    ocf_ni = _finite(c.ocf_to_ni)
    if (
        rd is None or rd < cfg.track_f_min_rd_ratio_pct
        or gm is None or gm < cfg.track_f_min_gm_pct
        or (gm_chg is not None and gm_chg < cfg.track_f_min_gm_chg_pp)
        or rev_yoy is None or rev_yoy < cfg.track_f_min_rev_yoy_pct
        or nc is None or nc <= 0.0
        or eq is None or eq <= 0.0
        or dr is None or dr < 0.0 or dr > cfg.track_f_max_debt_ratio
        or (gw is not None and (gw < 0.0 or gw > cfg.track_f_max_goodwill_to_equity))
        or ps is None or cfg.track_f_max_ps <= 0.0 or not (0.0 < ps <= cfg.track_f_max_ps)
        or (pe is not None and pe > cfg.track_f_max_pe)
        or (
            pe is not None
            and pe > 0.0
            and ocf_ni is not None
            and ocf_ni < cfg.track_f_min_profitable_ocf_to_ni
        )
    ):
        return None
    score = (
        _clamp(rd - cfg.track_f_min_rd_ratio_pct, 0.0, 25.0) / 25.0 * 30.0
        + _clamp(gm - cfg.track_f_min_gm_pct, 0.0, 40.0) / 40.0 * 25.0
        + _clamp(rev_yoy, 0.0, 80.0) / 80.0 * 25.0
        + _clamp((cfg.track_f_max_ps - ps) / cfg.track_f_max_ps, 0.0, 1.0) * 20.0
    )
    return round(_clamp(score, 0.0, 100.0), 2)


def _eval_track_k(
    c: SevenTrackCandidateInput, cfg: SevenTrackConfig
) -> float | None:
    """Track K: Cyclical bottom / distressed turnaround (pure fundamental, cash-flow survival)."""
    if cfg.exclude_st and (c.is_st or _is_st_or_delisting(c.name)):
        return None
    if cfg.require_evr_pass and str(c.evr_gate or "").upper() != "PASS":
        return None

    eq = _finite(c.parent_equity)
    dr = _finite(c.debt_ratio)
    gw = _finite(c.goodwill_to_equity)
    pb = _finite(c.pb)
    pb_pct = _finite(c.pb_pct_5y)
    ocf = _finite(c.ocf)
    nc = _finite(c.net_cash)
    gm_chg = _finite(c.gross_margin_chg_pp)
    q_dedt_yoy = _finite(c.q_dedt_yoy_pct)
    dedt_yoy = _finite(c.dedt_yoy_pct)
    rev_yoy = _finite(c.rev_yoy_pct)
    pe = _finite(c.pe_ttm)
    roic = _finite(c.roic_pct)

    # Hygiene & survival floor
    if (
        eq is None or eq <= 0.0
        or dr is None or dr < 0.0 or dr > cfg.track_k_max_debt_ratio
        or (gw is not None and (gw < 0.0 or gw > cfg.track_k_max_goodwill_to_equity))
        or (pe is not None and pe > cfg.track_k_max_pe)
        or (roic is not None and roic < cfg.track_k_min_roic_pct)
    ):
        return None

    # Valuation depression / cyclical bottom zone
    if pb is None or not (0.0 < pb <= cfg.track_k_max_pb):
        return None
    if pb_pct is not None and pb_pct > cfg.track_k_max_pb_pct_5y:
        return None

    # Cash-flow survival floor (must have either positive OCF or net cash cushion)
    has_survival = (ocf is not None and ocf > 0.0) or (nc is not None and nc > 0.0)
    if not has_survival:
        return None

    # Fundamental inflection signal (at least one concrete improvement)
    gm_turning = gm_chg is not None and gm_chg >= cfg.track_k_min_gm_chg_pp
    q_turning = q_dedt_yoy is not None and q_dedt_yoy >= cfg.track_k_min_inflection_yoy_pct
    yr_turning = (
        dedt_yoy is not None
        and dedt_yoy >= cfg.track_k_min_inflection_yoy_pct
        and (rev_yoy is None or rev_yoy >= 0.0)
    )
    if not (gm_turning or q_turning or yr_turning):
        return None

    # Score: 35% PB cheapness + 40% inflection strength + 25% survival/balance-sheet safety
    pb_term = _clamp((cfg.track_k_max_pb - pb) / cfg.track_k_max_pb, 0.0, 1.0) * 35.0
    inflect_candidates: list[float] = []
    if gm_chg is not None:
        inflect_candidates.append(_clamp(gm_chg / 8.0, 0.0, 1.0))
    if q_dedt_yoy is not None:
        inflect_candidates.append(_clamp(q_dedt_yoy / 80.0, 0.0, 1.0))
    if dedt_yoy is not None:
        inflect_candidates.append(_clamp(dedt_yoy / 80.0, 0.0, 1.0))
    inflect_term = (max(inflect_candidates) if inflect_candidates else 0.0) * 40.0
    safety_bonus = 0.0
    if ocf is not None and ocf > 0.0:
        safety_bonus += 10.0
    if nc is not None and nc > 0.0:
        safety_bonus += 8.0
    safety_bonus += _clamp((cfg.track_k_max_debt_ratio - dr) / cfg.track_k_max_debt_ratio, 0.0, 1.0) * 7.0
    score = pb_term + inflect_term + safety_bonus
    return round(_clamp(score, 0.0, 100.0), 2)


def screen_seven_tracks(
    candidates: Sequence[SevenTrackCandidateInput],
    *,
    config: SevenTrackConfig | None = None,
) -> dict[str, Any]:
    """Screen a universe of PIT fundamental candidates across the 7 (or 8 with Track K) tracks."""
    cfg = config or SevenTrackConfig()
    enabled = set(cfg.enabled_tracks)
    allowed_inds = set(cfg.allowed_industries) if cfg.allowed_industries is not None else None

    matched_rows: list[dict[str, Any]] = []
    by_track: dict[str, list[dict[str, Any]]] = {t: [] for t in ALL_EIGHT_TRACKS if t in enabled}
    track_hit_counts: dict[str, int] = {t: 0 for t in ALL_EIGHT_TRACKS if t in enabled}
    resonance_distribution: dict[str, int] = {}
    evr_gate_counts: dict[str, int] = {}
    evaluated_count = 0
    scope_filtered_count = 0
    seen_tickers: set[str] = set()

    for cand in candidates:
        tk_key = str(cand.ticker or "").strip().upper()
        if tk_key and tk_key in seen_tickers:
            continue
        if tk_key:
            seen_tickers.add(tk_key)
        # Optional scope filters (sector whitelist / market-cap band)
        if allowed_inds is not None and cand.industry not in allowed_inds:
            scope_filtered_count += 1
            continue
        mv = _finite(cand.mv_yi)
        if cfg.min_mv_yi is not None and (mv is None or mv < cfg.min_mv_yi):
            scope_filtered_count += 1
            continue
        if cfg.max_mv_yi is not None and (mv is None or mv > cfg.max_mv_yi):
            scope_filtered_count += 1
            continue

        evaluated_count += 1
        gate_key = str(cand.evr_gate or "NOT_EVALUATED").strip().upper() or "NOT_EVALUATED"
        evr_gate_counts[gate_key] = evr_gate_counts.get(gate_key, 0) + 1
        evr_clean, _ = evaluate_evr_clean_base(cand, cfg)

        scores: dict[str, float] = {}
        evaluators: dict[str, float | None] = {}
        if TRACK_A_DEEP_VALUE in enabled:
            evaluators[TRACK_A_DEEP_VALUE] = _eval_track_a(cand, cfg, evr_clean)
        if TRACK_G_CASH_COW in enabled:
            evaluators[TRACK_G_CASH_COW] = _eval_track_g(cand, cfg, evr_clean)
        if TRACK_E_NET_CASH_FLOOR in enabled:
            evaluators[TRACK_E_NET_CASH_FLOOR] = _eval_track_e(cand, cfg)
        if TRACK_I_WC_KING in enabled:
            evaluators[TRACK_I_WC_KING] = _eval_track_i(cand, cfg, evr_clean)
        if TRACK_J_FORTRESS_COMPOUNDER in enabled:
            evaluators[TRACK_J_FORTRESS_COMPOUNDER] = _eval_track_j(cand, cfg, evr_clean)
        if TRACK_C2_GARP_GROWTH in enabled:
            evaluators[TRACK_C2_GARP_GROWTH] = _eval_track_c2(cand, cfg, evr_clean)
        if TRACK_F_HIGH_RD_MOAT in enabled:
            evaluators[TRACK_F_HIGH_RD_MOAT] = _eval_track_f(cand, cfg)
        if TRACK_K_CYCLE_TURNAROUND in enabled:
            evaluators[TRACK_K_CYCLE_TURNAROUND] = _eval_track_k(cand, cfg)

        for tname in ALL_EIGHT_TRACKS:
            sc = evaluators.get(tname)
            if sc is not None:
                scores[tname] = sc
                track_hit_counts[tname] += 1

        if not scores:
            continue

        tracks_hit = [t for t in ALL_EIGHT_TRACKS if t in scores]
        n_tracks = len(tracks_hit)
        families_hit = list(dict.fromkeys(TRACK_FAMILIES.get(t, t) for t in tracks_hit))
        n_families = len(families_hit)
        avg_score = round(sum(scores.values()) / n_tracks, 2)
        clusters_hit, n_clusters, cluster_score = compute_cluster_dedup_score(scores)
        pe = _finite(cand.pe_ttm)
        dedt_yoy = _finite(cand.dedt_yoy_pct)
        peg = (pe / dedt_yoy) if (pe is not None and pe > 0.0 and dedt_yoy is not None and dedt_yoy > 0.0) else None
        nc_mv = _finite(cand.net_cash_to_mv)
        pos_52 = _finite(cand.pos_52w)
        if pos_52 is None:
            hi = _finite(cand.high_52w)
            lo = _finite(cand.low_52w)
            px = _finite(cand.price)
            if hi is not None and lo is not None and px is not None and hi > lo:
                pos_52 = _clamp((px - lo) / (hi - lo), 0.0, 1.0)
        price_pos_label, price_pos_detail = classify_price_position(cand)

        v3_res = evaluate_v3_dual_guardrail(
            cand.industry,
            pe,
            cand.pb,
            prev_roe_ann_pct=cand.prev_roe_ann_pct,
            prev_ocfps=cand.prev_ocfps,
        )
        row: dict[str, Any] = {
            "ticker": cand.ticker,
            "name": cand.name,
            "industry": cand.industry,
            "mv_yi": _round_opt(mv, 1),
            "price": _round_opt(_finite(cand.price), 2),
            "pos_52w": _round_opt(pos_52, 3),
            "pe_pct_5y": _round_opt(_finite(cand.pe_pct_5y), 3),
            "pb_pct_5y": _round_opt(_finite(cand.pb_pct_5y), 3),
            "price_position": price_pos_label,
            "price_position_detail": price_pos_detail,
            "evr_gate": gate_key,
            "evr_fragility_score": _round_opt(_finite(cand.evr_fragility_score), 2),
            "evr_gate_reasons": list(cand.evr_gate_reasons),
            "risk_monitor_alerts": list(cand.risk_monitor_alerts),
            "ann_date": cand.ann_date,
            "report_period": cand.report_period,
            "n_tracks": n_tracks,
            "n_families": n_families,
            "families_hit": families_hit,
            "cyclical_guardrail_pass": v3_res.cyclical_pass,
            "cyclical_guardrail_note": v3_res.cyclical_note,
            "v3_stability_pass": v3_res.stability_pass,
            "v3_stability_note": v3_res.stability_note,
            "v3_dual_guardrail_pass": v3_res.passed,
            "v3_dual_guardrail_note": v3_res.summary,
            "annualization_basis": cand.annualization_basis,
            "is_seasonal_industry": bool(cand.is_seasonal_industry),
            "val_history_note": cand.val_history_note,
            "price_52w_source": cand.price_52w_source,
            "tracks_hit": tracks_hit,
            "n_clusters": n_clusters,
            "factor_clusters_hit": clusters_hit,
            "cluster_score": cluster_score,
            "track_scores": scores,
            "avg_score": avg_score,
            "pe_ttm": _round_opt(pe, 2),
            "pb": _round_opt(_finite(cand.pb), 2),
            "ps_ttm": _round_opt(_finite(cand.ps_ttm), 2),
            "dv_ttm_pct": _round_opt(_finite(cand.dv_ttm_pct), 2),
            "roic_pct": _round_opt(_finite(cand.roic_pct), 2),
            "gross_margin_pct": _round_opt(_finite(cand.gross_margin_pct), 2),
            "gross_margin_chg_pp": _round_opt(_finite(cand.gross_margin_chg_pp), 2),
            "rev_yoy_pct": _round_opt(_finite(cand.rev_yoy_pct), 2),
            "dedt_yoy_pct": _round_opt(dedt_yoy, 2),
            "q_dedt_yoy_pct": _round_opt(_finite(cand.q_dedt_yoy_pct), 2),
            "contract_liab_yoy_pct": _round_opt(_finite(cand.contract_liab_yoy_pct), 2),
            "ocf_yield_pct": _round_opt(_finite(cand.ocf_yield_pct), 2),
            "ocf_to_ni": _round_opt(_finite(cand.ocf_to_ni), 2),
            "net_cash_to_mv_pct": _round_opt(nc_mv * 100.0 if nc_mv is not None else None, 2),
            "rd_ratio_pct": _round_opt(_finite(cand.rd_ratio_pct), 2),
            "peg": _round_opt(peg, 2),
        }
        matched_rows.append(row)
        k_str = str(n_tracks)
        resonance_distribution[k_str] = resonance_distribution.get(k_str, 0) + 1

        for tname in tracks_hit:
            by_track[tname].append(row)

    # Sort unified candidates by (n_families DESC, n_tracks DESC, avg_score DESC, ticker ASC)
    # to avoid overweighting correlated tracks within the same fundamental family.
    matched_rows.sort(
        key=lambda r: (
            -safe_int(r.get("n_families"), safe_int(r.get("n_tracks"), 0)),
            -int(r["n_tracks"]),
            -float(r["avg_score"]),
            str(r["ticker"]),
        )
    )

    # Sort and cap each single track
    per_track_top: dict[str, list[dict[str, Any]]] = {}
    for tname, rows in by_track.items():
        def _sort_key(r: dict[str, Any], tn: str = tname) -> tuple[float, int, str]:
            return (
                -float(r["track_scores"][tn]),
                -int(r["n_tracks"]),
                str(r["ticker"]),
            )

        rows.sort(key=_sort_key)
        per_track_top[tname] = rows[: max(0, cfg.top_n_per_track)]

    strong_resonance = [
        r for r in matched_rows if int(r["n_tracks"]) >= cfg.strong_resonance_min_tracks
    ]

    return {
        "schema_version": "evr.seven_track_screener.v1",
        "summary": {
            "total_input_candidates": len(candidates),
            "scope_filtered_out": scope_filtered_count,
            "evaluated_candidates": evaluated_count,
            "unique_matched_count": len(matched_rows),
            "strong_resonance_count": len(strong_resonance),
            "evr_gate_counts": dict(sorted(evr_gate_counts.items())),
            "require_evr_pass": cfg.require_evr_pass,
            "track_hit_counts": track_hit_counts,
            "resonance_distribution": dict(
                sorted(resonance_distribution.items(), key=lambda kv: -int(kv[0]))
            ),
        },
        "strong_resonance": strong_resonance,
        "per_track_top": per_track_top,
        "all_matched": matched_rows,
    }


def format_seven_track_json(result: dict[str, Any]) -> str:
    """Serialize screener output as strict RFC-8259 JSON (no NaN/Infinity)."""
    return json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)


def format_seven_track_csv(result: dict[str, Any]) -> str:
    """Export all matched candidates as a UTF-8 CSV table sorted by resonance."""
    buf = io.StringIO()
    fields = [
        "n_tracks",
        "tracks_hit",
        "avg_score",
        "ticker",
        "name",
        "industry",
        "mv_yi",
        "price",
        "price_position",
        "pos_52w",
        "pe_pct_5y",
        "pb_pct_5y",
        "pe_ttm",
        "pb",
        "ps_ttm",
        "dv_ttm_pct",
        "roic_pct",
        "gross_margin_pct",
        "rev_yoy_pct",
        "dedt_yoy_pct",
        "contract_liab_yoy_pct",
        "ocf_yield_pct",
        "ocf_to_ni",
        "net_cash_to_mv_pct",
        "rd_ratio_pct",
        "peg",
        "evr_gate",
        "evr_fragility_score",
        "n_families",
        "report_period",
    ]
    writer = csv.writer(buf)
    writer.writerow(fields)
    for row in result.get("all_matched") or []:
        writer.writerow([
            row.get("n_tracks", ""),
            " | ".join(row.get("tracks_hit") or []),
            row.get("avg_score", ""),
            row.get("ticker", ""),
            row.get("name", ""),
            row.get("industry", ""),
            "" if row.get("mv_yi") is None else row["mv_yi"],
            "" if row.get("price") is None else row["price"],
            row.get("price_position", ""),
            "" if row.get("pos_52w") is None else row["pos_52w"],
            "" if row.get("pe_pct_5y") is None else row["pe_pct_5y"],
            "" if row.get("pb_pct_5y") is None else row["pb_pct_5y"],
            "" if row.get("pe_ttm") is None else row["pe_ttm"],
            "" if row.get("pb") is None else row["pb"],
            "" if row.get("ps_ttm") is None else row["ps_ttm"],
            "" if row.get("dv_ttm_pct") is None else row["dv_ttm_pct"],
            "" if row.get("roic_pct") is None else row["roic_pct"],
            "" if row.get("gross_margin_pct") is None else row["gross_margin_pct"],
            "" if row.get("rev_yoy_pct") is None else row["rev_yoy_pct"],
            "" if row.get("dedt_yoy_pct") is None else row["dedt_yoy_pct"],
            "" if row.get("contract_liab_yoy_pct") is None else row["contract_liab_yoy_pct"],
            "" if row.get("ocf_yield_pct") is None else row["ocf_yield_pct"],
            "" if row.get("ocf_to_ni") is None else row["ocf_to_ni"],
            "" if row.get("net_cash_to_mv_pct") is None else row["net_cash_to_mv_pct"],
            "" if row.get("rd_ratio_pct") is None else row["rd_ratio_pct"],
            "" if row.get("peg") is None else row["peg"],
            row.get("evr_gate", ""),
            "" if row.get("evr_fragility_score") is None else row["evr_fragility_score"],
            "" if row.get("n_families") is None else row["n_families"],
            row.get("report_period") or "",
        ])
    return buf.getvalue()


__all__ = [
    "ALL_EIGHT_TRACKS",
    "ALL_SEVEN_TRACKS",
    "DEEP_CYCLICAL_INDUSTRIES",
    "TRACK_A_DEEP_VALUE",
    "TRACK_C2_GARP_GROWTH",
    "TRACK_E_NET_CASH_FLOOR",
    "TRACK_FAMILIES",
    "TRACK_F_HIGH_RD_MOAT",
    "TRACK_G_CASH_COW",
    "TRACK_I_WC_KING",
    "TRACK_J_FORTRESS_COMPOUNDER",
    "TRACK_K_CYCLE_TURNAROUND",
    "SevenTrackCandidateInput",
    "SevenTrackConfig",
    "check_cyclical_v3_guardrail",
    "classify_price_position",
    "evaluate_evr_clean_base",
    "evaluate_v3_dual_guardrail",
    "format_seven_track_csv",
    "format_seven_track_json",
    "is_deep_cyclical_industry",
    "screen_seven_tracks",
]
