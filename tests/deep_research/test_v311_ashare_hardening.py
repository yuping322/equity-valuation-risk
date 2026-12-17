"""Regression tests for v3.1.1 full-A-share hardening fixes."""

from __future__ import annotations

import json
from pathlib import Path

from equity_valuation_risk.core.gate.engine import evaluate_gate
from equity_valuation_risk.core.ledger import (
    AccountingArchetype,
    CanonicalFinancialLedger,
    FinancialPeriod,
    GovernanceSnapshot,
    MarketSnapshot,
)
from equity_valuation_risk.core.verdict import GateAction
from equity_valuation_risk.deep_research.cli import main as research_cli_main
from equity_valuation_risk.deep_research.kill_switch import aggregate_kill_switch
from equity_valuation_risk.deep_research.multi_track_funnel import (
    TRACK_QUALITY_COMPOUNDER,
    FunnelCandidateInput,
    FunnelConfig,
    run_multi_track_funnel,
)
from equity_valuation_risk.deep_research.quarterly_drift import evaluate_quarterly_drift
from equity_valuation_risk.forensics.engine.peer_norm import canonical_peer_group
from equity_valuation_risk.valuation.core.model_router import resolve_valuation_route


def test_non_st_distressed_vanke_pattern_triggers_veto_without_biotech_fp() -> None:
    """Non-ST multi-year deep loss + equity/revenue erosion must trigger VETO."""
    vanke_like = CanonicalFinancialLedger(
        instrument_id="CN:000002.SZ",
        symbol="000002.SZ",
        name="DistressedPropCo",
        market="CN",
        as_of="2026-12-16",
        archetype=AccountingArchetype.INDUSTRIAL,
        governance=GovernanceSnapshot(is_st=False),
        periods=[
            FinancialPeriod(
                report_period="2023-12-31",
                published_date="2024-04-01",
                known_at="2024-04-01",
                revenue=4657.0,
                operating_profit=200.0,
                net_profit_parent=121.0,
                ocf=39.0,
                total_assets=15000.0,
                total_liabilities=11000.0,
                parent_equity=4000.0,
            ),
            FinancialPeriod(
                report_period="2024-12-31",
                published_date="2025-04-01",
                known_at="2025-04-01",
                revenue=3431.0,
                operating_profit=-500.0,
                net_profit_parent=-494.0,
                ocf=-50.0,
                total_assets=13000.0,
                total_liabilities=9900.0,
                parent_equity=3100.0,
            ),
            FinancialPeriod(
                report_period="2025-12-31",
                published_date="2026-04-01",
                known_at="2026-04-01",
                revenue=2334.0,
                operating_profit=-900.0,
                net_profit_parent=-885.0,
                ocf=-120.0,
                total_assets=10500.0,
                total_liabilities=8300.0,
                parent_equity=2200.0,
            ),
            FinancialPeriod(
                report_period="2026-09-30",
                published_date="2026-10-30",
                known_at="2026-10-30",
                revenue=1050.0,
                operating_profit=-250.0,
                net_profit_parent=-239.0,
                ocf=-80.0,
                total_assets=9500.0,
                total_liabilities=7450.0,
                parent_equity=2050.0,
            ),
        ],
    )
    verdict, _ = evaluate_gate(vanke_like, decision_at="2026-12-16")
    assert verdict.action == GateAction.VETO
    assert any("Non-ST severe financial distress" in r for r in verdict.veto_reasons)

    # High-growth unprofitable biotech with growing revenue & strong equity buffer should NOT VETO
    biotech_like = CanonicalFinancialLedger(
        instrument_id="CN:688999.SH",
        symbol="688999.SH",
        name="GrowthBiotech",
        market="CN",
        as_of="2026-12-16",
        archetype=AccountingArchetype.INDUSTRIAL,
        governance=GovernanceSnapshot(is_st=False),
        periods=[
            FinancialPeriod(
                report_period="2023-12-31",
                published_date="2024-04-01",
                known_at="2024-04-01",
                revenue=50.0,
                operating_profit=-20.0,
                net_profit_parent=-20.0,
                ocf=-15.0,
                total_assets=500.0,
                total_liabilities=100.0,
                parent_equity=400.0,
            ),
            FinancialPeriod(
                report_period="2024-12-31",
                published_date="2025-04-01",
                known_at="2025-04-01",
                revenue=120.0,
                operating_profit=-15.0,
                net_profit_parent=-15.0,
                ocf=-10.0,
                total_assets=520.0,
                total_liabilities=130.0,
                parent_equity=390.0,
            ),
            FinancialPeriod(
                report_period="2025-12-31",
                published_date="2026-04-01",
                known_at="2026-04-01",
                revenue=260.0,
                operating_profit=-8.0,
                net_profit_parent=-8.0,
                ocf=-5.0,
                total_assets=550.0,
                total_liabilities=170.0,
                parent_equity=380.0,
            ),
        ],
    )
    bio_verdict, _ = evaluate_gate(biotech_like, decision_at="2026-12-16")
    assert bio_verdict.action == GateAction.PASS


def test_quarterly_drift_yoy_fallback_and_kill_switch_consumption() -> None:
    """Short-window YoY fallback triggers red flags and kill_switch consumes them without Fail-Open."""
    p25 = FinancialPeriod(
        report_period="2025-09-30",
        published_date="2025-10-30",
        known_at="2025-10-30",
        revenue=1000.0,
        operating_profit=200.0,
        net_profit_parent=150.0,
        ocf=180.0,
        accounts_receivable=100.0,
        inventory=100.0,
    )
    p25.cost_of_revenue = 600.0
    p25.gross_profit = 400.0  # GM = 40%

    p26 = FinancialPeriod(
        report_period="2026-09-30",
        published_date="2026-10-30",
        known_at="2026-10-30",
        revenue=1000.0,
        operating_profit=80.0,
        net_profit_parent=60.0,
        ocf=-40.0,  # Positive NI, negative OCF
        accounts_receivable=300.0,  # Huge DSO expansion
        inventory=300.0,  # Huge DIO expansion
    )
    p26.cost_of_revenue = 700.0
    p26.gross_profit = 300.0  # GM = 30% (-1000 bps YoY)

    ledger = CanonicalFinancialLedger(
        instrument_id="CN:600001.SH",
        symbol="600001.SH",
        name="DriftTestCo",
        market="CN",
        as_of="2026-12-16",
        periods=[p25, p26],
    )
    qd = evaluate_quarterly_drift(ledger, decision_at="2026-12-16")
    flag_ids = {f["rule_id"] for f in qd["red_flags"]}
    assert {"fq_qtr_001", "fq_qtr_002", "fq_qtr_004"}.issubset(flag_ids)
    assert qd["coverage"]["rules_fallback"] >= 3

    ks = aggregate_kill_switch(quarterly_drift=qd)
    assert ks["action"] == "REDUCE"
    assert len(ks["reduce_reasons"]) >= 2

    # Blocked quarterly drift must surface WATCH rather than silent PASS
    ks_blocked = aggregate_kill_switch(
        quarterly_drift={"status": "blocked", "red_flags": [], "data_gaps": [{"gap_id": "g1"}]}
    )
    assert ks_blocked["action"] == "WATCH"
    assert ks_blocked["source_breakdown"]["quarterly_drift"]["coverage_status"] == "blocked"


def test_model_router_excludes_monotonic_growth_ytd_and_pharma() -> None:
    """Monotonic margin expansion and YTD noise must not route growth/pharma to mid_cycle_dcf."""
    growth_ledger = CanonicalFinancialLedger(
        instrument_id="CN:300308.SZ",
        symbol="300308.SZ",
        name="InnolightLike",
        market="CN",
        as_of="2026-12-16",
        periods=[
            FinancialPeriod("2021-12-31", "2022-04-20", "2022-04-20", revenue=7700.0, operating_profit=900.0),
            FinancialPeriod("2022-12-31", "2023-04-20", "2023-04-20", revenue=9600.0, operating_profit=1350.0),
            FinancialPeriod("2023-12-31", "2024-04-20", "2024-04-20", revenue=10700.0, operating_profit=2300.0),
            FinancialPeriod("2024-12-31", "2025-04-20", "2025-04-20", revenue=23800.0, operating_profit=5900.0),
            FinancialPeriod("2025-12-31", "2026-04-20", "2026-04-20", revenue=35000.0, operating_profit=11200.0),
            FinancialPeriod("2026-09-30", "2026-10-28", "2026-10-28", revenue=30000.0, operating_profit=10500.0),
        ],
        market_data=MarketSnapshot("2026-12-16", 100.0, 10.0, 1000.0, sw_l3_industry="通信设备"),
    )
    r_growth = resolve_valuation_route({"symbol": "300308.SZ", "sw_l2_industry": "通信设备"}, ledger=growth_ledger)
    assert r_growth.primary_model == "owner_earnings_dcf"

    r_pharma = resolve_valuation_route({"symbol": "600276.SH", "sw_l2_industry": "化学制药"})
    assert r_pharma.primary_model == "owner_earnings_dcf"

    r_gold = resolve_valuation_route({"symbol": "601899.SH", "sw_l2_industry": "贵金属"})
    assert r_gold.primary_model == "mid_cycle_dcf"


def test_peer_group_maps_shenwan_l2_industries() -> None:
    assert canonical_peer_group("乘用车") == "汽车与高端机械"
    assert canonical_peer_group("贵金属") == "化工有色与能源资源"
    assert canonical_peer_group("调味发酵品Ⅱ") == "食品饮料与家电消费"
    assert canonical_peer_group("IT服务Ⅱ") == "软件AI与通信"
    assert canonical_peer_group("环境治理") == "交运与公用事业"
    assert canonical_peer_group("冶钢原料") == "化工有色与能源资源"
    assert canonical_peer_group("油气开采Ⅱ") == "化工有色与能源资源"
    assert canonical_peer_group("专业连锁Ⅱ") == "商贸传媒与综合服务"
    assert canonical_peer_group("焦炭Ⅱ") == "化工有色与能源资源"


def test_funnel_roe_proxy_prescreen_diagnostics_and_cli_overlay(tmp_path: Path, capsys: object) -> None:
    moutai = FunnelCandidateInput(
        ticker="600519.SH",
        name="贵州茅台",
        sector="白酒Ⅱ",
        kill_switch_action="PASS",
        roe_5y_min=0.25,
        rev_cagr_5y=0.12,
        fqe_grade="A",
        owner_earnings_conversion=1.05,
        upside_to_prudent_target=0.20,
    )
    strict_res = run_multi_track_funnel([moutai])
    assert strict_res["quota_summary"]["total_selected"] == 0
    assert strict_res["quota_summary"]["unqualified_reason_counts"]["track_b:missing_implied_5y_fcf_cagr"] == 1

    prescreen_res = run_multi_track_funnel(
        [moutai], config=FunnelConfig(allow_pre_valuation_screen=True)
    )
    assert len(prescreen_res["by_track"][TRACK_QUALITY_COMPOUNDER]) == 1
    assert prescreen_res["by_track"][TRACK_QUALITY_COMPOUNDER][0]["ticker"] == "600519.SH"

    # CLI `evr research funnel --overlay` must pass `selected` (not `selected_candidates`)
    cli_input = tmp_path / "funnel_in.json"
    cli_input.write_text(
        json.dumps(
            [
                {
                    "ticker": "000333.SZ",
                    "name": "美的集团",
                    "sector": "白色家电",
                    "kill_switch_action": "PASS",
                    "upside_to_prudent_target": 0.40,
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    rc = research_cli_main(["funnel", "--input", str(cli_input), "--overlay", "--target-n", "5"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)  # type: ignore[attr-defined]
    assert len(out["selected"]) == 1
    assert len(out["portfolio_overlay"]["selected"]) == 1
