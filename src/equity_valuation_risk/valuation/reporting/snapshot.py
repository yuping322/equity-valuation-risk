#!/usr/bin/env python3
"""
Valuation case archiving & assumption-vs-actual diff tracking.
Stores snapshots under cases/<symbol>/<as_of_date>/ and compares two valuation dates
to track how assumptions (revenue growth, EBIT margin, WACC, target price) evolved
vs actual reported financial results.
"""

from __future__ import annotations

from equity_valuation_risk.common.numerics import shanghai_today_iso
import json
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from equity_valuation_risk.common.numerics import atomic_write_json, atomic_write_text


def _safe_symbol(symbol: str) -> str:
    return symbol.replace("/", "_").replace(" ", "_").upper()


def archive_case(
    symbol: str,
    input_data: Dict[str, Any],
    summary: Dict[str, Any],
    report_md: str,
    cases_root: Path,
    extra_files: Optional[List[Path]] = None,
) -> Path:
    """Archive a completed valuation run into cases/<symbol>/<valuation_date>/."""
    val_date = (
        summary.get("meta", {}).get("valuation_date")
        or input_data.get("meta", {}).get("valuation_date")
        or shanghai_today_iso()
    )
    case_dir = cases_root / _safe_symbol(symbol) / str(val_date)
    case_dir.mkdir(parents=True, exist_ok=True)

    atomic_write_json(case_dir / "input.json", input_data)
    atomic_write_json(case_dir / "valuation_summary.json", summary)
    atomic_write_text(case_dir / "valuation_report.md", report_md)

    if extra_files:
        for fp in extra_files:
            if fp and fp.exists():
                dest = case_dir / fp.name
                if fp.resolve() != dest.resolve():
                    shutil.copy2(fp, dest)
    return case_dir


def list_snapshots(symbol: str, cases_root: Path) -> List[Path]:
    """Return chronologically sorted snapshot directories for a symbol."""
    sym_dir = cases_root / _safe_symbol(symbol)
    if not sym_dir.exists():
        return []
    return sorted([d for d in sym_dir.iterdir() if d.is_dir() and (d / "valuation_summary.json").exists()])


def _extract_metrics(case_dir: Path) -> Dict[str, Any]:
    summary = json.loads((case_dir / "valuation_summary.json").read_text(encoding="utf-8"))
    inp = json.loads((case_dir / "input.json").read_text(encoding="utf-8")) if (case_dir / "input.json").exists() else {}

    fin = inp.get("financials", {})
    assump = inp.get("assumptions", {})
    rev_g = assump.get("revenue_growth")
    avg_g = (sum(rev_g) / len(rev_g)) if isinstance(rev_g, list) and rev_g else rev_g
    ebit_m = assump.get("ebit_margin")
    avg_m = (sum(ebit_m) / len(ebit_m)) if isinstance(ebit_m, list) and ebit_m else ebit_m

    mkt = (summary.get("market_outputs") or summary.get("market") or {})
    dcf = summary.get("dcf", {})
    rev_dcf = summary.get("reverse_dcf", {}) or {}
    norm = (summary.get("normalized_inputs") or {}).get("financials", {})

    return {
        "date": case_dir.name,
        "current_price": mkt.get("current_price"),
        "target_price": next((v for v in (mkt.get("target_price_diluted"), mkt.get("target_price_basic"), mkt.get("target_price")) if v is not None), None),
        "upside": (mkt.get("upside_diluted") if mkt.get("upside_diluted") is not None else mkt.get("upside_downside")),
        "wacc": dcf.get("wacc"),
        "terminal_growth": dcf.get("terminal_growth"),
        "assumed_avg_growth": avg_g,
        "assumed_avg_ebit_margin": avg_m,
        "implied_revenue_cagr": rev_dcf.get("implied_revenue_cagr"),
        "revenue": fin.get("revenue"),
        "normalized_ebit": norm.get("ebit"),
        "normalized_net_income": norm.get("net_income"),
        "qc_status": summary.get("qc_status"),
    }


def diff_snapshots(
    symbol: str,
    cases_root: Path,
    old_date: Optional[str] = None,
    new_date: Optional[str] = None,
) -> Tuple[Dict[str, Any], str]:
    """Compare two archived valuation snapshots and produce a structured diff + Markdown summary."""
    snaps = list_snapshots(symbol, cases_root)
    if len(snaps) < 2:
        raise ValueError(f"Need at least 2 archived snapshots for {symbol} in {cases_root}; found {len(snaps)}.")

    snap_map = {d.name: d for d in snaps}
    if old_date and old_date not in snap_map:
        raise ValueError(f"Snapshot old_date={old_date!r} not found in {sorted(snap_map)}")
    if new_date and new_date not in snap_map:
        raise ValueError(f"Snapshot new_date={new_date!r} not found in {sorted(snap_map)}")
    old_dir = snap_map[old_date] if old_date else snaps[-2]
    new_dir = snap_map[new_date] if new_date else snaps[-1]

    old_m = _extract_metrics(old_dir)
    new_m = _extract_metrics(new_dir)

    fields = [
        ("current_price", "当前股价", "num"),
        ("target_price", "加权目标价", "num"),
        ("upside", "隐含涨跌幅", "pct"),
        ("revenue", "营收 (LTM)", "num"),
        ("normalized_ebit", "标准化 EBIT", "num"),
        ("normalized_net_income", "标准化净利润", "num"),
        ("wacc", "WACC", "pct"),
        ("assumed_avg_growth", "假设平均营收增速", "pct"),
        ("assumed_avg_ebit_margin", "假设平均 EBIT 利润率", "pct"),
        ("implied_revenue_cagr", "Reverse DCF 隐含增速", "pct"),
    ]

    rows: List[Dict[str, Any]] = []
    md_lines = [
        f"# Valuation Diff: {_safe_symbol(symbol)} ({old_m['date']} → {new_m['date']})",
        "",
        "| 指标 | 上期 ({}) | 本期 ({}) | 变化 |".format(old_m["date"], new_m["date"]),
        "| :--- | ---: | ---: | ---: |",
    ]

    def _fmt(val: Any, kind: str) -> str:
        if val is None:
            return "N/A"
        if kind == "pct":
            return f"{float(val)*100:.2f}%"
        return f"{float(val):,.2f}"

    for key, label, kind in fields:
        ov, nv = old_m.get(key), new_m.get(key)
        delta = None
        delta_str = "N/A"
        if ov is not None and nv is not None:
            delta = float(nv) - float(ov)
            if kind == "pct":
                delta_str = f"{delta*100:+.2f}pct"
            else:
                pct_chg = (delta / abs(float(ov)) * 100) if abs(float(ov)) > 1e-9 else 0.0
                delta_str = f"{delta:+,.2f} ({pct_chg:+.1f}%)"
        rows.append({"field": key, "label": label, "old": ov, "new": nv, "delta": delta})
        md_lines.append(f"| {label} | {_fmt(ov, kind)} | {_fmt(nv, kind)} | {delta_str} |")

    diff_obj = {
        "symbol": _safe_symbol(symbol),
        "old_date": old_m["date"],
        "new_date": new_m["date"],
        "old_qc": old_m["qc_status"],
        "new_qc": new_m["qc_status"],
        "changes": rows,
    }
    return diff_obj, "\n".join(md_lines) + "\n"
