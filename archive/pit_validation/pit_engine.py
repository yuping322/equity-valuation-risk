#!/usr/bin/env python3
"""Core Tushare Pro Strict PIT Engine:
- Zero-survivorship-bias universe (Listed + Delisted A-shares)
- Exact daily ST / *ST / 退市整理 exclusion via `namechange`
- Strict as-first-reported PIT financial disclosure (`ann_date <= t0_day`, preferring `update_flag == "0"`)
- Official exchange `stk_limit` one-word limit-up skip & limit-down deferral
- Historical dynamic stamp duty (0.10% before 2023-08-28, 0.05% on/after)
- L1 -> L2 -> L3_True_BUY funnel + R1/R4 Retention-Buffered Median-Representative 50/80-stock selector
"""

from __future__ import annotations

import math
import os
from typing import Any

import numpy as np
import pandas as pd

RF_ANNUAL = 0.02
STAMP_CUTOFF = "20230828"
FIN_EXCL_INDUSTRIES = {"银行", "保险", "证券", "多元金融"}

DEEP_CYCLICAL_INDUSTRIES = {
    "煤炭开采", "普钢", "特种钢", "化工原料", "农药化肥", "铝", "铜", "小金属",
    "水运", "水泥", "石油开采", "造纸", "染料涂料", "铅锌", "橡胶",
}

TIER_SLIP_COMM_1SIDE = {
    "大盘(>=100亿)": 0.0007,
    "中盘(30-100亿)": 0.0013,
    "小盘(<30亿)": 0.0025,
}


def get_tushare_token() -> str:
    """Read Tushare Pro token strictly from environment (never hardcoded)."""
    tok = os.environ.get("TUSHARE_TOKEN", "").strip()
    if not tok:
        raise RuntimeError("Missing TUSHARE_TOKEN environment variable. Export TUSHARE_TOKEN before running.")
    return tok


def stamp_duty_sell(ymd: str) -> float:
    """Historical A-share sell-side stamp duty (0.10% pre-2023-08-28, 0.05% thereafter)."""
    return 0.0010 if str(ymd).replace("-", "") < STAMP_CUTOFF else 0.0005


def assign_size_tier(mcap_yi: float) -> str:
    if pd.isna(mcap_yi):
        return "中盘(30-100亿)"
    if mcap_yi >= 100.0:
        return "大盘(>=100亿)"
    if mcap_yi >= 30.0:
        return "中盘(30-100亿)"
    return "小盘(<30亿)"


def build_pit_name_map(nc: pd.DataFrame, sb: pd.DataFrame) -> dict[str, list[tuple[str, str, str]]]:
    """Map ts_code -> list of (start_date, end_date, name) for exact daily ST/*ST lookup.

    Strict PIT rule: ``stock_basic.name`` (current name) is ONLY added as fallback for symbols
    with zero ``namechange`` history, preventing future ST/delisted names from leaking backward
    onto earlier healthy dates.
    """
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
    """Return exact stock name active on `dt` (YYYYMMDD)."""
    recs = name_map.get(ts_code, [])
    best_name, best_start = "", ""
    for s, e, nm in recs:
        if s <= dt <= e and s >= best_start:
            best_start = s
            best_name = nm
    if best_name:
        return best_name
    # Fallback only to earliest historical record if dt precedes all intervals, or latest if open-ended
    if recs:
        recs_sorted = sorted(recs, key=lambda x: x[0])
        if dt < recs_sorted[0][0]:
            return ""
        if recs_sorted[-1][1] >= dt:
            return recs_sorted[-1][2]
    return ""


def _norm_ymd(series: pd.Series) -> pd.Series:
    return (
        series.astype(str)
        .str.strip()
        .str.replace("-", "", regex=False)
        .str.replace(r"\.0$", "", regex=True)
        .str.slice(0, 8)
    )


def pick_as_first_reported(df: pd.DataFrame, dt_col: str, cutoff_day: str) -> pd.DataFrame:
    """Strictly select filings announced on or before `cutoff_day`, preferring `update_flag == "0"` (original)."""
    if len(df) == 0:
        return df.copy()
    cut = str(cutoff_day).strip().replace("-", "")[:8]
    dt_norm = _norm_ymd(df[dt_col])
    sub = df[df[dt_col].notna() & dt_norm.str.len().eq(8) & (dt_norm <= cut)].copy()
    if len(sub) == 0:
        return sub
    sub["_dt_norm"] = _norm_ymd(sub[dt_col])
    _uf_num = pd.to_numeric(sub["update_flag"], errors="coerce") if "update_flag" in sub.columns else pd.Series(0, index=sub.index)
    sub["_uf_rank"] = np.where(_uf_num == 0, 0, 1)
    sub = sub.sort_values(["ts_code", "_uf_rank", "_dt_norm"]).drop_duplicates(subset=["ts_code"], keep="first")
    return sub.drop(columns=["_uf_rank", "_dt_norm"])


def classify_l3_funnel(df: pd.DataFrame) -> pd.DataFrame:
    """Apply frozen L1 -> L2 -> L3_True_BUY classification on a single rebalance cross-section."""
    out = df.copy()
    out["is_l2"] = (out["pe_ttm"] > 0) & (out["pe_ttm"] <= 30.0) & (out["pb"] > 0) & (out["pb"] <= 5.0)
    conds = [
        ~out["is_l2"],
        out["kcf_to_ni_pct"].isna(),
        out["kcf_to_ni_pct"].notna() & (out["kcf_to_ni_pct"] < 70.0),
        out["kcf_yoy_pct"].notna() & (out["kcf_yoy_pct"] < -10.0),
        out["kcf_to_ni_pct"].notna()
        & (out["kcf_to_ni_pct"] >= 80.0)
        & (out["kcf_yoy_pct"].isna() | (out["kcf_yoy_pct"] >= 0.0)),
    ]
    choices = ["L1_ONLY", "WATCH", "WATCH", "HOLD", "BUY-High"]
    out["pit_rating"] = np.select(conds, choices, default="BUY-Medium")
    return out


def apply_v3_dual_guardrails(
    df: pd.DataFrame,
    require_2y_stable: bool = True,
    require_cyc_guard: bool = True,
) -> pd.DataFrame:
    """Apply V3 Dual Guardrails (verified on 8Y OOS + IS strict PIT):
    1. 2-Year Consecutive Stability: finite `prev_roe_ann >= 8.0` and finite `prev_ocfps > 0`
       (if `pass_2y_stable` already exists, preserves it coerced with NaN->False; if prior-year
       cols are absent, defaults to True).
    2. Deep-Cyclical Valuation Guardrail: 15 deep-cyclical industries require finite
       `0.0 < pb <= 2.0` and finite `pe_ttm >= 6.0` to avoid peak-cycle traps / insolvent equity.
    """
    out = df.copy()
    if "pass_2y_stable" not in out.columns:
        if "prev_roe_ann" in out.columns and "prev_ocfps" in out.columns:
            roe_num = pd.to_numeric(out["prev_roe_ann"], errors="coerce")
            ocf_num = pd.to_numeric(out["prev_ocfps"], errors="coerce")
            out["pass_2y_stable"] = (
                np.isfinite(roe_num) & (roe_num >= 8.0)
                & np.isfinite(ocf_num) & (ocf_num > 0.0)
            ).fillna(False).astype(bool)
        else:
            out["pass_2y_stable"] = True
    else:
        out["pass_2y_stable"] = out["pass_2y_stable"].map(lambda v: bool(v) if pd.notna(v) else False).astype(bool)

    if "industry" in out.columns:
        is_cyc = out["industry"].astype(str).str.strip().isin(DEEP_CYCLICAL_INDUSTRIES)
        if "pb" in out.columns and "pe_ttm" in out.columns:
            pb_num = pd.to_numeric(out["pb"], errors="coerce")
            pe_num = pd.to_numeric(out["pe_ttm"], errors="coerce")
            cyc_ok = (
                np.isfinite(pb_num) & (pb_num > 0.0) & (pb_num <= 2.0)
                & np.isfinite(pe_num) & (pe_num >= 6.0)
            ).fillna(False)
            out["pass_cyc_guard"] = np.where(is_cyc, cyc_ok, True).astype(bool)
        else:
            out["pass_cyc_guard"] = (~is_cyc).astype(bool)
    else:
        out["pass_cyc_guard"] = True

    mask = pd.Series(True, index=out.index, dtype=bool)
    if require_2y_stable:
        mask &= out["pass_2y_stable"].fillna(False).astype(bool)
    if require_cyc_guard:
        mask &= out["pass_cyc_guard"].fillna(False).astype(bool)
    out["pass_v3_guard"] = mask.fillna(False).astype(bool)
    return out


def enrich_panel_v3_pit(
    panel: pd.DataFrame,
    fi_all: pd.DataFrame,
    prev_period_map: dict[str, str] | None = None,
) -> pd.DataFrame:
    """Enrich multi-period or single-period PIT panel with strict PIT prior-year ROE/OCF & V3 guardrails."""
    if len(panel) == 0:
        return apply_v3_dual_guardrails(panel)

    fi_by_p: dict[str, pd.DataFrame] = {}
    if fi_all is not None and len(fi_all) > 0 and "end_date" in fi_all.columns:
        fi_work = fi_all.copy()
        fi_work["_end_norm"] = _norm_ymd(fi_work["end_date"])
        fi_by_p = {str(p): g for p, g in fi_work.groupby("_end_norm")}

    work = panel.copy()
    work["_t0_norm"] = _norm_ymd(work["t0_day"])
    work["_rp_norm"] = _norm_ymd(work["report_period"])
    drop_cols = ("prev_roe", "prev_ocfps", "prev_roe_ann", "pass_2y_stable", "pass_cyc_guard", "pass_v3_guard")

    parts = []
    for (t0_d, rep_p), g in work.groupby(["_t0_norm", "_rp_norm"], sort=True):
        rep_p_s = str(rep_p)
        if prev_period_map and rep_p_s in prev_period_map:
            prev_p = str(prev_period_map[rep_p_s]).replace("-", "")[:8]
        elif len(rep_p_s) >= 8 and rep_p_s[:4].isdigit():
            prev_p = f"{int(rep_p_s[:4]) - 1}{rep_p_s[4:8]}"
        else:
            prev_p = ""
        q_month = rep_p_s[4:6] if len(rep_p_s) >= 6 else "12"
        ann_mult = {"03": 4.0, "06": 2.0, "09": 4.0 / 3.0, "12": 1.0}.get(q_month, 1.0)

        g2 = g.drop(columns=[c for c in drop_cols if c in g.columns] + ["_t0_norm", "_rp_norm"]).copy()
        if prev_p and prev_p in fi_by_p:
            fi_prev = pick_as_first_reported(fi_by_p[prev_p], "ann_date", str(t0_d))
            fi_prev = fi_prev[["ts_code", "roe", "ocfps"]].rename(columns={"roe": "prev_roe", "ocfps": "prev_ocfps"})
            g2 = g2.merge(fi_prev, on="ts_code", how="left")
            roe_num = pd.to_numeric(g2["prev_roe"], errors="coerce")
            ocf_num = pd.to_numeric(g2["prev_ocfps"], errors="coerce")
            g2["prev_roe_ann"] = roe_num * ann_mult
            g2["prev_ocfps"] = ocf_num
            g2["pass_2y_stable"] = (
                np.isfinite(g2["prev_roe_ann"]) & (g2["prev_roe_ann"] >= 8.0)
                & np.isfinite(ocf_num) & (ocf_num > 0.0)
            ).fillna(False).astype(bool)
        else:
            g2["prev_roe_ann"] = np.nan
            g2["prev_ocfps"] = np.nan
            g2["pass_2y_stable"] = True

        g2 = apply_v3_dual_guardrails(g2, require_2y_stable=True, require_cyc_guard=True)
        parts.append(g2)
    return pd.concat(parts, ignore_index=True)


def select_retention_median(
    df_l3: pd.DataFrame,
    prev_syms: list[str],
    target_n: int = 50,
    max_per_ind: int = 3,
    min_mcap: float = 0.0,
    use_v3_guard: bool = False,
) -> pd.DataFrame:
    """R1/R4 Production Selector:
    1. Optionally enforce V3 Dual Guardrails (`pass_v3_guard == True`).
    2. Retain prior holdings that remain eligible (cuts turnover ~32%-38%).
    3. Fill vacated slots using non-extreme median sweet spot of (PE, ROE, PB) with industry cap.
    """
    cand = df_l3.copy()
    if use_v3_guard:
        if "pass_v3_guard" not in cand.columns:
            cand = apply_v3_dual_guardrails(cand)
        cand = cand[cand["pass_v3_guard"].fillna(False).astype(bool)].copy()
    if min_mcap > 0:
        cand = cand[cand["mcap_yi"] >= min_mcap].copy()
    if len(cand) == 0:
        return cand

    r_pe = cand["pe_ttm"].rank(pct=True)
    r_roe = cand["roe_ann"].rank(pct=True)
    r_pb = cand["pb"].rank(pct=True)
    cand["med_dist"] = (r_pe - 0.50).abs() + (r_roe - 0.55).abs() + 0.5 * (r_pb - 0.50).abs()

    picked_idx = []
    ind_cnt: dict[str, int] = {}

    for idx, row in cand[cand["ts_code"].isin(prev_syms)].sort_values(["med_dist", "ts_code"]).iterrows():
        ind = str(row["industry"]) if pd.notna(row["industry"]) else "其他"
        if ind_cnt.get(ind, 0) >= max_per_ind:
            continue
        picked_idx.append(idx)
        ind_cnt[ind] = ind_cnt.get(ind, 0) + 1
        if len(picked_idx) >= target_n:
            break

    if len(picked_idx) < target_n:
        for idx, row in cand.drop(index=picked_idx).sort_values(["med_dist", "ts_code"]).iterrows():
            ind = str(row["industry"]) if pd.notna(row["industry"]) else "其他"
            if ind_cnt.get(ind, 0) >= max_per_ind:
                continue
            picked_idx.append(idx)
            ind_cnt[ind] = ind_cnt.get(ind, 0) + 1
            if len(picked_idx) >= target_n:
                break

    return cand.loc[picked_idx].copy()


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
) -> tuple[pd.Series, list[dict[str, Any]]]:
    """Strict exchange-level simulation with T+1 open, official stk_limit, and dynamic stamp duty."""
    nav = pd.Series(index=all_dates, dtype=float)
    period_logs: list[dict[str, Any]] = []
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
        tier_map = {r.ts_code: getattr(r, "size_tier", "中盘(30-100亿)") for r in valid_rows}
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
            rel_mat.iloc[-1] = pd.Series(exit_px_vals) / entry_px

        port_rel = rel_mat.mean(axis=1)
        for d, vr in port_rel.items():
            nav.at[d] = nav_after_cost * float(vr)

        end_nav = float(nav.at[end_d])
        end_rel = rel_mat.iloc[-1]
        tot_rel = float(end_rel.sum())
        prev_weights = {s: float(end_rel[s]) / tot_rel for s in syms} if tot_rel > 0 else new_weights
        prev_tier_map = dict(tier_map)

        period_logs.append({
            "t0_day": t0_d,
            "actual_entry_date": start_d,
            "actual_exit_date": end_d,
            "n_stocks": n,
            "skipped_susp": skipped_susp,
            "skipped_limit_up": skipped_limit_up,
            "deferred_limit_down": deferred_ld,
            "turnover_pct": round(turnover * 100.0, 1),
            "cost_pct": round(cost_rate * 100.0, 3),
            "period_ret_pct": round((end_nav / current_nav - 1.0) * 100.0, 2),
        })
        current_nav = end_nav

    return nav.dropna(), period_logs


def calc_metrics(nav: pd.Series, bench: pd.Series) -> dict[str, float]:
    common = nav.index.intersection(bench.index)
    if len(common) < 2:
        return {}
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
    te = (rets - b_rets).std() * math.sqrt(252) * 100.0
    ir = ex_cagr / te if te > 1e-6 else 0.0
    return {
        "cum_pct": round(cum, 2), "cagr_pct": round(cagr, 2), "bench_cagr_pct": round(b_cagr, 2),
        "excess_cagr_pct": round(ex_cagr, 2), "max_dd_pct": round(mdd, 2),
        "sharpe": round(sharpe, 2), "ir": round(ir, 2),
    }
