#!/usr/bin/env python3
"""Regression tests for all P0 & P1 issues discovered in the 100-stock batch audit."""

from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
import time
from pathlib import Path

from equity_valuation_risk.common.paths import (
    risk_monitor_fixtures_dir,
    risk_monitor_rules_dir,
    risk_monitor_templates_dir,
)
RULES_DIR = risk_monitor_rules_dir()
FIXTURES_DIR = risk_monitor_fixtures_dir()
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest


from equity_valuation_risk.risk_monitor.data.akshare_adapter import AkShareAdapter
from equity_valuation_risk.risk_monitor.data.cache import RateLimiter, TTLCache
from equity_valuation_risk.risk_monitor.data.feature_builder import FeatureBuilder
from equity_valuation_risk.risk_monitor.data.lixinger_adapter import LixingerAdapter
from equity_valuation_risk.risk_monitor.engine.evaluator import RuleEvaluator, _compile_dsl_ast
from equity_valuation_risk.risk_monitor.engine.portfolio_agg import PortfolioHolding
from equity_valuation_risk.risk_monitor.engine.security_normalizer import normalize_security
from equity_valuation_risk.risk_monitor.orchestrator.runner import OrchestratorConfig, RiskMonitorOrchestrator, main as runner_main


# ---------------------------------------------------------------------------
# P0-1: datetime.date JSON serialization + No 12h negative cache on timeout/error
# ---------------------------------------------------------------------------

def test_p0_1_cache_serializes_date_and_akshare_no_negative_cache_on_error() -> None:
    cache = TTLCache(":memory:")
    cache.set("k_date", [{"解禁时间": dt.date(2026, 12, 30), "val": 1}], ttl_seconds=300)
    assert cache.get("k_date") == [{"解禁时间": "2026-12-30", "val": 1}]

    # First AkShare call raises -> MUST NOT poison 12h cache; second call succeeds with datetime.date!
    attempt = {"n": 0}

    def _flaky_releases(**kwargs: Any) -> pd.DataFrame:
        attempt["n"] += 1
        if attempt["n"] == 1:
            raise TimeoutError("transient eastmoney timeout")
        return pd.DataFrame([
            {
                "股票代码": "600519",
                "解禁时间": dt.date(2026, 12, 30),
                "实际解禁市值": 250_000_000.0,
                "占解禁前流通市值比例": 12.5,
                "限售股类型": "首发原股东限售股份",
            }
        ])

    mod = SimpleNamespace(
        stock_restricted_release_detail_em=_flaky_releases,
        stock_bid_ask_em=lambda symbol: pd.DataFrame(),
        stock_zh_a_st_em=lambda: pd.DataFrame({"代码": []}),
    )
    ak = AkShareAdapter(cache=cache, rate_limiter=RateLimiter(100.0), ak_module=mod)

    assert ak.fetch_restricted_releases("600519", "2026-12-12") == []
    assert ak.last_error is not None and "timed out" in ak.last_error

    # Second call MUST retry (not hit poisoned empty cache) and succeed!
    rows = ak.fetch_restricted_releases("600519", "2026-12-12")
    assert attempt["n"] == 2
    assert len(rows) == 1
    assert rows[0]["实际解禁市值"] == pytest.approx(250_000_000.0)
    ak.close()


# ---------------------------------------------------------------------------
# P0-2: High degradation (<50% coverage) forces Watch + surfaces adapter warnings
# ---------------------------------------------------------------------------

def test_p0_2_low_coverage_forces_watch_and_records_warnings() -> None:
    def _failing_ak_st() -> pd.DataFrame:
        raise RuntimeError("st endpoint down")

    mod = SimpleNamespace(
        stock_restricted_release_detail_em=lambda **kw: pd.DataFrame(),
        stock_bid_ask_em=lambda symbol: pd.DataFrame(),
        stock_zh_a_st_em=_failing_ak_st,
    )
    orch = RiskMonitorOrchestrator(
        lixinger=LixingerAdapter(enabled=False),
        akshare=AkShareAdapter(rate_limiter=RateLimiter(100.0), ak_module=mod),
    )
    res = orch.run(
        OrchestratorConfig(
            command="scan",
            watchlist=["600519.SH"],
            as_of_date="2026-12-12",
            state_db=":memory:",
        )
    )
    sa = res["security_assessments"][0]
    assert sa["coverage_rate"] < 0.50
    assert sa["action"] == "Watch"  # NEVER silent Keep when coverage < 50%
    warnings = res["data_boundaries"]["warnings"]
    assert any("st_list" in w for w in warnings)
    assert any("归入 Watch 复核" in w for w in warnings)


# ---------------------------------------------------------------------------
# P0-3: --offline mode bypasses RateLimiter completely
# ---------------------------------------------------------------------------

def test_p0_3_offline_mode_bypasses_rate_limiter(capsys: pytest.CaptureFixture[str]) -> None:
    watchlist = ",".join(f"600{i:03d}.SH" for i in range(20))
    t0 = time.monotonic()
    rc = runner_main([
        "scan",
        "--watchlist", watchlist,
        "--as-of-date", "2026-12-12",
        "--offline",
        "--state-db", ":memory:",
        "--cache-db", ":memory:",
    ])
    elapsed = time.monotonic() - t0
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["summary"]["watchlist_size"] == 20
    # Previously 20 stocks slept ~48s in RateLimiter; now must finish in < 3s
    assert elapsed < 3.0, f"Offline 20-stock scan took {elapsed:.2f}s (RateLimiter not bypassed!)"


# ---------------------------------------------------------------------------
# P0-4: AkShare 实际解禁市值 & 占解禁前流通市值比例 -> unlock_ratio_90d
# ---------------------------------------------------------------------------

def test_p0_4_akshare_actual_unlock_columns_populate_ratio_and_adv() -> None:
    releases_df = pd.DataFrame([
        {
            "股票代码": "688001",
            "解禁时间": dt.date(2026, 12, 22),
            "实际解禁市值": 300_000_000.0,
            "占解禁前流通市值比例": 15.5,  # 15.5% -> 0.155
            "限售股类型": "首发原股东限售股份",
        }
    ])
    mod = SimpleNamespace(
        stock_restricted_release_detail_em=lambda **kw: releases_df,
        stock_bid_ask_em=lambda symbol: pd.DataFrame(),
        stock_zh_a_st_em=lambda: pd.DataFrame({"代码": []}),
    )
    ak = AkShareAdapter(rate_limiter=RateLimiter(100.0), ak_module=mod)
    bars = [
        {"date": f"2026-11-{i + 1:02d}", "open": 10.0, "high": 10.5, "low": 9.5, "close": 10.0, "volume": 1000, "amount": 100_000_000.0}
        for i in range(20)
    ]
    lix = LixingerAdapter(
        rate_limiter=RateLimiter(100.0),
        query_fn=lambda ep, p: {"code": 1, "data": bars if ep == "cn/company/candlestick" else []},
    )
    fb = FeatureBuilder(lixinger=lix, akshare=ak)
    b = fb.build_batch(["688001.SH"], as_of_date="2026-12-12")["688001.SH"]
    assert b.features["days_to_unlock"].value == 10
    assert b.features["unlock_ratio_90d"].value == pytest.approx(0.155, abs=1e-6)
    assert b.features["unlock_value_to_adv20"].value == pytest.approx(3.0, abs=1e-2)
    ak.close()


# ---------------------------------------------------------------------------
# P1-5: Financial fsType routing, BSE 50M delist floor, PLEDGE_003 precondition
# ---------------------------------------------------------------------------

def test_p1_5_financial_routing_bse_floor_and_pledge_003_no_false_positive() -> None:
    # 1. Financial fsType routing
    called_endpoints: list[tuple[str, list[str]]] = []

    def _q(ep: str, params: dict[str, Any]) -> dict[str, Any]:
        called_endpoints.append((ep, list(params.get("stockCodes", []))))
        return {"code": 1, "data": []}

    lix = LixingerAdapter(rate_limiter=RateLimiter(100.0), query_fn=_q)
    basic_map = {
        "600036": {"stockCode": "600036", "fsType": "bank"},
        "601318": {"stockCode": "601318", "fsType": "insurance"},
        "600519": {"stockCode": "600519", "fsType": "non_financial"},
    }
    lix.fetch_fundamental(["600036", "601318", "600519"], "2026-12-12", basic_map=basic_map)
    lix.fetch_financial_statements(["600036", "601318", "600519"], "2026-12-12", basic_map=basic_map)
    ep_map = {ep: codes for ep, codes in called_endpoints}
    assert ep_map["cn/company/fundamental/bank"] == ["600036"]
    assert ep_map["cn/company/fundamental/insurance"] == ["601318"]
    assert ep_map["cn/company/fundamental/non_financial"] == ["600519"]
    assert ep_map["cn/company/fs/bank"] == ["600036"]
    assert ep_map["cn/company/fs/insurance"] == ["601318"]

    # 2. BSE revenue delist floor = 50,000,000 CNY (5000万)
    bse = normalize_security("830799.BJ")
    assert bse.board == "BSE"
    assert bse.revenue_delist_floor_cny == pytest.approx(50_000_000.0)
    assert normalize_security("688001.SH").revenue_delist_floor_cny == pytest.approx(100_000_000.0)
    assert normalize_security("600519.SH").revenue_delist_floor_cny == pytest.approx(300_000_000.0)

    # 3. PLEDGE_003 must NOT false-trigger on low-pledge plunging stock
    ev = RuleEvaluator()
    p3 = json.loads((RULES_DIR / "equity-pledge-risk-monitor-margin-call.json").read_text(encoding="utf-8"))
    r_low_pledge = ev.evaluate_rule(
        p3, "000040.SZ", "2026-12-12",
        {"pledge_ratio_controller": 0.05, "pledge_warning_announcement": False, "price_return_5d": -0.25},
    )
    assert r_low_pledge.triggered is False

    r_high_pledge = ev.evaluate_rule(
        p3, "000040.SZ", "2026-12-12",
        {"pledge_ratio_controller": 0.35, "pledge_warning_announcement": False, "price_return_5d": -0.15},
    )
    assert r_high_pledge.triggered is True

    r_notice = ev.evaluate_rule(
        p3, "000040.SZ", "2026-12-12",
        {"pledge_ratio_controller": 0.0, "pledge_warning_announcement": True, "price_return_5d": -0.02},
    )
    assert r_notice.triggered is True


# ---------------------------------------------------------------------------
# P1-6: event-update 0-event no-op + 100-stock pure-engine latency benchmark
# ---------------------------------------------------------------------------

def test_p1_6_event_update_zero_events_and_100_stock_performance() -> None:
    orch = RiskMonitorOrchestrator(
        lixinger=LixingerAdapter(enabled=False),
        akshare=AkShareAdapter(enabled=False),
    )

    # 1. event-update with 0 events must NOT fall back to full recompute
    res_ev = orch.run(
        OrchestratorConfig(
            command="event-update",
            watchlist=["600519.SH", "000001.SZ"],
            as_of_date="2026-12-12",
            state_db=":memory:",
        )
    )
    assert res_ev["event_delta"]["new_events_count"] == 0
    assert res_ev["event_delta"]["recomputed_securities"] == []
    assert res_ev["alerts"] == []

    # 2. 100-stock full scan with file-backed WAL SQLite + 100-holding portfolio
    symbols = [f"600{i:03d}.SH" for i in range(100)]
    ext = {
        sym: {
            "pledge_ratio_controller": 0.80 if i < 10 else 0.10,
            "distance_to_margin_call": 0.08 if i < 10 else 0.50,
            "pledge_warning_announcement": i < 10,
            "price_return_5d": -0.15 if i < 10 else 0.01,
            "margin_balance_to_float_mktcap": 0.10 if i < 30 else 0.02,
            "adv20": 50_000_000.0,
            "consecutive_limit_down_days": 1 if i < 5 else 0,
        }
        for i, sym in enumerate(symbols)
    }
    portfolio = {
        sym: PortfolioHolding(security_id=sym, weight=0.01, notional_cny=10_000_000.0)
        for sym in symbols
    }

    _compile_dsl_ast.cache_clear()
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "bench_100.sqlite"
        t0 = time.monotonic()
        res_100 = orch.run(
            OrchestratorConfig(
                command="scan",
                watchlist=symbols,
                as_of_date="2026-12-12",
                portfolio=portfolio,
                external_features=ext,
                state_db=db_path,
            )
        )
        elapsed = time.monotonic() - t0
        assert res_100["summary"]["watchlist_size"] == 100
        assert _compile_dsl_ast.cache_info().hits > 1000
        # Previously 7.76s for 100 stocks; with AST cache + single expand + WAL tx, must be < 2.5s
        assert elapsed < 2.5, f"100-stock scan took {elapsed:.2f}s"


def test_p1_7_lixinger_pit_report_date_real_metrics_and_chinext_302() -> None:
    """Verify _pit_filter prioritizes reportDate over date, FeatureBuilder unpacks real Lixinger q.{bs,ps,cfs} metrics, and 302xxx routes to CHINEXT."""
    from equity_valuation_risk.risk_monitor.data.feature_builder import FeatureBuilder
    from equity_valuation_risk.risk_monitor.data.lixinger_adapter import _pit_filter

    # 1. _pit_filter MUST exclude annual report whose reportDate > as_of_date even though period date <= as_of_date
    fs_records = [
        {"date": "2024-12-31", "reportDate": "2025-04-20", "q": {"ps": {"oi": {"t": 1e9}}}},
        {"date": "2025-12-31", "reportDate": "2026-04-25", "q": {"ps": {"oi": {"t": 2e9}}}},
    ]
    pit_rows = _pit_filter(fs_records, "2026-01-15")
    assert len(pit_rows) == 1
    assert pit_rows[0]["date"] == "2024-12-31"

    # 2. LixingerAdapter requests real Lixinger codes & FeatureBuilder extracts all financial features from nested q.*
    seen_metrics: list[str] = []

    def _mock_q(ep: str, params: dict[str, Any]) -> dict[str, Any]:
        if ep == "cn/company":
            return {"code": 1, "data": [{"stockCode": "302132", "name": "中航成飞", "fsType": "non_financial"}]}
        if ep.startswith("cn/company/fs/"):
            seen_metrics.extend(params.get("metricsList", []))
            return {
                "code": 1,
                "data": [
                    {
                        "stockCode": "302132",
                        "date": "2024-12-31",
                        "reportDate": "2025-04-15",
                        "q": {
                            "bs": {"gw": {"t": 2e8}, "teatoshopc": {"t": 1e9}},
                            "ps": {"npatoshopc": {"t": -4e7}, "npadnrpatoshaopc": {"t": -5e7}, "oi": {"t": 8e7}},
                            "cfs": {"ncffoa": {"t": -2e7}},
                        },
                    },
                    {
                        "stockCode": "302132",
                        "date": "2025-12-31",
                        "reportDate": "2026-04-20",
                        "q": {
                            "bs": {"gw": {"t": 5e8}, "teatoshopc": {"t": 1e9}},
                            "ps": {"npatoshopc": {"t": -8e7}, "npadnrpatoshaopc": {"t": -9e7}, "oi": {"t": 7e7}},
                            "cfs": {"ncffoa": {"t": -4e7}},
                        },
                    },
                    # Future reportDate should be filtered out as of 2026-05-01
                    {
                        "stockCode": "302132",
                        "date": "2026-03-31",
                        "reportDate": "2026-05-10",
                        "q": {
                            "bs": {"gw": {"t": 0.0}, "teatoshopc": {"t": 5e9}},
                            "ps": {"npatoshopc": {"t": 9e8}, "oi": {"t": 5e9}},
                            "cfs": {"ncffoa": {"t": 9e8}},
                        },
                    },
                ],
            }
        return {"code": 1, "data": []}

    lix = LixingerAdapter(rate_limiter=RateLimiter(100.0), query_fn=_mock_q)
    fb = FeatureBuilder(lixinger=lix, akshare=AkShareAdapter(enabled=False))
    bundles = fb.build_batch(["302132.SZ"], "2026-05-01")
    b = bundles["302132.SZ"]

    assert "q.bs.teatoshopc.t" in seen_metrics
    assert "q.ps.npatoshopc.t" in seen_metrics
    assert "q.ps.npadnrpatoshaopc.t" in seen_metrics
    assert "q.ps.oi.t" in seen_metrics
    assert "q.cfs.ncffoa.t" in seen_metrics

    assert b.security.board == "CHINEXT"
    assert b.security.limit_pct == pytest.approx(0.20)
    assert b.features["goodwill_to_equity"].value == pytest.approx(0.5)
    assert b.features["net_profit_negative_years"].value == 2
    assert b.features["operating_revenue_below_threshold"].value is True
    assert b.features["cashflow_to_netprofit_ttm"].value == pytest.approx(-0.5)

