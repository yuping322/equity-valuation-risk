#!/usr/bin/env python3
"""Tushare Pro Strict PIT — Part 3:
Full 8-Year (2018-11 ~ 2026-12, 25 Periods: 12 OOS + 13 IS) Institutional Backtest,
Official Exchange Limit-Up/Down & Delisting Audit, Size-Matched & Industry Attribution,
OOS+IS+8Y Parameter Sensitivity Plateau, and Auditable CSV Exports."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

CACHE = Path("artifacts/tushare_pit_cache")
OUT_DIR = Path("artifacts/output/tushare_strict_pit_8y")

RF_ANNUAL = 0.02
STAMP_CUTOFF = "20230828"  # Sell-side stamp duty halved 0.10% -> 0.05%

TIER_SLIP_COMM_1SIDE = {
    "大盘(>=100亿)": 0.0007,
    "中盘(30-100亿)": 0.0013,
    "小盘(<30亿)": 0.0025,
}


def stamp_duty_sell(ymd: str) -> float:
    return 0.0010 if ymd < STAMP_CUTOFF else 0.0005


def select_v3_topk(df_p: pd.DataFrame, kcf_min: float = 70.0, pe_max: float | None = None, top_k: int = 10) -> pd.DataFrame:
    sub = df_p[df_p["is_l2"] & (df_p["kcf_to_ni_pct"] >= kcf_min) & (df_p["kcf_pe_ttm"] > 0)].copy()
    if pe_max is not None:
        sub = sub[sub["kcf_pe_ttm"] <= pe_max]
    return sub.sort_values("kcf_pe_ttm").groupby("cluster_code", group_keys=False).head(top_k)


def simulate_tushare_strict(
    holdings_by_t0: dict[str, pd.DataFrame],
    t0_dates: list[str],
    all_dates: list[str],
    close_hfq: pd.DataFrame,
    open_hfq: pd.DataFrame,
    raw_open: pd.DataFrame,
    raw_high: pd.DataFrame,
    raw_low: pd.DataFrame,
    vol_piv: pd.DataFrame,
    up_lim: pd.DataFrame,
    dn_lim: pd.DataFrame,
    exec_mode: str = "t1_open",
    filter_limit: bool = True,
    cost_mult: float = 1.0,
    record_trades: bool = False,
) -> tuple[pd.Series, list[dict[str, Any]], list[dict[str, Any]]]:
    """Institutional strict execution with official exchange stk_limit (up_limit/down_limit) & delisting handling."""
    nav = pd.Series(index=all_dates, dtype=float)
    period_logs: list[dict[str, Any]] = []
    trade_rows: list[dict[str, Any]] = []
    date_to_idx = {d: i for i, d in enumerate(all_dates)}

    current_nav = 1.0
    prev_weights: dict[str, float] = {}
    prev_tier_map: dict[str, str] = {}
    started = False

    for idx, t0_d in enumerate(t0_dates):
        i0 = date_to_idx.get(t0_d)
        if i0 is None:
            cands = [i for i, d in enumerate(all_dates) if d >= t0_d]
            if not cands:
                break
            i0 = cands[0]
        i_start = (i0 + 1) if (exec_mode == "t1_open" and i0 + 1 < len(all_dates)) else i0
        start_d = all_dates[i_start]

        if idx + 1 < len(t0_dates):
            nt0 = t0_dates[idx + 1]
            ni0 = date_to_idx.get(nt0)
            if ni0 is None:
                nc = [i for i, d in enumerate(all_dates) if d >= nt0]
                ni0 = nc[0] if nc else len(all_dates) - 1
            i_end = (ni0 + 1) if (exec_mode == "t1_open" and ni0 + 1 < len(all_dates)) else ni0
        else:
            i_end = len(all_dates) - 1
        end_d = all_dates[i_end]

        sub_dates = all_dates[i_start : i_end + 1]
        if len(sub_dates) < 2:
            continue

        df_h = holdings_by_t0.get(t0_d, pd.DataFrame())
        valid_rows = []
        skipped_susp = 0
        skipped_limit_up = 0
        for row in df_h.itertuples(index=False):
            sym = row.ts_code
            if sym not in close_hfq.columns:
                skipped_susp += 1
                continue
            px_entry = open_hfq.at[start_d, sym] if exec_mode == "t1_open" else close_hfq.at[start_d, sym]
            v_entry = vol_piv.at[start_d, sym] if sym in vol_piv.columns else np.nan
            if pd.isna(px_entry) or px_entry <= 0 or (pd.notna(v_entry) and v_entry <= 0):
                skipped_susp += 1
                continue
            if filter_limit and start_d in up_lim.index and sym in up_lim.columns:
                ul = up_lim.at[start_d, sym]
                ro = raw_open.at[start_d, sym]
                rl = raw_low.at[start_d, sym]
                # Official exchange one-word limit-up at open (cannot buy)
                if pd.notna(ul) and pd.notna(ro) and pd.notna(rl) and ro >= ul - 1e-4 and rl >= ul - 1e-4:
                    skipped_limit_up += 1
                    continue
            valid_rows.append(row)

        n = len(valid_rows)
        if n == 0:
            if prev_weights:
                sd_sell = stamp_duty_sell(start_d)
                liq_cost = sum(
                    w * (TIER_SLIP_COMM_1SIDE.get(prev_tier_map.get(s, "中盘(30-100亿)"), 0.0013) + sd_sell) * cost_mult
                    for s, w in prev_weights.items()
                )
                current_nav *= 1.0 - liq_cost
            for d in sub_dates:
                nav.at[d] = current_nav
            prev_weights = {}
            prev_tier_map = {}
            continue

        syms = [r.ts_code for r in valid_rows]
        tier_map = {r.ts_code: r.size_tier for r in valid_rows}
        new_weights = {s: 1.0 / n for s in syms}

        all_syms = set(prev_weights.keys()) | set(new_weights.keys())
        turnover = 1.0 if not started else 0.5 * sum(abs(new_weights.get(s, 0.0) - prev_weights.get(s, 0.0)) for s in all_syms)

        sd_sell = stamp_duty_sell(start_d)
        cost_rate = 0.0
        for s in all_syms:
            dw = new_weights.get(s, 0.0) - prev_weights.get(s, 0.0)
            s_tier = tier_map.get(s, prev_tier_map.get(s, "中盘(30-100亿)"))
            base_c = TIER_SLIP_COMM_1SIDE.get(s_tier, 0.0013)
            if dw > 0:
                cost_rate += dw * base_c * cost_mult
            elif dw < 0:
                cost_rate += abs(dw) * (base_c + sd_sell) * cost_mult

        started = True
        nav_after_cost = current_nav * (1.0 - cost_rate)

        sub_close = close_hfq.loc[sub_dates, syms].ffill()
        entry_px = open_hfq.loc[start_d, syms] if exec_mode == "t1_open" else close_hfq.loc[start_d, syms]
        rel_mat = sub_close.divide(entry_px, axis=1)

        # Exit price check: official exchange limit-down deferral (up to 5 trading days)
        deferred_ld = 0
        if exec_mode == "t1_open" and idx + 1 < len(t0_dates):
            exit_px_vals = {}
            for s in syms:
                epx = open_hfq.at[end_d, s] if s in open_hfq.columns else np.nan
                is_ld = False
                if filter_limit and end_d in dn_lim.index and s in dn_lim.columns:
                    dl = dn_lim.at[end_d, s]
                    ro = raw_open.at[end_d, s]
                    rh = raw_high.at[end_d, s]
                    if pd.notna(dl) and pd.notna(ro) and pd.notna(rh) and ro <= dl + 1e-4 and rh <= dl + 1e-4:
                        is_ld = True
                if is_ld or pd.isna(epx) or epx <= 0:
                    if is_ld:
                        deferred_ld += 1
                    # Try next 5 trading days for first tradable open; else fall back to last traded close_hfq
                    found = np.nan
                    for k in range(1, 6):
                        if i_end + k >= len(all_dates):
                            break
                        nd = all_dates[i_end + k]
                        cand_px = open_hfq.at[nd, s] if s in open_hfq.columns else np.nan
                        cand_v = vol_piv.at[nd, s] if s in vol_piv.columns else np.nan
                        cand_ld = False
                        if filter_limit and nd in dn_lim.index and s in dn_lim.columns:
                            ndl = dn_lim.at[nd, s]
                            nro = raw_open.at[nd, s]
                            nrh = raw_high.at[nd, s]
                            if pd.notna(ndl) and pd.notna(nro) and pd.notna(nrh) and nro <= ndl + 1e-4 and nrh <= ndl + 1e-4:
                                cand_ld = True
                        if (not cand_ld) and pd.notna(cand_px) and cand_px > 0 and (pd.isna(cand_v) or cand_v > 0):
                            found = cand_px
                            break
                    epx = found if pd.notna(found) else float(sub_close[s].iloc[-1])
                exit_px_vals[s] = float(epx)
            exit_px = pd.Series(exit_px_vals)
            rel_mat.iloc[-1] = exit_px / entry_px
        else:
            exit_px = sub_close.iloc[-1]

        port_rel = rel_mat.mean(axis=1)
        for d, vr in port_rel.items():
            nav.at[d] = nav_after_cost * float(vr)

        end_nav = float(nav.at[end_d])
        period_ret = (end_nav / current_nav - 1.0) * 100.0
        end_rel = rel_mat.iloc[-1]
        tot_rel = float(end_rel.sum())
        prev_weights = {s: float(end_rel[s]) / tot_rel for s in syms} if tot_rel > 0 else new_weights
        prev_tier_map = dict(tier_map)

        period_logs.append({
            "t0_day": t0_d,
            "actual_entry_date": start_d,
            "actual_exit_date": end_d,
            "n_stocks": n,
            "n_future_delisted": int(sum(1 for r in valid_rows if bool(r.will_delist_later))),
            "skipped_susp": skipped_susp,
            "skipped_limit_up": skipped_limit_up,
            "deferred_limit_down": deferred_ld,
            "turnover_pct": round(turnover * 100.0, 1),
            "cost_pct": round(cost_rate * 100.0, 3),
            "period_ret_pct": round(period_ret, 2),
        })

        if record_trades:
            for r in valid_rows:
                s = r.ts_code
                ep = float(entry_px[s])
                xp = float(exit_px[s])
                sret = (xp / ep - 1.0) * 100.0 if ep > 0 else np.nan
                trade_rows.append({
                    "segment": r.segment,
                    "period_label": r.period_label,
                    "t0_day": t0_d,
                    "actual_entry_date": start_d,
                    "actual_exit_date": end_d,
                    "ts_code": s,
                    "pit_name": r.pit_name,
                    "industry": r.industry,
                    "cluster_code": r.cluster_code,
                    "size_tier": r.size_tier,
                    "mcap_yi": round(float(r.mcap_yi), 2) if pd.notna(r.mcap_yi) else None,
                    "ann_date": str(r.ann_date),
                    "update_flag": str(r.update_flag),
                    "will_delist_later": bool(r.will_delist_later),
                    "delist_date": str(r.delist_date) if pd.notna(r.delist_date) else "",
                    "weight_pct": round(100.0 / n, 3),
                    "kcf_to_ni_pct": round(float(r.kcf_to_ni_pct), 1) if pd.notna(r.kcf_to_ni_pct) else None,
                    "kcf_pe_ttm": round(float(r.kcf_pe_ttm), 2) if pd.notna(r.kcf_pe_ttm) else None,
                    "pe_ttm": round(float(r.pe_ttm), 2) if pd.notna(r.pe_ttm) else None,
                    "pb": round(float(r.pb), 2) if pd.notna(r.pb) else None,
                    "entry_px_hfq": round(ep, 3),
                    "exit_px_hfq": round(xp, 3),
                    "stock_ret_pct": round(sret, 2),
                })

        current_nav = end_nav

    return nav.dropna(), period_logs, trade_rows


def calc_metrics(nav: pd.Series, bench: pd.Series, plogs: list[dict] | None = None) -> dict[str, Any]:
    common = nav.index.intersection(bench.index)
    if len(common) < 5:
        return {"cum_pct": np.nan, "cagr_pct": np.nan, "bench_cagr_pct": np.nan, "excess_cagr_pct": np.nan, "max_dd_pct": np.nan, "sharpe": np.nan, "calmar": np.nan, "ir": np.nan}
    n_c = nav.loc[common] / nav.loc[common].iloc[0]
    b_c = bench.loc[common] / bench.loc[common].iloc[0]
    days = (pd.to_datetime(common[-1]) - pd.to_datetime(common[0])).days
    yrs = max(days / 365.25, 0.1)

    cum = (n_c.iloc[-1] - 1.0) * 100.0
    cagr = (n_c.iloc[-1] ** (1.0 / yrs) - 1.0) * 100.0
    b_cagr = (b_c.iloc[-1] ** (1.0 / yrs) - 1.0) * 100.0
    ex_cagr = cagr - b_cagr

    rets = n_c.pct_change().dropna()
    b_rets = b_c.pct_change().dropna()
    vol = rets.std() * math.sqrt(252) * 100.0
    sharpe = ((cagr / 100.0) - RF_ANNUAL) / (vol / 100.0) if vol > 1e-6 else 0.0
    mdd = float((n_c / n_c.cummax() - 1.0).min()) * 100.0
    calmar = cagr / abs(mdd) if abs(mdd) > 1e-6 else 0.0
    te = (rets - b_rets).std() * math.sqrt(252) * 100.0
    ir = ex_cagr / te if te > 1e-6 else 0.0

    res: dict[str, Any] = {
        "cum_pct": round(cum, 2), "cagr_pct": round(cagr, 2), "bench_cagr_pct": round(b_cagr, 2),
        "excess_cagr_pct": round(ex_cagr, 2), "max_dd_pct": round(mdd, 2),
        "sharpe": round(sharpe, 2), "calmar": round(calmar, 2), "ir": round(ir, 2),
    }
    if plogs:
        res["avg_n"] = round(float(np.mean([p["n_stocks"] for p in plogs])), 1)
        res["avg_to_pct"] = round(float(np.mean([p["turnover_pct"] for p in plogs[1:]])), 1) if len(plogs) > 1 else 0.0
        res["skipped_limit_up"] = int(sum(p["skipped_limit_up"] for p in plogs))
        res["deferred_limit_down"] = int(sum(p["deferred_limit_down"] for p in plogs))
        res["skipped_susp"] = int(sum(p["skipped_susp"] for p in plogs))
        res["delisted_hits"] = int(sum(p["n_future_delisted"] for p in plogs))
    return res


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    panel = pd.read_parquet(CACHE / "ts_pit_panel_25periods.parquet")
    px = pd.read_parquet(CACHE / "daily_hfq_l1_universe.parquet")
    lim = pd.read_parquet(CACHE / "stk_limit_windows.parquet")
    bm = pd.read_parquet(CACHE / "benchmarks_ts.parquet")

    print("Pivoting daily price & official exchange limit matrices...")
    close_hfq = px.pivot_table(index="trade_date", columns="ts_code", values="close_hfq", aggfunc="last").sort_index()
    open_hfq = px.pivot_table(index="trade_date", columns="ts_code", values="open_hfq", aggfunc="last").sort_index()
    raw_open = px.pivot_table(index="trade_date", columns="ts_code", values="open", aggfunc="last").sort_index()
    raw_high = px.pivot_table(index="trade_date", columns="ts_code", values="high", aggfunc="last").sort_index()
    raw_low = px.pivot_table(index="trade_date", columns="ts_code", values="low", aggfunc="last").sort_index()
    vol_piv = px.pivot_table(index="trade_date", columns="ts_code", values="vol", aggfunc="last").sort_index()
    up_lim = lim.pivot_table(index="trade_date", columns="ts_code", values="up_limit", aggfunc="last").sort_index()
    dn_lim = lim.pivot_table(index="trade_date", columns="ts_code", values="down_limit", aggfunc="last").sort_index()

    bm_piv = bm.pivot_table(index="trade_date", columns="ts_code", values="close", aggfunc="last").sort_index()
    hs300 = bm_piv["000300.SH"].dropna()
    zz500 = bm_piv["000905.SH"].dropna()
    zz1000 = bm_piv["000852.SH"].dropna()

    all_dates = sorted(close_hfq.index.tolist())
    all_t0 = sorted(panel["t0_day"].unique().tolist())
    oos_t0 = sorted(panel[panel["segment"] == "OOS"]["t0_day"].unique().tolist())
    is_t0 = sorted(panel[panel["segment"] == "IS"]["t0_day"].unique().tolist())
    split_day = is_t0[0]  # 20221101 -> T+1 is 20221102
    label_map = panel.groupby("t0_day")["period_label"].first().to_dict()
    seg_map = panel.groupby("t0_day")["segment"].first().to_dict()

    # Helper to run strategy across full 8Y and slice cleanly into OOS (<= 20221102) and IS (>= 20221102)
    def run_all_windows(name: str, h_map: dict[str, pd.DataFrame], exec_mode="t1_open", filter_limit=True, cost_mult=1.0, record_trades=False):
        nav8, plogs8, trades8 = simulate_tushare_strict(
            h_map, all_t0, all_dates, close_hfq, open_hfq, raw_open, raw_high, raw_low, vol_piv, up_lim, dn_lim,
            exec_mode=exec_mode, filter_limit=filter_limit, cost_mult=cost_mult, record_trades=record_trades,
        )
        # Split date is actual entry date of 13th period (2022Q3)
        oos_end_d = plogs8[len(oos_t0) - 1]["actual_exit_date"]
        is_start_d = plogs8[len(oos_t0)]["actual_entry_date"]
        nav_oos = nav8.loc[:oos_end_d]
        nav_is = nav8.loc[is_start_d:]
        plogs_oos = plogs8[:len(oos_t0)]
        plogs_is = plogs8[len(oos_t0):]
        return {
            "name": name,
            "nav8": nav8, "nav_oos": nav_oos, "nav_is": nav_is,
            "plogs8": plogs8, "trades8": trades8,
            "m8": calc_metrics(nav8, hs300, plogs8),
            "m_oos": calc_metrics(nav_oos, hs300, plogs_oos),
            "m_is": calc_metrics(nav_is, hs300, plogs_is),
        }

    # Build portfolio maps across all 25 periods
    h_v31 = {d: select_v3_topk(panel[panel["t0_day"] == d], 70.0, None, 10) for d in all_t0}
    h_v32 = {d: select_v3_topk(panel[panel["t0_day"] == d], 70.0, None, 20) for d in all_t0}
    h_l3tb = {d: panel[(panel["t0_day"] == d) & (panel["pit_rating"].isin(["BUY-High", "BUY-Medium"]))] for d in all_t0}
    h_l3bh = {d: panel[(panel["t0_day"] == d) & (panel["pit_rating"] == "BUY-High")] for d in all_t0}
    h_l2 = {d: panel[(panel["t0_day"] == d) & (panel["is_l2"])] for d in all_t0}
    h_l1 = {d: panel[panel["t0_day"] == d] for d in all_t0}
    h_watch = {d: panel[(panel["t0_day"] == d) & (panel["pit_rating"] == "WATCH")] for d in all_t0}

    runs = [
        run_all_windows("V3.1 冻结版 Top50 (T+1开盘+官方涨跌停+1x成本)", h_v31, "t1_open", True, 1.0, record_trades=True),
        run_all_windows("V3.1 冻结版 Top50 (T0收盘基准)", h_v31, "t0_close", False, 1.0),
        run_all_windows("V3.1 冻结版 Top50 (成本压力 1.5x)", h_v31, "t1_open", True, 1.5),
        run_all_windows("V3.1 冻结版 Top50 (成本压力 2.0x)", h_v31, "t1_open", True, 2.0),
        run_all_windows("V3.2 宽池均衡版 Top100 (T+1开盘+1x成本)", h_v32, "t1_open", True, 1.0, record_trades=True),
        run_all_windows("L3_True_BUY 原版通过审计宽池 (T+1)", h_l3tb, "t1_open", True, 1.0),
        run_all_windows("L3_BUY-High 原版高增高确信 (T+1)", h_l3bh, "t1_open", True, 1.0),
        run_all_windows("L2_PreAudit 估值合理全池 (T+1)", h_l2, "t1_open", True, 1.0),
        run_all_windows("L1_CleanPool 质量洁净全池 (T+1)", h_l1, "t1_open", True, 1.0),
        run_all_windows("WATCH_非经常失真 扣非<70%风险池 (T+1)", h_watch, "t1_open", True, 1.0),
    ]

    # Add benchmarks cleanly aligned to V3.1 T+1 dates
    v31_r = runs[0]
    oos_d0, oos_d1 = v31_r["nav_oos"].index[0], v31_r["nav_oos"].index[-1]
    is_d0, is_d1 = v31_r["nav_is"].index[0], v31_r["nav_is"].index[-1]
    b8_d0, b8_d1 = v31_r["nav8"].index[0], v31_r["nav8"].index[-1]

    summary_rows = []
    for r in runs:
        for win_key, win_lbl in [("m_oos", "OOS样本外(2018-2022)"), ("m_is", "IS样本内(2022-2026)"), ("m8", "8年全周期(2018-2026)")]:
            summary_rows.append({"window": win_lbl, "strategy": r["name"], **r[win_key]})
    for bname, bser in [("基准: 沪深300", hs300), ("基准: 中证500", zz500), ("基准: 中证1000", zz1000)]:
        summary_rows.append({"window": "OOS样本外(2018-2022)", "strategy": bname, **calc_metrics(bser.loc[oos_d0:oos_d1], hs300.loc[oos_d0:oos_d1])})
        summary_rows.append({"window": "IS样本内(2022-2026)", "strategy": bname, **calc_metrics(bser.loc[is_d0:is_d1], hs300.loc[is_d0:is_d1])})
        summary_rows.append({"window": "8年全周期(2018-2026)", "strategy": bname, **calc_metrics(bser.loc[b8_d0:b8_d1], hs300.loc[b8_d0:b8_d1])})

    sum_df = pd.DataFrame(summary_rows)
    for w in ["OOS样本外(2018-2022)", "IS样本内(2022-2026)", "8年全周期(2018-2026)"]:
        print(f"\n=== Tushare Pro Strict PIT: {w} ===")
        sub = sum_df[sum_df["window"] == w]
        print(sub[["strategy", "cum_pct", "cagr_pct", "excess_cagr_pct", "max_dd_pct", "sharpe", "ir", "avg_n", "avg_to_pct", "delisted_hits"]].to_string(index=False))

    # 2. Size-Matched Benchmark Attribution (True Market Cap) for BOTH V3.1 and V3.2
    sm_rows = []
    for strat_lbl, h_src in [("V3.1 Top50", h_v31), ("V3.2 Top100", h_v32)]:
        for tier, bname, bser in [("大盘(>=100亿)", "沪深300", hs300), ("中盘(30-100亿)", "中证500", zz500), ("小盘(<30亿)", "中证1000", zz1000)]:
            h_sub = {d: h_src[d][h_src[d]["size_tier"] == tier] for d in all_t0}
            n8, p8, _ = simulate_tushare_strict(
                h_sub, all_t0, all_dates, close_hfq, open_hfq, raw_open, raw_high, raw_low, vol_piv, up_lim, dn_lim,
                exec_mode="t1_open", filter_limit=True, cost_mult=1.0,
            )
            oos_ed = p8[len(oos_t0) - 1]["actual_exit_date"]
            is_sd = p8[len(oos_t0)]["actual_entry_date"]
            for wlbl, nser, psub in [
                ("OOS样本外(2018-2022)", n8.loc[:oos_ed], p8[:len(oos_t0)]),
                ("IS样本内(2022-2026)", n8.loc[is_sd:], p8[len(oos_t0):]),
                ("8年全周期(2018-2026)", n8, p8),
            ]:
                sm_rows.append({"strategy": strat_lbl, "window": wlbl, "tier": tier, "matched_bench": bname, **calc_metrics(nser, bser, psub)})
    sm_df = pd.DataFrame(sm_rows)
    print("\n=== True Market-Cap Size-Matched Benchmarks (V3.1 & V3.2, 8Y / OOS / IS) ===")
    print(sm_df[["strategy", "window", "tier", "matched_bench", "avg_n", "cagr_pct", "bench_cagr_pct", "excess_cagr_pct", "max_dd_pct", "ir"]].to_string(index=False))

    # 3. 19-Point Parameter Sensitivity Plateau across OOS, IS, and Full 8Y!
    sens_rows = []
    for top_k in [5, 8, 10, 12, 15, 20]:
        for kcf_min in [60.0, 70.0, 80.0]:
            hg = {d: select_v3_topk(panel[panel["t0_day"] == d], kcf_min, None, top_k) for d in all_t0}
            rr = run_all_windows(f"K{top_k}_KCF{int(kcf_min)}", hg, "t1_open", True, 1.0)
            sens_rows.append({
                "param_type": "TopK x KCF%", "top_k": top_k, "kcf_min": kcf_min, "pe_max": "None",
                "oos_cagr": rr["m_oos"]["cagr_pct"], "oos_sharpe": rr["m_oos"]["sharpe"], "oos_mdd": rr["m_oos"]["max_dd_pct"],
                "is_cagr": rr["m_is"]["cagr_pct"], "is_sharpe": rr["m_is"]["sharpe"], "is_mdd": rr["m_is"]["max_dd_pct"],
                "y8_cagr": rr["m8"]["cagr_pct"], "y8_excess": rr["m8"]["excess_cagr_pct"], "y8_sharpe": rr["m8"]["sharpe"], "y8_ir": rr["m8"]["ir"],
                "avg_n": rr["m8"]["avg_n"],
            })
    for pe_max in [15.0, 18.0, 20.0, 25.0]:
        hg = {d: select_v3_topk(panel[panel["t0_day"] == d], 70.0, pe_max, 10) for d in all_t0}
        rr = run_all_windows(f"PE{int(pe_max)}", hg, "t1_open", True, 1.0)
        sens_rows.append({
            "param_type": "PE_Cap Sweep", "top_k": 10, "kcf_min": 70.0, "pe_max": str(int(pe_max)),
            "oos_cagr": rr["m_oos"]["cagr_pct"], "oos_sharpe": rr["m_oos"]["sharpe"], "oos_mdd": rr["m_oos"]["max_dd_pct"],
            "is_cagr": rr["m_is"]["cagr_pct"], "is_sharpe": rr["m_is"]["sharpe"], "is_mdd": rr["m_is"]["max_dd_pct"],
            "y8_cagr": rr["m8"]["cagr_pct"], "y8_excess": rr["m8"]["excess_cagr_pct"], "y8_sharpe": rr["m8"]["sharpe"], "y8_ir": rr["m8"]["ir"],
            "avg_n": rr["m8"]["avg_n"],
        })
    sens_df = pd.DataFrame(sens_rows)
    print("\n=== 22-Point Sensitivity Plateau (OOS + IS + 8Y) ===")
    print(sens_df[["param_type", "top_k", "kcf_min", "pe_max", "oos_cagr", "is_cagr", "y8_cagr", "y8_excess", "y8_ir", "avg_n"]].to_string(index=False))

    # 4. Industry Attribution & Delisted Stock Forensic Audit on V3.1 & V3.2
    v31_trades = pd.DataFrame(runs[0]["trades8"])
    v32_trades = pd.DataFrame(runs[4]["trades8"])
    ind_attr = (
        v31_trades.groupby("industry", dropna=False)
        .agg(
            stock_periods=("ts_code", "count"),
            weight_share_pct=("weight_pct", lambda s: round(float(s.sum()) / 25.0, 2)),
            avg_period_ret_pct=("stock_ret_pct", "mean"),
            win_rate_pct=("stock_ret_pct", lambda s: round(float((s > 0).mean() * 100.0), 1)),
        )
        .sort_values("stock_periods", ascending=False)
        .reset_index()
    )
    ind_attr["avg_period_ret_pct"] = ind_attr["avg_period_ret_pct"].round(2)
    print("\n=== Top 12 Industry Exposure & Attribution (V3.1, 25 Periods) ===")
    print(ind_attr.head(12).to_string(index=False))

    delist_v31 = v31_trades[v31_trades["will_delist_later"]].copy()
    delist_v32 = v32_trades[v32_trades["will_delist_later"]].copy()
    print(f"\n=== Delisted Stocks Held in V3.1 ({len(delist_v31)} stock-periods) & V3.2 ({len(delist_v32)} stock-periods) ===")
    if len(delist_v31) > 0:
        print(delist_v31[["period_label", "ts_code", "pit_name", "delist_date", "actual_entry_date", "actual_exit_date", "stock_ret_pct"]].to_string(index=False))

    # 5. Period-by-period 25-period table & Calendar year table (V3.1 & V3.2 vs HS300)
    per_rows = []
    for p1, p2 in zip(runs[0]["plogs8"], runs[4]["plogs8"]):
        sd, ed = p1["actual_entry_date"], p1["actual_exit_date"]
        b_sub = hs300.loc[sd:ed]
        bret = round((float(b_sub.iloc[-1]) / float(b_sub.iloc[0]) - 1.0) * 100.0, 2) if len(b_sub) >= 2 else np.nan
        per_rows.append({
            "segment": seg_map[p1["t0_day"]],
            "period_label": label_map[p1["t0_day"]],
            "t0_day": p1["t0_day"],
            "actual_entry_date": sd,
            "actual_exit_date": ed,
            "v31_n": p1["n_stocks"],
            "v31_to_pct": p1["turnover_pct"],
            "v31_cost_pct": p1["cost_pct"],
            "v31_ret_pct": p1["period_ret_pct"],
            "v32_ret_pct": p2["period_ret_pct"],
            "hs300_ret_pct": bret,
            "v31_excess_pct": round(p1["period_ret_pct"] - bret, 2),
            "v32_excess_pct": round(p2["period_ret_pct"] - bret, 2),
        })
    per_df = pd.DataFrame(per_rows)

    # Calendar year breakdown (2018-11 ~ 2026-12)
    nav_df = pd.DataFrame({
        "V31_T1开盘净值": runs[0]["nav8"] / runs[0]["nav8"].iloc[0],
        "V32_Top100净值": runs[4]["nav8"] / runs[4]["nav8"].iloc[0],
        "L3_True_BUY净值": runs[5]["nav8"] / runs[5]["nav8"].iloc[0],
        "L2_PreAudit净值": runs[7]["nav8"] / runs[7]["nav8"].iloc[0],
        "WATCH扣非失真净值": runs[9]["nav8"] / runs[9]["nav8"].iloc[0],
        "沪深300净值": hs300 / hs300.loc[runs[0]["nav8"].index[0]],
        "中证500净值": zz500 / zz500.loc[runs[0]["nav8"].index[0]],
        "中证1000净值": zz1000 / zz1000.loc[runs[0]["nav8"].index[0]],
    }).dropna(subset=["V31_T1开盘净值"])
    nav_df["V31动态回撤(%)"] = ((nav_df["V31_T1开盘净值"] / nav_df["V31_T1开盘净值"].cummax() - 1.0) * 100.0).round(3)
    nav_df["V32动态回撤(%)"] = ((nav_df["V32_Top100净值"] / nav_df["V32_Top100净值"].cummax() - 1.0) * 100.0).round(3)

    cal_rows = []
    nav_df_yr = nav_df.copy()
    nav_df_yr["year"] = nav_df_yr.index.str[:4]
    for yr, g in nav_df_yr.groupby("year"):
        if len(g) < 10:
            continue
        idx0 = nav_df_yr.index.get_loc(g.index[0])
        b_v31 = nav_df_yr["V31_T1开盘净值"].iloc[idx0 - 1] if idx0 > 0 else g["V31_T1开盘净值"].iloc[0]
        b_v32 = nav_df_yr["V32_Top100净值"].iloc[idx0 - 1] if idx0 > 0 else g["V32_Top100净值"].iloc[0]
        b_l3 = nav_df_yr["L3_True_BUY净值"].iloc[idx0 - 1] if idx0 > 0 else g["L3_True_BUY净值"].iloc[0]
        b_hs = nav_df_yr["沪深300净值"].iloc[idx0 - 1] if idx0 > 0 else g["沪深300净值"].iloc[0]
        r_v31 = (g["V31_T1开盘净值"].iloc[-1] / b_v31 - 1.0) * 100.0
        r_v32 = (g["V32_Top100净值"].iloc[-1] / b_v32 - 1.0) * 100.0
        r_l3 = (g["L3_True_BUY净值"].iloc[-1] / b_l3 - 1.0) * 100.0
        r_hs = (g["沪深300净值"].iloc[-1] / b_hs - 1.0) * 100.0
        dd_v31 = (g["V31_T1开盘净值"] / g["V31_T1开盘净值"].cummax() - 1.0).min() * 100.0
        cal_rows.append({
            "year": yr,
            "segment": "OOS 样本外" if yr <= "2022" else "IS 样本内",
            "v31_ret_pct": round(float(r_v31), 2),
            "v32_ret_pct": round(float(r_v32), 2),
            "l3_ret_pct": round(float(r_l3), 2),
            "hs300_ret_pct": round(float(r_hs), 2),
            "v31_excess_pct": round(float(r_v31 - r_hs), 2),
            "v32_excess_pct": round(float(r_v32 - r_hs), 2),
            "v31_intra_mdd_pct": round(float(dd_v31), 2),
        })
    cal_df = pd.DataFrame(cal_rows)
    print("\n=== Calendar Year Breakdown (Tushare Strict PIT 2018~2026) ===")
    print(cal_df.to_string(index=False))

    # Save all CSVs
    sum_df.to_csv(OUT_DIR / "ts_summary_all_windows.csv", index=False, encoding="utf-8-sig")
    sm_df.to_csv(OUT_DIR / "ts_size_matched.csv", index=False, encoding="utf-8-sig")
    sens_df.to_csv(OUT_DIR / "ts_sensitivity_22grid.csv", index=False, encoding="utf-8-sig")
    ind_attr.to_csv(OUT_DIR / "ts_industry_attribution.csv", index=False, encoding="utf-8-sig")
    delist_v31.to_csv(OUT_DIR / "ts_delisted_held_v31.csv", index=False, encoding="utf-8-sig")
    delist_v32.to_csv(OUT_DIR / "ts_delisted_held_v32.csv", index=False, encoding="utf-8-sig")
    per_df.to_csv(OUT_DIR / "ts_25periods_attribution.csv", index=False, encoding="utf-8-sig")
    cal_df.to_csv(OUT_DIR / "ts_calendar_years.csv", index=False, encoding="utf-8-sig")
    v31_trades.to_csv(OUT_DIR / "01_Tushare严格PIT_V31_25期完整持仓流水_2018_2026.csv", index=False, encoding="utf-8-sig")
    v32_trades.to_csv(OUT_DIR / "02_Tushare严格PIT_V32宽池_25期完整持仓流水_2018_2026.csv", index=False, encoding="utf-8-sig")
    nav_df.reset_index().rename(columns={"index": "交易日期"}).to_csv(
        OUT_DIR / "03_Tushare严格PIT_8年日频净值与回撤复算表_2018_2026.csv", index=False, encoding="utf-8-sig"
    )
    print(f"\n[OK] All Tushare Strict PIT backtest outputs saved to {OUT_DIR}")


if __name__ == "__main__":
    main()
