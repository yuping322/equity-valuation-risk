"""Two-stage A-share earnings time-window watcher (`evr watch earnings`).

Tushare Pro primary (zero Lixinger dependency) with optional EastMoney/AkShare
free fallback. Backed by ``ResearchEventStore`` (SQLite) for idempotent event
deduplication across scheduled GitHub Actions or local runs.

Outputs local Markdown & JSON only:
- Stage 1 (``fast``): ``earnings_flash_YYYY-MM-DD.md`` + ``.json`` (preliminary,
  never overwrites official snapshots; grouped by Tier 1 / Tier 2 / Tier 3).
- Stage 2 (``full``): checks structured 3-statement readiness, promotes official
  snapshots when ready, and renders Chinese one-page summaries under ``official/``.
"""

from __future__ import annotations

from equity_valuation_risk.common.numerics import parse_iso_date, require_iso_date, shanghai_today

import datetime as dt
import json
import math
import os
import urllib.parse
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from equity_valuation_risk.deep_research.bridge import ledger_to_fqe_facts
from equity_valuation_risk.deep_research.fqe import evaluate_fqe
from equity_valuation_risk.deep_research.quarterly_drift import extract_quarterly_drift_from_ledger
from equity_valuation_risk.earnings.domain.models import EarningsEventSnapshot
from equity_valuation_risk.earnings.domain.scorer import ExpectationGapScorer
from equity_valuation_risk.providers.tushare_provider import TushareProvider
from equity_valuation_risk.research.case_inputs import (
    evaluate_case_assumptions,
    load_case_assumptions,
    load_case_qualitative_facts,
)
from equity_valuation_risk.research.event_store import (
    ResearchEventStore,
    check_data_readiness,
)
from equity_valuation_risk.research.monitoring import (
    evaluate_thesis_against_ledger,
    load_thesis_ledger,
    save_thesis_ledger,
)
from equity_valuation_risk.research.review import render_one_page_summary_zh
from equity_valuation_risk.research.snapshot import compute_restatement_diff
from equity_valuation_risk.common.numerics import atomic_write_json, atomic_write_text

_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

TIER1_CORE = "TIER1_CORE"
TIER2_POOL = "TIER2_POOL"
TIER3_MARKET = "TIER3_MARKET"

EVENT_PERIODIC = "periodic_report"
EVENT_EXPRESS = "earnings_express"
EVENT_FORECAST = "earnings_preannouncement"
EVENT_RISK = "risk_or_inquiry"

_UA = "Mozilla/5.0 (compatible; EVR-EarningsWatcher/1.0)"

_EVENT_TYPE_LABEL: dict[str, str] = {
    EVENT_PERIODIC: "定期报告",
    EVENT_EXPRESS: "业绩快报",
    EVENT_FORECAST: "业绩预告",
    EVENT_RISK: "风险/问询公告",
}

_TIER_ORDER: dict[str, int] = {
    TIER1_CORE: 0,
    TIER2_POOL: 1,
    TIER3_MARKET: 2,
}


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _norm_symbol(raw: str) -> str:
    s = str(raw or "").strip().upper()
    if not s:
        return ""
    if "." in s:
        code, suffix = s.split(".", 1)
        if code.isdigit():
            return f"{code.zfill(6)}.{suffix}"
        return s
    if s.isdigit():
        c = s.zfill(6)
        if c.startswith(("4", "8", "92")):
            return f"{c}.BJ"
        if c.startswith(("6", "90")):
            return f"{c}.SH"
        return f"{c}.SZ"
    return s


def _bare_code(symbol: str) -> str:
    return _norm_symbol(symbol).split(".")[0]


def _fmt_ymd_iso(raw: Any) -> str:
    s = str(raw or "").strip().replace("/", "-")
    if not s:
        return ""
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    digits = "".join(ch for ch in s if ch.isdigit())
    if len(digits) >= 8:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    return ""


def _fmt_pct(val: float | None, *, signed: bool = True) -> str:
    if val is None or not math.isfinite(val):
        return "不可用"
    fmt = f"{val:+.1f}%" if signed else f"{val:.1f}%"
    return fmt


def _fmt_amt_yi(val: float | None) -> str:
    if val is None or not math.isfinite(val):
        return "不可用"
    return f"{val / 1e8:,.2f} 亿"


def _classify_price_pos(
    *,
    pos_52w: float | None = None,
    pe_ttm: float | None = None,
    pb: float | None = None,
    pe_pct_5y: float | None = None,
    pb_pct_5y: float | None = None,
) -> tuple[str, str]:
    reasons: list[str] = []
    if pos_52w is not None and pos_52w >= 0.85:
        reasons.append(f"52周分位{pos_52w * 100:.0f}%")
    if pe_pct_5y is not None and pe_pct_5y >= 0.80:
        reasons.append(f"5Y PE分位{pe_pct_5y * 100:.0f}%")
    if pb_pct_5y is not None and pb_pct_5y >= 0.80:
        reasons.append(f"5Y PB分位{pb_pct_5y * 100:.0f}%")
    if reasons:
        return "高位警惕", "，".join(reasons)

    low_reasons: list[str] = []
    if pos_52w is not None and pos_52w <= 0.35:
        low_reasons.append(f"52周分位{pos_52w * 100:.0f}%")
    if pb_pct_5y is not None and pb_pct_5y <= 0.30:
        low_reasons.append(f"5Y PB分位{pb_pct_5y * 100:.0f}%")
    if pe_pct_5y is not None and pe_pct_5y <= 0.30:
        low_reasons.append(f"5Y PE分位{pe_pct_5y * 100:.0f}%")
    if low_reasons:
        return "低位区", "，".join(low_reasons)

    if any(v is not None for v in (pos_52w, pe_pct_5y, pb_pct_5y, pe_ttm, pb)):
        detail_parts: list[str] = []
        if pos_52w is not None:
            detail_parts.append(f"52周{pos_52w * 100:.0f}%")
        if pe_ttm is not None:
            detail_parts.append(f"PE {pe_ttm:.1f}x")
        if pb is not None:
            detail_parts.append(f"PB {pb:.2f}x")
        return "合理区", " / ".join(detail_parts)
    return "位置未知", "暂无现价/分位数据"


def _sanitize_json(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if isinstance(obj, float):
        return round(obj, 6) if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {str(k): _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(v) for v in obj]
    return str(obj)


@dataclass
class DisclosedEarningsEvent:
    """Normalized disclosure event entering the two-stage earnings watcher."""

    event_key: str
    symbol: str
    name: str
    report_period: str
    event_type: str
    ann_date: str
    tier: str = TIER3_MARKET
    headline: str = ""
    metrics: dict[str, Any] = field(default_factory=dict)
    price_context: dict[str, Any] = field(default_factory=dict)
    source: str = "tushare"
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return _sanitize_json(
            {
                "event_key": self.event_key,
                "symbol": self.symbol,
                "name": self.name,
                "report_period": self.report_period,
                "event_type": self.event_type,
                "ann_date": self.ann_date,
                "tier": self.tier,
                "headline": self.headline,
                "metrics": self.metrics,
                "price_context": self.price_context,
                "source": self.source,
            }
        )


def _load_symbol_set(path: str | Path | None) -> set[str]:
    if not path:
        return set()
    p = Path(path)
    if not p.exists() or not p.is_file():
        return set()
    raw_text = p.read_text(encoding="utf-8").strip()
    if not raw_text:
        return set()
    if raw_text.startswith(("{", "[")):
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError:
            return set()
        items: list[Any] = []
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            if isinstance(data.get("symbols"), list):
                items = data["symbols"]
            elif isinstance(data.get("watchlist"), list):
                items = data["watchlist"]
            elif isinstance(data.get("all_matched"), list):
                items = [r.get("ticker") or r.get("symbol") for r in data["all_matched"] if isinstance(r, dict)]
            elif isinstance(data.get("records"), list):
                items = [r.get("symbol") or r.get("ticker") for r in data["records"] if isinstance(r, dict)]
        return {_norm_symbol(str(x)) for x in items if str(x or "").strip()}
    return {
        _norm_symbol(line.strip())
        for line in raw_text.replace(",", "\n").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }


def resolve_tiers(
    *,
    watchlist_path: str | Path | None = None,
    pool_file: str | Path | None = None,
    case_dirs: Sequence[str | Path] = (),
) -> tuple[set[str], set[str]]:
    """Return ``(tier1_core_symbols, tier2_pool_symbols)`` normalized as ``XXXXXX.SH/SZ/BJ``."""
    tier1 = _load_symbol_set(watchlist_path)
    tier2 = _load_symbol_set(pool_file)
    for cd in case_dirs:
        p = Path(cd)
        if not p.exists():
            continue
        for lp in sorted(p.glob("*/ledger.json")):
            try:
                led = json.loads(lp.read_text(encoding="utf-8"))
                sym = _norm_symbol(str(led.get("symbol") or ""))
                if sym and sym not in tier1:
                    tier2.add(sym)
            except (OSError, ValueError, json.JSONDecodeError):
                continue
    tier2 -= tier1
    return tier1, tier2


def _assign_tier(symbol: str, tier1: set[str], tier2: set[str]) -> str:
    norm = _norm_symbol(symbol)
    bare = _bare_code(norm)
    if norm in tier1 or any(_bare_code(s) == bare for s in tier1):
        return TIER1_CORE
    if norm in tier2 or any(_bare_code(s) == bare for s in tier2):
        return TIER2_POOL
    return TIER3_MARKET


def _latest_open_dates(tp: TushareProvider, as_of: str, lookback_days: int) -> tuple[str, str, str]:
    end_d = require_iso_date(as_of[:10], field_name="as_of")
    start_d = end_d - dt.timedelta(days=max(20, lookback_days + 15))
    rows = tp.query_table(
        "trade_cal",
        {
            "exchange": "SSE",
            "start_date": start_d.strftime("%Y%m%d"),
            "end_date": end_d.strftime("%Y%m%d"),
            "is_open": "1",
        },
        fields="cal_date",
    )
    open_days = sorted(str(r.get("cal_date") or "") for r in rows if r.get("cal_date"))
    latest_td = open_days[-1] if open_days else end_d.strftime("%Y%m%d")
    win_start = (end_d - dt.timedelta(days=max(0, lookback_days - 1))).strftime("%Y%m%d")
    return win_start, end_d.strftime("%Y%m%d"), latest_td


def _fetch_price_context_map(
    tp: TushareProvider,
    trade_date_compact: str,
) -> dict[str, dict[str, Any]]:
    ctx: dict[str, dict[str, Any]] = {}
    try:
        rows = tp.query_table(
            "daily_basic",
            {"trade_date": trade_date_compact},
            fields="ts_code,close,pe_ttm,pb,ps_ttm,dv_ttm,total_mv",
        )
    except Exception:
        return ctx
    for r in rows:
        sym = _norm_symbol(str(r.get("ts_code") or ""))
        if not sym:
            continue
        price = _finite_float(r.get("close"))
        pe_ttm = _finite_float(r.get("pe_ttm"))
        pb = _finite_float(r.get("pb"))
        label, detail = _classify_price_pos(pe_ttm=pe_ttm, pb=pb)
        ctx[sym] = {
            "price": round(price, 2) if price is not None else None,
            "pe_ttm": round(pe_ttm, 2) if pe_ttm is not None else None,
            "pb": round(pb, 2) if pb is not None else None,
            "dv_ttm_pct": round(_finite_float(r.get("dv_ttm")) or 0.0, 2) if _finite_float(r.get("dv_ttm")) is not None else None,
            "mv_yi": round((_finite_float(r.get("total_mv")) or 0.0) / 1e4, 1) if _finite_float(r.get("total_mv")) is not None else None,
            "price_position": label,
            "price_position_detail": detail,
        }
    return ctx


def _fetch_tushare_disclosures(
    tp: TushareProvider,
    *,
    as_of: str,
    lookback_days: int,
    tier1: set[str],
    tier2: set[str],
    warnings: list[str],
) -> list[DisclosedEarningsEvent]:
    """Fetch recent forecasts, express reports, and periodic reports from Tushare Pro."""
    events: list[DisclosedEarningsEvent] = []
    try:
        start_c, end_c, latest_td = _latest_open_dates(tp, as_of, lookback_days)
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"trade_cal unavailable: {exc}")
        end_d = require_iso_date(as_of[:10], field_name="as_of")
        end_c = end_d.strftime("%Y%m%d")
        start_c = (end_d - dt.timedelta(days=max(0, lookback_days - 1))).strftime("%Y%m%d")
        latest_td = end_c

    name_map: dict[str, str] = {}
    try:
        basics = tp.query_table("stock_basic", {"list_status": "L"}, fields="ts_code,name", ttl_seconds=43200)
        for r in basics:
            s = _norm_symbol(str(r.get("ts_code") or ""))
            if s:
                name_map[s] = str(r.get("name") or s)
    except Exception as exc:
        warnings.append(f"stock_basic unavailable: {exc}")

    px_map = _fetch_price_context_map(tp, latest_td)

    start_day = require_iso_date(start_c, field_name="start_c")
    days = [
        (start_day + dt.timedelta(days=i)).strftime("%Y%m%d")
        for i in range((require_iso_date(end_c, field_name="end_c") - start_day).days + 1)
    ]

    def by_announcement_day(api: str, fields: str) -> list[dict[str, Any]]:
        result = []
        for day in days:
            for row in tp.query_table(api, {"ann_date": day}, fields=fields):
                if _fmt_ymd_iso(row.get("ann_date")).replace("-", "") == day:
                    result.append(row)
        return result

    # 1. Preannouncements (forecast)
    try:
        fc_rows = by_announcement_day(
            "forecast",
            fields="ts_code,ann_date,end_date,type,p_change_min,p_change_max,net_profit_min,net_profit_max,last_parent_net,summary",
        )
        for r in fc_rows:
            sym = _norm_symbol(str(r.get("ts_code") or ""))
            if not sym:
                continue
            ann_iso = _fmt_ymd_iso(r.get("ann_date"))
            if not ann_iso:
                continue
            rp_iso = _fmt_ymd_iso(r.get("end_date"))
            np_min = _finite_float(r.get("net_profit_min"))
            np_max = _finite_float(r.get("net_profit_max"))
            np_mid_wan = (
                (np_min + np_max) / 2.0
                if (np_min is not None and np_max is not None)
                else (np_min if np_min is not None else np_max)
            )
            p_min = _finite_float(r.get("p_change_min"))
            p_max = _finite_float(r.get("p_change_max"))
            yoy_mid = (
                (p_min + p_max) / 2.0
                if (p_min is not None and p_max is not None)
                else (p_min if p_min is not None else p_max)
            )
            last_np_wan = _finite_float(r.get("last_parent_net"))
            fc_type = str(r.get("type") or "业绩预告").strip()
            summary = str(r.get("summary") or "").strip()
            nm = name_map.get(sym, sym)
            events.append(
                DisclosedEarningsEvent(
                    event_key=f"ts:forecast:{sym}:{rp_iso}:{ann_iso}",
                    symbol=sym,
                    name=nm,
                    report_period=rp_iso,
                    event_type=EVENT_FORECAST,
                    ann_date=ann_iso,
                    tier=_assign_tier(sym, tier1, tier2),
                    headline=f"{rp_iso} {fc_type}" + (f"：{summary[:60]}" if summary else ""),
                    metrics={
                        "forecast_type": fc_type,
                        "net_profit_mid_wan": round(np_mid_wan, 2) if np_mid_wan is not None else None,
                        "net_profit_yoy_pct": round(yoy_mid, 2) if yoy_mid is not None else None,
                        "last_parent_net_wan": round(last_np_wan, 2) if last_np_wan is not None else None,
                    },
                    price_context=px_map.get(sym, {}),
                    source="tushare:forecast",
                    raw=dict(r),
                )
            )
    except Exception as exc:
        warnings.append(f"tushare:forecast unavailable: {exc}")

    # 2. Earnings Express (express) — query per announcement day to prevent PIT leak / truncation
    try:
        exp_rows = by_announcement_day(
            "express",
            "ts_code,ann_date,end_date,revenue,yoy_sales,n_income,yoy_net_profit,diluted_eps,diluted_roe",
        )
        for r in exp_rows:
            sym = _norm_symbol(str(r.get("ts_code") or ""))
            if not sym:
                continue
            ann_iso = _fmt_ymd_iso(r.get("ann_date"))
            if not ann_iso:
                continue
            if not (start_c <= ann_iso.replace("-", "") <= end_c):
                continue
            rp_iso = _fmt_ymd_iso(r.get("end_date"))
            nm = name_map.get(sym, sym)
            events.append(
                DisclosedEarningsEvent(
                    event_key=f"ts:express:{sym}:{rp_iso}:{ann_iso}",
                    symbol=sym,
                    name=nm,
                    report_period=rp_iso,
                    event_type=EVENT_EXPRESS,
                    ann_date=ann_iso,
                    tier=_assign_tier(sym, tier1, tier2),
                    headline=f"{rp_iso} 业绩快报",
                    metrics={
                        "revenue": _finite_float(r.get("revenue")),
                        "revenue_yoy_pct": _finite_float(r.get("yoy_sales")),
                        "net_profit": _finite_float(r.get("n_income")),
                        "net_profit_yoy_pct": _finite_float(r.get("yoy_net_profit")),
                        "eps": _finite_float(r.get("diluted_eps")),
                        "roe_pct": _finite_float(r.get("diluted_roe")),
                    },
                    price_context=px_map.get(sym, {}),
                    source="tushare:express",
                    raw=dict(r),
                )
            )
    except Exception as exc:
        warnings.append(f"tushare:express unavailable: {exc}")

    # 3. Periodic reports (Tier 1 & Tier 2 via disclosure_date + fina_indicator_vip/fina_indicator)
    focus_syms = sorted(tier1 | tier2)
    try:
        fi_rows: list[dict[str, Any]] = []
        try:
            fi_rows = by_announcement_day(
                "fina_indicator_vip",
                fields="ts_code,ann_date,end_date,eps,roe,grossprofit_margin,profit_dedt,tr_yoy,dt_netprofit_yoy,ocfps",
            )
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"fallback:fina_indicator_vip unavailable, switched to fina_indicator: {exc}")
            fi_rows = []
        if not fi_rows and focus_syms:
            _fb_start = (require_iso_date(as_of, field_name="as_of") - dt.timedelta(days=400)).strftime("%Y%m%d")
            for sym in focus_syms[:40]:
                try:
                    fi_rows.extend(
                        tp.query_table(
                            "fina_indicator",
                            {"ts_code": sym, "start_date": _fb_start, "end_date": end_c},
                            fields="ts_code,ann_date,end_date,eps,roe,grossprofit_margin,profit_dedt,tr_yoy,dt_netprofit_yoy,ocfps",
                        )
                    )
                except Exception as exc_sym:  # noqa: BLE001
                    warnings.append(f"fina_indicator({sym}) failed: {exc_sym}")
        for r in fi_rows:
            sym = _norm_symbol(str(r.get("ts_code") or ""))
            if not sym:
                continue
            ann_iso = _fmt_ymd_iso(r.get("ann_date"))
            if not ann_iso:
                continue
            rp_iso = _fmt_ymd_iso(r.get("end_date"))
            if not (start_c <= ann_iso.replace("-", "") <= end_c):
                continue
            tier = _assign_tier(sym, tier1, tier2)
            # For periodic reports, keep all Tier 1/2 plus any clean high-growth Tier 3
            dt_yoy = _finite_float(r.get("dt_netprofit_yoy"))
            if tier == TIER3_MARKET and (dt_yoy is None or dt_yoy < 25.0):
                continue
            nm = name_map.get(sym, sym)
            events.append(
                DisclosedEarningsEvent(
                    event_key=f"ts:periodic:{sym}:{rp_iso}:{ann_iso}",
                    symbol=sym,
                    name=nm,
                    report_period=rp_iso,
                    event_type=EVENT_PERIODIC,
                    ann_date=ann_iso,
                    tier=tier,
                    headline=f"{rp_iso} 正式财报已披露",
                    metrics={
                        "revenue_yoy_pct": _finite_float(r.get("tr_yoy")),
                        "dedt_profit": _finite_float(r.get("profit_dedt")),
                        "dedt_yoy_pct": dt_yoy,
                        "roe_pct": _finite_float(r.get("roe")),
                        "gross_margin_pct": _finite_float(r.get("grossprofit_margin")),
                        "ocfps": _finite_float(r.get("ocfps")),
                        "eps": _finite_float(r.get("eps")),
                    },
                    price_context=px_map.get(sym, {}),
                    source="tushare:fina_indicator",
                    raw=dict(r),
                )
            )
    except Exception as exc:
        warnings.append(f"tushare:fina_indicator unavailable: {exc}")

    return events


def _fetch_eastmoney_fast_fallback(
    *,
    as_of: str,
    lookback_days: int,
    tier1: set[str],
    tier2: set[str],
    warnings: list[str],
) -> list[DisclosedEarningsEvent]:
    """Free EastMoney datacenter fallback for recent periodic reports (RPT_LICO_FN_CPD)."""
    out: list[DisclosedEarningsEvent] = []
    end_d = require_iso_date(as_of[:10], field_name="as_of")
    min_notice = (end_d - dt.timedelta(days=max(0, lookback_days - 1))).isoformat()
    params = urllib.parse.urlencode(
        {
            "reportName": "RPT_LICO_FN_CPD",
            "columns": "SECURITY_CODE,SECURITY_NAME_ABBR,REPORTDATE,NOTICE_DATE,TOTAL_OPERATE_INCOME,PARENT_NETPROFIT,YSZJ,SJLTZ",
            "filter": f"(NOTICE_DATE>='{min_notice}')(NOTICE_DATE<='{end_d.isoformat()}')",
            "pageNumber": 1,
            "pageSize": 200,
            "sortTypes": "-1",
            "sortColumns": "NOTICE_DATE",
            "source": "WEB",
            "client": "WEB",
        }
    )
    url = "https://datacenter-web.eastmoney.com/api/data/v1/get?" + params
    try:
        req = urllib.request.Request(url, headers={"User-Agent": _UA})
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        rows = (payload.get("result") or {}).get("data") or []
    except Exception as exc:
        warnings.append(f"eastmoney fallback unavailable: {exc}")
        return out

    for r in rows:
        code = str(r.get("SECURITY_CODE") or "").strip()
        if not code:
            continue
        sym = _norm_symbol(code)
        rp_iso = _fmt_ymd_iso(r.get("REPORTDATE"))
        ann_iso = _fmt_ymd_iso(r.get("NOTICE_DATE")) or as_of
        nm = str(r.get("SECURITY_NAME_ABBR") or sym)
        out.append(
            DisclosedEarningsEvent(
                event_key=f"em:periodic:{sym}:{rp_iso}:{ann_iso}",
                symbol=sym,
                name=nm,
                report_period=rp_iso,
                event_type=EVENT_PERIODIC,
                ann_date=ann_iso,
                tier=_assign_tier(sym, tier1, tier2),
                headline=f"{rp_iso} 正式财报已披露（东财快讯）",
                metrics={
                    "revenue": _finite_float(r.get("TOTAL_OPERATE_INCOME")),
                    "revenue_yoy_pct": _finite_float(r.get("YSZJ")),
                    "net_profit": _finite_float(r.get("PARENT_NETPROFIT")),
                    "net_profit_yoy_pct": _finite_float(r.get("SJLTZ")),
                },
                price_context={},
                source="eastmoney:RPT_LICO_FN_CPD",
                raw=dict(r),
            )
        )
    return out


def _score_tier3_surprises(
    events: list[DisclosedEarningsEvent],
    *,
    max_tier3: int = 10,
    max_tier3_periodic: int = 10,
) -> list[DisclosedEarningsEvent]:
    """Filter Tier 3 full-market disclosures separately for forecasts/express and periodic reports."""
    tier3_candidates: list[tuple[DisclosedEarningsEvent, EarningsEventSnapshot]] = []
    periodic_tier3: list[tuple[float, DisclosedEarningsEvent]] = []
    for ev in events:
        if ev.tier != TIER3_MARKET:
            continue
        m = ev.metrics
        if ev.event_type == EVENT_PERIODIC:
            dedt_yoy = _finite_float(m.get("dedt_yoy_pct"))
            np_yoy = _finite_float(m.get("net_profit_yoy_pct"))
            eff_yoy = dedt_yoy if dedt_yoy is not None else np_yoy
            if eff_yoy is not None and eff_yoy >= 25.0:
                periodic_tier3.append((eff_yoy, ev))
            continue
        np_mid_wan = _finite_float(m.get("net_profit_mid_wan"))
        last_np_wan = _finite_float(m.get("last_parent_net_wan"))
        if np_mid_wan is None and _finite_float(m.get("net_profit")) is not None:
            np_mid_wan = float(m["net_profit"]) / 1e4
        yoy_pct = _finite_float(m.get("net_profit_yoy_pct"))
        if yoy_pct is None:
            yoy_pct = _finite_float(m.get("dedt_yoy_pct"))
        if np_mid_wan is not None and (last_np_wan is not None or (yoy_pct is not None and yoy_pct > -99.0)):
            anchor = last_np_wan
            if anchor is None and yoy_pct is not None and yoy_pct > -99.0:
                anchor = np_mid_wan / (1.0 + yoy_pct / 100.0)
            ann_d = parse_iso_date(ev.ann_date) or shanghai_today()
            dedt_yoy_val = _finite_float(m.get("dedt_yoy_pct"))
            snap = EarningsEventSnapshot(
                stock_code=ev.symbol,
                stock_name=ev.name,
                notice_datetime=dt.datetime.combine(ann_d, dt.time.min),
                t0_trade_date=ann_d,
                report_period=ev.report_period.replace("-", ""),
                forecast_np_mid=np_mid_wan,
                forecast_np_yoy=(yoy_pct or 0.0) / 100.0,
                forecast_deducted_np_yoy=(dedt_yoy_val / 100.0) if dedt_yoy_val is not None else None,
                implied_anchor_np=anchor,
                analyst_count=0,
                days_since_consensus_update=999,
            )
            tier3_candidates.append((ev, snap))

    selected_fe: list[DisclosedEarningsEvent] = []
    if tier3_candidates:
        by_id = {id(snap): ev for ev, snap in tier3_candidates}
        scorer = ExpectationGapScorer(enable_forensics=True, mode="fundamental", min_gap_threshold=0.10)
        outcome = scorer.evaluate_all([snap for _, snap in tier3_candidates])
        for cand in outcome.passed[:max_tier3]:
            ev = by_id[id(cand.snapshot)]
            ev.metrics["expectation_gap_score"] = round(cand.final_score, 2)
            ev.metrics["gap_magnitude_pct"] = round(cand.gap_magnitude_raw * 100.0, 1)
            selected_fe.append(ev)

    periodic_tier3.sort(key=lambda item: -item[0])
    selected_periodic = [ev for _, ev in periodic_tier3[:max_tier3_periodic]]
    return selected_fe + selected_periodic


def _manual_checks_for_event(ev: DisclosedEarningsEvent) -> list[str]:
    checks: list[str] = []
    m = ev.metrics
    if ev.event_type == EVENT_FORECAST:
        checks.append("核查公告原文：高增长是主业量价驱动，还是低基数/非经常性损益（补贴、投资收益）？")
        checks.append("对比扣非净利润区间与归母区间，关注是否伴随商誉/存货/应收减值计提。")
    elif ev.event_type == EVENT_EXPRESS:
        checks.append("对比营收增速与利润增速剪刀差，判断盈利弹性来自毛利率扩张还是费用压缩。")
        checks.append("等待正式财报披露后复核经营现金流（OCF）与应收账款变动。")
    elif ev.event_type == EVENT_PERIODIC:
        checks.append("复核单季营收/扣非同比与环比趋势，确认是否存在增速放缓或毛利率拐点。")
        checks.append("核查合同负债（预收款）、应收增速与存货周转，验证景气持续性。")
    else:
        checks.append("通读公告正文，判断该事件是否触及公司治理底线或长期现金流。")
    px_label = ev.price_context.get("price_position")
    if px_label == "高位警惕":
        checks.append("当前估值/股价处于高位警惕区，核查业绩增速是否足以消化市场高预期。")
    if _finite_float(m.get("roe_pct")) is not None and float(m["roe_pct"]) < 5.0:
        checks.append("当期 ROE 偏低，确认属于周期底部承压还是竞争格局恶化。")
    return checks[:3]


def _locate_case_dir(symbol: str, case_dirs: Sequence[str | Path]) -> Path | None:
    """Locate a matching research case directory for ``symbol`` across ``case_dirs``."""
    norm_sym = _norm_symbol(symbol)
    bare = _bare_code(symbol)
    if not bare:
        return None

    def _dir_matches(cdir: Path) -> bool:
        if not cdir.is_dir():
            return False
        tl_path = cdir / "integrated" / "thesis_ledger.json"
        if tl_path.is_file():
            try:
                rec = load_thesis_ledger(cdir)
                rec_iid = str(rec.instrument_id or "").upper()
                if bare in rec_iid:
                    return True
            except (OSError, ValueError, KeyError, TypeError):
                pass
        led_path = cdir / "ledger.json"
        if led_path.is_file():
            try:
                raw = json.loads(led_path.read_text(encoding="utf-8"))
                led_sym = _norm_symbol(str(raw.get("symbol") or raw.get("instrument_id") or ""))
                if led_sym and (_bare_code(led_sym) == bare or led_sym == norm_sym):
                    return True
            except (OSError, ValueError, TypeError):
                pass
        return (
            cdir.name.upper() in {bare, norm_sym}
            or (len(bare) >= 4 and bare in cdir.name.upper())
        )

    for cd in case_dirs:
        p = Path(cd)
        if not p.exists() or not p.is_dir():
            continue
        for direct in (p / bare, p / norm_sym):
            if direct.is_dir() and _dir_matches(direct):
                return direct
        if (p / "integrated" / "thesis_ledger.json").is_file() or (p / "ledger.json").is_file():
            if _dir_matches(p):
                return p
        for child in sorted(p.iterdir()):
            if child.is_dir() and _dir_matches(child):
                return child
    return None


def _check_thesis_hint(symbol: str, case_dirs: Sequence[str | Path]) -> str | None:
    cdir = _locate_case_dir(symbol, case_dirs)
    if cdir is None:
        return None
    tl_path = cdir / "integrated" / "thesis_ledger.json"
    if tl_path.exists():
        try:
            rec = load_thesis_ledger(cdir)
            return f"已建投资逻辑档案（`{rec.thesis_id}`）：{rec.claim[:60]}（请在三表就绪后执行 `evr thesis review --case {cdir}`）"
        except (OSError, ValueError, KeyError, TypeError):
            return None
    return None


def render_earnings_flash_markdown(
    *,
    as_of: str,
    stage: str,
    new_events: Sequence[DisclosedEarningsEvent],
    skipped_duplicates: int,
    official_summaries: Sequence[dict[str, Any]] = (),
    waiting_data: Sequence[str] = (),
    warnings: Sequence[str] = (),
    has_watchlist: bool = True,
) -> str:
    """Render a readable Chinese subjective earnings flash & official digest."""
    lines: list[str] = [
        f"# 财报时间窗快评与跟踪报告（{as_of}）",
        "",
        f"- **执行阶段**：`{stage}` ｜ **新增披露事件**：{len(new_events)} 条 ｜ **已去重跳过**：{skipped_duplicates} 条",
        f"- **正式重算完成**：{len(official_summaries)} 支 ｜ **等待三表就绪**：{len(waiting_data)} 支",
        "",
    ]
    if warnings:
        lines.append("## 数据源提示")
        for w in warnings:
            lines.append(f"- ⚠️ {w}")
        lines.append("")

    has_t1_events = any(e.tier == TIER1_CORE for e in new_events)
    if not has_watchlist and not has_t1_events:
        lines.append("> 当前为**全市场观察模式**（未配置 `config/core_watchlist.json` 核心自选池），下方聚焦 Tier 2 周筛入轨池与 Tier 3 全市场超预期新线索。")
        lines.append("")

    if not new_events and not official_summaries and not waiting_data:
        lines.append("> 本窗口内暂无新的核心财报/快报/预告披露。")
        return "\n".join(lines) + "\n"

    tier_meta = (
        (TIER1_CORE, "1. 核心自选/持仓池（Tier 1 · 最高优先级）"),
        (TIER2_POOL, "2. 观察白名单池（Tier 2 · 重点跟踪）"),
        (TIER3_MARKET, "3. 全市场超预期新线索（Tier 3 · 纯基本面初筛）"),
    )
    for tier_id, title in tier_meta:
        bucket = [e for e in new_events if e.tier == tier_id]
        if tier_id == TIER1_CORE and not has_watchlist and not bucket:
            continue
        lines.append(f"## {title}（{len(bucket)}）")
        if not bucket:
            lines.append("- 本窗口无新增披露。")
            lines.append("")
            continue
        for ev in bucket:
            et_label = _EVENT_TYPE_LABEL.get(ev.event_type, ev.event_type)
            m = ev.metrics
            px = ev.price_context
            lines.append(f"### {ev.name}（`{ev.symbol}`）｜ {et_label} ｜ {ev.report_period or 'N/A'}")
            lines.append(f"- **披露日**：`{ev.ann_date}` ｜ **来源**：`{ev.source}` ｜ **摘要**：{ev.headline or '无标题'}")
            metric_bits: list[str] = []
            if _finite_float(m.get("revenue")) is not None:
                metric_bits.append(f"营收 {_fmt_amt_yi(_finite_float(m.get('revenue')))}")
            if _finite_float(m.get("revenue_yoy_pct")) is not None:
                metric_bits.append(f"营收同比 {_fmt_pct(_finite_float(m.get('revenue_yoy_pct')))}")
            if _finite_float(m.get("net_profit_mid_wan")) is not None:
                metric_bits.append(f"预告归母中值 {float(m['net_profit_mid_wan']):,.0f} 万")
            elif _finite_float(m.get("net_profit")) is not None:
                metric_bits.append(f"归母净利 {_fmt_amt_yi(_finite_float(m.get('net_profit')))}")
            if _finite_float(m.get("net_profit_yoy_pct")) is not None:
                metric_bits.append(f"归母同比 {_fmt_pct(_finite_float(m.get('net_profit_yoy_pct')))}")
            if _finite_float(m.get("dedt_yoy_pct")) is not None:
                metric_bits.append(f"扣非同比 {_fmt_pct(_finite_float(m.get('dedt_yoy_pct')))}")
            if _finite_float(m.get("gross_margin_pct")) is not None:
                metric_bits.append(f"毛利率 {float(m['gross_margin_pct']):.1f}%")
            if _finite_float(m.get("roe_pct")) is not None:
                metric_bits.append(f"ROE {float(m['roe_pct']):.1f}%")
            if _finite_float(m.get("expectation_gap_score")) is not None:
                metric_bits.append(f"预期差得分 **{float(m['expectation_gap_score']):.1f}**")
            lines.append(f"- **核心数据**：{' ｜ '.join(metric_bits) if metric_bits else '待三表补齐'}")

            px_label = px.get("price_position") or "位置未知"
            px_val = f"{px['price']:.2f}" if _finite_float(px.get("price")) is not None else "N/A"
            pe_val = f"{px['pe_ttm']:.1f}x" if _finite_float(px.get("pe_ttm")) is not None else "N/A"
            pb_val = f"{px['pb']:.2f}x" if _finite_float(px.get("pb")) is not None else "N/A"
            lines.append(
                f"- **价格与估值位置**：现价 `{px_val}` ｜ PE_TTM `{pe_val}` ｜ PB `{pb_val}` ｜ 标签：**{px_label}**"
                + (f"（{px.get('price_position_detail')}）" if px.get("price_position_detail") else "")
            )
            if m.get("thesis_hint"):
                lines.append(f"- **逻辑档案提示**：{m['thesis_hint']}")
            lines.append("- **建议优先核查**：")
            for q in _manual_checks_for_event(ev):
                lines.append(f"  - {q}")
            lines.append(f"- **下一步**：`evr research deep {ev.symbol}`")
            lines.append("")

    if official_summaries:
        lines.append(f"## 4. Stage 2 正式三表重算摘要（{len(official_summaries)}）")
        for s in official_summaries:
            lines.append(
                f"- **{s['symbol']}**（`{s['report_period']}`）：门禁 `{s['gate_action']}` ｜ "
                f"FQE `{s['fqe_grade']}` ｜ 摘要文件：`{s['summary_path']}`"
            )
        lines.append("")

    if waiting_data:
        lines.append(f"## 5. 等待结构化三表就绪队列（{len(waiting_data)}）")
        lines.append("- 以下标的已抓到披露事件，但完整三表尚未入库，下次 `--stage full` 将自动重试：")
        for item in waiting_data:
            lines.append(f"  - {item}")
        lines.append("")

    return "\n".join(lines) + "\n"


def _load_offline_events(
    path: str | Path,
    tier1: set[str],
    tier2: set[str],
) -> list[DisclosedEarningsEvent]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    items = raw if isinstance(raw, list) else (raw.get("events") or [])
    out: list[DisclosedEarningsEvent] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        sym = _norm_symbol(str(item.get("symbol") or item.get("stock_code") or ""))
        if not sym:
            continue
        rp = _fmt_ymd_iso(item.get("report_period") or "") or str(item.get("report_period") or "")
        ann = _fmt_ymd_iso(item.get("ann_date") or "") or ""
        ev_type = str(item.get("event_type") or EVENT_PERIODIC)
        tier = str(item.get("tier") or _assign_tier(sym, tier1, tier2))
        px_ctx = dict(item.get("price_context") or {})
        if "price_position" not in px_ctx:
            lbl, det = _classify_price_pos(
                pos_52w=_finite_float(px_ctx.get("pos_52w")),
                pe_ttm=_finite_float(px_ctx.get("pe_ttm")),
                pb=_finite_float(px_ctx.get("pb")),
                pe_pct_5y=_finite_float(px_ctx.get("pe_pct_5y")),
                pb_pct_5y=_finite_float(px_ctx.get("pb_pct_5y")),
            )
            px_ctx["price_position"] = lbl
            px_ctx["price_position_detail"] = det
        ek = str(item.get("event_key") or f"offline:{ev_type}:{sym}:{rp}:{ann}")
        out.append(
            DisclosedEarningsEvent(
                event_key=ek,
                symbol=sym,
                name=str(item.get("name") or sym),
                report_period=rp,
                event_type=ev_type,
                ann_date=ann,
                tier=tier,
                headline=str(item.get("headline") or ""),
                metrics=dict(item.get("metrics") or {}),
                price_context=px_ctx,
                source=str(item.get("source") or "offline"),
                raw=dict(item),
            )
        )
    return out


def run_earnings_watch(
    *,
    stage: str = "fast",
    as_of: str | None = None,
    state_dir: str | Path = ".cache/evr_watch",
    out_dir: str | Path = "reports/earnings",
    watchlist_path: str | Path | None = None,
    pool_file: str | Path | None = None,
    case_dirs: Sequence[str | Path] = (),
    lookback_days: int = 2,
    tushare_provider: TushareProvider | None = None,
    ledger_provider: Any | None = None,
    qdata_snapshot_dir: str | Path | None = None,
    offline_events_path: str | Path | None = None,
    offline_ledgers_dir: str | Path | None = None,
    use_eastmoney_fallback: bool = True,
    max_full_recompute: int = 25,
    max_waiting_age_days: int = 30,
) -> dict[str, Any]:
    """Execute the two-stage earnings time-window watcher."""
    if stage not in ("fast", "full", "both"):
        raise ValueError(f"Unsupported stage {stage!r}. Use 'fast', 'full', or 'both'.")
    eff_as_of = (as_of or dt.datetime.now(_SHANGHAI_TZ).date().isoformat())[:10]
    state_path = Path(state_dir)
    out_path = Path(out_dir)
    state_path.mkdir(parents=True, exist_ok=True)
    out_path.mkdir(parents=True, exist_ok=True)

    store = ResearchEventStore(state_path)
    tier1, tier2 = resolve_tiers(
        watchlist_path=watchlist_path,
        pool_file=pool_file,
        case_dirs=case_dirs,
    )
    warnings: list[str] = []

    raw_events: list[DisclosedEarningsEvent] = []
    tp = tushare_provider
    if offline_events_path:
        raw_events = _load_offline_events(offline_events_path, tier1, tier2)
    else:
        if tp is None and os.getenv("TUSHARE_TOKEN", "").strip():
            tp = TushareProvider()
        if tp is not None and tp.is_available:
            raw_events.extend(
                _fetch_tushare_disclosures(
                    tp,
                    as_of=eff_as_of,
                    lookback_days=lookback_days,
                    tier1=tier1,
                    tier2=tier2,
                    warnings=warnings,
                )
            )
        else:
            warnings.append("TUSHARE_TOKEN 未配置，已自动降级为东财免费快讯源（仅覆盖定期报告）。")

        if use_eastmoney_fallback and not raw_events:
            raw_events.extend(
                _fetch_eastmoney_fast_fallback(
                    as_of=eff_as_of,
                    lookback_days=lookback_days,
                    tier1=tier1,
                    tier2=tier2,
                    warnings=warnings,
                )
            )

    # Tier 1 & Tier 2 always kept; Tier 3 filtered through fundamental ExpectationGapScorer
    t12_events = [e for e in raw_events if e.tier in (TIER1_CORE, TIER2_POOL)]
    t3_events = _score_tier3_surprises(raw_events, max_tier3=10)
    curated_events = sorted(
        t12_events + t3_events,
        key=lambda e: (_TIER_ORDER.get(e.tier, 9), e.event_type, e.symbol),
    )

    new_events: list[DisclosedEarningsEvent] = []
    skipped_duplicates = 0
    for ev in curated_events:
        store_ev_type = (
            "earnings_forecast"
            if ev.event_type == EVENT_FORECAST
            else ("restatement" if "更正" in ev.headline else ev.event_type)
        )
        _, is_dup = store.ingest_event(
            instrument_id=f"CN:{ev.symbol}",
            source=ev.source,
            announcement_id=ev.event_key,
            event_type=store_ev_type,
            report_period=ev.report_period or eff_as_of,
            published_at=ev.ann_date or eff_as_of,
            ingested_at=eff_as_of,
            payload=ev.to_dict(),
        )
        if is_dup:
            skipped_duplicates += 1
            continue
        thesis_hint = _check_thesis_hint(ev.symbol, case_dirs)
        if thesis_hint:
            ev.metrics["thesis_hint"] = thesis_hint
        new_events.append(ev)

    official_summaries: list[dict[str, Any]] = []
    waiting_data: list[str] = []

    if stage in ("full", "both"):
        # Reprocess any newly discovered OR previously waiting_data periodic reports in Tier 1/2
        all_stored = store.list_events()
        eff_as_of_date = require_iso_date(eff_as_of, field_name="eff_as_of")
        pending_candidates: list[tuple[int, str, dict[str, Any], dict[str, Any]]] = []
        for row in all_stored:
            if row["event_type"] not in (EVENT_PERIODIC, "periodic_report", "restatement"):
                continue
            if row["status"] not in ("discovered", "waiting_data", "failed"):
                continue
            try:
                payload = json.loads(row["payload_json"])
            except (json.JSONDecodeError, TypeError, ValueError):
                warnings.append(f"corrupt payload_json for event {row.get('event_id')}")
                continue
            if not isinstance(payload, dict):
                continue
            tier = str(payload.get("tier") or TIER3_MARKET)
            if tier not in (TIER1_CORE, TIER2_POOL):
                continue
            ref_raw = str(row.get("ingested_at") or row.get("published_at") or "")[:10]
            ref_date = parse_iso_date(ref_raw)
            if ref_date is not None:
                if (eff_as_of_date - ref_date).days > max_waiting_age_days:
                    continue
            else:
                pass
            pub_ts = str(row.get("published_at") or row.get("ingested_at") or "")
            pending_candidates.append((_TIER_ORDER.get(tier, 9), pub_ts, row, payload))

        def _pending_sort_key(item: tuple[int, str, dict[str, Any], dict[str, Any]]) -> tuple[int, int]:
            digits = item[1].replace("-", "")[:8]
            return (item[0], -int(digits) if digits.isdigit() else 0)

        pending_candidates.sort(key=_pending_sort_key)
        cap = max(1, int(max_full_recompute))
        if len(pending_candidates) > cap:
            deferred = len(pending_candidates) - cap
            warnings.append(
                f"本轮正式重算已达单次上限 ({cap})，剩余 {deferred} 条顺延至下次窗口处理。"
            )
            pending_candidates = pending_candidates[:cap]

        eff_ledger_provider = ledger_provider
        if eff_ledger_provider is None and not offline_ledgers_dir and qdata_snapshot_dir is not None:
            from equity_valuation_risk.providers.factory import build_ledger_provider

            eff_ledger_provider, _ = build_ledger_provider(
                "auto",
                qdata_snapshot_dir=qdata_snapshot_dir,
            )

        official_dir = out_path / "official"
        official_dir.mkdir(parents=True, exist_ok=True)
        for _tier_rank, _pub_ts, row, payload in pending_candidates:
            sym = _norm_symbol(str(payload.get("symbol") or row["instrument_id"].replace("CN:", "")))
            rp = str(row["report_period"])
            ledger_dict: dict[str, Any] | None = None
            if offline_ledgers_dir:
                for cand in (
                    Path(offline_ledgers_dir) / f"{sym}.json",
                    Path(offline_ledgers_dir) / _bare_code(sym) / "ledger.json",
                    Path(offline_ledgers_dir) / sym / "ledger.json",
                ):
                    if cand.exists():
                        try:
                            parsed_led = json.loads(cand.read_text(encoding="utf-8"))
                            if isinstance(parsed_led, dict):
                                ledger_dict = parsed_led
                        except (OSError, json.JSONDecodeError, ValueError) as exc_led:
                            warnings.append(f"corrupt offline ledger {cand}: {exc_led}")
                        break
            elif eff_ledger_provider is not None:
                try:
                    ledger_dict = eff_ledger_provider.fetch_ledger(sym, as_of=eff_as_of, lookback_years=5)
                except Exception as exc:
                    warnings.append(f"fetch_ledger({sym}) failed: {exc}")
            elif tp is not None and tp.is_available:
                try:
                    ledger_dict = tp.fetch_ledger(sym, as_of=eff_as_of, lookback_years=5)
                except Exception as exc:
                    warnings.append(f"fetch_ledger({sym}) failed: {exc}")

            ready, _ = check_data_readiness(ledger_dict, expected_period=rp, decision_at=eff_as_of)
            if not ready:
                store.process_event(
                    row["event_key"],
                    ledger=ledger_dict,
                    decision_at=eff_as_of,
                    mode="full",
                )
                waiting_data.append(f"{sym} ({rp})")
                continue

            cpath = _locate_case_dir(sym, case_dirs)
            qualitative_facts: dict[str, Any] | None = None
            forecast_bundle: dict[str, Any] | None = None
            valuation_attribution: dict[str, Any] | None = None
            stress_test_results: list[dict[str, Any]] | None = None
            forecast_comparisons: list[Any] = []
            assumptions_version = "v1"
            thesis_evaluations: list[dict[str, Any]] | None = None
            thesis_note = ""
            thesis_state_str: str | None = None

            latest_off_row = store.get_latest_official_snapshot_row(row["instrument_id"])
            prev_snap = (
                store.load_snapshot_payload(latest_off_row["snapshot_id"])
                if latest_off_row
                else None
            )

            if cpath is not None:
                try:
                    qualitative_facts = load_case_qualitative_facts(cpath)
                except (OSError, ValueError, TypeError) as exc:
                    warnings.append(f"load_case_qualitative_facts({sym}) failed: {exc}")
                try:
                    assumptions_doc = load_case_assumptions(cpath)
                    if assumptions_doc is not None and ledger_dict is not None:
                        ev_res = evaluate_case_assumptions(
                            assumptions_doc,
                            ledger_dict,
                            decision_at=eff_as_of,
                            previous_snapshot=prev_snap,
                        )
                        assumptions_version = str(ev_res["assumptions_version"])
                        forecast_bundle = ev_res["forecast_bundle"]
                        valuation_attribution = ev_res["valuation_attribution"]
                        stress_test_results = ev_res["stress_test_results"]
                        forecast_comparisons = list(ev_res["forecast_comparisons"])
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    warnings.append(f"evaluate_case_assumptions({sym}) failed: {exc}")

                if ledger_dict is not None and (cpath / "integrated" / "thesis_ledger.json").is_file():
                    try:
                        rec = load_thesis_ledger(cpath)
                        rev = evaluate_thesis_against_ledger(
                            rec,
                            ledger_dict,
                            as_of_date=eff_as_of,
                        )
                        thesis_evaluations = list(rev["indicator_results"])
                        thesis_state_str = str(rev["new_state"])
                        save_thesis_ledger(cpath, rev["updated_record"])
                        thesis_note = f"\n> **投资逻辑复核**：状态 `{thesis_state_str}`\n"
                    except (OSError, ValueError, KeyError, TypeError) as exc:
                        warnings.append(f"thesis review({sym}) failed: {exc}")

            restatement_diff = (
                compute_restatement_diff(ledger_dict, prev_snap)
                if ledger_dict is not None
                else None
            )

            proc_res = store.process_event(
                row["event_key"],
                ledger=ledger_dict,
                qualitative_facts=qualitative_facts,
                decision_at=eff_as_of,
                mode="full",
                forecast_bundle=forecast_bundle,
                valuation_attribution=valuation_attribution,
                stress_test_results=stress_test_results,
                thesis_evaluations=thesis_evaluations,
                restatement_diff=restatement_diff,
                assumptions_version=assumptions_version,
            )
            if proc_res.status == "official_done" and proc_res.snapshot_id and ledger_dict is not None:
                snap_payload = store.load_snapshot_payload(proc_res.snapshot_id)
                fqe_grade = "N/A"
                try:
                    facts = ledger_to_fqe_facts(ledger_dict, decision_at=eff_as_of)
                    facts["as_of_date"] = eff_as_of
                    fqe_out = evaluate_fqe(facts)
                    fqe_grade = str(((fqe_out.get("verdict") or {}).get("verdict") or {}).get("grade") or "N/A")
                except Exception as exc_fqe:
                    warnings.append(f"evaluate_fqe({sym}) failed: {exc_fqe}")
                drift_note = ""
                try:
                    qd = extract_quarterly_drift_from_ledger(ledger_dict, decision_at=eff_as_of)
                    if qd.get("has_high_severity_alert"):
                        drift_note = "\n> ⚠️ **单季漂移预警**：检测到显著单季减速或利润率恶化。\n"
                except Exception as exc_drift:
                    warnings.append(f"extract_quarterly_drift({sym}) failed: {exc_drift}")
                summary_md = (
                    render_one_page_summary_zh(
                        snap_payload,
                        forecast_comparisons=forecast_comparisons,
                    )
                    if snap_payload
                    else f"# {sym} {rp}\n"
                ) + drift_note + thesis_note
                sum_file = official_dir / f"{_bare_code(sym)}_{rp}_summary.md"
                atomic_write_text(sum_file, summary_md)
                if cpath is not None:
                    try:
                        atomic_write_json(cpath / "ledger.json", ledger_dict)
                        case_int = cpath / "integrated"
                        case_int.mkdir(parents=True, exist_ok=True)
                        atomic_write_text(case_int / "one_page_summary.md", summary_md)
                    except OSError as exc:
                        warnings.append(f"mirror case update({sym}) failed: {exc}")
                gate_action = str(
                    (((snap_payload or {}).get("verdict") or {}).get("augmented_gate") or {}).get("action") or "N/A"
                )
                entry: dict[str, Any] = {
                    "symbol": sym,
                    "report_period": rp,
                    "snapshot_id": proc_res.snapshot_id,
                    "gate_action": gate_action,
                    "fqe_grade": fqe_grade,
                    "summary_path": str(sum_file),
                }
                if thesis_state_str is not None:
                    entry["thesis_state"] = thesis_state_str
                official_summaries.append(entry)

    md_text = render_earnings_flash_markdown(
        as_of=eff_as_of,
        stage=stage,
        new_events=new_events,
        skipped_duplicates=skipped_duplicates,
        official_summaries=official_summaries,
        waiting_data=waiting_data,
        warnings=warnings,
        has_watchlist=bool(tier1),
    )
    flash_md_path = out_path / f"earnings_flash_{eff_as_of}.md"
    flash_json_path = out_path / f"earnings_flash_{eff_as_of}.json"
    result = _sanitize_json(
        {
            "schema_version": "evr.earnings_watcher.v1",
            "as_of": eff_as_of,
            "stage": stage,
            "new_events_count": len(new_events),
            "skipped_duplicates": skipped_duplicates,
            "official_summaries_count": len(official_summaries),
            "waiting_data_count": len(waiting_data),
            "warnings": warnings,
            "new_events": [e.to_dict() for e in new_events],
            "official_summaries": official_summaries,
            "waiting_data": waiting_data,
            "flash_markdown_path": str(flash_md_path),
            "flash_json_path": str(flash_json_path),
        }
    )
    atomic_write_text(flash_md_path, md_text)
    atomic_write_json(flash_json_path, result)
    result["markdown"] = md_text
    return result


__all__ = [
    "DisclosedEarningsEvent",
    "EVENT_EXPRESS",
    "EVENT_FORECAST",
    "EVENT_PERIODIC",
    "EVENT_RISK",
    "TIER1_CORE",
    "TIER2_POOL",
    "TIER3_MARKET",
    "render_earnings_flash_markdown",
    "resolve_tiers",
    "run_earnings_watch",
]
