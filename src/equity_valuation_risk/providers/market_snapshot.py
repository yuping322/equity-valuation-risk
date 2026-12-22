"""Full A-share PIT cross-sectional market snapshot builder (Tushare Pro primary).

Feeds ``SevenTrackCandidateInput`` directly into the 8-track subjective screener
(``evr screen weekly``) with zero Lixinger dependency. Uses ``TushareProvider.query_table``
(pure HTTP, easily mocked in unit tests) and caches historical valuation samples locally
so weekly runs stay fast and inexpensive.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
from pathlib import Path
from typing import Any

from equity_valuation_risk.deep_research.seven_track_screener import (
    SevenTrackCandidateInput,
)
from equity_valuation_risk.providers.tushare_provider import TushareProvider

_FINANCIAL_INDUSTRIES = frozenset({"银行", "保险", "证券", "多元金融"})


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


def _recent_report_periods(as_of_iso: str, count: int = 3) -> list[str]:
    """Return candidate YYYYMMDD report period ends descending up to as_of_iso."""
    d = dt.date.fromisoformat(as_of_iso[:10])
    out: list[str] = []
    y = d.year
    for year in range(y, y - 3, -1):
        for mmdd in ("1231", "0930", "0630", "0331"):
            cand = f"{year}{mmdd}"
            if cand <= d.strftime("%Y%m%d"):
                out.append(cand)
    return out[: max(count, 6)]


def _percentile_rank(current: float | None, history: list[float]) -> float | None:
    if current is None or not math.isfinite(current) or len(history) < 3:
        return None
    valid = [x for x in history if math.isfinite(x)]
    if len(valid) < 3:
        return None
    below_or_eq = sum(1 for x in valid if x <= current)
    return round(below_or_eq / len(valid), 4)


def _pick_latest_pit_by_stock(
    rows: list[dict[str, Any]],
    cutoff_ymd: str,
) -> dict[str, dict[str, Any]]:
    """Select the newest PIT-visible period per ts_code (preferring update_flag='0' original)."""
    best: dict[str, dict[str, Any]] = {}
    for r in rows:
        ts_code = str(r.get("ts_code") or "").strip().upper()
        if not ts_code:
            continue
        ann = _norm_ymd(r.get("ann_date") or r.get("f_ann_date"))
        end = _norm_ymd(r.get("end_date"))
        if not end or not ann or ann > cutoff_ymd:
            continue
        uf_rank = 0 if str(r.get("update_flag") or "0") == "0" else 1
        prev = best.get(ts_code)
        if prev is None:
            best[ts_code] = {**r, "_end": end, "_ann": ann, "_uf": uf_rank}
            continue
        if end > prev["_end"] or (end == prev["_end"] and uf_rank < prev["_uf"]):
            best[ts_code] = {**r, "_end": end, "_ann": ann, "_uf": uf_rank}
    return best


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
    as_of_iso: str,
    open_days: list[str],
    cache_path: Path | None,
    warnings: list[str],
) -> dict[str, Any]:
    """Load cached 5Y monthly/quarterly valuation & 52w price history and fetch only missing dates."""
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

    # Sample ~1 trade date per month for the last 5Y, keeping at most 24 missing fetches per run
    by_ym: dict[str, str] = {}
    for td in open_days:
        by_ym[td[:6]] = td
    sample_dates = sorted(by_ym.values())
    # Trim to last 60 monthly points
    sample_dates = sample_dates[-60:]

    existing_dates = set(history.get("_dates") or [])
    missing_dates = [d for d in sample_dates if d not in existing_dates]
    # Keep network calls bounded per run (oldest gaps skipped if too many, newest prioritized)
    to_fetch = missing_dates[-24:]
    by_stock: dict[str, dict[str, list[float]]] = history.get("stocks") or {}

    one_year_ago = (dt.date.fromisoformat(as_of_iso[:10]) - dt.timedelta(days=365)).strftime("%Y%m%d")
    fetched_any = False
    for td in to_fetch:
        try:
            rows = tp.query_table(
                "daily_basic",
                {"trade_date": td},
                fields="ts_code,close,pe_ttm,pb",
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
            entry = by_stock.setdefault(sym, {"pe": [], "pb": [], "px_52w": []})
            pe = _finite_float(r.get("pe_ttm"))
            pb = _finite_float(r.get("pb"))
            px = _finite_float(r.get("close"))
            if pe is not None and pe > 0:
                entry["pe"].append(round(pe, 3))
                entry["pe"] = entry["pe"][-60:]
            if pb is not None and pb > 0:
                entry["pb"].append(round(pb, 3))
                entry["pb"] = entry["pb"][-60:]
            if px is not None and px > 0 and td >= one_year_ago:
                entry["px_52w"].append(round(px, 3))
                entry["px_52w"] = entry["px_52w"][-15:]

    history = {"_dates": sorted(existing_dates)[-60:], "stocks": by_stock}
    if fetched_any and cache_path:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            json.dumps(history, ensure_ascii=False, allow_nan=False),
            encoding="utf-8",
        )
    return history


def build_ashare_market_snapshot(
    as_of: str | None = None,
    *,
    tushare_provider: TushareProvider | None = None,
    tushare_token: str | None = None,
    cache_dir: str | Path | None = None,
    exclude_financial: bool = True,
    fetch_val_history: bool = True,
) -> tuple[list[SevenTrackCandidateInput], dict[str, Any]]:
    """Build a PIT-filtered full A-share cross-sectional snapshot for the 8-track screener.

    Returns ``(candidates, meta)`` where ``meta`` documents trade date, counts, and warnings.
    """
    eff_as_of = (as_of or dt.date.today().isoformat())[:10]
    cutoff_ymd = eff_as_of.replace("-", "")
    warnings: list[str] = []

    cdir = Path(cache_dir) if cache_dir else None
    if cdir:
        cdir.mkdir(parents=True, exist_ok=True)
        snap_cache = cdir / f"ashare_candidates_{eff_as_of}.json"
        if snap_cache.exists():
            try:
                cached = json.loads(snap_cache.read_text(encoding="utf-8"))
                cands = [SevenTrackCandidateInput(**row) for row in (cached.get("candidates") or [])]
                return cands, dict(cached.get("meta") or {})
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                pass

    tok = (tushare_token if tushare_token is not None else os.getenv("TUSHARE_TOKEN", "")).strip()
    tp = tushare_provider or TushareProvider(token=tok)
    if not tp.is_available:
        warnings.append("TUSHARE_TOKEN 未配置，无法拉取全市场快照。请设置环境变量 TUSHARE_TOKEN。")
        return [], {"as_of": eff_as_of, "trade_date": None, "count": 0, "warnings": warnings}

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
            previous, tushare_provider=tp, cache_dir=cache_dir,
            exclude_financial=exclude_financial, fetch_val_history=fetch_val_history,
        )
        meta["warnings"] = [*meta.get("warnings", []), f"{eff_as_of} 日行情尚不可用，采用 {previous} 快照。"]
        return cands, meta
    if not db_rows:
        warnings.append(f"daily_basic({latest_td}) 无数据")
        return [], {"as_of": eff_as_of, "trade_date": latest_td, "count": 0, "warnings": warnings}
    db_map: dict[str, dict[str, Any]] = {}
    for r in db_rows:
        ts_code = str(r.get("ts_code") or "").strip().upper()
        if ts_code:
            db_map[ts_code] = r

    # 4. Cached 5Y historical valuation percentiles & 52w price position
    val_hist_stocks: dict[str, dict[str, list[float]]] = {}
    if fetch_val_history:
        vh_path = (cdir / "val_history_5y.json") if cdir else None
        val_hist = _load_or_update_val_history(
            tp,
            as_of_iso=eff_as_of,
            open_days=open_days,
            cache_path=vh_path,
            warnings=warnings,
        )
        val_hist_stocks = val_hist.get("stocks") or {}

    # 5. Latest PIT financial statements across recent 6 candidate periods
    # (6 quarters ensures the prior-year same quarter is always present for YoY/margin diffs)
    periods = _recent_report_periods(eff_as_of, count=6)
    fi_rows: list[dict[str, Any]] = []
    inc_rows: list[dict[str, Any]] = []
    bs_rows: list[dict[str, Any]] = []
    cf_rows: list[dict[str, Any]] = []

    for p in periods[:6]:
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
                "ts_code,ann_date,f_ann_date,end_date,update_flag,money_cap,st_borr,lt_borr,non_cur_liab_due_1y,bond_payable,lease_liab,accounts_receiv,contract_liab,adv_receipts,goodwill,total_hldr_eqy_exc_min_int,total_assets,total_liab",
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

    fi_latest = _pick_latest_pit_by_stock(fi_rows, cutoff_ymd)
    inc_latest = _pick_latest_pit_by_stock(inc_rows, cutoff_ymd)
    bs_latest = _pick_latest_pit_by_stock(bs_rows, cutoff_ymd)
    cf_latest = _pick_latest_pit_by_stock(cf_rows, cutoff_ymd)

    # Index prior-year same-quarter rows for YoY / margin-change comparisons
    def _index_by_stock_end(rows: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
        idx: dict[tuple[str, str], dict[str, Any]] = {}
        for r in rows:
            ts = str(r.get("ts_code") or "").strip().upper()
            end = _norm_ymd(r.get("end_date"))
            ann = _norm_ymd(r.get("ann_date") or r.get("f_ann_date"))
            if not ts or not end or not ann or ann > cutoff_ymd:
                continue
            key = (ts, end)
            if key not in idx or str(r.get("update_flag") or "0") == "0":
                idx[key] = r
        return idx

    fi_by_se = _index_by_stock_end(fi_rows)
    bs_by_se = _index_by_stock_end(bs_rows)

    candidates: list[SevenTrackCandidateInput] = []
    for ts_code, basic in sorted(basic_map.items()):
        db = db_map.get(ts_code)
        if not db:
            continue
        fi = fi_latest.get(ts_code, {})
        inc = inc_latest.get(ts_code, {})
        bs = bs_latest.get(ts_code, {})
        cf = cf_latest.get(ts_code, {})
        if not fi and not inc and not bs:
            continue

        cur_end = str(fi.get("_end") or inc.get("_end") or bs.get("_end") or "")
        prev_end = f"{int(cur_end[:4]) - 1}{cur_end[4:8]}" if len(cur_end) == 8 and cur_end[:4].isdigit() else ""
        ann_iso = _fmt_iso(str(fi.get("_ann") or inc.get("_ann") or bs.get("_ann") or ""))
        ann_mult = _annualization_factor(cur_end) if cur_end else 1.0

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

        # Historical valuation percentiles & 52w price position
        vh = val_hist_stocks.get(ts_code) or {}
        pe_pct_5y = _percentile_rank(pe_ttm, vh.get("pe") or []) if (pe_ttm is not None and pe_ttm > 0) else None
        pb_pct_5y = _percentile_rank(pb, vh.get("pb") or []) if (pb is not None and pb > 0) else None
        px_hist = list(vh.get("px_52w") or [])
        if price is not None and price > 0:
            px_hist.append(price)
        high_52w = max(px_hist) if len(px_hist) >= 2 else None
        low_52w = min(px_hist) if len(px_hist) >= 2 else None
        pos_52w = (
            round((price - low_52w) / (high_52w - low_52w), 4)
            if (price is not None and high_52w is not None and low_52w is not None and high_52w > low_52w)
            else None
        )

        # Income & cash flow
        rev = _finite_float(inc.get("revenue"))
        if rev is None:
            rev = _finite_float(inc.get("total_revenue"))
        ni = _finite_float(inc.get("n_income_attr_p"))
        ocf = _finite_float(cf.get("n_cashflow_act"))
        dedt = _finite_float(fi.get("profit_dedt"))
        rd_exp = _finite_float(inc.get("rd_exp"))

        ocf_yield_pct = (ocf * ann_mult / mv_yuan * 100.0) if (ocf is not None and mv_yuan and mv_yuan > 0) else None
        ocf_to_ni = (ocf / ni) if (ocf is not None and ni is not None and ni > 0) else None
        rd_ratio_pct = (rd_exp / rev * 100.0) if (rd_exp is not None and rev is not None and rev > 0) else None

        # Balance sheet
        cash = _finite_float(bs.get("money_cap"))
        total_debt = sum(
            _finite_float(bs.get(k)) or 0.0
            for k in ("st_borr", "lt_borr", "non_cur_liab_due_1y", "bond_payable", "lease_liab")
        )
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
        ar_to_rev = (ar / (rev * ann_mult)) if (ar is not None and rev is not None and rev > 0) else None
        cl = _finite_float(bs.get("contract_liab"))
        if cl is None:
            cl = _finite_float(bs.get("adv_receipts"))
        cl_to_rev = (cl / (rev * ann_mult)) if (cl is not None and rev is not None and rev > 0) else None

        # Prior-year comparisons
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
        ar_yoy_pct = ((ar - prev_ar) / prev_ar * 100.0) if (ar is not None and prev_ar is not None and prev_ar > 0) else None
        prev_cl = _finite_float(prev_bs.get("contract_liab"))
        if prev_cl is None:
            prev_cl = _finite_float(prev_bs.get("adv_receipts"))
        cl_yoy_pct = ((cl - prev_cl) / prev_cl * 100.0) if (cl is not None and prev_cl is not None and prev_cl > 0) else None

        candidates.append(
            SevenTrackCandidateInput(
                ticker=ts_code,
                name=name,
                industry=industry,
                mv_yi=round(mv_yi, 2) if mv_yi is not None else None,
                evr_gate="PASS",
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

    meta = {
        "as_of": eff_as_of,
        "trade_date": latest_td,
        "periods_queried": periods[:6],
        "count": len(candidates),
        "warnings": warnings,
    }
    if cdir and candidates:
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
