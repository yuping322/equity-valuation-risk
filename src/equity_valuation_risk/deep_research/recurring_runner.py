"""Production recurring snapshot runner & automated diff reporter (v3.2.0).

Executes a repeatable cross-market (CN/HK/US) FQE + Kill-Switch + Mid-Cycle +
Thesis-Monitoring + Live-Price Upside screening pass, persists timestamped
snapshots, compares against the prior snapshot via ``compute_snapshot_diff``,
appends ``run_history.jsonl`` / ``observation_log.md``, and renders an actionable
Markdown change report ready for scheduled delivery.
"""
from __future__ import annotations

from equity_valuation_risk.common.numerics import atomic_write_json, atomic_write_text, parse_iso_date, period_sort_key, safe_float, shanghai_today, shanghai_today_iso, strip_exchange_suffix

import argparse
import concurrent.futures
import copy
import datetime as dt
import glob
import json
import math
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Sequence

from equity_valuation_risk.deep_research.bridge import ledger_to_fqe_facts
from equity_valuation_risk.deep_research.fqe import evaluate_fqe
from equity_valuation_risk.deep_research.kill_switch import aggregate_kill_switch
from equity_valuation_risk.deep_research.snapshot_diff import compute_snapshot_diff
from equity_valuation_risk.research.monitoring import (
    ThesisRecord,
    load_thesis_ledger,
)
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


def _load_ledgers_with_paths(
    ledger_dirs: Sequence[str | Path],
) -> tuple[dict[str, dict[str, Any]], dict[str, Path]]:
    """Load canonical case-level ledgers without letting raw/normalized copies overwrite industry metadata."""
    ledgers: dict[str, dict[str, Any]] = {}
    ledger_dir_map: dict[str, Path] = {}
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
                    ledger_dir_map[sym] = Path(fp).parent
            except Exception:
                continue
    return ledgers, ledger_dir_map


def _load_ledgers_from_dirs(ledger_dirs: Sequence[str | Path]) -> dict[str, dict[str, Any]]:
    ledgers, _ = _load_ledgers_with_paths(ledger_dirs)
    return ledgers


def _extract_period_metric(period: dict[str, Any], prev_period: dict[str, Any] | None, metric: str) -> float | None:
    m = metric.strip().lower()
    direct = _finite_float(period.get(m))
    if direct is not None:
        return direct
    rev = _finite_float(period.get("revenue"))
    op = _finite_float(period.get("operating_profit"))
    if op is None:
        op = _finite_float(period.get("ebit"))
    ni = _finite_float(period.get("net_profit_parent"))
    if ni is None:
        ni = _finite_float(period.get("net_income"))
    ocf = _finite_float(period.get("ocf"))
    if ocf is None:
        ocf = _finite_float(period.get("operating_cash_flow"))
    gp = _finite_float(period.get("gross_profit"))
    eq = _finite_float(period.get("parent_equity"))
    if eq is None:
        eq = _finite_float(period.get("total_equity"))
    ta = _finite_float(period.get("total_assets"))
    tl = _finite_float(period.get("total_liabilities"))

    if m == "gross_margin" and gp is not None and rev is not None and rev > 0:
        return gp / rev
    if m in ("operating_margin", "ebit_margin") and op is not None and rev is not None and rev > 0:
        return op / rev
    if m == "net_margin" and ni is not None and rev is not None and rev > 0:
        return ni / rev
    if m == "ocf_to_ni" and ocf is not None and ni is not None and ni > 0:
        return ocf / ni
    if m == "roe" and ni is not None and eq is not None and eq > 0:
        return ni / eq
    if m == "debt_to_assets" and tl is not None and ta is not None and ta > 0:
        return tl / ta
    if m == "revenue_yoy" and prev_period is not None and rev is not None:
        prev_rev = _finite_float(prev_period.get("revenue"))
        if prev_rev is not None and prev_rev > 0:
            return (rev - prev_rev) / prev_rev
    return None


def _thesis_matches_ledger(record: ThesisRecord, ledger: dict[str, Any]) -> bool:
    rec_iid = str(record.instrument_id or "").strip().upper()
    if not rec_iid:
        return True
    led_iid = str(ledger.get("instrument_id") or "").strip().upper()
    if led_iid and rec_iid == led_iid:
        return True
    led_sym = _normalize_key(ledger.get("symbol") or "")
    led_bare = strip_exchange_suffix(led_sym) if led_sym else ""
    rec_bare = strip_exchange_suffix(rec_iid.split(":")[-1])
    return bool(led_bare and rec_bare and led_bare == rec_bare)


def _evaluate_thesis_monitoring(
    ledger: dict[str, Any],
    case_dir: Path | None,
    *,
    kill_switch_action: str,
    as_of: str,
) -> dict[str, Any] | None:
    """If a thesis_ledger.json exists alongside the case, evaluate Hard Falsifiers against PIT periods."""
    if case_dir is None:
        return None
    record = None
    for cand_case_dir in (case_dir, case_dir.parent):
        if (cand_case_dir / "integrated" / "thesis_ledger.json").exists():
            try:
                cand = load_thesis_ledger(cand_case_dir)
                if cand_case_dir == case_dir or _thesis_matches_ledger(cand, ledger):
                    record = cand
                    break
            except Exception:
                continue
    if record is None:
        for direct_fp in (case_dir / "thesis_ledger.json", case_dir.parent / "thesis_ledger.json"):
            if direct_fp.exists():
                try:
                    raw = json.loads(direct_fp.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        cand = ThesisRecord.from_dict(raw)
                        if direct_fp.parent == case_dir or _thesis_matches_ledger(cand, ledger):
                            record = cand
                            break
                except Exception:
                    continue
    if record is None:
        return None

    from equity_valuation_risk.research.monitoring import evaluate_thesis_against_ledger

    eff_cut = str(as_of)[:10]
    res = evaluate_thesis_against_ledger(
        record,
        ledger,
        as_of_date=eff_cut,
        kill_switch_action=kill_switch_action or "PASS",
    )
    return {
        "thesis_id": res["thesis_id"],
        "thesis_state": res["new_state"],
        "thesis_triggers": list(res["triggers"]),
    }


def _load_valuation_targets(valuation_files: Sequence[str | Path]) -> dict[str, dict[str, Any]]:
    """Load intrinsic target_price anchors and freshness dates keyed by normalized symbol."""
    targets: dict[str, dict[str, Any]] = {}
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
                entry: dict[str, Any] = {"target_price": round(tp, 4)}
                if cp is not None and cp > 0:
                    entry["anchor_price"] = round(cp, 4)
                val_as_of = str(r.get("valuation_as_of") or r.get("as_of") or "").strip()[:10]
                if val_as_of:
                    entry["valuation_as_of"] = val_as_of
                targets[sym] = entry
                bare = strip_exchange_suffix(sym)
                if bare != sym:
                    if bare not in targets:
                        targets[bare] = entry
                    elif targets[bare] is not entry:
                        # Ambiguous bare code across multiple markets: disable bare fallback
                        targets[bare] = {}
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


def _parse_cn_interim_rows(
    rows: list[dict[str, Any]],
    code_to_symbol: dict[str, str],
    shares_map: dict[str, float],
) -> dict[str, dict[str, Any]]:
    """Convert raw EastMoney RPT_LICO_FN_CPD rows into latest interim dicts keyed by full symbol."""
    latest: dict[str, dict[str, Any]] = {}
    for r in rows:
        code = str(r.get("SECURITY_CODE") or "").strip()
        sym = code_to_symbol.get(code)
        if not sym:
            continue
        rd_raw = str(r.get("REPORTDATE") or "").strip()
        rd = rd_raw[:10] if len(rd_raw) >= 10 else ""
        if not rd:
            continue
        prev = latest.get(sym)
        if prev and prev["report_date"] >= rd:
            continue
        nd_raw = str(r.get("NOTICE_DATE") or "").strip()
        pub_dt = nd_raw[:10] if len(nd_raw) >= 10 else None
        shares = _finite_float(shares_map.get(sym)) or 0.0
        mg_ocf = _finite_float(r.get("MGJYXJJE"))
        bps = _finite_float(r.get("BPS"))
        rev = _finite_float(r.get("TOTAL_OPERATE_INCOME"))
        ni = _finite_float(r.get("PARENT_NETPROFIT"))
        ocf_val = (mg_ocf * shares) if (mg_ocf is not None and shares > 0) else None
        bv_val = (bps * shares) if (bps is not None and shares > 0) else None
        latest[sym] = {
            "report_date": rd,
            "published_date": pub_dt,
            "ann_date": pub_dt,
            "revenue": rev,
            "net_income": ni,
            "operating_cash_flow": round(ocf_val, 2) if ocf_val is not None else None,
            "book_value": round(bv_val, 2) if bv_val is not None else None,
            "cash": None,
        }
    return latest


def fetch_cn_latest_interims_batch(
    cn_ledgers: dict[str, dict[str, Any]],
    *,
    min_report_date: str | None = None,
    as_of: str | None = None,
    batch_size: int = 40,
) -> dict[str, dict[str, Any]]:
    """Batch-fetch latest A-share quarterly/interim reports via EastMoney RPT_LICO_FN_CPD."""
    if not cn_ledgers:
        return {}
    if min_report_date is None:
        ref_dt = parse_iso_date(as_of) or shanghai_today()
        min_report_date = (ref_dt - dt.timedelta(days=540)).isoformat()

    code_to_symbol: dict[str, str] = {}
    shares_map: dict[str, float] = {}
    for sym, led in cn_ledgers.items():
        code = strip_exchange_suffix(sym)
        if code.isdigit() and len(code) == 6:
            code_to_symbol[code] = sym
            md = led.get("market_data") or {}
            shares_map[sym] = _finite_float(md.get("shares_outstanding")) or 0.0

    codes = sorted(code_to_symbol.keys())
    out: dict[str, dict[str, Any]] = {}
    for i in range(0, len(codes), batch_size):
        chunk = codes[i : i + batch_size]
        in_clause = ",".join(f'"{c}"' for c in chunk)
        params = urllib.parse.urlencode(
            {
                "reportName": "RPT_LICO_FN_CPD",
                "columns": (
                    "SECURITY_CODE,REPORTDATE,NOTICE_DATE,"
                    "TOTAL_OPERATE_INCOME,PARENT_NETPROFIT,MGJYXJJE,BPS"
                ),
                "filter": f"(SECURITY_CODE in ({in_clause}))(REPORTDATE>='{min_report_date}')",
                "pageNumber": 1,
                "pageSize": batch_size * 4,
                "sortTypes": "-1",
                "sortColumns": "REPORTDATE",
                "source": "WEB",
                "client": "WEB",
            }
        )
        url = "https://datacenter-web.eastmoney.com/api/data/v1/get?" + params
        for attempt in range(2):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=10) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                rows = (payload.get("result") or {}).get("data") or []
                out.update(_parse_cn_interim_rows(rows, code_to_symbol, shares_map))
                break
            except Exception:
                if attempt == 0:
                    time.sleep(0.3)
    return out


def _to_yahoo_symbol(symbol: str, market: str) -> str:
    s = symbol.strip().upper()
    if market == "CN":
        code = strip_exchange_suffix(s)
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


def fetch_cn_live_prices_batch(
    cn_symbols: Sequence[str],
    *,
    as_of: str | None = None,
    tushare_token: str | None = None,
) -> dict[str, float]:
    """Batch-fetch latest A-share close prices via Tushare Pro daily (primary) with EastMoney fallback."""
    if not cn_symbols:
        return {}
    import os

    out: dict[str, float] = {}
    tok = (tushare_token if tushare_token is not None else os.getenv("TUSHARE_TOKEN", "")).strip()
    if tok:
        try:
            from equity_valuation_risk.providers.tushare_provider import TushareProvider

            tp = TushareProvider(token=tok, timeout=10.0, retries=1)
            end_d = parse_iso_date(as_of) or shanghai_today()
            start_s = (end_d - dt.timedelta(days=12)).strftime("%Y%m%d")
            end_s = end_d.strftime("%Y%m%d")
            cal_rows = tp.query_table(
                "trade_cal",
                {"exchange": "SSE", "start_date": start_s, "end_date": end_s, "is_open": "1"},
                fields="cal_date",
            )
            open_days = sorted(str(r.get("cal_date") or "") for r in cal_rows if r.get("cal_date"))
            if open_days:
                latest_td = open_days[-1]
                daily_rows = tp.query_table("daily", {"trade_date": latest_td}, fields="ts_code,close")
                px_by_ts: dict[str, float] = {}
                for r in daily_rows:
                    code_key = _normalize_key(str(r.get("ts_code") or ""))
                    px = _finite_float(r.get("close"))
                    if code_key and px is not None and px > 0:
                        px_by_ts[code_key] = round(px, 4)
                for sym in cn_symbols:
                    norm = _normalize_key(sym)
                    if norm in px_by_ts:
                        out[norm] = px_by_ts[norm]
                    else:
                        bare = strip_exchange_suffix(norm)
                        for k, v in px_by_ts.items():
                            if strip_exchange_suffix(k) == bare:
                                out[norm] = v
                                break
        except Exception:
            pass

    missing = [_normalize_key(s) for s in cn_symbols if _normalize_key(s) not in out]
    if missing:
        secids: list[str] = []
        secid_to_sym: dict[str, str] = {}
        for sym in missing:
            bare = strip_exchange_suffix(sym)
            if not (bare.isdigit() and len(bare) == 6):
                continue
            mkt_prefix = "1" if (sym.endswith(".SH") or bare.startswith("6")) else "0"
            sid = f"{mkt_prefix}.{bare}"
            secids.append(sid)
            secid_to_sym[sid] = sym
        for i in range(0, len(secids), 50):
            chunk = secids[i : i + 50]
            url = (
                "https://push2.eastmoney.com/api/qt/ulist.np/get?"
                + urllib.parse.urlencode({"fltt": "2", "fields": "f2,f12,f13", "secids": ",".join(chunk)})
            )
            try:
                req = urllib.request.Request(url, headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=8) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                diff_rows = (payload.get("data") or {}).get("diff") or []
                for row in diff_rows:
                    f12 = str(row.get("f12") or "").strip()
                    f13 = str(row.get("f13") or "").strip()
                    px = _finite_float(row.get("f2"))
                    sid = f"{f13}.{f12}"
                    if sid in secid_to_sym and px is not None and px > 0:
                        out[secid_to_sym[sid]] = round(px, 4)
            except Exception:
                continue
    return out


def _attach_interim_if_newer(ledger: dict[str, Any], interim: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(interim, dict) or not interim.get("report_date"):
        return ledger
    new_ledger = copy.deepcopy(ledger)
    periods = new_ledger.get("periods") or []
    max_rp = max((str(p.get("report_period") or "") for p in periods), default="")
    rd = str(interim["report_date"])
    pub_dt = str(interim.get("published_date") or interim.get("ann_date") or rd)
    if rd > max_rp:
        # Never backfill missing interim cash-flow or balance-sheet fields from prior annual periods.
        ocf_val = _finite_float(interim.get("operating_cash_flow"))
        cash_val = _finite_float(interim.get("cash"))
        bv_val = _finite_float(interim.get("book_value"))
        missing_fields: list[str] = []
        if ocf_val is None:
            missing_fields.append("ocf")
        if cash_val is None:
            missing_fields.append("monetary_funds")
        if bv_val is None:
            missing_fields.append("parent_equity")
        for bs_key in ("total_assets", "total_liabilities", "accounts_receivable", "inventory", "accounts_payable"):
            if _finite_float(interim.get(bs_key)) is None:
                missing_fields.append(bs_key)
        periods.append(
            {
                "report_period": rd,
                "period_type": "interim",
                "published_date": pub_dt,
                "known_at": pub_dt,
                "is_partial_interim": bool(missing_fields),
                "interim_missing_fields": missing_fields,
                "revenue": _finite_float(interim.get("revenue")),
                "net_profit_parent": _finite_float(interim.get("net_income")),
                "ocf": ocf_val,
                "monetary_funds": cash_val,
                "parent_equity": bv_val,
                "total_assets": _finite_float(interim.get("total_assets")),
                "total_liabilities": _finite_float(interim.get("total_liabilities")),
                "accounts_receivable": _finite_float(interim.get("accounts_receivable")),
                "inventory": _finite_float(interim.get("inventory")),
                "accounts_payable": _finite_float(interim.get("accounts_payable")),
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
    periods = sorted(raw_periods, key=lambda x: period_sort_key(x.get("report_period")))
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
            if txt.startswith(("{", "[")):
                obj = json.loads(txt)
                if isinstance(obj, dict):
                    items = obj.get("symbols") or obj.get("watchlist") or []
                else:
                    items = obj
                return {_normalize_key(x) for x in items if str(x).strip()}
            return {
                _normalize_key(x)
                for x in txt.replace(",", "\n").splitlines()
                if x.strip() and not x.strip().startswith("#")
            }
        return {_normalize_key(x) for x in str(watchlist).split(",") if x.strip()}
    return {_normalize_key(x) for x in watchlist if str(x).strip()}


def _is_earnings_reanchor_window(as_of: str) -> bool:
    """Return True during peak quarterly/annual reporting months (Apr, Aug, Oct, Nov)."""
    try:
        m = int(as_of.split("-")[1])
        return m in (4, 8, 10, 11)
    except Exception:
        return False


def _append_observation_log(
    snap_path: Path,
    *,
    as_of: str,
    diff_result: dict[str, Any],
    summary_counts: dict[str, Any],
    live_prices_refreshed: int,
    interims_refreshed: int,
) -> None:
    """Append structured JSONL run history and maintain human-reviewable observation_log.md."""
    hist_file = snap_path / "run_history.jsonl"
    hist_row = {
        "as_of": as_of,
        "curr_count": diff_result.get("curr_count", 0),
        "live_prices_refreshed": live_prices_refreshed,
        "interims_refreshed": interims_refreshed,
        "counts": summary_counts,
        "newly_entered": len(diff_result.get("newly_entered_pass_watch") or []),
        "deteriorated": len(diff_result.get("deteriorated_to_reduce_veto") or []),
        "new_upside_triggers": len(diff_result.get("new_upside_triggers") or []),
        "grade_changes": len(diff_result.get("grade_changes") or []),
        "thesis_falsifications": len(diff_result.get("thesis_falsifications") or []),
    }
    # Idempotent upsert by as_of in run_history.jsonl (same-day reruns replace instead of duplicating)
    kept_lines: list[str] = []
    if hist_file.exists():
        for raw_ln in hist_file.read_text(encoding="utf-8").splitlines():
            s_ln = raw_ln.strip()
            if not s_ln:
                continue
            try:
                obj = json.loads(s_ln)
                if isinstance(obj, dict) and obj.get("as_of") == as_of:
                    continue
            except json.JSONDecodeError:
                pass
            kept_lines.append(s_ln)
    kept_lines.append(json.dumps(hist_row, ensure_ascii=False, allow_nan=False))
    atomic_write_text(hist_file, "\n".join(kept_lines) + "\n")

    obs_file = snap_path / "observation_log.md"
    if not obs_file.exists():
        atomic_write_text(
            obs_file,
            "# EVR 实盘观察与人工复核错题本\n\n"
            "记录每次每周例行跑批触发的**边际恶化预警**与**高赔率买点触发**，攒够 10–15 条真实复核案例后再集中校准规则。\n\n",
        )
    det = diff_result.get("deteriorated_to_reduce_veto") or []
    trig = diff_result.get("new_upside_triggers") or []
    if det or trig:
        block = [f"## {as_of}"]
        for item in det:
            block.append(
                f"- [ ] **[恶化预警]** {item.get('name') or item.get('symbol')} (`{item.get('symbol')}`): "
                f"`{item.get('prev_ks')}` → `{item.get('curr_ks')}` (FQE `{item.get('curr_grade')}`) | 复核结论：真风险 / 误报 — 备注："
            )
        for item in trig:
            block.append(
                f"- [ ] **[高赔率触发]** {item.get('name') or item.get('symbol')} (`{item.get('symbol')}`): "
                f"Upside `{item.get('prev_upside_pct')}%` → `{item.get('curr_upside_pct')}%` "
                f"(FQE `{item.get('curr_grade')}` / `{item.get('curr_ks')}`) | 复核结论：真买点 / 价值陷阱 — 备注："
            )
        block.append("")
        new_sec = "\n".join(block) + "\n"
        existing_obs = obs_file.read_text(encoding="utf-8")
        marker = f"## {as_of}\n"
        if marker in existing_obs:
            # Replace existing same-day section idempotently
            start_idx = existing_obs.index(marker)
            next_idx = existing_obs.find("\n## ", start_idx + len(marker))
            if next_idx == -1:
                updated_obs = existing_obs[:start_idx] + new_sec
            else:
                updated_obs = existing_obs[:start_idx] + new_sec + existing_obs[next_idx + 1 :]
            atomic_write_text(obs_file, updated_obs)
        else:
            atomic_write_text(obs_file, existing_obs + new_sec)
    else:
        existing_obs = obs_file.read_text(encoding="utf-8")
        marker = f"## {as_of}\n"
        if marker in existing_obs:
            start_idx = existing_obs.index(marker)
            next_idx = existing_obs.find("\n## ", start_idx + len(marker))
            updated_obs = existing_obs[:start_idx] if next_idx == -1 else existing_obs[:start_idx] + existing_obs[next_idx + 1 :]
            atomic_write_text(obs_file, updated_obs)


def render_diff_markdown(
    diff_result: dict[str, Any],
    peak_warnings: list[dict[str, Any]],
    *,
    as_of: str,
    prev_as_of: str | None = None,
    summary_counts: dict[str, Any] | None = None,
    watchlist_rows: list[dict[str, Any]] | None = None,
    live_prices_refreshed: int = 0,
    interims_refreshed: int = 0,
    failed_symbols: list[dict[str, str]] | None = None,
) -> str:
    """Render a concise, decision-ready Chinese Markdown diff report."""
    lines: list[str] = [
        f"# EVR 定期复跑变动清单（{as_of}）",
        "",
        f"- 对比基准：`{prev_as_of or '首次快照（无历史基准）'}` → `{as_of}`",
        f"- 覆盖标的：{diff_result.get('curr_count', 0)} 支（实时现价刷新：{live_prices_refreshed} 支；最新季报拉取：{interims_refreshed} 支）",
    ]
    if failed_symbols:
        lines.append(f"- 处理失败：{len(failed_symbols)} 支（详见文末错误明细）")
    if summary_counts:
        ks = summary_counts.get("kill_switch") or {}
        gr = summary_counts.get("fqe_grade") or {}
        lines.append(
            f"- 当前分布：PASS `{ks.get('PASS', 0)}` / WATCH `{ks.get('WATCH', 0)}` / "
            f"REDUCE `{ks.get('REDUCE', 0)}` / VETO `{ks.get('VETO', 0)}` "
            f"（FQE A:{gr.get('A', 0)} B:{gr.get('B', 0)} C:{gr.get('C', 0)} D:{gr.get('D', 0)}）"
        )
    if _is_earnings_reanchor_window(as_of):
        lines.append("- 季报窗口提示：当前处于主要财报披露月（4/8/10/11月），建议月底执行一次全市场内在目标价基准重算。")
    lines.append("")

    if watchlist_rows:
        lines.append(f"## 0. 核心自选/持仓池重点监控（{len(watchlist_rows)}）")
        lines.append("| 标的 | 现价 | 锚定目标价 | 实时赔率 | FQE | Kill-Switch | 备注 |")
        lines.append("| :--- | :--- | :--- | :--- | :--- | :--- | :--- |")
        for w in watchlist_rows:
            px_s = f"{w['current_price']:.2f}" if w.get("current_price") is not None else "-"
            tp_s = f"{w['target_price']:.2f}" if w.get("target_price") is not None else "-"
            if w.get("target_price_stale"):
                tp_s = f"{tp_s} (过期)"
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

    stale_warns = diff_result.get("stale_target_warnings") or []
    if stale_warns:
        lines.append(f"## 3b. 目标价过期待重算提示（已拦截误报买点，共 {len(stale_warns)}）")
        for item in stale_warns:
            lines.append(
                f"- **{item.get('name') or item.get('symbol')}**（`{item.get('symbol')}`）："
                f"表面 Upside `{item.get('curr_upside_pct')}%`，原因：`{item.get('target_price_stale_reason') or '目标价已过期'}`"
            )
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
    lines.append("")

    falsifications = diff_result.get("thesis_falsifications") or []
    lines.append(f"## 6. 核心投资逻辑证伪与跟踪指标预警（{len(falsifications)}）")
    if falsifications:
        for item in falsifications:
            trig_str = ", ".join(str(t) for t in (item.get("thesis_triggers") or [])[:4])
            lines.append(
                f"- **{item.get('name') or item.get('symbol')}**（`{item.get('symbol')}`）："
                f"`{item.get('prev_thesis_state')}` → **`{item.get('curr_thesis_state')}`**"
                + (f"（触发：`{trig_str}`）" if trig_str else "")
            )
    else:
        lines.append("- 本期无核心投资逻辑证伪或待复核预警。")

    if failed_symbols:
        lines.append("")
        lines.append(f"## 7. 失败标的明细（{len(failed_symbols)}）")
        for fitem in failed_symbols[:30]:
            lines.append(f"- `{fitem.get('symbol')}`：{fitem.get('error')}")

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
    refresh_cn_interim: bool = True,
    refresh_global_interim: bool = True,
    refresh_live_prices: bool = True,
    upside_trigger_pct: float = 20.0,
    max_workers: int = 8,
) -> dict[str, Any]:
    """Run full recurring snapshot, persist JSON + diff Markdown + observation log, and return structured summary."""
    today_iso = shanghai_today_iso()
    eff_as_of = as_of or today_iso
    snap_path = Path(snapshot_dir)
    snap_path.mkdir(parents=True, exist_ok=True)

    ledgers, ledger_dir_map = _load_ledgers_with_paths(ledger_dirs)
    val_targets = _load_valuation_targets(valuation_files)
    watchlist_set = _parse_watchlist(watchlist)

    # PIT guard: never pull live current interims or prices into historical backfilled snapshots (eff_as_of < today).
    is_live_run = eff_as_of >= today_iso
    interims: dict[str, dict[str, Any] | None] = {}
    if refresh_cn_interim and is_live_run:
        cn_only = {sym: led for sym, led in ledgers.items() if _infer_market(sym, led) == "CN"}
        if cn_only:
            interims.update(fetch_cn_latest_interims_batch(cn_only, as_of=eff_as_of))

    if refresh_global_interim and is_live_run:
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
                    if inter is not None:
                        interims[s] = inter

    live_prices: dict[str, float | None] = {}
    if refresh_live_prices and ledgers and is_live_run:
        cn_syms = [sym for sym, led in ledgers.items() if _infer_market(sym, led) == "CN"]
        if cn_syms:
            live_prices.update(fetch_cn_live_prices_batch(cn_syms, as_of=eff_as_of))
        fallback_items = [
            (sym, _infer_market(sym, led))
            for sym, led in ledgers.items()
            if sym not in live_prices
        ]
        if fallback_items:
            def _fetch_px(item: tuple[str, str]) -> tuple[str, float | None]:
                s, m = item
                return s, fetch_yahoo_live_price(s, m)

            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
                for s, px in ex.map(_fetch_px, fallback_items):
                    if px is not None:
                        live_prices[s] = px

    records: list[dict[str, Any]] = []
    peak_warnings: list[dict[str, Any]] = []
    watchlist_rows: list[dict[str, Any]] = []
    failed_symbols: list[dict[str, str]] = []
    ks_counts = {"PASS": 0, "WATCH": 0, "REDUCE": 0, "VETO": 0}
    grade_counts = {"A": 0, "B": 0, "C": 0, "D": 0}

    for sym, led in sorted(ledgers.items()):
        try:
            mkt = _infer_market(sym, led)
            working = _attach_interim_if_newer(led, interims.get(sym))
            facts = ledger_to_fqe_facts(working, decision_at=eff_as_of)
            facts["as_of_date"] = eff_as_of
            fqe_res = evaluate_fqe(facts)
            vp = fqe_res.get("verdict") or {}
            grade = (vp.get("verdict") or {}).get("grade")
            score = round(safe_float((vp.get("scores") or {}).get("overall"), 0.0), 3)
            ks_res = aggregate_kill_switch(fqe_verdict=vp)
            action = ks_res.get("action")
            rfs = [
                rf.get("rule_id")
                for rf in (vp.get("red_flags") or [])
                if isinstance(rf, dict) and rf.get("rule_id")
            ]
        except Exception as exc:
            failed_symbols.append({"symbol": sym, "error": f"{type(exc).__name__}: {exc}"})
            continue

        if action in ks_counts:
            ks_counts[action] += 1
        if grade in grade_counts:
            grade_counts[grade] += 1

        md = working.get("market_data") or {}
        vt = val_targets.get(sym) or val_targets.get(strip_exchange_suffix(sym)) or {}
        target_px = _finite_float(vt.get("target_price"))
        if target_px is None:
            target_px = _finite_float(md.get("target_price"))
        val_as_of = str(vt.get("valuation_as_of") or md.get("valuation_as_of") or "").strip()[:10]
        latest_pub_date = max(
            (
                str(p.get("published_date") or p.get("known_at") or "")[:10]
                for p in (working.get("periods") or [])
                if isinstance(p, dict)
            ),
            default="",
        )
        target_price_stale = False
        target_price_stale_reason = ""
        if val_as_of:
            if latest_pub_date and val_as_of < latest_pub_date:
                target_price_stale = True
                target_price_stale_reason = f"存在新财报 ({latest_pub_date} > 目标价基准 {val_as_of})"
            else:
                try:
                    _eff_d, _val_d = parse_iso_date(eff_as_of), parse_iso_date(val_as_of)
                    if _eff_d is None or _val_d is None:
                        raise ValueError('invalid date')
                    age_days = (_eff_d - _val_d).days
                    if age_days > 120:
                        target_price_stale = True
                        target_price_stale_reason = f"目标价超过 120 天未复核 ({age_days} 天)"
                except ValueError:
                    pass
        live_px = _finite_float(live_prices.get(sym))
        if live_px is None:
            live_px = _finite_float(md.get("price"))

        try:
            pw = _evaluate_mid_cycle_warning(sym, working, as_of=eff_as_of, raw_target_price=target_px)
        except Exception as exc_pw:
            failed_symbols.append({"symbol": sym, "error": f"mid_cycle_warning: {type(exc_pw).__name__}: {exc_pw}"})
            pw = None
        effective_target_px = target_px
        if pw:
            peak_warnings.append(pw)
            mc_tp = _finite_float(pw.get("mid_cycle_target_price"))
            if target_px is not None and mc_tp is not None:
                effective_target_px = mc_tp

        try:
            thesis_eval = _evaluate_thesis_monitoring(
                working,
                ledger_dir_map.get(sym),
                kill_switch_action=str(action or "PASS"),
                as_of=eff_as_of,
            )
        except Exception as exc_th:
            failed_symbols.append({"symbol": sym, "error": f"thesis_monitoring: {type(exc_th).__name__}: {exc_th}"})
            thesis_eval = {}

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
            "valuation_as_of": val_as_of or None,
            "target_price_stale": target_price_stale,
            "target_price_stale_reason": target_price_stale_reason,
            "upside_pct": upside_pct,
            "live_price_refreshed": sym in live_prices,
            "fqe_grade": grade,
            "fqe_score": score,
            "kill_switch": action,
            "red_flags": rfs,
            "interim_date": (interims.get(sym) or {}).get("report_date") if isinstance(interims.get(sym), dict) else None,
            "thesis_state": thesis_eval["thesis_state"] if thesis_eval else None,
            "thesis_triggers": thesis_eval["thesis_triggers"] if thesis_eval else [],
        }
        records.append(rec)
        if sym in watchlist_set or strip_exchange_suffix(sym) in watchlist_set:
            watchlist_rows.append(rec)

    prev_as_of, prev_records = _find_previous_snapshot(snap_path, eff_as_of)
    diff_result = compute_snapshot_diff(prev_records, records, upside_trigger_pct=upside_trigger_pct)
    counts = {"kill_switch": ks_counts, "fqe_grade": grade_counts}
    interims_refreshed = sum(1 for v in interims.values() if isinstance(v, dict) and v.get("report_date"))

    diff_md = render_diff_markdown(
        diff_result,
        peak_warnings,
        as_of=eff_as_of,
        prev_as_of=prev_as_of,
        summary_counts=counts,
        watchlist_rows=watchlist_rows,
        live_prices_refreshed=len(live_prices),
        interims_refreshed=interims_refreshed,
        failed_symbols=failed_symbols,
    )
    _append_observation_log(
        snap_path,
        as_of=eff_as_of,
        diff_result=diff_result,
        summary_counts=counts,
        live_prices_refreshed=len(live_prices),
        interims_refreshed=interims_refreshed,
    )

    snapshot_payload = {
        "as_of": eff_as_of,
        "prev_as_of": prev_as_of,
        "total_stocks": len(records),
        "failed_count": len(failed_symbols),
        "failed_symbols": failed_symbols,
        "live_prices_refreshed": len(live_prices),
        "interims_refreshed": interims_refreshed,
        "counts": counts,
        "peak_warnings_count": len(peak_warnings),
        "peak_warnings": peak_warnings,
        "watchlist_count": len(watchlist_rows),
        "diff_summary": {
            "newly_entered_pass_watch": len(diff_result["newly_entered_pass_watch"]),
            "deteriorated_to_reduce_veto": len(diff_result["deteriorated_to_reduce_veto"]),
            "new_upside_triggers": len(diff_result["new_upside_triggers"]),
            "stale_target_warnings": len(diff_result.get("stale_target_warnings") or []),
            "grade_changes": len(diff_result["grade_changes"]),
            "thesis_falsifications": len(diff_result.get("thesis_falsifications") or []),
        },
        "records": records,
    }
    snap_file = snap_path / f"snapshot_{eff_as_of}.json"
    latest_file = snap_path / "latest_snapshot.json"
    diff_file = snap_path / f"diff_{eff_as_of}.md"
    atomic_write_json(snap_file, snapshot_payload)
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
        atomic_write_json(latest_file, snapshot_payload)
    atomic_write_text(diff_file, diff_md)

    return {
        "as_of": eff_as_of,
        "prev_as_of": prev_as_of,
        "total_stocks": len(records),
        "failed_symbols": failed_symbols,
        "live_prices_refreshed": len(live_prices),
        "interims_refreshed": interims_refreshed,
        "counts": counts,
        "peak_warnings_count": len(peak_warnings),
        "watchlist_count": len(watchlist_rows),
        "diff": diff_result,
        "snapshot_file": str(snap_file),
        "diff_markdown_file": str(diff_file),
        "observation_log_file": str(snap_path / "observation_log.md"),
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
    parser.add_argument("--watchlist", default=None, help="Optional comma-separated symbols or watchlist JSON/txt file")
    parser.add_argument("--as-of", default=None, help="Override snapshot date (YYYY-MM-DD)")
    parser.add_argument("--no-refresh-cn-interim", action="store_true", help="Skip live CN A-share interim refresh")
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
        refresh_cn_interim=not args.no_refresh_cn_interim,
        refresh_global_interim=not args.no_refresh_interim,
        refresh_live_prices=not args.no_refresh_prices,
        upside_trigger_pct=args.upside_trigger,
    )
    print(res["diff_markdown"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
