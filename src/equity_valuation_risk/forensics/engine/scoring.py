"""Core scoring engine for Fundamental Forensics v2.0.

Key upgrades over v1:
- Fixes the fatal reverse-threshold bug where `low=1.0, high=0.4` triggered `high <= low -> 0.0`.
- Uses explicit `(safe_threshold, danger_threshold)` semantics and honors `PointSignal.weight`.
- Replaces naive OCF/NI ratio with a 4-quadrant matrix preventing double-negative false health.
- Adds materiality guards on AR/Inventory YoY scissors to eliminate tiny-base false alarms.
- Uses tail-risk-aware dimension aggregation (55% weighted mean + 45% top-2 tail mean) so acute
  solvency/cash-burn crises are not diluted by unrelated zero-risk signals.
- Routes thresholds and active dimensions by sector profile (`STANDARD`, `FINANCIAL`, `CONTRACT_HEAVY`).
- v10: Adds specialized financial-sector forensics (`BANK`, `BROKER`, `INSURER`) with
  `FINANCIAL_SPECIALIZED` scope and fallback to `FINANCIAL_LIMITED` when specialized fields are absent.
- Re-normalizes dimension weights when optional external signals (pledge/insider/hype) are absent.
"""

from __future__ import annotations

import math

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple


SPECIALIZED_FINANCIAL_POINTS = frozenset({
    "bank_impairment_ppop_risk",
    "bank_interbank_reliance_risk",
    "bank_capital_buffer_risk",
    "bank_ldr_or_nii_risk",
    "broker_prop_trading_risk",
    "broker_leverage_risk",
    "insurer_equity_buffer_risk",
})


def clamp(value: float, lo: float = 0.0, hi: float = 100.0) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value != value:
        return lo
    if value == float("inf"):
        return hi
    if value == float("-inf"):
        return lo
    return max(lo, min(hi, float(value)))


@dataclass
class PointSignal:
    """Monotonic point-anomaly scorer supporting both ascending and descending risk directions."""

    name: str
    value: float
    safe_threshold: float
    danger_threshold: float
    weight: float = 1.0
    dimension: str = "FQ"

    @property
    def higher_is_riskier(self) -> bool:
        return self.danger_threshold > self.safe_threshold

    def score(self) -> float:
        span = self.danger_threshold - self.safe_threshold
        if abs(span) < 1e-12:
            return 0.0
        raw = (self.value - self.safe_threshold) / span
        return clamp(raw * 100.0, 0.0, 100.0)

    @classmethod
    def from_legacy(
        cls,
        name: str,
        value: float,
        higher_is_riskier: bool,
        low: float,
        high: float,
        weight: float = 1.0,
        dimension: str = "FQ",
    ) -> "PointSignal":
        """Backward-compatible constructor matching v1 signature without the reverse-threshold bug."""
        safe_t = low
        danger_t = high
        if higher_is_riskier and danger_t < safe_t:
            safe_t, danger_t = danger_t, safe_t
        elif (not higher_is_riskier) and danger_t > safe_t:
            safe_t, danger_t = danger_t, safe_t
        return cls(
            name=name,
            value=value,
            safe_threshold=safe_t,
            danger_threshold=danger_t,
            weight=weight,
            dimension=dimension,
        )


def classify_sector_profile(industry_name: str = "", company_name: str = "") -> str:
    """Route company into STANDARD, FINANCIAL, CONTRACT_HEAVY, DEFENSE_SEASONAL, or AIRLINE_LEASE profile."""
    ind = str(industry_name or "")
    cname = str(company_name or "")
    text = f"{ind} {cname}"
    financial_kw = (
        "银行", "保险", "证券", "券商", "多元金融", "信托", "期货", "金融-银行", "金融-非银",
    )
    if any(k in text for k in financial_kw):
        return "FINANCIAL"

    defense_kw = (
        "航空装备", "航天装备", "国防军工", "国防与装备", "船舶与海洋装备", "船舶制造",
        "军工", "防务", "中航", "航天", "航发", "兵装", "兵器",
    )
    if any(k in text for k in defense_kw):
        return "DEFENSE_SEASONAL"

    # IFRS-16 aircraft lease-heavy commercial airlines (exclude airports & aerospace defense)
    if ("航空" in ind or "民航" in ind or cname.endswith("航空") or "国航" in cname or "东航" in cname or "南航" in cname) and (
        "机场" not in cname and "航空装备" not in ind
    ):
        return "AIRLINE_LEASE"

    contract_kw = ("房地产", "地产", "建筑", "基建", "装饰", "园林", "工程承包")
    if any(k in text for k in contract_kw):
        return "CONTRACT_HEAVY"

    return "STANDARD"


def classify_financial_subtype(
    industry_name: str = "",
    company_name: str = "",
    fs_type: str = "",
    provider: str = "",
) -> Optional[str]:
    """Classify a financial institution into BANK, BROKER, INSURER, or generic FINANCIAL.

    Returns None when the entity does not appear to be a financial institution.
    """
    ft = str(fs_type or "").strip().lower()
    if ft == "bank":
        return "BANK"
    if ft == "securities":
        return "BROKER"
    if ft == "insurance":
        return "INSURER"
    if ft == "other_financial":
        return "FINANCIAL"

    ind = str(industry_name or "")
    cname = str(company_name or "")
    # Strip "非银行" first so "金融-非银行金融-证券/保险" does not falsely match "银行".
    text_clean = f"{ind} {cname}".replace("非银行", "")

    if "银行" in text_clean:
        return "BANK"
    if any(k in text_clean for k in ("证券", "券商")):
        return "BROKER"
    if any(k in text_clean for k in ("保险", "人寿", "财险", "再保", "太保", "中国平安")):
        return "INSURER"

    prov = str(provider or "").strip().lower()
    if "ctype_3" in prov or "datacenter_bank" in prov:
        return "BANK"
    if "ctype_1" in prov or "datacenter_broker" in prov:
        return "BROKER"
    if "ctype_2" in prov or "datacenter_insurer" in prov:
        return "INSURER"

    if classify_sector_profile(ind, cname) == "FINANCIAL":
        return "FINANCIAL"
    return None


def score_ocf_ni_quadrant(
    ocf: Optional[float] = None,
    net_income: Optional[float] = None,
    ocf_to_net_income: Optional[float] = None,
) -> Optional[float]:
    """Four-quadrant OCF vs Net Income risk scorer.

    Avoids the classic A-share double-negative trap where `OCF < 0` and `NI < 0`
    produces a positive ratio `OCF / NI > 1.0` that looks superficially healthy.
    """
    if ocf is not None and net_income is not None:
        if net_income > 0:
            if ocf <= 0:
                return 100.0
            ratio = ocf / net_income
            return PointSignal("ocf_ni_risk", ratio, safe_threshold=1.0, danger_threshold=0.4).score()
        # net_income <= 0
        if ocf <= 0:
            return 95.0 if abs(ocf) < abs(net_income) * 0.5 else 100.0
        # Accounting loss but positive operating cash flow (e.g. heavy depreciation / impairment)
        return 45.0

    if ocf_to_net_income is not None:
        return PointSignal("ocf_ni_risk", float(ocf_to_net_income), safe_threshold=1.0, danger_threshold=0.4).score()

    return None


def score_cash_debt_paradox(
    cash_to_assets_pct: Optional[float],
    interest_debt_to_assets_pct: Optional[float],
    interest_yield_spread_pct: Optional[float] = None,
) -> Optional[float]:
    """Detect A-share '存贷双高' (simultaneous high cash & high interest-bearing debt)."""
    if cash_to_assets_pct is None or interest_debt_to_assets_pct is None:
        return None
    if cash_to_assets_pct < 18.0 or interest_debt_to_assets_pct < 22.0:
        return 0.0

    cash_intensity = clamp((cash_to_assets_pct - 18.0) / (36.0 - 18.0) * 100.0)
    debt_intensity = clamp((interest_debt_to_assets_pct - 22.0) / (45.0 - 22.0) * 100.0)
    base = min(cash_intensity, debt_intensity) * 0.75 + (cash_intensity + debt_intensity) * 0.125

    spread_bonus = 0.0
    spread_mult = 1.0
    if interest_yield_spread_pct is not None:
        if interest_yield_spread_pct > 2.0:
            spread_bonus = clamp((interest_yield_spread_pct - 2.0) / 3.5 * 25.0, 0.0, 25.0)
        elif interest_yield_spread_pct <= 0.5:
            # Cash deposit yield >= or near debt cost -> low-rate trade-finance / treasury arbitrage, not fake-cash fraud
            spread_mult = 0.35

    return round(clamp(base * spread_mult + spread_bonus), 2)


def _num(signals: Dict[str, Any], key: str) -> Optional[float]:
    v = signals.get(key)
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _tail_weighted_subscore(items: List[Tuple[float, float]]) -> Optional[float]:
    """Blend weighted mean (55%) with top-2 tail mean (45%) to preserve acute red-flag sensitivity."""
    if not items:
        return None
    total_w = sum(w for _, w in items)
    if total_w <= 0:
        return None
    w_mean = sum(s * w for s, w in items) / total_w
    if len(items) == 1:
        return clamp(w_mean)
    top2 = sorted((s for s, _ in items), reverse=True)[:2]
    tail_mean = sum(top2) / len(top2)
    return clamp(0.55 * w_mean + 0.45 * tail_mean)


def compute_point_scores(
    payload: Dict[str, Any],
) -> Tuple[Dict[str, float], Dict[str, float], Dict[str, str], str]:
    """Compute all active point scores, their weights, dimension mappings, and sector profile."""
    s = payload.get("signals", {}) or {}
    profile = payload.get("sector_profile") or classify_sector_profile(
        payload.get("industry_name", ""), payload.get("name", "")
    )
    profile = str(profile).upper()
    if profile not in ("STANDARD", "FINANCIAL", "CONTRACT_HEAVY", "DEFENSE_SEASONAL", "AIRLINE_LEASE"):
        profile = "STANDARD"

    points: Dict[str, float] = {}
    weights: Dict[str, float] = {}
    dims: Dict[str, str] = {}

    def _add_signal(
        name: str,
        val: Optional[float],
        safe_t: float,
        danger_t: float,
        weight: float,
        dim: str,
    ) -> None:
        if val is None:
            return
        ps = PointSignal(name, val, safe_t, danger_t, weight=weight, dimension=dim)
        points[name] = round(ps.score(), 2)
        weights[name] = weight
        dims[name] = dim

    if profile == "FINANCIAL":
        fin_subtype = (
            str(payload.get("financial_subtype") or "").strip().upper()
            or classify_financial_subtype(
                payload.get("industry_name", ""),
                payload.get("name", ""),
                fs_type=payload.get("fs_type", ""),
                provider=payload.get("data_source", ""),
            )
            or "FINANCIAL"
        )

        ni_ltm = _num(s, "net_income_ltm")
        if ni_ltm is not None:
            points["financial_loss_risk"] = 80.0 if ni_ltm <= 0 else 0.0
            weights["financial_loss_risk"] = 1.2
            dims["financial_loss_risk"] = "FQ"
        rev_yoy_fin = _num(s, "revenue_growth_yoy_pct")
        if rev_yoy_fin is not None:
            _add_signal("financial_rev_drop_risk", -rev_yoy_fin, 10.0, 35.0, 0.9, "FQ")
        ni_yoy_fin = _num(s, "net_income_growth_yoy_pct")
        if ni_yoy_fin is not None:
            _add_signal("financial_profit_drop_risk", -ni_yoy_fin, 25.0, 65.0, 1.0, "FQ")
        _add_signal("goodwill_risk", _num(s, "goodwill_to_equity_pct"), 15.0, 45.0, 0.9, "BS")
        _add_signal("other_rece_risk", _num(s, "other_receivables_to_assets_pct"), 3.0, 12.0, 0.8, "BS")

        if fin_subtype == "BANK":
            # Credit impairment / PPOP: >45% warning, >65% high, >=75% max
            _add_signal(
                "bank_impairment_ppop_risk",
                _num(s, "bank_impairment_to_ppop_pct"),
                45.0,
                75.0,
                1.3,
                "FQ",
            )
            # Interbank liabilities / total liabilities: >30% elevated wholesale reliance
            _add_signal(
                "bank_interbank_reliance_risk",
                _num(s, "bank_interbank_liab_pct"),
                30.0,
                50.0,
                1.0,
                "BS",
            )
            # Parent equity / total assets: <6.5% thin capital buffer
            _add_signal(
                "bank_capital_buffer_risk",
                _num(s, "equity_to_assets_pct"),
                6.5,
                4.0,
                1.1,
                "BS",
            )
            # Loan-to-deposit ratio > 95% OR net interest income YoY < -5%
            ldr_val = _num(s, "bank_loan_to_deposit_pct")
            nii_yoy_val = _num(s, "bank_nii_growth_yoy_pct")
            ldr_nii_scores: List[float] = []
            if ldr_val is not None:
                ldr_nii_scores.append(PointSignal("bank_ldr", ldr_val, 95.0, 120.0).score())
            if nii_yoy_val is not None:
                ldr_nii_scores.append(PointSignal("bank_nii", -nii_yoy_val, 5.0, 20.0).score())
            if ldr_nii_scores:
                points["bank_ldr_or_nii_risk"] = round(max(ldr_nii_scores), 2)
                weights["bank_ldr_or_nii_risk"] = 1.0
                dims["bank_ldr_or_nii_risk"] = "FQ"
        elif fin_subtype == "BROKER":
            # Trading & financial investment assets / equity > 3.5x
            _add_signal(
                "broker_prop_trading_risk",
                _num(s, "broker_prop_to_equity"),
                3.5,
                6.0,
                1.1,
                "BS",
            )
            # Adjusted leverage (excluding client deposits) > 5.0x
            _add_signal(
                "broker_leverage_risk",
                _num(s, "broker_adjusted_leverage"),
                5.0,
                8.0,
                1.1,
                "BS",
            )
        elif fin_subtype == "INSURER":
            # Parent equity / total assets < 5.0%
            _add_signal(
                "insurer_equity_buffer_risk",
                _num(s, "equity_to_assets_pct"),
                5.0,
                2.5,
                1.2,
                "BS",
            )
    else:
        is_contract = profile == "CONTRACT_HEAVY"
        is_defense = profile == "DEFENSE_SEASONAL"
        is_airline = profile == "AIRLINE_LEASE"

        # Strict 4-part Growth Expansion Stocking Cushion (v2.4):
        # Prevents false REDUCE on hyper-growth, cash-generative, low-goodwill leaders stocking up for orders
        # (e.g. AI PCB / server / semi-equip), while never shielding cash-burning or leveraged roll-ups.
        rev_yoy = _num(s, "revenue_growth_yoy_pct")
        ocf_ltm_v = _num(s, "ocf_ltm")
        ni_ltm_v = _num(s, "net_income_ltm")
        ocf_ni_v = _num(s, "ocf_to_net_income")
        gw_eq_v = _num(s, "goodwill_to_equity_pct")
        debt_v = _num(s, "debt_to_assets_pct")
        is_healthy_hypergrowth = (
            profile == "STANDARD"
            and rev_yoy is not None and rev_yoy >= 25.0
            and ocf_ltm_v is not None and ocf_ltm_v > 0
            and ni_ltm_v is not None and ni_ltm_v > 0
            and ocf_ni_v is not None and ocf_ni_v >= 0.50
            and (gw_eq_v is None or gw_eq_v < 25.0)
            and (debt_v is None or debt_v < 68.0)
        )

        ar_pct = _num(s, "receivables_to_revenue_pct")
        if is_defense:
            ar_safe, ar_danger = (35.0, 90.0)
            inv_safe, inv_danger = (20.0, 60.0)
            ar_sc_safe, ar_sc_danger = (10.0, 45.0)
            inv_sc_safe, inv_sc_danger = (10.0, 45.0)
        elif is_contract:
            ar_safe, ar_danger = (25.0, 75.0)
            inv_safe, inv_danger = (15.0, 50.0)
            ar_sc_safe, ar_sc_danger = (10.0, 45.0)
            inv_sc_safe, inv_sc_danger = (10.0, 45.0)
        elif is_healthy_hypergrowth:
            ar_safe, ar_danger = (20.0, 55.0)
            inv_safe, inv_danger = (25.0, 95.0)
            ar_sc_safe, ar_sc_danger = (18.0, 65.0)
            inv_sc_safe, inv_sc_danger = (20.0, 80.0)
        else:
            ar_safe, ar_danger = (15.0, 45.0)
            inv_safe, inv_danger = (10.0, 40.0)
            ar_sc_safe, ar_sc_danger = (10.0, 45.0)
            inv_sc_safe, inv_sc_danger = (10.0, 45.0)

        # --- FQ: Financial / Earnings Quality ---
        _add_signal("receivables_risk", ar_pct, ar_safe, ar_danger, 1.0, "FQ")

        # Materiality guard: AR scissors only matter when receivables >= 5% of revenue (or ar_pct unknown)
        ar_scissors = _num(s, "ar_rev_scissors_pct")
        if ar_scissors is not None:
            if ar_pct is not None and ar_pct < 5.0:
                points["ar_rev_scissors_risk"] = 0.0
                weights["ar_rev_scissors_risk"] = 0.9
                dims["ar_rev_scissors_risk"] = "FQ"
            else:
                _add_signal("ar_rev_scissors_risk", ar_scissors, ar_sc_safe, ar_sc_danger, 0.9, "FQ")

        ocf_score = score_ocf_ni_quadrant(
            ocf=_num(s, "ocf_ltm"),
            net_income=_num(s, "net_income_ltm"),
            ocf_to_net_income=_num(s, "ocf_to_net_income"),
        )
        if ocf_score is not None:
            points["ocf_ni_risk"] = round(ocf_score, 2)
            weights["ocf_ni_risk"] = 1.3
            dims["ocf_ni_risk"] = "FQ"

        _add_signal("sloan_accrual_risk", _num(s, "sloan_accrual_ratio_pct"), 3.0, 12.0, 0.9, "FQ")

        inv_to_assets = _num(s, "inventory_to_assets_pct")
        inv_yoy = _num(s, "inventory_growth_yoy_pct")
        if inv_yoy is not None:
            if inv_to_assets is not None and inv_to_assets < 3.0:
                points["inventory_risk"] = 0.0
                weights["inventory_risk"] = 0.7
                dims["inventory_risk"] = "FQ"
            else:
                _add_signal("inventory_risk", inv_yoy, inv_safe, inv_danger, 0.7, "FQ")

        inv_scissors = _num(s, "inv_rev_scissors_pct")
        if inv_scissors is not None:
            if inv_to_assets is not None and inv_to_assets < 5.0:
                points["inv_rev_scissors_risk"] = 0.0
                weights["inv_rev_scissors_risk"] = 0.8
                dims["inv_rev_scissors_risk"] = "FQ"
            else:
                _add_signal("inv_rev_scissors_risk", inv_scissors, inv_sc_safe, inv_sc_danger, 0.8, "FQ")

        # --- BS: Balance Sheet & Cash Authenticity ---
        _add_signal("goodwill_risk", _num(s, "goodwill_to_equity_pct"), 20.0, 60.0, 0.9, "BS")
        _add_signal("other_rece_risk", _num(s, "other_receivables_to_assets_pct"), 3.0, 15.0, 1.0, "BS")
        if is_defense:
            csd_safe, csd_danger, csd_w = (0.9, 0.12, 0.85)
            debt_safe, debt_danger = (65.0, 88.0)
        elif is_airline:
            # IFRS-16 operating aircraft leases structurally elevate balance-sheet debt/assets & 1Y lease liab
            csd_safe, csd_danger, csd_w = (0.85, 0.15, 0.95)
            debt_safe, debt_danger = (72.0, 95.0)
        elif is_contract:
            csd_safe, csd_danger, csd_w = (1.3, 0.45, 1.3)
            debt_safe, debt_danger = (65.0, 88.0)
        elif is_healthy_hypergrowth:
            csd_safe, csd_danger, csd_w = (1.2, 0.35, 0.85)
            debt_safe, debt_danger = (58.0, 82.0)
        else:
            csd_safe, csd_danger, csd_w = (1.5, 0.5, 1.1)
            debt_safe, debt_danger = (55.0, 80.0)
        _add_signal("cash_short_debt_risk", _num(s, "cash_to_short_debt"), csd_safe, csd_danger, csd_w, "BS")
        _add_signal("debt_assets_risk", _num(s, "debt_to_assets_pct"), debt_safe, debt_danger, 0.8, "BS")

        cdp = score_cash_debt_paradox(
            _num(s, "cash_to_assets_pct"),
            _num(s, "interest_debt_to_assets_pct"),
            _num(s, "interest_yield_spread_pct"),
        )
        if cdp is not None:
            points["cash_debt_paradox_risk"] = cdp
            weights["cash_debt_paradox_risk"] = 1.2
            dims["cash_debt_paradox_risk"] = "BS"

    # --- Optional External / Governance / Narrative Signals (shared across all profiles) ---
    _add_signal("pledge_risk", _num(s, "equity_pledge_ratio_pct"), 5.0, 35.0, 1.0, "GV")
    _add_signal("insider_risk", _num(s, "insider_net_sell_intensity"), 0.1, 0.8, 0.8, "GV")
    _add_signal("hype_gap_risk", _num(s, "hype_fundamental_gap"), 20.0, 80.0, 0.7, "NG")
    _add_signal("st_risk", _num(s, "st_delist_risk_score"), 15.0, 75.0, 1.1, "EX")

    return points, weights, dims, profile


def band(score: float) -> str:
    if score < 25:
        return "Low"
    if score < 50:
        return "Moderate"
    if score < 70:
        return "Elevated"
    if score < 85:
        return "High"
    return "Critical"


def compute_fragility_score(payload: Dict[str, Any]) -> Tuple[Dict[str, float], float, Dict[str, Any]]:
    """Compute v2 fragility score, dimension subscores, combo triggers, and audit details."""
    from .combos import compute_combo_score

    points, weights, dims, profile = compute_point_scores(payload)
    fin_subtype: Optional[str] = None
    if profile == "FINANCIAL":
        fin_subtype = (
            str(payload.get("financial_subtype") or "").strip().upper()
            or classify_financial_subtype(
                payload.get("industry_name", ""),
                payload.get("name", ""),
                fs_type=payload.get("fs_type", ""),
                provider=payload.get("data_source", ""),
            )
            or "FINANCIAL"
        )
    has_specialized_financial = (profile == "FINANCIAL") and any(
        k in SPECIALIZED_FINANCIAL_POINTS for k in points
    )
    if profile == "FINANCIAL":
        forensics_scope = "FINANCIAL_SPECIALIZED" if has_specialized_financial else "FINANCIAL_LIMITED"
    else:
        forensics_scope = "FULL_INDUSTRIAL"

    from equity_valuation_risk.common.numerics import finite_float as _ff
    _raw_mit = _ff((payload.get("mitigants") or {}).get("credit"), 0.0)
    mitigants_credit = max(0.0, min(25.0, _raw_mit if _raw_mit is not None else 0.0))
    combo_score, combos = compute_combo_score(points, weights, hedge_offset=mitigants_credit * 0.5)

    dim_buckets: Dict[str, List[Tuple[float, float]]] = {
        "FQ": [],
        "BS": [],
        "GV": [],
        "TR": [],
        "NG": [],
        "EX": [],
    }
    for name, sc in points.items():
        d = dims[name]
        dim_buckets[d].append((sc, weights[name]))

    if "ocf_ni_risk" in points and profile != "FINANCIAL":
        dim_buckets["BS"].append((points["ocf_ni_risk"], 0.6))
    if "st_risk" in points and (dim_buckets["GV"] or points["st_risk"] >= 50):
        dim_buckets["GV"].append((points["st_risk"], 0.9))
    if "hype_gap_risk" in points:
        dim_buckets["TR"].append((points["hype_gap_risk"], 0.6))
    if "insider_risk" in points:
        dim_buckets["TR"].append((points["insider_risk"], 0.4))

    subscores: Dict[str, Optional[float]] = {
        k: (round(v, 2) if (v := _tail_weighted_subscore(items)) is not None else None)
        for k, items in dim_buckets.items()
    }

    dim_weights = {
        "FQ": 0.35,
        "BS": 0.30,
        "GV": 0.15,
        "EX": 0.10,
        "TR": 0.05,
        "NG": 0.05,
    }
    if has_specialized_financial:
        dim_weights = {
            "FQ": 0.40,
            "BS": 0.35,
            "GV": 0.10,
            "EX": 0.07,
            "TR": 0.04,
            "NG": 0.04,
        }
    elif profile == "FINANCIAL":
        dim_weights = {
            "FQ": 0.30,
            "BS": 0.25,
            "GV": 0.20,
            "EX": 0.15,
            "TR": 0.05,
            "NG": 0.05,
        }

    active_dim_weights = {k: w for k, w in dim_weights.items() if subscores[k] is not None}
    missing_dims = [k for k in dim_weights if subscores[k] is None]
    total_active_w = sum(active_dim_weights.values())

    weighted: float = 0.0
    if total_active_w > 0:
        for k, w in active_dim_weights.items():
            sub_val = subscores[k]
            if sub_val is not None:
                weighted += float(sub_val) * (w / total_active_w)

    chain_amplifier = max(0.0, combo_score - 45.0) * 0.18 + len(combos) * 4.0

    severe_floor = 0.0
    if points.get("st_risk", 0.0) >= 80.0:
        severe_floor = max(75.0, severe_floor)
    if len(combos) >= 2:
        severe_floor = max(72.0, severe_floor)
    # Acute imminent debt-default floor (e.g. Tianqi Lithium 2019-2021H1, China Eastern extreme crunch):
    # cash/short_debt < 0.25 AND debt/assets >= 78% AND losing money / OCF stress (non-defense, non-financial)
    raw_sig = payload.get("signals") or {}
    raw_csd = _num(raw_sig, "cash_to_short_debt")
    raw_debt = _num(raw_sig, "debt_to_assets_pct")
    if profile == "AIRLINE_LEASE":
        if (
            raw_csd is not None and raw_csd < 0.15
            and raw_debt is not None and raw_debt >= 92.0
            and points.get("ocf_ni_risk", 0.0) >= 45.0
        ):
            severe_floor = max(70.0, severe_floor)
    elif profile not in ("FINANCIAL", "DEFENSE_SEASONAL"):
        raw_ni = _num(raw_sig, "net_income_ltm")
        raw_ocf = _num(raw_sig, "ocf_ltm")
        if (
            raw_csd is not None and raw_csd < 0.25
            and raw_debt is not None and raw_debt >= 78.0
            and points.get("ocf_ni_risk", 0.0) >= 45.0
        ):
            severe_floor = max(70.0, severe_floor)
        # Extreme balance-sheet insolvency guard (v2.6): debt >= 90% + net loss
        if raw_debt is not None and raw_debt >= 90.0 and raw_ni is not None and raw_ni < 0:
            if raw_ocf is not None and raw_ocf < 0 and raw_csd is not None and raw_csd < 0.50:
                severe_floor = max(70.0, severe_floor)
            else:
                severe_floor = max(56.0, severe_floor)

    _raw_unc = _ff((payload.get("data_quality") or {}).get("uncertainty_penalty"), 0.0)
    uncertainty_penalty = max(0.0, _raw_unc if _raw_unc is not None else 0.0)
    fragility = clamp(max(weighted + chain_amplifier - mitigants_credit + uncertainty_penalty, severe_floor))

    dq = payload.get("data_quality") or {}
    from equity_valuation_risk.common.numerics import finite_float as _ff_mr

    _mr = _ff_mr(dq.get("missing_ratio")) if "missing_ratio" in dq else None
    if _mr is not None:
        missing_ratio = clamp(_mr, 0.0, 1.0)
    else:
        expected_core = 5 if has_specialized_financial else (3 if profile == "FINANCIAL" else 8)
        present_core = sum(1 for k in points if dims[k] in ("FQ", "BS", "EX"))
        missing_ratio = round(max(0.0, 1.0 - min(present_core, expected_core) / expected_core), 3)

    confidence = round(clamp(1.0 - missing_ratio * 0.85, 0.15, 0.98), 2)

    details: Dict[str, Any] = {
        "sector_profile": profile,
        "forensics_scope": forensics_scope,
        "point_scores": points,
        "point_weights": weights,
        "combo_score": round(combo_score, 2),
        "combo_triggers": combos,
        "subscores": subscores,
        "missing_dimensions": missing_dims,
        "weighted_base": round(weighted, 2),
        "chain_amplifier": round(chain_amplifier, 2),
        "confidence": confidence,
        "missing_ratio": missing_ratio,
    }
    if fin_subtype is not None:
        details["financial_subtype"] = fin_subtype
    return points, round(fragility, 2), details
