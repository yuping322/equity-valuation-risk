"""Tests for the two-stage A-share earnings time-window watcher."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from equity_valuation_risk.research.earnings_watcher import (
    EVENT_FORECAST,
    EVENT_PERIODIC,
    TIER1_CORE,
    TIER2_POOL,
    TIER3_MARKET,
    resolve_tiers,
    run_earnings_watch,
)


def _sample_ledger(symbol: str, *, report_period: str = "2026-06-30", pub_date: str = "2026-08-25") -> dict:
    return {
        "instrument_id": f"CN:{symbol}",
        "symbol": symbol,
        "name": "核心测试",
        "market": "CN",
        "industry": "白酒",
        "as_of": pub_date,
        "market_data": {
            "as_of": pub_date,
            "price": 100.0,
            "shares_outstanding": 1e8,
            "market_cap": 1e10,
        },
        "periods": [
            {
                "report_period": "2024-12-31",
                "period_type": "FY",
                "published_date": "2025-03-31",
                "known_at": "2025-03-31",
                "revenue": 10e8,
                "operating_profit": 2.5e8,
                "net_profit_parent": 2e8,
                "ocf": 2.2e8,
                "capex": 0.2e8,
                "monetary_funds": 5e8,
                "parent_equity": 12e8,
                "total_assets": 18e8,
                "total_liabilities": 6e8,
            },
            {
                "report_period": "2025-12-31",
                "period_type": "FY",
                "published_date": "2026-03-31",
                "known_at": "2026-03-31",
                "revenue": 11e8,
                "operating_profit": 2.8e8,
                "net_profit_parent": 2.2e8,
                "ocf": 2.5e8,
                "capex": 0.2e8,
                "monetary_funds": 6e8,
                "parent_equity": 14e8,
                "total_assets": 20e8,
                "total_liabilities": 6e8,
            },
            {
                "report_period": report_period,
                "period_type": "H1",
                "published_date": pub_date,
                "known_at": pub_date,
                "revenue": 6.5e8,
                "operating_profit": 1.6e8,
                "net_profit_parent": 1.3e8,
                "ocf": 1.4e8,
                "capex": 0.1e8,
                "monetary_funds": 6.5e8,
                "parent_equity": 15e8,
                "total_assets": 21e8,
                "total_liabilities": 6e8,
            },
        ],
    }


def test_resolve_tiers_and_two_stage_dedup_and_waiting_to_ready(tmp_path: Path) -> None:
    wl_file = tmp_path / "watchlist.json"
    wl_file.write_text(json.dumps({"symbols": ["600519.SH"]}), encoding="utf-8")
    pool_file = tmp_path / "pool.json"
    pool_file.write_text(json.dumps({"all_matched": [{"ticker": "300760.SZ"}]}), encoding="utf-8")

    t1, t2 = resolve_tiers(watchlist_path=wl_file, pool_file=pool_file)
    assert t1 == {"600519.SH"}
    assert t2 == {"300760.SZ"}

    events_file = tmp_path / "events.json"
    events_file.write_text(
        json.dumps(
            [
                {
                    "symbol": "600519.SH",
                    "name": "核心白酒",
                    "report_period": "2026-06-30",
                    "event_type": EVENT_PERIODIC,
                    "ann_date": "2026-08-25",
                    "headline": "2026年半年度报告",
                    "metrics": {"revenue_yoy_pct": 14.5, "dedt_yoy_pct": 16.0, "roe_pct": 15.2},
                    "price_context": {"price": 1450.0, "pe_ttm": 20.5, "pb": 7.2, "pos_52w": 0.25},
                },
                {
                    "symbol": "300760.SZ",
                    "name": "观察器械",
                    "report_period": "2026-06-30",
                    "event_type": EVENT_FORECAST,
                    "ann_date": "2026-08-25",
                    "headline": "2026年中报预告预增",
                    "metrics": {"net_profit_mid_wan": 500000.0, "net_profit_yoy_pct": 30.0, "last_parent_net_wan": 380000.0},
                    "price_context": {"price": 260.0, "pe_ttm": 26.0, "pos_52w": 0.90},
                },
                {
                    "symbol": "002415.SZ",
                    "name": "全市场超预期",
                    "report_period": "2026-06-30",
                    "event_type": EVENT_FORECAST,
                    "ann_date": "2026-08-25",
                    "headline": "业绩大幅预增",
                    "metrics": {"net_profit_mid_wan": 450000.0, "net_profit_yoy_pct": 55.0, "last_parent_net_wan": 290000.0},
                    "price_context": {"price": 32.0, "pe_ttm": 18.0, "pos_52w": 0.45},
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    state_dir = tmp_path / "watch_state"
    out_dir = tmp_path / "watch_out"

    # Run 1: Stage fast -> captures all 3 grouped by tier + price position labels
    res1 = run_earnings_watch(
        stage="fast",
        as_of="2026-08-25",
        state_dir=state_dir,
        out_dir=out_dir,
        watchlist_path=wl_file,
        pool_file=pool_file,
        offline_events_path=events_file,
    )
    assert res1["new_events_count"] == 3
    assert res1["skipped_duplicates"] == 0
    tiers = {e["symbol"]: e["tier"] for e in res1["new_events"]}
    assert tiers == {"600519.SH": TIER1_CORE, "300760.SZ": TIER2_POOL, "002415.SZ": TIER3_MARKET}
    assert "低位区" in res1["markdown"]
    assert "高位警惕" in res1["markdown"]
    assert "建议优先核查" in res1["markdown"]

    # Run 2: Stage full WITHOUT ledger ready -> dedups events and puts 600519.SH into waiting_data
    res2 = run_earnings_watch(
        stage="full",
        as_of="2026-08-25",
        state_dir=state_dir,
        out_dir=out_dir,
        watchlist_path=wl_file,
        pool_file=pool_file,
        offline_events_path=events_file,
    )
    assert res2["new_events_count"] == 0
    assert res2["skipped_duplicates"] == 3
    assert any("600519.SH" in w for w in res2["waiting_data"])

    # Run 3: Stage full WITH ledger ready -> promotes official snapshot & writes one-page summary
    led_dir = tmp_path / "ledgers"
    led_dir.mkdir()
    (led_dir / "600519.SH.json").write_text(
        json.dumps(_sample_ledger("600519.SH"), ensure_ascii=False),
        encoding="utf-8",
    )
    res3 = run_earnings_watch(
        stage="full",
        as_of="2026-08-26",
        state_dir=state_dir,
        out_dir=out_dir,
        watchlist_path=wl_file,
        pool_file=pool_file,
        offline_events_path=events_file,
        offline_ledgers_dir=led_dir,
    )
    assert res3["official_summaries_count"] == 1
    assert res3["waiting_data_count"] == 0
    sum_path = Path(res3["official_summaries"][0]["summary_path"])
    assert sum_path.exists()
    assert "研究一页摘要" in sum_path.read_text(encoding="utf-8")


def test_evr_watch_earnings_cli_smoke(tmp_path: Path) -> None:
    ev_file = tmp_path / "ev.json"
    ev_file.write_text(json.dumps([]), encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "equity_valuation_risk.cli",
            "watch",
            "earnings",
            "--stage",
            "fast",
            "--as-of",
            "2026-08-25",
            "--state-dir",
            str(tmp_path / "st"),
            "--out-dir",
            str(tmp_path / "out"),
            "--offline-events",
            str(ev_file),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(proc.stdout)
    assert data["schema_version"] == "evr.earnings_watcher.v1"
    assert data["new_events_count"] == 0


def test_announcement_window_includes_previous_day_and_filters_response(tmp_path):
    from equity_valuation_risk.providers.tushare_provider import TushareProvider

    calls = []
    def post(url, payload):
        api = payload["api_name"]
        rows = []
        if api in ("forecast", "fina_indicator_vip"):
            calls.append((api, payload["params"]))
            rows = [["600519.SH", "20261221", "20260930"], ["600519.SH", "20261220", "20260930"]]
        return {"code": 0, "data": {"fields": ["ts_code", "ann_date", "end_date"], "items": rows}}

    watch = tmp_path / "watch.json"
    watch.write_text('{"symbols": ["600519.SH"]}')
    result = run_earnings_watch(
        stage="fast", as_of="2026-12-22", lookback_days=2, state_dir=tmp_path / "state",
        out_dir=tmp_path / "out", watchlist_path=watch, use_eastmoney_fallback=False,
        tushare_provider=TushareProvider(token="dummy", post_json_fn=post),
    )
    assert calls == [(api, {"ann_date": day}) for api in ("forecast", "fina_indicator_vip")
                     for day in ("20261221", "20261222")]
    assert not result["warnings"]
    assert result["new_events_count"] == 2
    assert result["skipped_duplicates"] == 0


def test_earnings_watcher_caps_recompute_skips_stale_and_handles_trade_cal_error(tmp_path: Path) -> None:
    from equity_valuation_risk.providers.tushare_provider import TushareAPIError, TushareProvider
    from equity_valuation_risk.research.event_store import ResearchEventStore

    # 1. Stale waiting_data skipped & max_full_recompute caps active backlog
    st_dir = tmp_path / "state_cap"
    store = ResearchEventStore(st_dir)
    watch = tmp_path / "watch.json"
    watch.write_text(json.dumps({"symbols": ["600519.SH", "000858.SZ", "600036.SH", "000001.SZ"]}), encoding="utf-8")

    for sym, ing in [
        ("600519.SH", "2026-12-24"),
        ("000858.SZ", "2026-12-23"),
        ("600036.SH", "2026-12-22"),
        ("000001.SZ", "2026-10-01"),  # stale (>30d)
    ]:
        store.ingest_event(
            instrument_id=f"CN:{sym}",
            source="test",
            announcement_id=f"p:{sym}:2026-09-30",
            event_type="periodic_report",
            report_period="2026-09-30",
            published_at=ing,
            ingested_at=ing,
            payload={"symbol": sym, "tier": "TIER1_CORE", "report_period": "2026-09-30", "event_type": "periodic_report"},
        )

    ev_file = tmp_path / "empty.json"
    ev_file.write_text("[]", encoding="utf-8")
    res_cap = run_earnings_watch(
        stage="full",
        as_of="2026-12-25",
        state_dir=st_dir,
        out_dir=tmp_path / "out_cap",
        watchlist_path=watch,
        offline_events_path=ev_file,
        max_full_recompute=2,
        max_waiting_age_days=30,
    )
    assert res_cap["waiting_data_count"] == 2
    assert any("单次上限 (2)" in w for w in res_cap["warnings"])
    assert any("剩余 1 条" in w for w in res_cap["warnings"])

    # 2. trade_cal failure falls back cleanly to calendar dates
    def _post_no_cal(_url: str, payload: dict[str, object]) -> dict[str, object]:
        api = payload["api_name"]
        if api == "trade_cal":
            raise TushareAPIError("trade_cal", -1, "temporary glitch")
        if api == "forecast":
            return {"code": 0, "data": {"fields": ["ts_code", "ann_date", "end_date"], "items": [["600519.SH", "20261225", "20261231"]]}}
        return {"code": 0, "data": {"fields": ["ts_code", "ann_date", "end_date"], "items": []}}

    res_fb = run_earnings_watch(
        stage="fast",
        as_of="2026-12-25",
        lookback_days=2,
        state_dir=tmp_path / "state_fb",
        out_dir=tmp_path / "out_fb",
        watchlist_path=watch,
        use_eastmoney_fallback=False,
        tushare_provider=TushareProvider(token="dummy", post_json_fn=_post_no_cal),
    )
    assert res_fb["new_events_count"] == 1
    assert any("trade_cal unavailable" in w for w in res_fb["warnings"])


def test_earnings_watcher_stage2_evaluates_real_thesis_and_mirrors_case(tmp_path: Path) -> None:
    from equity_valuation_risk.research.monitoring import (
        ThesisIndicator,
        ThesisRecord,
        load_thesis_ledger,
        save_thesis_ledger,
    )

    wl_file = tmp_path / "watch.json"
    wl_file.write_text(json.dumps({"symbols": ["600519.SH"]}), encoding="utf-8")
    events_file = tmp_path / "events.json"
    events_file.write_text(
        json.dumps(
            [
                {
                    "symbol": "600519.SH",
                    "name": "贵州茅台",
                    "report_period": "2025-12-31",
                    "event_type": "periodic_report",
                    "ann_date": "2026-04-01",
                    "headline": "2025年年度报告",
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # Case with a hard falsifier requiring gross_margin >= 0.90 (actual in ledger is ~0.20 -> FALSIFIED_DOWNGRADE)
    cases_root = tmp_path / "cases"
    cdir = cases_root / "600519"
    save_thesis_ledger(
        cdir,
        ThesisRecord(
            thesis_id="THESIS_600519",
            instrument_id="CN:600519.SH",
            claim="超高毛利护城河",
            owner="analyst",
            expires_at="2027-12-31",
            indicators=(
                ThesisIndicator(
                    indicator_id="GM_HARD",
                    metric="gross_margin",
                    period_basis="FY",
                    operator=">=",
                    threshold=0.90,
                    consecutive_periods_required=2,
                    is_hard_falsifier=True,
                ),
            ),
        ),
    )

    # Build a 2-year ledger whose FY gross_margin is 0.40 (< 0.90) in both FY2024 and FY2025
    led = _sample_ledger("600519.SH")
    led["periods"] = [
        {
            **led["periods"][0],
            "report_period": "2024-12-31",
            "published_date": "2025-04-01",
            "known_at": "2025-04-01",
            "period_type": "FY",
            "revenue": 1000.0,
            "gross_profit": 400.0,
        },
        {
            **led["periods"][0],
            "report_period": "2025-12-31",
            "published_date": "2026-04-01",
            "known_at": "2026-04-01",
            "period_type": "FY",
            "revenue": 1100.0,
            "gross_profit": 440.0,
        },
    ]
    led_dir = tmp_path / "ledgers"
    led_dir.mkdir()
    (led_dir / "600519.SH.json").write_text(json.dumps(led, ensure_ascii=False), encoding="utf-8")

    res = run_earnings_watch(
        stage="both",
        as_of="2026-04-02",
        state_dir=tmp_path / "state",
        out_dir=tmp_path / "out",
        watchlist_path=wl_file,
        case_dirs=[cases_root],
        offline_events_path=events_file,
        offline_ledgers_dir=led_dir,
    )
    assert res["official_summaries_count"] == 1
    assert res["official_summaries"][0]["thesis_state"] == "FALSIFIED_DOWNGRADE"

    updated = load_thesis_ledger(cdir)
    assert updated.lifecycle_state.value == "FALSIFIED_DOWNGRADE"
    assert len(updated.review_history) == 1
    assert (cdir / "ledger.json").is_file()
    mirrored_md = (cdir / "integrated" / "one_page_summary.md").read_text(encoding="utf-8")
    assert "FALSIFIED_DOWNGRADE" in mirrored_md


def test_full_market_empty_watchlist_tier3_periodic_and_no_code_collision(tmp_path: Path) -> None:
    """Verify full-market empty-watchlist mode, Tier 3 periodic >=25% retention, and no code collision."""
    wl_file = tmp_path / "empty_wl.json"
    wl_file.write_text(json.dumps({"symbols": []}), encoding="utf-8")

    events_file = tmp_path / "events.json"
    events_file.write_text(
        json.dumps(
            [
                {
                    "symbol": "002415.SZ",
                    "name": "同股双披露",
                    "report_period": "2026-06-30",
                    "event_type": EVENT_FORECAST,
                    "ann_date": "2026-08-25",
                    "headline": "2026年中报预告预增",
                    "metrics": {"net_profit_mid_wan": 450000.0, "net_profit_yoy_pct": 50.0, "last_parent_net_wan": 300000.0},
                    "price_context": {"price": 32.0, "pe_ttm": 18.0, "pos_52w": 0.40},
                },
                {
                    "symbol": "002415.SZ",
                    "name": "同股双披露",
                    "report_period": "2026-06-30",
                    "event_type": "earnings_express",
                    "ann_date": "2026-08-25",
                    "headline": "2026年中报业绩快报",
                    "metrics": {"revenue": 2e10, "net_profit": 4.8e9, "net_profit_yoy_pct": 60.0},
                    "price_context": {"price": 32.0, "pe_ttm": 18.0, "pos_52w": 0.40},
                },
                {
                    "symbol": "600036.SH",
                    "name": "高增定期财报",
                    "report_period": "2026-06-30",
                    "event_type": EVENT_PERIODIC,
                    "ann_date": "2026-08-25",
                    "headline": "2026年半年度报告",
                    "metrics": {"dedt_yoy_pct": 28.0, "revenue_yoy_pct": 15.0, "roe_pct": 14.0},
                    "price_context": {"price": 35.0, "pe_ttm": 7.0, "pb": 0.9, "pos_52w": 0.30},
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    res = run_earnings_watch(
        stage="fast",
        as_of="2026-08-25",
        state_dir=tmp_path / "st",
        out_dir=tmp_path / "out",
        watchlist_path=wl_file,
        offline_events_path=events_file,
    )
    assert res["new_events_count"] == 3
    ev_types = {(e["symbol"], e["event_type"]) for e in res["new_events"]}
    assert ev_types == {
        ("002415.SZ", EVENT_FORECAST),
        ("002415.SZ", "earnings_express"),
        ("600036.SH", EVENT_PERIODIC),
    }
    md = res["markdown"]
    assert "全市场观察模式" in md
    assert "1. 核心自选/持仓池" not in md



