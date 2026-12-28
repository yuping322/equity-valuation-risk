"""Lightweight price-refresh workflow locking confirmed WACC and operating forecasts.

Implements §5.4 ("price_refresh" mode): updates market price / market cap only,
locks prior snapshot WACC so EPV stays unchanged, recomputes margin of safety and
implied 5Y FCF CAGR, persists a new immutable snapshot, and refreshes
``integrated/one_page_summary.md``.
"""

from __future__ import annotations

from equity_valuation_risk.common.numerics import shanghai_today_iso
import copy
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from equity_valuation_risk.common.numerics import (
    atomic_write_json,
    atomic_write_text,
    finite_float,
    strip_exchange_suffix,
)
from equity_valuation_risk.research.case_inputs import load_case_qualitative_facts
from equity_valuation_risk.research.event_store import ResearchEventStore
from equity_valuation_risk.research.review import _discover_case_dirs, render_one_page_summary_zh
from equity_valuation_risk.research.snapshot import ResearchRequest, build_research_snapshot


def _lookup_price_override(
    symbol: str,
    price_overrides: Mapping[str, float] | None,
) -> float | None:
    if not price_overrides:
        return None
    sym_u = str(symbol or "").strip().upper()
    bare = strip_exchange_suffix(sym_u)
    for key in (sym_u, bare, f"CN:{sym_u}", f"CN:{bare}"):
        if key in price_overrides:
            return finite_float(price_overrides[key])
    for raw_k, raw_v in price_overrides.items():
        if strip_exchange_suffix(str(raw_k).strip().upper()) == bare:
            return finite_float(raw_v)
    return None


def _render_price_refresh_markdown(
    *,
    as_of: str,
    refreshed: Sequence[Mapping[str, Any]],
    skipped: Sequence[Mapping[str, Any]],
) -> str:
    lines: list[str] = [
        f"# 股价刷新摘要（{as_of}）",
        "",
        f"- **已刷新**：{len(refreshed)} 支 ｜ **已跳过**：{len(skipped)} 支",
        "",
        "| 标的 | 旧价 | 新价 | 锁定 WACC | 每股 EPV（前后） | 安全边际（vs EPV） | 隐含 5Y FCF 增速 |",
        "|---|---:|---:|---:|---|---:|---:|",
    ]
    for row in refreshed:
        prev_p = f"{row['previous_price']:.2f}" if row.get("previous_price") is not None else "N/A"
        curr_p = f"{row['current_price']:.2f}" if row.get("current_price") is not None else "N/A"
        wacc_s = f"{row['wacc_locked'] * 100:.2f}%" if row.get("wacc_locked") is not None else "N/A"
        p_epv = f"{row['previous_epv_per_share']:.2f}" if row.get("previous_epv_per_share") is not None else "N/A"
        c_epv = f"{row['current_epv_per_share']:.2f}" if row.get("current_epv_per_share") is not None else "N/A"
        mos_s = f"{row['margin_of_safety_pct'] * 100:.2f}%" if row.get("margin_of_safety_pct") is not None else "N/A"
        imp_s = f"{row['implied_5y_fcf_cagr'] * 100:.2f}%" if row.get("implied_5y_fcf_cagr") is not None else "N/A"
        lines.append(
            f"| `{row['symbol']}` | {prev_p} | {curr_p} | {wacc_s} | {p_epv} → {c_epv} | {mos_s} | {imp_s} |"
        )
    if skipped:
        lines.extend(["", "## 已跳过"])
        for sk in skipped:
            lines.append(f"- `{sk.get('case_dir', '')}`：{sk.get('reason', '')}")
    return "\n".join(lines) + "\n"


def refresh_case_prices(
    case_dirs: Sequence[str | Path],
    *,
    as_of: str | None = None,
    state_dir: str | Path | None = None,
    price_overrides: Mapping[str, float] | None = None,
    provider: Any | None = None,
    update_summary: bool = True,
) -> dict[str, Any]:
    """Refresh market price across research cases in ``price_refresh`` mode (locked WACC)."""
    eff_as_of = (as_of or shanghai_today_iso())[:10]
    discovered = _discover_case_dirs(case_dirs)
    refreshed: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    shared_store = ResearchEventStore(state_dir) if state_dir is not None else None

    for cdir in discovered:
        led_path = cdir / "ledger.json"
        if not led_path.is_file():
            skipped.append({"case_dir": str(cdir), "reason": "missing ledger.json"})
            continue

        try:
            ledger_data = json.loads(led_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            skipped.append({"case_dir": str(cdir), "reason": f"corrupt ledger.json: {exc}"})
            continue
        if not isinstance(ledger_data, dict):
            skipped.append({"case_dir": str(cdir), "reason": "invalid ledger.json"})
            continue

        sym = str(ledger_data.get("symbol") or cdir.name).strip().upper()
        inst_id = str(ledger_data.get("instrument_id") or f"CN:{sym}")
        old_mkt = dict(ledger_data.get("market_data") or {})
        old_price = finite_float(old_mkt.get("price"))

        new_price = _lookup_price_override(sym, price_overrides)
        if new_price is None and provider is not None:
            try:
                fetched = provider.fetch_ledger(sym, as_of=eff_as_of, lookback_years=1)
                new_price = finite_float((fetched.get("market_data") or {}).get("price"))
            except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
                skipped.append({"case_dir": str(cdir), "symbol": sym, "reason": f"price fetch error: {exc}"})
                continue

        if new_price is None or new_price <= 0.0:
            skipped.append({"case_dir": str(cdir), "symbol": sym, "reason": "no valid price available"})
            continue

        updated_ledger = copy.deepcopy(ledger_data)
        updated_ledger["as_of"] = eff_as_of
        new_mkt = dict(updated_ledger.get("market_data") or {})
        new_mkt["as_of"] = eff_as_of
        new_mkt["price"] = new_price
        shares = finite_float(new_mkt.get("shares_outstanding"))
        if shares is not None and shares > 0.0:
            new_mkt["market_cap"] = new_price * shares
        updated_ledger["market_data"] = new_mkt

        store = shared_store if shared_store is not None else ResearchEventStore(cdir / "archive")
        prev_row = store.get_latest_official_snapshot_row(inst_id)
        prev_snap = store.load_snapshot_payload(prev_row["snapshot_id"]) if prev_row else None
        prev_wacc: float | None = None
        prev_epv: float | None = None
        prev_forecast: dict[str, Any] | None = None
        prev_stress: list[dict[str, Any]] | None = None
        prev_thesis: list[dict[str, Any]] | None = None
        prev_invs: list[dict[str, Any]] | None = None
        if isinstance(prev_snap, dict):
            prev_exp = (prev_snap.get("verdict") or {}).get("expectations") or {}
            prev_wacc = finite_float(prev_exp.get("wacc_used"))
            prev_epv = finite_float(prev_exp.get("clean_epv_per_share"))
            raw_mods = prev_snap.get("modules")
            prev_mods: dict[str, Any] = raw_mods if isinstance(raw_mods, dict) else {}
            fc_metrics = (prev_mods.get("forecast") or {}).get("metrics")
            if isinstance(fc_metrics, dict):
                prev_forecast = dict(fc_metrics)
            st_outcomes = ((prev_mods.get("stress_tests") or {}).get("metrics") or {}).get("outcomes")
            if isinstance(st_outcomes, list):
                prev_stress = [dict(x) for x in st_outcomes if isinstance(x, dict)]
            th_evals = ((prev_mods.get("thesis_monitoring") or {}).get("metrics") or {}).get("evaluations")
            if isinstance(th_evals, list):
                prev_thesis = [dict(x) for x in th_evals if isinstance(x, dict)]
            if isinstance(prev_snap.get("investigations"), list):
                prev_invs = [dict(x) for x in prev_snap["investigations"] if isinstance(x, dict)]

        qual_facts = load_case_qualitative_facts(cdir)
        req = ResearchRequest(
            instrument_id=inst_id,
            decision_at=eff_as_of,
            mode="price_refresh",
            previous_snapshot_id=prev_row["snapshot_id"] if prev_row else None,
            fixed_wacc=prev_wacc if (prev_wacc is not None and prev_wacc > 0.0) else None,
        )
        snap = build_research_snapshot(
            req,
            updated_ledger,
            qualitative_facts=qual_facts,
            previous_snapshot=prev_snap,
            status="official",
            investigations=prev_invs,
            forecast_bundle=prev_forecast,
            stress_test_results=prev_stress,
            thesis_evaluations=prev_thesis,
        )
        latest_rp = str(
            (snap.verdict.get("data_lineage") or {}).get("latest_report_period") or eff_as_of
        )
        store.register_snapshot(snap, report_period=latest_rp, promote_official=True)
        atomic_write_json(led_path, updated_ledger)

        if update_summary:
            int_dir = cdir / "integrated"
            int_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_text(
                int_dir / "one_page_summary.md",
                render_one_page_summary_zh(snap),
            )

        curr_exp = snap.verdict.get("expectations") or {}
        refreshed.append(
            {
                "case_dir": str(cdir),
                "symbol": sym,
                "snapshot_id": snap.snapshot_id,
                "previous_price": old_price,
                "current_price": new_price,
                "wacc_locked": finite_float(curr_exp.get("wacc_used")),
                "previous_epv_per_share": prev_epv,
                "current_epv_per_share": finite_float(curr_exp.get("clean_epv_per_share")),
                "margin_of_safety_pct": finite_float(curr_exp.get("margin_of_safety_pct")),
                "implied_5y_fcf_cagr": finite_float(curr_exp.get("implied_5y_fcf_cagr")),
            }
        )

    md_text = _render_price_refresh_markdown(
        as_of=eff_as_of,
        refreshed=refreshed,
        skipped=skipped,
    )
    return {
        "schema_version": "evr.price_refresh.v1",
        "as_of": eff_as_of,
        "refreshed_count": len(refreshed),
        "skipped_count": len(skipped),
        "refreshed": refreshed,
        "skipped": skipped,
        "markdown": md_text,
    }


__all__ = ["refresh_case_prices"]
