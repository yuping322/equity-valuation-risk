#!/usr/bin/env python3
"""
Batch valuation runner for screening candidate pools (CSV/JSON list of tickers or input JSON paths).
Produces a ranked CSV + Markdown summary table sorted by margin of safety / upside.
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional


def _extract_upside(market_out: Dict[str, Any]) -> Optional[float]:
    from equity_valuation_risk.common.numerics import finite_float

    for key in ("upside", "upside_diluted", "upside_downside"):
        val = finite_float(market_out.get(key))
        if val is not None:
            return val
    return None


def load_batch_targets(source_path: Path) -> List[Dict[str, Any]]:
    """
    Load batch targets from either:
    - A CSV file (columns: symbol/code/ticker, optional market, optional input_path)
    - A JSON file (list of ticker strings or list of dicts with symbol/market/input_path)
    """
    if source_path.suffix.lower() == ".json":
        raw = json.loads(source_path.read_text(encoding="utf-8"))
        targets: List[Dict[str, Any]] = []
        for item in raw:
            if isinstance(item, str):
                targets.append({"symbol": item, "market": "CN"})
            elif isinstance(item, dict):
                sym = item.get("symbol") or item.get("code") or item.get("ticker") or item.get("stockCode")
                targets.append({
                    "symbol": str(sym) if sym else "",
                    "market": item.get("market", "CN"),
                    "input_path": item.get("input_path"),
                })
        return [t for t in targets if t["symbol"] or t.get("input_path")]

    targets = []
    with source_path.open("r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            sym = (
                row.get("symbol")
                or row.get("code")
                or row.get("ticker")
                or row.get("stockCode")
                or row.get("代码")
                or row.get("股票代码")
            )
            inp = row.get("input_path")
            if sym or inp:
                targets.append({
                    "symbol": str(sym).strip() if sym else "",
                    "market": (row.get("market") or "CN").strip().upper(),
                    "input_path": inp.strip() if inp else None,
                })
    return targets


def run_batch(
    targets: List[Dict[str, Any]],
    outdir: Path,
    run_valuation_fn: Callable,
    fetch_input_fn: Optional[Callable] = None,
    generate_charts: bool = False,
) -> Dict[str, Any]:
    """Run valuation across a list of targets and output ranked CSV + Markdown summary."""
    outdir.mkdir(parents=True, exist_ok=True)
    rows: List[Dict[str, Any]] = []

    seen_dirs: dict[str, int] = {}
    for item in targets:
        sym = item.get("symbol") or "UNKNOWN"
        mkt = item.get("market", "CN")
        inp_path = item.get("input_path")
        base_name = sym.replace("/", "_")
        seen_dirs[base_name] = seen_dirs.get(base_name, 0) + 1
        dir_name = base_name if seen_dirs[base_name] == 1 else f"{base_name}_{seen_dirs[base_name]}"
        item_dir = outdir / dir_name
        try:
            if inp_path:
                data = json.loads(Path(inp_path).read_text(encoding="utf-8"))
            elif fetch_input_fn is not None:
                data = fetch_input_fn(sym, mkt)
            else:
                raise ValueError(f"No input_path and no fetch_input_fn available for {sym}")

            summary, _ = run_valuation_fn(data, outdir=item_dir, generate_charts=generate_charts)
            meta = summary.get("meta", {})
            market_out = summary.get("market_outputs") or summary.get("market") or {}
            rev_dcf = summary.get("reverse_dcf", {}) or {}
            hist = summary.get("historical_anchor", {}) or {}
            upside = _extract_upside(market_out)
            from equity_valuation_risk.common.numerics import first_finite

            target_px = first_finite(
                market_out.get("target_price"),
                market_out.get("target_price_diluted"),
                market_out.get("target_price_basic"),
            )

            rows.append({
                "symbol": sym,
                "company": meta.get("company", sym),
                "market": meta.get("listing_market", mkt),
                "current_price": market_out.get("current_price"),
                "target_price": round(float(target_px), 2) if target_px is not None else None,
                "upside_pct": round(upside * 100, 2) if upside is not None else None,
                "implied_cagr_pct": round(rev_dcf["implied_revenue_cagr"] * 100, 2) if rev_dcf.get("implied_revenue_cagr") is not None else None,
                "growth_gap_pct": round(rev_dcf["growth_gap_vs_base"] * 100, 2) if rev_dcf.get("growth_gap_vs_base") is not None else None,
                "hist_percentile": hist.get("avg_percentile"),
                "qc_status": summary.get("qc_status", "UNKNOWN"),
                "error": "",
            })
        except Exception as exc:
            rows.append({
                "symbol": sym,
                "company": sym,
                "market": mkt,
                "current_price": None,
                "target_price": None,
                "upside_pct": None,
                "implied_cagr_pct": None,
                "growth_gap_pct": None,
                "hist_percentile": None,
                "qc_status": "ERROR",
                "error": str(exc),
            })

    qc_rank = {"PASS": 0, "PASS_WITH_ISSUES": 1, "FAIL": 2, "ERROR": 3}
    from equity_valuation_risk.common.numerics import finite_float as _ff_up

    rows.sort(
        key=lambda r: (
            qc_rank.get(r["qc_status"], 9),
            -(_ff_up(r["upside_pct"]) if _ff_up(r["upside_pct"]) is not None else -9999.0),  # type: ignore[operator]
        )
    )

    csv_path = outdir / "batch_valuation_summary.csv"
    fieldnames = [
        "symbol", "company", "market", "current_price", "target_price",
        "upside_pct", "implied_cagr_pct", "growth_gap_pct", "hist_percentile",
        "qc_status", "error",
    ]
    from equity_valuation_risk.common.numerics import atomic_write_text

    csv_buf = io.StringIO()
    writer = csv.DictWriter(csv_buf, fieldnames=fieldnames)
    writer.writeheader()
    writer.writerows(rows)
    atomic_write_text(csv_path, csv_buf.getvalue(), encoding="utf-8-sig")

    md_lines = [
        "# Batch Valuation Screening Summary",
        "",
        f"- Total Targets: {len(rows)}",
        f"- Succeeded (PASS / PASS_WITH_ISSUES): {sum(1 for r in rows if r['qc_status'] in ('PASS', 'PASS_WITH_ISSUES'))}",
        "",
        "| 代码 | 公司 | 现价 | 目标价 | 隐含空间 | Reverse DCF 增速 | 增速差 | 历史分位 | QC |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
    ]
    for r in rows:
        cp = f"{r['current_price']:.2f}" if r["current_price"] is not None else "N/A"
        tp = f"{r['target_price']:.2f}" if r["target_price"] is not None else "N/A"
        up = f"{r['upside_pct']:+.1f}%" if r["upside_pct"] is not None else "N/A"
        ic = f"{r['implied_cagr_pct']:.1f}%" if r["implied_cagr_pct"] is not None else "N/A"
        gg = f"{r['growth_gap_pct']:+.1f}pct" if r["growth_gap_pct"] is not None else "N/A"
        hp = f"P{r['hist_percentile']:.0f}" if r["hist_percentile"] is not None else "N/A"
        md_lines.append(f"| {r['symbol']} | {r['company']} | {cp} | {tp} | {up} | {ic} | {gg} | {hp} | {r['qc_status']} |")

    md_path = outdir / "batch_valuation_summary.md"
    atomic_write_text(md_path, "\n".join(md_lines) + "\n", encoding="utf-8")

    return {"rows": rows, "csv_path": str(csv_path), "md_path": str(md_path)}
