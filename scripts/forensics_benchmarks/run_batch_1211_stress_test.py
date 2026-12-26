"""Expand benchmark by +500 brand-new zero-overlap A-shares -> 1,211 stocks (~25% of SH/SZ market)
and run full v2.6 evaluation + red-team audit.
"""

from __future__ import annotations

import csv
import json
import os
import random
import time
import zipfile
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests

from equity_valuation_risk.forensics.adapters.financial_fetcher import ForensicsFinancialFetcher, assemble_forensics_input
from equity_valuation_risk.forensics.engine import (
    apply_cross_sectional_peer_normalization,
    build_forensics_gate,
    canonical_peer_group,
    compute_fragility_score,
)

UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
DC_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"


def sample_next_500(existing_codes: set[str]) -> list[dict]:
    sess = requests.Session()
    sess.headers.update({"User-Agent": UA})
    all_rows = []
    for page in range(1, 13):
        params = {
            "reportName": "RPT_LICO_FN_CPD",
            "columns": "SECURITY_CODE,SECURITY_NAME_ABBR,TRADE_MARKET,PUBLISHNAME,TOTAL_OPERATE_INCOME,PARENT_NETPROFIT,REPORTDATE",
            "filter": "(REPORTDATE='2026-09-30')",
            "pageNumber": page,
            "pageSize": 500,
            "sortColumns": "TOTAL_OPERATE_INCOME",
            "sortTypes": "-1",
            "source": "WEB",
            "client": "WEB",
        }
        resp = sess.get(DC_URL, params=params, timeout=15)
        data = (resp.json().get("result") or {}).get("data") or []
        if not data:
            break
        all_rows.extend(data)
        if len(data) < 500:
            break

    candidates = []
    seen = set()
    for row in all_rows:
        code = str(row.get("SECURITY_CODE") or "").strip()
        name = str(row.get("SECURITY_NAME_ABBR") or "").strip()
        ind = str(row.get("PUBLISHNAME") or "").strip()
        rev = row.get("TOTAL_OPERATE_INCOME")
        if len(code) != 6 or not code.isdigit() or code in existing_codes or code in seen:
            continue
        if code.startswith(("60", "68")):
            secucode = f"{code}.SH"
        elif code.startswith(("00", "30")):
            secucode = f"{code}.SZ"
        else:
            continue
        seen.add(code)
        rev_b = (float(rev) / 1e8) if rev is not None else 0.0
        is_st = ("ST" in name.upper()) or ("退" in name)
        if is_st:
            tier = "ST_distressed"
        elif code.startswith("688"):
            tier = "STAR_688"
        elif code.startswith(("300", "301")):
            tier = "ChiNext_300"
        elif rev_b >= 150.0:
            tier = "Main_Large"
        elif rev_b >= 30.0:
            tier = "Main_Mid"
        elif rev_b >= 8.0:
            tier = "Main_Small"
        else:
            tier = "Main_Micro"
        candidates.append({
            "symbol": secucode,
            "name": name,
            "sw_ind": ind,
            "tier": tier,
            "cohort": f"batch3_500_{tier}",
        })

    rng = random.Random(20261215)
    quotas = {
        "ST_distressed": 30,
        "STAR_688": 85,
        "ChiNext_300": 115,
        "Main_Large": 45,
        "Main_Mid": 90,
        "Main_Small": 85,
        "Main_Micro": 50,
    }
    by_tier = defaultdict(list)
    for c in candidates:
        by_tier[c["tier"]].append(c)

    selected = []
    for tier, q in quotas.items():
        by_ind = defaultdict(list)
        for c in by_tier[tier]:
            by_ind[c["sw_ind"] or "其他"].append(c)
        for lst in by_ind.values():
            rng.shuffle(lst)
        keys = sorted(by_ind.keys())
        rng.shuffle(keys)
        picked = []
        while len(picked) < q:
            added = False
            for k in keys:
                if by_ind[k] and len(picked) < q:
                    picked.append(by_ind[k].pop())
                    added = True
            if not added:
                break
        selected.extend(picked)
    return selected


def main() -> None:
    t0 = time.time()
    out_dir = Path("./outputs/forensics_benchmarks/output")
    inter_dir = Path("./outputs/forensics_benchmarks/intermediate")

    prev_711 = json.loads((inter_dir / "batch_711_v24_full.json").read_text(encoding="utf-8"))
    existing_codes = {r["symbol"].split(".")[0] for r in prev_711}

    next_500 = sample_next_500(existing_codes)
    print(f"Sampled {len(next_500)} brand-new zero-overlap A-shares (total={len(prev_711)+len(next_500)})")

    tasks = []
    for r in prev_711:
        tasks.append({
            "symbol": r["symbol"],
            "name": r["name"],
            "cohort": r["cohort"],
            "tier": r["tier"],
            "sw_ind": r.get("sw_ind", ""),
        })
    tasks.extend(next_500)

    fetcher = ForensicsFinancialFetcher(cache_dir="/tmp/ff_v24_cache", timeout=12, retries=3)

    def eval_one(item):
        sym = item["symbol"]
        bundle = fetcher.fetch_bundle(sym, name_hint=item["name"], industry_hint=item["sw_ind"])
        if not bundle.get("industry_name") and item["sw_ind"]:
            bundle["industry_name"] = item["sw_ind"]
        inp = assemble_forensics_input(bundle, blind_name=False)
        pts, sc, det = compute_fragility_score(inp)
        gate = build_forensics_gate(inp, sc, det)
        return {
            "symbol": sym,
            "name": inp["name"],
            "cohort": item["cohort"],
            "tier": item["tier"],
            "sw_ind": item["sw_ind"],
            "industry_name": inp["industry_name"],
            "raw_peer_group": canonical_peer_group(inp["industry_name"], det["sector_profile"]),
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
            if done % 200 == 0 or done == len(tasks):
                print(f"  Progress: {done}/{len(tasks)} ({len(errors)} errors) [{time.time()-t0:.1f}s]", flush=True)

    print(f"Completed: {len(results)}/{len(tasks)} OK, errors={len(errors)} in {time.time()-t0:.1f}s")

    apply_cross_sectional_peer_normalization(results, min_peers=5, preset="standard")
    results.sort(key=lambda x: (-x["peer_adjusted_score"], x["symbol"]))

    # Save CSV
    cols = [
        "symbol", "name", "cohort", "tier", "industry_name", "peer_group", "peer_count",
        "sector_profile", "report_period", "fragility_score", "gate_action",
        "peer_rank_cleanest", "peer_risk_index", "peer_delta", "peer_adjusted_score",
        "peer_adjusted_band", "peer_adjusted_gate", "gate_changed", "fq_score", "bs_score",
        "delta_1y", "fragility_trend", "combo_triggers", "top_drivers", "veto_reasons",
        "missing_ratio",
    ]
    out_csv = out_dir / "batch_1211_v26_peer_forensics.csv"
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

    # Pack v2.6 zip
    pkg_root = Path(__file__).resolve().parents[2]
    zip_path = out_dir / "fundamental_forensics_v2.6_final.zip"
    exclude_dirs = {"__pycache__", ".pytest_cache", ".git"}
    cnt = 0
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for root, dirs, files in os.walk(pkg_root):
            dirs[:] = [d for d in dirs if d not in exclude_dirs]
            for f in sorted(files):
                if f.endswith((".pyc", ".pyo")):
                    continue
                fp = os.path.join(root, f)
                zf.write(fp, os.path.relpath(fp, pkg_root.parent))
                cnt += 1

    print(f"\nPacked {cnt} files -> {zip_path.name} ({zip_path.stat().st_size:,} bytes)")

    # ==================== 1,211-STOCK RED-TEAM AUDIT ====================
    print("\n" + "=" * 100)
    print(f"FULL {len(results)}-STOCK v2.6 RED-TEAM AUDIT (~25% OF SH/SZ A-SHARE MARKET)")
    print("=" * 100)
    print("Absolute Gate     :", dict(Counter(r["gate_action"] for r in results)))
    print("Peer-Adjusted Gate:", dict(Counter(r["peer_adjusted_gate"] for r in results)))

    unmapped = Counter(r["industry_name"] for r in results if r["raw_peer_group"] == "综合制造与服务" or r["peer_context"]["peer_fallback_used"])
    peer_prom = sum(1 for r in results if r["gate_action"] != "VETO" and r["peer_adjusted_gate"] == "VETO")
    st_all = [r for r in results if r["tier"] == "ST_distressed"]
    st_veto = sum(1 for r in st_all if r["peer_adjusted_gate"] == "VETO")
    non_st_vetos = [r for r in results if r["tier"] != "ST_distressed" and "ST" not in r["name"].upper() and r["peer_adjusted_gate"] == "VETO"]
    high_miss = sum(1 for r in results if (r.get("missing_ratio") or 0) >= 0.35)
    print(f"Unmapped/fallback: {sum(unmapped.values())}/{len(results)} {dict(unmapped)} | Peer-promoted VETOs: {peer_prom} | ST recall: {st_veto}/{len(st_all)} | Non-ST VETOs: {len(non_st_vetos)}/{len(results)-len(st_all)} ({len(non_st_vetos)/(len(results)-len(st_all))*100:.2f}%) | High-missing: {high_miss}")

    # Verify the 4 v2.6 targeted fixes specifically
    by_sym = {r["symbol"]: r for r in results}
    print("\n=== v2.6 TARGETED FIX VERIFICATION ===")
    for sym in ["002506.SZ", "688660.SH", "301017.SZ", "600241.SH"]:
        if sym in by_sym:
            r = by_sym[sym]
            s = r["signals"]
            print(f"  {sym} {r['name']:<6} | score={r['peer_adjusted_score']}({r['peer_adjusted_gate']}) | Debt={s.get('debt_to_assets_pct')}% GW={s.get('goodwill_to_equity_pct')}% C/SD={s.get('cash_to_short_debt')} combos={r['combo_triggers']}")

    # Check if ANY severe false negative remains across all 1,211 stocks
    rem_fn = []
    for r in results:
        if r["peer_adjusted_gate"] not in ("PASS", "WATCH") or r["sector_profile"] == "FINANCIAL":
            continue
        s = r["signals"]
        debt = s.get("debt_to_assets_pct") or 0
        ni = s.get("net_income_ltm")
        gw = s.get("goodwill_to_equity_pct") or 0
        if (debt >= 90 and ni is not None and ni < 0 and r["sector_profile"] not in ("AIRLINE_LEASE", "DEFENSE_SEASONAL")) or (gw >= 80 and debt >= 75):
            rem_fn.append(r)
    print(f"\nRemaining severe False Negatives across {len(results)} stocks: {len(rem_fn)}")

    print("\n=== TIER DISTRIBUTION (1,211 STOCKS, v2.6) ===")
    by_tier = defaultdict(list)
    for r in results:
        by_tier[r["tier"]].append(r)
    for t in ["Prior_211", "Main_Large", "Main_Mid", "Main_Small", "Main_Micro", "ChiNext_300", "STAR_688", "ST_distressed"]:
        grp = by_tier.get(t, [])
        c = Counter(r["peer_adjusted_gate"] for r in grp)
        print(f"  {t:<15} N={len(grp):3d} | PASS={c['PASS']:3d} ({c['PASS']/max(len(grp),1)*100:4.1f}%) | WATCH={c['WATCH']:3d} | REDUCE={c['REDUCE']:3d} | VETO={c['VETO']:3d}")

    print("\n=== 15 PURE INDUSTRY PEER GROUPS (1,211 STOCKS, v2.6) ===")
    by_pg = defaultdict(list)
    for r in results:
        by_pg[r["peer_context"]["peer_group"]].append(r)
    for pg, grp in sorted(by_pg.items(), key=lambda x: -len(x[1])):
        gs = sorted(grp, key=lambda x: x["peer_adjusted_score"])
        c, k = gs[0], gs[-1]
        rv = sum(1 for x in grp if x["peer_adjusted_gate"] in ("REDUCE", "VETO"))
        print(f"  [{pg:<12}] N={len(grp):3d} | Cleanest: {c['name']}({c['peer_adjusted_score']}) | Riskiest: {k['name']}({k['peer_adjusted_score']} {k['peer_adjusted_gate']}) | R+V={rv}")

    print("\n=== SAMPLE NEW NON-ST VETOs CAUGHT IN BATCH 3 (+500 UNSEEN STOCKS) ===")
    b3_vetos = [r for r in non_st_vetos if r["cohort"].startswith("batch3_500")]
    print(f"  Batch 3 Non-ST VETOs: {len(b3_vetos)} / 470")
    for r in b3_vetos:
        s = r["signals"]
        print(f"    {r['symbol']} {r['name']:<6} [{r['tier']}/{r['peer_context']['peer_group']}] score={r['peer_adjusted_score']} | Debt={s.get('debt_to_assets_pct')}% C/SD={s.get('cash_to_short_debt')} GW={s.get('goodwill_to_equity_pct')}% | combos={r['combo_triggers']}")


if __name__ == "__main__":
    main()
