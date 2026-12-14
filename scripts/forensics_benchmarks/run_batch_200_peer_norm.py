#!/usr/bin/env python3
"""Run 100 brand-new valuable A-share stocks + combined 211-stock cross-sectional peer normalization."""

from __future__ import annotations

import csv
import json
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Tuple

from equity_valuation_risk.forensics.adapters.financial_fetcher import ForensicsFinancialFetcher, assemble_forensics_input, normalize_cn_symbol
from equity_valuation_risk.forensics.engine.gate import build_forensics_gate
from equity_valuation_risk.forensics.engine.peer_norm import apply_cross_sectional_peer_normalization
from equity_valuation_risk.forensics.engine.scoring import compute_fragility_score


# 100 BRAND-NEW valuable A-share stocks (0% overlap with Valuation v4's 100-stock pool)
NEW_100_POOL: List[Tuple[str, str, str]] = [
    # 1. 半导体与电子 (12)
    ("688012", "中微公司", "半导体与电子"),
    ("688008", "澜起科技", "半导体与电子"),
    ("688126", "沪硅产业", "半导体与电子"),
    ("603986", "兆易创新", "半导体与电子"),
    ("688072", "拓荆科技", "半导体与电子"),
    ("688396", "华润微", "半导体与电子"),
    ("002049", "紫光国微", "半导体与电子"),
    ("300661", "圣邦股份", "半导体与电子"),
    ("688036", "传音控股", "半导体与电子"),
    ("002916", "深南电路", "半导体与电子"),
    ("002384", "东山精密", "半导体与电子"),
    ("002463", "沪电股份", "半导体与电子"),
    # 2. 软件AI与通信 (12)
    ("688111", "金山办公", "软件AI与通信"),
    ("600588", "用友网络", "软件AI与通信"),
    ("600570", "恒生电子", "软件AI与通信"),
    ("300496", "中科创达", "软件AI与通信"),
    ("000977", "浪潮信息", "软件AI与通信"),
    ("000938", "紫光股份", "软件AI与通信"),
    ("300502", "新易盛", "软件AI与通信"),
    ("300394", "天孚通信", "软件AI与通信"),
    ("002236", "大华股份", "软件AI与通信"),
    ("300033", "同花顺", "软件AI与通信"),
    ("603019", "中科曙光", "软件AI与通信"),
    ("002405", "四维图新", "软件AI与通信"),
    # 3. 医药生物 (10)
    ("300347", "泰格医药", "医药生物"),
    ("688271", "联影医疗", "医药生物"),
    ("600196", "复星医药", "医药生物"),
    ("000963", "华东医药", "医药生物"),
    ("300759", "康龙化成", "医药生物"),
    ("603392", "万泰生物", "医药生物"),
    ("300896", "爱美客", "医药生物"),
    ("002007", "华兰生物", "医药生物"),
    ("601607", "上海医药", "医药生物"),
    ("000999", "华润三九", "医药生物"),
    # 4. 汽车与高端机械 (12)
    ("000625", "长安汽车", "汽车与高端机械"),
    ("600660", "福耀玻璃", "汽车与高端机械"),
    ("002050", "三花智控", "汽车与高端机械"),
    ("601100", "恒立液压", "汽车与高端机械"),
    ("000157", "中联重科", "汽车与高端机械"),
    ("000425", "徐工机械", "汽车与高端机械"),
    ("601799", "星宇股份", "汽车与高端机械"),
    ("603596", "伯特利", "汽车与高端机械"),
    ("002920", "德赛西威", "汽车与高端机械"),
    ("000338", "潍柴动力", "汽车与高端机械"),
    ("601238", "广汽集团", "汽车与高端机械"),
    ("002008", "大族激光", "汽车与高端机械"),
    # 5. 电力设备与新能源 (10)
    ("600406", "国电南瑞", "电力设备与新能源"),
    ("600089", "特变电工", "电力设备与新能源"),
    ("002028", "思源电气", "电力设备与新能源"),
    ("002709", "天赐材料", "电力设备与新能源"),
    ("002812", "恩捷股份", "电力设备与新能源"),
    ("300450", "先导智能", "电力设备与新能源"),
    ("603659", "璞泰来", "电力设备与新能源"),
    ("605117", "德业股份", "电力设备与新能源"),
    ("002459", "晶澳科技", "电力设备与新能源"),
    ("688599", "天合光能", "电力设备与新能源"),
    # 6. 食品饮料与家电消费 (12)
    ("600809", "山西汾酒", "食品饮料与家电消费"),
    ("600600", "青岛啤酒", "食品饮料与家电消费"),
    ("000895", "双汇发展", "食品饮料与家电消费"),
    ("000921", "海信家电", "食品饮料与家电消费"),
    ("300999", "金龙鱼", "食品饮料与家电消费"),
    ("603369", "今世缘", "食品饮料与家电消费"),
    ("000596", "古井贡酒", "食品饮料与家电消费"),
    ("605499", "东鹏饮料", "食品饮料与家电消费"),
    ("603198", "迎驾贡酒", "食品饮料与家电消费"),
    ("002568", "百润股份", "食品饮料与家电消费"),
    ("603899", "晨光股份", "食品饮料与家电消费"),
    ("002311", "海大集团", "食品饮料与家电消费"),
    # 7. 化工有色与能源资源 (12)
    ("600426", "华鲁恒升", "化工有色与能源资源"),
    ("002648", "卫星化学", "化工有色与能源资源"),
    ("600989", "宝丰能源", "化工有色与能源资源"),
    ("600938", "中国海油", "化工有色与能源资源"),
    ("600111", "北方稀土", "化工有色与能源资源"),
    ("600489", "中金黄金", "化工有色与能源资源"),
    ("601898", "中煤能源", "化工有色与能源资源"),
    ("600188", "兖矿能源", "化工有色与能源资源"),
    ("000792", "盐湖股份", "化工有色与能源资源"),
    ("000807", "云铝股份", "化工有色与能源资源"),
    ("600346", "恒力石化", "化工有色与能源资源"),
    ("002493", "荣盛石化", "化工有色与能源资源"),
    # 8. 国防军工 (6)
    ("002179", "中航光电", "国防军工"),
    ("600372", "中航机载", "国防军工"),
    ("002025", "航天电器", "国防军工"),
    ("600879", "航天电子", "国防军工"),
    ("688122", "西部超导", "国防军工"),
    ("600150", "中国船舶", "国防军工"),
    # 9. 公用事业/交运/建筑/传媒 (8)
    ("600886", "国投电力", "交运与公用事业"),
    ("600795", "国电电力", "交运与公用事业"),
    ("600025", "华能水电", "交运与公用事业"),
    ("600018", "上港集团", "交运与公用事业"),
    ("601021", "春秋航空", "交运与公用事业"),
    ("601186", "中国铁建", "房地产与建筑"),
    ("002027", "分众传媒", "商贸传媒与综合服务"),
    ("002624", "完美世界", "商贸传媒与综合服务"),
    # 10. 金融 (6)
    ("601658", "邮储银行", "金融"),
    ("600000", "浦发银行", "金融"),
    ("002142", "宁波银行", "金融"),
    ("601988", "中国银行", "金融"),
    ("601211", "国泰海通", "金融"),
    ("601688", "华泰证券", "金融"),
]


def main() -> None:
    root = Path("./outputs/forensics_benchmarks")
    val_csv = root / "downloads" / "batch_100_valuation_v4.csv"
    cache_dir = Path("/tmp/ff_cache")
    out_dir = root / "artifacts" / "file_generation" / "ttl=63d" / "output"
    inter_dir = root / "artifacts" / "file_generation" / "ttl=63d" / "intermediate" / "peer_211"
    inter_dir.mkdir(parents=True, exist_ok=True)

    # Build combined universe: new 100 + previous 111
    universe: List[Dict[str, str]] = []
    seen = set()

    for code, name, bucket in NEW_100_POOL:
        _, sec, _ = normalize_cn_symbol(code)
        if sec not in seen:
            universe.append({"symbol": sec, "name": name, "cohort": "new_100_valuable", "bucket": bucket})
            seen.add(sec)

    # Load previous 111
    prev_json = root / "artifacts" / "file_generation" / "ttl=63d" / "intermediate" / "stress_110" / "batch_110_forensics_v2_results.json"
    if prev_json.exists():
        for r in json.loads(prev_json.read_text(encoding="utf-8")):
            sec = r["symbol"]
            if sec not in seen:
                universe.append({"symbol": sec, "name": r["name"], "cohort": r["cohort"], "bucket": r.get("sector", "")})
                seen.add(sec)

    fetcher = ForensicsFinancialFetcher(cache_dir=cache_dir)
    t0 = time.time()
    records: List[Dict[str, Any]] = []
    errors: List[str] = []

    def _run_one(item: Dict[str, str]) -> Dict[str, Any]:
        bundle = fetcher.fetch_bundle(item["symbol"], name_hint=item["name"])
        if not bundle.get("fs_rows"):
            raise RuntimeError("empty fs_rows")
        payload = assemble_forensics_input(bundle, as_of_date="2026-12-13", compute_trend=True)
        points, score, details = compute_fragility_score(payload)
        gate = build_forensics_gate(payload, score, details, preset="standard")
        return {
            **gate,
            "cohort": item["cohort"],
            "signals": payload["signals"],
            "point_scores": points,
            "trend": payload.get("trend") or {},
        }

    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = {pool.submit(_run_one, it): it for it in universe}
        for fut in as_completed(futs):
            it = futs[fut]
            try:
                records.append(fut.result())
            except Exception as exc:
                errors.append(f"{it['symbol']} {it['name']}: {exc}")

    # Run Industry Cross-Sectional Peer Normalization across ALL 211 stocks!
    apply_cross_sectional_peer_normalization(records, min_peers=5, preset="standard")
    elapsed = round(time.time() - t0, 1)

    records.sort(key=lambda r: (r["peer_context"]["peer_group"], -r["peer_adjusted_score"]))

    # Save full JSON
    (inter_dir / "batch_211_peer_norm.json").write_text(
        json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    def _write_csv(path: Path, subset: List[Dict[str, Any]]) -> None:
        fields = [
            "symbol", "name", "cohort", "peer_group", "peer_count", "sector_profile", "report_period",
            "fragility_score", "gate_action", "peer_rank_cleanest", "peer_risk_index", "peer_delta",
            "peer_adjusted_score", "peer_adjusted_band", "peer_adjusted_gate", "gate_changed",
            "fq_score", "bs_score", "delta_1y", "fragility_trend",
            "combo_triggers", "top_drivers", "veto_reasons",
        ]
        with path.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            for r in subset:
                pc = r["peer_context"]
                tr = r.get("trend") or {}
                w.writerow({
                    "symbol": r["symbol"],
                    "name": r["name"],
                    "cohort": r["cohort"],
                    "peer_group": pc["peer_group"],
                    "peer_count": pc["peer_count"],
                    "sector_profile": r["sector_profile"],
                    "report_period": r["report_period"],
                    "fragility_score": r["fragility_score"],
                    "gate_action": r["gate_action"],
                    "peer_rank_cleanest": pc["peer_rank_cleanest"],
                    "peer_risk_index": pc["peer_risk_index"],
                    "peer_delta": pc["peer_delta"],
                    "peer_adjusted_score": r["peer_adjusted_score"],
                    "peer_adjusted_band": r["peer_adjusted_band"],
                    "peer_adjusted_gate": r["peer_adjusted_gate"],
                    "gate_changed": r["gate_action"] != r["peer_adjusted_gate"],
                    "fq_score": (r.get("subscores") or {}).get("FQ"),
                    "bs_score": (r.get("subscores") or {}).get("BS"),
                    "delta_1y": tr.get("delta_1y", 0.0),
                    "fragility_trend": tr.get("fragility_trend", "stable"),
                    "combo_triggers": "|".join(r.get("combo_triggers") or []),
                    "top_drivers": "|".join(r.get("top_drivers") or []),
                    "veto_reasons": " ; ".join(r.get("veto_reasons") or []),
                })

    new_100 = [r for r in records if r["cohort"] == "new_100_valuable"]
    _write_csv(out_dir / "batch_new_100_peer_forensics.csv", new_100)
    _write_csv(out_dir / "batch_211_full_peer_forensics.csv", records)

    print(f"Done in {elapsed}s | Total OK={len(records)}/{len(universe)} (New 100 OK={len(new_100)}) | Errors={len(errors)}")
    if errors:
        print("Errors:", errors[:5])

    print("\n=== NEW 100 VALUABLE STOCKS — GATE DISTRIBUTION ===")
    print("  Absolute Gate     :", Counter(r["gate_action"] for r in new_100))
    print("  Peer-Adjusted Gate:", Counter(r["peer_adjusted_gate"] for r in new_100))

    print("\n=== FULL 211 STOCKS — PEER GROUP BREAKDOWN (CLEANEST vs RISKIEST) ===")
    groups = sorted({r["peer_context"]["peer_group"] for r in records})
    for g in groups:
        sub = sorted([r for r in records if r["peer_context"]["peer_group"] == g], key=lambda x: x["peer_adjusted_score"])
        best = sub[0]
        worst = sub[-1]
        print(
            f"  [{g:10s}] N={len(sub):2d} | Cleanest: {best['name']}({best['fragility_score']}->{best['peer_adjusted_score']}, {best['peer_adjusted_gate']}) "
            f"| Riskiest: {worst['name']}({worst['fragility_score']}->{worst['peer_adjusted_score']}, {worst['peer_adjusted_gate']})"
        )

    print("\n=== NEW 100 STOCKS — VETO & REDUCE (PEER-ADJUSTED) ===")
    for r in sorted([x for x in new_100 if x["peer_adjusted_gate"] in ("VETO", "REDUCE")], key=lambda x: -x["peer_adjusted_score"]):
        pc = r["peer_context"]
        print(
            f"  {r['symbol']} {r['name']:6s} [{pc['peer_group']:9s} {pc['peer_rank_cleanest']:5s}] "
            f"abs={r['fragility_score']:5.1f}({r['gate_action']:6s}) -> peer_adj={r['peer_adjusted_score']:5.1f}({r['peer_adjusted_gate']:6s}, Δ={pc['peer_delta']:+5.1f}) "
            f"| combos={r['combo_triggers']} | top={r['top_drivers']}"
        )

    print("\n=== NOTABLE GATE UPGRADES / DOWNGRADES FROM PEER NORMALIZATION (ALL 211) ===")
    changed = [r for r in records if r["gate_action"] != r["peer_adjusted_gate"]]
    print(f"Total gate shifts: {len(changed)}/{len(records)}")
    for r in sorted(changed, key=lambda x: x["peer_context"]["peer_delta"])[:10] + sorted(changed, key=lambda x: -x["peer_context"]["peer_delta"])[:10]:
        pc = r["peer_context"]
        print(
            f"  {r['symbol']} {r['name']:6s} [{pc['peer_group']:9s}] "
            f"{r['gate_action']:6s}({r['fragility_score']:4.1f}) -> {r['peer_adjusted_gate']:6s}({r['peer_adjusted_score']:4.1f}) "
            f"| peer_idx={pc['peer_risk_index']:4.1f} Δ={pc['peer_delta']:+5.1f}"
        )


if __name__ == "__main__":
    main()
