#!/usr/bin/env python3
"""Build Fundamental Forensics v2.0 outputs from JSON input, live symbol, or batch list.

Outputs (single stock):
- forensics/red_flag_graph.json
- forensics/fragility_scorecard.json
- forensics/90d_monitor_plan.json
- forensics/forensics_gate.json

Outputs (batch mode):
- forensics/forensics_gate_batch.json
- forensics/blacklist.csv
- forensics/by_symbol/<CODE>/...
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from equity_valuation_risk.forensics.adapters.financial_fetcher import (
    ForensicsFinancialFetcher,
    assemble_forensics_input,
    compute_historical_trajectory,
    merge_risk_monitor_signals,
)
from equity_valuation_risk.forensics.engine.gate import build_forensics_gate
from equity_valuation_risk.forensics.engine.graph import (
    build_monitor_plan,
    build_red_flag_graph,
    build_scorecard,
)
from equity_valuation_risk.forensics.engine.peer_norm import apply_cross_sectional_peer_normalization
from equity_valuation_risk.forensics.engine.scoring import compute_fragility_score


def load_json(path: Path) -> Dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def dump_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")


def run_single_payload(
    payload: Dict[str, Any],
    output_dir: Path,
    preset: str = "standard",
) -> Dict[str, Any]:
    """Run forensics engine on a single structured payload and materialize all 4 JSON outputs."""
    _, score, details = compute_fragility_score(payload)

    graph = build_red_flag_graph(payload, score, details)
    scorecard = build_scorecard(payload, score, details)
    monitor_plan = build_monitor_plan(payload, score, details)
    gate = build_forensics_gate(payload, score, details, preset=preset)

    out_root = output_dir / "forensics"
    dump_json(out_root / "red_flag_graph.json", graph)
    dump_json(out_root / "fragility_scorecard.json", scorecard)
    dump_json(out_root / "90d_monitor_plan.json", monitor_plan)
    dump_json(out_root / "forensics_gate.json", gate)

    return {
        "red_flag_graph": graph,
        "fragility_scorecard": scorecard,
        "monitor_plan": monitor_plan,
        "forensics_gate": gate,
    }


def export_batch_artifacts(gates: List[Dict[str, Any]], output_dir: Path) -> None:
    out_root = output_dir / "forensics"
    dump_json(out_root / "forensics_gate_batch.json", gates)

    csv_path = out_root / "blacklist.csv"
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "symbol",
        "name",
        "sector_profile",
        "gate_action",
        "is_blacklisted",
        "fragility_score",
        "band",
        "valuation_haircut_pct",
        "combo_triggers",
        "veto_reasons",
        "top_drivers",
        "confidence",
        "report_period",
        "peer_group",
        "peer_risk_index",
        "peer_delta",
        "peer_adjusted_score",
        "peer_adjusted_gate",
    ]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for g in gates:
            w.writerow({
                "symbol": g.get("symbol", ""),
                "name": g.get("name", ""),
                "sector_profile": g.get("sector_profile", ""),
                "gate_action": g.get("gate_action", ""),
                "is_blacklisted": g.get("is_blacklisted", False),
                "fragility_score": g.get("fragility_score", 0.0),
                "band": g.get("band", ""),
                "valuation_haircut_pct": g.get("valuation_haircut_pct", 0.0),
                "combo_triggers": "|".join(g.get("combo_triggers") or []),
                "veto_reasons": " | ".join(g.get("veto_reasons") or []),
                "top_drivers": "|".join(g.get("top_drivers") or []),
                "confidence": g.get("confidence", 0.0),
                "report_period": g.get("report_period", ""),
                "peer_group": (g.get("peer_context") or {}).get("peer_group", ""),
                "peer_risk_index": (g.get("peer_context") or {}).get("peer_risk_index", ""),
                "peer_delta": (g.get("peer_context") or {}).get("peer_delta", ""),
                "peer_adjusted_score": g.get("peer_adjusted_score", ""),
                "peer_adjusted_gate": g.get("peer_adjusted_gate", ""),
            })


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Build Fundamental Forensics v2.0 JSON outputs & forensics_gate")
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--input", type=Path, help="Structured forensics input JSON path (legacy & v2 compatible)")
    src.add_argument("--symbol", type=str, help="Live A-share symbol (e.g. 000002.SZ or 600519)")
    src.add_argument("--symbols-file", type=Path, help="Text/CSV file of symbols for batch screening")

    parser.add_argument("--output-dir", required=True, type=Path, help="Output root directory")
    parser.add_argument("--risk-monitor-json", type=Path, default=None, help="Optional risk-monitor output JSON to merge")
    parser.add_argument("--preset", choices=["standard", "strict_smallcap"], default="standard", help="Gate preset")
    parser.add_argument("--cache-dir", type=Path, default=None, help="Optional disk cache dir for financial statements")
    parser.add_argument("--as-of-date", type=str, default=None, help="Override as_of_date (YYYY-MM-DD)")
    parser.add_argument("--trajectory", action="store_true", help="Also emit forensics/historical_trajectory.json (live symbol mode)")
    args = parser.parse_args(argv)

    rm_payload: Optional[Dict[str, Any]] = load_json(args.risk_monitor_json) if args.risk_monitor_json else None

    if args.input:
        payload = load_json(args.input)
        if rm_payload:
            payload = merge_risk_monitor_signals(payload, rm_payload)
        res = run_single_payload(payload, args.output_dir, preset=args.preset)
        g = res["forensics_gate"]
        print(
            f"[OK] {g['symbol']} | profile={g['sector_profile']} | score={g['fragility_score']} ({g['band']}) "
            f"| gate={g['gate_action']} | haircut={g['valuation_haircut_pct']}% | combos={g['combo_triggers']}"
        )
        return 0

    fetcher = ForensicsFinancialFetcher(cache_dir=args.cache_dir)

    if args.symbol:
        bundle = fetcher.fetch_bundle(args.symbol)
        payload = assemble_forensics_input(bundle, as_of_date=args.as_of_date, risk_monitor_payload=rm_payload)
        res = run_single_payload(payload, args.output_dir, preset=args.preset)
        if args.trajectory:
            traj = compute_historical_trajectory(bundle, blind_name=False, preset=args.preset)
            dump_json(args.output_dir / "forensics" / "historical_trajectory.json", traj)
        g = res["forensics_gate"]
        print(
            f"[OK] {g['symbol']} {g['name']} | {g['report_period']} | profile={g['sector_profile']} "
            f"| score={g['fragility_score']} ({g['band']}) | gate={g['gate_action']} | combos={g['combo_triggers']}"
        )
        return 0

    # Batch mode
    symbols: List[str] = []
    text = args.symbols_file.read_text(encoding="utf-8-sig")
    for line in text.splitlines():
        token = line.strip().split(",")[0].strip()
        if not token or token.lower() == "symbol" or token.startswith("#"):
            continue
        symbols.append(token)

    gates: List[Dict[str, Any]] = []
    for sym in symbols:
        try:
            bundle = fetcher.fetch_bundle(sym)
            payload = assemble_forensics_input(bundle, as_of_date=args.as_of_date)
            sub_dir = args.output_dir / "forensics" / "by_symbol" / bundle["code"]
            res = run_single_payload(payload, sub_dir, preset=args.preset)
            g = dict(res["forensics_gate"])
            g["signals"] = payload.get("signals") or {}
            g["point_scores"] = res["fragility_scorecard"].get("point_scores") or {}
            gates.append(g)
        except Exception as exc:
            print(f"[WARN] Failed {sym}: {exc}", file=sys.stderr)

    if len(gates) >= 5:
        apply_cross_sectional_peer_normalization(gates, preset=args.preset)
        for g in gates:
            g.pop("signals", None)
            g.pop("point_scores", None)
    export_batch_artifacts(gates, args.output_dir)
    veto_n = sum(1 for g in gates if g["gate_action"] == "VETO")
    print(f"[BATCH OK] Processed {len(gates)}/{len(symbols)} symbols | VETO={veto_n}")

    return 0


if __name__ == "__main__":
    main()
