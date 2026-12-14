#!/usr/bin/env python3
"""
Unified Valuation Plugin CLI.

Commands:
  fetch   Fetch live financial & market data (Lixinger primary, AkShare fallback) and build input.json
  run     Run full valuation (DCF, Comps, Industry Model, Reverse DCF, Sensitivity Matrices, Charts, QC)
  batch   Run valuation across a CSV/JSON candidate pool and output a ranked margin-of-safety table
  diff    Compare two archived valuation snapshots for a symbol to track assumption vs actual drift
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from equity_valuation_risk.valuation.adapters.data_builder import DataBuilder
from equity_valuation_risk.valuation.core.engine import load_input, run_valuation
from equity_valuation_risk.valuation.reporting.batch_runner import load_batch_targets, run_batch
from equity_valuation_risk.valuation.reporting.snapshot import diff_snapshots


def cmd_fetch(args: argparse.Namespace) -> None:
    builder = DataBuilder(lixinger_token=args.token)
    payload = builder.fetch_and_build(args.symbol, market=args.market, lookback_years=args.years, auto_peers=not args.no_auto_peers)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote valuation input JSON: {out_path}")
    print(f"Company: {payload['meta']['company']} | Basis: {payload['basis']} | Price: {payload['market']['current_price']}")


def cmd_run(args: argparse.Namespace) -> None:
    if args.input:
        data = load_input(Path(args.input))
    elif args.symbol:
        builder = DataBuilder(lixinger_token=args.token)
        data = builder.fetch_and_build(args.symbol, market=args.market, auto_peers=not args.no_auto_peers)
    else:
        raise SystemExit("Provide either --input <json> or --symbol <ticker>.")

    outdir = Path(args.outdir)
    archive_root = Path(args.archive_cases) if args.archive_cases else None
    summary, _ = run_valuation(
        data,
        outdir=outdir,
        generate_charts=not args.no_charts,
        archive_cases_root=archive_root,
    )
    mkt = summary.get("market_outputs") or summary.get("market") or {}
    rev = summary.get("reverse_dcf", {}) or {}
    upside = mkt.get("upside")
    if upside is None:
        upside = mkt.get("upside_diluted") if mkt.get("upside_diluted") is not None else mkt.get("upside_downside")

    print(f"Company:      {summary['meta'].get('company', 'N/A')}")
    print(f"QC Status:    {summary['qc_status']}")
    print(f"Current Px:   {mkt.get('current_price')}")
    print(f"Target Px:    {round(mkt['target_price'], 2) if mkt.get('target_price') is not None else None}")
    if upside is not None:
        print(f"Upside:       {upside*100:+.2f}%")
    if rev.get("implied_revenue_cagr") is not None:
        print(f"Reverse DCF:  Implied CAGR = {rev['implied_revenue_cagr']*100:.2f}% (Base: {rev['base_avg_revenue_growth']*100:.2f}%)")
    comps_items = (summary.get("comps") or {}).get("items") or []
    hist_anchor = summary.get("historical_anchor") or {}
    if comps_items:
        print(f"Comps:        {len(comps_items)} multiples active ({', '.join(it['multiple'].upper() for it in comps_items)})")
    if hist_anchor.get("composite_price_range"):
        hr = hist_anchor["composite_price_range"]
        print(f"Hist 5Y Band: P25={hr.get('low_p25')} | P50={hr.get('mid_p50')} | P75={hr.get('high_p75')} (AvgPct={hist_anchor.get('avg_percentile')}%, {hist_anchor.get('regime')})")
    print(f"Outputs dir:  {outdir.resolve()}")


def cmd_batch(args: argparse.Namespace) -> None:
    targets = load_batch_targets(Path(args.targets))
    builder = DataBuilder(lixinger_token=args.token)
    res = run_batch(
        targets=targets,
        outdir=Path(args.outdir),
        run_valuation_fn=run_valuation,
        fetch_input_fn=lambda sym, mkt: builder.fetch_and_build(sym, market=mkt),
        generate_charts=args.charts,
    )
    print(f"Batch complete: {len(res['rows'])} targets processed.")
    print(f"Summary CSV: {res['csv_path']}")
    print(f"Summary MD:  {res['md_path']}")


def cmd_diff(args: argparse.Namespace) -> None:
    diff_obj, md = diff_snapshots(
        symbol=args.symbol,
        cases_root=Path(args.cases_root),
        old_date=args.old_date,
        new_date=args.new_date,
    )
    print(md)
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(md, encoding="utf-8")
        out_p.with_suffix(".json").write_text(json.dumps(diff_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"Saved diff to {out_p}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Valuation Engine CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_fetch = sub.add_parser("fetch", help="Fetch live data and build input.json")
    p_fetch.add_argument("symbol", help="Ticker symbol (e.g. 600519, 00700)")
    p_fetch.add_argument("--market", default="CN", choices=["CN", "HK", "US"])
    p_fetch.add_argument("--years", type=int, default=5, help="Historical lookback years")
    p_fetch.add_argument("--token", default=None, help="Optional LIXINGER_TOKEN override")
    p_fetch.add_argument("--out", required=True, help="Output input JSON path")
    p_fetch.add_argument("--no-auto-peers", action="store_true", help="Disable automatic sub-industry peer fetching")
    p_fetch.set_defaults(func=cmd_fetch)

    p_run = sub.add_parser("run", help="Run full valuation from input JSON or live symbol")
    p_run.add_argument("--input", default=None, help="Path to valuation input JSON")
    p_run.add_argument("--symbol", default=None, help="Optional live ticker (auto-fetch then run)")
    p_run.add_argument("--market", default="CN", choices=["CN", "HK", "US"])
    p_run.add_argument("--token", default=None, help="Optional LIXINGER_TOKEN override")
    p_run.add_argument("--outdir", default="valuation_out", help="Output directory")
    p_run.add_argument("--no-charts", action="store_true", help="Disable PNG chart generation")
    p_run.add_argument("--no-auto-peers", action="store_true", help="Disable automatic sub-industry peer fetching")
    p_run.add_argument("--archive-cases", default=None, help="Archive snapshot into cases/<symbol>/<date>/")
    p_run.set_defaults(func=cmd_run)

    p_batch = sub.add_parser("batch", help="Batch valuation across a CSV/JSON candidate pool")
    p_batch.add_argument("--targets", required=True, help="Path to targets CSV or JSON")
    p_batch.add_argument("--outdir", default="batch_out", help="Output directory")
    p_batch.add_argument("--token", default=None, help="Optional LIXINGER_TOKEN override")
    p_batch.add_argument("--charts", action="store_true", help="Generate charts for every target")
    p_batch.set_defaults(func=cmd_batch)

    p_diff = sub.add_parser("diff", help="Compare two archived valuation snapshots")
    p_diff.add_argument("symbol", help="Symbol folder name under cases-root")
    p_diff.add_argument("--cases-root", default="cases", help="Root directory of archived cases")
    p_diff.add_argument("--old-date", default=None, help="Older snapshot date (default: second newest)")
    p_diff.add_argument("--new-date", default=None, help="Newer snapshot date (default: newest)")
    p_diff.add_argument("--out", default=None, help="Optional path to save diff Markdown/JSON")
    p_diff.set_defaults(func=cmd_diff)

    args = parser.parse_args(argv)
    args.func(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
