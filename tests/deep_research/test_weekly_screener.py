"""Tests for Track K turnaround, price position, Tushare market snapshot, and weekly research pack."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from equity_valuation_risk.deep_research.seven_track_screener import (
    ALL_EIGHT_TRACKS,
    TRACK_K_CYCLE_TURNAROUND,
    SevenTrackCandidateInput,
    SevenTrackConfig,
    classify_price_position,
    screen_seven_tracks,
)
from equity_valuation_risk.deep_research.weekly_screener import run_weekly_screen
from equity_valuation_risk.providers.market_snapshot import build_ashare_market_snapshot
from equity_valuation_risk.providers.tushare_provider import TushareProvider


def _make_turnaround(**overrides: Any) -> SevenTrackCandidateInput:
    base: dict[str, Any] = {
        "ticker": "600309.SH",
        "name": "周期化工龙头",
        "industry": "化学原料",
        "mv_yi": 200.0,
        "evr_gate": "PASS",
        "is_st": False,
        "price": 18.0,
        "pos_52w": 0.22,
        "pe_ttm": 16.0,
        "pb": 1.15,
        "pb_pct_5y": 0.18,
        "pe_pct_5y": 0.25,
        "ps_ttm": 1.2,
        "dv_ttm_pct": 2.0,
        "rev_yoy_pct": 8.0,
        "dedt_profit": 1e9,
        "dedt_yoy_pct": 22.0,
        "q_dedt_yoy_pct": 35.0,
        "ocf": 1.2e9,
        "net_income": 1.1e9,
        "gross_margin_pct": 22.0,
        "gross_margin_chg_pp": 2.5,
        "debt_ratio": 0.48,
        "goodwill_to_equity": 0.02,
        "parent_equity": 1.5e10,
        "net_cash": 2e9,
        "ann_date": "2026-08-22",
    }
    base.update(overrides)
    return SevenTrackCandidateInput(**base)


def test_track_k_turnaround_qualifies_and_rejects_bad_candidates() -> None:
    good = _make_turnaround()
    bad_high_pb = _make_turnaround(ticker="600310.SH", pb=2.8, pb_pct_5y=0.75)
    bad_no_survival = _make_turnaround(ticker="600311.SH", ocf=-5e8, net_cash=-1e9)
    bad_no_inflection = _make_turnaround(
        ticker="600312.SH",
        gross_margin_chg_pp=-0.5,
        q_dedt_yoy_pct=3.0,
        dedt_yoy_pct=2.0,
    )

    cfg = SevenTrackConfig.with_turnaround()
    assert len(ALL_EIGHT_TRACKS) == 8
    res = screen_seven_tracks([good, bad_high_pb, bad_no_survival, bad_no_inflection], config=cfg)
    k_hits = [r["ticker"] for r in res["per_track_top"][TRACK_K_CYCLE_TURNAROUND]]
    assert k_hits == ["600309.SH"]
    assert res["per_track_top"][TRACK_K_CYCLE_TURNAROUND][0]["price_position"] == "低位区"


def test_classify_price_position_zones() -> None:
    lbl_hi, _ = classify_price_position(_make_turnaround(pos_52w=0.92, pe_pct_5y=0.50, pb_pct_5y=0.50))
    lbl_lo, _ = classify_price_position(_make_turnaround(pos_52w=0.15, pe_pct_5y=0.50, pb_pct_5y=0.50))
    lbl_mid, _ = classify_price_position(_make_turnaround(pos_52w=0.55, pe_pct_5y=0.50, pb_pct_5y=0.50))
    lbl_unk, _ = classify_price_position(
        _make_turnaround(price=None, pos_52w=None, pe_pct_5y=None, pb_pct_5y=None, high_52w=None, low_52w=None)
    )
    assert lbl_hi == "高位警惕"
    assert lbl_lo == "低位区"
    assert lbl_mid == "合理区"
    assert lbl_unk == "位置未知"


def test_build_ashare_market_snapshot_with_mocked_tushare_http(tmp_path: Path) -> None:
    def _mock_post(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        api = payload["api_name"]
        params = payload.get("params") or {}
        if api == "trade_cal":
            return {
                "code": 0,
                "data": {
                    "fields": ["cal_date"],
                    "items": [["20260130"], ["20260227"], ["20260331"], ["20260430"], ["20260828"]],
                },
            }
        if api == "stock_basic":
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "name", "industry", "list_date"],
                    "items": [
                        ["600519.SH", "贵州茅台", "白酒", "20010827"],
                        ["601398.SH", "工商银行", "银行", "20061027"],
                    ],
                },
            }
        if api == "daily_basic":
            td = params.get("trade_date")
            px_map = {"20260130": 1500.0, "20260227": 1600.0, "20260331": 1700.0, "20260430": 1400.0, "20260828": 1450.0}
            px = px_map.get(td, 1500.0)
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "close", "pe_ttm", "pb", "ps_ttm", "dv_ttm", "total_mv"],
                    "items": [["600519.SH", px, 20.0, 6.5, 10.0, 3.5, 180000000.0]],
                },
            }
        if api == "fina_indicator_vip":
            p = params.get("period")
            if p == "20260630":
                return {
                    "code": 0,
                    "data": {
                        "fields": ["ts_code", "ann_date", "end_date", "update_flag", "profit_dedt", "dt_netprofit_yoy", "tr_yoy", "grossprofit_margin", "roic", "debt_to_assets", "ocfps", "q_dtprofit", "q_dtprofit_yoy"],
                        "items": [["600519.SH", "20260820", "20260630", "0", 4.5e10, 12.0, 14.0, 91.5, 16.0, 19.0, 30.0, 2e10, 11.0]],
                    },
                }
            if p == "20250630":
                return {
                    "code": 0,
                    "data": {
                        "fields": ["ts_code", "ann_date", "end_date", "update_flag", "profit_dedt", "dt_netprofit_yoy", "tr_yoy", "grossprofit_margin", "roic", "debt_to_assets", "ocfps", "q_dtprofit", "q_dtprofit_yoy"],
                        "items": [["600519.SH", "20250820", "20250630", "0", 4.0e10, 15.0, 16.0, 91.0, 15.5, 20.0, 27.0, 1.8e10, 14.0]],
                    },
                }
            return {"code": 0, "data": {"fields": [], "items": []}}
        if api == "income_vip":
            p = params.get("period")
            if p == "20260630":
                return {
                    "code": 0,
                    "data": {
                        "fields": ["ts_code", "ann_date", "f_ann_date", "end_date", "update_flag", "total_revenue", "revenue", "n_income_attr_p", "rd_exp"],
                        "items": [["600519.SH", "20260820", "20260820", "20260630", "0", 9e10, 9e10, 4.6e10, 2e8]],
                    },
                }
            return {"code": 0, "data": {"fields": [], "items": []}}
        if api == "balancesheet_vip":
            p = params.get("period")
            if p == "20260630":
                return {
                    "code": 0,
                    "data": {
                        "fields": ["ts_code", "ann_date", "f_ann_date", "end_date", "update_flag", "money_cap", "st_borr", "lt_borr", "non_cur_liab_due_1y", "bond_payable", "lease_liab", "accounts_receiv", "contract_liab", "adv_receipts", "goodwill", "total_hldr_eqy_exc_min_int", "total_assets", "total_liab"],
                        "items": [["600519.SH", "20260820", "20260820", "20260630", "0", 1.8e11, 0, 0, 0, 0, 0, 1e8, 1.2e10, 0, 0, 2.5e11, 3.1e11, 6e10]],
                    },
                }
            return {"code": 0, "data": {"fields": [], "items": []}}
        if api == "cashflow_vip":
            p = params.get("period")
            if p == "20260630":
                return {
                    "code": 0,
                    "data": {
                        "fields": ["ts_code", "ann_date", "f_ann_date", "end_date", "update_flag", "n_cashflow_act"],
                        "items": [["600519.SH", "20260820", "20260820", "20260630", "0", 5.0e10]],
                    },
                }
            return {"code": 0, "data": {"fields": [], "items": []}}
        return {"code": 0, "data": {"fields": [], "items": []}}

    tp = TushareProvider(token="dummy", post_json_fn=_mock_post)
    cands, meta = build_ashare_market_snapshot(
        "2026-08-29",
        tushare_provider=tp,
        cache_dir=tmp_path / "snap_cache",
    )
    assert meta["trade_date"] == "20260828"
    assert len(cands) == 1  # bank excluded by default
    c = cands[0]
    assert c.ticker == "600519.SH"
    assert c.price == 1450.0
    # Real forensics + fundamental risk_monitor run automatically and pass healthy Moutai
    assert c.evr_gate == "PASS"
    assert c.evr_fragility_score is not None and c.evr_fragility_score < 40.0
    assert c.risk_monitor_alerts == ()
    assert c.report_period == "2026-06-30"
    # Sparse 5-month sample must NOT be mislabeled as 52W daily range or 5Y percentile
    assert c.pos_52w is None
    assert c.high_52w is None
    assert c.low_52w is None
    assert c.pe_pct_5y is None
    assert c.pb_pct_5y is None
    assert c.gross_margin_chg_pp == 0.5
    assert meta["evr_gate_not_evaluated_count"] == 0
    assert meta["evr_gate_evaluated_count"] == 1
    assert meta["evr_gate_breakdown"] == {"PASS": 1}


def test_weekly_screen_diff_cards_and_cli_smoke(tmp_path: Path) -> None:
    value_pick = _make_turnaround(
        ticker="600100.SH",
        name="价值白马",
        industry="家用电器",
        dv_ttm_pct=5.2,
        pe_ttm=10.5,
        pb=1.4,
        ocf_yield_pct=14.0,
        ocf_to_ni=1.3,
        roic_pct=18.0,
        prev_roic_pct=16.0,
        rev_yoy_pct=12.0,
        debt_ratio=0.32,
        pos_52w=0.25,
        pe_pct_5y=0.20,
        pb_pct_5y=0.22,
    )
    high_px = _make_turnaround(
        ticker="300200.SZ",
        name="高位成长",
        industry="半导体",
        rev_yoy_pct=35.0,
        dedt_yoy_pct=45.0,
        pe_ttm=32.0,
        pb=4.2,
        pos_52w=0.95,
        pe_pct_5y=0.90,
        pb_pct_5y=0.88,
    )
    turnaround = _make_turnaround(ticker="600309.SH", name="底部反转股", pos_52w=0.20, pb_pct_5y=0.15)

    out_dir = tmp_path / "weekly"
    wl_file = tmp_path / "wl.json"
    wl_file.write_text(json.dumps({"symbols": ["600100.SH"]}), encoding="utf-8")

    # Week 1
    res1 = run_weekly_screen(
        [value_pick, high_px, turnaround],
        out_dir=out_dir,
        watchlist=wl_file,
        as_of="2026-08-22",
    )
    md1 = res1["markdown"]
    assert res1["is_baseline"] is True
    assert res1["new_entrants_count"] == 0
    assert res1["featured_new"] == []
    assert "首次基准快照" in md1
    assert "核心自选与持仓池体检（1）" in md1
    assert "主观研判卡片" in md1
    assert "周期底部 / 困境反转专项观察" in md1
    assert "高位警惕提示" in md1
    assert "evr research deep 600100.SH" in md1
    assert Path(res1["csv_file"]).exists()

    # Week 2: value_pick drops out (e.g. becomes ST)
    res2 = run_weekly_screen(
        [high_px, turnaround],
        out_dir=out_dir,
        watchlist=wl_file,
        as_of="2026-08-29",
    )
    assert any(d["ticker"] == "600100.SH" for d in res2["dropped_out"])

    # CLI smoke via --input
    in_file = tmp_path / "cands.json"
    from dataclasses import asdict

    in_file.write_text(json.dumps([asdict(value_pick), asdict(turnaround)]), encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "equity_valuation_risk.cli",
            "screen",
            "weekly",
            "--input",
            str(in_file),
            "--out-dir",
            str(tmp_path / "cli_out"),
            "--as-of",
            "2026-08-29",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    parsed = json.loads(proc.stdout)
    assert parsed["schema_version"] == "evr.weekly_research_pack.v1"


def test_weekly_skip_empty_legacy_snapshot_and_reject_empty_online_inputs(tmp_path, monkeypatch):
    from equity_valuation_risk.cli import _dispatch_screen
    from equity_valuation_risk.deep_research.weekly_screener import (
        _load_previous_weekly_snapshot,
    )
    from equity_valuation_risk.providers import market_snapshot

    good = '{"summary":{"evaluated_candidates":5},"all_matched":[]}'
    (tmp_path / "snapshot_2026-12-21.json").write_text(good)
    (tmp_path / "snapshot_2026-12-22.json").write_text('{"summary":{"evaluated_candidates":0}}')
    latest = tmp_path / "latest_snapshot.json"
    latest.write_text(good)
    assert _load_previous_weekly_snapshot(tmp_path, "2026-12-26")[0] == "2026-12-21"
    monkeypatch.setattr(market_snapshot, "build_ashare_market_snapshot", lambda **kw: ([], {}))
    assert _dispatch_screen(["weekly", "--out-dir", str(tmp_path)]) != 0
    assert latest.read_text() == good


def test_intraday_fallback_only_for_default_date(tmp_path):
    import datetime as dt
    today = dt.date.today()
    prior = today - dt.timedelta(days=1)
    def post(url, payload):
        rows = [[prior.strftime("%Y%m%d")], [today.strftime("%Y%m%d")]] if payload["api_name"] == "trade_cal" else []
        return {"code": 0, "data": {"fields": ["cal_date"], "items": rows}}

    from equity_valuation_risk.providers.market_snapshot import _SNAPSHOT_CACHE_VERSION

    tp = TushareProvider(token="dummy", post_json_fn=post)
    cached = {"meta": {"cache_version": _SNAPSHOT_CACHE_VERSION, "evaluate_evr_gates": True, "forensics_preset": "standard", "as_of": prior.isoformat()}, "candidates": [{"ticker": "600519.SH", "name": "test"}]}
    (tmp_path / f"ashare_candidates_{prior.isoformat()}.json").write_text(json.dumps(cached))
    cands, meta = build_ashare_market_snapshot(tushare_provider=tp, cache_dir=tmp_path)
    assert len(cands) == 1 and meta["as_of"] == prior.isoformat()
    assert meta["warnings"]
    cands, meta = build_ashare_market_snapshot(today.isoformat(), tushare_provider=tp, cache_dir=tmp_path)
    assert not cands and meta["as_of"] == today.isoformat()


def test_market_snapshot_no_cross_period_stitch_and_restatement_and_ttm(tmp_path: Path) -> None:
    """Verify strict end_date alignment, unified update_flag=1 preference, TTM flow, and evr_gates."""
    def _mock_post(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        api = payload["api_name"]
        p = (payload.get("params") or {}).get("period")
        if api == "trade_cal":
            return {"code": 0, "data": {"fields": ["cal_date"], "items": [["20260828"]]}}
        if api == "stock_basic":
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "name", "industry", "list_date"],
                    "items": [["000001.SZ", "对齐测试股", "化工", "20000101"]],
                },
            }
        if api == "daily_basic":
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "close", "pe_ttm", "pb", "ps_ttm", "dv_ttm", "total_mv"],
                    "items": [["000001.SZ", 10.0, 10.0, 1.0, 1.0, 3.0, 1000000.0]],
                },
            }
        if api == "fina_indicator_vip" and p == "20260630":
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "ann_date", "end_date", "update_flag", "profit_dedt", "dt_netprofit_yoy", "tr_yoy", "grossprofit_margin", "roic", "debt_to_assets", "ocfps", "q_dtprofit", "q_dtprofit_yoy"],
                    "items": [
                        ["000001.SZ", "20260820", "20260630", "0", 1e8, 10.0, 10.0, 20.0, 8.0, 30.0, 1.0, 5e7, 10.0],
                        ["000001.SZ", "20260825", "20260630", "1", 1.2e8, 12.0, 15.0, 22.0, 9.0, 30.0, 1.0, 6e7, 12.0],
                    ],
                },
            }
        if api == "income_vip":
            rev_map = {"20260630": 6e9, "20251231": 10e9, "20250630": 4e9}
            if p in rev_map:
                return {
                    "code": 0,
                    "data": {
                        "fields": ["ts_code", "ann_date", "f_ann_date", "end_date", "update_flag", "total_revenue", "revenue", "n_income_attr_p", "rd_exp"],
                        "items": [["000001.SZ", f"{p[:4]}0820" if p.endswith("0630") else "20260320", "20260820", p, "0", rev_map[p], rev_map[p], 5e8, 1e8]],
                    },
                }
        if api == "balancesheet_vip" and p == "20260630":
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "ann_date", "f_ann_date", "end_date", "update_flag", "money_cap", "st_borr", "lt_borr", "non_cur_liab_due_1y", "bond_payable", "lease_liab", "st_bonds_payable", "accounts_receiv", "contract_liab", "adv_receipts", "goodwill", "total_hldr_eqy_exc_min_int", "total_assets", "total_liab"],
                    "items": [["000001.SZ", "20260820", "20260820", "20260630", "0", 5e9, 1e9, 0, 0, 0, 0, 5e8, 1.2e9, 0, 0, 0, 8e9, 12e9, 4e9]],
                },
            }
        if api == "cashflow_vip" and p == "20260331":
            # Intentionally stale Q1 cashflow while fi/inc/bs are Q2: must NOT stitch!
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "ann_date", "f_ann_date", "end_date", "update_flag", "n_cashflow_act"],
                    "items": [["000001.SZ", "20260425", "20260425", "20260331", "0", 9e8]],
                },
            }
        return {"code": 0, "data": {"fields": [], "items": []}}

    tp = TushareProvider(token="dummy", post_json_fn=_mock_post)
    cands, meta = build_ashare_market_snapshot(
        "2026-08-29",
        tushare_provider=tp,
        cache_dir=tmp_path,
        fetch_val_history=False,
        fetch_daily_52w=False,
        evr_gates={"000001.SZ": "WATCH"},
    )
    assert len(cands) == 1
    c = cands[0]
    assert c.evr_gate == "WATCH"
    assert c.report_period == "2026-06-30"
    assert c.dedt_profit == 1.2e8  # update_flag=1 preferred over update_flag=0
    assert c.ann_date == "2026-08-25"  # max aligned ann_date
    assert c.ocf is None  # Q1 cashflow must NOT be stitched onto Q2 fi/inc/bs
    # TTM revenue = 6e9 + 10e9 - 4e9 = 12e9 -> ar_to_rev = 1.2e9 / 12e9 = 0.10
    assert c.ar_to_rev == 0.1
    # net_cash includes st_bonds_payable: 5e9 - (1e9 + 5e8) = 3.5e9
    assert c.net_cash == 3.5e9
    assert meta["incomplete_table_alignment_count"] == 1
    assert meta["evr_gate_evaluated_count"] == 1


def test_market_snapshot_daily_adjusted_52w_range(tmp_path: Path) -> None:
    """Verify 52W range uses daily forward-adjusted (qfq) high/low when >= 180 sessions exist."""
    import datetime as dt
    base = dt.date(2025, 9, 1)
    days = [(base + dt.timedelta(days=i)).strftime("%Y%m%d") for i in range(200)]

    def _mock_post(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        api = payload["api_name"]
        td = (payload.get("params") or {}).get("trade_date")
        if api == "trade_cal":
            return {"code": 0, "data": {"fields": ["cal_date"], "items": [[d] for d in days]}}
        if api == "stock_basic":
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "name", "industry", "list_date"],
                    "items": [["600001.SH", "复权测试股", "化工", "20000101"]],
                },
            }
        if api == "daily_basic":
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "close", "pe_ttm", "pb", "ps_ttm", "dv_ttm", "total_mv"],
                    "items": [["600001.SH", 15.0, 12.0, 1.5, 1.0, 3.0, 1000000.0]],
                },
            }
        if api == "daily":
            # Raw price doubles before a 2-for-1 split on day 100 (raw 20 pre-split == adj 10 post-split)
            idx = days.index(td)
            hi, lo, cl = (22.0, 18.0, 20.0) if idx < 100 else (16.0, 10.0, 15.0)
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "high", "low", "close"],
                    "items": [["600001.SH", hi, lo, cl]],
                },
            }
        if api == "adj_factor":
            idx = days.index(td)
            fac = 1.0 if idx < 100 else 2.0
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "adj_factor"],
                    "items": [["600001.SH", fac]],
                },
            }
        if api == "fina_indicator_vip" and (payload.get("params") or {}).get("period") == "20251231":
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "ann_date", "end_date", "update_flag", "profit_dedt", "dt_netprofit_yoy", "tr_yoy", "grossprofit_margin", "roic", "debt_to_assets", "ocfps", "q_dtprofit", "q_dtprofit_yoy"],
                    "items": [["600001.SH", "20260301", "20251231", "0", 1e8, 10.0, 10.0, 20.0, 8.0, 30.0, 1.0, 5e7, 10.0]],
                },
            }
        if api == "income_vip" and (payload.get("params") or {}).get("period") == "20251231":
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "ann_date", "f_ann_date", "end_date", "update_flag", "total_revenue", "revenue", "n_income_attr_p", "rd_exp"],
                    "items": [["600001.SH", "20260301", "20260301", "20251231", "0", 1e9, 1e9, 1e8, 0]],
                },
            }
        if api == "balancesheet_vip" and (payload.get("params") or {}).get("period") == "20251231":
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "ann_date", "f_ann_date", "end_date", "update_flag", "money_cap", "st_borr", "lt_borr", "non_cur_liab_due_1y", "bond_payable", "lease_liab", "st_bonds_payable", "accounts_receiv", "contract_liab", "adv_receipts", "goodwill", "total_hldr_eqy_exc_min_int", "total_assets", "total_liab"],
                    "items": [["600001.SH", "20260301", "20260301", "20251231", "0", 5e8, 0, 0, 0, 0, 0, 0, 1e8, 0, 0, 0, 1e9, 1.2e9, 2e8]],
                },
            }
        return {"code": 0, "data": {"fields": [], "items": []}}

    from equity_valuation_risk.providers.cache import RateLimiter
    tp = TushareProvider(token="dummy", rate_limiter=RateLimiter(calls_per_second=10000.0), post_json_fn=_mock_post)
    cands, meta = build_ashare_market_snapshot(
        "2026-03-20",
        tushare_provider=tp,
        cache_dir=tmp_path,
        fetch_val_history=False,
        fetch_daily_52w=True,
    )
    assert len(cands) == 1
    c = cands[0]
    # Pre-split high 22 * (1/2) = 11.0, low 18 * (1/2) = 9.0; post-split high = 16.0, low = 10.0
    assert c.high_52w == 16.0
    assert c.low_52w == 9.0
    assert c.pos_52w == round((15.0 - 9.0) / (16.0 - 9.0), 4)
    assert meta["px_52w_daily_sessions"] == 200


def test_weekly_screen_industry_cap_and_family_diversity(tmp_path: Path) -> None:
    """Verify max_per_industry caps industry crowding in featured_new on Week 2."""
    out_dir = tmp_path / "weekly_cap"
    # Week 1 baseline snapshot
    seed = _make_turnaround(ticker="000999.SZ", name="基准股", industry="家电")
    res1 = run_weekly_screen([seed], out_dir=out_dir, as_of="2026-08-22")
    assert res1["is_baseline"] is True
    assert res1["featured_new"] == []

    # Week 2: 4 aluminum stocks + 1 chemical stock
    al_stocks = [
        _make_turnaround(
            ticker=f"60010{i}.SH",
            name=f"铝业{i}",
            industry="有色金属",
            dv_ttm_pct=5.0,
            pe_ttm=8.0,
            pb=1.1,
            ocf_yield_pct=15.0,
            ocf_to_ni=1.3,
            pos_52w=0.25,
            pb_pct_5y=0.20,
        )
        for i in range(4)
    ]
    chem = _make_turnaround(
        ticker="600309.SH",
        name="万华化学",
        industry="化学原料",
        dv_ttm_pct=4.5,
        pe_ttm=11.0,
        pb=1.2,
        ocf_yield_pct=13.0,
        ocf_to_ni=1.2,
        pos_52w=0.22,
        pb_pct_5y=0.18,
    )
    res2 = run_weekly_screen(
        [*al_stocks, chem],
        out_dir=out_dir,
        as_of="2026-08-29",
        max_per_industry=2,
        max_total_new=5,
    )
    assert res2["is_baseline"] is False
    featured_inds = [r["industry"] for r in res2["featured_new"]]
    assert featured_inds.count("有色金属") == 2
    assert "化学原料" in featured_inds


def test_market_snapshot_real_forensics_and_risk_monitor_gates(tmp_path: Path) -> None:
    """Verify real forensics + risk_monitor automatically veto/reduce risky stocks and pass clean ones."""
    def _mock_post(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        api = payload["api_name"]
        p = (payload.get("params") or {}).get("period")
        if api == "trade_cal":
            return {"code": 0, "data": {"fields": ["cal_date"], "items": [["20260828"]]}}
        if api == "stock_basic":
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "name", "industry", "list_date"],
                    "items": [
                        ["600519.SH", "贵州茅台", "白酒", "20010827"],
                        ["000666.SZ", "造假高危股", "化工", "20100101"],
                        ["000777.SZ", "*ST退市风险", "化工", "20100101"],
                        ["000888.SZ", "高商誉业绩降", "传媒", "20120101"],
                    ],
                },
            }
        if api == "daily_basic":
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "close", "pe_ttm", "pb", "ps_ttm", "dv_ttm", "total_mv"],
                    "items": [
                        ["600519.SH", 1500.0, 20.0, 6.0, 10.0, 3.5, 1.8e8],
                        ["000666.SZ", 10.0, 12.0, 1.2, 1.0, 3.0, 1e6],
                        ["000777.SZ", 3.0, 15.0, 1.1, 1.0, 0.0, 3e5],
                        ["000888.SZ", 12.0, 18.0, 1.5, 1.2, 2.0, 8e5],
                    ],
                },
            }
        if api == "fina_indicator_vip" and p == "20260630":
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "ann_date", "end_date", "update_flag", "profit_dedt", "dt_netprofit_yoy", "tr_yoy", "grossprofit_margin", "roic", "debt_to_assets", "ocfps", "q_dtprofit", "q_dtprofit_yoy"],
                    "items": [
                        ["600519.SH", "20260820", "20260630", "0", 4.5e10, 12.0, 14.0, 91.5, 16.0, 19.0, 30.0, 2e10, 11.0],
                        ["000666.SZ", "20260820", "20260630", "0", 2e8, 5.0, 2.0, 25.0, 4.0, 82.0, -2.0, 1e8, 3.0],
                        ["000777.SZ", "20260820", "20260630", "0", 1e7, 2.0, 2.0, 20.0, 5.0, 40.0, 0.5, 5e6, 2.0],
                        ["000888.SZ", "20260820", "20260630", "0", 1e8, -25.0, -5.0, 35.0, 6.0, 35.0, 1.0, 4e7, -30.0],
                    ],
                },
            }
        if api == "income_vip" and p == "20260630":
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "ann_date", "f_ann_date", "end_date", "update_flag", "total_revenue", "revenue", "n_income_attr_p", "rd_exp", "int_exp", "int_inc"],
                    "items": [
                        ["600519.SH", "20260820", "20260820", "20260630", "0", 9e10, 9e10, 4.6e10, 2e8, 0.0, 2e9],
                        ["000666.SZ", "20260820", "20260820", "20260630", "0", 2e9, 2e9, 3e8, 0.0, 3e8, 1e7],
                        ["000777.SZ", "20260820", "20260820", "20260630", "0", 5e8, 5e8, 2e7, 0.0, 1e6, 1e6],
                        ["000888.SZ", "20260820", "20260820", "20260630", "0", 1e9, 1e9, 1.2e8, 0.0, 5e6, 5e6],
                    ],
                },
            }
        if api == "balancesheet_vip" and p == "20260630":
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "ann_date", "f_ann_date", "end_date", "update_flag", "money_cap", "st_borr", "lt_borr", "non_cur_liab_due_1y", "bond_payable", "lease_liab", "st_bonds_payable", "accounts_receiv", "oth_receiv", "inventories", "contract_liab", "adv_receipts", "goodwill", "total_hldr_eqy_exc_min_int", "total_assets", "total_liab"],
                    "items": [
                        # 600519: fortress cash, zero debt
                        ["600519.SH", "20260820", "20260820", "20260630", "0", 1.8e11, 0, 0, 0, 0, 0, 0, 1e8, 1e8, 4e10, 1.2e10, 0, 0, 2.5e11, 3.1e11, 6e10],
                        # 000666: severe cash-debt paradox + high AR + high other_receiv + negative OCF vs positive NI
                        ["000666.SZ", "20260820", "20260820", "20260630", "0", 4e9, 3.5e9, 1.5e9, 1e9, 0, 0, 0, 2.2e9, 1.8e9, 1e9, 0, 0, 1.2e9, 1.8e9, 1e10, 8.2e9],
                        # 000777: clean balance sheet but *ST -> ST_001 VETO
                        ["000777.SZ", "20260820", "20260820", "20260630", "0", 3e8, 0, 0, 0, 0, 0, 0, 5e7, 0, 5e7, 0, 0, 0, 6e8, 1e9, 4e8],
                        # 000888: goodwill/equity = 55% + profit_growth_yoy = -25% -> GOODWILL_001 high -> REDUCE
                        ["000888.SZ", "20260820", "20260820", "20260630", "0", 5e8, 0, 0, 0, 0, 0, 0, 5e7, 0, 5e7, 0, 0, 1.1e9, 2e9, 3e9, 1e9],
                    ],
                },
            }
        if api == "cashflow_vip" and p == "20260630":
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "ann_date", "f_ann_date", "end_date", "update_flag", "n_cashflow_act"],
                    "items": [
                        ["600519.SH", "20260820", "20260820", "20260630", "0", 5e10],
                        ["000666.SZ", "20260820", "20260820", "20260630", "0", -6e8],
                        ["000777.SZ", "20260820", "20260820", "20260630", "0", 3e7],
                        ["000888.SZ", "20260820", "20260820", "20260630", "0", 1.5e8],
                    ],
                },
            }
        return {"code": 0, "data": {"fields": [], "items": []}}

    tp = TushareProvider(token="dummy", post_json_fn=_mock_post)
    cands, meta = build_ashare_market_snapshot(
        "2026-08-29",
        tushare_provider=tp,
        cache_dir=tmp_path / "gate_cache",
        fetch_val_history=False,
        fetch_daily_52w=False,
    )
    by_tk = {c.ticker: c for c in cands}
    assert by_tk["600519.SH"].evr_gate == "PASS"
    assert by_tk["000666.SZ"].evr_gate == "VETO"
    assert by_tk["000666.SZ"].evr_fragility_score is not None and by_tk["000666.SZ"].evr_fragility_score >= 70.0
    assert by_tk["000777.SZ"].evr_gate == "VETO"
    assert any("ST_001" in a for a in by_tk["000777.SZ"].risk_monitor_alerts)
    assert by_tk["000888.SZ"].evr_gate in {"REDUCE", "VETO"}
    assert any("GOODWILL_001" in a for a in by_tk["000888.SZ"].risk_monitor_alerts)
    assert meta["risk_monitor_triggered_count"] >= 2

    # Disabling evaluate_evr_gates must mark all stocks NOT_EVALUATED (never default PASS)
    cands_off, meta_off = build_ashare_market_snapshot(
        "2026-08-29",
        tushare_provider=tp,
        cache_dir=tmp_path / "gate_cache_off",
        fetch_val_history=False,
        fetch_daily_52w=False,
        evaluate_evr_gates=False,
    )
    assert all(c.evr_gate == "NOT_EVALUATED" for c in cands_off)
    assert meta_off["evr_gate_not_evaluated_count"] == 4


def test_market_snapshot_consolidated_report_type_and_update_flag_split(tmp_path: Path) -> None:
    """Verify report_type='1', update_flag splitting, parent-row exclusion, and restatement priority."""
    calls: list[tuple[str, dict[str, Any]]] = []

    def _mock_post(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        api = payload["api_name"]
        params = dict(payload.get("params") or {})
        calls.append((api, params))
        if api == "trade_cal":
            return {"code": 0, "data": {"fields": ["cal_date"], "items": [["20260828"]]}}
        if api == "stock_basic":
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "name", "industry", "list_date"],
                    "items": [["600519.SH", "贵州茅台", "白酒", "20010827"]],
                },
            }
        if api == "daily_basic":
            return {
                "code": 0,
                "data": {
                    "fields": ["ts_code", "close", "pe_ttm", "pb", "ps_ttm", "dv_ttm", "total_mv"],
                    "items": [["600519.SH", 1450.0, 20.0, 6.5, 10.0, 3.5, 180000000.0]],
                },
            }
        p = params.get("period")
        uf = params.get("update_flag")
        if api == "fina_indicator_vip":
            assert uf in {"0", "1"}
            if p == "20260630" and uf == "0":
                return {
                    "code": 0,
                    "data": {
                        "fields": ["ts_code", "ann_date", "end_date", "update_flag", "profit_dedt", "dt_netprofit_yoy", "tr_yoy", "grossprofit_margin", "roic", "debt_to_assets", "ocfps", "q_dtprofit", "q_dtprofit_yoy"],
                        "items": [["600519.SH", "20260820", "20260630", "0", 4.0e10, 10.0, 12.0, 91.0, 15.0, 19.0, 28.0, 1.8e10, 10.0]],
                    },
                }
            if p == "20260630" and uf == "1":
                return {
                    "code": 0,
                    "data": {
                        "fields": ["ts_code", "ann_date", "end_date", "update_flag", "profit_dedt", "dt_netprofit_yoy", "tr_yoy", "grossprofit_margin", "roic", "debt_to_assets", "ocfps", "q_dtprofit", "q_dtprofit_yoy"],
                        "items": [["600519.SH", "20260825", "20260630", "1", 4.5e10, 12.0, 14.0, 91.5, 16.0, 19.0, 30.0, 2.0e10, 11.0]],
                    },
                }
        if api == "income_vip":
            assert params.get("report_type") == "1"
            assert uf in {"0", "1"}
            if p == "20260630" and uf == "0":
                return {
                    "code": 0,
                    "data": {
                        "fields": ["ts_code", "ann_date", "f_ann_date", "end_date", "report_type", "update_flag", "total_revenue", "revenue", "n_income_attr_p", "rd_exp"],
                        "items": [
                            ["600519.SH", "20260820", "20260820", "20260630", "6", "0", 1e9, 1e9, 5e8, 1e7],
                            ["600519.SH", "20260820", "20260820", "20260630", "1", "0", 9e10, 9e10, 4.6e10, 2e8],
                        ],
                    },
                }
        if api == "balancesheet_vip":
            assert params.get("report_type") == "1"
            assert uf in {"0", "1"}
            if p == "20260630" and uf == "0":
                return {
                    "code": 0,
                    "data": {
                        "fields": ["ts_code", "ann_date", "f_ann_date", "end_date", "report_type", "update_flag", "money_cap", "st_borr", "lt_borr", "non_cur_liab_due_1y", "bond_payable", "lease_liab", "st_bonds_payable", "accounts_receiv", "oth_receiv", "inventories", "contract_liab", "adv_receipts", "goodwill", "total_hldr_eqy_exc_min_int", "total_assets", "total_liab"],
                        "items": [
                            ["600519.SH", "20260820", "20260820", "20260630", "6", "0", 1e9, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1e9, 2e9, 1e9],
                            ["600519.SH", "20260820", "20260820", "20260630", "1", "0", 1.8e11, 0, 0, 0, 0, 0, 0, 1e8, 0, 0, 1.2e10, 0, 0, 2.5e11, 3.1e11, 6e10],
                        ],
                    },
                }
        if api == "cashflow_vip":
            assert params.get("report_type") == "1"
            assert uf in {"0", "1"}
            if p == "20260630" and uf == "0":
                return {
                    "code": 0,
                    "data": {
                        "fields": ["ts_code", "ann_date", "f_ann_date", "end_date", "report_type", "update_flag", "n_cashflow_act", "c_pay_acq_const_fiolta"],
                        "items": [
                            ["600519.SH", "20260820", "20260820", "20260630", "6", "0", 1e9, 0],
                            ["600519.SH", "20260820", "20260820", "20260630", "1", "0", 5.0e10, 1e9],
                        ],
                    },
                }
        return {"code": 0, "data": {"fields": [], "items": []}}

    tp = TushareProvider(token="dummy", post_json_fn=_mock_post)
    cands, _ = build_ashare_market_snapshot(
        "2026-08-29",
        tushare_provider=tp,
        cache_dir=tmp_path / "rt_cache",
        fetch_val_history=False,
        fetch_daily_52w=False,
    )
    assert len(cands) == 1
    c = cands[0]
    # update_flag='1' restatement still wins over '0'
    assert c.dedt_profit == 4.5e10
    assert c.ann_date == "2026-08-25"
    # Parent-only report_type='6' rows were filtered out
    assert c.net_income == 4.6e10
    assert c.ocf == 5.0e10
    assert c.parent_equity == 2.5e11
    assert c.net_cash == 1.8e11
    # Both update_flag='0' and '1' were queried for each *_vip endpoint
    for api_name in ("fina_indicator_vip", "income_vip", "balancesheet_vip", "cashflow_vip"):
        flags = {p.get("update_flag") for a, p in calls if a == api_name}
        assert flags == {"0", "1"}


def test_weekly_screen_full_market_empty_watchlist(tmp_path: Path) -> None:
    turnaround = _make_turnaround(ticker="600309.SH", name="底部反转股", pos_52w=0.20, pb_pct_5y=0.15)
    res = run_weekly_screen(
        [turnaround],
        out_dir=tmp_path / "weekly_full",
        watchlist=None,
        as_of="2026-08-29",
    )
    md = res["markdown"]
    assert "全市场观察模式" in md
    assert "扫一遍顶部各轨道命中数与行业/宏观分布" in md
    assert res["watchlist_summary"] == []
