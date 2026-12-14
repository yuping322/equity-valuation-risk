#!/usr/bin/env python3
"""End-to-end mocked pipeline tests: SecurityNormalizer, PIT cutoff, fault isolation, scan/event-update/replay."""

from __future__ import annotations

import sys
from pathlib import Path

from equity_valuation_risk.common.paths import (
    risk_monitor_fixtures_dir,
    risk_monitor_rules_dir,
    risk_monitor_templates_dir,
)
RULES_DIR = risk_monitor_rules_dir()
FIXTURES_DIR = risk_monitor_fixtures_dir()
from typing import Any


from equity_valuation_risk.risk_monitor.data.akshare_adapter import AkShareAdapter
from equity_valuation_risk.risk_monitor.data.lixinger_adapter import LixingerAdapter
from equity_valuation_risk.risk_monitor.engine.portfolio_agg import PortfolioHolding
from equity_valuation_risk.risk_monitor.engine.security_normalizer import normalize_security
from equity_valuation_risk.risk_monitor.orchestrator.replay import ReplayCase, run_pit_replay
from equity_valuation_risk.risk_monitor.orchestrator.report_renderer import render_clearance_markdown
from equity_valuation_risk.risk_monitor.orchestrator.runner import OrchestratorConfig, RiskMonitorOrchestrator


def test_security_normalizer_boards_and_limits() -> None:
    s_main = normalize_security("600519")
    assert s_main.symbol == "600519.SH" and s_main.board == "MAIN" and s_main.limit_pct == 0.10
    s_st = normalize_security("000005.sz", name="*ST星源")
    assert s_st.is_st is True and s_st.limit_pct == 0.05
    s_star = normalize_security("sh688001")
    assert s_star.board == "STAR" and s_star.limit_pct == 0.20 and s_star.revenue_delist_floor_cny == 1e8
    s_bse = normalize_security("830799")
    assert s_bse.exchange == "BJ" and s_bse.board == "BSE" and s_bse.limit_pct == 0.30


def _mock_lixinger_query(endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
    if endpoint == "cn/company":
        return {
            "code": 1,
            "data": [
                {"stockCode": "000001", "name": "平安银行"},
                {"stockCode": "300001", "name": "特锐德"},
            ],
        }
    if endpoint == "cn/company/candlestick":
        code = params.get("stockCode")
        if code == "300001":
            # Simulate 2 consecutive 20% ChiNext limit-down days
            return {
                "code": 1,
                "data": [
                    {"date": "2026-12-08", "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.0, "volume": 1e6, "amount": 1e7, "to_r": 0.01},
                    {"date": "2026-12-09", "open": 8.0, "high": 8.0, "low": 8.0, "close": 8.0, "volume": 5e5, "amount": 4e6, "to_r": 0.005},
                    {"date": "2026-12-10", "open": 6.4, "high": 6.4, "low": 6.4, "close": 6.4, "volume": 4e5, "amount": 2.5e6, "to_r": 0.004},
                ],
            }
        # Simulate API failure for 000001 candlestick to test fault isolation
        raise RuntimeError("Simulated upstream timeout for 000001")
    if endpoint == "cn/company/fs/non_financial":
        # Includes a future announcementDate (2026-12-20) that MUST be filtered out by PIT as_of_date=2026-12-10
        return {
            "code": 1,
            "data": [
                {
                    "stockCode": "300001",
                    "date": "2025-12-31",
                    "announcementDate": "2026-04-20",
                    "bs": {"gw": {"t": 6e8}, "eq_att_p": {"t": 1e9}},
                    "ps": {"np_att_p": {"t": -5e7}, "np_att_p_deduct": {"t": -6e7}, "or": {"t": 8e7}},
                    "cf": {"ncf_from_oa": {"t": -1e7}},
                },
                {
                    "stockCode": "300001",
                    "date": "2026-09-30",
                    "announcementDate": "2026-12-20",  # Future leakage! Must be ignored
                    "bs": {"gw": {"t": 0.0}, "eq_att_p": {"t": 5e9}},
                    "ps": {"np_att_p": {"t": 5e8}, "or": {"t": 5e9}},
                },
            ],
        }
    if endpoint == "cn/company/announcement":
        if params.get("stockCode") == "300001":
            return {
                "code": 1,
                "data": [
                    {"date": "2026-12-10", "title": "关于控股股东补充质押及平仓风险提示公告"},
                ],
            }
    return {"code": 1, "data": []}


def test_e2e_scan_pit_fault_isolation_and_markdown_render() -> None:
    lix = LixingerAdapter(query_fn=_mock_lixinger_query)
    ak = AkShareAdapter(enabled=False)
    orch = RiskMonitorOrchestrator(lixinger=lix, akshare=ak)

    res = orch.run(
        OrchestratorConfig(
            command="scan",
            watchlist=["000001.SZ", "300001.SZ"],
            as_of_date="2026-12-10",
            mode="engine_only",
            portfolio={
                "000001.SZ": PortfolioHolding("000001.SZ", 0.5, 5_000_000),
                "300001.SZ": PortfolioHolding("300001.SZ", 0.5, 5_000_000),
            },
            state_db=":memory:",
        )
    )

    assert res["status"] == "completed"
    # Fault isolation: 000001 timed out on candlestick, yet 300001 succeeded cleanly
    assert any("000001.SZ" in w for w in res["data_boundaries"]["warnings"])

    triggered_300001 = {
        a["rule_id"] for a in res["alerts"] if a["security_id"] == "300001.SZ" and a["triggered"]
    }
    # 300001 triggered ChiNext 20% limit-down streak (LIMIT_001), ST_002 (revenue < 1e8 + loss, PIT ignored future 2026-12-20 row!), PLEDGE_003 (announcement), LIQ_001 (order_value/adv20)
    assert "LIMIT_001" in triggered_300001
    assert "ST_002" in triggered_300001
    assert "PLEDGE_003" in triggered_300001
    assert "LIQ_001" in triggered_300001

    md = render_clearance_markdown(res)
    assert "## 0) 执行上下文" in md
    assert "## 1) 一页结论" in md
    assert "300001.SZ" in md
    assert "## 5) 数据边界与不确定性" in md


def test_e2e_event_update_and_replay() -> None:
    lix = LixingerAdapter(query_fn=_mock_lixinger_query)
    orch = RiskMonitorOrchestrator(lixinger=lix, akshare=AkShareAdapter(enabled=False))

    ev_res = orch.run(
        OrchestratorConfig(
            command="event-update",
            watchlist=["000001.SZ", "300001.SZ"],
            as_of_date="2026-12-10",
            mode="engine_only",
            event_window="24h",
            event_sources=["announcement"],
            state_db=":memory:",
        )
    )
    assert ev_res["event_delta"]["new_events_count"] >= 1
    assert "300001.SZ" in ev_res["event_delta"]["recomputed_securities"]

    # Replay calibration test
    cases = [
        ReplayCase(
            case_id="POS_ST",
            security_id="000005.SZ",
            as_of_date="2026-12-10",
            expected_triggered_rules=["ST_001"],
            is_positive_event=True,
            features={"st_flag": True},
        ),
        ReplayCase(
            case_id="NEG_HEALTHY",
            security_id="600519.SH",
            as_of_date="2026-12-10",
            expected_triggered_rules=["ST_001"],
            is_positive_event=False,
            features={"st_flag": False},
        ),
    ]
    replay_out = run_pit_replay(
        cases,
        scan_fn=lambda watchlist, as_of_date, external_features: orch.run(
            OrchestratorConfig(
                command="scan",
                watchlist=watchlist,
                as_of_date=as_of_date,
                mode="engine_only",
                external_features=external_features,
                state_db=":memory:",
            )
        ),
    )
    assert replay_out["metrics"]["recall"] == 1.0
    assert replay_out["metrics"]["false_positive_rate"] == 0.0
