#!/usr/bin/env python3
"""Step 1 Operational Tool: EVR Subjective Research Whitelist & Holdings Risk Gatekeeper.

Functions:
1. Export latest-period `L3_True_BUY` clean whitelist for EVR deep-research intake.
2. Export `WATCH / HOLD` risk-alert list (earnings quality / non-recurring distortion traps).
3. Audit any custom holdings/watchlist CSV or comma-separated tickers with GREEN/YELLOW/RED triage.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import pandas as pd


def triage_watchlist(panel_latest: pd.DataFrame, symbols: list[str]) -> pd.DataFrame:
    """Assign GREEN / YELLOW / RED risk triage to a list of A-share ts_codes."""
    idx_map = panel_latest.set_index("ts_code")
    rows = []
    for raw_s in symbols:
        s = raw_s.strip().upper()
        if not s:
            continue
        if s not in idx_map.index:
            rows.append({
                "ts_code": s, "pit_name": "未入L1洁净池", "industry": "—", "mcap_yi": None,
                "pe_ttm": None, "pb": None, "roe_ann": None, "kcf_to_ni_pct": None, "kcf_yoy_pct": None,
                "pit_rating": "OUT_OF_L1", "risk_signal": "RED (未通过L1质量/现金流/ST排雷)",
                "action_hint": "禁入主观重仓；若已持有请立即复核基本面与现金流恶化原因",
            })
            continue
        r = idx_map.loc[s]
        if isinstance(r, pd.DataFrame):
            r = r.iloc[0]
        rating = str(r["pit_rating"])
        if rating in ("BUY-High", "BUY-Medium"):
            sig = "GREEN (通过L3全链路排雷)"
            hint = "可进入EVR主观深研池或继续持有"
        elif rating == "WATCH":
            sig = "RED (非经常损益失真 扣非<70%)"
            hint = "高波动排雷警报；人工核查主业盈利真实性，不建议盲目加仓"
        elif rating == "HOLD":
            sig = "YELLOW (单季/累计扣非同比<-10%)"
            hint = "业绩降速观察；结合EVR判断是周期低谷还是趋势恶化"
        else:
            sig = "YELLOW (估值超出L2上限 PE>30或PB>5)"
            hint = "质地合格但估值偏贵；仅适合景气度极强且经EVR验证成长性的标的"
        rows.append({
            "ts_code": s,
            "pit_name": str(r.get("pit_name", "")),
            "industry": str(r.get("industry", "")),
            "mcap_yi": round(float(r["mcap_yi"]), 2) if pd.notna(r.get("mcap_yi")) else None,
            "pe_ttm": round(float(r["pe_ttm"]), 2) if pd.notna(r.get("pe_ttm")) else None,
            "pb": round(float(r["pb"]), 2) if pd.notna(r.get("pb")) else None,
            "roe_ann": round(float(r["roe_ann"]), 2) if pd.notna(r.get("roe_ann")) else None,
            "kcf_to_ni_pct": round(float(r["kcf_to_ni_pct"]), 1) if pd.notna(r.get("kcf_to_ni_pct")) else None,
            "kcf_yoy_pct": round(float(r["kcf_yoy_pct"]), 1) if pd.notna(r.get("kcf_yoy_pct")) else None,
            "pit_rating": rating,
            "risk_signal": sig,
            "action_hint": hint,
        })
    return pd.DataFrame(rows)


def export_gatekeeper_lists(panel_path: Path, out_dir: Path, watchlist: list[str] | None = None) -> dict[str, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    panel = pd.read_parquet(panel_path)
    latest_t0 = sorted(panel["t0_day"].unique().tolist())[-1]
    sub = panel[panel["t0_day"] == latest_t0].copy()

    cols = [
        "ts_code", "pit_name", "industry", "size_tier", "mcap_yi", "roe_ann",
        "netprofit_margin", "pe_ttm", "pb", "kcf_to_ni_pct", "kcf_yoy_pct", "pit_rating", "ann_date",
    ]
    avail_cols = [c for c in cols if c in sub.columns]
    whitelist = sub[sub["pit_rating"].isin(["BUY-High", "BUY-Medium"])][avail_cols].sort_values(
        ["industry", "mcap_yi"], ascending=[True, False]
    )
    risk_list = sub[sub["pit_rating"].isin(["WATCH", "HOLD"])][avail_cols].sort_values(
        ["pit_rating", "kcf_to_ni_pct"], ascending=[True, True]
    )

    p_white = out_dir / f"evr_l3_whitelist_{latest_t0}.csv"
    p_risk = out_dir / f"evr_risk_warnings_{latest_t0}.csv"
    whitelist.to_csv(p_white, index=False, encoding="utf-8-sig")
    risk_list.to_csv(p_risk, index=False, encoding="utf-8-sig")
    outputs = {"whitelist": p_white, "risk_list": p_risk}

    if watchlist:
        tri = triage_watchlist(sub, watchlist)
        p_tri = out_dir / f"evr_watchlist_triage_{latest_t0}.csv"
        tri.to_csv(p_tri, index=False, encoding="utf-8-sig")
        outputs["triage"] = p_tri
    return outputs


def main():
    ap = argparse.ArgumentParser(description="EVR Step-1 Whitelist & Holdings Risk Gatekeeper")
    ap.add_argument("--panel", type=Path, default=Path("artifacts/tushare_pit_cache/ts_pit_panel_25periods.parquet"))
    ap.add_argument("--out-dir", type=Path, default=Path("artifacts/output/evr_gatekeeper"))
    ap.add_argument("--watchlist", type=str, default="", help="Comma-separated ts_codes or path to newline-delimited txt file")
    args = ap.parse_args()

    wl = []
    if args.watchlist:
        p = Path(args.watchlist)
        if p.exists():
            wl = [line.strip() for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]
        else:
            wl = [x.strip() for x in args.watchlist.split(",") if x.strip()]

    res = export_gatekeeper_lists(args.panel, args.out_dir, wl or None)
    for k, v in res.items():
        print(f"[OK] {k}: {v}")


if __name__ == "__main__":
    main()
