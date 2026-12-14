#!/usr/bin/env python3
"""Deep math verification, full-branch coverage, and boundary tests for FeatureBuilder,
AkShareAdapter, EventIngestor, and Orchestrator CLI."""

from __future__ import annotations

import json
import math
import subprocess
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
from equity_valuation_risk.risk_monitor.data.event_ingestor import EventIngestor, normalize_event_sources
from equity_valuation_risk.risk_monitor.data.feature_builder import FeatureBuilder
from equity_valuation_risk.risk_monitor.data.lixinger_adapter import LixingerAdapter
from equity_valuation_risk.risk_monitor.orchestrator.runner import (
    OrchestratorConfig,
    RiskMonitorOrchestrator,
    main as runner_main,
    parse_portfolio,
    parse_watchlist,
)


def _make_full_mock_lixinger(
    bars: list[dict[str, Any]] | None = None,
    fs_rows: list[dict[str, Any]] | None = None,
    pledge_rows: list[dict[str, Any]] | None = None,
    margin_rows: list[dict[str, Any]] | None = None,
    shareholders_rows: list[dict[str, Any]] | None = None,
    block_rows: list[dict[str, Any]] | None = None,
    ann_rows: list[dict[str, Any]] | None = None,
    inquiry_rows: list[dict[str, Any]] | None = None,
    measure_rows: list[dict[str, Any]] | None = None,
    abnormal_rows: list[dict[str, Any]] | None = None,
    basic_rows: list[dict[str, Any]] | None = None,
    fund_rows: list[dict[str, Any]] | None = None,
    raise_on_endpoints: set[str] | None = None,
) -> LixingerAdapter:
    raise_set = raise_on_endpoints or set()

    def _query_fn(endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
        if endpoint in raise_set:
            raise RuntimeError(f"Simulated error on {endpoint}")
        mapping: dict[str, list[dict[str, Any]]] = {
            "cn/company": basic_rows if basic_rows is not None else [],
            "cn/company/fundamental/non_financial": fund_rows if fund_rows is not None else [],
            "cn/company/candlestick": bars if bars is not None else [],
            "cn/company/fs/non_financial": fs_rows if fs_rows is not None else [],
            "cn/company/pledge": pledge_rows if pledge_rows is not None else [],
            "cn/company/margin-trading-and-securities-lending": margin_rows if margin_rows is not None else [],
            "cn/company/majority-shareholders": shareholders_rows if shareholders_rows is not None else [],
            "cn/company/block-deal": block_rows if block_rows is not None else [],
            "cn/company/announcement": ann_rows if ann_rows is not None else [],
            "cn/company/inquiry": inquiry_rows if inquiry_rows is not None else [],
            "cn/company/measures": measure_rows if measure_rows is not None else [],
            "cn/company/trading-abnormal": abnormal_rows if abnormal_rows is not None else [],
        }
        return {"code": 1, "data": mapping.get(endpoint, [])}

    return LixingerAdapter(cache=TTLCache(":memory:"), query_fn=_query_fn)


def _make_fake_akshare(
    releases_df: pd.DataFrame | None = None,
    bid_ask_df: pd.DataFrame | None = None,
    st_df: pd.DataFrame | None = None,
    delay_seconds: float = 0.0,
    raise_error: bool = False,
) -> tuple[Any, dict[str, int]]:
    calls = {"releases": 0, "bid_ask": 0, "st": 0}

    def _stock_restricted_release_detail_em(**kwargs: Any) -> pd.DataFrame | None:
        calls["releases"] += 1
        if delay_seconds > 0:
            time.sleep(delay_seconds)
        if raise_error:
            raise RuntimeError("akshare releases failed")
        return releases_df

    def _stock_bid_ask_em(symbol: str) -> pd.DataFrame | None:
        calls["bid_ask"] += 1
        if delay_seconds > 0:
            time.sleep(delay_seconds)
        if raise_error:
            raise RuntimeError("akshare bid_ask failed")
        return bid_ask_df

    def _stock_zh_a_st_em() -> pd.DataFrame | None:
        calls["st"] += 1
        if delay_seconds > 0:
            time.sleep(delay_seconds)
        if raise_error:
            raise RuntimeError("akshare st failed")
        return st_df

    mod = SimpleNamespace(
        stock_restricted_release_detail_em=_stock_restricted_release_detail_em,
        stock_bid_ask_em=_stock_bid_ask_em,
        stock_zh_a_st_em=_stock_zh_a_st_em,
    )
    return mod, calls


# ---------------------------------------------------------------------------
# 1. FeatureBuilder: Full Math Verification & Multi-Source Population
# ---------------------------------------------------------------------------

def test_feature_builder_full_candlestick_and_multi_source_math() -> None:
    """Verify exact math for all candlestick, financial, pledge, margin, shareholder,
    block-deal, compliance, lockup, and orderbook features."""
    # Build 25 daily bars for 600519 (Main Board, 10% limit):
    # Day 0..19: close = 100.0, amount = 1e8, to_r = 0.02
    # Day 20: open=100, high=110.0 (hit 10% limit up), low=99, close=104.0 (opened board!)
    # Day 21: open=104, high=108, low=102, close=105.0
    # Day 22: open=105, high=106, low=96, close=100.0
    # Day 23: open=100, high=100, low=90, close=90.0 (-10% limit down #1)
    # Day 24: open=85.5 (-5% open gap), high=90, low=81, close=81.0 (-10% limit down #2)
    bars: list[dict[str, Any]] = []
    for i in range(20):
        bars.append({
            "date": f"2026-11-{i + 1:02d}T00:00:00+08:00",
            "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0,
            "volume": 1_000_000, "amount": 100_000_000.0, "to_r": 0.02,
        })
    bars.extend([
        {"date": "2026-12-01", "open": 100.0, "high": 110.0, "low": 99.0, "close": 104.0, "volume": 2_000_000, "amount": 200_000_000.0, "to_r": 0.04},
        {"date": "2026-12-02", "open": 104.0, "high": 108.0, "low": 102.0, "close": 105.0, "volume": 1_500_000, "amount": 150_000_000.0, "to_r": 0.03},
        {"date": "2026-12-03", "open": 105.0, "high": 106.0, "low": 96.0, "close": 100.0, "volume": 1_500_000, "amount": 150_000_000.0, "to_r": 0.03},
        {"date": "2026-12-04", "open": 100.0, "high": 100.0, "low": 90.0, "close": 90.0, "volume": 3_000_000, "amount": 300_000_000.0, "to_r": 0.06},
        {"date": "2026-12-05", "open": 85.5, "high": 90.0, "low": 81.0, "close": 81.0, "volume": 2_000_000, "amount": 200_000_000.0, "to_r": 0.04},
    ])

    fs_rows = [
        {
            "stockCode": "600519",
            "date": "2024-12-31",
            "announcementDate": "2025-04-01",
            "bs": {"gw": {"t": 1e8}, "eq_att_p": {"t": 1e9}},
            "ps": {"np_att_p": {"t": -5e7}, "np_att_p_deduct": {"t": -6e7}, "or": {"t": 2.5e8}},
            "cf": {"ncf_from_oa": {"t": -1e7}},
        },
        {
            "stockCode": "600519",
            "date": "2025-12-31",
            "announcementDate": "2026-04-01",
            "bs": {"gw": {"t": 4e8}, "eq_att_p": {"t": 1e9}},
            "ps": {"np_att_p": {"t": -8e7}, "np_att_p_deduct": {"t": -9e7}, "or": {"t": 2.0e8}},
            "cf": {"ncf_from_oa": {"t": -4e7}},
        },
    ]

    margin_rows = [
        {"date": f"2026-11-{i + 1:02d}", "financingBalance": 1_000_000_000.0 + i * 10_000_000.0}
        for i in range(22)
    ]

    shareholders_rows = [
        {"date": "2025-12-31", "name": "HolderA", "holdingsRatio": 0.35},
        {"date": "2025-12-31", "name": "HolderB", "holdingsRatio": 0.15},
        {"date": "2025-12-31", "name": "HolderOld", "holdingsRatio": 0.05},
        {"date": "2026-09-30", "name": "HolderA", "holdingsRatio": 0.30},
        {"date": "2026-09-30", "name": "HolderB", "holdingsRatio": 0.22},
        {"date": "2026-09-30", "name": "HolderNew", "holdingsRatio": 0.06},
    ]

    ann_rows = [
        {"date": "2026-12-01", "title": "关于控股股东补充质押的公告"},
        {"date": "2026-12-02", "title": "关于变更会计师事务所的公告"},
        {"date": "2026-12-03", "title": "关于商誉减值测试延期回复问询函的公告"},
        {"date": "2026-12-04", "title": "关于独立董事辞职的公告"},
        {"date": "2026-12-05", "title": "2025年度审计报告（无法表示意见）"},
        {"date": "2026-12-06", "title": "关于收到重大诉讼及仲裁进展的公告"},
    ]

    inquiry_rows = [
        {"date": "2026-11-20", "replyDate": "2026-11-25"},  # already replied
        {"date": "2026-12-01"},  # unresolved for 11 days as of 2026-12-12
    ]

    releases_df = pd.DataFrame([
        # Expired unlock (d < 0) -> MUST be ignored!
        {"股票代码": "600519", "解禁时间": "2026-12-01", "解禁市值": 9_000_000_000.0, "限售股类型": "首发原股东限售股份"},
        # Upcoming unlock (d = 18 days)
        {"股票代码": "600519", "解禁时间": "2026-12-30", "解禁市值": 500_000_000.0, "限售股类型": "首发原股东限售股份"},
    ])
    bid_ask_df = pd.DataFrame([
        ["buy_1", 10.0], ["buy_1_vol", 100],
        ["buy_2", 9.9], ["buy_2_vol", 200],
        ["buy_3", 9.8], ["buy_3_vol", 100],
        ["buy_4", 9.7], ["buy_4_vol", 100],
        ["buy_5", 9.6], ["buy_5_vol", 100],
    ])
    st_df = pd.DataFrame({"代码": ["000001"]})

    lix = _make_full_mock_lixinger(
        basic_rows=[{"stockCode": "600519", "name": "测试主板股"}],
        fund_rows=[{"stockCode": "600519", "fmc": 10_000_000_000.0, "mc": 20_000_000_000.0}],
        bars=bars,
        fs_rows=fs_rows,
        pledge_rows=[{"date": "2026-12-10", "accumulatedPledgeRatioOfControllingShareholder": 0.78}],
        margin_rows=margin_rows,
        shareholders_rows=shareholders_rows,
        block_rows=[{"discountRate": -0.08}, {"discountRate": -0.12}],
        ann_rows=ann_rows,
        inquiry_rows=inquiry_rows,
        measure_rows=[{"date": "2026-12-08", "title": "监管措施"}],
    )
    ak_mod, _ = _make_fake_akshare(releases_df=releases_df, bid_ask_df=bid_ask_df, st_df=st_df)
    ak = AkShareAdapter(cache=TTLCache(":memory:"), rate_limiter=RateLimiter(100.0), ak_module=ak_mod)

    fb = FeatureBuilder(lixinger=lix, akshare=ak)
    bundles = fb.build_batch(["600519.SH"], as_of_date="2026-12-12")
    b = bundles["600519.SH"]
    f = b.features

    assert b.suspended is False
    assert f["free_float_ratio"].value == pytest.approx(0.5, abs=1e-4)
    # adv20: 15 days * 1e8 + (2e8+1.5e8+1.5e8+3e8+2e8=10e8) = 25e8 / 20 = 1.25e8
    assert f["adv20"].value == pytest.approx(125_000_000.0, abs=1.0)
    assert f["turnover_ratio"].value == pytest.approx(0.04, abs=1e-6)
    assert f["turnover_ratio_5d"].value == pytest.approx((0.04 + 0.03 + 0.03 + 0.06 + 0.04) / 5, abs=1e-6)
    assert f["price_return_5d"].value == pytest.approx(81.0 / 100.0 - 1.0, abs=1e-6)
    assert f["price_return_20d"].value == pytest.approx(81.0 / 100.0 - 1.0, abs=1e-6)
    assert f["volatility_20d"].value > 0
    assert f["consecutive_limit_down_days"].value == 2
    assert f["limit_up_open_board_count_5d"].value == 1
    # Day 20 upper shadow: (110 - 104) / 100 = 0.06
    assert f["upper_shadow_ratio_5d"].value == pytest.approx(0.06, abs=1e-6)
    # Day 20 intraday dd: (99-110)/110 = -0.1; Day 23/24: (90-100)/100 = -0.1, (81-90)/90 = -0.1
    assert f["intraday_max_drawdown_5d"].value == pytest.approx(-0.1, abs=1e-6)
    assert f["open_auction_gap"].value == pytest.approx(85.5 / 90.0 - 1.0, abs=1e-6)

    # Financial features
    assert f["goodwill_to_equity"].value == pytest.approx(0.4, abs=1e-4)
    assert f["net_assets_negative"].value is False
    assert f["cashflow_to_netprofit_ttm"].value == pytest.approx(-0.5, abs=1e-4)
    assert f["net_profit_negative_years"].value == 2
    assert f["operating_revenue_below_threshold"].value is True  # Main Board 2e8 < 3e8
    assert f["profit_growth_yoy"].value == pytest.approx((-8e7 - (-5e7)) / 5e7, abs=1e-4)

    # Pledge, margin, shareholders, block deals
    assert f["pledge_ratio_controller"].value == pytest.approx(0.78)
    assert f["margin_balance_to_float_mktcap"].value == pytest.approx(1_210_000_000.0 / 10_000_000_000.0, abs=1e-6)
    assert f["margin_balance_change_3d"].value == pytest.approx(1_210_000_000.0 / 1_180_000_000.0 - 1.0, abs=1e-6)
    assert f["financing_balance_change_10d"].value > 0
    assert f["financing_balance_change_20d"].value > 0
    assert f["top1_holder_share_pct"].value == pytest.approx(0.30, abs=1e-4)
    assert f["controller_stability_gap"].value == pytest.approx(0.08, abs=1e-4)
    assert f["top10_holder_turnover_4q"].value == pytest.approx(1 / 3, abs=1e-4)
    assert f["block_trade_discount"].value == pytest.approx(-0.10, abs=1e-4)

    # Announcements, inquiries, measures
    assert f["pledge_warning_announcement"].value is True
    assert f["auditor_changed"].value is True
    assert f["impairment_test_disclosure_delay"].value is True
    assert f["independent_director_resign"].value is True
    assert f["audit_opinion_adverse"].value is True
    assert f["major_violation_case"].value is True
    assert f["legal_dispute_count_12m"].value == 1
    assert f["exchange_inquiry_unresolved_days"].value == 11

    # Lockup (expired unlock 2026-12-01 MUST be skipped -> only 5e8 counts, ratio = 5e8 / 1.25e8 = 4.0)
    assert f["days_to_unlock"].value == 18
    assert f["pre_ipo_pe_unlocking"].value is True
    assert f["unlock_value_to_adv20"].value == pytest.approx(4.0, abs=1e-2)

    # Orderbook top5 depth: (10*100 + 9.9*200 + 9.8*100 + 9.7*100 + 9.6*100) * 100 = 589000.0
    assert f["top5_depth_amount"].value == pytest.approx(589_000.0, abs=1.0)


def test_feature_builder_q1_interim_revenue_does_not_false_trigger_delist_floor() -> None:
    """Q1 interim revenue (< 3e8) must NOT trigger annual revenue delisting floor when annual >= 3e8."""
    fs_rows = [
        {
            "stockCode": "600519",
            "date": "2025-12-31",
            "announcementDate": "2026-04-01",
            "ps": {"np_att_p": {"t": 2e8}, "or": {"t": 5.0e8}},  # full-year >= 3e8
        },
        {
            "stockCode": "600519",
            "date": "2026-03-31",
            "announcementDate": "2026-04-28",
            "ps": {"np_att_p": {"t": 4e7}, "or": {"t": 1.2e8}},  # Q1 interim < 3e8
        },
    ]
    lix = _make_full_mock_lixinger(fs_rows=fs_rows)
    ak = AkShareAdapter(enabled=False)
    fb = FeatureBuilder(lixinger=lix, akshare=ak)
    b = fb.build_batch(["600519.SH"], as_of_date="2026-06-01")["600519.SH"]
    assert b.features["operating_revenue_below_threshold"].value is False

    # If ONLY a Q1 interim row exists (no 12-31 annual row), feature should remain unset rather than false-positive
    lix_q1_only = _make_full_mock_lixinger(fs_rows=[fs_rows[1]])
    fb2 = FeatureBuilder(lixinger=lix_q1_only, akshare=ak)
    b2 = fb2.build_batch(["600519.SH"], as_of_date="2026-06-01")["600519.SH"]
    assert "operating_revenue_below_threshold" not in b2.features


def test_feature_builder_suspended_and_per_endpoint_fault_isolation() -> None:
    """Volume=0 marks suspended=True; endpoint errors are captured in bundle.errors without crashing."""
    bars = [{"date": "2026-12-12", "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "volume": 0, "amount": 0.0}]
    lix = _make_full_mock_lixinger(
        bars=bars,
        raise_on_endpoints={
            "cn/company/pledge",
            "cn/company/margin-trading-and-securities-lending",
            "cn/company/majority-shareholders",
            "cn/company/block-deal",
            "cn/company/announcement",
        },
    )
    fb = FeatureBuilder(lixinger=lix, akshare=AkShareAdapter(enabled=False))
    b = fb.build_batch(["600519.SH"], as_of_date="2026-12-12")["600519.SH"]
    assert b.suspended is True
    assert len(b.errors) == 5


# ---------------------------------------------------------------------------
# 2. AkShareAdapter: Caching, Empty DataFrames, Exceptions, Disabled Mode
# ---------------------------------------------------------------------------

def test_akshare_adapter_cache_hits_and_error_safety() -> None:
    releases_df = pd.DataFrame([
        {"股票代码": "600519", "解禁时间": "2026-12-25", "解禁市值": 1e8, "限售股类型": "定向增发"},
        {"股票代码": "000001", "解禁时间": "2026-12-26", "解禁市值": 2e8, "限售股类型": "首发原股东"},
    ])
    bid_ask_df = pd.DataFrame([["buy_1", 10.0], ["buy_1_vol", 50]])
    st_df = pd.DataFrame({"代码": ["000001", "600002"]})
    mod, calls = _make_fake_akshare(releases_df=releases_df, bid_ask_df=bid_ask_df, st_df=st_df)
    ak = AkShareAdapter(cache=TTLCache(":memory:"), rate_limiter=RateLimiter(100.0), ak_module=mod)

    # First call hits mock; second call hits TTLCache
    assert len(ak.fetch_restricted_releases("600519", "2026-12-12")) == 1
    assert len(ak.fetch_restricted_releases("000001", "2026-12-12")) == 1
    assert calls["releases"] == 1

    assert ak.fetch_orderbook_top5_amount("600519") == pytest.approx(50_000.0)
    assert ak.fetch_orderbook_top5_amount("600519") == pytest.approx(50_000.0)
    assert calls["bid_ask"] == 1

    assert ak.fetch_st_codes() == {"000001", "600002"}
    assert ak.fetch_st_codes() == {"000001", "600002"}
    assert calls["st"] == 1

    # Exception resilience
    err_mod, _ = _make_fake_akshare(raise_error=True)
    ak_err = AkShareAdapter(cache=TTLCache(":memory:"), rate_limiter=RateLimiter(100.0), ak_module=err_mod)
    assert ak_err.fetch_restricted_releases("600519", "2026-12-12") == []
    assert ak_err.fetch_orderbook_top5_amount("600519") is None
    assert ak_err.fetch_st_codes() == set()

    # Empty DataFrame safety
    empty_mod, _ = _make_fake_akshare(releases_df=pd.DataFrame(), bid_ask_df=pd.DataFrame(), st_df=pd.DataFrame())
    ak_empty = AkShareAdapter(cache=TTLCache(":memory:"), rate_limiter=RateLimiter(100.0), ak_module=empty_mod)
    assert ak_empty.fetch_restricted_releases("600519", "2026-12-12") == []
    assert ak_empty.fetch_orderbook_top5_amount("600519") is None
    assert ak_empty.fetch_st_codes() == set()


# ---------------------------------------------------------------------------
# 3. EventIngestor: All Announcement Categories, Flags, Trading Abnormal
# ---------------------------------------------------------------------------

def test_event_ingestor_all_categories_and_flags() -> None:
    cases = [
        ("控股股东补充质押公告", "pledge_update", []),
        ("关于部分限售股上市流通的公告", "unlock_notice", []),
        ("股东拟减持股份的预披露公告", "reduction_plan", []),
        ("控股股东股份被司法冻结的公告", "equity_freeze", []),
        ("关于变更会计师事务所的公告", "auditor_change", []),
        ("关于收到证监会立案调查通知书的公告", "regulatory_action", []),
        ("2026年半年度报告摘要", "financial_report", []),
        ("关于独立董事辞职的公告", "governance_alert", []),
        ("关于股东取消减持计划的公告", "reduction_plan", ["reduction_plan_cancelled"]),
        ("关于公司股票撤销风险警示暨摘帽的公告", "regulatory_action", ["st_flag_removed_by_exchange_notice"]),
        ("关于召开临时股东大会的通知", "major_event", []),
    ]
    for title, exp_type, exp_flags in cases:
        ev_type, flags = EventIngestor._classify_announcement(title)
        assert ev_type == exp_type, f"title={title}"
        assert flags == exp_flags, f"title={title}"

    # Full ingest with both announcements and trading abnormal (limit chain + volume spike)
    lix = _make_full_mock_lixinger(
        ann_rows=[{"date": "2026-12-12", "title": "关于股东取消减持计划的公告"}],
        abnormal_rows=[
            {"date": "2026-12-12", "reason": "连续三个交易日收盘价格跌幅偏离值累计达到20%（连续跌停）"},
            {"date": "2026-12-12", "reason": "单日换手率异常放大"},
        ],
    )
    ing = EventIngestor(lixinger=lix)
    evs = ing.ingest({"600519": "600519.SH"}, as_of_date="2026-12-12", event_window="3d")
    assert len(evs) == 3
    assert evs[0].event_flags == ["reduction_plan_cancelled"]
    assert evs[1].event_type == "limit_up_down_chain"
    assert evs[2].event_type == "volume_spike"

    # Exception resilience in ingest
    lix_err = _make_full_mock_lixinger(
        raise_on_endpoints={"cn/company/announcement", "cn/company/trading-abnormal"}
    )
    assert EventIngestor(lixinger=lix_err).ingest({"600519": "600519.SH"}, "2026-12-12") == []

    # Taxonomy normalization
    norm, rule_srcs = normalize_event_sources(["announcement", "market_anomaly", "manual"])
    assert "announcement" in norm
    assert len(rule_srcs) >= 2


# ---------------------------------------------------------------------------
# 4. Orchestrator CLI, Portfolio Dict Validation, Modes, Replay & Dispatcher
# ---------------------------------------------------------------------------

def test_parse_portfolio_dict_and_negative_validation() -> None:
    h = parse_portfolio('{"600519.SH": {"weight": 0.4, "notional_cny": 1000000}, "000001.SZ": 0.6}')
    assert h["600519.SH"].weight == pytest.approx(0.4)
    assert h["000001.SZ"].weight == pytest.approx(0.6)

    with pytest.raises(ValueError, match="不能为负"):
        parse_portfolio('{"600519.SH": {"weight": -0.1}}')
    with pytest.raises(ValueError, match="不能为负"):
        parse_portfolio('{"600519.SH": -0.2}')
    with pytest.raises(ValueError, match="不能为空"):
        parse_watchlist("   ")
    with pytest.raises(ValueError, match="string 数组"):
        parse_watchlist("[123]")


def test_runner_cli_error_paths_and_modes(capsys: pytest.CaptureFixture[str]) -> None:
    # Invalid as-of-date
    with pytest.raises(SystemExit):
        runner_main(["scan", "--watchlist", "600519.SH", "--as-of-date", "2026/12/12", "--offline"])
    # Missing watchlist
    with pytest.raises(SystemExit):
        runner_main(["scan", "--offline"])
    # Missing cases-file for replay
    with pytest.raises(SystemExit):
        runner_main(["replay", "--offline"])

    # hybrid mode with markdown output
    rc = runner_main([
        "scan", "--watchlist", "600519.SH", "--as-of-date", "2026-12-12",
        "--mode", "hybrid", "--offline", "--state-db", ":memory:", "--cache-db", ":memory:",
        "--output-format", "markdown",
    ])
    assert rc == 0
    out_md = capsys.readouterr().out
    assert "600519.SH" in out_md

    # legacy_only mode with json output
    rc = runner_main([
        "scan", "--watchlist", "600519.SH", "--as-of-date", "2026-12-12",
        "--mode", "legacy_only", "--offline", "--state-db", ":memory:", "--cache-db", ":memory:",
    ])
    assert rc == 0
    out_legacy = json.loads(capsys.readouterr().out)
    assert out_legacy["status"] == "completed"
    assert len(out_legacy["legacy_reference"]["skills_loaded"]) >= 1

    # replay CLI end-to-end with temp cases file
    cases_payload = [
        {
            "case_id": "cli_replay_01",
            "security_id": "600519.SH",
            "event_date": "2026-12-12",
            "expected_rules": ["PLEDGE_001"],
            "features": {"pledge_ratio_controller": 0.85, "distance_to_margin_call": 0.08, "pledge_warning_announcement": True},
        }
    ]
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
        json.dump(cases_payload, tf)
        tf_path = tf.name
    try:
        rc = runner_main(["replay", "--cases-file", tf_path, "--offline", "--cache-db", ":memory:"])
        assert rc == 0
        rep = json.loads(capsys.readouterr().out)
        assert rep["metrics"]["recall"] == pytest.approx(1.0)
    finally:
        Path(tf_path).unlink(missing_ok=True)


def test_dispatcher_execute_mode_real_subprocess() -> None:
    """Verify backward-compatible dispatcher.py --execute invokes unified runner cleanly."""
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "equity_valuation_risk.risk_monitor.orchestrator.dispatcher",
            "--watchlist", "600519.SH",
            "--as-of-date", "2026-12-12",
            "--mode", "engine_only",
            "--execute",
            "--offline",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    assert payload["status"] == "completed"
    assert payload["summary"]["watchlist_size"] == 1
