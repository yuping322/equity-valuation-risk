#!/usr/bin/env python3
"""FastMCP-compatible tool wrappers for exposing risk-monitor in mcp/server.py."""

from __future__ import annotations

from equity_valuation_risk.common.numerics import strict_json_dumps

from datetime import datetime, timezone
from typing import Any

from equity_valuation_risk.risk_monitor.data.akshare_adapter import AkShareAdapter
from equity_valuation_risk.risk_monitor.data.lixinger_adapter import LixingerAdapter
from equity_valuation_risk.risk_monitor.orchestrator.report_renderer import render_clearance_markdown
from equity_valuation_risk.risk_monitor.orchestrator.runner import (
    DEFAULT_STATE_DB,
    OrchestratorConfig,
    RiskMonitorOrchestrator,
    parse_portfolio,
)


def risk_monitor_scan(
    watchlist: list[str],
    as_of_date: str | None = None,
    mode: str = "engine_only",
    portfolio: dict[str, Any] | None = None,
    output_format: str = "json",
    state_db: str = str(DEFAULT_STATE_DB),
    offline: bool = False,
) -> dict[str, Any] | str:
    """Run full risk-clearance scan on a stock watchlist."""
    eff_date = as_of_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    orch = RiskMonitorOrchestrator(
        lixinger=LixingerAdapter(query_fn=(lambda ep, p: {'code': 1, 'data': []}) if offline else None),
        akshare=AkShareAdapter(enabled=not offline),
    )
    holdings = parse_portfolio(strict_json_dumps(portfolio, indent=None)) if portfolio else {}
    res = orch.run(
        OrchestratorConfig(
            command="scan",
            watchlist=watchlist,
            as_of_date=eff_date,
            mode=mode,
            portfolio=holdings,
            state_db=state_db,
        )
    )
    return render_clearance_markdown(res) if output_format == "markdown" else res


def risk_monitor_event_update(
    watchlist: list[str],
    as_of_date: str | None = None,
    event_window: str = "24h",
    event_sources: list[str] | None = None,
    output_format: str = "json",
    state_db: str = str(DEFAULT_STATE_DB),
    offline: bool = False,
) -> dict[str, Any] | str:
    """Run incremental post-trade event-driven risk update."""
    eff_date = as_of_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    orch = RiskMonitorOrchestrator(
        lixinger=LixingerAdapter(query_fn=(lambda ep, p: {'code': 1, 'data': []}) if offline else None),
        akshare=AkShareAdapter(enabled=not offline),
    )
    res = orch.run(
        OrchestratorConfig(
            command="event-update",
            watchlist=watchlist,
            as_of_date=eff_date,
            mode="engine_only",
            event_window=event_window,
            event_sources=event_sources or ["announcement", "news", "market_anomaly"],
            state_db=state_db,
        )
    )
    return render_clearance_markdown(res) if output_format == "markdown" else res
