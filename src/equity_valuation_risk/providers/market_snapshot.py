"""Full A-share PIT cross-sectional market snapshot builder (Tushare Pro primary).

Feeds ``SevenTrackCandidateInput`` directly into the 8-track subjective screener
(``evr screen weekly``) with zero Lixinger dependency. Uses ``TushareProvider.query_table``
(pure HTTP, easily mocked in unit tests) and caches historical valuation samples and daily
adjusted 52-week price ranges locally so weekly runs stay fast and inexpensive.

Data-integrity invariants:
- ``evr_gate`` is never hardcoded to ``"PASS"``; callers must pass verified gate verdicts
  via ``evr_gates`` or else the field defaults to ``"NOT_EVALUATED"``.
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

import datetime as dt
import json
import math
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from equity_valuation_risk.deep_research.seven_track_screener import (
    SevenTrackCandidateInput,
)
from equity_valuation_risk.providers.tushare_provider import TushareProvider

_FINANCIAL_INDUSTRIES = frozenset({"银行", "保险", "证券", "多元金融"})
_SNAPSHOT_CACHE_VERSION = 2
_MIN_PE_PB_5Y_SAMPLES = 36
_MIN_52W_DAILY_SESSIONS = 180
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


def _recent_report_periods(as_of_iso: str, count: int = 6) -> list[str]:
    """Return candidate YYYYMMDD report period ends descending up to as_of_iso."""
    d = dt.date.fromisoformat(as_of_iso[:10])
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
    raw = str(row.get("update_flag") or "0").strip()
    try:
        return int(raw)
    except ValueError:
        return 0


def _index_pit_by_stock_end(
    rows: list[dict[str, Any]],
    cutoff_ymd: str,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Index PIT-visible rows by ``(ts_code, end_date)``, preferring latest restatement."""
    idx: dict[tuple[str, str], dict[str, Any]] = {}
    for r in rows:
        ts_code = str(r.get("ts_code") or "").strip().upper()
        end = _norm_ymd(r.get("end_date"))
        ann = _norm_ymd(r.get("ann_date") or r.get("f_ann_date"))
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
) -> list[dict[str, Any]]:
    """Query a Tushare ``*_vip`` period endpoint with graceful warning if unavailable."""
    try:
        return tp.query_table(vip_api, {"period": period}, fields=fields, ttl_seconds=43200)
    except Exception as exc:
        warnings.append(f"{vip_api}({period}) unavailable: {exc}")
        return []


def _load_or_update_val_history(
    tp: TushareProvider,
    *,
    open_days: list[str],
    cache_path: Path | None,
    max_monthly_fetches: int,
    warnings: list[str],
) -> dict[str, Any]:
    """Load cached 5Y monthly PE/PB history and fetch missing monthly sample dates."""
    history: dict[str, Any] = {}
    if cache_path and cache_path.exists():
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                history = raw
        except (OSError, ValueError, json.JSONDecodeError):
            history = {}

    if not open_days:
        return history

    by_ym: dict[str, str] = {}
    for td in open_days:
        by_ym[td[:6]] = td
    sample_dates = sorted(by_ym.values())[-60:]

    existing_dates = set(history.get("_dates") or [])
    missing_dates = [d for d in sample_dates if d not in existing_dates]
    to_fetch = missing_dates[-max(0, max_monthly_fetches) :] if max_monthly_fetches > 0 else []
    by_stock: dict[str, dict[str, list[float]]] = history.get("stocks") or {}

    fetched_any = False
    for td in to_fetch:
        try:
            rows = tp.query_table(
                "daily_basic",
                {"trade_date": td},
                fields="ts_code,pe_ttm,pb",
                ttl_seconds=86400 * 30,
            )
        except Exception as exc:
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
            entry = by_stock.setdefault(sym, {"pe": [], "pb": []})
            pe = _finite_float(r.get("pe_ttm"))
            pb = _finite_float(r.get("pb"))
            if pe is not None and pe > 0:
                entry.setdefault("pe", []).append(round(pe, 3))
                entry["pe"] = entry["pe"][-60:]
            if pb is not None and pb > 0:
                entry.setdefault("pb", []).append(round(pb, 3))
                entry["pb"] = entry["pb"][-60:]

    months_available = len(sorted(existing_dates)[-60:])
    if months_available < _MIN_PE_PB_5Y_SAMPLES:
        warnings.append(
            f"5Y 估值历史仅 {months_available} 个月（不足 {_MIN_PE_PB_5Y_SAMPLES} 个月门槛），"
            "pe_pct_5y/pb_pct_5y 已置空避免误标为 5Y 分位。"
        )
    elif months_available < 60:
        warnings.append(
            f"5Y 估值历史当前覆盖 {months_available}/60 个月，分位基于已有样本计算。"
        )

    history = {"_dates": sorted(existing_dates)[-60:], "stocks": by_stock}
    if fetched_any and cache_path:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            json.dumps(history, ensure_ascii=False, allow_nan=False),
            encoding="utf-8",
        )
    return history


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
    one_year_ago = (dt.date.fromisoformat(as_of_iso[:10]) - dt.timedelta(days=365)).strftime("%Y%m%d")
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
    for td in missing_days:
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
        except Exception as exc:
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
            # Skip unadjusted day so we never mix raw and adjusted prices.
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

    # Prune dates older than 365 days
    target_set = set(target_days)
    day_cache = {td: rows for td, rows in day_cache.items() if td in target_set}
    if fetched_any and cache_path:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            json.dumps({"days": day_cache}, ensure_ascii=False, allow_nan=False),
            encoding="utf-8",
        )

    valid_days = sorted(day_cache.keys())
    if len(valid_days) < _MIN_52W_DAILY_SESSIONS:
        warnings.append(
            f"52周日频复权行情仅覆盖 {len(valid_days)} 个交易日（不足 {_MIN_52W_DAILY_SESSIONS} 日），"
            "high_52w/low_52w/pos_52w 已置空，避免用稀疏月末采样替代真实52周位置。"
        )
        return {}, len(valid_days)

    latest_factors = {
        sym: vals[3]
        for sym, vals in (day_cache.get(valid_days[-1]) or {}).items()
        if len(vals) == 4 and vals[3] > 0
    }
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


def build_ashare_market_snapshot(
    as_of: str | None = None,
    *,
    tushare_provider: TushareProvider | None = None,
    tushare_token: str | None = None,
    cache_dir: str | Path | None = None,
    exclude_financial: bool = True,
    fetch_val_history: bool = True,
    fetch_daily_52w: bool = True,
    max_monthly_fetches: int = 60,
    evr_gates: Mapping[str, str] | None = None,
) -> tuple[list[SevenTrackCandidateInput], dict[str, Any]]:
    """Build a PIT-filtered full A-share cross-sectional snapshot for the 8-track screener.

    Returns ``(candidates, meta)`` where ``meta`` documents trade date, alignment stats,
    EVR gate coverage, historical window coverage, and warnings.
    """
    eff_as_of = (as_of or dt.date.today().isoformat())[:10]
    cutoff_ymd = eff_as_of.replace("-", "")
    warnings: list[str] = []

    norm_evr_gates: dict[str, str] = {
        str(k).strip().upper(): str(v).strip().upper()
        for k, v in (evr_gates or {}).items()
        if str(k).strip() and v is not None and str(v).strip()
    }

    cdir = Path(cache_dir) if cache_dir else None
    if cdir and not norm_evr_gates:
        cdir.mkdir(parents=True, exist_ok=True)
        snap_cache = cdir / f"ashare_candidates_{eff_as_of}.json"
        if snap_cache.exists():
            try:
                cached = json.loads(snap_cache.read_text(encoding="utf-8"))
                meta_cached = dict(cached.get("meta") or {})
                if meta_cached.get("cache_version") == _SNAPSHOT_CACHE_VERSION:
                    cands = [
                        SevenTrackCandidateInput(**row)
                        for row in (cached.get("candidates") or [])
                    ]
                    return cands, meta_cached
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                pass

    tok = (tushare_token if tushare_token is not None else os.getenv("TUSHARE_TOKEN", "")).strip()
    tp = tushare_provider or TushareProvider(token=tok)
    if not tp.is_available:
        warnings.append("TUSHARE_TOKEN 未配置，无法拉取全市场快照。请设置环境变量 TUSHARE_TOKEN。")
        return [], {
            "cache_version": _SNAPSHOT_CACHE_VERSION,
            "as_of": eff_as_of,
            "trade_date": None,
            "count": 0,
            "warnings": warnings,
        }

    # 1. Resolve latest open trade date <= as_of (and 5Y open days for valuation percentiles)
    end_d = dt.date.fromisoformat(eff_as_of)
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
    except Exception as exc:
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
        basic_map[ts_code] = r

    # 3. Current valuation & price snapshot
    db_rows = tp.query_table(
        "daily_basic",
        {"trade_date": latest_td},
        fields="ts_code,close,pe_ttm,pb,ps_ttm,dv_ttm,total_mv",
        ttl_seconds=14400,
    )
    # An automatic intraday run may precede publication of today's daily_basic.
    # Rebuild the whole snapshot at the prior cutoff, never mix two sessions.
    if not db_rows and as_of is None and latest_td == cutoff_ymd and len(open_days) >= 2:
        previous = dt.date.fromisoformat(open_days[-2]).isoformat()
        cands, meta = build_ashare_market_snapshot(
            previous,
            tushare_provider=tp,
            cache_dir=cache_dir,
            exclude_financial=exclude_financial,
            fetch_val_history=fetch_val_history,
            fetch_daily_52w=fetch_daily_52w,
            max_monthly_fetches=max_monthly_fetches,
            evr_gates=evr_gates,
        )
        meta["warnings"] = [*meta.get("warnings", []), f"{eff_as_of} 日行情尚不可用，采用 {previous} 快照。"]
        return cands, meta
    if not db_rows:
        warnings.append(f"daily_basic({latest_td}) 无数据")
        return [], {
            "cache_version": _SNAPSHOT_CACHE_VERSION,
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

    # 5. Latest PIT financial statements across recent 8 candidate periods
    # (8 quarters ensures both prior-year same quarter and prior FY end are available for TTM)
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
            "update_flag",
            "money_cap",
            *_INTEREST_BEARING_DEBT_FIELDS,
            "accounts_receiv",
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
                "ts_code,ann_date,end_date,update_flag,profit_dedt,dt_netprofit_yoy,tr_yoy,grossprofit_margin,roic,debt_to_assets,ocfps,q_dtprofit,q_dtprofit_yoy",
                warnings,
            )
        )
        inc_rows.extend(
            _query_period_table(
                tp,
                "income_vip",
                p,
                "ts_code,ann_date,f_ann_date,end_date,update_flag,total_revenue,revenue,n_income_attr_p,rd_exp",
                warnings,
            )
        )
        bs_rows.extend(
            _query_period_table(
                tp,
                "balancesheet_vip",
                p,
                bs_fields,
                warnings,
            )
        )
        cf_rows.extend(
            _query_period_table(
                tp,
                "cashflow_vip",
                p,
                "ts_code,ann_date,f_ann_date,end_date,update_flag,n_cashflow_act",
                warnings,
            )
        )

    fi_by_se = _index_pit_by_stock_end(fi_rows, cutoff_ymd)
    inc_by_se = _index_pit_by_stock_end(inc_rows, cutoff_ymd)
    bs_by_se = _index_pit_by_stock_end(bs_rows, cutoff_ymd)
    cf_by_se = _index_pit_by_stock_end(cf_rows, cutoff_ymd)

    # Collect PIT-visible end_dates per stock across all 4 tables
    periods_by_stock: dict[str, set[str]] = {}
    for table_idx in (fi_by_se, inc_by_se, bs_by_se, cf_by_se):
        for ts, end in table_idx:
            periods_by_stock.setdefault(ts, set()).add(end)

    evr_gate_evaluated_count = 0
    evr_gate_not_evaluated_count = 0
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
        # 1) newest end_date where all 4 tables exist;
        # 2) else newest end_date where core trio (fi, inc, bs) exist.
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
            # No period has even the aligned core trio — do not stitch disparate periods.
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
        ann_mult = _annualization_factor(cur_end)

        name = str(basic.get("name") or ts_code)
        industry = str(basic.get("industry") or "")
        price = _finite_float(db.get("close"))
        mv_wan = _finite_float(db.get("total_mv"))
        mv_yuan = mv_wan * 1e4 if mv_wan is not None else None
        mv_yi = mv_wan / 1e4 if mv_wan is not None else None

        pe_ttm = _finite_float(db.get("pe_ttm"))
        pb = _finite_float(db.get("pb"))
        ps_ttm = _finite_float(db.get("ps_ttm"))
        dv_ttm_pct = _finite_float(db.get("dv_ttm"))

        # Historical 5Y PE/PB percentiles (strictly gated on minimum sample window)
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

        # True daily forward-adjusted 52W range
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

        # Income & cash flow (aligned to cur_end; prefer TTM over simple seasonal annualization)
        rev = _finite_float(inc.get("revenue"))
        if rev is None:
            rev = _finite_float(inc.get("total_revenue"))
        rev_ttm, rev_used_ttm = _compute_ttm_or_annualized(
            inc_by_se, ts_code, cur_end, "revenue", alt_field="total_revenue"
        )
        ni = _finite_float(inc.get("n_income_attr_p"))
        ocf = _finite_float(cf.get("n_cashflow_act"))
        ocf_ttm, ocf_used_ttm = _compute_ttm_or_annualized(
            cf_by_se, ts_code, cur_end, "n_cashflow_act"
        )
        if ocf_ttm is not None or rev_ttm is not None:
            if (ocf_ttm is None or ocf_used_ttm) and (rev_ttm is None or rev_used_ttm):
                ttm_flow_count += 1
            else:
                annualized_fallback_count += 1

        dedt = _finite_float(fi.get("profit_dedt"))
        rd_exp = _finite_float(inc.get("rd_exp"))

        ocf_yield_pct = (
            (ocf_ttm / mv_yuan * 100.0)
            if (ocf_ttm is not None and mv_yuan and mv_yuan > 0)
            else None
        )
        ocf_to_ni = (ocf / ni) if (ocf is not None and ni is not None and ni > 0) else None
        rd_ratio_pct = (rd_exp / rev * 100.0) if (rd_exp is not None and rev is not None and rev > 0) else None

        # Balance sheet (simplified interest-bearing debt scope)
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
        if debt_ratio_raw is not None:
            debt_ratio = debt_ratio_raw / 100.0 if debt_ratio_raw > 1.0 else debt_ratio_raw
        elif total_liab is not None and total_assets is not None and total_assets > 0:
            debt_ratio = total_liab / total_assets
        else:
            debt_ratio = None

        ar = _finite_float(bs.get("accounts_receiv"))
        ar_to_rev = (ar / rev_ttm) if (ar is not None and rev_ttm is not None and rev_ttm > 0) else None
        cl = _finite_float(bs.get("contract_liab"))
        if cl is None:
            cl = _finite_float(bs.get("adv_receipts"))
        cl_to_rev = (cl / rev_ttm) if (cl is not None and rev_ttm is not None and rev_ttm > 0) else None

        # Prior-year same-quarter comparisons
        prev_fi = fi_by_se.get((ts_code, prev_end), {}) if prev_end else {}
        prev_bs = bs_by_se.get((ts_code, prev_end), {}) if prev_end else {}

        gm = _finite_float(fi.get("grossprofit_margin"))
        prev_gm = _finite_float(prev_fi.get("grossprofit_margin"))
        gm_chg_pp = (gm - prev_gm) if (gm is not None and prev_gm is not None) else None

        roic = _finite_float(fi.get("roic"))
        roic_ann = roic * ann_mult if roic is not None else None
        prev_roic = _finite_float(prev_fi.get("roic"))
        prev_roic_ann = prev_roic * ann_mult if prev_roic is not None else None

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

        gate_val = norm_evr_gates.get(ts_code)
        if gate_val:
            evr_gate_evaluated_count += 1
        else:
            gate_val = "NOT_EVALUATED"
            evr_gate_not_evaluated_count += 1

        candidates.append(
            SevenTrackCandidateInput(
                ticker=ts_code,
                name=name,
                industry=industry,
                mv_yi=round(mv_yi, 2) if mv_yi is not None else None,
                evr_gate=gate_val,
                is_st=("ST" in name.upper() or "退" in name),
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
                rev_yoy_pct=_finite_float(fi.get("tr_yoy")),
                dedt_profit=dedt,
                dedt_yoy_pct=_finite_float(fi.get("dt_netprofit_yoy")),
                q_dedt_yoy_pct=_finite_float(fi.get("q_dtprofit_yoy")),
                contract_liab_yoy_pct=cl_yoy_pct,
                contract_liab_to_rev=cl_to_rev,
                ocf=ocf,
                net_income=ni,
                ocf_yield_pct=ocf_yield_pct,
                ocf_to_ni=ocf_to_ni,
                gross_margin_pct=gm,
                gross_margin_chg_pp=gm_chg_pp,
                roic_pct=roic_ann,
                prev_roic_pct=prev_roic_ann,
                ar_yoy_pct=ar_yoy_pct,
                ar_to_rev=ar_to_rev,
                goodwill_to_equity=gw_to_eq,
                debt_ratio=debt_ratio,
                parent_equity=parent_eq,
                net_cash=net_cash,
                net_cash_to_mv=net_cash_to_mv,
                rd_ratio_pct=rd_ratio_pct,
            )
        )

    if evr_gate_not_evaluated_count > 0:
        warnings.append(
            f"{evr_gate_not_evaluated_count}/{len(candidates)} 支标的尚未运行真实 EVR 财务取证与风险门禁，"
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

    meta = {
        "cache_version": _SNAPSHOT_CACHE_VERSION,
        "as_of": eff_as_of,
        "trade_date": latest_td,
        "periods_queried": periods[:8],
        "count": len(candidates),
        "evr_gate_evaluated_count": evr_gate_evaluated_count,
        "evr_gate_not_evaluated_count": evr_gate_not_evaluated_count,
        "incomplete_table_alignment_count": incomplete_alignment_count,
        "val_history_months": val_history_months,
        "px_52w_daily_sessions": px_52w_daily_sessions,
        "ttm_flow_count": ttm_flow_count,
        "annualized_fallback_count": annualized_fallback_count,
        "net_cash_debt_fields": list(_INTEREST_BEARING_DEBT_FIELDS),
        "warnings": warnings,
    }
    if cdir and candidates and not norm_evr_gates:
        from dataclasses import asdict

        snap_cache = cdir / f"ashare_candidates_{eff_as_of}.json"
        snap_cache.write_text(
            json.dumps(
                {"meta": meta, "candidates": [asdict(c) for c in candidates]},
                ensure_ascii=False,
                allow_nan=False,
            ),
            encoding="utf-8",
        )
    return candidates, meta


__all__ = ["build_ashare_market_snapshot"]
