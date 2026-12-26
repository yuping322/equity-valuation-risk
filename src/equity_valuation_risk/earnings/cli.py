"""CLI entrypoint for `evr earnings` (score / rank / scan)."""

from __future__ import annotations

from equity_valuation_risk.common.numerics import shanghai_today
import argparse
import sys
from collections.abc import Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any

from equity_valuation_risk.earnings.domain.models import (
    EarningsEventSnapshot,
    EvaluationOutcome,
)
from equity_valuation_risk.earnings.domain.scorer import ExpectationGapScorer
from equity_valuation_risk.earnings.storage.lixinger_provider import (
    LixingerEarningsProvider,
)
from equity_valuation_risk.earnings.storage.local_file_provider import (
    load_snapshots_from_file,
)
from equity_valuation_risk.earnings.storage.snapshot_store import SnapshotStore


def grade_from_score(score: float, status: str) -> str:
    if status == "VETOED":
        return "VETO"
    if status == "BELOW_THRESHOLD":
        return "D"
    if score >= 70.0:
        return "A"
    if score >= 55.0:
        return "B"
    return "C"


def _emit_json(payload: Any, out_path: str | None) -> None:
    from equity_valuation_risk.common.numerics import atomic_write_text, strict_json_dumps
    text = strict_json_dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if out_path:
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(dest, text)
    else:
        print(text, end="")


def _serialize_outcome(
    outcome: EvaluationOutcome,
    *,
    meta: dict[str, Any],
    topk: int,
) -> dict[str, Any]:
    top_passed = outcome.passed[:topk]
    return {
        "meta": meta,
        "candidates": [
            {
                "stock_code": c.snapshot.stock_code,
                "stock_name": c.snapshot.stock_name,
                "report_period": c.snapshot.report_period,
                "final_score": c.final_score,
                "gap_magnitude": round(c.gap_magnitude_raw, 4),
                "forensics_score": c.forensics_score,
                "weight_cap": c.weight_cap,
                "gate_action": c.gate_result.action.value,
                "gate_reasons": c.gate_result.reasons,
                "risk_tags": c.gate_result.risk_tags,
                "details": c.details,
            }
            for c in top_passed
        ],
        "vetoed": [
            {
                "stock_code": v.snapshot.stock_code,
                "stock_name": v.snapshot.stock_name,
                "stage": v.stage,
                "gap_magnitude": round(v.gap_magnitude_raw, 4),
                "gate_action": v.gate_result.action.value,
                "gate_reasons": v.gate_result.reasons,
                "risk_tags": v.gate_result.risk_tags,
            }
            for v in outcome.vetoed
        ],
        "below_threshold": [
            {
                "stock_code": b.snapshot.stock_code,
                "stock_name": b.snapshot.stock_name,
                "gap_magnitude": round(b.gap_magnitude_raw, 4),
                "forensics_score": b.forensics_score,
                "gate_action": b.gate_result.action.value,
            }
            for b in outcome.below_threshold
        ],
    }


def _cmd_score(args: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="evr earnings score",
        description="Score a single stock earnings expectation-gap event.",
    )
    parser.add_argument("--symbol", required=True, help="Stock code, e.g. 600519.SH")
    parser.add_argument("--name", default=None, help="Optional stock name")
    parser.add_argument("--report-period", default="20251231", help="Report period, e.g. 20251231")
    parser.add_argument(
        "--mode",
        choices=("fundamental", "full"),
        default="fundamental",
        help="fundamental=纯主观基本面模式（默认），full=全量模式（含短线门禁）",
    )
    parser.add_argument("--guidance-mid", type=float, required=True, help="Forecast net profit midpoint (万元)")
    parser.add_argument("--deducted-np-mid", type=float, default=None, help="Forecast deducted net profit midpoint (万元)")
    parser.add_argument("--cons-fy0", type=float, default=None, help="Consensus net profit (万元)")
    parser.add_argument("--implied-anchor", type=float, default=None, help="Fallback anchor net profit (万元)")
    parser.add_argument("--np-yoy", type=float, default=0.0, help="Forecast net profit YoY (decimal, e.g. 0.40)")
    parser.add_argument("--deducted-np-yoy", type=float, default=None, help="Forecast deducted net profit YoY")
    parser.add_argument("--analyst-count", type=int, default=5, help="Analyst coverage count")
    parser.add_argument("--consensus-age-days", type=int, default=15, help="Days since last consensus update")
    parser.add_argument("--valuation-percentile", type=float, default=None, help="Historical valuation percentile [0, 1]")
    parser.add_argument("--revision-up-diffusion", type=float, default=None, help="Consensus upward revision diffusion [0, 1]")

    parser.add_argument("--ocf-to-np", type=float, default=None, help="TTM OCF / Net Profit")
    parser.add_argument("--ar-minus-rev-yoy", type=float, default=None, help="AR YoY - Revenue YoY")
    parser.add_argument("--goodwill-to-equity", type=float, default=None, help="Goodwill / Parent Equity")
    parser.add_argument("--inventory-days-yoy", type=float, default=None, help="Inventory days YoY change")

    parser.add_argument("--pre-10d-ret", type=float, default=0.0)
    parser.add_argument("--open-day-ret", type=float, default=0.03)
    parser.add_argument("--gap-ret", type=float, default=0.01)
    parser.add_argument("--intraday-ret", type=float, default=0.02)
    parser.add_argument("--upper-shadow", type=float, default=0.3)
    parser.add_argument("--vol-ratio-20d", type=float, default=1.5)
    parser.add_argument("--one-word-limit-up", action="store_true")
    parser.add_argument("--on-lhb", action="store_true")
    parser.add_argument("--lhb-inst-buy", action="store_true")
    parser.add_argument("--lhb-inst-sell", action="store_true")
    parser.add_argument("--lhb-net-buy", type=float, default=0.0)

    parser.add_argument("--min-gap", type=float, default=0.05)
    parser.add_argument("--disable-forensics", action="store_true")
    parser.add_argument("--out", default=None, help="Optional output JSON file path")
    ns = parser.parse_args(args)

    today = shanghai_today()
    ev = EarningsEventSnapshot(
        stock_code=ns.symbol,
        stock_name=ns.name or ns.symbol,
        notice_datetime=datetime.combine(today, datetime.min.time()),
        t0_trade_date=today,
        report_period=ns.report_period,
        forecast_np_mid=ns.guidance_mid,
        forecast_np_yoy=ns.np_yoy,
        forecast_deducted_np_yoy=ns.deducted_np_yoy,
        forecast_deducted_np_mid=ns.deducted_np_mid,
        consensus_np=ns.cons_fy0,
        analyst_count=ns.analyst_count,
        days_since_consensus_update=ns.consensus_age_days,
        implied_anchor_np=ns.implied_anchor,
        revision_up_diffusion=ns.revision_up_diffusion,
        valuation_percentile=ns.valuation_percentile,
        pre_10d_return=ns.pre_10d_ret,
        t0_open_gap=ns.gap_ret,
        t0_intraday_return=ns.intraday_ret,
        t0_close_return=ns.open_day_ret,
        t0_upper_shadow_ratio=ns.upper_shadow,
        t0_vol_ratio_20d=ns.vol_ratio_20d,
        t0_is_limit_up_one_word=ns.one_word_limit_up,
        on_lhb=ns.on_lhb,
        lhb_inst_buy_exists=ns.lhb_inst_buy,
        lhb_inst_sell_exists=ns.lhb_inst_sell,
        lhb_net_buy_amount=ns.lhb_net_buy,
        ttm_ocf_to_np=ns.ocf_to_np,
        ar_yoy_minus_rev_yoy=ns.ar_minus_rev_yoy,
        goodwill_to_equity=ns.goodwill_to_equity,
        inventory_days_yoy=ns.inventory_days_yoy,
    )

    scorer = ExpectationGapScorer(
        enable_forensics=not ns.disable_forensics,
        mode=ns.mode,
        min_gap_threshold=ns.min_gap,
    )
    outcome = scorer.evaluate_all([ev])

    if outcome.passed:
        c = outcome.passed[0]
        output = {
            "symbol": c.snapshot.stock_code,
            "stock_name": c.snapshot.stock_name,
            "mode": ns.mode,
            "status": "PASSED",
            "grade": grade_from_score(c.final_score, "PASSED"),
            "final_score": c.final_score,
            "gap_magnitude": round(c.gap_magnitude_raw, 4),
            "forensics_score": c.forensics_score,
            "weight_cap": c.weight_cap,
            "gate_action": c.gate_result.action.value,
            "gate_reasons": c.gate_result.reasons,
            "risk_tags": c.gate_result.risk_tags,
            "details": c.details,
        }
    elif outcome.vetoed:
        v = outcome.vetoed[0]
        output = {
            "symbol": v.snapshot.stock_code,
            "stock_name": v.snapshot.stock_name,
            "mode": ns.mode,
            "status": "VETOED",
            "grade": "VETO",
            "stage": v.stage,
            "final_score": 0.0,
            "gap_magnitude": round(v.gap_magnitude_raw, 4),
            "forensics_score": v.forensics_score,
            "gate_action": v.gate_result.action.value,
            "gate_reasons": v.gate_result.reasons,
            "risk_tags": v.gate_result.risk_tags,
        }
    else:
        b = outcome.below_threshold[0]
        output = {
            "symbol": b.snapshot.stock_code,
            "stock_name": b.snapshot.stock_name,
            "mode": ns.mode,
            "status": "BELOW_THRESHOLD",
            "grade": "D",
            "final_score": 0.0,
            "gap_magnitude": round(b.gap_magnitude_raw, 4),
            "forensics_score": b.forensics_score,
            "gate_action": b.gate_result.action.value,
            "gate_reasons": b.gate_result.reasons,
            "risk_tags": b.gate_result.risk_tags,
        }

    _emit_json(output, ns.out)
    return 0


def _cmd_rank(args: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="evr earnings rank",
        description="Evaluate and rank earnings expectation-gap events from JSON or CSV.",
    )
    parser.add_argument("--input", required=True, help="Input JSON or CSV file path")
    parser.add_argument(
        "--mode",
        choices=("fundamental", "full"),
        default="fundamental",
        help="fundamental=纯主观基本面模式（默认），full=全量模式（含短线门禁）",
    )
    parser.add_argument("--min-gap", type=float, default=0.05, help="Minimum expectation gap threshold")
    parser.add_argument("--topk", type=int, default=20, help="Max passed candidates to return")
    parser.add_argument("--disable-forensics", action="store_true", help="Disable financial forensics gate")
    parser.add_argument("--save-dir", default=None, help="Optional directory to persist snapshot & signal artifacts")
    parser.add_argument("--out", default=None, help="Optional output JSON file path")
    ns = parser.parse_args(args)

    events = load_snapshots_from_file(ns.input)
    scorer = ExpectationGapScorer(
        enable_forensics=not ns.disable_forensics,
        mode=ns.mode,
        min_gap_threshold=ns.min_gap,
    )
    outcome = scorer.evaluate_all(events)

    if ns.save_dir and events:
        store = SnapshotStore(base_dir=ns.save_dir)
        trade_d = events[0].t0_trade_date if isinstance(events[0].t0_trade_date, date) else shanghai_today()
        store.save_daily_snapshots(trade_d, events)
        store.save_daily_signals(
            trade_d,
            outcome.passed[: ns.topk],
            vetoed=outcome.vetoed,
            below_threshold=outcome.below_threshold,
            mode=ns.mode,
        )

    payload = _serialize_outcome(
        outcome,
        meta={
            "input": str(Path(ns.input)),
            "mode": ns.mode,
            "total_events": len(events),
            "passed_count": len(outcome.passed),
            "vetoed_count": len(outcome.vetoed),
            "below_threshold_count": len(outcome.below_threshold),
            "min_gap": ns.min_gap,
        },
        topk=ns.topk,
    )
    _emit_json(payload, ns.out)
    return 0


def _cmd_scan(args: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="evr earnings scan",
        description="Fetch live earnings preannouncements via AkShare + Lixinger and rank candidates.",
    )
    parser.add_argument("--period", required=True, help="Report period, e.g. 20251231 or 20260930")
    parser.add_argument("--limit", type=int, default=100, help="Max stocks to fetch (default: 100)")
    parser.add_argument("--stocks", default=None, help="Optional comma-separated watchlist codes")
    parser.add_argument("--token", default=None, help="Optional explicit Lixinger OpenAPI token")
    parser.add_argument(
        "--mode",
        choices=("fundamental", "full"),
        default="fundamental",
        help="fundamental=纯主观基本面模式（默认），full=全量模式",
    )
    parser.add_argument("--min-gap", type=float, default=0.05, help="Minimum expectation gap threshold")
    parser.add_argument("--topk", type=int, default=20, help="Max passed candidates to return")
    parser.add_argument("--include-b-shares", action="store_true", help="Include 200xxx/900xxx B-shares")
    parser.add_argument("--disable-forensics", action="store_true", help="Disable financial forensics gate")
    parser.add_argument("--save-dir", default=None, help="Optional directory to persist snapshot & signal artifacts")
    parser.add_argument("--out", default=None, help="Optional output JSON file path")
    ns = parser.parse_args(args)

    stock_list = [s.strip() for s in ns.stocks.split(",") if s.strip()] if ns.stocks else None
    provider = LixingerEarningsProvider(lixinger_token=ns.token)
    events = provider.fetch_forecast_batch(
        period=ns.period,
        limit=ns.limit,
        stock_codes=stock_list,
        exclude_b_shares=not ns.include_b_shares,
    )
    scorer = ExpectationGapScorer(
        enable_forensics=not ns.disable_forensics,
        mode=ns.mode,
        min_gap_threshold=ns.min_gap,
    )
    outcome = scorer.evaluate_all(events)

    if ns.save_dir and events:
        store = SnapshotStore(base_dir=ns.save_dir)
        trade_d = shanghai_today()
        store.save_daily_snapshots(trade_d, events)
        store.save_daily_signals(
            trade_d,
            outcome.passed[: ns.topk],
            vetoed=outcome.vetoed,
            below_threshold=outcome.below_threshold,
            mode=ns.mode,
        )

    payload = _serialize_outcome(
        outcome,
        meta={
            "period": ns.period,
            "mode": ns.mode,
            "total_events": len(events),
            "passed_count": len(outcome.passed),
            "vetoed_count": len(outcome.vetoed),
            "below_threshold_count": len(outcome.below_threshold),
            "min_gap": ns.min_gap,
            "lixinger_token_configured": bool(provider.token),
        },
        topk=ns.topk,
    )
    _emit_json(payload, ns.out)
    return 0


def _print_help() -> None:
    print(
        "Usage: evr earnings {score|rank|scan} [args...]\n"
        "  score   Score a single stock earnings expectation-gap event\n"
        "  rank    Evaluate and rank earnings events from a local JSON or CSV file\n"
        "  scan    Fetch live earnings preannouncements (AkShare + Lixinger) and rank candidates"
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in {"-h", "--help"}:
        _print_help()
        return 0

    sub, rest = args[0], args[1:]
    if sub == "score":
        return _cmd_score(rest)
    if sub == "rank":
        return _cmd_rank(rest)
    if sub == "scan":
        return _cmd_scan(rest)

    print(
        f"Unknown earnings subcommand: {sub!r}. Use 'score', 'rank', or 'scan'.",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
