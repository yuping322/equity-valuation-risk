#!/usr/bin/env python3
"""
Deterministic Valuation Data Builder (v2).
Transforms raw Lixinger or AkShare bundles into a schema-validated valuation input JSON:
- Exact LTM (trailing twelve months) calculation from annual + quarterly statements
- Balance sheet EV-to-Equity bridge extraction (parent equity, cash, debt + current portion of LT debt, lease, minority, associates)
- Smart 3-5Y historical baseline derivation with turnaround/cyclical mean-reversion guards
- Industry-aware Beta & leverage-adjusted credit spread for WACC (`cost_of_capital`)
- Automatic financials routing & Residual Income + P/B `industry_model` construction
- Flat scenario overrides compatible with `core/engine.py:calc_scenarios`
- Longitudinal 5Y historical valuation percentiles & peer comps assembly
"""

from __future__ import annotations

from equity_valuation_risk.common.numerics import shanghai_today_iso
import math
import statistics
from typing import Any, Dict, List, Optional, Tuple

from equity_valuation_risk.common.numerics import finite_float, first_finite, safe_float

from .akshare_adapter import AkShareAdapter
from .eastmoney_global_adapter import EastMoneyGlobalAdapter
from .lixinger_adapter import LixingerAdapter

SCALE = 1e6  # Convert raw CNY/HKD/USD to millions (unit_scale = "millions")


def _nested_get(d: Dict[str, Any], dotted_key: str) -> Optional[float]:
    """Read either flat key or nested dotted key (e.g. 'q.ps.oi.t' -> d['q']['ps']['oi']['t'])."""
    from equity_valuation_risk.common.numerics import finite_float

    if dotted_key in d and d[dotted_key] is not None:
        return finite_float(d[dotted_key])
    cur: Any = d
    for part in dotted_key.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return finite_float(cur)


def _normalize_fs_row(row: Dict[str, Any], provider: str) -> Dict[str, Any]:
    """Map provider-specific financial statement fields into canonical keys (in raw currency units)."""
    dt = str(row.get("date", ""))[:10]
    if provider in ("akshare", "eastmoney_global"):
        debt_parts = [
            row.get("short_term_debt"),
            row.get("noncurrent_liab_1year"),
            row.get("long_term_debt"),
            row.get("bonds_payable"),
        ]
        debt_vals = [v for v in (finite_float(x) for x in debt_parts) if v is not None]
        debt_sum = sum(debt_vals) if debt_vals else None
        return {
            "date": dt,
            "revenue": row.get("revenue"),
            "cost_of_revenue": row.get("cost_of_revenue"),
            "ebit": row.get("ebit"),
            "net_income": row.get("net_income"),
            "income_tax": row.get("income_tax"),
            "cash": row.get("cash"),
            "debt": debt_sum,
            "lease_liabilities": row.get("lease_liabilities"),
            "minority_interest": row.get("minority_interest"),
            "book_value": row.get("book_value"),
            "receivables": row.get("receivables"),
            "inventory": row.get("inventory"),
            "payables": row.get("payables"),
            "goodwill": row.get("goodwill"),
            "associate_investments": row.get("associate_investments"),
            "operating_cash_flow": row.get("operating_cash_flow"),
            "capex": abs(_cx) if (_cx := finite_float(row.get("capex"))) is not None else None,
            "da": row.get("da"),
        }

    # Lixinger canonical mapping
    _debt_parts = [
        _nested_get(row, "q.bs.st_b.t"),
        _nested_get(row, "q.bs.ncl_w1y.t"),
        _nested_get(row, "q.bs.lt_b.t"),
        _nested_get(row, "q.bs.bp.t"),
    ]
    _present_debt = [v for v in (finite_float(x) for x in _debt_parts) if v is not None]
    debt_total: Optional[float] = sum(_present_debt) if _present_debt else None
    capex_raw = finite_float(_nested_get(row, "q.cfs.cpfa_ia_and_ol_ta.t"))
    return {
        "date": dt,
        "revenue": _nested_get(row, "q.ps.oi.t"),
        "cost_of_revenue": _nested_get(row, "q.ps.oc.t"),
        "ebit": _nested_get(row, "q.ps.op.t"),
        "net_income": first_finite(_nested_get(row, "q.ps.npatoshopc.t"), _nested_get(row, "q.ps.np.t")),
        "income_tax": first_finite(_nested_get(row, "q.ps.ite.t"), _nested_get(row, "q.ps.it.t")),
        "cash": _nested_get(row, "q.bs.c_and_ce.t"),
        "debt": debt_total if debt_total is not None else None,
        "lease_liabilities": _nested_get(row, "q.bs.ll.t") or 0.0,
        "minority_interest": _nested_get(row, "q.bs.mi.t") or 0.0,
        "book_value": first_finite(_nested_get(row, "q.bs.teatoshopc.t"), _nested_get(row, "q.bs.te.t")),
        "receivables": _nested_get(row, "q.bs.ar.t"),
        "inventory": _nested_get(row, "q.bs.inv.t"),
        "payables": _nested_get(row, "q.bs.ap.t"),
        "goodwill": _nested_get(row, "q.bs.gw.t") or 0.0,
        "associate_investments": _nested_get(row, "q.bs.lt_ei.t") or 0.0,
        "operating_cash_flow": _nested_get(row, "q.cfs.ncffoa.t"),
        "capex": abs(capex_raw) if capex_raw is not None else None,
        "da": _nested_get(row, "q.cfs.da.t"),
    }


def compute_ltm_flow(
    rows: List[Dict[str, Any]],
    field: str,
    fiscal_year_end_month: int = 12,
) -> Tuple[Optional[float], str]:
    """
    Compute exact LTM for a cumulative flow statement metric (revenue, EBIT, net_income, OCF, Capex, D&A).
    Formula: If latest report is Q1/Q2/Q3 of year Y, LTM = Y_Qk + (Y-1)_Q4 - (Y-1)_Qk.
    If latest report is Q4 (fiscal year-end), LTM = Y_Q4.
    """
    from equity_valuation_risk.common.numerics import parse_iso_date

    valid: List[Tuple[str, Any, float]] = []
    for r in rows:
        raw_dt = str(r.get("date") or "")[:10]
        d_obj = parse_iso_date(raw_dt)
        fv = finite_float(r.get(field))
        if d_obj is not None and fv is not None:
            valid.append((raw_dt, d_obj, fv))
    if not valid:
        return None, "MISSING"
    valid.sort(key=lambda item: item[0])
    dt, d_cur, latest_val = valid[-1]
    mmdd = dt[5:10]
    yr = d_cur.year

    if mmdd == "12-31" and fiscal_year_end_month == 12:
        return latest_val, f"FY{yr}"
    if fiscal_year_end_month != 12 and d_cur.month == fiscal_year_end_month:
        return latest_val, f"FY{yr}"

    # Detect non-Dec-31 annual series (consecutive ~365d spacing, e.g. Sep/May FYE)
    if len(valid) >= 2:
        gap_days = (d_cur - valid[-2][1]).days
        if 345 <= gap_days <= 385:
            return latest_val, f"FY{yr}"

    by_date = {item_dt: item_val for item_dt, _, item_val in valid}
    if fiscal_year_end_month == 12:
        prev_fy = by_date.get(f"{yr - 1}-12-31")
        prev_same_q = by_date.get(f"{yr - 1}-{mmdd}")
        if prev_fy is not None and prev_same_q is not None:
            return latest_val + prev_fy - prev_same_q, f"LTM ({dt})"
        annuals = [item for item in valid if item[0].endswith("-12-31")]
        if annuals:
            return annuals[-1][2], f"FY{annuals[-1][1].year}"
    else:
        fye_annuals = [item for item in valid if item[1].month == fiscal_year_end_month and item[1] < d_cur]
        prev_same_q = by_date.get(f"{yr - 1}-{mmdd}")
        if fye_annuals and prev_same_q is not None:
            prev_fy = fye_annuals[-1][2]
            return latest_val + prev_fy - prev_same_q, f"LTM ({dt})"
        if fye_annuals:
            return fye_annuals[-1][2], f"FY{fye_annuals[-1][1].year}"
    return latest_val, f"YTD ({dt})"


def _percentile_stats(series: List[float]) -> Optional[Dict[str, Optional[float]]]:
    clean = sorted(fx for x in series if (fx := finite_float(x)) is not None and fx > 0)
    if len(clean) < 10:
        return None
    current = finite_float(series[-1]) if series else None
    n = len(clean)

    def _q(p: float) -> float:
        idx = min(n - 1, max(0, int(round((n - 1) * p))))
        return round(clean[idx], 2)

    pct = sum(1 for x in clean if x <= current) / n * 100.0 if (current is not None and current > 0) else None
    res_stats: Dict[str, Optional[float]] = {
        "current": round(current, 2) if current is not None else None,
        "percentile": round(pct, 1) if pct is not None else None,
        "p10": _q(0.10),
        "p25": _q(0.25),
        "p50": _q(0.50),
        "p75": _q(0.75),
        "p90": _q(0.90),
    }
    return res_stats


def _infer_sector_beta(industry_name: str) -> float:
    """Return a practical sector-level unlevered/equity beta anchor instead of flat 1.0."""
    ind = (industry_name or "").lower()
    if any(k in ind for k in ("电力", "水电", "核电", "公用", "铁路", "高速", "电信", "运营商")):
        return 0.72
    if any(k in ind for k in ("白酒", "饮料", "食品", "乳品", "调味", "家电", "中药")):
        return 0.88
    if any(k in ind for k in ("银行", "保险", "证券", "券商", "金融", "租赁", "信托", "bank", "insurance", "broker", "financial")):
        return 0.95
    if any(k in ind for k in ("医药", "医疗", "器械", "生物", "制药")):
        return 0.98
    if any(k in ind for k in ("半导体", "芯片", "软件", "人工智能", "ai", "通信设备", "光伏", "锂", "新能源", "航空", "地产", "房地产")):
        return 1.18
    if any(k in ind for k in ("煤炭", "石油", "有色", "化工", "钢铁", "黄金", "航运", "养殖", "猪")):
        return 1.10
    return 1.0


def _is_cyclical_industry(industry_name: str) -> bool:
    ind = (industry_name or "").lower()
    return any(
        k in ind
        for k in (
            "煤炭", "有色", "石油", "黄金", "矿", "金属", "采掘", "化工", "钢铁",
            "光伏", "锂", "航运", "海运", "航空", "养殖", "畜牧", "地产", "房地产", "水泥",
            "energy", "oil", "gas", "mining", "metals", "aluminum", "steel", "chemical",
            "marine", "shipping", "airline", "homebuilding", "real estate", "reit",
            "basic materials", "coal", "gold", "copper",
        )
    )


def _is_utility_industry(industry_name: str) -> bool:
    ind = (industry_name or "").lower()
    if any(ex in ind for ex in ("电力设备", "电气设备", "电池", "光伏设备", "风电设备", "electrical equipment", "battery")):
        return False
    return any(
        k in ind
        for k in (
            "公用", "电力", "水务", "燃气", "高速", "铁路", "港口",
            "utility", "utilities", "electric utility", "water utility", "gas utility", "power generation",
        )
    )


def infer_industry_routing(
    industry_name: str,
    company_name: str = "",
    symbol: str = "",
) -> Tuple[Optional[str], Dict[str, float], List[str]]:
    """
    Map Shenwan / EastMoney / HK industry label to valuation model weights and practical notes.
    Returns (industry_model_type, model_weights, routing_notes).
    NOTE: Weight key for industry models is `"industry"` (matching core/engine.py).
    """
    ind = (industry_name or "").lower()
    # Guard 1: Exchanges & Financial Data/Rating/Payment Infrastructure must NOT be routed to Bank/Insurer P/B-ROE.
    sym_u = str(symbol or "").strip().upper()
    sym_base = sym_u.split(".")[0] if sym_u else ""
    comp_l = str(company_name or "").lower()
    exch_tickers = {
        "ICE", "CME", "NDAQ", "CBOE", "MKTX", "SPGI", "MCO", "MSCI", "FDS", "V", "MA",
        "00388", "0388", "388", "LSEG", "DB1", "TW",
    }
    exch_kw = (
        "exchange", "交易所", "clearing", "credit rating", "rating agency", "ratings",
        "credit bureau", "financial data", "market data", "payment",
        "financial infrastructure", "financial information",
        "金融基础设施", "金融信息", "清算", "支付", "评级",
    )
    if sym_u in exch_tickers or sym_base in exch_tickers or any(k in comp_l or k in ind for k in exch_kw):
        return None, {"dcf": 0.6, "comps": 0.4}, [
            f"检测到交易所/金融信息基础设施（{symbol or company_name or industry_name}），按轻资本现金流 DCF + 可比估值处理，避免误入银行/保险 P/B-ROE 模型。"
        ]
    # Guard 2: REITs and Real Estate companies (including 'Finance - Real Estate') must NOT be routed to Bank/Insurer P/B-ROE.
    if any(k in ind for k in ("real estate investment trust", "reit", "real estate", "不动产信托", "房产信托")):
        return None, {"dcf": 0.5, "comps": 0.5}, [
            f"检测到地产/REITs 行业（{industry_name}），按周期/资产型 DCF + 可比估值权重处理，避免误入银行/保险 P/B-ROE 模型。"
        ]
    if any(
        k in ind
        for k in (
            "银行", "保险", "证券", "券商", "多元金融", "其他金融", "金融服务",
            "互联网金融", "非银行金融", "金融", "租赁", "信托",
            "bank", "insurance", "broker", "financial", "finance",
        )
    ):
        return "financials", {"industry": 0.65, "comps": 0.35}, [
            f"检测到金融行业（{industry_name}），自动启用 P/B-ROE + Residual Income 金融估值模型并关闭传统 FCFF 权重。"
        ]
    if _is_cyclical_industry(industry_name):
        return None, {"dcf": 0.5, "comps": 0.5}, [
            f"检测到强周期/资源/地产行业（{industry_name}），启用利润率与增速周期均值回归约束。"
        ]
    if any(k in ind for k in ("软件", "云计算", "半导体", "人工智能", "technology", "software", "semiconductor", "computer", "cloud")):
        return None, {"dcf": 0.55, "comps": 0.45}, [
            f"检测到科技/软件/半导体行业（{industry_name}），结合成长性改善与可比估值交叉验证。"
        ]
    return None, {"dcf": 0.6, "comps": 0.4}, []


def build_valuation_input(bundle: Dict[str, Any]) -> Dict[str, Any]:
    """Convert a raw fetched company bundle into a complete, schema-valid valuation input JSON."""
    provider = bundle.get("provider", "unknown")
    symbol = bundle.get("symbol", "UNKNOWN")
    market = bundle.get("market", "CN").upper()
    profile = bundle.get("profile") or {}
    company_name = profile.get("name") or symbol
    industry_name = bundle.get("industry_name") or ""
    latest_candle = bundle.get("latest_candle") or {}
    fund_hist = bundle.get("fundamental_history") or []
    fs_rows = [_normalize_fs_row(r, provider) for r in (bundle.get("fs_history") or [])]
    fs_rows.sort(key=lambda r: r.get("date", ""))

    # 1. Price & Shares
    price = latest_candle.get("close")
    price_date = str(latest_candle.get("date", shanghai_today_iso()))[:10]
    if price is None and fund_hist:
        price = fund_hist[-1].get("sp")
        price_date = str(fund_hist[-1].get("date", price_date))[:10]

    latest_mc = fund_hist[-1].get("mc") if fund_hist else None
    total_shares_raw = profile.get("total_shares")
    if total_shares_raw is None and latest_mc and price and float(price) > 0:
        total_shares_raw = float(latest_mc) / float(price)
    shares_m = round(float(total_shares_raw) / SCALE, 4) if total_shares_raw else None
    market_cap_m = (
        (float(latest_mc) / SCALE)
        if latest_mc
        else ((float(price) * shares_m) if (price is not None and shares_m and float(price) > 0) else 0.0)
    )

    # 2. LTM Flow Statements (in millions)
    rev_raw, rev_basis = compute_ltm_flow(fs_rows, "revenue")
    cost_raw, _ = compute_ltm_flow(fs_rows, "cost_of_revenue")
    ebit_raw, _ = compute_ltm_flow(fs_rows, "ebit")
    ni_raw, _ = compute_ltm_flow(fs_rows, "net_income")
    tax_raw, _ = compute_ltm_flow(fs_rows, "income_tax")
    ocf_raw, _ = compute_ltm_flow(fs_rows, "operating_cash_flow")
    capex_raw, _ = compute_ltm_flow(fs_rows, "capex")
    da_raw, _ = compute_ltm_flow(fs_rows, "da")

    def _to_m(v: Optional[float]) -> Optional[float]:
        if v is None or isinstance(v, bool):
            return None
        try:
            fv = float(v)
        except (TypeError, ValueError):
            return None
        return round(fv / SCALE, 2) if math.isfinite(fv) else None

    rev_m = _to_m(rev_raw)
    ebit_m = _to_m(ebit_raw)
    ni_m = _to_m(ni_raw)
    _da_m_opt = _to_m(da_raw)
    da_m = _da_m_opt if _da_m_opt is not None else (round(rev_m * 0.04, 2) if rev_m else 0.0)
    ebitda_m = round(ebit_m + da_m, 2) if ebit_m is not None else None

    # 3. Latest Balance Sheet (in millions)
    latest_bs = fs_rows[-1] if fs_rows else {}
    cash_m = _to_m(latest_bs.get("cash")) or 0.0
    debt_m = _to_m(latest_bs.get("debt")) or 0.0
    lease_m = _to_m(latest_bs.get("lease_liabilities")) or 0.0
    minority_m = _to_m(latest_bs.get("minority_interest")) or 0.0
    assoc_m = _to_m(latest_bs.get("associate_investments")) or 0.0
    bv_m = _to_m(latest_bs.get("book_value"))

    # 4. Derive 3-5Y Historical Baseline Assumptions with Turnaround & Cyclical Mean-Reversion Guards
    annuals = [r for r in fs_rows if r.get("date", "").endswith("12-31")]
    hist_revs = [
        rev
        for r in annuals
        if (rev := finite_float(r.get("revenue"))) is not None and rev > 0
    ]
    hist_cagr = 0.06
    if len(hist_revs) >= 2:
        years_span = len(hist_revs) - 1
        raw_cagr = (hist_revs[-1] / hist_revs[0]) ** (1.0 / years_span) - 1.0
        if math.isfinite(raw_cagr):
            hist_cagr = max(-0.05, min(0.22, raw_cagr))

    # Recent YoY revenue momentum check (prevent extrapolating boom growth during severe downturn)
    recent_rev_growth = None
    if len(hist_revs) >= 2 and hist_revs[-2] > 0:
        _rg = (hist_revs[-1] / hist_revs[-2]) - 1.0
        recent_rev_growth = _rg if math.isfinite(_rg) else None

    hist_margins = [
        ebit_v / rev_v
        for r in annuals
        if (ebit_v := finite_float(r.get("ebit"))) is not None
        and (rev_v := finite_float(r.get("revenue"))) is not None
        and rev_v > 0
        and math.isfinite(ebit_v / rev_v)
    ]
    ltm_margin = (ebit_m / rev_m) if (ebit_m is not None and rev_m and rev_m > 0) else None
    hist_med_margin = statistics.median(hist_margins) if hist_margins else (ltm_margin if ltm_margin is not None else 0.12)
    is_cyclical = _is_cyclical_industry(industry_name)
    modeling_notes: List[str] = []

    # Detect one-off non-recurring gain / licensing windfall distortion:
    # (a) EBIT > 85% or NI > 80% of revenue, OR (b) sudden >25pct EBIT margin spike above 40% vs prior historical median
    latest_dt_str = str(latest_bs.get("date") or "")
    prior_hist_margins = (
        hist_margins[:-1]
        if (latest_dt_str.endswith("12-31") and len(hist_margins) >= 2)
        else hist_margins
    )
    prior_med_margin = (
        statistics.median(prior_hist_margins)
        if prior_hist_margins
        else hist_med_margin
    )
    clean_hist_margins = [m for m in prior_hist_margins if 0.0 < m < 0.50] or [
        m for m in hist_margins if 0.0 < m < 0.50
    ]
    sustained_high_margin = (
        len(hist_margins) >= 2
        and hist_margins[-1] > 0.40
        and hist_margins[-2] > 0.40
    )
    non_recurring_distorted = bool(
        rev_m and rev_m > 0 and (
            (ebit_m is not None and ebit_m > rev_m * 0.85)
            or (ni_m is not None and ni_m > rev_m * 0.80)
            or (
                not sustained_high_margin
                and ltm_margin is not None
                and ltm_margin > 0.40
                and len(prior_hist_margins) >= 1
                and (ltm_margin - prior_med_margin) > 0.25
            )
        )
    )
    safe_hist_m = 0.10
    if non_recurring_distorted:
        ref_m = statistics.median(clean_hist_margins) if clean_hist_margins else 0.10
        safe_hist_m = max(0.01, min(0.25, ref_m))
        modeling_notes.append(
            f"检测到 LTM 营业利润/净利润异常高于营收（疑似大额非经常性损益），"
            f"DCF 利润率与 PE 可比基数已回退至历史稳态中枢（{safe_hist_m*100:.1f}%）。"
        )

    # Build 5-year margin trajectory (`m_schedule`) and growth (`g_schedule`)
    tg = 0.025
    if non_recurring_distorted:
        m_schedule = [round(safe_hist_m, 4)] * 5
        hist_cagr = max(-0.05, min(0.10, hist_cagr))
    elif (not is_cyclical) and ltm_margin is not None and ltm_margin > 0.05 and hist_med_margin < ltm_margin - 0.08:
        # Profitability breakout / turnaround (e.g., AI chips, innovative biotech crossing into profit)
        yr1_margin = max(0.05, min(0.55, 0.70 * ltm_margin + 0.30 * max(0.05, hist_med_margin)))
        yr5_margin = max(0.08, min(0.50, 0.80 * ltm_margin + 0.20 * max(0.08, hist_med_margin)))
        m_schedule = [round(yr1_margin + (yr5_margin - yr1_margin) * (i / 4.0), 4) for i in range(5)]
        modeling_notes.append(
            f"检测到盈利拐点/扭亏高成长特征（LTM EBIT Margin {ltm_margin*100:.1f}% 显著高于历史中位数 {hist_med_margin*100:.1f}%），"
            f"预测利润率锚定 LTM 水平（{yr1_margin*100:.1f}% -> {yr5_margin*100:.1f}%）而非历史早期亏损中位数。"
        )
    elif (
        (not is_cyclical)
        and ltm_margin is not None
        and ltm_margin < 0.05
        and rev_m is not None
        and rev_m > 0
        and ocf_raw is not None
        and ((float(ocf_raw) / SCALE) / rev_m) >= 0.20
        and hist_cagr >= 0.12
    ):
        # High-SBC cash-generative growth / SaaS (e.g., CRWD, PANW, SNOW, DDOG, NET):
        # strong OCF margin (>=20%) contradicts low/negative GAAP EBIT margin; avoid crushing growth to <=5%.
        ocf_margin = (float(ocf_raw) / SCALE) / rev_m
        yr1_margin = max(0.02, min(0.14, ocf_margin * 0.30))
        yr5_margin = max(yr1_margin + 0.04, min(0.24, ocf_margin * 0.58))
        m_schedule = [round(yr1_margin + (yr5_margin - yr1_margin) * (i / 4.0), 4) for i in range(5)]
        hist_cagr = max(0.06, min(0.22, hist_cagr))
        modeling_notes.append(
            f"HIGH_SBC_OCF_BACKED_GROWTH: 检测到高现金流成长型标的（OCF Margin {ocf_margin*100:.1f}%，GAAP EBIT Margin {ltm_margin*100:.1f}%），"
            f"采用经营现金流背书的渐进利润率释放路径（{yr1_margin*100:.1f}% -> {yr5_margin*100:.1f}%），避免误按困境企业压低增速。"
        )
    elif (
        ltm_margin is not None
        and ltm_margin < 0.0
        and rev_m is not None
        and rev_m > 0
        and ocf_raw is not None
        and ((float(ocf_raw) / SCALE) / rev_m) >= 0.08
        and hist_med_margin >= 0.08
    ):
        # One-time non-cash goodwill/asset impairment distortion (e.g., KHC):
        # GAAP EBIT turned negative while OCF margin (>=8%) and historical median EBIT margin (>=8%) remain healthy.
        ocf_margin = (float(ocf_raw) / SCALE) / rev_m
        yr1_margin = max(0.05, min(0.20, min(hist_med_margin, ocf_margin) * 0.75))
        yr5_margin = max(yr1_margin, min(0.25, hist_med_margin * 0.90))
        m_schedule = [round(yr1_margin + (yr5_margin - yr1_margin) * (i / 4.0), 4) for i in range(5)]
        hist_cagr = max(-0.02, min(0.06, hist_cagr))
        modeling_notes.append(
            f"IMPAIRMENT_OR_NON_CASH_EBIT_DISTORTION: 检测到疑似一次性非现金减值（GAAP EBIT Margin {ltm_margin*100:.1f}%，"
            f"但 OCF Margin {ocf_margin*100:.1f}% 且历史 EBIT 中位数 {hist_med_margin*100:.1f}%），"
            f"预测利润率回锚至现金流与历史稳态中枢（{yr1_margin*100:.1f}% -> {yr5_margin*100:.1f}%）。"
        )
    elif ltm_margin is not None and ltm_margin < 0.0:
        # Currently loss-making (distressed / cyclical trough): distinguish cyclical trough vs structural distress
        is_agri_cyc = is_cyclical or any(k in (industry_name or "") for k in ("养殖", "畜禽", "牧业", "农业", "猪肉"))
        if is_agri_cyc and hist_med_margin >= 0.08:
            yr1_margin = max(-0.02, ltm_margin * 0.25)
            target_recovery = min(0.16, max(0.06, hist_med_margin * 0.80))
            m_schedule = [round(yr1_margin + (target_recovery - yr1_margin) * (i / 4.0), 4) for i in range(5)]
            hist_cagr = min(0.08, hist_cagr)
            modeling_notes.append(
                f"检测到强周期/养殖低谷亏损（LTM {ltm_margin*100:.1f}%，5Y中位数 {hist_med_margin*100:.1f}%），"
                f"采用跨周期均值回归路径（{yr1_margin*100:.1f}% -> {target_recovery*100:.1f}%）。"
            )
        else:
            yr1_margin = max(-0.06, ltm_margin * 0.45)
            target_recovery = max(0.01, min(0.10, hist_med_margin * 0.55)) if hist_med_margin > 0.02 else 0.02
            m_schedule = [round(yr1_margin + (target_recovery - yr1_margin) * (i / 4.0), 4) for i in range(5)]
            hist_cagr = min(0.05, hist_cagr)
            modeling_notes.append(
                f"检测到当前 LTM 经营亏损（EBIT Margin {ltm_margin*100:.1f}%），避免直接套用历史高点中位数（{hist_med_margin*100:.1f}%），"
                f"采用渐进修复路径（{yr1_margin*100:.1f}% -> {target_recovery*100:.1f}%）并收紧增速上限。"
            )
    elif is_cyclical:
        # Cyclical mean-reversion + v10.7 trough-cycle 25th-percentile stress when LTM is near peak
        is_shipping = any(k in (industry_name or "") for k in ("航运", "海运", "远洋"))
        cyc_cap = 0.10 if is_shipping else 0.16
        sorted_hm = sorted(hist_margins) if hist_margins else [hist_med_margin]
        p25_idx = max(0, int(len(sorted_hm) * 0.25))
        trough_p25 = sorted_hm[p25_idx]
        cur_m = ltm_margin if ltm_margin is not None else hist_med_margin
        peak_detected = bool(
            (hist_med_margin > 0 and cur_m > hist_med_margin * 1.15)
            or (trough_p25 > 0 and cur_m > trough_p25 * 1.50)
        )
        raw_mid = (0.60 * hist_med_margin + 0.40 * trough_p25) if peak_detected else hist_med_margin
        mid_cycle = max(0.005, min(cyc_cap, raw_mid))
        yr1_margin = max(0.005, min(cyc_cap + 0.03, 0.35 * cur_m + 0.65 * mid_cycle))
        m_schedule = [round(yr1_margin + (mid_cycle - yr1_margin) * (i / 4.0), 4) for i in range(5)]
        hist_cagr = max(-0.03, min(0.06 if peak_detected else (0.08 if is_shipping else 0.10), hist_cagr))
        stress_tag = f"（检测到景气高点，已纳入历史25分位低谷压测 {trough_p25*100:.1f}%）" if peak_detected else ""
        modeling_notes.append(
            f"强周期/航运/资源行业利润率均值回归（LTM {cur_m*100:.1f}% -> 稳态中枢 {mid_cycle*100:.1f}%）{stress_tag}。"
        )
    else:
        # Normal steady business: blend LTM (40%) and 5Y median (60%), preserving thin-margin traders (>0.2%)
        blended = (0.40 * ltm_margin + 0.60 * hist_med_margin) if ltm_margin is not None else hist_med_margin
        base_margin = max(0.002, min(0.65, blended))
        m_schedule = [round(base_margin, 4)] * 5

    # Dampen historical CAGR if recent annual growth turned sharply negative
    if recent_rev_growth is not None and recent_rev_growth < -0.08 and hist_cagr > 0.03:
        hist_cagr = round(0.5 * hist_cagr + 0.5 * max(-0.05, recent_rev_growth), 4)

    g_schedule = [round(hist_cagr * (1.0 - 0.12 * i) + tg * (0.12 * i), 4) for i in range(5)]

    eff_tax = 0.20 if market == "CN" else 0.21
    if tax_raw is not None and ebit_raw and ebit_raw > 0:
        t_ratio = tax_raw / ebit_raw
        if 0.05 <= t_ratio <= 0.35:
            eff_tax = round(t_ratio, 4)

    capex_pct = 0.05
    if capex_raw is not None and rev_raw and rev_raw > 0:
        capex_pct = max(0.01, min(0.25, capex_raw / rev_raw))

    dso = round(latest_bs["receivables"] / rev_raw * 365, 1) if (latest_bs.get("receivables") and rev_raw and rev_raw > 0) else 45.0
    dio = round(latest_bs["inventory"] / cost_raw * 365, 1) if (latest_bs.get("inventory") and cost_raw and cost_raw > 0) else 50.0
    dpo = round(latest_bs["payables"] / cost_raw * 365, 1) if (latest_bs.get("payables") and cost_raw and cost_raw > 0) else 45.0

    # 5. Historical Valuation Percentiles (5Y)
    hist_val: Dict[str, Any] = {"window_years": 5}
    if fund_hist:
        for src_k, dst_k in [("pe_ttm", "pe_ttm"), ("pb", "pb"), ("ps_ttm", "ps_ttm")]:
            vals = [r.get(src_k) for r in fund_hist if r.get(src_k) is not None]
            st = _percentile_stats(vals)
            if st:
                hist_val[dst_k] = st
        from equity_valuation_risk.common.numerics import finite_float as _ff_dy

        dy_vals = [v for v in (_ff_dy(r.get("dyr")) for r in fund_hist) if v is not None]
        if dy_vals:
            hist_val["dividend_yield"] = {"current": round(dy_vals[-1], 4)}

    # 6. Peer Comps
    peers_list: List[Dict[str, Any]] = []
    for pr in bundle.get("peers_raw") or []:
        p_entry: Dict[str, Any] = {
            "name": pr.get("name") or pr.get("stockCode", "PEER"),
            "stockCode": pr.get("stockCode", ""),
            "market": "A" if market == "CN" else market,
        }
        if pr.get("pe_ttm") and float(pr["pe_ttm"]) > 0:
            p_entry["pe"] = round(float(pr["pe_ttm"]), 2)
        if pr.get("pb") and float(pr["pb"]) > 0:
            p_entry["pb"] = round(float(pr["pb"]), 2)
        if pr.get("ps_ttm") and float(pr["ps_ttm"]) > 0:
            p_entry["ps"] = round(float(pr["ps_ttm"]), 2)
        if any(k in p_entry for k in ("pe", "pb", "ps")):
            peers_list.append(p_entry)

    _ind_l = (industry_name or "").lower()
    _non_bank_fin_guard = any(
        k in _ind_l
        for k in ("exchange", "rating", "data", "payment", "reit", "real estate", "房地产", "物业", "交易所", "支付", "金融信息")
    )
    is_fin_sector = (not _non_bank_fin_guard) and any(
        k in _ind_l
        for k in ("银行", "保险", "证券", "券商", "金融", "租赁", "信托", "bank", "insurance", "broker", "financial")
    )

    def _peer_mult_stats(key: str) -> Optional[Dict[str, float]]:
        cap_map = {"pe": 60.0, "pb": 8.0, "ps": 15.0} if is_fin_sector else {"pe": 120.0, "pb": 30.0, "ps": 30.0}
        cap = cap_map.get(key, 120.0)
        vals = sorted(float(x[key]) for x in peers_list if x.get(key) is not None and 0 < float(x[key]) <= cap)
        if not vals:
            return None
        # IQR winsorize/trim extreme upper-tail outliers when sample >= 4
        if len(vals) >= 4:
            q1 = vals[len(vals) // 4]
            q3 = vals[(3 * len(vals)) // 4]
            iqr = max(1e-6, q3 - q1)
            hi_fence = q3 + 1.5 * iqr
            lo_fence = max(0.0, q1 - 1.5 * iqr)
            trimmed = [v for v in vals if lo_fence <= v <= hi_fence]
            if len(trimmed) >= 2:
                vals = trimmed
        n = len(vals)

        def _q(frac: float) -> float:
            return round(vals[min(n - 1, max(0, int(round((n - 1) * frac))))], 2)

        return {"p25": _q(0.25), "median": round(statistics.median(vals), 2), "p75": _q(0.75)}

    comps_multiples: Dict[str, Any] = {}
    for mk in ("pe", "pb", "ps"):
        peer_st = _peer_mult_stats(mk)
        if peer_st:
            comps_multiples[mk] = peer_st

    # 7. Industry routing, WACC (`cost_of_capital`), and Industry Model assembly
    industry_model_type, model_weights, routing_notes = infer_industry_routing(industry_name, company_name=company_name, symbol=symbol)
    rf_spot = safe_float(bundle.get("risk_free_rate"), 0.022)
    # Use a long-term normalized risk-free floor (2.2% for CN) in perpetual DCF discounting to avoid spot deflation distortion
    rf = max(0.022, rf_spot) if market == "CN" else max(0.030, rf_spot)
    erp = 0.060 if market == "CN" else 0.050
    beta = _infer_sector_beta(industry_name)
    total_debt_m = debt_m + lease_m
    raw_debt_w = (total_debt_m / (total_debt_m + market_cap_m)) if (total_debt_m + market_cap_m) > 0 else 0.15
    target_debt_weight = round(min(0.35, max(0.0, raw_debt_w)), 4)
    # Fix v8: Leverage beta uplift (Hamada effect) so heavily levered firms (e.g. construction/infra) do not get artificially low WACC
    if industry_model_type != "financials" and raw_debt_w > 0.45:
        beta = round(min(1.55, beta * (1.0 + 0.70 * (raw_debt_w - 0.45))), 3)

    # Dynamic credit spread: penalize high leverage & loss-making distressed companies
    credit_spread = 0.015 + (0.030 * max(0.0, raw_debt_w - 0.30))
    if ebit_m is not None and ebit_m <= 0:
        credit_spread += 0.020
    cost_of_debt = round(min(0.10, rf + credit_spread), 4)
    cost_of_equity = round(rf + beta * erp, 4)

    # Market WACC floor for non-financial firms to prevent low-rate spot deflation from systematically inflating DCF targets
    if industry_model_type != "financials":
        if _is_utility_industry(industry_name):
            wacc_floor = 0.070
        elif market == "HK":
            wacc_floor = 0.090
        elif market in ("CN", "US"):
            wacc_floor = 0.085
        else:
            wacc_floor = 0.085
        equity_weight = 1.0 - target_debt_weight
        est_wacc = cost_of_equity * equity_weight + cost_of_debt * (1.0 - eff_tax) * target_debt_weight
        if equity_weight > 0 and est_wacc < wacc_floor:
            req_ke = (wacc_floor - cost_of_debt * (1.0 - eff_tax) * target_debt_weight) / equity_weight
            cost_of_equity = round(max(cost_of_equity, req_ke), 4)
            if erp > 0:
                beta = round(max(beta, (cost_of_equity - rf) / erp), 3)
            modeling_notes.append(
                f"触发跨市场 WACC 下限护栏（{market} 最低 {wacc_floor * 100:.1f}%），将隐含 Ke 上调至 {cost_of_equity * 100:.2f}%，避免低利率环境下 DCF 终值系统性高估。"
            )

    currency = "CNY" if market == "CN" else ("HKD" if market == "HK" else "USD")
    acct_std = "PRC GAAP" if market == "CN" else ("HKFRS" if market == "HK" else "US GAAP")

    # Build industry_model block when routed to financials
    industry_model_payload: Optional[Dict[str, Any]] = None
    if industry_model_type == "financials" and bv_m and bv_m > 0:
        hist_roes = [
            r["net_income"] / r["book_value"]
            for r in annuals
            if r.get("net_income") is not None and r.get("book_value") and r["book_value"] > 0
        ]
        ltm_roe = (ni_m / bv_m) if (ni_m is not None and bv_m > 0) else None
        med_roe = statistics.median(hist_roes) if hist_roes else (ltm_roe if ltm_roe is not None else 0.10)
        base_roe = (0.5 * ltm_roe + 0.5 * med_roe) if ltm_roe is not None else med_roe
        base_roe = max(0.04, min(0.22, base_roe))
        is_bank_sub = any(k in (industry_name or "").lower() for k in ("银行", "bank"))
        fin_ke = round(max(cost_of_equity, 0.105 if is_bank_sub else 0.095), 4)
        # Fade ROE gently toward long-term equilibrium
        term_roe = max(0.05, min(base_roe, 0.7 * base_roe + 0.3 * fin_ke))
        roe_series = [round(base_roe + (term_roe - base_roe) * (i / 4.0), 4) for i in range(5)]
        pb_mult = comps_multiples.get("pb") or {"p25": 0.60, "median": 0.90, "p75": 1.30}
        industry_model_payload = {
            "type": "financials",
            "inputs": {
                "book_value": bv_m,
                "net_income": ni_m,
                "roe": roe_series,
                "cost_of_equity": fin_ke,
                "payout_ratio": 0.35,
                "projection_years": 5,
                "pb_multiple": pb_mult,
                "method": "blend",
                "method_weights": {"residual_income": 0.6, "pb": 0.4},
            },
        }
        # For financials, avoid polluting comps with PS multiple
        comps_multiples.pop("ps", None)

    # For loss-making or one-off non-recurring gain distorted companies, drop PE from comps_multiples
    if (ni_m is not None and ni_m <= 0) or non_recurring_distorted:
        comps_multiples.pop("pe", None)

    payload: Dict[str, Any] = {
        "meta": {
            "company": f"{company_name} ({symbol})",
            "symbol": symbol,
            "industry": industry_name,
            "valuation_date": shanghai_today_iso(),
            "currency": currency,
            "unit_scale": "millions",
            "listing_market": "A" if market == "CN" else market,
        },
        "basis": rev_basis,
        "market": {
            "current_price": round(float(price), 2) if price is not None else None,
            "price_date": price_date,
            "listing_market": "A" if market == "CN" else market,
            "accounting_standard": acct_std,
            "trading_currency": currency,
        },
        "source_map": {
            "financials.revenue": f"{provider} fs ({rev_basis})",
            "financials.operating_cash_flow": f"{provider} fs ({rev_basis})",
            "market.current_price": f"{provider} quote ({price_date})",
            "assumptions.cost_of_capital.risk_free_rate": f"{provider} 10Y Treasury ({rf*100:.2f}%)",
        },
        "source_notes": [
            f"Auto-assembled by valuation DataBuilder v2 via {provider} on {shanghai_today_iso()}.",
            *routing_notes,
            *modeling_notes,
        ],
        "financials": {
            "revenue": rev_m,
            "cost_of_revenue": _to_m(cost_raw),
            "ebitda": ebitda_m,
            "ebit": ebit_m,
            "net_income": ni_m,
            "depreciation_amortization": da_m,
            "operating_cash_flow": _to_m(ocf_raw),
        },
        "balance_sheet": {
            "cash": cash_m,
            "debt": debt_m,
            "preferred": 0.0,
            "minority_interest": minority_m,
            "non_operating_assets": 0.0,
            "book_value": bv_m,
        },
        "shares": {
            "basic": shares_m,
            "diluted": shares_m,
        },
        "adjustments": {
            "one_off_items": {},
            "qoe": {},
            "restricted_cash": 0.0,
            "lease_liabilities": lease_m,
            "associate_investments": assoc_m,
            "maintenance_capex": round((_to_m(capex_raw) or 0.0) * 0.6, 2),
        },
        "assumptions": {
            "projection_years": 5,
            "tax_rate": eff_tax,
            "terminal_growth": round(min(tg, max(0.012, (cost_of_equity * (1.0 - target_debt_weight) + cost_of_debt * (1.0 - eff_tax) * target_debt_weight) - 0.040)), 4),
            "revenue_growth": g_schedule,
            "ebit_margin": m_schedule,
            "da_pct_revenue": round(da_m / rev_m, 4) if (da_m and rev_m and rev_m > 0) else 0.04,
            "maintenance_capex_pct_revenue": round(capex_pct * 0.6, 4),
            "expansion_capex_pct_revenue": round(capex_pct * 0.4, 4),
            "dso": dso,
            "dio": dio,
            "dpo": dpo,
            "cost_of_capital": {
                "risk_free_rate": round(rf, 4),
                "equity_risk_premium": erp,
                "beta": beta,
                "cost_of_debt": cost_of_debt,
                "target_debt_weight": target_debt_weight,
            },
        },
        "comps": {
            "peers": peers_list,
            "min_peer_threshold": 3 if ("保险" in (industry_name or "") or "insurance" in (industry_name or "").lower()) else 5,
            "metrics": {
                "net_income": ni_m,
                "book_value": bv_m,
                "revenue": rev_m,
            },
            "multiples": comps_multiples,
        },
        "historical_financials": [
            {
                "date": r.get("date"),
                "revenue": _to_m(r.get("revenue")),
                "ebit": _to_m(r.get("ebit")),
                "net_income": _to_m(r.get("net_income")),
                "operating_cash_flow": _to_m(r.get("operating_cash_flow")),
            }
            for r in (annuals or fs_rows)
            if _to_m(r.get("revenue")) is not None
        ],
        "historical_valuation": hist_val,
        "model_weights": model_weights,
        "scenarios": {
            "upside": {
                "revenue_growth": [round(g + 0.03, 4) for g in g_schedule],
                "ebit_margin": [round(min(0.75, m + 0.02), 4) for m in m_schedule],
            },
            "downside": {
                "revenue_growth": [round(g - 0.03, 4) for g in g_schedule],
                "ebit_margin": [
                    round(
                        (m - 0.02)
                        if m >= 0.03
                        else (max(0.0005, m * 0.60) if m > 0.0 else max(-0.80, m - 0.02)),
                        4,
                    )
                    for m in m_schedule
                ],
            },
        },
    }
    if bundle.get("forward_guidance_revenue_growth") is not None:
        payload["assumptions"]["forward_guidance_revenue_growth"] = float(bundle["forward_guidance_revenue_growth"])
    if industry_model_payload:
        payload["industry_model"] = industry_model_payload
    return payload


class DataBuilder:
    """High-level entry point: tries Lixinger first, falls back to AkShare."""

    def __init__(self, lixinger_token: Optional[str] = None):
        self.lixinger = LixingerAdapter(token=lixinger_token)
        self.akshare = AkShareAdapter()
        self.global_adapter = EastMoneyGlobalAdapter()

    def fetch_and_build(
        self,
        symbol: str,
        market: str = "CN",
        lookback_years: int = 5,
        auto_peers: bool = True,
        include_history: bool = True,
    ) -> Dict[str, Any]:
        errors: List[str] = []
        mkt_upper = market.strip().upper()
        if mkt_upper in {"A", "SH", "SZ", "CHINA", "A_SHARE", "CN_A"}:
            mkt_upper = "CN"

        if self.lixinger.is_configured:
            try:
                bundle = self.lixinger.fetch_company_bundle(symbol, market=mkt_upper, lookback_years=lookback_years)
                return build_valuation_input(bundle)
            except Exception as exc:
                errors.append(f"Lixinger failed: {exc}")

        if self.akshare.is_available and mkt_upper == "CN":
            try:
                bundle = self.akshare.fetch_company_bundle(
                    symbol,
                    market=mkt_upper,
                    lookback_years=lookback_years,
                    auto_peers=auto_peers,
                    include_history=include_history,
                )
                return build_valuation_input(bundle)
            except Exception as exc:
                errors.append(f"AkShare failed: {exc}")

        if mkt_upper in ("HK", "US"):
            try:
                bundle = self.global_adapter.fetch_company_bundle(
                    symbol,
                    market=mkt_upper,
                    lookback_years=lookback_years,
                    auto_peers=auto_peers,
                    include_history=include_history,
                )
                return build_valuation_input(bundle)
            except Exception as exc:
                errors.append(f"EastMoneyGlobal failed: {exc}")

        hint = "Set LIXINGER_TOKEN (or create token.cfg) or install akshare (`pip install akshare`)."
        raise RuntimeError(f"Unable to fetch data for {symbol} ({market}). {hint} Details: {'; '.join(errors)}")
