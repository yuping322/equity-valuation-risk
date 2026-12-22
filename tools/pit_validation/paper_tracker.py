#!/usr/bin/env python3
"""Step 2 Operational Tool (v3 Dual-Enhanced): R1 (50-Stock) & R4 (80-Stock) Paper Portfolio Ledger,
Retention-Buffered Rebalance Diff Generator (KEEP / SELL / BUY), and Mark-to-Market Tracker."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from tools.pit_validation.pit_engine import (
    apply_v3_dual_guardrails,
    enrich_panel_v3_pit,
    select_retention_median,
    stamp_duty_sell,
)


def _round_finite(val: Any, ndigits: int) -> float | None:
    if val is None or isinstance(val, bool) or not pd.notna(val):
        return None
    f = float(val)
    return round(f, ndigits) if np.isfinite(f) else None


def init_paper_ledger(
    panel_latest: pd.DataFrame,
    price_map: dict[str, float],
    portfolio_id: str,
    target_n: int,
    max_per_ind: int,
    entry_date: str,
    prev_syms: list[str] | None = None,
    use_v3_guard: bool = True,
) -> dict[str, Any]:
    """Create initial or rebalanced paper portfolio ledger JSON structure."""
    df_l3 = panel_latest[panel_latest["pit_rating"].isin(["BUY-High", "BUY-Medium"])].copy()
    if use_v3_guard:
        df_l3 = apply_v3_dual_guardrails(df_l3)
    chosen = select_retention_median(
        df_l3,
        prev_syms=prev_syms or [],
        target_n=target_n,
        max_per_ind=max_per_ind,
        use_v3_guard=use_v3_guard,
    )
    w_pct = round(100.0 / max(len(chosen), 1), 4)

    holdings = []
    for r in chosen.itertuples(index=False):
        ep = price_map.get(r.ts_code)
        prev_roe = getattr(r, "prev_roe_ann", np.nan)
        holdings.append({
            "ts_code": r.ts_code,
            "pit_name": str(getattr(r, "pit_name", "")),
            "industry": str(getattr(r, "industry", "")),
            "size_tier": str(getattr(r, "size_tier", "")),
            "mcap_yi": _round_finite(r.mcap_yi, 2),
            "pe_ttm": _round_finite(r.pe_ttm, 2),
            "pb": _round_finite(r.pb, 2),
            "roe_ann": _round_finite(r.roe_ann, 2),
            "prev_roe_ann": _round_finite(prev_roe, 2),
            "kcf_to_ni_pct": _round_finite(r.kcf_to_ni_pct, 1),
            "kcf_yoy_pct": _round_finite(r.kcf_yoy_pct, 1),
            "retained_from_prev": bool(r.ts_code in (prev_syms or [])),
            "target_weight_pct": w_pct,
            "entry_px_hfq": _round_finite(ep, 4),
        })

    rule_str = (
        f"L3_True_BUY + V3 Dual Guard (2Y Stable ROE>=8%/OCF>0 + Cyclical 0<PB<=2.0/PE>=6.0) "
        f"+ Retention Buffer + Median Sweet-Spot (N={target_n}, IndCap={max_per_ind})"
        if use_v3_guard
        else f"L3_True_BUY + Retention Buffer + Median Sweet-Spot (N={target_n}, IndCap={max_per_ind})"
    )

    return {
        "portfolio_id": portfolio_id,
        "v3_dual_guard": use_v3_guard,
        "rule": rule_str,
        "entry_date": entry_date,
        "period_label": str(panel_latest["period_label"].iloc[0]) if "period_label" in panel_latest.columns else "",
        "n_holdings": len(holdings),
        "retained_count": sum(1 for h in holdings if h["retained_from_prev"]),
        "next_scheduled_rebalances": ["20270506 (2026AR+27Q1)", "20270901 (2027H1)", "20271102 (2027Q3)"],
        "holdings": holdings,
    }


def compute_rebalance_diff(
    old_ledger: dict[str, Any],
    new_panel_l3: pd.DataFrame,
    rebalance_date: str,
    target_n: int = 50,
    max_per_ind: int = 3,
    use_v3_guard: bool = True,
) -> dict[str, Any]:
    """Apply Retention Buffer (with optional V3 Dual Guardrails) to generate exact KEEP / SELL / BUY order list."""
    old_syms = [h["ts_code"] for h in old_ledger["holdings"]]
    df_l3 = new_panel_l3[new_panel_l3["pit_rating"].isin(["BUY-High", "BUY-Medium"])].copy()
    if use_v3_guard:
        df_l3 = apply_v3_dual_guardrails(df_l3)
    new_chosen = select_retention_median(
        df_l3,
        prev_syms=old_syms,
        target_n=target_n,
        max_per_ind=max_per_ind,
        use_v3_guard=use_v3_guard,
    )
    new_syms = new_chosen["ts_code"].tolist()

    old_set, new_set = set(old_syms), set(new_syms)
    kept = sorted(old_set & new_set)
    sold = sorted(old_set - new_set)
    bought = sorted(new_set - old_set)

    one_way_turnover = len(sold) / max(len(old_syms), 1)
    est_cost_pct = round(
        (
            one_way_turnover * (0.0013 + stamp_duty_sell(rebalance_date))
            + (len(bought) / max(len(new_syms), 1)) * 0.0013
        )
        * 100.0,
        3,
    )

    return {
        "rebalance_date": rebalance_date,
        "v3_dual_guard": use_v3_guard,
        "old_n": len(old_syms),
        "new_n": len(new_syms),
        "kept_count": len(kept),
        "sold_count": len(sold),
        "bought_count": len(bought),
        "one_way_turnover_pct": round(one_way_turnover * 100.0, 1),
        "est_friction_cost_pct": est_cost_pct,
        "kept_symbols": kept,
        "sell_symbols": sold,
        "buy_symbols": bought,
    }


def mark_to_market(ledger: dict[str, Any], latest_px_map: dict[str, float], asof_date: str) -> pd.DataFrame:
    """Compute per-stock and portfolio mark-to-market return since entry_date."""
    rows = []
    for h in ledger["holdings"]:
        s = h["ts_code"]
        ep = h.get("entry_px_hfq")
        cp = latest_px_map.get(s)
        ret = ((cp / ep) - 1.0) * 100.0 if (ep and cp and ep > 0) else np.nan
        rows.append({
            **h,
            "asof_date": asof_date,
            "latest_px_hfq": _round_finite(cp, 4),
            "mtm_ret_pct": _round_finite(ret, 2),
        })
    return pd.DataFrame(rows)


def roll_retention_prev_syms(
    panel: pd.DataFrame,
    t0_dates: list[str],
    target_n: int,
    max_per_ind: int,
    use_v3_guard: bool = True,
) -> list[str]:
    """Roll retention buffer strictly across all prior t0 dates up to t0_dates[-2] to match full backtest state."""
    prev_syms: list[str] = []
    for d in t0_dates[:-1]:
        df_d = panel[(panel["t0_day"] == d) & (panel["pit_rating"].isin(["BUY-High", "BUY-Medium"]))]
        chosen = select_retention_median(
            df_d,
            prev_syms=prev_syms,
            target_n=target_n,
            max_per_ind=max_per_ind,
            use_v3_guard=use_v3_guard,
        )
        prev_syms = chosen["ts_code"].tolist()
    return prev_syms


def main():
    ap = argparse.ArgumentParser(description="R1/R4 Paper Portfolio Ledger & Rebalance Tracker (v3)")
    ap.add_argument("--panel", type=Path, default=Path("artifacts/tushare_pit_cache/ts_pit_panel_25periods.parquet"))
    ap.add_argument("--fi-pit", type=Path, default=None, help="Optional path to fina_indicator_pit.parquet")
    ap.add_argument("--prices", type=Path, default=Path("artifacts/tushare_pit_cache/daily_hfq_l1_universe.parquet"))
    ap.add_argument("--out-dir", type=Path, default=Path("artifacts/output/paper_ledgers"))
    ap.add_argument("--no-v3-dual-guard", action="store_true", help="Disable V3 dual guardrails (legacy v2 mode)")
    args = ap.parse_args()

    use_v3 = not args.no_v3_dual_guard
    args.out_dir.mkdir(parents=True, exist_ok=True)
    panel = pd.read_parquet(args.panel)
    if use_v3 and "pass_2y_stable" not in panel.columns:
        fi_cand = args.fi_pit or (args.panel.parent / "fina_indicator_pit.parquet")
        if fi_cand.exists():
            panel = enrich_panel_v3_pit(panel, pd.read_parquet(fi_cand))
        else:
            panel = apply_v3_dual_guardrails(panel)

    px = pd.read_parquet(args.prices)
    all_t0 = sorted(panel["t0_day"].unique().tolist())
    latest_t0 = all_t0[-1]
    all_dates = sorted(px["trade_date"].unique().tolist())
    entry_idx = next((i for i, d in enumerate(all_dates) if d >= latest_t0), None)
    if entry_idx is None:
        raise ValueError(f"No trading date found on or after latest_t0={latest_t0}")
    entry_d = all_dates[min(entry_idx + 1, len(all_dates) - 1)]
    asof_d = all_dates[-1]

    entry_px_map = px[px["trade_date"] == entry_d].set_index("ts_code")["open_hfq"].to_dict()
    asof_px_map = px[px["trade_date"] == asof_d].set_index("ts_code")["close_hfq"].to_dict()

    suffix = "_v3" if use_v3 else ""
    for base_pid, n, cap in [("R1_50", 50, 3), ("R4_80", 80, 4)]:
        pid = f"{base_pid}{suffix}"
        prev_syms = roll_retention_prev_syms(panel, all_t0, target_n=n, max_per_ind=cap, use_v3_guard=use_v3)
        ledger = init_paper_ledger(
            panel[panel["t0_day"] == latest_t0],
            entry_px_map,
            pid,
            n,
            cap,
            entry_d,
            prev_syms=prev_syms,
            use_v3_guard=use_v3,
        )
        mtm = mark_to_market(ledger, asof_px_map, asof_d)
        (args.out_dir / f"paper_ledger_{pid}_{latest_t0}.json").write_text(
            json.dumps(ledger, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8"
        )
        mtm.to_csv(args.out_dir / f"paper_mtm_{pid}_{asof_d}.csv", index=False, encoding="utf-8-sig")
        print(
            f"[OK] {pid}: {len(mtm)} stocks (retained {ledger['retained_count']}) | "
            f"Entry {entry_d} -> MTM {asof_d} mean ret = {mtm['mtm_ret_pct'].mean():+.2f}%"
        )


if __name__ == "__main__":
    main()
