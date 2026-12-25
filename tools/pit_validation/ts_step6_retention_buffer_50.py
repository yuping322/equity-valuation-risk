#!/usr/bin/env python3
"""Tushare Pro Strict PIT — Part 6:
L3_True_BUY Retention-Buffered + Non-Extreme Representative 50/80-Stock Production Portfolios
(Deterministic Median-Sweet-Spot + 20-Seed Monte Carlo Retention Band)
across OOS (2018-2022), IS (2022-2026), and Full 8Y (2018-2026)."""

from __future__ import annotations

import base64
import io
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates
import matplotlib.font_manager as fm
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from tools.pit_validation.ts_step3_run_strict_pit_backtest import CACHE, calc_metrics, simulate_tushare_strict

OUT_DIR = Path("artifacts/output/tushare_l3_retention_prod")
FONT_PATH = "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"


def _configure_cjk_font() -> None:
    if Path(FONT_PATH).exists():
        fm.fontManager.addfont(FONT_PATH)
        cjk_font = fm.FontProperties(fname=FONT_PATH).get_name()
        plt.rcParams["font.sans-serif"] = [cjk_font, "DejaVu Sans"]
    plt.rcParams["axes.unicode_minus"] = False


def build_retention_median_holdings(
    panel: pd.DataFrame,
    all_t0: list[str],
    target_n: int = 50,
    max_per_ind: int = 3,
    min_mcap: float = 0.0,
) -> dict[str, pd.DataFrame]:
    """Deterministic Retention Buffer + Non-Extreme Median-Sweet-Spot Representative Selection inside L3_True_BUY."""
    h_map: dict[str, pd.DataFrame] = {}
    prev_syms: list[str] = []

    for d in all_t0:
        df_l3 = panel[(panel["t0_day"] == d) & (panel["pit_rating"].isin(["BUY-High", "BUY-Medium"]))].copy()
        if min_mcap > 0:
            df_l3 = df_l3[df_l3["mcap_yi"] >= min_mcap].copy()

        # Distance from healthy median sweet spot (50th pct of PE and ROE) -> avoids BOTH extreme low-PE traps & extreme high-ROE peaks!
        r_pe = df_l3["pe_ttm"].rank(pct=True)
        r_roe = df_l3["roe_ann"].rank(pct=True)
        r_pb = df_l3["pb"].rank(pct=True)
        df_l3["med_dist"] = (r_pe - 0.50).abs() + (r_roe - 0.55).abs() + 0.5 * (r_pb - 0.50).abs()

        # Step 1: Retain existing holdings that STILL pass L3_True_BUY (respecting max_per_ind)
        picked_idx = []
        ind_cnt: dict[str, int] = {}
        keep_df = df_l3[df_l3["ts_code"].isin(prev_syms)].sort_values("med_dist")
        for idx, row in keep_df.iterrows():
            ind = str(row["industry"]) if pd.notna(row["industry"]) else "其他"
            if ind_cnt.get(ind, 0) >= max_per_ind:
                continue
            picked_idx.append(idx)
            ind_cnt[ind] = ind_cnt.get(ind, 0) + 1
            if len(picked_idx) >= target_n:
                break

        # Step 2: Fill vacated slots with non-extreme median-representative stocks, diversified across industries
        if len(picked_idx) < target_n:
            rem_df = df_l3.drop(index=picked_idx).sort_values("med_dist")
            for idx, row in rem_df.iterrows():
                ind = str(row["industry"]) if pd.notna(row["industry"]) else "其他"
                if ind_cnt.get(ind, 0) >= max_per_ind:
                    continue
                picked_idx.append(idx)
                ind_cnt[ind] = ind_cnt.get(ind, 0) + 1
                if len(picked_idx) >= target_n:
                    break

        chosen = df_l3.loc[picked_idx].copy()
        h_map[d] = chosen
        prev_syms = chosen["ts_code"].tolist()

    return h_map


def build_retention_random_holdings(
    panel: pd.DataFrame,
    all_t0: list[str],
    seed: int,
    target_n: int = 50,
    max_per_ind: int = 3,
    min_mcap: float = 0.0,
) -> dict[str, pd.DataFrame]:
    """Retention Buffer + Industry-Diversified Uniform Sampling inside L3_True_BUY."""
    rng = np.random.default_rng(seed)
    h_map: dict[str, pd.DataFrame] = {}
    prev_syms: list[str] = []

    for d in all_t0:
        df_l3 = panel[(panel["t0_day"] == d) & (panel["pit_rating"].isin(["BUY-High", "BUY-Medium"]))].copy()
        if min_mcap > 0:
            df_l3 = df_l3[df_l3["mcap_yi"] >= min_mcap].copy()

        picked_idx = []
        ind_cnt: dict[str, int] = {}
        keep_df = df_l3[df_l3["ts_code"].isin(prev_syms)]
        for idx, row in keep_df.iterrows():
            ind = str(row["industry"]) if pd.notna(row["industry"]) else "其他"
            if ind_cnt.get(ind, 0) >= max_per_ind:
                continue
            picked_idx.append(idx)
            ind_cnt[ind] = ind_cnt.get(ind, 0) + 1
            if len(picked_idx) >= target_n:
                break

        if len(picked_idx) < target_n:
            rem_idx = df_l3.drop(index=picked_idx).index.values.copy()
            rng.shuffle(rem_idx)
            for idx in rem_idx:
                row = df_l3.loc[idx]
                ind = str(row["industry"]) if pd.notna(row["industry"]) else "其他"
                if ind_cnt.get(ind, 0) >= max_per_ind:
                    continue
                picked_idx.append(idx)
                ind_cnt[ind] = ind_cnt.get(ind, 0) + 1
                if len(picked_idx) >= target_n:
                    break

        chosen = df_l3.loc[picked_idx].copy()
        h_map[d] = chosen
        prev_syms = chosen["ts_code"].tolist()

    return h_map


def fig_to_b64(fig: plt.Figure) -> str:
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=150, bbox_inches="tight", facecolor="#ffffff")
    plt.close(fig)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def style_sheet(ws, df: pd.DataFrame, header_color: str = "0F172A"):
    thin = Side(style="thin", color="D1D5DB")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    hdr_fill = PatternFill("solid", fgColor=header_color)
    hdr_font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    body_font = Font(name="Calibri", size=10, color="111827")
    zebra = PatternFill("solid", fgColor="F8FAFC")
    cols = list(df.columns)
    for ci, col in enumerate(cols, 1):
        c = ws.cell(row=1, column=ci, value=col)
        c.fill, c.font, c.border = hdr_fill, hdr_font, border
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    ws.row_dimensions[1].height = 24
    for ri, row in enumerate(df.itertuples(index=False), 2):
        for ci, val in enumerate(row, 1):
            v = None if (isinstance(val, float) and np.isnan(val)) else val
            c = ws.cell(row=ri, column=ci, value=v)
            c.font, c.border = body_font, border
            if ri % 2 == 1:
                c.fill = zebra
            c.alignment = Alignment(horizontal="right" if (isinstance(v, (int, float)) and not isinstance(v, bool)) else "left", vertical="center")
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{len(df) + 1}"
    for ci, col in enumerate(cols, 1):
        lens = [len(str(col))] + [len(str(x)) for x in df.iloc[:120, ci - 1].tolist()]
        ws.column_dimensions[get_column_letter(ci)].width = min(max(max(lens) + 4, 11), 40)


def df_to_html(df: pd.DataFrame, hl_sub: str | None = None) -> str:
    cols = list(df.columns)
    thead = "<tr>" + "".join(f"<th>{c}</th>" for c in cols) + "</tr>"
    rows = []
    for row in df.itertuples(index=False):
        s0 = str(row[0]) + (str(row[1]) if len(row) > 1 else "")
        cls = ' class="hl-row"' if (hl_sub and hl_sub in s0) else ""
        tds = []
        for v in row:
            txt = "—" if (isinstance(v, float) and np.isnan(v)) else (f"{v:.2f}" if isinstance(v, float) else str(v))
            tds.append(f"<td>{txt}</td>")
        rows.append(f"<tr{cls}>" + "".join(tds) + "</tr>")
    return f"<table><thead>{thead}</thead><tbody>{''.join(rows)}</tbody></table>"


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    _configure_cjk_font()
    panel = pd.read_parquet(CACHE / "ts_pit_panel_25periods.parquet")
    px = pd.read_parquet(CACHE / "daily_hfq_l1_universe.parquet")
    lim = pd.read_parquet(CACHE / "stk_limit_windows.parquet")
    bm = pd.read_parquet(CACHE / "benchmarks_ts.parquet")

    close_hfq = px.pivot_table(index="trade_date", columns="ts_code", values="close_hfq", aggfunc="last").sort_index()
    open_hfq = px.pivot_table(index="trade_date", columns="ts_code", values="open_hfq", aggfunc="last").sort_index()
    raw_open = px.pivot_table(index="trade_date", columns="ts_code", values="open", aggfunc="last").sort_index()
    raw_high = px.pivot_table(index="trade_date", columns="ts_code", values="high", aggfunc="last").sort_index()
    raw_low = px.pivot_table(index="trade_date", columns="ts_code", values="low", aggfunc="last").sort_index()
    vol_piv = px.pivot_table(index="trade_date", columns="ts_code", values="vol", aggfunc="last").sort_index()
    up_lim = lim.pivot_table(index="trade_date", columns="ts_code", values="up_limit", aggfunc="last").sort_index()
    dn_lim = lim.pivot_table(index="trade_date", columns="ts_code", values="down_limit", aggfunc="last").sort_index()

    bm_piv = bm.pivot_table(index="trade_date", columns="ts_code", values="close", aggfunc="last").sort_index()
    hs300, zz500, zz1000 = bm_piv["000300.SH"].dropna(), bm_piv["000905.SH"].dropna(), bm_piv["000852.SH"].dropna()

    all_dates = sorted(close_hfq.index.tolist())
    all_t0 = sorted(panel["t0_day"].unique().tolist())
    n_oos = len(panel[panel["segment"] == "OOS"]["t0_day"].unique())

    h_r1 = build_retention_median_holdings(panel, all_t0, target_n=50, max_per_ind=3, min_mcap=0.0)
    h_r2 = build_retention_median_holdings(panel, all_t0, target_n=50, max_per_ind=3, min_mcap=50.0)
    h_r4 = build_retention_median_holdings(panel, all_t0, target_n=80, max_per_ind=4, min_mcap=0.0)
    h_l3 = {d: panel[(panel["t0_day"] == d) & (panel["pit_rating"].isin(["BUY-High", "BUY-Medium"]))] for d in all_t0}

    def run_s(name: str, h_map: dict[str, pd.DataFrame], cost_mult: float = 1.0, record_trades: bool = False):
        n8, p8, tr8 = simulate_tushare_strict(
            h_map, all_t0, all_dates, close_hfq, open_hfq, raw_open, raw_high, raw_low, vol_piv, up_lim, dn_lim,
            exec_mode="t1_open", filter_limit=True, cost_mult=cost_mult, record_trades=record_trades,
        )
        oos_ed, is_sd = p8[n_oos - 1]["actual_exit_date"], p8[n_oos]["actual_entry_date"]
        return {
            "name": name, "nav8": n8, "plogs8": p8, "trades8": tr8,
            "m_oos": calc_metrics(n8.loc[:oos_ed], hs300, p8[:n_oos]),
            "m_is": calc_metrics(n8.loc[is_sd:], hs300, p8[n_oos:]),
            "m8": calc_metrics(n8, hs300, p8),
        }

    r1 = run_s("R1_留存缓冲+中位代表50 (确定性规则, 行业≤3)", h_r1, 1.0, record_trades=True)
    r2 = run_s("R2_大中盘留存缓冲+中位代表50 (市值≥50亿, 行业≤3)", h_r2, 1.0, record_trades=True)
    r4 = run_s("R4_留存缓冲+中位代表80 (确定性规则, 行业≤4)", h_r4, 1.0, record_trades=False)
    rl3 = run_s("对照组: L3_True_BUY 宽池全集 (~466只)", h_l3, 1.0, record_trades=False)

    # 20-Seed Monte Carlo Retention-Buffered Random 50 (shows true distribution of ANY retained 50-stock subset)
    mc_oos, mc_is, mc_8y, mc_navs = [], [], [], []
    for seed in range(20):
        hm = build_retention_random_holdings(panel, all_t0, seed=200 + seed, target_n=50, max_per_ind=3, min_mcap=0.0)
        rr = run_s(f"mc_{seed}", hm, 1.0, False)
        mc_oos.append(rr["m_oos"])
        mc_is.append(rr["m_is"])
        mc_8y.append(rr["m8"])
        mc_navs.append(rr["nav8"] / rr["nav8"].iloc[0])

    mc_nav_df = pd.concat(mc_navs, axis=1)
    mc_nav_mean = mc_nav_df.mean(axis=1)
    mc_nav_p10 = mc_nav_df.quantile(0.10, axis=1)
    mc_nav_p90 = mc_nav_df.quantile(0.90, axis=1)

    def summarize_mc(mlist: list[dict], fn) -> dict:
        keys = ["cum_pct", "cagr_pct", "bench_cagr_pct", "excess_cagr_pct", "max_dd_pct", "sharpe", "calmar", "ir", "avg_n", "avg_to_pct", "delisted_hits"]
        return {k: round(float(fn([m[k] for m in mlist])), 2) for k in keys}

    rows = []
    for r in [r1, r2, r4, rl3]:
        for wk, wl in [("m_oos", "OOS样本外(2018-2022)"), ("m_is", "IS样本内(2022-2026)"), ("m8", "8年全周期(2018-2026)")]:
            rows.append({"window": wl, "strategy": r["name"], **r[wk]})

    for lbl, fn in [
        ("R3_留存缓冲+行业分散50 (20次蒙特卡洛均值)", np.mean),
        ("R3_蒙特卡洛 P10 (偏保守下沿)", lambda a: np.percentile(a, 10)),
        ("R3_蒙特卡洛 P90 (偏乐观上沿)", lambda a: np.percentile(a, 90)),
    ]:
        rows.append({"window": "OOS样本外(2018-2022)", "strategy": lbl, **summarize_mc(mc_oos, fn)})
        rows.append({"window": "IS样本内(2022-2026)", "strategy": lbl, **summarize_mc(mc_is, fn)})
        rows.append({"window": "8年全周期(2018-2026)", "strategy": lbl, **summarize_mc(mc_8y, fn)})

    d0, d1 = r1["nav8"].index[0], r1["nav8"].index[-1]
    oos_ed, is_sd = r1["plogs8"][n_oos - 1]["actual_exit_date"], r1["plogs8"][n_oos]["actual_entry_date"]
    for bname, bser in [("基准: 沪深300", hs300), ("基准: 中证500", zz500)]:
        rows.append({"window": "OOS样本外(2018-2022)", "strategy": bname, **calc_metrics(bser.loc[d0:oos_ed], hs300.loc[d0:oos_ed])})
        rows.append({"window": "IS样本内(2022-2026)", "strategy": bname, **calc_metrics(bser.loc[is_sd:d1], hs300.loc[is_sd:d1])})
        rows.append({"window": "8年全周期(2018-2026)", "strategy": bname, **calc_metrics(bser.loc[d0:d1], hs300.loc[d0:d1])})

    comp_df = pd.DataFrame(rows)
    for w in ["OOS样本外(2018-2022)", "IS样本内(2022-2026)", "8年全周期(2018-2026)"]:
        print(f"\n=== Retention-Buffered L3 Production Comparison: {w} ===")
        sub = comp_df[comp_df["window"] == w]
        print(sub[["strategy", "cum_pct", "cagr_pct", "excess_cagr_pct", "max_dd_pct", "sharpe", "ir", "avg_n", "avg_to_pct", "delisted_hits"]].to_string(index=False))

    # Cost stress test (1x, 1.5x, 2.0x) on R1, R2, R4
    st_rows = []
    for lbl, hm in [("R1_留存中位50", h_r1), ("R2_大中盘留存中位50", h_r2), ("R4_留存中位80", h_r4)]:
        for cm in [1.0, 1.5, 2.0]:
            rr = run_s(f"{lbl} ({cm:.1f}x)", hm, cm, False)
            st_rows.append({"portfolio": lbl, "cost_mult": f"{cm:.1f}x", "oos_cagr": rr["m_oos"]["cagr_pct"], "is_cagr": rr["m_is"]["cagr_pct"], **rr["m8"]})
    st_df = pd.DataFrame(st_rows)
    print("\n=== Cost Stress Test (R1 / R2 / R4, 8Y) ===")
    print(st_df[["portfolio", "cost_mult", "oos_cagr", "is_cagr", "cagr_pct", "excess_cagr_pct", "max_dd_pct", "sharpe", "ir", "avg_to_pct"]].to_string(index=False))

    # Size-matched benchmark attribution for R1 & R2 (8Y)
    sm_rows = []
    for plbl, hm in [("R1_留存中位50", h_r1), ("R2_大中盘留存中位50", h_r2)]:
        for tier, bname, bser in [("大盘(>=100亿)", "沪深300", hs300), ("中盘(30-100亿)", "中证500", zz500), ("小盘(<30亿)", "中证1000", zz1000)]:
            h_sub = {d: hm[d][hm[d]["size_tier"] == tier] for d in all_t0}
            if sum(len(v) for v in h_sub.values()) < 5:
                continue
            n8, p8, _ = simulate_tushare_strict(
                h_sub, all_t0, all_dates, close_hfq, open_hfq, raw_open, raw_high, raw_low, vol_piv, up_lim, dn_lim,
                exec_mode="t1_open", filter_limit=True, cost_mult=1.0,
            )
            sm_rows.append({"portfolio": plbl, "tier": tier, "matched_bench": bname, **calc_metrics(n8, bser, p8)})
    sm_df = pd.DataFrame(sm_rows)
    print("\n=== Size-Matched Benchmark Attribution (R1 & R2, 8Y) ===")
    print(sm_df[["portfolio", "tier", "matched_bench", "avg_n", "cagr_pct", "bench_cagr_pct", "excess_cagr_pct", "max_dd_pct", "ir"]].to_string(index=False))

    # Calendar year comparison
    nav_df = pd.DataFrame({
        "R1_留存中位50": r1["nav8"] / r1["nav8"].iloc[0],
        "R2_大中盘留存中位50": r2["nav8"] / r2["nav8"].iloc[0],
        "R4_留存中位80": r4["nav8"] / r4["nav8"].iloc[0],
        "R3_蒙特卡洛均值50": mc_nav_mean,
        "L3_True_BUY宽池": rl3["nav8"] / rl3["nav8"].iloc[0],
        "沪深300": hs300 / hs300.loc[d0],
    }).dropna(subset=["R1_留存中位50"])

    cal_rows = []
    ny = nav_df.copy()
    ny["year"] = ny.index.str[:4]
    for yr, g in ny.groupby("year"):
        if len(g) < 10:
            continue
        i0 = ny.index.get_loc(g.index[0])
        row = {"年度": yr, "区间": "OOS 样本外" if yr <= "2022" else "IS 样本内"}
        for col in ["R1_留存中位50", "R2_大中盘留存中位50", "R4_留存中位80", "R3_蒙特卡洛均值50", "L3_True_BUY宽池", "沪深300"]:
            base = ny[col].iloc[i0 - 1] if i0 > 0 else g[col].iloc[0]
            row[col] = round(float((g[col].iloc[-1] / base - 1.0) * 100.0), 2)
        cal_rows.append(row)
    cal_df = pd.DataFrame(cal_rows)
    print("\n=== Calendar Year Breakdown (Retention-Buffered Production Portfolios) ===")
    print(cal_df.to_string(index=False))

    # Latest 2026Q3 50-stock lists for R1 & R2
    latest_t0 = all_t0[-1]
    cols_show = ["ts_code", "pit_name", "industry", "size_tier", "mcap_yi", "roe_ann", "netprofit_margin", "pe_ttm", "pb", "kcf_to_ni_pct", "kcf_yoy_pct"]
    r1_latest = h_r1[latest_t0][cols_show].copy()
    r2_latest = h_r2[latest_t0][cols_show].copy()
    for df_l in (r1_latest, r2_latest):
        for c in ["mcap_yi", "roe_ann", "netprofit_margin", "pe_ttm", "pb", "kcf_to_ni_pct", "kcf_yoy_pct"]:
            df_l[c] = df_l[c].round(2)

    # Save Excel + CSVs
    r1_tr = pd.DataFrame(r1["trades8"])
    r2_tr = pd.DataFrame(r2["trades8"])
    wb = Workbook()
    wb.remove(wb.active)
    for title, df, col in [
        ("留存缓冲实盘方案全景对比", comp_df, "0F172A"),
        ("R1留存中位50_2026Q3持仓", r1_latest, "059669"),
        ("R2大中盘50_2026Q3持仓", r2_latest, "1D4ED8"),
        ("成本压力测试_1x至2x", st_df, "0F7669"),
        ("同规模基准归因_R1与R2", sm_df, "0F7669"),
        ("8年自然年度收益对比", cal_df, "334155"),
        ("R1_25期完整持仓流水", r1_tr, "1E3A5F"),
        ("R2大中盘_25期完整持仓", r2_tr, "1E3A5F"),
        ("8年日频净值复算表", nav_df.reset_index().rename(columns={"index": "交易日期"}), "334155"),
    ]:
        ws = wb.create_sheet(title=title[:31])
        style_sheet(ws, df, header_color=col)
    xlsx_path = OUT_DIR / "00_Tushare严格PIT_L3留存缓冲低换手50股实盘定型方案总表_20261218.xlsx"
    wb.save(xlsx_path)

    # Chart: 8-Year NAV with 20-Seed Monte Carlo P10-P90 Shaded Band + R1/R2/R4/L3/HS300
    dts = pd.to_datetime(nav_df.index.astype(str))
    split_dt = pd.to_datetime("2022-11-02")
    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(10.6, 6.4), sharex=True, gridspec_kw={"height_ratios": [2.3, 1]})
    ax1.axvspan(dts.min(), split_dt, color="#EFF6FF", alpha=0.55, label="样本外 OOS (2018-2022)")
    ax1.axvspan(split_dt, dts.max(), color="#FEF3C7", alpha=0.30, label="样本内 IS (2022-2026)")
    ax1.axvline(split_dt, color="#64748B", linestyle="--", linewidth=1.2)
    ax1.fill_between(dts, mc_nav_p10.loc[nav_df.index], mc_nav_p90.loc[nav_df.index], color="#10B981", alpha=0.18, label="R3 留存随机50 (20次蒙特卡洛 P10~P90 区间)")
    ax1.plot(dts, nav_df["R1_留存中位50"], color="#059669", linewidth=2.3, label=f"R1 留存+中位代表50 ({r1['m8']['cagr_pct']:.2f}%/年, 换手{r1['m8']['avg_to_pct']:.1f}%)")
    ax1.plot(dts, nav_df["R2_大中盘留存中位50"], color="#1D4ED8", linewidth=2.0, label=f"R2 大中盘留存+中位50 ({r2['m8']['cagr_pct']:.2f}%/年, 换手{r2['m8']['avg_to_pct']:.1f}%)")
    ax1.plot(dts, nav_df["R4_留存中位80"], color="#7C3AED", linewidth=1.7, linestyle="-.", label=f"R4 留存+中位代表80 ({r4['m8']['cagr_pct']:.2f}%/年, IR {r4['m8']['ir']:.2f})")
    ax1.plot(dts, nav_df["L3_True_BUY宽池"], color="#0F172A", linewidth=1.5, linestyle="--", label=f"L3_True_BUY 宽池466只 ({rl3['m8']['cagr_pct']:.2f}%/年)")
    ax1.plot(dts, nav_df["沪深300"], color="#6B7280", linewidth=1.3, linestyle=":", label="沪深300 (+2.41%/年)")
    ax1.set_title("Tushare 严格 PIT (8年25期)：留存缓冲 + 非极端中位代表 50/80 股实盘定型方案", fontsize=11.8, fontweight="bold", pad=10)
    ax1.set_ylabel("累计净值 (2018-11-02 = 1.0)")
    ax1.grid(alpha=0.25)
    ax1.legend(loc="upper left", fontsize=8.0, frameon=True, ncol=2)

    r1_dd = (nav_df["R1_留存中位50"] / nav_df["R1_留存中位50"].cummax() - 1.0) * 100.0
    r2_dd = (nav_df["R2_大中盘留存中位50"] / nav_df["R2_大中盘留存中位50"].cummax() - 1.0) * 100.0
    hs_dd = (nav_df["沪深300"] / nav_df["沪深300"].cummax() - 1.0) * 100.0
    ax2.axvspan(dts.min(), split_dt, color="#EFF6FF", alpha=0.55)
    ax2.axvspan(split_dt, dts.max(), color="#FEF3C7", alpha=0.30)
    ax2.axvline(split_dt, color="#64748B", linestyle="--", linewidth=1.2)
    ax2.fill_between(dts, r1_dd.values, 0, color="#059669", alpha=0.25, label=f"R1 留存中位50 回撤 ({r1['m8']['max_dd_pct']:.2f}%)")
    ax2.plot(dts, r2_dd.values, color="#1D4ED8", linewidth=1.3, label=f"R2 大中盘50 回撤 ({r2['m8']['max_dd_pct']:.2f}%)")
    ax2.plot(dts, hs_dd.values, color="#DC2626", linewidth=1.1, alpha=0.75, label="沪深300 回撤 (-45.60%)")
    ax2.set_ylabel("回撤 (%)")
    ax2.grid(alpha=0.25)
    ax2.legend(loc="lower left", fontsize=8.3, frameon=True)
    ax2.xaxis.set_major_locator(mdates.YearLocator())
    ax2.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))
    fig.tight_layout()
    c1_b64 = fig_to_b64(fig)

    def tbl_w(wl: str) -> str:
        sub = comp_df[comp_df["window"] == wl][
            ["strategy", "cum_pct", "cagr_pct", "excess_cagr_pct", "max_dd_pct", "sharpe", "ir", "avg_n", "avg_to_pct", "delisted_hits"]
        ].rename(columns={
            "strategy": "组合方案", "cum_pct": "累计%", "cagr_pct": "年化%", "excess_cagr_pct": "超额年化%",
            "max_dd_pct": "最大回撤%", "sharpe": "夏普", "ir": "IR", "avg_n": "持股", "avg_to_pct": "换手%", "delisted_hits": "退市命中",
        })
        return df_to_html(sub, hl_sub="R1_")

    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Tushare 严格 PIT：L3 留存缓冲 + 非极端中位代表 50/80 股实盘定型报告</title>
<style>
  :root {{ --bg:#f8fafc; --card:#fff; --text:#0f172a; --muted:#475569; --green:#059669; --border:#e2e8f0; }}
  * {{ box-sizing:border-box; }}
  body {{ font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Noto Sans CJK SC","Microsoft YaHei",sans-serif; background:var(--bg); color:var(--text); margin:0; padding:24px 16px 48px; line-height:1.65; }}
  .wrap {{ max-width:1140px; margin:0 auto; }}
  .hero {{ background:linear-gradient(135deg,#064e3b 0%,#1e3a5f 100%); color:#fff; border-radius:14px; padding:26px 30px; margin-bottom:20px; }}
  .hero h1 {{ margin:0 0 8px; font-size:22px; }}
  .hero p {{ margin:0; color:#d1fae5; font-size:13.5px; }}
  .card {{ background:var(--card); border:1px solid var(--border); border-radius:12px; padding:20px 24px; margin-bottom:18px; }}
  h2 {{ margin:0 0 12px; font-size:17.5px; border-left:4px solid var(--green); padding-left:10px; }}
  h3 {{ margin:16px 0 8px; font-size:14.8px; color:#1e293b; }}
  .chart {{ width:100%; height:auto; border-radius:8px; border:1px solid var(--border); margin:10px 0; display:block; }}
  .tbl-wrap {{ overflow-x:auto; margin-top:10px; }}
  table {{ width:100%; border-collapse:collapse; font-size:12.3px; }}
  th, td {{ border:1px solid var(--border); padding:6.5px 8.5px; text-align:right; white-space:nowrap; }}
  th {{ background:#f1f5f9; color:#0f172a; font-weight:600; text-align:center; }}
  td:first-child, th:first-child {{ text-align:left; }}
  tr.hl-row {{ background:#ecfdf5; font-weight:700; }}
  .foot {{ font-size:12px; color:var(--muted); text-align:center; margin-top:24px; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="hero">
    <h1>Tushare 严格 PIT：L3 留存缓冲 + 非极端中位代表 50/80 股实盘定型报告</h1>
    <p>上期持仓仍在 L3_True_BUY 池内自动留存（低换手）· 空位按 PE/ROE/PB 中位甜点区补齐（避开极低PE陷阱与极高ROE均值回归）· 20次蒙特卡洛区间验证</p>
  </div>
  <div class="card">
    <h2>一、8年全周期净值走势（含 20 次蒙特卡洛 P10~P90 置信带）</h2>
    <img class="chart" src="data:image/png;base64,{c1_b64}" alt="留存缓冲实盘方案8年净值" />
  </div>
  <div class="card">
    <h2>二、三窗口全景绩效对比（8年全周期 · OOS 2018-2022 · IS 2022-2026）</h2>
    <h3>1. 8年全周期 (2018-11-02 ~ 2026-12-17, 25期)</h3>
    <div class="tbl-wrap">{tbl_w("8年全周期(2018-2026)")}</div>
    <h3>2. 样本外 OOS (2018-11-02 ~ 2022-11-02, 12期)</h3>
    <div class="tbl-wrap">{tbl_w("OOS样本外(2018-2022)")}</div>
    <h3>3. 样本内 IS (2022-11-02 ~ 2026-12-17, 13期)</h3>
    <div class="tbl-wrap">{tbl_w("IS样本内(2022-2026)")}</div>
  </div>
  <div class="card">
    <h2>三、2倍成本压力测试、同规模基准归因与 8 年自然年度对照</h2>
    <h3>1. 1x / 1.5x / 2.0x 摩擦成本压力测试（8年）</h3>
    <div class="tbl-wrap">{df_to_html(st_df[["portfolio", "cost_mult", "oos_cagr", "is_cagr", "cagr_pct", "excess_cagr_pct", "max_dd_pct", "sharpe", "ir", "avg_to_pct"]])}</div>
    <h3>2. 真实市值同规模基准归因（R1 &amp; R2，8年）</h3>
    <div class="tbl-wrap">{df_to_html(sm_df[["portfolio", "tier", "matched_bench", "avg_n", "cagr_pct", "bench_cagr_pct", "excess_cagr_pct", "max_dd_pct", "ir"]])}</div>
    <h3>3. 8年自然年度收益对比 (%)</h3>
    <div class="tbl-wrap">{df_to_html(cal_df)}</div>
  </div>
  <div class="card">
    <h2>四、R1 留存缓冲 + 中位代表 50 股最新 2026Q3（2026-11-02）实盘持仓清单</h2>
    <div class="tbl-wrap">{df_to_html(r1_latest)}</div>
  </div>
  <div class="foot">全部结果基于 Tushare Pro 8 年严格 PIT 含退市股与官方涨跌停引擎，完整 25 期逐笔持仓见随附 Excel 总表。</div>
</div>
</body>
</html>
"""
    html_path = OUT_DIR / "01_Tushare严格PIT_L3留存缓冲低换手50股实盘定型报告_20261218.html"
    html_path.write_text(html, encoding="utf-8")
    print(f"\n[OK] Built Excel: {xlsx_path} ({xlsx_path.stat().st_size // 1024} KB)")
    print(f"[OK] Built HTML:  {html_path} ({html_path.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
