#!/usr/bin/env python3
"""Backward-compatible thin wrapper delegating to orchestrator/runner.py."""

from __future__ import annotations

import argparse

from equity_valuation_risk.common.numerics import strict_json_dumps
from datetime import datetime, timezone

from equity_valuation_risk.risk_monitor.orchestrator.report_renderer import render_clearance_markdown
from equity_valuation_risk.risk_monitor.orchestrator.runner import (
    AkShareAdapter,
    LixingerAdapter,
    OrchestratorConfig,
    RiskMonitorOrchestrator,
    TTLCache,
    parse_watchlist,
)


def dispatch(
    mode: str,
    watchlist: list[str],
    as_of_date: str,
    event_sources: list[str] | None = None,
    plan_only: bool = True,
    offline: bool = False,
) -> dict:
    """Delegate dispatch calls to the unified RiskMonitorOrchestrator."""
    cache: TTLCache | None = None
    try:
        if offline:
            cache = TTLCache(":memory:")
            orch = RiskMonitorOrchestrator(
                lixinger=LixingerAdapter(cache=cache, enabled=False),
                akshare=AkShareAdapter(cache=cache, enabled=False),
            )
        else:
            orch = RiskMonitorOrchestrator()
        cfg = OrchestratorConfig(
            command="event-update" if event_sources else "scan",
            watchlist=watchlist,
            as_of_date=as_of_date,
            mode=mode,
            event_sources=event_sources or ["announcement", "news", "market_anomaly"],
            state_db=":memory:",
            plan_only=plan_only,
        )
        return orch.run(cfg)
    finally:
        if cache is not None:
            cache.close()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Risk Monitor Dispatcher (delegates to orchestrator/runner.py)"
    )
    parser.add_argument(
        "--mode",
        choices=["legacy_only", "hybrid", "engine_only"],
        default="engine_only",
    )
    parser.add_argument("--watchlist", required=True)
    parser.add_argument(
        "--as-of-date",
        default=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
    )
    parser.add_argument("--event-sources")
    parser.add_argument("--output-format", choices=["json", "markdown"], default="json")
    parser.add_argument(
        "--execute",
        action="store_true",
        help="执行真实数据驱动扫描（默认仅生成执行计划以保持旧CLI兼容）",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="离线模式：跳过外部API拉取",
    )
    args = parser.parse_args()

    sources = [s.strip() for s in args.event_sources.split(",")] if args.event_sources else None
    result = dispatch(
        mode=args.mode,
        watchlist=parse_watchlist(args.watchlist),
        as_of_date=args.as_of_date,
        event_sources=sources,
        plan_only=not args.execute,
        offline=args.offline,
    )

    if args.output_format == "markdown" and args.execute:
        print(render_clearance_markdown(result))
    else:
        print(strict_json_dumps(result))
    return 0 if result.get("status") in {"plan_generated", "completed"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
