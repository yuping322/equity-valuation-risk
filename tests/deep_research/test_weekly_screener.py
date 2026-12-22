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
    assert c.pos_52w is not None and 0.0 <= c.pos_52w <= 1.0
    assert c.pe_pct_5y is not None
    assert c.gross_margin_chg_pp == 0.5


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
    from equity_valuation_risk.deep_research.weekly_screener import _load_previous_weekly_snapshot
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

    tp = TushareProvider(token="dummy", post_json_fn=post)
    cached = {"meta": {"as_of": prior.isoformat()}, "candidates": [{"ticker": "600519.SH", "name": "test"}]}
    (tmp_path / f"ashare_candidates_{prior.isoformat()}.json").write_text(json.dumps(cached))
    cands, meta = build_ashare_market_snapshot(tushare_provider=tp, cache_dir=tmp_path)
    assert len(cands) == 1 and meta["as_of"] == prior.isoformat()
    assert meta["warnings"]
    cands, meta = build_ashare_market_snapshot(today.isoformat(), tushare_provider=tp, cache_dir=tmp_path)
    assert not cands and meta["as_of"] == today.isoformat()
