"""Regression tests for Phase 1 bug fixes, fundamental profile filter, and provider doctor."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd

from equity_valuation_risk.deep_research.recurring_runner import (
    _attach_interim_if_newer,
    render_diff_markdown,
)
from equity_valuation_risk.deep_research.snapshot_diff import compute_snapshot_diff
from equity_valuation_risk.earnings.storage.lixinger_provider import (
    LixingerEarningsProvider,
)
from equity_valuation_risk.earnings.storage.tushare_akshare_provider import (
    TushareAkshareProvider,
)
from equity_valuation_risk.providers.doctor import run_provider_doctor
from equity_valuation_risk.risk_monitor.data.event_ingestor import EventIngestor
from equity_valuation_risk.risk_monitor.orchestrator.runner import (
    filter_rules_by_profile,
    load_active_rules,
)


def test_lixinger_earnings_fetch_daily_events_does_not_truncate_newest() -> None:
    rows: list[dict[str, Any]] = []
    # 550 older forecasts + 2 newest forecasts for 2026-01-20
    for i in range(550):
        rows.append(
            {
                "股票代码": f"{i + 1:06d}",
                "股票简称": f"旧股{i}",
                "预测指标": "归属于上市公司股东的净利润",
                "预测数值": 1e8,
                "业绩变动幅度": 20.0,
                "上年同期值": 8e7,
                "公告日期": "2026-01-10",
            }
        )
    for code, nm in (("600519", "最新龙头A"), ("300760", "最新龙头B")):
        rows.append(
            {
                "股票代码": code,
                "股票简称": nm,
                "预测指标": "归属于上市公司股东的净利润",
                "预测数值": 5e8,
                "业绩变动幅度": 50.0,
                "上年同期值": 3e8,
                "公告日期": "2026-01-20",
            }
        )
    df = pd.DataFrame(rows)
    provider = LixingerEarningsProvider(
        lixinger_token="",
        lixinger_post_fn=lambda ep, params: [],
        yjyg_fetcher=lambda period: df if period == "20251231" else pd.DataFrame(),
        consensus_fetcher=lambda code, yr: (None, 0, 999),
    )
    daily = provider.fetch_daily_events(date(2026, 1, 20))
    codes = sorted(ev.stock_code for ev in daily)
    assert codes == ["300760.SZ", "600519.SH"]


def test_tushare_earnings_fetch_forecast_batch_sorts_newest_first_and_filters() -> None:
    class _FakePro:
        def forecast(self, period: str) -> pd.DataFrame:
            rows = []
            for i in range(520):
                rows.append(
                    {
                        "ts_code": f"{i + 1:06d}.SZ",
                        "ann_date": "20260105",
                        "net_profit_min": 1000.0,
                        "net_profit_max": 1200.0,
                        "p_change_min": 10.0,
                        "p_change_max": 20.0,
                        "last_parent_net": 900.0,
                    }
                )
            rows.append(
                {
                    "ts_code": "600519.SH",
                    "ann_date": "20260119",
                    "net_profit_min": 50000.0,
                    "net_profit_max": 55000.0,
                    "p_change_min": 30.0,
                    "p_change_max": 40.0,
                    "last_parent_net": 40000.0,
                }
            )
            return pd.DataFrame(rows)

        def trade_cal(self, **kwargs: Any) -> pd.DataFrame:
            return pd.DataFrame({"cal_date": ["20260105", "20260106", "20260119", "20260120"]})

        def daily(self, ts_code: str, start_date: str, end_date: str) -> pd.DataFrame:
            # Need >= 21 rows ending after target_date
            dates = [f"202512{d:02d}" for d in range(1, 29)] + ["20260119", "20260120"]
            return pd.DataFrame(
                {
                    "trade_date": dates,
                    "open": [100.0] * len(dates),
                    "close": [102.0] * len(dates),
                    "high": [103.0] * len(dates),
                    "low": [99.0] * len(dates),
                    "pct_chg": [2.0] * len(dates),
                    "amount": [1e6] * len(dates),
                }
            )

        def top_inst(self, trade_date: str) -> pd.DataFrame:
            return pd.DataFrame()

        def fina_indicator(self, **kwargs: Any) -> pd.DataFrame:
            return pd.DataFrame()

        def balancesheet(self, **kwargs: Any) -> pd.DataFrame:
            return pd.DataFrame()

        def report_rc(self, **kwargs: Any) -> pd.DataFrame:
            return pd.DataFrame()

    provider = TushareAkshareProvider.__new__(TushareAkshareProvider)
    provider.pro = _FakePro()
    provider.sleep_sec = 0.0
    provider._cal_cache = []
    provider._daily_cache = {}
    provider._lhb_cache = {}
    provider._fina_cache = {}
    provider._consensus_cache = {}

    events = provider.fetch_forecast_batch("20251231", limit=10, target_date=date(2026, 1, 20))
    assert [e.stock_code for e in events] == ["600519.SH"]


def test_event_ingestor_reads_lixinger_linktext_and_raw_types() -> None:
    class _FakeLixinger:
        def fetch_announcements(self, code: str, as_of_date: str, lookback_days: int = 1) -> list[dict[str, Any]]:
            return [
                {"date": "2026-04-20", "linkText": "2025年年度报告", "types": ["fs"]},
                {"date": "2026-04-20", "linkText": "关于控股股东部分股份质押的公告", "types": ["other"]},
                {"date": "2026-04-20", "linkText": "重要事项公告", "types": ["i_l"]},
            ]

        def fetch_trading_abnormal(self, code: str, as_of_date: str, lookback_days: int = 1) -> list[dict[str, Any]]:
            return []

    ing = EventIngestor(lixinger=_FakeLixinger())  # type: ignore[arg-type]
    evs = ing.ingest({"600519": "600519.SH"}, "2026-04-20", allowed_sources=["announcement"])
    assert [e.event_type for e in evs] == ["financial_report", "pledge_update", "regulatory_action"]
    assert evs[0].title == "2025年年度报告"


def test_attach_interim_does_not_copy_prior_annual_ocf() -> None:
    ledger = {
        "symbol": "600519.SH",
        "periods": [
            {
                "report_period": "2025-12-31",
                "revenue": 1000.0,
                "net_profit_parent": 300.0,
                "ocf": 350.0,
                "monetary_funds": 500.0,
                "parent_equity": 2000.0,
                "total_assets": 2800.0,
            }
        ],
    }
    updated = _attach_interim_if_newer(
        ledger,
        {
            "report_date": "2026-03-31",
            "ann_date": "2026-04-25",
            "revenue": 300.0,
            "net_income": 90.0,
            "operating_cash_flow": None,
            "cash": None,
            "book_value": None,
        },
    )
    new_p = updated["periods"][-1]
    assert new_p["report_period"] == "2026-03-31"
    assert new_p["ocf"] is None
    assert new_p["monetary_funds"] is None
    assert new_p["parent_equity"] is None
    assert new_p["total_assets"] is None
    assert new_p["is_partial_interim"] is True
    assert "ocf" in new_p["interim_missing_fields"]


def test_snapshot_diff_blocks_stale_target_upside_trigger() -> None:
    prev = [{"symbol": "600519.SH", "market": "CN", "kill_switch": "PASS", "fqe_grade": "A", "upside_pct": 10.0}]
    curr_stale = [
        {
            "symbol": "600519.SH",
            "market": "CN",
            "name": "测试股",
            "kill_switch": "PASS",
            "fqe_grade": "A",
            "upside_pct": 35.0,
            "target_price_stale": True,
            "target_price_stale_reason": "存在新财报 (2026-08-25 > 目标价基准 2026-04-01)",
        }
    ]
    diff = compute_snapshot_diff(prev, curr_stale, upside_trigger_pct=20.0)
    assert diff["new_upside_triggers"] == []
    assert len(diff["stale_target_warnings"]) == 1
    md = render_diff_markdown(
        diff,
        peak_warnings=[],
        as_of="2026-09-01",
        prev_as_of="2026-08-20",
        failed_symbols=[{"symbol": "000001.SZ", "error": "ValueError: bad data"}],
    )
    assert "目标价过期待重算提示" in md
    assert "失败标的明细" in md


def test_risk_monitor_fundamental_profile_filters_short_term_rules() -> None:
    all_rules = load_active_rules()
    fund_rules = filter_rules_by_profile(all_rules, "fundamental")
    fund_ids = {r["rule_id"] for r in fund_rules}
    assert len(fund_rules) < len(all_rules)
    assert not any(rid.startswith(("LIMIT_", "LIQ_", "MARGIN_")) for rid in fund_ids)
    for keep_prefix in ("PLEDGE_", "GOODWILL_", "LOCKUP_", "ST_", "SHH_"):
        assert any(rid.startswith(keep_prefix) for rid in fund_ids)


def test_evr_doctor_cli_and_probe_hook() -> None:
    report = run_provider_doctor(check_network=True, probe_fn=lambda name: (True, f"{name}-ok"))
    assert isinstance(report.to_dict(), dict)
    proc = subprocess.run(
        [sys.executable, "-m", "equity_valuation_risk.cli", "doctor", "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode in (0, 1)
    payload = json.loads(proc.stdout)
    assert "providers" in payload
