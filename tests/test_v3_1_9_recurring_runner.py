"""Tests for v3.1.9 recurring snapshot runner & automated diff reporter."""
from __future__ import annotations

import json
from pathlib import Path

from equity_valuation_risk.deep_research.recurring_runner import (
    render_diff_markdown,
    run_recurring_snapshot,
)


def _write_sample_ledger(case_dir: Path, symbol: str, name: str, *, ocf_2025: float = 1200.0) -> None:
    case_dir.mkdir(parents=True, exist_ok=True)
    ledger = {
        "instrument_id": f"CN:{symbol}",
        "symbol": symbol,
        "name": name,
        "market": "CN",
        "industry": "白酒",
        "as_of": "2026-12-19",
        "periods": [
            {
                "report_period": "2023-12-31",
                "published_date": "2024-03-31",
                "known_at": "2024-03-31",
                "revenue": 10000.0,
                "operating_profit": 2000.0,
                "net_profit_parent": 1500.0,
                "ocf": 1600.0,
                "capex": 200.0,
                "monetary_funds": 5000.0,
                "parent_equity": 12000.0,
                "total_assets": 18000.0,
            },
            {
                "report_period": "2024-12-31",
                "published_date": "2025-03-31",
                "known_at": "2025-03-31",
                "revenue": 11000.0,
                "operating_profit": 2200.0,
                "net_profit_parent": 1650.0,
                "ocf": 1750.0,
                "capex": 210.0,
                "monetary_funds": 5500.0,
                "parent_equity": 13500.0,
                "total_assets": 19500.0,
            },
            {
                "report_period": "2025-12-31",
                "published_date": "2026-03-31",
                "known_at": "2026-03-31",
                "revenue": 12000.0,
                "operating_profit": 2400.0,
                "net_profit_parent": 1800.0,
                "ocf": ocf_2025,
                "capex": 220.0,
                "monetary_funds": 6000.0,
                "parent_equity": 15000.0,
                "total_assets": 21000.0,
            },
        ],
    }
    with open(case_dir / "ledger.json", "w", encoding="utf-8") as f:
        json.dump(ledger, f, ensure_ascii=False)


def test_recurring_runner_persists_snapshots_and_computes_diff(tmp_path: Path) -> None:
    ledger_root = tmp_path / "ledgers"
    snap_root = tmp_path / "snapshots"
    _write_sample_ledger(ledger_root / "600519", "600519.SH", "测试龙头", ocf_2025=1900.0)

    # First run creates baseline snapshot
    res1 = run_recurring_snapshot(
        ledger_dirs=[ledger_root],
        snapshot_dir=snap_root,
        as_of="2026-12-12",
        refresh_global_interim=False,
    )
    assert res1["total_stocks"] == 1
    assert res1["prev_as_of"] is None
    assert Path(res1["snapshot_file"]).exists()
    assert Path(res1["diff_markdown_file"]).exists()

    # Simulate cash-flow deterioration before next weekly run
    _write_sample_ledger(ledger_root / "600519", "600519.SH", "测试龙头", ocf_2025=-800.0)
    res2 = run_recurring_snapshot(
        ledger_dirs=[ledger_root],
        snapshot_dir=snap_root,
        as_of="2026-12-19",
        refresh_global_interim=False,
    )
    assert res2["prev_as_of"] == "2026-12-12"
    assert len(res2["diff"]["deteriorated_to_reduce_veto"]) == 1
    assert "边际恶化跌入 REDUCE / VETO 预警（1）" in res2["diff_markdown"]


def test_render_diff_markdown_formats_peak_warnings() -> None:
    md = render_diff_markdown(
        {
            "curr_count": 10,
            "upside_trigger_pct": 20.0,
            "newly_entered_pass_watch": [],
            "deteriorated_to_reduce_veto": [],
            "new_upside_triggers": [],
            "grade_changes": [],
        },
        peak_warnings=[
            {
                "symbol": "NEM",
                "name": "纽曼矿业",
                "industry": "Precious Metals",
                "current_margin_pct": 48.4,
                "median_margin_pct": 17.3,
                "peak_ratio": 2.8,
                "target_haircut_pct": -64.3,
            }
        ],
        as_of="2026-12-19",
        prev_as_of="2026-12-12",
    )
    assert "纽曼矿业" in md
    assert "2.8x" in md
