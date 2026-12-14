"""Run 711-stock (211 existing + 500 new mid/small/STAR/ChiNext/ST) live v2.4 stress test
and execute a comprehensive red-team diagnostic audit to expose any remaining edge cases.
"""

from __future__ import annotations

import csv
import json
import os
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from equity_valuation_risk.forensics.adapters.financial_fetcher import ForensicsFinancialFetcher, assemble_forensics_input
from equity_valuation_risk.forensics.engine import (
    apply_cross_sectional_peer_normalization,
    build_forensics_gate,
    canonical_peer_group,
    compute_fragility_score,
)


def main() -> None:
    t0 = time.time()
    out_dir = Path("./outputs/forensics_benchmarks/output")
    inter_dir = Path("./outputs/forensics_benchmarks/intermediate")

    v24_csv = out_dir / "batch_211_v24_peer_forensics.csv"
    existing_rows = list(csv.DictReader(v24_csv.open(encoding="utf-8-sig")))
    new_500 = json.loads((inter_dir / "universe_500_new.json").read_text(encoding="utf-8"))

    tasks = []
    for r in existing_rows:
        tasks.append({
            "symbol": r["symbol"],
            "name": r["name"],
            "cohort": r["cohort"],
            "tier": "Prior_211",
            "sw_ind": "",
        })
    for c in new_500:
        tasks.append({
            "symbol": c["symbol"],
            "name": c["name"],
            "cohort": f"new_500_{c['tier']}",
            "tier": c["tier"],
            "sw_ind": c.get("industry", ""),
        })

    print(f"Total tasks queued: {len(tasks)} (211 prior + 500 new)")
    fetcher = ForensicsFinancialFetcher(cache_dir="/tmp/ff_v24_cache", timeout=12, retries=3)

    def eval_one(item):
        sym = item["symbol"]
        bundle = fetcher.fetch_bundle(sym, name_hint=item["name"], industry_hint=item["sw_ind"])
        # If EastMoney company survey returned empty industry, fallback to Shenwan industry from RPT_LICO_FN_CPD
        if not bundle.get("industry_name") and item["sw_ind"]:
            bundle["industry_name"] = item["sw_ind"]
        inp = assemble_forensics_input(bundle, blind_name=False)
        pts, sc, det = compute_fragility_score(inp)
        gate = build_forensics_gate(inp, sc, det)
        raw_pg = canonical_peer_group(inp["industry_name"], det["sector_profile"])
        return {
            "symbol": sym,
            "name": inp["name"],
            "cohort": item["cohort"],
            "tier": item["tier"],
            "sw_ind": item["sw_ind"],
            "industry_name": inp["industry_name"],
            "raw_peer_group": raw_pg,
            "sector_profile": det["sector_profile"],
            "report_period": inp["report_period"],
            "signals": inp["signals"],
            "point_scores": pts,
            "fragility_score": sc,
            "gate_action": gate["gate_action"],
            "is_blacklisted": gate["is_blacklisted"],
            "combo_triggers": det["combo_triggers"],
            "fq_score": det["subscores"].get("FQ"),
            "bs_score": det["subscores"].get("BS"),
            "delta_1y": (inp.get("trend") or {}).get("delta_1y"),
            "fragility_trend": (inp.get("trend") or {}).get("fragility_trend"),
            "top_drivers": [k for k, v in sorted(pts.items(), key=lambda kv: -kv[1])[:3] if v > 0],
            "veto_reasons": gate.get("veto_reasons") or [],
            "missing_ratio": det.get("missing_ratio"),
        }

    results = []
    errors = []
    done = 0
    with ThreadPoolExecutor(max_workers=12) as ex:
        futs = {ex.submit(eval_one, it): it for it in tasks}
        for f in as_completed(futs):
            it = futs[f]
            done += 1
            try:
                results.append(f.result())
            except Exception as e:
                errors.append((it["symbol"], it["name"], str(e)))
            if done % 100 == 0 or done == len(tasks):
                print(f"  Progress: {done}/{len(tasks)} ({len(errors)} errors) [{time.time()-t0:.1f}s]", flush=True)

    print(f"\nCompleted: {len(results)}/{len(tasks)} OK, errors={len(errors)} in {time.time()-t0:.1f}s")
    if errors:
        print("Sample errors:", errors[:10])

    apply_cross_sectional_peer_normalization(results, min_peers=5, preset="standard")
    results.sort(key=lambda x: (-x["peer_adjusted_score"], x["symbol"]))

    # Save full 711 CSV
    cols = [
        "symbol", "name", "cohort", "tier", "industry_name", "peer_group", "peer_count",
        "sector_profile", "report_period", "fragility_score", "gate_action",
        "peer_rank_cleanest", "peer_risk_index", "peer_delta", "peer_adjusted_score",
        "peer_adjusted_band", "peer_adjusted_gate", "gate_changed", "fq_score", "bs_score",
        "delta_1y", "fragility_trend", "combo_triggers", "top_drivers", "veto_reasons",
        "missing_ratio",
    ]
    out_csv = out_dir / "batch_711_v24_peer_forensics.csv"
    with out_csv.open("w", encoding="utf-8-sig", newline="") as fp:
        w = csv.DictWriter(fp, fieldnames=cols)
        w.writeheader()
        for it in results:
            pc = it["peer_context"]
            w.writerow({
                "symbol": it["symbol"],
                "name": it["name"],
                "cohort": it["cohort"],
                "tier": it["tier"],
                "industry_name": it["industry_name"],
                "peer_group": pc["peer_group"],
                "peer_count": pc["peer_count"],
                "sector_profile": it["sector_profile"],
                "report_period": it["report_period"],
                "fragility_score": it["fragility_score"],
                "gate_action": it["gate_action"],
                "peer_rank_cleanest": pc["peer_rank_cleanest"],
                "peer_risk_index": pc["peer_risk_index"],
                "peer_delta": pc["peer_delta"],
                "peer_adjusted_score": it["peer_adjusted_score"],
                "peer_adjusted_band": it["peer_adjusted_band"],
                "peer_adjusted_gate": it["peer_adjusted_gate"],
                "gate_changed": it["gate_action"] != it["peer_adjusted_gate"],
                "fq_score": it["fq_score"],
                "bs_score": it["bs_score"],
                "delta_1y": it["delta_1y"],
                "fragility_trend": it["fragility_trend"],
                "combo_triggers": "|".join(it["combo_triggers"]),
                "top_drivers": "|".join(it["top_drivers"]),
                "veto_reasons": "|".join(it["veto_reasons"]),
                "missing_ratio": it["missing_ratio"],
            })

    # Save raw JSON for instant offline red-team analysis
    (inter_dir / "batch_711_v24_full.json").write_text(
        json.dumps(results, ensure_ascii=False), encoding="utf-8"
    )

    # ==================== RED-TEAM DIAGNOSTIC REPORT ====================
    print("\n" + "=" * 100)
    print("RED-TEAM DIAGNOSTIC AUDIT ON 711 A-SHARES (v2.4)")
    print("=" * 100)

    print("\n1. OVERALL GATE DISTRIBUTION (711 stocks):")
    print("  Absolute Gate     :", dict(Counter(r["gate_action"] for r in results)))
    print("  Peer-Adjusted Gate:", dict(Counter(r["peer_adjusted_gate"] for r in results)))

    print("\n2. GATE DISTRIBUTION BY TIER (Cap / Board / ST):")
    by_tier = defaultdict(list)
    for r in results:
        by_tier[r["tier"]].append(r)
    for t in ["Prior_211", "Main_Large", "Main_Mid", "Main_Small", "Main_Micro", "ChiNext_300", "STAR_688", "ST_distressed"]:
        grp = by_tier.get(t, [])
        c = Counter(r["peer_adjusted_gate"] for r in grp)
        print(f"  {t:<15} N={len(grp):3d} | PASS={c['PASS']:3d} ({c['PASS']/max(len(grp),1)*100:4.1f}%) | WATCH={c['WATCH']:3d} | REDUCE={c['REDUCE']:3d} | VETO={c['VETO']:3d}")

    print("\n3. INDUSTRY MAPPING & FALLBACK AUDIT:")
    by_pg = defaultdict(list)
    for r in results:
        by_pg[r["peer_context"]["peer_group"]].append(r)
    for pg, grp in sorted(by_pg.items(), key=lambda x: -len(x[1])):
        grp_s = sorted(grp, key=lambda x: x["peer_adjusted_score"])
        c, k = grp_s[0], grp_s[-1]
        rv = sum(1 for x in grp if x["peer_adjusted_gate"] in ("REDUCE", "VETO"))
        print(f"  [{pg:<12}] N={len(grp):3d} | Cleanest: {c['name']}({c['peer_adjusted_score']}) | Riskiest: {k['name']}({k['peer_adjusted_score']} {k['peer_adjusted_gate']}) | R+V={rv}")

    # Unmapped industries landing in 综合制造与服务 or PROFILE:*
    unmapped = Counter(
        r["industry_name"] for r in results
        if r["raw_peer_group"] == "综合制造与服务" or r["peer_context"]["peer_fallback_used"]
    )
    print(f"\n  Unmapped / Fallback industries ({sum(unmapped.values())} stocks):")
    for ind, cnt in unmapped.most_common(25):
        print(f"    {cnt:3d}x {ind}")

    print("\n4. POTENTIAL FALSE-POSITIVE AUDIT — Non-ST VETO/REDUCE WITH HIGH CASH (cash/SD >= 2.5 & debt < 45%):")
    cash_rich_flagged = []
    for r in results:
        s = r["signals"]
        csd = s.get("cash_to_short_debt")
        debt = s.get("debt_to_assets_pct")
        if (
            r["tier"] != "ST_distressed"
            and r["peer_adjusted_gate"] in ("VETO", "REDUCE")
            and csd is not None and csd >= 2.5
            and debt is not None and debt < 45.0
        ):
            cash_rich_flagged.append(r)
    print(f"  Found {len(cash_rich_flagged)} cash-rich low-debt non-ST stocks flagged REDUCE/VETO:")
    for r in cash_rich_flagged[:20]:
        s = r["signals"]
        print(f"    {r['symbol']} {r['name']:<6} [{r['tier']}/{r['peer_context']['peer_group']}] score={r['peer_adjusted_score']}({r['peer_adjusted_gate']}) | RevYoY={s.get('revenue_growth_yoy_pct')} NI={s.get('net_income_ltm')} OCF={s.get('ocf_ltm')} Cash/SD={s.get('cash_to_short_debt')} Debt={s.get('debt_to_assets_pct')}% | combos={r['combo_triggers']} | top={r['top_drivers']}")

    print("\n5. POTENTIAL FALSE-NEGATIVE AUDIT — ST_distressed NOT VETO:")
    st_not_veto = [r for r in results if r["tier"] == "ST_distressed" and r["peer_adjusted_gate"] != "VETO"]
    print(f"  Found {len(st_not_veto)} ST_distressed stocks not VETO:")
    for r in st_not_veto[:10]:
        print(f"    {r['symbol']} {r['name']} score={r['peer_adjusted_score']} ({r['peer_adjusted_gate']}) st_risk={r['signals'].get('st_delist_risk_score')}")

    print("\n6. NON-ST VETO LIST (Check every single non-ST VETO across 711 stocks!):")
    non_st_vetos = [r for r in results if r["tier"] != "ST_distressed" and "ST" not in r["name"].upper() and r["peer_adjusted_gate"] == "VETO"]
    print(f"  Total Non-ST VETOs: {len(non_st_vetos)} / {len(results)-30}")
    for r in non_st_vetos:
        s = r["signals"]
        print(f"    {r['symbol']} {r['name']:<6} [{r['tier']}/{r['peer_context']['peer_group']}] abs={r['fragility_score']} adj={r['peer_adjusted_score']} | Cash/SD={s.get('cash_to_short_debt')} Debt={s.get('debt_to_assets_pct')}% GW/Eq={s.get('goodwill_to_equity_pct')}% OCF/NI={s.get('ocf_to_net_income')} | combos={r['combo_triggers']} | top={r['top_drivers']}")

    print("\n7. MISSING DATA / ZERO-SCORE ANOMALY CHECK:")
    high_miss = [r for r in results if (r.get("missing_ratio") or 0) >= 0.35]
    print(f"  Stocks with missing_ratio >= 0.35: {len(high_miss)}")
    for r in high_miss[:10]:
        print(f"    {r['symbol']} {r['name']} missing_ratio={r['missing_ratio']} prof={r['sector_profile']} score={r['fragility_score']}")


if __name__ == "__main__":
    main()
