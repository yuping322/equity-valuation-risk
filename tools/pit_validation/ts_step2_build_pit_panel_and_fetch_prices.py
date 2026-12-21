#!/usr/bin/env python3
"""Tushare Pro Strict PIT — Part 2:
Build 25-Period As-First-Reported PIT Panel (Delisted Included, Daily ST/*ST Excluded,
Strict ann_date <= t0_day) + Fetch Daily OHLCV, Adj Factor & Official Exchange stk_limit."""

from __future__ import annotations

import concurrent.futures
import os
import time
from pathlib import Path

import numpy as np
import pandas as pd

CACHE = Path("artifacts/tushare_pit_cache")
_PRO_CLIENT = None


def _get_pro():
    global _PRO_CLIENT
    if _PRO_CLIENT is None:
        import tushare as ts

        _PRO_CLIENT = ts.pro_api(os.environ["TUSHARE_TOKEN"])
    return _PRO_CLIENT


class _LazyPro:
    def __getattr__(self, name: str):
        return getattr(_get_pro(), name)


pro = _LazyPro()

from tools.pit_validation.ts_step1_fetch_pit_data import REBALANCE_SCHEDULE

FIN_EXCL_INDUSTRIES = {"银行", "保险", "证券", "多元金融"}


def kmeans_pp_5(X: np.ndarray, seed: int = 42, n_clusters: int = 5) -> np.ndarray:
    """Deterministic cross-sectional K-Means++ (zero future lookahead)."""
    n = X.shape[0]
    if n <= n_clusters:
        return np.arange(n) % n_clusters
    mu = np.nanmean(X, axis=0)
    sd = np.nanstd(X, axis=0)
    sd = np.where(sd < 1e-8, 1.0, sd)
    Z = np.nan_to_num((X - mu) / sd, nan=0.0)
    Z = np.clip(Z, -3.5, 3.5)

    rng = np.random.default_rng(seed)
    centers = np.empty((n_clusters, Z.shape[1]), dtype=float)
    centers[0] = Z[rng.integers(0, n)]
    for k in range(1, n_clusters):
        d2 = np.min(np.sum((Z[:, None, :] - centers[None, :k, :]) ** 2, axis=2), axis=1)
        probs = d2 / max(float(d2.sum()), 1e-12)
        centers[k] = Z[rng.choice(n, p=probs)]

    labels = np.zeros(n, dtype=int)
    for _ in range(30):
        dists = np.sum((Z[:, None, :] - centers[None, :, :]) ** 2, axis=2)
        new_labels = np.argmin(dists, axis=1)
        if np.array_equal(new_labels, labels):
            break
        labels = new_labels
        for k in range(n_clusters):
            mask = labels == k
            if mask.any():
                centers[k] = Z[mask].mean(axis=0)

    # Order cluster codes C1..C5 deterministically by mean gross margin + ROE descending
    score = {}
    for k in range(n_clusters):
        mask = labels == k
        score[k] = float(Z[mask, 0].mean() + Z[mask, 2].mean()) if mask.any() else -999.0
    order = [k for k, _ in sorted(score.items(), key=lambda kv: kv[1], reverse=True)]
    remap = {old_k: new_i for new_i, old_k in enumerate(order)}
    return np.array([remap[k] for k in labels], dtype=int)


def build_pit_name_map(nc: pd.DataFrame, sb: pd.DataFrame) -> dict[str, list[tuple[str, str, str]]]:
    """Map ts_code -> list of (start_date, end_date, name) for exact daily ST/*ST lookup."""
    m: dict[str, list[tuple[str, str, str]]] = {}
    has_nc: set[str] = set()
    for r in nc.itertuples(index=False):
        s = str(r.start_date) if pd.notna(r.start_date) else "19900101"
        e = str(r.end_date) if pd.notna(r.end_date) else "20991231"
        m.setdefault(r.ts_code, []).append((s, e, str(r.name)))
        has_nc.add(r.ts_code)
    for r in sb.itertuples(index=False):
        if r.ts_code not in has_nc:
            m.setdefault(r.ts_code, []).append(("19900101", "20991231", str(r.name)))
    return m


def get_pit_name(name_map: dict[str, list[tuple[str, str, str]]], ts_code: str, dt: str) -> str:
    recs = name_map.get(ts_code, [])
    best_name = ""
    best_start = ""
    for s, e, nm in recs:
        if s <= dt <= e and s >= best_start:
            best_start = s
            best_name = nm
    if best_name:
        return best_name
    if recs:
        recs_sorted = sorted(recs, key=lambda x: x[0])
        if dt < recs_sorted[0][0]:
            return recs_sorted[0][2]
        if recs_sorted[-1][1] >= dt:
            return recs_sorted[-1][2]
    return ""


def pick_as_first_reported(df: pd.DataFrame, dt_col: str, cutoff_day: str) -> pd.DataFrame:
    """Strictly select records announced on or before cutoff_day, preferring update_flag=='0' (original filing)."""
    sub = df[df[dt_col].notna() & (df[dt_col].astype(str) <= cutoff_day)].copy()
    if len(sub) == 0:
        return sub
    sub["_uf_rank"] = np.where(sub["update_flag"].astype(str) == "0", 0, 1)
    # Prefer original filing (0), then earliest announcement date
    sub = sub.sort_values(["ts_code", "_uf_rank", dt_col]).drop_duplicates(subset=["ts_code"], keep="first")
    return sub.drop(columns=["_uf_rank"])


def build_panel() -> tuple[pd.DataFrame, pd.DataFrame]:
    sb = pd.read_parquet(CACHE / "stock_basic_all.parquet")
    nc = pd.read_parquet(CACHE / "namechange_all.parquet")
    cal = pd.read_parquet(CACHE / "trade_cal.parquet")
    db_all = pd.read_parquet(CACHE / "daily_basic_25rebs.parquet")
    fi_all = pd.read_parquet(CACHE / "fina_indicator_pit.parquet")
    inc_all = pd.read_parquet(CACHE / "income_pit.parquet")

    open_days = sorted(cal[cal["is_open"] == 1]["cal_date"].tolist())
    name_map = build_pit_name_map(nc, sb)

    # Filter base stock universe: SH/SZ A-shares, non-financial
    sb_a = sb[sb["ts_code"].str.endswith((".SH", ".SZ"))].copy()
    sb_a["is_fin"] = sb_a["industry"].isin(FIN_EXCL_INDUSTRIES)
    sb_a["will_delist_later"] = sb_a["list_status"] == "D"
    sb_map = sb_a.set_index("ts_code")

    fi_by_p = {p: g for p, g in fi_all.groupby("end_date")}
    inc_by_p = {p: g for p, g in inc_all.groupby("end_date")}

    panel_rows = []
    audit_counts = []

    for nom_reb, rep_p, prev_p, plabel, seg in REBALANCE_SCHEDULE:
        t0_day = next(d for d in open_days if d >= nom_reb)
        q_month = rep_p[4:6]
        ann_mult = {"03": 4.0, "06": 2.0, "09": 4.0 / 3.0, "12": 1.0}[q_month]

        db = db_all[db_all["nominal_reb"] == nom_reb].copy()
        # Keep only SH/SZ stocks active on t0_day
        db = db[db["ts_code"].isin(sb_map.index)].copy()
        db["list_date"] = db["ts_code"].map(sb_map["list_date"])
        db["delist_date"] = db["ts_code"].map(sb_map["delist_date"])
        db["industry"] = db["ts_code"].map(sb_map["industry"])
        db["is_fin"] = db["ts_code"].map(sb_map["is_fin"])
        db["will_delist_later"] = db["ts_code"].map(sb_map["will_delist_later"])

        # Strict PIT listing status: listed at least 180 days? (or simply <= t0_day) & not delisted yet
        db = db[(db["list_date"].notna()) & (db["list_date"] <= t0_day)]
        db = db[db["delist_date"].isna() | (db["delist_date"] > t0_day)]
        n_active_all = len(db)
        n_active_delisted_later = int(db["will_delist_later"].sum())

        # Exact daily ST / *ST / 退市整理 exclusion via namechange
        db["pit_name"] = [get_pit_name(name_map, c, t0_day) for c in db["ts_code"]]
        is_st = db["pit_name"].str.contains("ST|退", case=False, na=False)
        n_st_excl = int(is_st.sum())
        db = db[~is_st & (~db["is_fin"])].copy()

        # Strict As-First-Reported Financials (ann_date <= t0_day to avoid restatement leakage)
        fi_cur = pick_as_first_reported(fi_by_p.get(rep_p, pd.DataFrame()), "ann_date", t0_day)
        inc_raw = inc_by_p.get(rep_p, pd.DataFrame())
        inc_dt_col = "ann_date" if (len(inc_raw) > 0 and "ann_date" in inc_raw.columns) else "f_ann_date"
        inc_cur = pick_as_first_reported(inc_raw, inc_dt_col, t0_day)
        if len(inc_cur) > 0 and "f_ann_date" in inc_cur.columns:
            inc_cur = inc_cur[inc_cur["f_ann_date"].isna() | (inc_cur["f_ann_date"].astype(str) <= t0_day)]
        fi_prev = pick_as_first_reported(fi_by_p.get(prev_p, pd.DataFrame()), "ann_date", t0_day)

        m = db.merge(
            fi_cur[["ts_code", "ann_date", "roe", "netprofit_margin", "grossprofit_margin", "ocfps", "profit_dedt", "debt_to_assets", "dt_netprofit_yoy", "update_flag"]],
            on="ts_code", how="inner",
        ).merge(
            inc_cur[["ts_code", "f_ann_date", "total_revenue", "n_income_attr_p"]],
            on="ts_code", how="inner",
        )
        if len(fi_prev) > 0:
            m = m.merge(fi_prev[["ts_code", "profit_dedt"]].rename(columns={"profit_dedt": "prev_profit_dedt"}), on="ts_code", how="left")
        else:
            m["prev_profit_dedt"] = np.nan

        m["roe_ann"] = m["roe"] * ann_mult
        m["rev_yi"] = m["total_revenue"] / 1e8
        m["ni_yi"] = m["n_income_attr_p"] / 1e8
        m["mcap_yi"] = m["total_mv"] / 1e4  # Tushare total_mv is in 万元

        # L1 Quality Clean Pool filter (exact frozen rules)
        l1_mask = (
            (m["roe_ann"] >= 8.0)
            & (m["netprofit_margin"] >= 5.0)
            & (m["ocfps"] > 0)
            & (m["n_income_attr_p"] > 0)
            & (m["total_revenue"] > 0)
            & (m["debt_to_assets"].isna() | (m["debt_to_assets"] < 70.0))
        )
        l1 = m[l1_mask].copy().reset_index(drop=True)

        # Cross-sectional K-Means++ 5 clusters strictly on t0_day
        X = np.column_stack([
            l1["roe_ann"].values,
            l1["netprofit_margin"].values,
            l1["grossprofit_margin"].fillna(l1["grossprofit_margin"].median()).values,
            np.log1p(np.maximum(l1["rev_yi"].values, 0.0)),
        ])
        cl = kmeans_pp_5(X, seed=42, n_clusters=5)
        l1["cluster_code"] = [f"C{i+1}" for i in cl]

        # True rebalance-date Market Cap size tier
        l1["size_tier"] = np.where(
            l1["mcap_yi"] >= 100.0, "大盘(>=100亿)",
            np.where(l1["mcap_yi"] >= 30.0, "中盘(30-100亿)", "小盘(<30亿)")
        )

        # L2 Reasonable Valuation filter
        l1["is_l2"] = (l1["pe_ttm"] > 0) & (l1["pe_ttm"] <= 30.0) & (l1["pb"] > 0) & (l1["pb"] <= 5.0)

        # L3 / V3.1 PIT Fundamental Audit metrics
        l1["kcf_to_ni_pct"] = np.where(
            (l1["n_income_attr_p"] > 0) & l1["profit_dedt"].notna(),
            l1["profit_dedt"] / l1["n_income_attr_p"] * 100.0,
            np.nan,
        )
        l1["kcf_pe_ttm"] = np.where(
            (l1["pe_ttm"] > 0) & (l1["kcf_to_ni_pct"] > 5.0),
            l1["pe_ttm"] / (l1["kcf_to_ni_pct"] / 100.0),
            np.nan,
        )
        # Prefer explicit YoY from PIT prev_profit_dedt, fallback to Tushare dt_netprofit_yoy
        calc_yoy = np.where(
            (l1["prev_profit_dedt"] > 0) & l1["profit_dedt"].notna(),
            (l1["profit_dedt"] / l1["prev_profit_dedt"] - 1.0) * 100.0,
            np.nan,
        )
        l1["kcf_yoy_pct"] = pd.Series(calc_yoy).combine_first(l1["dt_netprofit_yoy"]).values

        # Exact frozen L3 classification
        conds = [
            ~l1["is_l2"],
            l1["kcf_to_ni_pct"].notna() & (l1["kcf_to_ni_pct"] < 70.0),
            l1["kcf_yoy_pct"].notna() & (l1["kcf_yoy_pct"] < -10.0),
            l1["kcf_to_ni_pct"].notna() & (l1["kcf_to_ni_pct"] >= 80.0) & (l1["kcf_yoy_pct"].isna() | (l1["kcf_yoy_pct"] >= 0.0)),
        ]
        choices = ["L1_ONLY", "WATCH", "HOLD", "BUY-High"]
        l1["pit_rating"] = np.select(conds, choices, default="BUY-Medium")

        l1["nominal_reb"] = nom_reb
        l1["t0_day"] = t0_day
        l1["report_period"] = rep_p
        l1["period_label"] = plabel
        l1["segment"] = seg
        panel_rows.append(l1)

        audit_counts.append({
            "period_label": plabel, "segment": seg, "t0_day": t0_day,
            "active_a_shares": n_active_all, "active_future_delisted": n_active_delisted_later,
            "st_excluded": n_st_excl,
            "l1_count": len(l1), "l1_future_delisted": int(l1["will_delist_later"].sum()),
            "l2_count": int(l1["is_l2"].sum()), "l2_future_delisted": int((l1["is_l2"] & l1["will_delist_later"]).sum()),
            "orig_filing_pct": round(float((l1["update_flag"].astype(str) == "0").mean() * 100.0), 1),
        })

    panel = pd.concat(panel_rows, ignore_index=True)
    ac_df = pd.DataFrame(audit_counts)
    panel.to_parquet(CACHE / "ts_pit_panel_25periods.parquet", index=False)
    ac_df.to_csv(CACHE / "ts_pit_universe_audit.csv", index=False, encoding="utf-8-sig")
    print(f"[1] Built Strict PIT 25-period panel: {len(panel)} L1 rows, {panel['ts_code'].nunique()} unique stocks")
    print(f"    Future-delisted stocks passing L1: {panel[panel['will_delist_later']]['ts_code'].nunique()} unique ({panel['will_delist_later'].sum()} stock-periods)")
    print(f"    Future-delisted stocks passing L2: {panel[panel['is_l2'] & panel['will_delist_later']]['ts_code'].nunique()} unique")
    print(f"    Mean as-first-reported (update_flag=0) coverage: {ac_df['orig_filing_pct'].mean():.1f}%")
    return panel, ac_df


def fetch_daily_prices_and_limits(panel: pd.DataFrame):
    cal = pd.read_parquet(CACHE / "trade_cal.parquet")
    open_days = sorted(cal[cal["is_open"] == 1]["cal_date"].tolist())

    # 1. Fetch official exchange stk_limit around all 25 rebalance entry/exit windows (t0 + 1..6 days)
    lim_path = CACHE / "stk_limit_windows.parquet"
    if not lim_path.exists():
        lim_dates = set()
        for nom_reb, _, _, _, _ in REBALANCE_SCHEDULE:
            idx = next(i for i, d in enumerate(open_days) if d >= nom_reb)
            for k in range(0, 7):
                if idx + k < len(open_days):
                    lim_dates.add(open_days[idx + k])
        lim_dates = sorted(lim_dates)
        print(f"[2] Fetching official exchange stk_limit for {len(lim_dates)} rebalance-window trading dates...")
        lim_chunks = []

        def _fetch_lim(dt: str):
            for att in range(4):
                try:
                    return pro.stk_limit(trade_date=dt)
                except Exception:
                    time.sleep(1.0 * (att + 1))
            return pd.DataFrame()

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            for df in ex.map(_fetch_lim, lim_dates):
                if df is not None and len(df) > 0:
                    lim_chunks.append(df)
        lim_all = pd.concat(lim_chunks, ignore_index=True)
        lim_all.to_parquet(lim_path, index=False)
        print(f"    stk_limit_windows saved: {len(lim_all)} rows")
    else:
        print("[2] stk_limit_windows cached")

    # 2. Fetch daily OHLCV + adj_factor for all unique L1 symbols (2018-10-20 ~ 2026-12-18)
    # Using daily(ts_code=...) + adj_factor(ts_code=...) in parallel; each call returns ~1980 rows (well under 6000 limit!)
    px_path = CACHE / "daily_hfq_l1_universe.parquet"
    if not px_path.exists():
        syms = sorted(panel["ts_code"].unique().tolist())
        print(f"[3] Fetching daily OHLCV + adj_factor for {len(syms)} unique L1 stocks (including delisted)...")
        t0 = time.time()

        def _fetch_sym(code: str):
            for att in range(4):
                try:
                    d1 = pro.daily(ts_code=code, start_date="20181020", end_date="20261218", fields="ts_code,trade_date,open,high,low,close,vol")
                    d2 = pro.adj_factor(ts_code=code, start_date="20181020", end_date="20261218", fields="ts_code,trade_date,adj_factor")
                    if d1 is None or len(d1) == 0:
                        return None
                    if d2 is not None and len(d2) > 0:
                        m = d1.merge(d2, on=["ts_code", "trade_date"], how="left")
                    else:
                        m = d1.copy()
                        m["adj_factor"] = 1.0
                    m = m.sort_values("trade_date")
                    m["adj_factor"] = m["adj_factor"].ffill().bfill().fillna(1.0)
                    # Backward-adjusted (HFQ) total-return prices for exact dividend + split reinvestment!
                    m["open_hfq"] = m["open"] * m["adj_factor"]
                    m["close_hfq"] = m["close"] * m["adj_factor"]
                    return m[["ts_code", "trade_date", "open", "high", "low", "close", "vol", "adj_factor", "open_hfq", "close_hfq"]]
                except Exception:
                    time.sleep(0.8 * (att + 1))
            return None

        results = []
        failed = 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            for idx, res in enumerate(ex.map(_fetch_sym, syms), 1):
                if res is not None and len(res) > 0:
                    results.append(res)
                else:
                    failed += 1
                if idx % 400 == 0 or idx == len(syms):
                    print(f"    progress: {idx}/{len(syms)} ({len(results)} ok, {failed} empty, {time.time()-t0:.1f}s)")

        px_all = pd.concat(results, ignore_index=True)
        px_all.to_parquet(px_path, index=False)
        print(f"    daily_hfq_l1_universe saved: {len(px_all)} rows across {px_all['ts_code'].nunique()} stocks ({time.time()-t0:.1f}s)")
    else:
        print("[3] daily_hfq_l1_universe cached")


def main():
    panel, _ = build_panel()
    fetch_daily_prices_and_limits(panel)


if __name__ == "__main__":
    main()
