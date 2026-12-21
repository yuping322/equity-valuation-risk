"""Tests for v3.1.9 recurring snapshot runner & automated diff reporter."""
from __future__ import annotations

import json
from pathlib import Path

from equity_valuation_risk.deep_research.recurring_runner import (
    _load_ledgers_from_dirs,
    render_diff_markdown,
    run_recurring_snapshot,
)


def _write_sample_ledger(
    case_dir: Path,
    symbol: str,
    name: str,
    *,
    ocf_2025: float = 1200.0,
    industry: str | None = "白酒",
    price: float = 100.0,
) -> None:
    case_dir.mkdir(parents=True, exist_ok=True)
    ledger = {
        "instrument_id": f"CN:{symbol}",
        "symbol": symbol,
        "name": name,
        "market": "CN",
        "industry": industry,
        "as_of": "2026-12-19",
        "market_data": {"as_of": "2026-12-19", "price": price, "shares_outstanding": 100.0, "market_cap": price * 100.0},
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
    val_file = tmp_path / "val.json"
    val_file.write_text(
        json.dumps([{"symbol": "600519.SH", "current_price": 100.0, "target_price": 130.0}]),
        encoding="utf-8",
    )
    _write_sample_ledger(ledger_root / "600519", "600519.SH", "测试龙头", ocf_2025=1900.0, price=115.0)

    # First run creates baseline snapshot (upside = +13.04% < 20%)
    res1 = run_recurring_snapshot(
        ledger_dirs=[ledger_root],
        snapshot_dir=snap_root,
        valuation_files=[val_file],
        watchlist="600519.SH",
        as_of="2026-12-12",
        refresh_global_interim=False,
        refresh_live_prices=False,
    )
    assert res1["total_stocks"] == 1
    assert res1["prev_as_of"] is None
    assert Path(res1["snapshot_file"]).exists()
    assert Path(res1["diff_markdown_file"]).exists()
    assert "核心自选/持仓池重点监控（1）" in res1["diff_markdown"]

    # Price drops to 100 -> upside jumps to +30.0% (>= 20% trigger!) AND cash flow deteriorates
    _write_sample_ledger(ledger_root / "600519", "600519.SH", "测试龙头", ocf_2025=-800.0, price=100.0)
    res2 = run_recurring_snapshot(
        ledger_dirs=[ledger_root],
        snapshot_dir=snap_root,
        valuation_files=[val_file],
        watchlist="600519.SH",
        as_of="2026-12-19",
        refresh_global_interim=False,
        refresh_live_prices=False,
    )
    assert res2["prev_as_of"] == "2026-12-12"
    assert len(res2["diff"]["deteriorated_to_reduce_veto"]) == 1
    assert "边际恶化跌入 REDUCE / VETO 预警（1）" in res2["diff_markdown"]


def test_load_ledgers_ignores_nested_normalized_copy(tmp_path: Path) -> None:
    case_dir = tmp_path / "case_HK_02899"
    _write_sample_ledger(case_dir, "02899", "紫金矿业", industry="黄金及贵金属")
    _write_sample_ledger(case_dir / "normalized", "02899", "紫金矿业", industry=None)

    loaded = _load_ledgers_from_dirs([tmp_path])
    assert loaded["02899"]["industry"] == "黄金及贵金属"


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


def test_recurring_runner_handles_corrupt_prev_snapshot_and_nan_fields(tmp_path):
    import json
    from equity_valuation_risk.deep_research.recurring_runner import (
        _attach_interim_if_newer,
        _evaluate_mid_cycle_warning,
        _find_previous_snapshot,
    )

    # 1. Corrupt newer snapshot should fall back cleanly to earlier valid snapshot
    (tmp_path / "snapshot_2026-01-01.json").write_text(
        json.dumps({"as_of": "2026-01-01", "records": [{"symbol": "600519.SH"}]}),
        encoding="utf-8",
    )
    (tmp_path / "snapshot_2026-02-01.json").write_text("{corrupt json", encoding="utf-8")
    prev_dt, prev_recs = _find_previous_snapshot(tmp_path, "2026-03-01")
    assert prev_dt == "2026-01-01"
    assert len(prev_recs) == 1

    # 2. _attach_interim_if_newer preserves explicit published_date/ann_date for PIT hygiene
    led = {"symbol": "00700.HK", "periods": [{"report_period": "2024-12-31", "revenue": 100.0}]}
    updated = _attach_interim_if_newer(
        led,
        {"report_date": "2025-06-30", "ann_date": "2025-08-15", "revenue": 60.0, "net_income": 20.0},
    )
    assert updated["periods"][-1]["published_date"] == "2025-08-15"
    assert updated["periods"][-1]["known_at"] == "2025-08-15"

    # 3. _evaluate_mid_cycle_warning ignores NaN/Inf/bool periods & price without crashing
    dirty_led = {
        "symbol": "601899.SH",
        "name": "Zijin",
        "industry": "有色金属",
        "market_data": {"price": float("nan")},
        "periods": [
            {"report_period": "2021-12-31", "revenue": float("nan"), "operating_profit": 10.0},
            {"report_period": "2022-12-31", "revenue": 100.0, "operating_profit": 10.0},
            {"report_period": "2023-12-31", "revenue": 100.0, "operating_profit": 10.0},
            {"report_period": "2024-12-31", "revenue": 100.0, "operating_profit": 25.0},
        ],
    }
    pw = _evaluate_mid_cycle_warning("601899.SH", dirty_led, as_of="2025-05-01")
    assert pw is not None
    json.dumps(pw, allow_nan=False)
