"""Production recurring snapshot runner & automated diff reporter (v3.1.9).

Executes a repeatable cross-market (CN/HK/US) FQE + Kill-Switch + Mid-Cycle
screening pass, persists timestamped snapshots, compares against the prior
snapshot via ``compute_snapshot_diff``, and renders an actionable Markdown
change report ready for scheduled delivery.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import glob
import json
import os
from pathlib import Path
from typing import Any, Sequence

from equity_valuation_risk.deep_research.bridge import ledger_to_fqe_facts
from equity_valuation_risk.deep_research.fqe import evaluate_fqe
from equity_valuation_risk.deep_research.kill_switch import aggregate_kill_switch
from equity_valuation_risk.deep_research.snapshot_diff import compute_snapshot_diff
from equity_valuation_risk.valuation.adapters.eastmoney_global_adapter import EastMoneyGlobalAdapter
from equity_valuation_risk.valuation.core.model_router import (
    compute_mid_cycle_normalized_target,
    resolve_valuation_route,
)


def _load_ledgers_from_dirs(ledger_dirs: Sequence[str | Path]) -> dict[str, dict[str, Any]]:
    ledgers: dict[str, dict[str, Any]] = {}
    for d in ledger_dirs:
        p = Path(d)
        if not p.exists():
            continue
        for fp in sorted(glob.glob(str(p / "**" / "ledger.json"), recursive=True)):
            try:
                with open(fp, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                sym = str(data.get("symbol") or "").strip().upper()
                if sym:
                    ledgers[sym] = data
            except Exception:
                continue
    return ledgers


def _infer_market(symbol: str, ledger: dict[str, Any]) -> str:
    mkt = str(ledger.get("market") or "").strip().upper()
    if mkt in ("CN", "HK", "US"):
        return mkt
    s = symbol.upper()
    if s.endswith((".SH", ".SZ", ".BJ")):
        return "CN"
    if s.endswith(".HK") or (len(s) == 5 and s.isdigit()):
        return "HK"
    return "US"


def _attach_interim_if_newer(ledger: dict[str, Any], interim: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(interim, dict) or not interim.get("report_date"):
        return ledger
    new_ledger = json.loads(json.dumps(ledger))
    periods = new_ledger.get("periods") or []
    max_rp = max((str(p.get("report_period") or "") for p in periods), default="")
    rd = str(interim["report_date"])
    if rd > max_rp:
        base_p = periods[-1] if periods else {}
        periods.append(
            {
                "report_period": rd,
                "period_type": "interim",
                "published_date": rd,
                "known_at": rd,
                "revenue": interim.get("revenue") or 0.0,
                "net_profit_parent": interim.get("net_income") or 0.0,
                "ocf": (
                    interim.get("operating_cash_flow")
                    if interim.get("operating_cash_flow") is not None
                    else (base_p.get("ocf") or 0.0)
                ),
                "monetary_funds": (
                    interim.get("cash")
                    if interim.get("cash") is not None
                    else (base_p.get("monetary_funds") or 0.0)
                ),
                "parent_equity": (
                    interim.get("book_value")
                    if interim.get("book_value") is not None
                    else (base_p.get("parent_equity") or 0.0)
                ),
                "total_assets": base_p.get("total_assets") or 0.0,
                "total_liabilities": base_p.get("total_liabilities") or 0.0,
                "accounts_receivable": base_p.get("accounts_receivable") or 0.0,
                "inventory": base_p.get("inventory") or 0.0,
                "accounts_payable": base_p.get("accounts_payable") or 0.0,
            }
        )
        new_ledger["periods"] = periods
    return new_ledger


def _evaluate_mid_cycle_warning(symbol: str, ledger: dict[str, Any], *, as_of: str | None = None) -> dict[str, Any] | None:
    ind = str(ledger.get("industry") or "")
    arch = str(ledger.get("archetype") or "")
    route = resolve_valuation_route({"industry": ind, "archetype": arch, "name": ledger.get("name"), "symbol": symbol})
    if route.primary_model != "mid_cycle_dcf":
        return None
    raw_periods = ledger.get("periods") or []
    if as_of:
        eff_cut = str(as_of)[:10]
        raw_periods = [
            p for p in raw_periods
            if str(p.get("published_date") or p.get("known_at") or p.get("report_period") or "")[:10] <= eff_cut
        ]
    periods = sorted(raw_periods, key=lambda x: str(x.get("report_period") or ""))
    annuals = [
        p
        for p in periods
        if str(p.get("period_type") or "").lower() not in ("interim", "quarterly", "q1", "q2", "q3", "h1")
    ]
    margins: list[float] = []
    for p in annuals[-5:]:
        rev = float(p.get("revenue") or 0.0)
        op = float(p.get("operating_profit") or p.get("ebit") or p.get("net_profit_parent") or 0.0)
        if rev > 0 and op > 0:
            margins.append(op / rev)
    if len(margins) < 3:
        return None
    cur_px = float((ledger.get("market_data") or {}).get("price") or 10.0)
    mc = compute_mid_cycle_normalized_target(raw_target_price=cur_px, current_margin=margins[-1], hist_margins=margins)
    if not mc.get("peak_cycle_warning"):
        return None
    return {
        "symbol": symbol,
        "name": ledger.get("name") or symbol,
        "industry": ind,
        "current_margin_pct": round(mc["current_margin"] * 100.0, 1),
        "median_margin_pct": round(mc["median_margin"] * 100.0, 1),
        "peak_ratio": round(mc["peak_ratio"], 2),
        "target_haircut_pct": round((mc["mid_cycle_target_price"] / cur_px - 1.0) * 100.0, 1) if cur_px > 0 else 0.0,
    }


def render_diff_markdown(
    diff_result: dict[str, Any],
    peak_warnings: list[dict[str, Any]],
    *,
    as_of: str,
    prev_as_of: str | None = None,
    summary_counts: dict[str, Any] | None = None,
) -> str:
    """Render a concise, decision-ready Chinese Markdown diff report."""
    lines: list[str] = [
        f"# EVR 定期复跑变动清单（{as_of}）",
        "",
        f"- 对比基准：`{prev_as_of or '首次快照（无历史基准）'}` → `{as_of}`",
        f"- 覆盖标的：{diff_result.get('curr_count', 0)} 支",
    ]
    if summary_counts:
        ks = summary_counts.get("kill_switch") or {}
        gr = summary_counts.get("fqe_grade") or {}
        lines.append(
            f"- 当前分布：PASS `{ks.get('PASS', 0)}` / WATCH `{ks.get('WATCH', 0)}` / "
            f"REDUCE `{ks.get('REDUCE', 0)}` / VETO `{ks.get('VETO', 0)}` "
            f"（FQE A:{gr.get('A', 0)} B:{gr.get('B', 0)} C:{gr.get('C', 0)} D:{gr.get('D', 0)}）"
        )
    lines.append("")

    entered = diff_result.get("newly_entered_pass_watch") or []
    lines.append(f"## 1. 新进入 PASS / WATCH 观察池（{len(entered)}）")
    if entered:
        for item in entered:
            lines.append(
                f"- **{item.get('name') or item.get('symbol')}**（`{item.get('symbol')}`）："
                f"`{item.get('prev_ks')}` → **`{item.get('curr_ks')}`**（FQE `{item.get('curr_grade')}`）"
            )
    else:
        lines.append("- 本期无新增进入标的。")
    lines.append("")

    deteriorated = diff_result.get("deteriorated_to_reduce_veto") or []
    lines.append(f"## 2. 边际恶化跌入 REDUCE / VETO 预警（{len(deteriorated)}）")
    if deteriorated:
        for item in deteriorated:
            lines.append(
                f"- **{item.get('name') or item.get('symbol')}**（`{item.get('symbol')}`）："
                f"`{item.get('prev_ks')}` → **`{item.get('curr_ks')}`**（FQE `{item.get('curr_grade')}`）"
            )
    else:
        lines.append("- 本期无边际恶化跌出标的。")
    lines.append("")

    triggers = diff_result.get("new_upside_triggers") or []
    lines.append(
        f"## 3. 优质池新触发高赔率线（Upside ≥ +{diff_result.get('upside_trigger_pct', 20.0):.0f}%，共 {len(triggers)}）"
    )
    if triggers:
        for item in triggers:
            lines.append(
                f"- **{item.get('name') or item.get('symbol')}**（`{item.get('symbol')}`）："
                f"Upside `{item.get('prev_upside_pct')}%` → **`{item.get('curr_upside_pct')}%`**"
                f"（FQE `{item.get('curr_grade')}` / `{item.get('curr_ks')}`）"
            )
    else:
        lines.append("- 本期无新触发高赔率线的优质标的。")
    lines.append("")

    grades = diff_result.get("grade_changes") or []
    lines.append(f"## 4. FQE 评级变动明细（{len(grades)}）")
    if grades:
        for item in grades[:20]:
            lines.append(
                f"- **{item.get('name') or item.get('symbol')}**（`{item.get('symbol')}`）："
                f"`{item.get('prev_grade')}` → **`{item.get('curr_grade')}`**"
            )
    else:
        lines.append("- 本期无 FQE 评级变动。")
    lines.append("")

    lines.append(f"## 5. 周期顶峰利润率预警（{len(peak_warnings)}）")
    if peak_warnings:
        for pw in sorted(peak_warnings, key=lambda x: x["peak_ratio"], reverse=True)[:10]:
            lines.append(
                f"- **{pw['name']}**（`{pw['symbol']}`，{pw['industry']}）：当前利润率 `{pw['current_margin_pct']}%` "
                f"为 5 年中位数 `{pw['median_margin_pct']}%` 的 **{pw['peak_ratio']}x**（中枢目标价下修 `{pw['target_haircut_pct']}%`）"
            )
    else:
        lines.append("- 本期无周期顶峰预警标的。")

    return "\n".join(lines) + "\n"


def _find_previous_snapshot(snapshot_dir: Path, current_as_of: str) -> tuple[str | None, list[dict[str, Any]]]:
    candidates = sorted(snapshot_dir.glob("snapshot_*.json"))
    prev_files = [p for p in candidates if p.stem < f"snapshot_{current_as_of}"]
    if not prev_files:
        return None, []
    prev_path = prev_files[-1]
    with open(prev_path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    return data.get("as_of") or prev_path.stem.replace("snapshot_", ""), data.get("records") or []


def run_recurring_snapshot(
    ledger_dirs: Sequence[str | Path],
    snapshot_dir: str | Path,
    *,
    as_of: str | None = None,
    refresh_global_interim: bool = True,
    upside_trigger_pct: float = 20.0,
    max_workers: int = 8,
) -> dict[str, Any]:
    """Run full recurring snapshot, persist JSON + diff Markdown, and return structured summary."""
    eff_as_of = as_of or dt.date.today().isoformat()
    snap_path = Path(snapshot_dir)
    snap_path.mkdir(parents=True, exist_ok=True)

    ledgers = _load_ledgers_from_dirs(ledger_dirs)
    interims: dict[str, dict[str, Any] | None] = {}
    if refresh_global_interim:
        global_items = [
            (sym, _infer_market(sym, led))
            for sym, led in ledgers.items()
            if _infer_market(sym, led) in ("HK", "US")
        ]
        if global_items:
            adapter = EastMoneyGlobalAdapter()

            def _fetch(item: tuple[str, str]) -> tuple[str, dict[str, Any] | None]:
                s, m = item
                try:
                    return s, adapter.fetch_latest_interim(s, market=m)
                except Exception:
                    return s, None

            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
                for s, inter in ex.map(_fetch, global_items):
                    interims[s] = inter

    records: list[dict[str, Any]] = []
    peak_warnings: list[dict[str, Any]] = []
    ks_counts = {"PASS": 0, "WATCH": 0, "REDUCE": 0, "VETO": 0}
    grade_counts = {"A": 0, "B": 0, "C": 0, "D": 0}

    for sym, led in sorted(ledgers.items()):
        mkt = _infer_market(sym, led)
        working = _attach_interim_if_newer(led, interims.get(sym)) if mkt in ("HK", "US") else led
        try:
            facts = ledger_to_fqe_facts(working, decision_at=eff_as_of)
            facts["as_of_date"] = eff_as_of
            fqe_res = evaluate_fqe(facts)
            vp = fqe_res.get("verdict") or {}
            grade = (vp.get("verdict") or {}).get("grade")
            score = round(float((vp.get("scores") or {}).get("overall") or 0.0), 3)
            ks_res = aggregate_kill_switch(fqe_verdict=vp)
            action = ks_res.get("action")
            rfs = [
                rf.get("rule_id")
                for rf in (vp.get("red_flags") or [])
                if isinstance(rf, dict) and rf.get("rule_id")
            ]
        except Exception:
            continue

        if action in ks_counts:
            ks_counts[action] += 1
        if grade in grade_counts:
            grade_counts[grade] += 1

        pw = _evaluate_mid_cycle_warning(sym, working, as_of=eff_as_of)
        if pw:
            peak_warnings.append(pw)

        md = working.get("market_data") or {}
        records.append(
            {
                "symbol": sym,
                "name": working.get("name") or sym,
                "market": mkt,
                "industry": working.get("industry") or "",
                "fqe_grade": grade,
                "fqe_score": score,
                "kill_switch": action,
                "upside_pct": md.get("upside_pct"),
                "red_flags": rfs,
                "interim_date": (interims.get(sym) or {}).get("report_date") if isinstance(interims.get(sym), dict) else None,
            }
        )

    prev_as_of, prev_records = _find_previous_snapshot(snap_path, eff_as_of)
    diff_result = compute_snapshot_diff(prev_records, records, upside_trigger_pct=upside_trigger_pct)
    counts = {"kill_switch": ks_counts, "fqe_grade": grade_counts}
    diff_md = render_diff_markdown(
        diff_result,
        peak_warnings,
        as_of=eff_as_of,
        prev_as_of=prev_as_of,
        summary_counts=counts,
    )

    snapshot_payload = {
        "as_of": eff_as_of,
        "prev_as_of": prev_as_of,
        "total_stocks": len(records),
        "counts": counts,
        "peak_warnings_count": len(peak_warnings),
        "peak_warnings": peak_warnings,
        "diff_summary": {
            "newly_entered_pass_watch": len(diff_result["newly_entered_pass_watch"]),
            "deteriorated_to_reduce_veto": len(diff_result["deteriorated_to_reduce_veto"]),
            "new_upside_triggers": len(diff_result["new_upside_triggers"]),
            "grade_changes": len(diff_result["grade_changes"]),
        },
        "records": records,
    }
    snap_file = snap_path / f"snapshot_{eff_as_of}.json"
    latest_file = snap_path / "latest_snapshot.json"
    diff_file = snap_path / f"diff_{eff_as_of}.md"
    with open(snap_file, "w", encoding="utf-8") as f:
        json.dump(snapshot_payload, f, ensure_ascii=False, indent=2)
    should_update_latest = True
    if latest_file.exists():
        try:
            with open(latest_file, "r", encoding="utf-8") as lf:
                existing_latest = json.load(lf)
            existing_as_of = str(existing_latest.get("as_of") or "")
            if existing_as_of and eff_as_of < existing_as_of:
                should_update_latest = False
        except Exception:
            should_update_latest = True
    if should_update_latest:
        with open(latest_file, "w", encoding="utf-8") as f:
            json.dump(snapshot_payload, f, ensure_ascii=False, indent=2)
    with open(diff_file, "w", encoding="utf-8") as f:
        f.write(diff_md)

    return {
        "as_of": eff_as_of,
        "prev_as_of": prev_as_of,
        "total_stocks": len(records),
        "counts": counts,
        "peak_warnings_count": len(peak_warnings),
        "diff": diff_result,
        "snapshot_file": str(snap_file),
        "diff_markdown_file": str(diff_file),
        "diff_markdown": diff_md,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="EVR recurring snapshot & diff runner")
    parser.add_argument(
        "--ledger-dir",
        action="append",
        required=True,
        help="Directory containing cached */ledger.json files (can be passed multiple times)",
    )
    parser.add_argument("--snapshot-dir", required=True, help="Output directory for snapshots & diff reports")
    parser.add_argument("--as-of", default=None, help="Override snapshot date (YYYY-MM-DD)")
    parser.add_argument("--no-refresh-interim", action="store_true", help="Skip live HK/US interim refresh")
    parser.add_argument("--upside-trigger", type=float, default=20.0, help="Upside trigger threshold in percent")
    args = parser.parse_args(argv)
    res = run_recurring_snapshot(
        ledger_dirs=args.ledger_dir,
        snapshot_dir=args.snapshot_dir,
        as_of=args.as_of,
        refresh_global_interim=not args.no_refresh_interim,
        upside_trigger_pct=args.upside_trigger,
    )
    print(res["diff_markdown"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
