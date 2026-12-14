#!/usr/bin/env python3
"""100+ A-share stress test & v1-vs-v2 comparison runner for Fundamental Forensics v2.0.

Runs:
1. Valuation v4's 99-company representative A-share universe (cross-joining Valuation v4 target/upside).
2. A positive-control distressed/ST/high-leverage validation cohort to verify recall.
3. Also computes legacy v1 scores (with the original L30/L52 bug) on the same financial signals
   so we quantify exact v1 -> v2 improvement in recall & combo-trigger activation.
"""

from __future__ import annotations

import csv
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Tuple

from equity_valuation_risk.forensics.adapters.financial_fetcher import ForensicsFinancialFetcher, assemble_forensics_input, normalize_cn_symbol
from equity_valuation_risk.forensics.engine.gate import build_forensics_gate
from equity_valuation_risk.forensics.engine.scoring import compute_fragility_score


# Distressed / high-leverage / ST positive-control validation cohort (live A-share codes)
DISTRESSED_COHORT: List[Tuple[str, str, str]] = [
    ("600606.SH", "绿地控股", "房地产-房地产开发"),
    ("600383.SH", "金地集团", "房地产-房地产开发"),
    ("600340.SH", "华夏幸福", "房地产-房地产开发"),
    ("002146.SZ", "荣盛发展", "房地产-房地产开发"),
    ("000656.SZ", "*ST金科", "房地产-房地产开发"),
    ("000882.SZ", "华联股份", "商业贸易-零售"),
    ("600221.SH", "海航控股", "交通运输-航空机场"),
    ("600115.SH", "中国东航", "交通运输-航空机场"),
    ("002024.SZ", "ST易购", "商业贸易-零售"),
    ("002506.SZ", "协鑫集成", "电力设备-光伏设备"),
    ("601012.SH", "隆基绿能", "电力设备-光伏设备"),
    ("002129.SZ", "TCL中环", "电力设备-光伏设备"),
]


def compute_legacy_v1_score(payload: Dict[str, Any]) -> Tuple[float, List[str]]:
    """Reproduce original v1 build_forensics_outputs.py logic (including L30/L52 bug) for A/B comparison."""
    s = payload.get("signals") or {}

    def _v1_pt(val: Any, higher: bool, low: float, high: float) -> float:
        if val is None or high <= low:  # Original v1 fatal bug!
            return 0.0
        v = float(val)
        raw = (v - low) / (high - low) if higher else (low - v) / (low - high)
        return max(0.0, min(100.0, raw * 100.0))

    pts = {
        "receivables_risk": _v1_pt(s.get("receivables_to_revenue_pct", 0.0), True, 15, 45),
        "ocf_ni_risk": _v1_pt(s.get("ocf_to_net_income", 1.0), False, 1.0, 0.4),  # Always 0.0 in v1!
        "inventory_risk": _v1_pt(s.get("inventory_growth_yoy_pct", 0.0), True, 10, 40),
        "goodwill_risk": _v1_pt(s.get("goodwill_to_equity_pct", 0.0), True, 20, 60),
        "pledge_risk": _v1_pt(s.get("equity_pledge_ratio_pct", 0.0), True, 5, 35),
        "insider_risk": _v1_pt(s.get("insider_net_sell_intensity", 0.0), True, 0.1, 0.8),
        "hype_gap_risk": _v1_pt(s.get("hype_fundamental_gap", 0.0), True, 20, 80),
        "st_risk": _v1_pt(s.get("st_delist_risk_score", 0.0), True, 15, 75),
    }
    triggers: List[str] = []
    bonus = 0.0
    if pts["receivables_risk"] >= 60 and pts["ocf_ni_risk"] >= 60 and pts["inventory_risk"] >= 50:
        triggers.append("working_capital_deterioration_combo")
        bonus += 8
    if pts["pledge_risk"] >= 60 and pts["insider_risk"] >= 55:
        triggers.append("governance_liquidity_combo")
        bonus += 7
    if pts["goodwill_risk"] >= 55 and pts["ocf_ni_risk"] >= 60:
        triggers.append("impairment_pressure_combo")
        bonus += 6
    if pts["hype_gap_risk"] >= 60 and pts["ocf_ni_risk"] >= 55:
        triggers.append("narrative_reality_combo")
        bonus += 6

    combo = max(0.0, min(100.0, sum(pts.values()) / 8.0 + bonus))
    fq = (pts["receivables_risk"] + pts["ocf_ni_risk"] + pts["inventory_risk"]) / 3.0
    gv = (pts["pledge_risk"] + pts["insider_risk"] + pts["st_risk"]) / 3.0
    bs = (pts["goodwill_risk"] + pts["ocf_ni_risk"]) / 2.0
    tr = pts["hype_gap_risk"] * 0.6 + pts["insider_risk"] * 0.4
    ng = pts["hype_gap_risk"]
    ex = pts["st_risk"]
    weighted = fq * 0.30 + gv * 0.25 + bs * 0.15 + tr * 0.10 + ng * 0.10 + ex * 0.10
    amp = max(0.0, combo - 50.0) * 0.15
    return round(max(0.0, min(100.0, weighted + amp)), 2), triggers


def load_valuation_v4_universe(csv_path: Path) -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    with csv_path.open("r", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            sym = str(r.get("symbol", "")).strip()
            if not sym:
                continue
            _, secucode, _ = normalize_cn_symbol(sym)
            rows.append({
                "symbol": secucode,
                "name": str(r.get("name", "")).strip(),
                "sector": str(r.get("sector", "")).strip(),
                "industry_name": str(r.get("industry_name", "")).strip(),
                "val_upside_pct": str(r.get("upside_pct", "")).strip(),
                "val_qc_status": str(r.get("qc_status", "")).strip(),
                "cohort": "valuation_v4_100",
            })
    return rows


def run_stress_test(
    val_csv: Path,
    out_dir: Path,
    cache_dir: Path,
    max_workers: int = 6,
) -> List[Dict[str, Any]]:
    universe = load_valuation_v4_universe(val_csv)
    seen = {r["symbol"] for r in universe}
    for sym, name, ind in DISTRESSED_COHORT:
        _, secucode, _ = normalize_cn_symbol(sym)
        if secucode not in seen:
            universe.append({
                "symbol": secucode,
                "name": name,
                "sector": "正例排雷校验池",
                "industry_name": ind,
                "val_upside_pct": "",
                "val_qc_status": "",
                "cohort": "distressed_validation",
            })
            seen.add(secucode)

    fetcher = ForensicsFinancialFetcher(cache_dir=cache_dir)
    results: List[Dict[str, Any]] = []
    t0 = time.time()

    def _process(item: Dict[str, str]) -> Dict[str, Any]:
        sym = item["symbol"]
        try:
            bundle = fetcher.fetch_bundle(sym, name_hint=item["name"], industry_hint=item["industry_name"])
            if not bundle.get("fs_rows"):
                return {**item, "status": "NO_DATA"}
            payload = assemble_forensics_input(bundle, as_of_date="2026-12-13")
            points, score_v2, details = compute_fragility_score(payload)
            gate_std = build_forensics_gate(payload, score_v2, details, preset="standard")
            gate_sc = build_forensics_gate(payload, score_v2, details, preset="strict_smallcap")
            score_v1, combos_v1 = compute_legacy_v1_score(payload)

            sig = payload["signals"]
            return {
                "symbol": gate_std["symbol"],
                "name": gate_std["name"],
                "cohort": item["cohort"],
                "sector": item["sector"],
                "industry_name": gate_std["industry_name"],
                "sector_profile": gate_std["sector_profile"],
                "report_period": gate_std["report_period"],
                "data_source": gate_std["data_source"],
                "status": "OK",
                "v1_score": score_v1,
                "v1_combos_n": len(combos_v1),
                "v2_score": score_v2,
                "v2_band": gate_std["band"],
                "gate_standard": gate_std["gate_action"],
                "gate_strict_smallcap": gate_sc["gate_action"],
                "haircut_pct": gate_std["valuation_haircut_pct"],
                "fq_score": details["subscores"].get("FQ"),
                "bs_score": details["subscores"].get("BS"),
                "ocf_ni_risk": points.get("ocf_ni_risk"),
                "cash_short_debt": sig.get("cash_to_short_debt"),
                "goodwill_eq_pct": sig.get("goodwill_to_equity_pct"),
                "other_rece_assets_pct": sig.get("other_receivables_to_assets_pct"),
                "debt_assets_pct": sig.get("debt_to_assets_pct"),
                "combo_triggers": "|".join(gate_std["combo_triggers"]),
                "combos_n": len(gate_std["combo_triggers"]),
                "top_drivers": "|".join(gate_std["top_drivers"]),
                "veto_reasons": " ; ".join(gate_std["veto_reasons"]),
                "confidence": gate_std["confidence"],
                "val_upside_pct": item["val_upside_pct"],
            }
        except Exception as exc:
            return {**item, "status": f"ERROR: {exc}"}

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [pool.submit(_process, it) for it in universe]
        for fut in as_completed(futs):
            results.append(fut.result())

    results.sort(key=lambda r: (0 if r["cohort"] == "valuation_v4_100" else 1, -(r.get("v2_score") or -1)))
    elapsed = round(time.time() - t0, 1)

    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "batch_110_forensics_v2_results.json"
    json_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")

    csv_path = out_dir / "batch_110_forensics_v2_summary.csv"
    fieldnames = [
        "symbol", "name", "cohort", "sector", "industry_name", "sector_profile",
        "report_period", "status", "v1_score", "v1_combos_n", "v2_score", "v2_band",
        "gate_standard", "gate_strict_smallcap", "haircut_pct", "fq_score", "bs_score",
        "ocf_ni_risk", "cash_short_debt", "goodwill_eq_pct", "other_rece_assets_pct",
        "debt_assets_pct", "combo_triggers", "top_drivers", "veto_reasons",
        "confidence", "val_upside_pct",
    ]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        for r in results:
            w.writerow(r)

    ok = [r for r in results if r.get("status") == "OK"]
    print(f"Done in {elapsed}s | OK={len(ok)}/{len(results)}")
    for cohort_name in ("valuation_v4_100", "distressed_validation"):
        sub = [r for r in ok if r["cohort"] == cohort_name]
        counts = {a: sum(1 for r in sub if r["gate_standard"] == a) for a in ("PASS", "WATCH", "REDUCE", "VETO")}
        sc_veto = sum(1 for r in sub if r["gate_strict_smallcap"] == "VETO")
        v1_combos = sum(r["v1_combos_n"] for r in sub)
        v2_combos = sum(r["combos_n"] for r in sub)
        print(f"  [{cohort_name}] N={len(sub)} | std={counts} | strict_smallcap_VETO={sc_veto} | v1_combos={v1_combos} -> v2_combos={v2_combos}")
    return results


if __name__ == "__main__":
    val_csv = Path("./inputs/batch_100_valuation_v4.csv")
    out_dir = Path("./outputs/forensics_benchmarks/intermediate/stress_110")
    cache_dir = Path("/tmp/ff_cache")
    run_stress_test(val_csv, out_dir, cache_dir, max_workers=6)
