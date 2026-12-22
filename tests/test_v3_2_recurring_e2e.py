"""End-to-end sensitivity drill tests for v3.2.0 recurring monitor (price drop + cash-flow cliff + CN interim)."""
from __future__ import annotations

import json
from pathlib import Path

from equity_valuation_risk.deep_research.recurring_runner import (
    _parse_cn_interim_rows,
    run_recurring_snapshot,
)


def _write_quality_ledger(case_dir: Path, symbol: str, name: str, *, price: float, ocf_2025: float) -> None:
    case_dir.mkdir(parents=True, exist_ok=True)
    ledger = {
        "instrument_id": f"CN:{symbol}",
        "symbol": symbol,
        "name": name,
        "market": "CN",
        "industry": "医疗器械",
        "as_of": "2026-12-19",
        "market_data": {
            "as_of": "2026-12-19",
            "price": price,
            "shares_outstanding": 1000.0,
            "market_cap": price * 1000.0,
        },
        "periods": [
            {
                "report_period": "2023-12-31",
                "published_date": "2024-03-31",
                "known_at": "2024-03-31",
                "revenue": 10000.0,
                "operating_profit": 2500.0,
                "net_profit_parent": 2000.0,
                "ocf": 2100.0,
                "capex": 200.0,
                "monetary_funds": 6000.0,
                "parent_equity": 14000.0,
                "total_assets": 20000.0,
            },
            {
                "report_period": "2024-12-31",
                "published_date": "2025-03-31",
                "known_at": "2025-03-31",
                "revenue": 11500.0,
                "operating_profit": 2900.0,
                "net_profit_parent": 2300.0,
                "ocf": 2400.0,
                "capex": 220.0,
                "monetary_funds": 7000.0,
                "parent_equity": 16000.0,
                "total_assets": 22000.0,
            },
            {
                "report_period": "2025-12-31",
                "published_date": "2026-03-31",
                "known_at": "2026-03-31",
                "revenue": 13000.0,
                "operating_profit": 3250.0,
                "net_profit_parent": 2600.0,
                "ocf": ocf_2025,
                "capex": 250.0,
                "monetary_funds": 8000.0,
                "parent_equity": 18000.0,
                "total_assets": 24000.0,
            },
        ],
    }
    (case_dir / "ledger.json").write_text(json.dumps(ledger, ensure_ascii=False), encoding="utf-8")


def test_e2e_sensitivity_drill_price_drop_and_cashflow_deterioration(tmp_path: Path) -> None:
    ledgers_dir = tmp_path / "ledgers"
    snap_dir = tmp_path / "snapshots"
    val_file = tmp_path / "val.json"
    wl_file = tmp_path / "watchlist.json"

    val_file.write_text(
        json.dumps(
            [
                {"symbol": "300760.SZ", "current_price": 100.0, "target_price": 120.0},
                {"symbol": "600519.SH", "current_price": 100.0, "target_price": 110.0},
            ]
        ),
        encoding="utf-8",
    )
    wl_file.write_text(json.dumps({"symbols": ["300760.SZ", "600519.SH"]}), encoding="utf-8")

    # Week 1: Both healthy, neither crosses +20% upside (300760 upside = +9.1%, 600519 upside = +10.0%)
    _write_quality_ledger(ledgers_dir / "300760", "300760.SZ", "优质器械", price=110.0, ocf_2025=2700.0)
    _write_quality_ledger(ledgers_dir / "600519", "600519.SH", "消费龙头", price=100.0, ocf_2025=2700.0)
    run_recurring_snapshot(
        ledger_dirs=[ledgers_dir],
        snapshot_dir=snap_dir,
        valuation_files=[val_file],
        watchlist=wl_file,
        as_of="2026-12-13",
        refresh_cn_interim=False,
        refresh_global_interim=False,
        refresh_live_prices=False,
    )

    # Week 2: 300760 drops -18% to 90 (upside = +33.3% >= +20%!), 600519 OCF collapses to -1000
    _write_quality_ledger(ledgers_dir / "300760", "300760.SZ", "优质器械", price=90.0, ocf_2025=2700.0)
    _write_quality_ledger(ledgers_dir / "600519", "600519.SH", "消费龙头", price=100.0, ocf_2025=-1000.0)
    res2 = run_recurring_snapshot(
        ledger_dirs=[ledgers_dir],
        snapshot_dir=snap_dir,
        valuation_files=[val_file],
        watchlist=wl_file,
        as_of="2026-12-20",
        refresh_cn_interim=False,
        refresh_global_interim=False,
        refresh_live_prices=False,
    )

    assert len(res2["diff"]["new_upside_triggers"]) == 1
    assert res2["diff"]["new_upside_triggers"][0]["symbol"] == "300760.SZ"
    assert len(res2["diff"]["deteriorated_to_reduce_veto"]) == 1
    assert res2["diff"]["deteriorated_to_reduce_veto"][0]["symbol"] == "600519.SH"

    obs_txt = (snap_dir / "observation_log.md").read_text(encoding="utf-8")
    assert "[高赔率触发]" in obs_txt and "300760.SZ" in obs_txt
    assert "[恶化预警]" in obs_txt and "600519.SH" in obs_txt
    hist_lines = (snap_dir / "run_history.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(hist_lines) == 2


def test_parse_cn_interim_rows_computes_ocf_and_bv_from_per_share() -> None:
    rows = [
        {
            "SECURITY_CODE": "600519",
            "REPORTDATE": "2026-06-30 00:00:00",
            "TOTAL_OPERATE_INCOME": 900.0,
            "PARENT_NETPROFIT": 400.0,
            "MGJYXJJE": 4.0,
            "BPS": 20.0,
        },
        {
            "SECURITY_CODE": "600519",
            "REPORTDATE": "2026-09-30 00:00:00",
            "TOTAL_OPERATE_INCOME": 1300.0,
            "PARENT_NETPROFIT": 600.0,
            "MGJYXJJE": 6.5,
            "BPS": 22.0,
        },
    ]
    parsed = _parse_cn_interim_rows(rows, {"600519": "600519.SH"}, {"600519.SH": 100.0})
    assert parsed["600519.SH"]["report_date"] == "2026-09-30"
    assert parsed["600519.SH"]["operating_cash_flow"] == 650.0
    assert parsed["600519.SH"]["book_value"] == 2200.0
