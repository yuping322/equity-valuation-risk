"""Regression tests for v3.1.8 closed-loop upgrades:
1. High-growth benign working-capital expansion guard (fqe.py)
2. Cyclical mid-cycle normalized target price guardrail (model_router.py + engine.py)
3. Recurring-run snapshot diff utility (snapshot_diff.py)
"""

from __future__ import annotations

from equity_valuation_risk.deep_research.fqe import _compute_red_flags
from equity_valuation_risk.deep_research.snapshot_diff import compute_snapshot_diff
from equity_valuation_risk.valuation.core.model_router import compute_mid_cycle_normalized_target


def test_v3_1_8_hyper_growth_healthy_cash_downgrades_wc_flags_to_low() -> None:
    payload = {
        "archetype": "INDUSTRIAL",
        "periods": [
            {
                "period": "2024-12-31",
                "revenue": 100.0,
                "operating_profit": 55.0,
                "net_income": 45.0,
                "operating_cash_flow": 45.0,
                "capex": 5.0,
                "accounts_receivable": 10.0,
                "inventory": 8.0,
                "equity": 100.0,
            },
            {
                "period": "2025-12-31",
                "revenue": 160.0,  # +60% YoY hyper-growth
                "operating_profit": 96.0,  # margin expanded 55% -> 60%
                "net_income": 80.0,
                "operating_cash_flow": 76.0,  # OCF/NI = 0.95 >= 0.80
                "capex": 8.0,
                "accounts_receivable": 22.0,  # +120% YoY (> rev_yoy + 35%)
                "inventory": 18.0,  # +125% YoY
                "equity": 160.0,
            },
        ],
    }
    flags = _compute_red_flags(payload, {})
    wc_flags = [f for f in flags if f.rule_id in ("fq_rev_001", "fq_bs_002", "fq_cycle_001")]
    assert wc_flags, "Expected working-capital flags to remain visible for human review"
    assert all(f.severity == "low" for f in wc_flags)
    assert all("良性扩产备货" in f.title for f in wc_flags)


def test_v3_1_8_low_cash_conversion_does_not_get_hyper_growth_downgrade() -> None:
    payload = {
        "archetype": "INDUSTRIAL",
        "periods": [
            {"period": "2024-12-31", "revenue": 100.0, "operating_profit": 20.0, "net_income": 15.0, "operating_cash_flow": 15.0, "capex": 2.0, "accounts_receivable": 10.0, "inventory": 10.0, "equity": 100.0},
            {"period": "2025-12-31", "revenue": 160.0, "operating_profit": 32.0, "net_income": 25.0, "operating_cash_flow": 5.0, "capex": 2.0, "accounts_receivable": 25.0, "inventory": 25.0, "equity": 120.0},
        ],
    }
    flags = _compute_red_flags(payload, {})
    ar_flags = [f for f in flags if f.rule_id == "fq_rev_001"]
    assert ar_flags and ar_flags[0].severity == "high"


def test_v3_1_8_mid_cycle_normalized_target_flags_peak_margin() -> None:
    res = compute_mid_cycle_normalized_target(
        raw_target_price=100.0,
        current_margin=0.20,
        hist_margins=[0.08, 0.09, 0.10, 0.11, 0.20],  # median = 0.10, peak_ratio = 2.0x
    )
    assert res["applicable"] is True
    assert res["peak_cycle_warning"] is True
    assert res["peak_ratio"] == 2.0
    assert res["mid_cycle_target_price"] == 50.0


def test_v3_1_8_snapshot_diff_surfaces_actionable_deltas() -> None:
    prev = [
        {"market": "US", "instrument_id": "US:NVDA", "symbol": "NVDA", "name": "英伟达", "effective_kill_switch": "REDUCE", "fqe_grade": "D", "upside_pct": 10.0},
        {"market": "CN", "symbol": "600519.SH", "name": "贵州茅台", "effective_kill_switch": "PASS", "fqe_grade": "A", "upside_pct": 12.0},
        {"market": "CN", "symbol": "600029.SH", "name": "南方航空", "effective_kill_switch": "WATCH", "fqe_grade": "B", "upside_pct": 5.0},
    ]
    curr = [
        {"market": "US", "instrument_id": "US:NVDA", "symbol": "NVDA", "name": "英伟达", "effective_kill_switch": "WATCH", "fqe_grade": "B", "upside_pct": 25.0},
        {"market": "CN", "symbol": "600519.SH", "name": "贵州茅台", "effective_kill_switch": "PASS", "fqe_grade": "A", "upside_pct": 24.0},
        {"market": "CN", "symbol": "600029.SH", "name": "南方航空", "effective_kill_switch": "VETO", "fqe_grade": "D", "upside_pct": -10.0},
    ]
    diff = compute_snapshot_diff(prev, curr, upside_trigger_pct=20.0)
    assert [x["symbol"] for x in diff["newly_entered_pass_watch"]] == ["NVDA"]
    assert [x["symbol"] for x in diff["deteriorated_to_reduce_veto"]] == ["600029.SH"]
    assert sorted(x["symbol"] for x in diff["new_upside_triggers"]) == ["600519.SH", "NVDA"]


def test_bridge_separates_non_december_fy_and_interim():
    from equity_valuation_risk.deep_research.bridge import ledger_to_fqe_facts

    ledger = {
        "instrument_id": "US:NVDA", "symbol": "NVDA",
        "name": "NVIDIA",
        "market": "US",
        "industry": "Semiconductors",
        "as_of": "2026-12-19",
        "periods": [
            {"report_period": "2024-01-28", "published_date": "2024-02-28", "known_at": "2024-02-28", "revenue": 60922.0, "net_profit_parent": 29760.0, "ocf": 28090.0, "parent_equity": 42978.0, "total_assets": 65728.0},
            {"report_period": "2025-01-26", "published_date": "2025-02-28", "known_at": "2025-02-28", "revenue": 130497.0, "net_profit_parent": 72880.0, "ocf": 64089.0, "parent_equity": 79327.0, "total_assets": 111601.0},
            {"report_period": "2026-01-25", "published_date": "2026-02-28", "known_at": "2026-02-28", "revenue": 210000.0, "net_profit_parent": 120000.0, "ocf": 110000.0, "parent_equity": 140000.0, "total_assets": 190000.0},
            {"report_period": "2026-10-25", "published_date": "2026-11-20", "known_at": "2026-11-20", "period_type": "interim", "revenue": 160000.0, "net_profit_parent": 95000.0, "ocf": 90000.0, "parent_equity": 150000.0, "total_assets": 200000.0},
        ],
    }
    facts = ledger_to_fqe_facts(ledger, decision_at="2026-12-19")
    assert len(facts["periods"]) == 3
    assert facts["periods"][-1]["period"] == "2026-01-25"
    assert facts["latest_interim_period"]["period"] == "2026-10-25"
