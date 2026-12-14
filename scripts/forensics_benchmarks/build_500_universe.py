"""Build a stratified 500-stock A-share expansion universe (mid-cap, small-cap, STAR/ChiNext, ST, all industries)
with 0% overlap against the existing 211-stock benchmark, using EastMoney Datacenter 2026Q3 reports.
"""

from __future__ import annotations

import csv
import json
import random
from collections import Counter, defaultdict
from pathlib import Path

import requests

UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
DC_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"


def main() -> None:
    v24_csv = Path("./outputs/forensics_benchmarks/output/batch_211_v24_peer_forensics.csv")
    existing = set()
    with v24_csv.open(encoding="utf-8-sig") as fp:
        for r in csv.DictReader(fp):
            existing.add(r["symbol"].split(".")[0])
    print(f"Existing universe: {len(existing)} symbols")

    sess = requests.Session()
    sess.headers.update({"User-Agent": UA})

    # Fetch 2026Q3 reported A-shares from EastMoney Datacenter (sorted by revenue & sampled across pages)
    all_rows = []
    for page in range(1, 13):  # 12 pages * 500 = up to ~5500 A-shares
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
        payload = resp.json()
        data = (payload.get("result") or {}).get("data") or []
        if not data:
            break
        all_rows.extend(data)
        if len(data) < 500:
            break

    print(f"Fetched {len(all_rows)} 2026Q3 A-share records from EastMoney Datacenter")

    # Filter to valid A-shares (SH/SZ main, ChiNext 300/301, STAR 688), excluding existing 211 & BJ 8/4/92
    candidates = []
    seen = set()
    for row in all_rows:
        code = str(row.get("SECURITY_CODE") or "").strip()
        name = str(row.get("SECURITY_NAME_ABBR") or "").strip()
        ind = str(row.get("PUBLISHNAME") or "").strip()
        rev = row.get("TOTAL_OPERATE_INCOME")
        ni = row.get("PARENT_NETPROFIT")
        if len(code) != 6 or not code.isdigit():
            continue
        if code in existing or code in seen:
            continue
        if code.startswith(("60", "68")):
            secucode = f"{code}.SH"
        elif code.startswith(("00", "30")):
            secucode = f"{code}.SZ"
        else:
            continue  # skip BSE/B-shares for standard SH/SZ benchmark
        seen.add(code)

        # Classify size tier by 9M revenue (reliable proxy when market cap isn't in RPT_LICO_FN_CPD)
        rev_b = (float(rev) / 1e8) if rev is not None else 0.0
        is_st = ("ST" in name.upper()) or ("退" in name)
        is_loss = (ni is not None) and (float(ni) < 0)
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
            "code": code,
            "name": name,
            "industry": ind,
            "rev_9m_yi": round(rev_b, 2),
            "ni_9m_yi": round(float(ni) / 1e8, 2) if ni is not None else None,
            "is_st": is_st,
            "is_loss": is_loss,
            "tier": tier,
        })

    print(f"Eligible zero-overlap SH/SZ candidates: {len(candidates)}")
    print("Tier breakdown:", dict(Counter(c["tier"] for c in candidates)))

    # Stratified sampling to get EXACTLY 500 diverse stocks:
    # - 30 ST / distressed
    # - 85 STAR (688) across semi/bio/AI/machinery (including unprofitable R&D heavy!)
    # - 115 ChiNext (300/301) across small/mid growth
    # - 50 Main_Large
    # - 90 Main_Mid
    # - 80 Main_Small
    # - 50 Main_Micro
    # Within each tier, balance across industries so every industry (incl. 农林牧渔, 建材, 传媒, 商贸, 军工, 医药, 机械, 化工, 电子, 计算机) is covered!
    rng = random.Random(20261214)
    quotas = {
        "ST_distressed": 30,
        "STAR_688": 85,
        "ChiNext_300": 115,
        "Main_Large": 50,
        "Main_Mid": 90,
        "Main_Small": 80,
        "Main_Micro": 50,
    }

    selected = []
    by_tier = defaultdict(list)
    for c in candidates:
        by_tier[c["tier"]].append(c)

    for tier, q in quotas.items():
        pool = by_tier[tier]
        # Group by industry and round-robin pick to maximize industry diversity
        by_ind = defaultdict(list)
        for c in pool:
            by_ind[c["industry"] or "其他"].append(c)
        for ind_list in by_ind.values():
            rng.shuffle(ind_list)
        ind_keys = sorted(by_ind.keys())
        rng.shuffle(ind_keys)

        picked = []
        while len(picked) < q:
            added_any = False
            for k in ind_keys:
                if by_ind[k] and len(picked) < q:
                    picked.append(by_ind[k].pop())
                    added_any = True
            if not added_any:
                break
        selected.extend(picked)

    print(f"Selected total: {len(selected)} stocks")
    print("Selected tiers:", dict(Counter(c["tier"] for c in selected)))
    print("Selected loss-making:", sum(1 for c in selected if c["is_loss"]))
    print("Selected unique industries:", len(set(c["industry"] for c in selected)))
    print("Top 15 industries:", Counter(c["industry"] for c in selected).most_common(15))

    out_path = Path("./outputs/forensics_benchmarks/intermediate/universe_500_new.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(selected, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Saved {out_path}")


if __name__ == "__main__":
    main()
