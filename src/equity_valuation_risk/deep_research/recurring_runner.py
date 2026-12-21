"""Production recurring snapshot runner & automated diff reporter (v3.1.10).

Executes a repeatable cross-market (CN/HK/US) FQE + Kill-Switch + Mid-Cycle +
Live-Price Upside screening pass, persists timestamped snapshots, compares
against the prior snapshot via ``compute_snapshot_diff``, and renders an
actionable Markdown change report ready for scheduled delivery.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import copy
import datetime as dt
import glob
import json
import math
import time
import urllib.request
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

UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"


def _normalize_key(symbol: str) -> str:
    return str(symbol or "").strip().upper()


def _finite_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _load_ledgers_from_dirs(ledger_dirs: Sequence[str | Path]) -> dict[str, dict[str, Any]]:
    """Load canonical case-level ledgers without letting raw/normalized copies overwrite industry metadata."""
    ledgers: dict[str, dict[str, Any]] = {}
    for d in ledger_dirs:
        p = Path(d)
        if not p.exists():
            continue
        # Prefer direct child case directories (`*/ledger.json`) and skip nested `raw/` or `normalized/` copies.
        direct_files = sorted(glob.glob(str(p / "*" / "ledger.json")))
        if not direct_files:
            direct_files = [
                fp
                for fp in sorted(glob.glob(str(p / "**" / "ledger.json"), recursive=True))
                if "/raw/" not in fp.replace("\\", "/") and "/normalized/" not in fp.replace("\\", "/")
            ]
        for fp in direct_files:
            try:
                with open(fp, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                sym = _normalize_key(data.get("symbol") or "")
                if sym:
                    ledgers[sym] = data
            except Exception:
                continue
    return ledgers


def _load_valuation_targets(valuation_files: Sequence[str | Path]) -> dict[str, dict[str, float]]:
    """Load intrinsic target_price anchors keyed by normalized symbol (and bare code fallback)."""
    targets: dict[str, dict[str, float]] = {}
    for vf in valuation_files:
        p = Path(vf)
        if not p.exists():
            continue
        try:
            with open(p, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except Exception:
            continue
        rows = raw if isinstance(raw, list) else (raw.get("results") or raw.get("records") or [])
        for r in rows:
            if not isinstance(r, dict):
                continue
            sym = _normalize_key(r.get("symbol") or r.get("code") or "")
            if not sym:
                continue
            tp = _finite_float(r.get("target_price"))
            if tp is None:
                tp = _finite_float(r.get("raw_target_price"))
            cp = _finite_float(r.get("current_price"))
            up = _finite_float(r.get("upside_pct"))
            if tp is None and cp is not None and up is not None:
                tp = _finite_float(cp * (1.0 + up / 100.0))
            if tp is not None and tp > 0:
                entry: dict[str, float] = {"target_price": round(tp, 4)}
                if cp is not None and cp > 0:
                    entry["anchor_price"] = round(cp, 4)
                targets[sym] = entry
                bare = sym.split(".")[0]
                if bare not in targets:
                    targets[bare] = entry
    return targets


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


def _to_yahoo_symbol(symbol: str, market: str) -> str:
    s = symbol.strip().upper()
    if market == "CN":
        code = s.split(".")[0]
        if s.endswith(".BJ"):
            suffix = "BJ"
        elif s.endswith(".SH") or code.startswith("6"):
            suffix = "SS"
        else:
            suffix = "SZ"
        return f"{code}.{suffix}"
    if market == "HK":
        code = s.replace(".HK", "")
        if code.isdigit():
            # Yahoo Finance uses 4-digit zero-padded HK tickers (e.g. 00700 -> 0700.HK)
            code = str(int(code)).zfill(4)
        return f"{code}.HK"
    # US: Yahoo uses hyphen for share classes (BRK_B -> BRK-B)
    return s.replace("_", "-").replace(".", "-")


def fetch_yahoo_live_price(symbol: str, market: str) -> float | None:
    """Fetch latest market close price from Yahoo Finance chart API."""
    ysym = _to_yahoo_symbol(symbol, market)
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ysym}?range=5d&interval=1d"
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=8) as r:
                j = json.loads(r.read().decode("utf-8"))
            res = (j.get("chart") or {}).get("result") or []
            if not res:
                return None
            meta = res[0].get("meta") or {}
            px = _finite_float(meta.get("regularMarketPrice"))
            if px is None:
                px = _finite_float(meta.get("previousClose"))
            if px is not None and px > 0:
                return round(px, 4)
        except Exception:
            if attempt == 0:
                time.sleep(0.25)
    return None


def _attach_interim_if_newer(ledger: dict[str, Any], interim: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(interim, dict) or not interim.get("report_date"):
        return ledger
    new_ledger = copy.deepcopy(ledger)
    periods = new_ledger.get("periods") or []
    max_rp = max((str(p.get("report_period") or "") for p in periods), default="")
    rd = str(interim["report_date"])
    pub_dt = str(interim.get("published_date") or interim.get("ann_date") or rd)
    if rd > max_rp:
        base_p = periods[-1] if periods else {}
        periods.append(
            {
                "report_period": rd,
                "period_type": "interim",
                "published_date": pub_dt,
                "known_at": pub_dt,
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


def _evaluate_mid_cycle_warning(
    symbol: str,
    ledger: dict[str, Any],
    *,
    as_of: str | None = None,
    raw_target_price: float | None = None,
) -> dict[str, Any] | None:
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
        rev = _finite_float(p.get("revenue"))
        op = _finite_float(p.get("operating_profit"))
        if op is None:
            op = _finite_float(p.get("ebit"))
        if op is None:
            op = _finite_float(p.get("net_profit_parent"))
        if rev is not None and op is not None and rev > 0 and op > 0:
            margins.append(op / rev)
    if len(margins) < 3:
        return None
    raw_tp = _finite_float(raw_target_price)
    if raw_tp is None or raw_tp <= 0:
        raw_tp = _finite_float((ledger.get("market_data") or {}).get("price"))
    anchor_tp = raw_tp if (raw_tp is not None and raw_tp > 0) else 10.0
    mc = compute_mid_cycle_normalized_target(raw_target_price=anchor_tp, current_margin=margins[-1], hist_margins=margins)
    if not mc.get("peak_cycle_warning"):
        return None
    return {
        "symbol": symbol,
        "name": ledger.get("name") or symbol,
        "industry": ind,
        "current_margin_pct": round(mc["current_margin"] * 100.0, 1),
        "median_margin_pct": round(mc["median_margin"] * 100.0, 1),
        "peak_ratio": round(mc["peak_ratio"], 2),
        "mid_cycle_target_price": round(mc["mid_cycle_target_price"], 2),
        "target_haircut_pct": round((mc["mid_cycle_target_price"] / anchor_tp - 1.0) * 100.0, 1) if anchor_tp > 0 else 0.0,
    }


def _parse_watchlist(watchlist: Sequence[str] | str | Path | None) -> set[str]:
    if not watchlist:
        return set()
    if isinstance(watchlist, (str, Path)):
        p = Path(watchlist)
        if p.exists() and p.is_file():
            txt = p.read_text(encoding="utf-8").strip()
            if txt.startswith("["):
                items = json.loads(txt)
                return {_normalize_key(x) for x in items if str(x).strip()}
            return {_normalize_key(x) for x in txt.replace(",", "\n").splitlines() if x.strip()}
        return {_normalize_key(x) for x in str(watchlist).split(",") if x.strip()}
    return {_normalize_key(x) for x in watchlist if str(x).strip()}


def render_diff_markdown(
    diff_result: dict[str, Any],
    peak_warnings: list[dict[str, Any]],
    *,
    as_of: str,
    prev_as_of: str | None = None,
    summary_counts: dict[str, Any] | None = None,
    watchlist_rows: list[dict[str, Any]] | None = None,
    live_prices_refreshed: int = 0,
) -> str:
    """Render a concise, decision-ready Chinese Markdown diff report."""
    lines: list[str] = [
        f"# EVR 定期复跑变动清单（{as_of}）",
        "",
        f"- 对比基准：`{prev_as_of or '首次快照（无历史基准）'}` → `{as_of}`",
        f"- 覆盖标的：{diff_result.get('curr_count', 0)} 支（实时现价刷新：{live_prices_refreshed} 支）",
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

    if watchlist_rows:
        lines.append(f"## 0. 核心自选/持仓池重点监控（{len(watchlist_rows)}）")
        lines.append("| 标的 | 现价 | 锚定目标价 | 实时赔率 | FQE | Kill-Switch | 备注 |")
        lines.append("| :--- | :--- | :--- | :--- | :--- | :--- | :--- |")
        for w in watchlist_rows:
            px_s = f"{w['current_price']:.2f}" if w.get("current_price") is not None else "-"
            tp_s = f"{w['target_price']:.2f}" if w.get("target_price") is not None else "-"
            up_s = f"{w['upside_pct']:+.1f}%" if w.get("upside_pct") is not None else "-"
            note = "、".join(w.get("red_flags") or []) or "无红旗"
            lines.append(
                f"| {w.get('name')} (`{w.get('symbol')}`) | {px_s} | {tp_s} | **{up_s}** | "
                f"`{w.get('fqe_grade')}` | `{w.get('kill_switch')}` | {note} |"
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
        for pw in sorted(peak_warnings, key=lambda x: x["peak_ratio"], reverse=True)[:15]:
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
    for prev_path in reversed(prev_files):
        try:
            with open(prev_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                return data.get("as_of") or prev_path.stem.replace("snapshot_", ""), data.get("records") or []
        except Exception:
            continue
    return None, []


def run_recurring_snapshot(
    ledger_dirs: Sequence[str | Path],
    snapshot_dir: str | Path,
    *,
    as_of: str | None = None,
    valuation_files: Sequence[str | Path] = (),
    watchlist: Sequence[str] | str | Path | None = None,
    refresh_global_interim: bool = True,
    refresh_live_prices: bool = True,
    upside_trigger_pct: float = 20.0,
    max_workers: int = 8,
) -> dict[str, Any]:
    """Run full recurring snapshot, persist JSON + diff Markdown, and return structured summary."""
    today_iso = dt.date.today().isoformat()
    eff_as_of = as_of or today_iso
    snap_path = Path(snapshot_dir)
    snap_path.mkdir(parents=True, exist_ok=True)

    ledgers = _load_ledgers_from_dirs(ledger_dirs)
    val_targets = _load_valuation_targets(valuation_files)
    watchlist_set = _parse_watchlist(watchlist)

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

    # PIT guard: never pull live current prices into historical backfilled snapshots (eff_as_of < today)
    live_prices: dict[str, float | None] = {}
    if refresh_live_prices and ledgers and eff_as_of >= today_iso:
        price_items = [(sym, _infer_market(sym, led)) for sym, led in ledgers.items()]

        def _fetch_px(item: tuple[str, str]) -> tuple[str, float | None]:
            s, m = item
            return s, fetch_yahoo_live_price(s, m)

        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
            for s, px in ex.map(_fetch_px, price_items):
                if px is not None:
                    live_prices[s] = px

    records: list[dict[str, Any]] = []
    peak_warnings: list[dict[str, Any]] = []
    watchlist_rows: list[dict[str, Any]] = []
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

        md = working.get("market_data") or {}
        vt = val_targets.get(sym) or val_targets.get(sym.split(".")[0]) or {}
        target_px = _finite_float(vt.get("target_price"))
        if target_px is None:
            target_px = _finite_float(md.get("target_price"))
        live_px = _finite_float(live_prices.get(sym))
        if live_px is None:
            live_px = _finite_float(md.get("price"))

        pw = _evaluate_mid_cycle_warning(sym, working, as_of=eff_as_of, raw_target_price=target_px)
        effective_target_px = target_px
        if pw:
            peak_warnings.append(pw)
            mc_tp = _finite_float(pw.get("mid_cycle_target_price"))
            if target_px is not None and mc_tp is not None:
                effective_target_px = mc_tp

        upside_pct: float | None = _finite_float(md.get("upside_pct"))
        if effective_target_px is not None and live_px is not None and live_px > 0:
            upside_pct = _finite_float(round((effective_target_px / live_px - 1.0) * 100.0, 2))

        rec = {
            "symbol": sym,
            "name": working.get("name") or sym,
            "market": mkt,
            "industry": working.get("industry") or "",
            "current_price": round(live_px, 2) if live_px is not None else None,
            "target_price": round(effective_target_px, 2) if effective_target_px is not None else None,
            "upside_pct": upside_pct,
            "live_price_refreshed": sym in live_prices,
            "fqe_grade": grade,
            "fqe_score": score,
            "kill_switch": action,
            "red_flags": rfs,
            "interim_date": (interims.get(sym) or {}).get("report_date") if isinstance(interims.get(sym), dict) else None,
        }
        records.append(rec)
        if sym in watchlist_set or sym.split(".")[0] in watchlist_set:
            watchlist_rows.append(rec)

    prev_as_of, prev_records = _find_previous_snapshot(snap_path, eff_as_of)
    diff_result = compute_snapshot_diff(prev_records, records, upside_trigger_pct=upside_trigger_pct)
    counts = {"kill_switch": ks_counts, "fqe_grade": grade_counts}
    diff_md = render_diff_markdown(
        diff_result,
        peak_warnings,
        as_of=eff_as_of,
        prev_as_of=prev_as_of,
        summary_counts=counts,
        watchlist_rows=watchlist_rows,
        live_prices_refreshed=len(live_prices),
    )

    snapshot_payload = {
        "as_of": eff_as_of,
        "prev_as_of": prev_as_of,
        "total_stocks": len(records),
        "live_prices_refreshed": len(live_prices),
        "counts": counts,
        "peak_warnings_count": len(peak_warnings),
        "peak_warnings": peak_warnings,
        "watchlist_count": len(watchlist_rows),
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
        json.dump(snapshot_payload, f, ensure_ascii=False, indent=2, allow_nan=False)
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
            json.dump(snapshot_payload, f, ensure_ascii=False, indent=2, allow_nan=False)
    with open(diff_file, "w", encoding="utf-8") as f:
        f.write(diff_md)

    return {
        "as_of": eff_as_of,
        "prev_as_of": prev_as_of,
        "total_stocks": len(records),
        "live_prices_refreshed": len(live_prices),
        "counts": counts,
        "peak_warnings_count": len(peak_warnings),
        "watchlist_count": len(watchlist_rows),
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
    parser.add_argument(
        "--valuation-file",
        action="append",
        default=[],
        help="Optional full-market valuation JSON file(s) providing intrinsic target_price anchors",
    )
    parser.add_argument("--snapshot-dir", required=True, help="Output directory for snapshots & diff reports")
    parser.add_argument("--watchlist", default=None, help="Optional comma-separated symbols or watchlist file")
    parser.add_argument("--as-of", default=None, help="Override snapshot date (YYYY-MM-DD)")
    parser.add_argument("--no-refresh-interim", action="store_true", help="Skip live HK/US interim refresh")
    parser.add_argument("--no-refresh-prices", action="store_true", help="Skip live Yahoo Finance price refresh")
    parser.add_argument("--upside-trigger", type=float, default=20.0, help="Upside trigger threshold in percent")
    args = parser.parse_args(argv)
    res = run_recurring_snapshot(
        ledger_dirs=args.ledger_dir,
        snapshot_dir=args.snapshot_dir,
        as_of=args.as_of,
        valuation_files=args.valuation_file,
        watchlist=args.watchlist,
        refresh_global_interim=not args.no_refresh_interim,
        refresh_live_prices=not args.no_refresh_prices,
        upside_trigger_pct=args.upside_trigger,
    )
    print(res["diff_markdown"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
