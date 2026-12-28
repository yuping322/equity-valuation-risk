"""Full A-share PIT cross-sectional market snapshot builder (Tushare Pro primary).

Feeds ``SevenTrackCandidateInput`` directly into the 8-track subjective screener
(``evr screen weekly``) with zero Lixinger dependency. Uses ``TushareProvider.query_table``
(pure HTTP, easily mocked in unit tests) and caches historical valuation samples and daily
adjusted 52-week price ranges locally so weekly runs stay fast and inexpensive.

Data-integrity invariants:
- ``evr_gate`` is never hardcoded to ``"PASS"``; by default ``evaluate_evr_gates=True``
  runs both the real financial forensics engine (``forensics.engine``) and fundamental
  ``risk_monitor`` rules (``risk_monitor.engine.evaluator.RuleEvaluator``) on each stock's
  aligned PIT statements, combining verdicts by worst-case severity
  (``VETO > REDUCE > WATCH > PASS``) and falling back to ``"NOT_EVALUATED"`` when core
  evidence is insufficient or gate evaluation is disabled.
- Financial statements (``fina_indicator``, ``income``, ``balancesheet``, ``cashflow``)
  are strictly aligned to a single canonical ``end_date`` per stock; missing tables for
  that period remain empty rather than silently stitching values from older quarters.
- ``update_flag`` resolution is unified with ``TushareProvider``: prefer restated/updated
  rows (``update_flag='1'``) over originals (``'0'``), breaking ties by latest ``ann_date``.
- 52-week price position uses daily forward-adjusted (``qfq`` via ``adj_factor``) intraday
  highs and lows, returning ``None`` when fewer than ``_MIN_52W_DAILY_SESSIONS`` exist.
- 5-year PE/PB percentiles require at least ``_MIN_PE_PB_5Y_SAMPLES`` monthly observations.
"""

from __future__ import annotations

from equity_valuation_risk.common.numerics import parse_iso_date, require_iso_date, shanghai_today_iso
import datetime as dt
import json
import math
import os
import sys
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from equity_valuation_risk.deep_research.seven_track_screener import (
    SevenTrackCandidateInput,
)
from equity_valuation_risk.forensics.adapters.financial_fetcher import (
    assemble_forensics_input,
)
from equity_valuation_risk.forensics.engine.gate import build_forensics_gate
from equity_valuation_risk.forensics.engine.scoring import compute_fragility_score
from equity_valuation_risk.common.numerics import atomic_write_json, parse_update_flag, safe_int
from equity_valuation_risk.providers.tushare_provider import TushareProvider, _CN_ST_NAME_RE
from equity_valuation_risk.risk_monitor.engine.evaluator import RuleEvaluator
from equity_valuation_risk.risk_monitor.engine.registry import (
    FeatureRegistry,
    FeatureValue,
)
from equity_valuation_risk.risk_monitor.orchestrator.runner import (
    filter_rules_by_profile,
    load_active_rules,
)

_FINANCIAL_INDUSTRIES = frozenset({"银行", "保险", "证券", "多元金融"})
_REAL_ESTATE_INDUSTRIES = frozenset(
    {"全国地产", "区域地产", "房产服务", "房地产", "房地产开发", "房地产服务"}
)
_SEASONAL_INDUSTRY_KEYWORDS: tuple[str, ...] = (
    "造船", "船舶", "军工", "国防", "航空装备", "航天",
    "游戏", "互联网", "影视", "传媒",
    "煤炭", "钢铁", "有色", "工业金属", "小金属", "贵金属", "铝", "铜",
    "石油", "化工", "化学", "化肥", "农药",
    "农林", "农业", "种植", "种子", "养殖", "建筑装饰", "工程机械", "水利",
)


def _is_seasonal_industry(industry: str | None) -> bool:
    text = str(industry or "").strip()
    return bool(text) and any(k in text for k in _SEASONAL_INDUSTRY_KEYWORDS)


def _annualization_basis(end_date_ymd: str) -> str:
    mm = _norm_ymd(end_date_ymd)[4:6]
    return {
        "12": "FY_ACTUAL",
        "09": "SIMPLE_ANNUALIZED_Q3",
        "06": "SIMPLE_ANNUALIZED_H1",
        "03": "SIMPLE_ANNUALIZED_Q1",
    }.get(mm, "UNKNOWN")


def _pick_aligned_pit_period(
    ts_code: str,
    fi_idx: dict[tuple[str, str], dict[str, Any]],
    inc_idx: dict[tuple[str, str], dict[str, Any]],
    bs_idx: dict[tuple[str, str], dict[str, Any]],
    cf_idx: dict[tuple[str, str], dict[str, Any]],
) -> tuple[str, dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any], bool]:
    """Choose a single unified ``end_date`` per stock across all 4 financial statements."""
    tables = (fi_idx, inc_idx, bs_idx, cf_idx)
    cand_ends: set[str] = set()
    for tbl in tables:
        for tk, end in tbl:
            if tk == ts_code:
                cand_ends.add(end)
    if not cand_ends:
        return "", {}, {}, {}, {}, False

    ranked: list[tuple[int, str]] = []
    for end in cand_ends:
        cov = sum(1 for tbl in tables if (ts_code, end) in tbl)
        ranked.append((cov, end))
    full_ends = [end for cov, end in ranked if cov == 4]
    if full_ends:
        best_end = max(full_ends)
        return (
            best_end,
            fi_idx[(ts_code, best_end)],
            inc_idx[(ts_code, best_end)],
            bs_idx[(ts_code, best_end)],
            cf_idx[(ts_code, best_end)],
            True,
        )
    ranked.sort(key=lambda x: (-x[0], -int(x[1]) if x[1].isdigit() else 0))
    best_end = ranked[0][1]
    return (
        best_end,
        fi_idx.get((ts_code, best_end), {}),
        inc_idx.get((ts_code, best_end), {}),
        bs_idx.get((ts_code, best_end), {}),
        cf_idx.get((ts_code, best_end), {}),
        False,
    )


def evaluate_cross_sectional_evr_gate(
    *,
    is_st: bool,
    is_aligned: bool,
    parent_equity: float | None,
    goodwill_to_equity: float | None,
    debt_ratio: float | None,
    cash: float | None,
    short_debt: float | None,
    ocf: float | None,
    net_income: float | None,
    ar_yoy_pct: float | None,
    rev_yoy_pct: float | None,
    ar_to_rev: float | None,
    pledge_ratio_pct: float | None = None,
) -> tuple[str, list[str]]:
    """Run deterministic cross-sectional forensic pre-gate on PIT-aligned financials."""
    veto_flags: list[str] = []
    if is_st:
        veto_flags.append("ST_OR_DELISTING_RISK")
    if parent_equity is not None and parent_equity <= 0:
        veto_flags.append("NEGATIVE_PARENT_EQUITY")
    if debt_ratio is not None and debt_ratio >= 0.85:
        veto_flags.append(f"EXTREME_LEVERAGE={debt_ratio:.1%}")
    if pledge_ratio_pct is not None and pledge_ratio_pct >= 50.0:
        veto_flags.append(f"EXTREME_PLEDGE={pledge_ratio_pct:.1f}%")
    if goodwill_to_equity is not None and goodwill_to_equity >= 0.60:
        veto_flags.append(f"EXTREME_GOODWILL={goodwill_to_equity:.1%}")
    if (
        cash is not None
        and short_debt is not None
        and short_debt > 0
        and (cash / short_debt) < 0.25
        and ocf is not None
        and ocf < 0
    ):
        veto_flags.append(f"SEVERE_LIQUIDITY_CRUNCH(cash/sd={cash / short_debt:.2f})")
    if veto_flags:
        return "VETO", veto_flags

    if not is_aligned or parent_equity is None or ocf is None or net_income is None:
        return "NOT_EVALUATED", ["INCOMPLETE_OR_UNALIGNED_STATEMENTS"]

    watch_flags: list[str] = []
    if pledge_ratio_pct is not None and pledge_ratio_pct >= 30.0:
        watch_flags.append(f"HIGH_PLEDGE={pledge_ratio_pct:.1f}%")
    if goodwill_to_equity is not None and goodwill_to_equity >= 0.35:
        watch_flags.append(f"HIGH_GOODWILL={goodwill_to_equity:.1%}")
    if debt_ratio is not None and debt_ratio >= 0.72:
        watch_flags.append(f"HIGH_LEVERAGE={debt_ratio:.1%}")
    if cash is not None and short_debt is not None and short_debt > 0 and (cash / short_debt) < 0.50:
        watch_flags.append(f"TIGHT_CASH_TO_SHORT_DEBT={cash / short_debt:.2f}")
    if net_income > 0 and ocf < 0:
        watch_flags.append("POSITIVE_NI_NEGATIVE_OCF")
    elif net_income > 0 and (ocf / net_income) < 0.50:
        watch_flags.append(f"LOW_OCF_TO_NI={ocf / net_income:.2f}")
    if (
        ar_yoy_pct is not None
        and rev_yoy_pct is not None
        and (ar_yoy_pct - rev_yoy_pct) >= 30.0
        and ar_to_rev is not None
        and ar_to_rev >= 0.25
    ):
        watch_flags.append(f"AR_OUTPACING_REV=+{ar_yoy_pct - rev_yoy_pct:.1f}pp")

    if len(watch_flags) >= 3:
        return "VETO", [*watch_flags, "MULTI_FLAG_FORENSIC_ESCALATION"]
    if watch_flags:
        return "WATCH", watch_flags
    return "PASS", []


def _load_or_update_daily_52w_qfq(
    tp: TushareProvider,
    *,
    as_of_iso: str,
    open_days: list[str],
    cache_path: Path | None,
    warnings: list[str],
    max_workers: int = 6,
) -> tuple[dict[str, dict[str, float]], int]:
    """Compute true daily forward-adjusted (qfq) 52-week high/low per stock."""
    if cache_path and cache_path.exists():
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            if (
                isinstance(raw, dict)
                and isinstance(raw.get("stocks"), dict)
                and (raw.get("as_of") in (None, as_of_iso[:10]))
            ):
                return raw["stocks"], safe_int(raw.get("days_loaded"), 0)
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            pass

    if not open_days:
        return {}, 0

    cutoff_ymd = as_of_iso[:10].replace("-", "")
    one_year_ago = (require_iso_date(as_of_iso[:10], field_name="as_of") - dt.timedelta(days=365)).strftime("%Y%m%d")
    days_1y = [td for td in open_days if one_year_ago <= td <= cutoff_ymd]
    if not days_1y:
        return {}, 0

    def _fetch_day(td: str) -> tuple[str, list[dict[str, Any]], dict[str, float], str | None]:
        try:
            d_rows = tp.query_table(
                "daily",
                {"trade_date": td},
                fields="ts_code,high,low,close",
                ttl_seconds=86400 * 30,
            )
            a_rows = tp.query_table(
                "adj_factor",
                {"trade_date": td},
                fields="ts_code,adj_factor",
                ttl_seconds=86400 * 30,
            )
            adj_map: dict[str, float] = {}
            for r in a_rows:
                sym = str(r.get("ts_code") or "").strip().upper()
                af = _finite_float(r.get("adj_factor"))
                if sym and af is not None and af > 0:
                    adj_map[sym] = af
            return td, d_rows, adj_map, None
        except Exception as exc:  # noqa: BLE001
            return td, [], {}, f"daily_52w_qfq({td}) skipped: {exc}"

    day_results: list[tuple[str, list[dict[str, Any]], dict[str, float]]] = []
    if max_workers > 1 and len(days_1y) > 1:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(days_1y))) as pool:
            futs = [pool.submit(_fetch_day, td) for td in days_1y]
            for fut in as_completed(futs):
                td, d_rows, adj_map, err = fut.result()
                if err:
                    warnings.append(err)
                elif d_rows and adj_map:
                    day_results.append((td, d_rows, adj_map))
    else:
        for td in days_1y:
            ret_td, d_rows, adj_map, err = _fetch_day(td)
            if err:
                warnings.append(err)
            elif d_rows and adj_map:
                day_results.append((ret_td, d_rows, adj_map))

    day_results.sort(key=lambda x: x[0])
    agg: dict[str, list[float]] = {}
    for _td, d_rows, adj_map in day_results:
        for r in d_rows:
            sym = str(r.get("ts_code") or "").strip().upper()
            if not sym:
                continue
            af = adj_map.get(sym)
            if af is None or af <= 0:
                continue
            hi = _finite_float(r.get("high"))
            lo = _finite_float(r.get("low"))
            if hi is None or lo is None or hi <= 0 or lo <= 0:
                continue
            hfq_hi = hi * af
            hfq_lo = lo * af
            st = agg.get(sym)
            if st is None:
                agg[sym] = [hfq_hi, hfq_lo, af, 1.0]
            else:
                if hfq_hi > st[0]:
                    st[0] = hfq_hi
                if hfq_lo < st[1]:
                    st[1] = hfq_lo
                st[2] = af
                st[3] += 1.0

    stocks_out: dict[str, dict[str, float]] = {}
    for sym, (max_hi, min_lo, latest_af, cnt) in agg.items():
        if latest_af > 0 and cnt >= 2:
            stocks_out[sym] = {
                "high_52w": round(max_hi / latest_af, 4),
                "low_52w": round(min_lo / latest_af, 4),
                "days": int(cnt),
            }

    days_loaded = len(day_results)
    if cache_path and stocks_out:
        atomic_write_json(
            cache_path,
            {"as_of": as_of_iso[:10], "days_loaded": days_loaded, "stocks": stocks_out},
        )
    return stocks_out, days_loaded
_SNAPSHOT_CACHE_VERSION = 5
_MIN_PE_PB_5Y_SAMPLES = 36
_MIN_52W_DAILY_SESSIONS = 180
_MIN_FORENSICS_CORE_POINTS = 3
_GATE_SEVERITY_ORDER: dict[str, int] = {
    "PASS": 0,
    "WATCH": 1,
    "REDUCE": 2,
    "VETO": 3,
}
_RISK_SEVERITY_TO_GATE: dict[str, str] = {
    "critical": "VETO",
    "high": "REDUCE",
    "medium": "WATCH",
}
_INTEREST_BEARING_DEBT_FIELDS = (
    "st_borr",
    "lt_borr",
    "non_cur_liab_due_1y",
    "bond_payable",
    "lease_liab",
    "st_bonds_payable",
)


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _clip_opt(val: float | None, lo: float, hi: float) -> float | None:
    if val is None or isinstance(val, bool) or not math.isfinite(val):
        return None
    return max(lo, min(hi, float(val)))


def _norm_ymd(raw: Any) -> str:
    s = str(raw or "").strip().replace("-", "").replace("/", "")
    digits = "".join(ch for ch in s if ch.isdigit())
    return digits[:8] if len(digits) >= 8 else ""


def _fmt_iso(ymd: str) -> str | None:
    d = _norm_ymd(ymd)
    if len(d) == 8:
        return f"{d[:4]}-{d[4:6]}-{d[6:8]}"
    return None


def _annualization_factor(end_date_ymd: str) -> float:
    mm = _norm_ymd(end_date_ymd)[4:6]
    return {"03": 4.0, "06": 2.0, "09": 4.0 / 3.0, "12": 1.0}.get(mm, 1.0)


def _recent_report_periods(as_of_iso: str, count: int = 8) -> list[str]:
    """Return candidate YYYYMMDD report period ends descending up to as_of_iso."""
    d = require_iso_date(as_of_iso[:10], field_name="as_of")
    out: list[str] = []
    y = d.year
    for year in range(y, y - 4, -1):
        for mmdd in ("1231", "0930", "0630", "0331"):
            cand = f"{year}{mmdd}"
            if cand <= d.strftime("%Y%m%d"):
                out.append(cand)
    return out[: max(count, 8)]


def _percentile_rank(
    current: float | None,
    history: list[float],
    *,
    min_samples: int = _MIN_PE_PB_5Y_SAMPLES,
) -> float | None:
    if current is None or not math.isfinite(current) or len(history) < min_samples:
        return None
    valid = [x for x in history if math.isfinite(x)]
    if len(valid) < min_samples:
        return None
    below_or_eq = sum(1 for x in valid if x <= current)
    return round(below_or_eq / len(valid), 4)


def _update_flag_rank(row: dict[str, Any]) -> int:
    """Unified restatement preference matching TushareProvider (1 restated > 0 original)."""
    return parse_update_flag(row.get("update_flag"), default=0)


def _index_pit_by_stock_end(
    rows: list[dict[str, Any]],
    cutoff_ymd: str,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Index PIT-visible rows by ``(ts_code, end_date)``, preferring latest restatement."""
    idx: dict[tuple[str, str], dict[str, Any]] = {}
    for r in rows:
        ts_code = str(r.get("ts_code") or "").strip().upper()
        rt = r.get("report_type")
        if rt is not None and str(rt).strip() not in ("", "1"):
            continue
        end = _norm_ymd(r.get("end_date"))
        ann = _norm_ymd(r.get("f_ann_date") or r.get("ann_date"))
        if not ts_code or not end or not ann or ann > cutoff_ymd:
            continue
        uf = _update_flag_rank(r)
        key = (ts_code, end)
        prev = idx.get(key)
        if prev is None or (uf, ann) >= (int(prev["_uf"]), str(prev["_ann"])):
            idx[key] = {**r, "_end": end, "_ann": ann, "_uf": uf}
    return idx


def _query_period_table(
    tp: TushareProvider,
    vip_api: str,
    period: str,
    fields: str,
    warnings: list[str],
    *,
    report_type: str | None = None,
    split_update_flag: bool = True,
) -> list[dict[str, Any]]:
    """Query a Tushare ``*_vip`` period endpoint with optional ``report_type`` and ``update_flag`` splitting."""
    base_params: dict[str, Any] = {"period": period}
    if report_type is not None:
        base_params["report_type"] = report_type

    if not split_update_flag:
        try:
            return tp.query_table(vip_api, base_params, fields=fields, ttl_seconds=43200)
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"{vip_api}({period}) unavailable: {exc}")
            return []

    out: list[dict[str, Any]] = []
    for uf in ("0", "1"):
        params = {**base_params, "update_flag": uf}
        try:
            out.extend(tp.query_table(vip_api, params, fields=fields, ttl_seconds=43200))
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"{vip_api}({period}, update_flag={uf}) unavailable: {exc}")
    return out


def _candidate_from_dict(row: dict[str, Any]) -> SevenTrackCandidateInput:
    """Rehydrate a ``SevenTrackCandidateInput`` from cached JSON cleanly."""
    data = dict(row)
    for tup_field in ("evr_gate_reasons", "risk_monitor_alerts"):
        val = data.get(tup_field)
        if isinstance(val, list):
            data[tup_field] = tuple(str(x) for x in val)
        elif val is None:
            data[tup_field] = ()
    return SevenTrackCandidateInput(**data)


def _worst_gate(a: str | None, b: str | None) -> str:
    """Combine two gate actions taking the stricter verdict (VETO > REDUCE > WATCH > PASS)."""
    na = str(a or "").strip().upper()
    nb = str(b or "").strip().upper()
    ra = _GATE_SEVERITY_ORDER.get(na, -1)
    rb = _GATE_SEVERITY_ORDER.get(nb, -1)
    if ra < 0 and rb < 0:
        return "NOT_EVALUATED"
    if ra >= rb:
        return na if ra >= 0 else nb
    return nb


def _count_consecutive_negative_fy(
    inc_by_se: dict[tuple[str, str], dict[str, Any]],
    ts_code: str,
    cur_end: str,
) -> int | None:
    """Count consecutive trailing annual (1231) net-profit losses <= cur_end."""
    fy_ends = sorted(
        (end for (tk, end) in inc_by_se if tk == ts_code and end.endswith("1231") and end <= cur_end),
        reverse=True,
    )
    if not fy_ends:
        return None
    neg_years = 0
    for idx, end in enumerate(fy_ends):
        ni = _finite_float(inc_by_se[(ts_code, end)].get("n_income_attr_p"))
        if ni is None:
            return None if idx == 0 else neg_years
        if ni < 0:
            neg_years += 1
        else:
            break
    return neg_years


def _evaluate_stock_evr_gate(
    *,
    ts_code: str,
    name: str,
    industry: str,
    is_st: bool,
    cur_end: str,
    eff_as_of: str,
    stock_ends: list[str],
    fi_by_se: dict[tuple[str, str], dict[str, Any]],
    inc_by_se: dict[tuple[str, str], dict[str, Any]],
    bs_by_se: dict[tuple[str, str], dict[str, Any]],
    cf_by_se: dict[tuple[str, str], dict[str, Any]],
    rev_ttm: float | None,
    dedt_yoy: float | None,
    ocf_to_ni: float | None,
    gw_to_eq: float | None,
    parent_eq: float | None,
    forensics_preset: str,
    rm_evaluator: RuleEvaluator,
    rm_registry: FeatureRegistry,
    rm_rules: list[dict[str, Any]],
    external_rm_features: Mapping[str, Any] | None = None,
) -> tuple[str, float | None, tuple[str, ...], tuple[str, ...]]:
    """Run real financial forensics + fundamental risk_monitor rules for one stock.

    Returns ``(gate_action, fragility_score, gate_reasons, risk_monitor_alerts)``.
    """
    # 1. Build aligned PIT fs_rows history <= cur_end for forensics engine
    fs_rows: list[dict[str, Any]] = []
    for end in sorted(e for e in stock_ends if e <= cur_end):
        k = (ts_code, end)
        inc_r = inc_by_se.get(k)
        bs_r = bs_by_se.get(k)
        cf_r = cf_by_se.get(k)
        fi_r = fi_by_se.get(k)
        if not inc_r and not bs_r:
            continue
        iso_d = _fmt_iso(end)
        if not iso_d:
            continue
        rev_v = _finite_float((inc_r or {}).get("revenue"))
        if rev_v is None:
            rev_v = _finite_float((inc_r or {}).get("total_revenue"))
        fs_rows.append(
            {
                "date": iso_d,
                "revenue": rev_v,
                "revenue_yoy": _finite_float((fi_r or {}).get("tr_yoy")),
                "net_income": _finite_float((inc_r or {}).get("n_income_attr_p")),
                "operating_cash_flow": _finite_float((cf_r or {}).get("n_cashflow_act")),
                "capex": (
                    abs(capex_v)
                    if (capex_v := _finite_float((cf_r or {}).get("c_pay_acq_const_fiolta"))) is not None
                    else None
                ),
                "credit_impairment_loss": (
                    abs(imp_v)
                    if (imp_v := _finite_float((inc_r or {}).get("credit_impa_loss"))) is not None
                    else None
                ),
                "interest_expense": (
                    abs(ie_v)
                    if (ie_v := _finite_float((inc_r or {}).get("int_exp"))) is not None
                    else None
                ),
                "interest_income": (
                    abs(ii_v)
                    if (ii_v := _finite_float((inc_r or {}).get("int_inc"))) is not None
                    else None
                ),
                "cash": _finite_float((bs_r or {}).get("money_cap")),
                "short_loan": _finite_float((bs_r or {}).get("st_borr")),
                "noncurrent_liab_1year": _finite_float((bs_r or {}).get("non_cur_liab_due_1y")),
                "long_loan": _finite_float((bs_r or {}).get("lt_borr")),
                "bonds_payable": _finite_float((bs_r or {}).get("bond_payable")),
                "total_assets": _finite_float((bs_r or {}).get("total_assets")),
                "total_liabilities": _finite_float((bs_r or {}).get("total_liab")),
                "total_parent_equity": _finite_float((bs_r or {}).get("total_hldr_eqy_exc_min_int")),
                "receivables": _finite_float((bs_r or {}).get("accounts_receiv")),
                "other_receivables": _finite_float((bs_r or {}).get("oth_receiv")),
                "inventory": _finite_float((bs_r or {}).get("inventories")),
                "goodwill": _finite_float((bs_r or {}).get("goodwill")),
            }
        )

    # Extract optional external risk_monitor signals usable by forensics (pledge / insider / ST)
    ext_map = dict(external_rm_features or {})
    rm_payload_for_forensics: dict[str, Any] = {}
    if "equity_pledge_ratio_pct" in ext_map:
        rm_payload_for_forensics["equity_pledge_ratio_pct"] = ext_map["equity_pledge_ratio_pct"]
    elif "pledge_ratio_controlling_shareholder" in ext_map:
        pv = _finite_float(ext_map["pledge_ratio_controlling_shareholder"])
        if pv is not None:
            rm_payload_for_forensics["equity_pledge_ratio_pct"] = pv * 100.0 if pv <= 1.0 else pv
    if "insider_net_sell_intensity" in ext_map:
        rm_payload_for_forensics["insider_net_sell_intensity"] = ext_map["insider_net_sell_intensity"]
    if "st_delist_risk_score" in ext_map:
        rm_payload_for_forensics["st_delist_risk_score"] = ext_map["st_delist_risk_score"]

    forensics_action: str | None = None
    fragility_score: float | None = None
    gate_reasons: list[str] = []

    if fs_rows:
        bundle = {
            "code": ts_code.split(".")[0],
            "secucode": ts_code,
            "name": name,
            "industry_name": industry,
            "provider": "tushare_market_snapshot",
            "fs_rows": fs_rows,
        }
        forensics_input = assemble_forensics_input(
            bundle,
            as_of_date=eff_as_of,
            risk_monitor_payload=rm_payload_for_forensics or None,
            compute_trend=len(fs_rows) >= 5,
        )
        points, score, details = compute_fragility_score(forensics_input)
        gate_dict = build_forensics_gate(
            forensics_input, score, details, preset=forensics_preset
        )
        fragility_score = float(gate_dict["fragility_score"])
        raw_action = str(gate_dict["gate_action"]).upper()

        # Guard against sparse data silently passing: require >= _MIN_FORENSICS_CORE_POINTS
        # signals to certify PASS, while always honoring VETO/REDUCE/WATCH triggers.
        if raw_action == "PASS" and len(points) < _MIN_FORENSICS_CORE_POINTS:
            forensics_action = None
            gate_reasons.append(f"forensics:insufficient_signals({len(points)})")
        else:
            forensics_action = raw_action
            for r in gate_dict.get("veto_reasons") or []:
                gate_reasons.append(f"forensics:{r}")
            for c in gate_dict.get("combo_triggers") or []:
                gate_reasons.append(f"forensics_combo:{c}")
            if raw_action in {"WATCH", "REDUCE"} and not gate_reasons:
                drivers = ",".join(gate_dict.get("top_drivers") or [])
                gate_reasons.append(f"forensics:{raw_action}(score={fragility_score:.1f},{drivers})")
            elif raw_action == "PASS" and fragility_score >= 10.0 and not gate_reasons:
                drivers = ",".join(gate_dict.get("top_drivers") or [])
                if drivers:
                    gate_reasons.append(f"forensics:note(score={fragility_score:.1f},{drivers})")

    # 2. Run fundamental risk_monitor rules on aligned PIT features (+ optional external features)
    code6 = ts_code.split(".")[0]
    if code6.startswith(("8", "4", "92")):
        rev_threshold = 5e7
    elif code6.startswith(("30", "68")):
        rev_threshold = 1e8
    else:
        rev_threshold = 3e8
    neg_fy_years = _count_consecutive_negative_fy(inc_by_se, ts_code, cur_end)
    raw_rm_feats: dict[str, Any] = {
        "st_flag": FeatureValue(value=bool(is_st), as_of=eff_as_of, source="tushare_stock_basic"),
    }
    if parent_eq is not None:
        raw_rm_feats["net_assets_negative"] = FeatureValue(
            value=bool(parent_eq <= 0.0), as_of=eff_as_of, source="tushare_balancesheet_vip"
        )
    if neg_fy_years is not None:
        raw_rm_feats["net_profit_negative_years"] = FeatureValue(
            value=neg_fy_years, as_of=eff_as_of, source="tushare_income_vip"
        )
    if rev_ttm is not None:
        raw_rm_feats["operating_revenue_below_threshold"] = FeatureValue(
            value=bool(rev_ttm < rev_threshold), as_of=eff_as_of, source="tushare_income_vip"
        )
    if gw_to_eq is not None:
        raw_rm_feats["goodwill_to_equity"] = FeatureValue(
            value=gw_to_eq, as_of=eff_as_of, source="tushare_balancesheet_vip"
        )
    if dedt_yoy is not None:
        raw_rm_feats["profit_growth_yoy"] = FeatureValue(
            value=dedt_yoy / 100.0, as_of=eff_as_of, source="tushare_fina_indicator_vip"
        )
    if ocf_to_ni is not None:
        raw_rm_feats["cashflow_to_netprofit_ttm"] = FeatureValue(
            value=ocf_to_ni, as_of=eff_as_of, source="tushare_cashflow_vip"
        )
    for ext_k, ext_v in ext_map.items():
        raw_rm_feats[ext_k] = (
            ext_v
            if isinstance(ext_v, FeatureValue)
            else FeatureValue(value=ext_v, as_of=eff_as_of, source="external_risk_monitor")
        )

    expanded_rm = rm_registry.expand_feature_map(raw_rm_feats)
    rm_action: str | None = None
    rm_alerts: list[str] = []
    for rule in rm_rules:
        res = rm_evaluator.evaluate_rule(
            rule,
            security_id=ts_code,
            as_of_date=eff_as_of,
            raw_features=expanded_rm,
            pre_expanded=True,
        )
        if res.triggered:
            sev = str(res.severity or "").lower()
            mapped = _RISK_SEVERITY_TO_GATE.get(sev, "WATCH")
            rm_action = _worst_gate(rm_action, mapped)
            rm_alerts.append(f"{res.rule_id}:{sev}")
            gate_reasons.append(f"risk_monitor:{res.rule_id}({sev})")

    combined = _worst_gate(forensics_action, rm_action)
    return combined, fragility_score, tuple(gate_reasons), tuple(rm_alerts)


def _load_or_update_val_history(
    tp: TushareProvider,
    *,
    open_days: list[str],
    cache_path: Path | None,
    warnings: list[str],
    as_of_iso: str | None = None,
    max_monthly_fetches: int = 60,
    max_fetches: int | None = None,
) -> dict[str, Any]:
    """Load cached 5Y monthly valuation history and fetch missing month-end dates.

    Uses PIT-safe dated storage (``schema_version: 2``) mapping each stock's
    ``pe`` / ``pb`` / ``px`` by ``YYYYMMDD`` trade date and strictly filters
    returned series to the 60-month ``sample_dates`` window ``<= cutoff_ymd`` so
    running an earlier historical ``as_of`` after a newer run in the same
    ``cache_dir`` can never leak future valuation points.
    """
    if not open_days:
        return {"schema_version": 2, "_dates": [], "stocks": {}}

    cutoff_ymd = as_of_iso[:10].replace("-", "") if as_of_iso else max(open_days)
    eligible_days = [td for td in open_days if td <= cutoff_ymd]
    if not eligible_days:
        return {"schema_version": 2, "_dates": [], "stocks": {}}

    by_ym: dict[str, str] = {}
    for td in eligible_days:
        by_ym[td[:6]] = td
    sample_dates = sorted(by_ym.values())[-60:]
    sample_set = set(sample_dates)
    cutoff_dt = require_iso_date(cutoff_ymd, field_name="cutoff_ymd")
    one_year_ago = (cutoff_dt - dt.timedelta(days=365)).strftime("%Y%m%d")

    existing_dates: set[str] = set()
    dated_stocks: dict[str, dict[str, dict[str, float]]] = {}

    if cache_path and cache_path.exists():
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                if raw.get("schema_version") == 2 and isinstance(raw.get("dated_stocks"), dict):
                    existing_dates = {str(d) for d in (raw.get("_dates") or []) if str(d)}
                    dated_stocks = raw["dated_stocks"]
                else:
                    # Legacy v1 undated cache: only safe to reuse read-only if it contains
                    # zero dates beyond cutoff_ymd and already covers all sample_dates.
                    legacy_dates = [str(d) for d in (raw.get("_dates") or []) if str(d)]
                    has_future = any(d > cutoff_ymd for d in legacy_dates)
                    if not has_future and sample_set.issubset(set(legacy_dates)):
                        active_legacy = [d for d in sample_dates if d in set(legacy_dates)]
                        months_available = len(active_legacy)
                        if months_available < _MIN_PE_PB_5Y_SAMPLES:
                            warnings.append(
                                f"5Y 估值历史仅 {months_available} 个月（不足 {_MIN_PE_PB_5Y_SAMPLES} 个月门槛），"
                                "pe_pct_5y/pb_pct_5y 已置空避免误标为 5Y 分位。"
                            )
                        elif months_available < 60:
                            warnings.append(
                                f"5Y 估值历史当前覆盖 {months_available}/60 个月，分位基于已有样本计算。"
                            )
                        return {
                            "_dates": active_legacy,
                            "stocks": raw.get("stocks") or {},
                        }
                    # Otherwise discard undated v1 payload and rebuild clean dated v2 cache.
        except (OSError, ValueError, json.JSONDecodeError):
            existing_dates = set()
            dated_stocks = {}

    missing_dates = [d for d in sample_dates if d not in existing_dates]
    limit = max(0, int(max_fetches if max_fetches is not None else max_monthly_fetches))
    to_fetch = missing_dates[-limit:] if limit > 0 else []

    fetched_any = False
    for td in to_fetch:
        try:
            rows = tp.query_table(
                "daily_basic",
                {"trade_date": td},
                fields="ts_code,close,pe_ttm,pb",
                ttl_seconds=86400 * 30,
            )
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"daily_basic history({td}) skipped: {exc}")
            continue
        if not rows:
            continue
        existing_dates.add(td)
        fetched_any = True
        for r in rows:
            sym = str(r.get("ts_code") or "").strip().upper()
            if not sym:
                continue
            entry = dated_stocks.setdefault(sym, {"pe": {}, "pb": {}, "px": {}})
            pe = _finite_float(r.get("pe_ttm"))
            pb = _finite_float(r.get("pb"))
            px = _finite_float(r.get("close"))
            if pe is not None and pe > 0:
                entry["pe"][td] = round(pe, 3)
            if pb is not None and pb > 0:
                entry["pb"][td] = round(pb, 3)
            if px is not None and px > 0:
                entry["px"][td] = round(px, 3)

    if fetched_any and cache_path:
        persisted = {
            "schema_version": 2,
            "_dates": sorted(existing_dates),
            "dated_stocks": dated_stocks,
        }
        atomic_write_json(cache_path, persisted, indent=None, trailing_newline=False)

    active_dates = [d for d in sample_dates if d in existing_dates]
    months_available = len(active_dates)
    if months_available < _MIN_PE_PB_5Y_SAMPLES:
        warnings.append(
            f"5Y 估值历史仅 {months_available} 个月（不足 {_MIN_PE_PB_5Y_SAMPLES} 个月门槛），"
            "pe_pct_5y/pb_pct_5y 已置空避免误标为 5Y 分位。"
        )
    elif months_available < 60:
        warnings.append(
            f"5Y 估值历史当前覆盖 {months_available}/60 个月，分位基于已有样本计算。"
        )

    stocks_out: dict[str, dict[str, list[float]]] = {}
    for sym, series in dated_stocks.items():
        pe_map = series.get("pe") or {}
        pb_map = series.get("pb") or {}
        px_map = series.get("px") or {}
        pe_vals = [float(pe_map[d]) for d in active_dates if d in pe_map]
        pb_vals = [float(pb_map[d]) for d in active_dates if d in pb_map]
        px_vals = [
            float(px_map[d])
            for d in active_dates
            if d in px_map and one_year_ago <= d <= cutoff_ymd
        ]
        if pe_vals or pb_vals or px_vals:
            stocks_out[sym] = {"pe": pe_vals, "pb": pb_vals, "px_52w": px_vals}

    return {"schema_version": 2, "_dates": active_dates, "stocks": stocks_out}


def _load_or_update_daily_adj_52w(
    tp: TushareProvider,
    *,
    as_of_iso: str,
    latest_td: str,
    open_days: list[str],
    cache_path: Path | None,
    warnings: list[str],
) -> tuple[dict[str, dict[str, Any]], int]:
    """Build trailing 52-week forward-adjusted (``qfq``) daily high/low range per stock.

    Caches raw per-day ``[high, low, close, adj_factor]`` tuples keyed by trade_date so
    subsequent weekly runs fetch only newly elapsed sessions. Returns ``(by_stock, n_days)``.
    """
    one_year_ago = (require_iso_date(as_of_iso[:10], field_name="as_of") - dt.timedelta(days=365)).strftime("%Y%m%d")
    target_days = [td for td in open_days if one_year_ago <= td <= latest_td]
    if not target_days:
        return {}, 0

    day_cache: dict[str, dict[str, list[float]]] = {}
    if cache_path and cache_path.exists():
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("days"), dict):
                day_cache = raw["days"]
        except (OSError, ValueError, json.JSONDecodeError):
            day_cache = {}

    missing_days = [td for td in target_days if td not in day_cache]
    fetched_any = False
    fetched_since_flush = 0
    total_missing = len(missing_days)
    if total_missing >= 20:
        print(
            f"[evr] 52W qfq daily cache: fetching {total_missing} missing trading sessions...",
            file=sys.stderr,
            flush=True,
        )
    for idx, td in enumerate(missing_days, 1):
        try:
            bars = tp.query_table(
                "daily",
                {"trade_date": td},
                fields="ts_code,high,low,close",
                ttl_seconds=86400 * 30,
            )
            factors = tp.query_table(
                "adj_factor",
                {"trade_date": td},
                fields="ts_code,adj_factor",
                ttl_seconds=86400 * 30,
            )
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"daily/adj_factor({td}) skipped: {exc}")
            continue
        if not bars:
            continue
        fac_map: dict[str, float] = {}
        for f in factors or []:
            sym = str(f.get("ts_code") or "").strip().upper()
            fv = _finite_float(f.get("adj_factor"))
            if sym and fv is not None and fv > 0:
                fac_map[sym] = fv
        if not fac_map:
            continue
        packed: dict[str, list[float]] = {}
        for b in bars:
            sym = str(b.get("ts_code") or "").strip().upper()
            hi = _finite_float(b.get("high"))
            lo = _finite_float(b.get("low"))
            cl = _finite_float(b.get("close"))
            fv = fac_map.get(sym)
            if sym and hi is not None and lo is not None and cl is not None and fv is not None and hi > 0 and lo > 0:
                packed[sym] = [round(hi, 4), round(lo, 4), round(cl, 4), round(fv, 6)]
        if packed:
            day_cache[td] = packed
            fetched_any = True
            fetched_since_flush += 1
            if cache_path and fetched_since_flush >= 25:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_json(cache_path, {"days": day_cache}, indent=None, trailing_newline=False)
                fetched_since_flush = 0
        if total_missing >= 20 and (idx % 25 == 0 or idx == total_missing):
            print(
                f"[evr] 52W qfq daily cache: {idx}/{total_missing} sessions fetched (latest={td})",
                file=sys.stderr,
                flush=True,
            )

    target_set = set(target_days)
    day_cache = {td: rows for td, rows in day_cache.items() if td in target_set}
    if fetched_any and cache_path:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(cache_path, {"days": day_cache}, indent=None, trailing_newline=False)

    valid_days = sorted(day_cache.keys())
    if len(valid_days) < _MIN_52W_DAILY_SESSIONS:
        warnings.append(
            f"52周日频复权行情仅覆盖 {len(valid_days)} 个交易日（不足 {_MIN_52W_DAILY_SESSIONS} 日），"
            "high_52w/low_52w/pos_52w 已置空，避免用稀疏月末采样替代真实52周位置。"
        )
        return {}, len(valid_days)

    latest_factors: dict[str, float] = {}
    for td in valid_days:
        for sym, vals in (day_cache.get(td) or {}).items():
            if len(vals) == 4 and vals[3] > 0:
                latest_factors[sym] = vals[3]
    stats: dict[str, dict[str, Any]] = {}
    for td in valid_days:
        for sym, vals in day_cache[td].items():
            if len(vals) != 4:
                continue
            hi, lo, cl, fv = vals
            lat_f = latest_factors.get(sym)
            if lat_f is None or lat_f <= 0 or fv <= 0:
                continue
            ratio = fv / lat_f
            adj_hi = hi * ratio
            adj_lo = lo * ratio
            adj_cl = cl * ratio
            rec = stats.get(sym)
            if rec is None:
                stats[sym] = {
                    "high": adj_hi,
                    "low": adj_lo,
                    "last_close": adj_cl,
                    "sessions": 1,
                }
            else:
                rec["high"] = max(rec["high"], adj_hi)
                rec["low"] = min(rec["low"], adj_lo)
                rec["last_close"] = adj_cl
                rec["sessions"] += 1

    return stats, len(valid_days)


def _compute_ttm_or_annualized(
    table_by_se: dict[tuple[str, str], dict[str, Any]],
    ts_code: str,
    cur_end: str,
    field: str,
    *,
    alt_field: str | None = None,
) -> tuple[float | None, bool]:
    """Compute exact TTM flow value (``YTD_t + FY_{t-1} - YTD_{t-1}``) if aligned rows exist.

    Falls back to simple annualization (``YTD_t * ann_mult``) when prior-year full/same-quarter
    components are unavailable. Returns ``(value, used_ttm)``.
    """
    cur_row = table_by_se.get((ts_code, cur_end))
    if not cur_row:
        return None, False

    def _get(row: dict[str, Any]) -> float | None:
        v = _finite_float(row.get(field))
        if v is None and alt_field:
            v = _finite_float(row.get(alt_field))
        return v

    cur_val = _get(cur_row)
    if cur_val is None:
        return None, False
    if len(cur_end) == 8 and cur_end[4:8] == "1231":
        return cur_val, True

    if len(cur_end) == 8 and cur_end[:4].isdigit():
        prev_year = int(cur_end[:4]) - 1
        prev_fy = f"{prev_year}1231"
        prev_sq = f"{prev_year}{cur_end[4:8]}"
        fy_row = table_by_se.get((ts_code, prev_fy))
        sq_row = table_by_se.get((ts_code, prev_sq))
        fy_val = _get(fy_row) if fy_row else None
        sq_val = _get(sq_row) if sq_row else None
        if fy_val is not None and sq_val is not None:
            return cur_val + fy_val - sq_val, True

    return cur_val * _annualization_factor(cur_end), False


def _single_quarter_dedt(
    fi_by_se: Mapping[tuple[str, str], Mapping[str, Any]],
    ts_code: str,
    end_ymd: str,
) -> float | None:
    """Return single-quarter deducted net profit, deriving from YTD profit_dedt when needed."""
    row = fi_by_se.get((ts_code, end_ymd)) or {}
    q_direct = _finite_float(row.get("q_dtprofit"))
    if q_direct is not None:
        return q_direct
    cur_ytd = _finite_float(row.get("profit_dedt"))
    if cur_ytd is None or len(end_ymd) != 8:
        return None
    mm = end_ymd[4:6]
    yr = end_ymd[:4]
    if mm == "03":
        return cur_ytd
    prior_end = {"06": f"{yr}0331", "09": f"{yr}0630", "12": f"{yr}0930"}.get(mm)
    if not prior_end:
        return None
    prev_row = fi_by_se.get((ts_code, prior_end)) or {}
    prev_ytd = _finite_float(prev_row.get("profit_dedt"))
    if prev_ytd is None:
        return None
    return cur_ytd - prev_ytd


def _load_or_fetch_pledge_map(
    tp: TushareProvider,
    *,
    as_of_iso: str,
    latest_td: str,
    cache_path: Path | None,
    warnings: list[str],
) -> dict[str, float]:
    """Load cached market-wide equity pledge ratios or query recent weekly pledge_stat snapshot."""
    if cache_path and cache_path.exists():
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("pledge_map"), dict):
                out: dict[str, float] = {}
                for k, v in raw["pledge_map"].items():
                    fv = _finite_float(v)
                    if fv is not None and 0.0 <= fv <= 100.0:
                        out[str(k).strip().upper()] = fv
                if out:
                    return out
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            pass

    ref_ymd = _norm_ymd(latest_td) or _norm_ymd(as_of_iso)
    if len(ref_ymd) != 8:
        return {}
    try:
        ref_dt = dt.date(int(ref_ymd[:4]), int(ref_ymd[4:6]), int(ref_ymd[6:8]))
    except ValueError:
        return {}

    # Try weekly Friday/Sunday end dates first, then remaining days within the last 21 days.
    all_dates = [ref_dt - dt.timedelta(days=k) for k in range(22)]
    ordered_dates = [d for d in all_dates if d.weekday() in (4, 6)] + [
        d for d in all_dates if d.weekday() not in (4, 6)
    ]

    last_err: str | None = None
    matched_end_date: str | None = None
    pledge_map: dict[str, float] = {}
    for d in ordered_dates:
        ed = d.strftime("%Y%m%d")
        try:
            rows = tp.query_table(
                "pledge_stat",
                {"end_date": ed},
                fields="ts_code,end_date,pledge_ratio",
                ttl_seconds=43200,
            )
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)
            break
        if rows:
            matched_end_date = ed
            for r in rows:
                tk = str(r.get("ts_code") or "").strip().upper()
                rv = _finite_float(r.get("pledge_ratio"))
                if tk and rv is not None and 0.0 <= rv <= 100.0:
                    pledge_map[tk] = rv
            if pledge_map:
                break

    if not pledge_map:
        if last_err:
            warnings.append(f"pledge_stat batch unavailable: {last_err}")
        else:
            warnings.append("pledge_stat batch returned no rows in last 21d")
        return {}

    if cache_path:
        atomic_write_json(
            cache_path,
            {
                "as_of": as_of_iso[:10],
                "end_date": matched_end_date,
                "count": len(pledge_map),
                "pledge_map": pledge_map,
            },
            indent=None,
            trailing_newline=False,
        )
    return pledge_map


def build_ashare_market_snapshot(
    as_of: str | None = None,
    *,
    tushare_provider: TushareProvider | None = None,
    tushare_token: str | None = None,
    cache_dir: str | Path | None = None,
    exclude_financial: bool = True,
    exclude_real_estate: bool = True,
    fetch_val_history: bool = True,
    fetch_daily_52w: bool = True,
    fetch_pledge_stat: bool = True,
    max_monthly_fetches: int = 60,
    evaluate_evr_gates: bool = True,
    run_forensic_pre_gate: bool | None = None,
    forensics_preset: str = "standard",
    risk_monitor_features: Mapping[str, Mapping[str, Any]] | None = None,
    evr_gates: Mapping[str, str] | None = None,
) -> tuple[list[SevenTrackCandidateInput], dict[str, Any]]:
    """Build a PIT-filtered full A-share cross-sectional snapshot for the 8-track screener.

    By default (``evaluate_evr_gates=True``), computes each stock's real ``evr_gate``
    using both the financial forensics engine and fundamental ``risk_monitor`` rules.
    Explicit entries in ``evr_gates`` override computed gates for those symbols.
    """
    if run_forensic_pre_gate is not None:
        evaluate_evr_gates = bool(run_forensic_pre_gate)
    eff_as_of = (as_of or shanghai_today_iso())[:10]
    cutoff_ymd = eff_as_of.replace("-", "")
    warnings: list[str] = []

    norm_evr_gates: dict[str, str] = {
        str(k).strip().upper(): str(v).strip().upper()
        for k, v in (evr_gates or {}).items()
        if str(k).strip() and v is not None and str(v).strip()
    }
    norm_rm_features: dict[str, Mapping[str, Any]] = {
        str(k).strip().upper(): v
        for k, v in (risk_monitor_features or {}).items()
        if str(k).strip() and isinstance(v, Mapping)
    }

    can_use_cache = not norm_evr_gates and not norm_rm_features
    cdir = Path(cache_dir) if cache_dir else None
    if cdir and can_use_cache:
        cdir.mkdir(parents=True, exist_ok=True)
        snap_cache = cdir / f"ashare_candidates_{eff_as_of}.json"
        if snap_cache.exists():
            try:
                cached = json.loads(snap_cache.read_text(encoding="utf-8"))
                if not isinstance(cached, dict):
                    raise ValueError("invalid snapshot cache payload")
                meta_cached = dict(cached.get("meta") or {})
                if (
                    meta_cached.get("cache_version") == _SNAPSHOT_CACHE_VERSION
                    and bool(meta_cached.get("evaluate_evr_gates", True)) == bool(evaluate_evr_gates)
                    and str(meta_cached.get("forensics_preset", "standard")) == str(forensics_preset)
                    and bool(meta_cached.get("exclude_financial", True)) == bool(exclude_financial)
                    and bool(meta_cached.get("exclude_real_estate", True)) == bool(exclude_real_estate)
                    and bool(meta_cached.get("fetch_val_history", True)) == bool(fetch_val_history)
                    and bool(meta_cached.get("fetch_daily_52w", True)) == bool(fetch_daily_52w)
                    and bool(meta_cached.get("fetch_pledge_stat", True)) == bool(fetch_pledge_stat)
                    and safe_int(meta_cached.get("max_monthly_fetches"), 60) == int(max_monthly_fetches)
                ):
                    cands = [_candidate_from_dict(row) for row in (cached.get("candidates") or [])]
                    return cands, meta_cached
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                pass

    tok = (tushare_token if tushare_token is not None else os.getenv("TUSHARE_TOKEN", "")).strip()
    tp = tushare_provider or TushareProvider(token=tok)
    if not tp.is_available:
        warnings.append("TUSHARE_TOKEN 未配置，无法拉取全市场快照。请设置环境变量 TUSHARE_TOKEN。")
        return [], {
            "cache_version": _SNAPSHOT_CACHE_VERSION,
            "evaluate_evr_gates": evaluate_evr_gates,
            "forensics_preset": forensics_preset,
            "as_of": eff_as_of,
            "trade_date": None,
            "count": 0,
            "warnings": warnings,
        }

    # 1. Resolve latest open trade date <= as_of (and 5Y open days for valuation percentiles)
    end_d = require_iso_date(eff_as_of, field_name="as_of")
    start_5y = (end_d - dt.timedelta(days=366 * 5)).strftime("%Y%m%d")
    open_days: list[str] = []
    try:
        cal_rows = tp.query_table(
            "trade_cal",
            {"exchange": "SSE", "start_date": start_5y, "end_date": cutoff_ymd, "is_open": "1"},
            fields="cal_date",
            ttl_seconds=43200,
        )
        open_days = sorted(_norm_ymd(r.get("cal_date")) for r in cal_rows if _norm_ymd(r.get("cal_date")))
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"trade_cal unavailable: {exc}")
    latest_td = open_days[-1] if open_days else cutoff_ymd

    # 2. Universe (active A-shares)
    basics = tp.query_table(
        "stock_basic",
        {"list_status": "L"},
        fields="ts_code,name,industry,list_date",
        ttl_seconds=43200,
    )
    basic_map: dict[str, dict[str, Any]] = {}
    excluded_real_estate_count = 0
    for r in basics:
        ts_code = str(r.get("ts_code") or "").strip().upper()
        if not ts_code:
            continue
        list_d = _norm_ymd(r.get("list_date"))
        if list_d and list_d > latest_td:
            continue
        ind = str(r.get("industry") or "").strip()
        if exclude_financial and ind in _FINANCIAL_INDUSTRIES:
            continue
        if exclude_real_estate and ind in _REAL_ESTATE_INDUSTRIES:
            excluded_real_estate_count += 1
            continue
        basic_map[ts_code] = r

    # 3. Current valuation & price snapshot
    db_rows = tp.query_table(
        "daily_basic",
        {"trade_date": latest_td},
        fields="ts_code,close,pe_ttm,pb,ps_ttm,dv_ttm,total_mv",
        ttl_seconds=14400,
    )
    if not db_rows and as_of is None and latest_td == cutoff_ymd and len(open_days) >= 2:
        prev_dt = parse_iso_date(open_days[-2])
        previous = prev_dt.isoformat() if prev_dt is not None else eff_as_of
        cands, meta = build_ashare_market_snapshot(
            previous,
            tushare_provider=tp,
            cache_dir=cache_dir,
            exclude_financial=exclude_financial,
            exclude_real_estate=exclude_real_estate,
            fetch_val_history=fetch_val_history,
            fetch_daily_52w=fetch_daily_52w,
            fetch_pledge_stat=fetch_pledge_stat,
            max_monthly_fetches=max_monthly_fetches,
            evaluate_evr_gates=evaluate_evr_gates,
            forensics_preset=forensics_preset,
            risk_monitor_features=risk_monitor_features,
            evr_gates=evr_gates,
        )
        meta["warnings"] = [*meta.get("warnings", []), f"{eff_as_of} 日行情尚不可用，采用 {previous} 快照。"]
        return cands, meta
    if not db_rows:
        warnings.append(f"daily_basic({latest_td}) 无数据")
        return [], {
            "cache_version": _SNAPSHOT_CACHE_VERSION,
            "evaluate_evr_gates": evaluate_evr_gates,
            "forensics_preset": forensics_preset,
            "as_of": eff_as_of,
            "trade_date": latest_td,
            "count": 0,
            "warnings": warnings,
        }
    db_map: dict[str, dict[str, Any]] = {}
    for r in db_rows:
        ts_code = str(r.get("ts_code") or "").strip().upper()
        if ts_code:
            db_map[ts_code] = r

    # 4. Cached 5Y monthly PE/PB history and daily forward-adjusted 52W price range
    val_hist_stocks: dict[str, dict[str, list[float]]] = {}
    val_history_months = 0
    if fetch_val_history:
        vh_path = (cdir / "val_history_5y.json") if cdir else None
        val_hist = _load_or_update_val_history(
            tp,
            open_days=open_days,
            cache_path=vh_path,
            as_of_iso=eff_as_of,
            max_monthly_fetches=max_monthly_fetches,
            warnings=warnings,
        )
        val_hist_stocks = val_hist.get("stocks") or {}
        val_history_months = len(val_hist.get("_dates") or [])

    adj_52w_stats: dict[str, dict[str, Any]] = {}
    px_52w_daily_sessions = 0
    if fetch_daily_52w:
        d52_path = (cdir / "daily_adj_52w.json") if cdir else None
        adj_52w_stats, px_52w_daily_sessions = _load_or_update_daily_adj_52w(
            tp,
            as_of_iso=eff_as_of,
            latest_td=latest_td,
            open_days=open_days,
            cache_path=d52_path,
            warnings=warnings,
        )

    pledge_map: dict[str, float] = {}
    if fetch_pledge_stat:
        pledge_path = (cdir / f"pledge_stat_{eff_as_of}.json") if cdir else None
        pledge_map = _load_or_fetch_pledge_map(
            tp,
            as_of_iso=eff_as_of,
            latest_td=latest_td,
            cache_path=pledge_path,
            warnings=warnings,
        )

    # 5. Latest PIT financial statements across recent 8 candidate periods
    periods = _recent_report_periods(eff_as_of, count=8)
    fi_rows: list[dict[str, Any]] = []
    inc_rows: list[dict[str, Any]] = []
    bs_rows: list[dict[str, Any]] = []
    cf_rows: list[dict[str, Any]] = []

    bs_fields = ",".join(
        [
            "ts_code",
            "ann_date",
            "f_ann_date",
            "end_date",
            "report_type",
            "update_flag",
            "money_cap",
            *_INTEREST_BEARING_DEBT_FIELDS,
            "accounts_receiv",
            "oth_receiv",
            "inventories",
            "contract_liab",
            "adv_receipts",
            "goodwill",
            "total_hldr_eqy_exc_min_int",
            "total_assets",
            "total_liab",
        ]
    )

    for p in periods[:8]:
        fi_rows.extend(
            _query_period_table(
                tp,
                "fina_indicator_vip",
                p,
                "ts_code,ann_date,end_date,update_flag,profit_dedt,dt_netprofit_yoy,tr_yoy,grossprofit_margin,roic,roe,debt_to_assets,ocfps,q_dtprofit,q_dtprofit_yoy,q_netprofit_yoy",
                warnings,
                report_type=None,
                split_update_flag=True,
            )
        )
        inc_rows.extend(
            _query_period_table(
                tp,
                "income_vip",
                p,
                "ts_code,ann_date,f_ann_date,end_date,report_type,update_flag,total_revenue,revenue,n_income_attr_p,rd_exp,int_exp,int_inc,credit_impa_loss",
                warnings,
                report_type="1",
                split_update_flag=True,
            )
        )
        bs_rows.extend(
            _query_period_table(
                tp,
                "balancesheet_vip",
                p,
                bs_fields,
                warnings,
                report_type="1",
                split_update_flag=True,
            )
        )
        cf_rows.extend(
            _query_period_table(
                tp,
                "cashflow_vip",
                p,
                "ts_code,ann_date,f_ann_date,end_date,report_type,update_flag,n_cashflow_act,c_pay_acq_const_fiolta",
                warnings,
                report_type="1",
                split_update_flag=True,
            )
        )

    fi_by_se = _index_pit_by_stock_end(fi_rows, cutoff_ymd)
    inc_by_se = _index_pit_by_stock_end(inc_rows, cutoff_ymd)
    bs_by_se = _index_pit_by_stock_end(bs_rows, cutoff_ymd)
    cf_by_se = _index_pit_by_stock_end(cf_rows, cutoff_ymd)

    periods_by_stock: dict[str, set[str]] = {}
    for table_idx in (fi_by_se, inc_by_se, bs_by_se, cf_by_se):
        for ts, end in table_idx:
            periods_by_stock.setdefault(ts, set()).add(end)

    # Initialize risk_monitor evaluator & fundamental rules once for the whole snapshot
    rm_registry: FeatureRegistry | None = None
    rm_evaluator: RuleEvaluator | None = None
    rm_rules: list[dict[str, Any]] = []
    if evaluate_evr_gates:
        rm_registry = FeatureRegistry()
        rm_evaluator = RuleEvaluator(registry=rm_registry)
        rm_rules = filter_rules_by_profile(load_active_rules(), "fundamental")

    evr_gate_breakdown: dict[str, int] = {}
    risk_monitor_triggered_count = 0
    incomplete_alignment_count = 0
    ttm_flow_count = 0
    annualized_fallback_count = 0

    candidates: list[SevenTrackCandidateInput] = []
    for ts_code, basic in sorted(basic_map.items()):
        db = db_map.get(ts_code)
        if not db:
            continue
        stock_ends = sorted(periods_by_stock.get(ts_code) or (), reverse=True)
        if not stock_ends:
            continue

        # Strictly pick ONE canonical end_date per stock:
        cur_end = ""
        for end in stock_ends:
            k = (ts_code, end)
            if k in fi_by_se and k in inc_by_se and k in bs_by_se and k in cf_by_se:
                cur_end = end
                break
        if not cur_end:
            for end in stock_ends:
                k = (ts_code, end)
                if k in fi_by_se and k in inc_by_se and k in bs_by_se:
                    cur_end = end
                    break
        if not cur_end:
            incomplete_alignment_count += 1
            continue

        fi = fi_by_se.get((ts_code, cur_end), {})
        inc = inc_by_se.get((ts_code, cur_end), {})
        bs = bs_by_se.get((ts_code, cur_end), {})
        cf = cf_by_se.get((ts_code, cur_end), {})
        if not cf:
            incomplete_alignment_count += 1

        aligned_anns = [str(tbl["_ann"]) for tbl in (fi, inc, bs, cf) if tbl and tbl.get("_ann")]
        ann_iso = _fmt_iso(max(aligned_anns)) if aligned_anns else None
        prev_end = f"{int(cur_end[:4]) - 1}{cur_end[4:8]}" if len(cur_end) == 8 and cur_end[:4].isdigit() else ""

        name = str(basic.get("name") or ts_code)
        industry = str(basic.get("industry") or "")
        is_st = bool(_CN_ST_NAME_RE.search(name)) or "退" in name
        price = _finite_float(db.get("close"))
        mv_wan = _finite_float(db.get("total_mv"))
        mv_yuan = mv_wan * 1e4 if mv_wan is not None else None
        mv_yi = mv_wan / 1e4 if mv_wan is not None else None

        pe_ttm = _finite_float(db.get("pe_ttm"))
        pb = _finite_float(db.get("pb"))
        ps_ttm = _finite_float(db.get("ps_ttm"))
        dv_ttm_pct = _finite_float(db.get("dv_ttm"))

        vh = val_hist_stocks.get(ts_code) or {}
        pe_pct_5y = (
            _percentile_rank(pe_ttm, vh.get("pe") or [])
            if (pe_ttm is not None and pe_ttm > 0)
            else None
        )
        pb_pct_5y = (
            _percentile_rank(pb, vh.get("pb") or [])
            if (pb is not None and pb > 0)
            else None
        )

        d52 = adj_52w_stats.get(ts_code)
        if d52 and int(d52["sessions"]) >= _MIN_52W_DAILY_SESSIONS:
            high_52w = round(float(d52["high"]), 4)
            low_52w = round(float(d52["low"]), 4)
            adj_px = float(d52["last_close"])
            pos_52w = (
                round(max(0.0, min(1.0, (adj_px - low_52w) / (high_52w - low_52w))), 4)
                if high_52w > low_52w
                else None
            )
        else:
            high_52w = None
            low_52w = None
            pos_52w = None

        rev = _finite_float(inc.get("revenue"))
        if rev is None:
            rev = _finite_float(inc.get("total_revenue"))
        rev_ttm, rev_used_ttm = _compute_ttm_or_annualized(
            inc_by_se, ts_code, cur_end, "revenue", alt_field="total_revenue"
        )
        ni = _finite_float(inc.get("n_income_attr_p"))
        ni_ttm, ni_used_ttm = _compute_ttm_or_annualized(
            inc_by_se, ts_code, cur_end, "n_income_attr_p"
        )
        ocf = _finite_float(cf.get("n_cashflow_act"))
        ocf_ttm, ocf_used_ttm = _compute_ttm_or_annualized(
            cf_by_se, ts_code, cur_end, "n_cashflow_act"
        )
        is_ttm_flow = (ocf_ttm is None or ocf_used_ttm) and (rev_ttm is None or rev_used_ttm)
        if ocf_ttm is not None or rev_ttm is not None:
            if is_ttm_flow:
                ttm_flow_count += 1
            else:
                annualized_fallback_count += 1

        dedt = _finite_float(fi.get("profit_dedt"))
        dedt_yoy = _finite_float(fi.get("dt_netprofit_yoy"))
        rd_exp = _finite_float(inc.get("rd_exp"))

        ocf_yield_pct = (
            (ocf_ttm / mv_yuan * 100.0)
            if (ocf_ttm is not None and mv_yuan and mv_yuan > 0)
            else None
        )
        ocf_to_ni: float | None
        if (
            ocf_ttm is not None
            and ni_ttm is not None
            and ni_ttm > 0
            and ((ocf_used_ttm and ni_used_ttm) or cur_end.endswith("1231"))
        ):
            ocf_to_ni = ocf_ttm / ni_ttm
        else:
            ocf_to_ni = (ocf / ni) if (ocf is not None and ni is not None and ni > 0) else None
        rd_ratio_pct = (rd_exp / rev * 100.0) if (rd_exp is not None and rev is not None and rev > 0) else None

        cash = _finite_float(bs.get("money_cap"))
        total_debt = sum(_finite_float(bs.get(k)) or 0.0 for k in _INTEREST_BEARING_DEBT_FIELDS)
        net_cash = (cash - total_debt) if cash is not None else None
        net_cash_to_mv = (net_cash / mv_yuan) if (net_cash is not None and mv_yuan and mv_yuan > 0) else None
        parent_eq = _finite_float(bs.get("total_hldr_eqy_exc_min_int"))
        gw = _finite_float(bs.get("goodwill"))
        gw_to_eq = (gw / parent_eq) if (gw is not None and parent_eq is not None and parent_eq > 0) else None
        total_assets = _finite_float(bs.get("total_assets"))
        total_liab = _finite_float(bs.get("total_liab"))
        debt_ratio_raw = _finite_float(fi.get("debt_to_assets"))
        if total_liab is not None and total_assets is not None and total_assets > 0:
            debt_ratio = total_liab / total_assets
        elif debt_ratio_raw is not None:
            debt_ratio = debt_ratio_raw / 100.0
        else:
            debt_ratio = None

        ar = _finite_float(bs.get("accounts_receiv"))
        ar_to_rev = (ar / rev_ttm) if (ar is not None and rev_ttm is not None and rev_ttm > 0) else None
        cl = _finite_float(bs.get("contract_liab"))
        if cl is None:
            cl = _finite_float(bs.get("adv_receipts"))
        cl_to_rev = (cl / rev_ttm) if (cl is not None and rev_ttm is not None and rev_ttm > 0) else None

        prev_fi = fi_by_se.get((ts_code, prev_end), {}) if prev_end else {}
        prev_bs = bs_by_se.get((ts_code, prev_end), {}) if prev_end else {}

        gm = _finite_float(fi.get("grossprofit_margin"))
        prev_gm = _finite_float(prev_fi.get("grossprofit_margin"))
        gm_chg_pp = (gm - prev_gm) if (gm is not None and prev_gm is not None) else None

        # 4-tier single-quarter deducted net profit YoY cascade
        q_dedt_yoy = _finite_float(fi.get("q_dtprofit_yoy"))
        if q_dedt_yoy is None and prev_end:
            cur_q = _single_quarter_dedt(fi_by_se, ts_code, cur_end)
            prev_q = _single_quarter_dedt(fi_by_se, ts_code, prev_end)
            if cur_q is not None and prev_q is not None and abs(prev_q) > 0.0:
                is_yuan_micro_base = max(abs(cur_q), abs(prev_q)) >= 1e5 and abs(prev_q) < 1e6
                if not is_yuan_micro_base:
                    q_dedt_yoy = (cur_q - prev_q) / abs(prev_q) * 100.0
        if q_dedt_yoy is None:
            q_dedt_yoy = _finite_float(fi.get("q_netprofit_yoy"))

        roic_ttm_val, _ = _compute_ttm_or_annualized(fi_by_se, ts_code, cur_end, "roic")
        roic_ann = _clip_opt(roic_ttm_val, -200.0, 200.0)
        if prev_end:
            prev_roic_ttm_val, _ = _compute_ttm_or_annualized(fi_by_se, ts_code, prev_end, "roic")
            prev_roic_ann = _clip_opt(prev_roic_ttm_val, -200.0, 200.0)
        else:
            prev_roic_ann = None
        if prev_end:
            prev_roe_ttm_val, _ = _compute_ttm_or_annualized(fi_by_se, ts_code, prev_end, "roe")
            prev_roe_ann = _clip_opt(prev_roe_ttm_val, -200.0, 200.0)
        else:
            prev_roe_ann = None
        prev_ocfps = _finite_float(prev_fi.get("ocfps"))

        prev_ar = _finite_float(prev_bs.get("accounts_receiv"))
        ar_yoy_pct = (
            ((ar - prev_ar) / prev_ar * 100.0)
            if (ar is not None and prev_ar is not None and prev_ar > 0)
            else None
        )
        prev_cl = _finite_float(prev_bs.get("contract_liab"))
        if prev_cl is None:
            prev_cl = _finite_float(prev_bs.get("adv_receipts"))
        cl_yoy_pct = (
            ((cl - prev_cl) / prev_cl * 100.0)
            if (cl is not None and prev_cl is not None and prev_cl > 0)
            else None
        )

        ext_rm_for_stock: dict[str, Any] = dict(norm_rm_features.get(ts_code) or {})
        pledge_val = pledge_map.get(ts_code)
        if pledge_val is not None:
            ext_rm_for_stock.setdefault("equity_pledge_ratio_pct", pledge_val)
            ext_rm_for_stock.setdefault("pledge_ratio_controller", round(pledge_val / 100.0, 4))
            ext_rm_for_stock.setdefault(
                "pledge_ratio_controlling_shareholder", round(pledge_val / 100.0, 4)
            )

        # Real EVR gate evaluation (financial forensics + fundamental risk_monitor)
        fragility_score: float | None = None
        gate_reasons: tuple[str, ...] = ()
        rm_alerts: tuple[str, ...] = ()
        if ts_code in norm_evr_gates:
            gate_val = norm_evr_gates[ts_code]
            gate_reasons = (f"override:{gate_val}",)
        elif evaluate_evr_gates and rm_evaluator is not None and rm_registry is not None:
            gate_val, fragility_score, gate_reasons, rm_alerts = _evaluate_stock_evr_gate(
                ts_code=ts_code,
                name=name,
                industry=industry,
                is_st=is_st,
                cur_end=cur_end,
                eff_as_of=eff_as_of,
                stock_ends=stock_ends,
                fi_by_se=fi_by_se,
                inc_by_se=inc_by_se,
                bs_by_se=bs_by_se,
                cf_by_se=cf_by_se,
                rev_ttm=rev_ttm,
                dedt_yoy=dedt_yoy,
                ocf_to_ni=ocf_to_ni,
                gw_to_eq=gw_to_eq,
                parent_eq=parent_eq,
                forensics_preset=forensics_preset,
                rm_evaluator=rm_evaluator,
                rm_registry=rm_registry,
                rm_rules=rm_rules,
                external_rm_features=ext_rm_for_stock or None,
            )
        else:
            gate_val = "NOT_EVALUATED"

        evr_gate_breakdown[gate_val] = evr_gate_breakdown.get(gate_val, 0) + 1
        if rm_alerts:
            risk_monitor_triggered_count += 1

        ann_basis_val = (
            "FY_ACTUAL"
            if cur_end.endswith("1231")
            else ("TTM" if is_ttm_flow else _annualization_basis(cur_end))
        )
        val_hist_note = (
            "val_history_disabled"
            if not fetch_val_history
            else (
                f"5Y_monthly({val_history_months}m)"
                if (pe_pct_5y is not None or pb_pct_5y is not None)
                else f"insufficient_samples(<{_MIN_PE_PB_5Y_SAMPLES}m)"
            )
        )
        px_52w_src = (
            f"daily_fwd_adj({int(d52['sessions'])}d)"
            if (pos_52w is not None and d52)
            else ("daily_52w_disabled" if not fetch_daily_52w else "insufficient_sessions")
        )

        candidates.append(
            SevenTrackCandidateInput(
                ticker=ts_code,
                name=name,
                industry=industry,
                mv_yi=round(mv_yi, 2) if mv_yi is not None else None,
                evr_gate=gate_val,
                evr_fragility_score=fragility_score,
                evr_gate_reasons=gate_reasons,
                risk_monitor_alerts=rm_alerts,
                is_st=is_st,
                pe_ttm=pe_ttm,
                pb=pb,
                ps_ttm=ps_ttm,
                dv_ttm_pct=dv_ttm_pct,
                price=price,
                high_52w=high_52w,
                low_52w=low_52w,
                pos_52w=pos_52w,
                pe_pct_5y=pe_pct_5y,
                pb_pct_5y=pb_pct_5y,
                ann_date=ann_iso,
                report_period=_fmt_iso(cur_end),
                rev_yoy_pct=_clip_opt(_finite_float(fi.get("tr_yoy")), -500.0, 500.0),
                dedt_profit=dedt,
                dedt_yoy_pct=_clip_opt(dedt_yoy, -500.0, 500.0),
                q_dedt_yoy_pct=_clip_opt(q_dedt_yoy, -500.0, 500.0),
                contract_liab_yoy_pct=_clip_opt(cl_yoy_pct, -500.0, 500.0),
                contract_liab_to_rev=cl_to_rev,
                ocf=ocf,
                net_income=ni,
                ocf_yield_pct=_clip_opt(ocf_yield_pct, -100.0, 100.0),
                ocf_to_ni=_clip_opt(ocf_to_ni, -10.0, 10.0),
                gross_margin_pct=_clip_opt(gm, -100.0, 100.0),
                gross_margin_chg_pp=gm_chg_pp,
                roic_pct=roic_ann,
                prev_roic_pct=prev_roic_ann,
                prev_roe_ann_pct=prev_roe_ann,
                prev_ocfps=prev_ocfps,
                ar_yoy_pct=_clip_opt(ar_yoy_pct, -500.0, 500.0),
                ar_to_rev=ar_to_rev,
                goodwill_to_equity=gw_to_eq,
                debt_ratio=debt_ratio,
                parent_equity=parent_eq,
                net_cash=net_cash,
                net_cash_to_mv=_clip_opt(net_cash_to_mv, -5.0, 5.0),
                rd_ratio_pct=rd_ratio_pct,
                annualization_basis=ann_basis_val,
                is_seasonal_industry=_is_seasonal_industry(industry),
                val_history_note=val_hist_note,
                price_52w_source=px_52w_src,
            )
        )

    evr_gate_not_evaluated_count = evr_gate_breakdown.get("NOT_EVALUATED", 0)
    evr_gate_evaluated_count = len(candidates) - evr_gate_not_evaluated_count
    if evr_gate_not_evaluated_count > 0:
        warnings.append(
            f"{evr_gate_not_evaluated_count}/{len(candidates)} 支标的尚未完成 EVR 财务取证/风险门禁评估，"
            "evr_gate 已标记为 NOT_EVALUATED（不再默认 PASS）。"
        )
    if incomplete_alignment_count > 0:
        warnings.append(
            f"{incomplete_alignment_count} 支标的在最新对齐报告期缺少部分财务报表（未跨期拼接）。"
        )
    if annualized_fallback_count > 0:
        warnings.append(
            f"{annualized_fallback_count} 支标的因缺少上年度同期/年报数据，营收或现金流使用季节性简化年化。"
        )

    coverage_fields = (
        "q_dedt_yoy_pct",
        "annualization_basis",
        "val_history_note",
        "price_52w_source",
        "ocf_to_ni",
    )
    field_coverage_pct: dict[str, float] = {}
    if candidates:
        n_cands = len(candidates)
        for fname in coverage_fields:
            non_null = sum(1 for c in candidates if getattr(c, fname) is not None)
            field_coverage_pct[fname] = round(non_null / n_cands * 100.0, 2)
        if n_cands >= 50:
            for fname in (
                "q_dedt_yoy_pct",
                "annualization_basis",
                "val_history_note",
                "price_52w_source",
            ):
                if field_coverage_pct.get(fname, 0.0) < 80.0:
                    warnings.append(
                        f"data_contract_warning: {fname} coverage dropped to "
                        f"{field_coverage_pct[fname]:.1f}% (<80.0%); check upstream provider fields."
                    )
            if fetch_pledge_stat and len(pledge_map) == 0:
                warnings.append(
                    "data_contract_warning: pledge_stat coverage is 0 while fetch_pledge_stat=True."
                )

    meta = {
        "cache_version": _SNAPSHOT_CACHE_VERSION,
        "evaluate_evr_gates": evaluate_evr_gates,
        "forensics_preset": forensics_preset,
        "exclude_financial": bool(exclude_financial),
        "exclude_real_estate": bool(exclude_real_estate),
        "excluded_real_estate_count": excluded_real_estate_count,
        "fetch_val_history": bool(fetch_val_history),
        "fetch_daily_52w": bool(fetch_daily_52w),
        "fetch_pledge_stat": bool(fetch_pledge_stat),
        "pledge_stat_covered": len(pledge_map),
        "field_coverage_pct": field_coverage_pct,
        "max_monthly_fetches": int(max_monthly_fetches),
        "as_of": eff_as_of,
        "trade_date": latest_td,
        "periods_queried": periods[:8],
        "count": len(candidates),
        "evr_gate_evaluated_count": evr_gate_evaluated_count,
        "evr_gate_not_evaluated_count": evr_gate_not_evaluated_count,
        "evr_gate_breakdown": dict(sorted(evr_gate_breakdown.items())),
        "risk_monitor_triggered_count": risk_monitor_triggered_count,
        "incomplete_table_alignment_count": incomplete_alignment_count,
        "val_history_months": val_history_months,
        "px_52w_daily_sessions": px_52w_daily_sessions,
        "ttm_flow_count": ttm_flow_count,
        "annualized_fallback_count": annualized_fallback_count,
        "net_cash_debt_fields": list(_INTEREST_BEARING_DEBT_FIELDS),
        "warnings": warnings,
    }
    if cdir and candidates and can_use_cache:
        from dataclasses import asdict

        snap_cache = cdir / f"ashare_candidates_{eff_as_of}.json"
        atomic_write_json(
            snap_cache,
            {"meta": meta, "candidates": [asdict(c) for c in candidates]},
            indent=None,
            trailing_newline=False,
        )
    return candidates, meta


__all__ = ["build_ashare_market_snapshot"]
