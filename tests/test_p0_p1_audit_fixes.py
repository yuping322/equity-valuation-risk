"""Regression tests for EVR P0 + P1 framework audit fixes (on top of 7a77333).

Covers:
- P0-1: Industry -> Archetype routing (CYCLICAL_COMMODITY, SAAS_CLOUD) and
        cyclical mid-cycle NOPAT haircut (min(mean, median) + down-cycle blend).
- P0-2: GROWTH_PRICED_IN vs VALUE_TRAP regime separation for high-growth PASS names.
- P0-3: Owner Earnings / Clean NOPAT fallback for reverse DCF when clean_fcf <= 0
        and clean_nopat > 0 (gated by allow_owner_earnings_fallback=True in pipeline).
- P0-4: Risk Monitor DEGRADED status (>=50% degraded rules) and QA Warning gate.
- P1-1: classify_price_position calibration (eliminates single-signal low-zone flood).
- P1-2: V3 cyclical peak-earnings guardrail (PB<=2.0 & PE>=6.0) and max_per_macro cap
        in weekly_screener featured_new selection.
"""

from __future__ import annotations

import json
from pathlib import Path

from equity_valuation_risk.core.expectations.engine import evaluate_expectations
from equity_valuation_risk.core.ledger import (
    AccountingArchetype,
    CanonicalFinancialLedger,
    FinancialPeriod,
    MarketSnapshot,
)
from equity_valuation_risk.core.normalizer.engine import normalize_ledger
from equity_valuation_risk.core.verdict import (
    GateAction,
    GateResult,
    NormalizedFinancials,
)
from equity_valuation_risk.deep_research.bridge import run_ledger_risk_monitor
from equity_valuation_risk.deep_research.qa import ResearchCase, run_qa
from equity_valuation_risk.deep_research.seven_track_screener import (
    SevenTrackCandidateInput,
    check_cyclical_v3_guardrail,
    classify_price_position,
    is_deep_cyclical_industry,
)
from equity_valuation_risk.deep_research.weekly_screener import run_weekly_screen
from equity_valuation_risk.providers.protocol import infer_archetype


def _make_period(
    fiscal_year: int,
    *,
    revenue: float = 1000.0,
    operating_profit: float = 150.0,
    net_profit_parent: float = 120.0,
    ocf: float = 140.0,
    capex: float = 40.0,
    total_assets: float = 2000.0,
    parent_equity: float = 1000.0,
    monetary_funds: float = 300.0,
    short_term_debt: float = 50.0,
    long_term_debt: float = 50.0,
) -> FinancialPeriod:
    return FinancialPeriod(
        report_period=f"{fiscal_year}-12-31",
        published_date=f"{fiscal_year + 1}-04-20",
        known_at=f"{fiscal_year + 1}-04-20",
        revenue=revenue,
        operating_profit=operating_profit,
        net_profit_parent=net_profit_parent,
        deducted_net_profit=net_profit_parent * 0.95,
        ocf=ocf,
        capex=capex,
        da=30.0,
        monetary_funds=monetary_funds,
        cash_and_equivalents_end=monetary_funds,
        short_term_debt=short_term_debt,
        long_term_debt=long_term_debt,
        accounts_receivable=100.0,
        inventory=100.0,
        total_assets=total_assets,
        parent_equity=parent_equity,
    )


def _make_ledger(
    *,
    symbol: str = "600546.SH",
    archetype: AccountingArchetype = AccountingArchetype.INDUSTRIAL,
    periods: list[FinancialPeriod],
    price: float = 20.0,
    shares_outstanding: float = 100.0,
    pe_ttm: float | None = 12.0,
    pb: float | None = 1.8,
) -> CanonicalFinancialLedger:
    return CanonicalFinancialLedger(
        instrument_id=symbol,
        symbol=symbol,
        name="Test Corp",
        market="CN_A",
        as_of="2026-12-22",
        archetype=archetype,
        periods=periods,
        market_data=MarketSnapshot(
            as_of="2026-12-22",
            price=price,
            shares_outstanding=shares_outstanding,
            market_cap=price * shares_outstanding,
            pe_ttm=pe_ttm,
            pb=pb,
            risk_free_rate_10y=0.022,
        ),
    )


# ---------------------------------------------------------------------------
# P0-1: Archetype routing + Cyclical mid-cycle NOPAT haircut
# ---------------------------------------------------------------------------
def test_p0_1_archetype_routing_cyclical_and_saas():
    assert infer_archetype("1", "煤炭开采") == "CYCLICAL_COMMODITY"
    assert infer_archetype("1", "工业金属") == "CYCLICAL_COMMODITY"
    assert infer_archetype("1", "石油石化") == "CYCLICAL_COMMODITY"
    assert infer_archetype("1", "化学原料") == "CYCLICAL_COMMODITY"
    assert infer_archetype("1", "游戏") == "SAAS_CLOUD"
    assert infer_archetype("1", "软件开发") == "SAAS_CLOUD"
    assert infer_archetype("1", "IT服务") == "SAAS_CLOUD"
    assert infer_archetype("2", "银行") == "FINANCIAL"
    assert infer_archetype("1", "通用设备") == "INDUSTRIAL"


def test_p0_1_cyclical_mid_cycle_nopat_haircut():
    # Boom-bust coal cycle: 2021-2023 boom (100, 120, 90), 2024-2025 trough (40, 30)
    # mean = 76, median = 90 -> min(mean, median) = 76; latest 30 < 0.75*76 -> blend = 0.5*(76+30)=53
    periods = [
        _make_period(2021, operating_profit=100.0, net_profit_parent=75.0),
        _make_period(2022, operating_profit=120.0, net_profit_parent=90.0),
        _make_period(2023, operating_profit=90.0, net_profit_parent=68.0),
        _make_period(2024, operating_profit=40.0, net_profit_parent=30.0),
        _make_period(2025, operating_profit=30.0, net_profit_parent=22.0),
    ]
    led_ind = _make_ledger(archetype=AccountingArchetype.INDUSTRIAL, periods=periods)
    led_cyc = _make_ledger(archetype=AccountingArchetype.CYCLICAL_COMMODITY, periods=periods)

    norm_ind = normalize_ledger(led_ind)
    norm_cyc = normalize_ledger(led_cyc)

    assert norm_cyc.clean_nopat < norm_ind.clean_nopat
    slots = [a.slot for a in norm_cyc.adjustments]
    assert "op_cyclical_mid_cycle_haircut" in slots


# ---------------------------------------------------------------------------
# P0-2: GROWTH_PRICED_IN vs VALUE_TRAP
# ---------------------------------------------------------------------------
def test_p0_2_growth_priced_in_not_mislabeled_as_value_trap():
    # High-growth PASS company: 5Y NI jumps from 50 -> 200 (latest >= 1.25 * median and YoY >= 15%),
    # market prices in growth so EPV < 0.7 * price while P/E looks cheap (12x)
    periods = [
        _make_period(2021, operating_profit=60.0, net_profit_parent=50.0, ocf=55.0, capex=10.0),
        _make_period(2022, operating_profit=75.0, net_profit_parent=60.0, ocf=65.0, capex=10.0),
        _make_period(2023, operating_profit=90.0, net_profit_parent=75.0, ocf=80.0, capex=10.0),
        _make_period(2024, operating_profit=150.0, net_profit_parent=120.0, ocf=130.0, capex=10.0),
        _make_period(2025, operating_profit=250.0, net_profit_parent=200.0, ocf=210.0, capex=15.0),
    ]
    ledger = _make_ledger(
        symbol="002558.SZ",
        archetype=AccountingArchetype.SAAS_CLOUD,
        periods=periods,
        price=24.0,
        shares_outstanding=100.0,
        pe_ttm=12.0,
    )
    norm = normalize_ledger(ledger)
    gate_pass = GateResult(action=GateAction.PASS, max_weight_cap=0.10, fragility_score=10.0, band="LOW", veto_reasons=[], warnings=[], triggered_rules=[], combo_triggers=[])
    ev = evaluate_expectations(ledger, norm, gate_pass, allow_owner_earnings_fallback=True)
    assert ev.regime_label == "GROWTH_PRICED_IN"

    # If the same company has WATCH gate, it should still be VALUE_TRAP
    gate_watch = GateResult(action=GateAction.WATCH, max_weight_cap=0.05, fragility_score=45.0, band="MEDIUM", veto_reasons=[], warnings=[], triggered_rules=[], combo_triggers=[])
    ev_watch = evaluate_expectations(ledger, norm, gate_watch, allow_owner_earnings_fallback=True)
    assert ev_watch.regime_label == "VALUE_TRAP"


# ---------------------------------------------------------------------------
# P0-3: Owner Earnings / Clean NOPAT fallback when clean_fcf <= 0
# ---------------------------------------------------------------------------
def test_p0_3_owner_earnings_fallback_for_expansion_capex():
    periods = [
        _make_period(2023, operating_profit=200.0, net_profit_parent=150.0, ocf=180.0, capex=260.0),
        _make_period(2024, operating_profit=220.0, net_profit_parent=165.0, ocf=190.0, capex=280.0),
        _make_period(2025, operating_profit=240.0, net_profit_parent=180.0, ocf=200.0, capex=300.0),
    ]
    ledger = _make_ledger(
        symbol="600309.SH",
        archetype=AccountingArchetype.CYCLICAL_COMMODITY,
        periods=periods,
        price=25.0,
        shares_outstanding=100.0,
    )
    norm = NormalizedFinancials(
        clean_unrestricted_cash=300.0,
        clean_debt=200.0,
        clean_net_debt=-100.0,
        clean_nopat=160.0,
        clean_fcf=-60.0,
        clean_invested_capital=1500.0,
        clean_roic=0.1067,
        clean_tangible_equity=1000.0,
        maintenance_capex=40.0,
        adjustments=[],
    )
    gate_pass = GateResult(action=GateAction.PASS, max_weight_cap=0.10, fragility_score=10.0, band="LOW", veto_reasons=[], warnings=[], triggered_rules=[], combo_triggers=[])

    # Default (allow_owner_earnings_fallback=False) keeps None for backwards compatibility
    ev_strict = evaluate_expectations(ledger, norm, gate_pass, allow_owner_earnings_fallback=False)
    assert ev_strict.implied_5y_fcf_cagr is None

    # Pipeline mode (allow_owner_earnings_fallback=True) solves using Clean NOPAT proxy
    ev_fallback = evaluate_expectations(ledger, norm, gate_pass, allow_owner_earnings_fallback=True)
    assert ev_fallback.implied_5y_fcf_cagr is not None
    assert any("Owner-earnings fallback" in n and "clean_nopat" in n for n in ev_fallback.notes)


# ---------------------------------------------------------------------------
# P0-4: Risk Monitor DEGRADED status & QA Warning gate
# ---------------------------------------------------------------------------
def test_p0_4_risk_monitor_degraded_and_qa_warning(tmp_path: Path):
    periods = [_make_period(2023), _make_period(2024), _make_period(2025)]
    ledger = _make_ledger(periods=periods)
    # Without market/macro inputs, >=50% of 21 risk monitor rules degrade
    rm = run_ledger_risk_monitor(ledger)
    assert rm["degraded_ratio"] >= 0.50
    assert rm["triggered_count"] == 0
    assert rm["gate_action"] == "DEGRADED"

    # Minimal case directory with DEGRADED risk_monitor in evr_verdict
    case_dir = tmp_path / "case_degraded"
    case_dir.mkdir()
    (case_dir / "sources.json").write_text(json.dumps({"sources": []}, ensure_ascii=False), encoding="utf-8")
    (case_dir / "ic_memo.md").write_text("# IC Memo\nRecommendation: WATCH\n", encoding="utf-8")
    rc = ResearchCase(case_dir)
    rc.risk_assessment_path.parent.mkdir(parents=True, exist_ok=True)
    rc.risk_assessment_path.write_text(json.dumps(rm, ensure_ascii=False), encoding="utf-8")
    evr_verdict = {
        "ticker": "600546.SH",
        "risk_monitor": rm,
    }
    res = run_qa(case_dir, skip_cpe=True, evr_verdict=evr_verdict, write_report=False)
    issues = res.get("issues") or []
    msgs = " ".join(json.dumps(i, ensure_ascii=False) if isinstance(i, dict) else str(i) for i in issues)
    assert "DEGRADED" in msgs or "降级" in msgs
    assert res.get("verdict") != "Pass"


# ---------------------------------------------------------------------------
# P1-1: classify_price_position calibration
# ---------------------------------------------------------------------------
def test_p1_1_classify_price_position_calibration():
    # Single moderate signal (52W=0.35, PE_pct=0.55, PB_pct=0.50) should be 合理区, not 低位区
    c_mod = SevenTrackCandidateInput(
        ticker="000001.SZ", name="Mod", industry="通用设备",
        price=13.5, high_52w=20.0, low_52w=10.0,
        pe_pct_5y=0.55, pb_pct_5y=0.50,
    )
    lbl, _ = classify_price_position(c_mod)
    assert lbl == "合理区"

    # Two low signals -> 低位区
    c_two = SevenTrackCandidateInput(
        ticker="000002.SZ", name="TwoLow", industry="通用设备",
        price=13.5, high_52w=20.0, low_52w=10.0,
        pe_pct_5y=0.25, pb_pct_5y=0.50,
    )
    lbl2, _ = classify_price_position(c_two)
    assert lbl2 == "低位区"

    # Extreme single signal (pos_52 <= 0.20) -> 低位区
    c_ext = SevenTrackCandidateInput(
        ticker="000003.SZ", name="ExtLow", industry="通用设备",
        price=11.5, high_52w=20.0, low_52w=10.0,
        pe_pct_5y=0.55, pb_pct_5y=0.50,
    )
    lbl3, _ = classify_price_position(c_ext)
    assert lbl3 == "低位区"


# ---------------------------------------------------------------------------
# P1-2: V3 cyclical guardrail + max_per_macro cap in weekly_screener
# ---------------------------------------------------------------------------
def test_p1_2_cyclical_guardrail_and_weekly_macro_cap(tmp_path: Path):
    assert is_deep_cyclical_industry("煤炭开采") is True
    assert is_deep_cyclical_industry("工业金属") is True
    assert is_deep_cyclical_industry("食品饮料") is False

    # High PB deep cyclical fails guardrail
    ok_pb, note_pb = check_cyclical_v3_guardrail("工业金属", pe_ttm=12.0, pb=3.2)
    assert ok_pb is False and "PB" in note_pb

    # Ultra-low PE (peak earnings trap) deep cyclical fails guardrail
    ok_pe, note_pe = check_cyclical_v3_guardrail("煤炭开采", pe_ttm=4.5, pb=1.2)
    assert ok_pe is False and "PE" in note_pe

    # Reasonable PB<=2.0 and PE>=6.0 passes
    ok_good, _ = check_cyclical_v3_guardrail("煤炭开采", pe_ttm=8.5, pb=1.3)
    assert ok_good is True

    # Build 6 deep-cyclical copper/aluminum candidates (4 pass V3 guardrail, 2 fail PB>2.0)
    # Plus 2 non-cyclical consumer candidates; max_per_macro=2 should cap industrial metals at 2
    cands = []
    for i in range(6):
        pb_val = 1.4 if i < 4 else 3.5
        cands.append(
            SevenTrackCandidateInput(
                ticker=f"60010{i}.SH",
                name=f"金属{i}",
                industry="工业金属",
                mv_yi=120.0,
                price=10.0,
                high_52w=18.0,
                low_52w=8.0,
                pe_ttm=9.5,
                pb=pb_val,
                pe_pct_5y=0.20,
                pb_pct_5y=0.25,
                dv_ttm_pct=5.5,
                roic_pct=13.0,
                ocf_to_ni=1.3,
                ocf_yield_pct=11.0,
                dedt_yoy_pct=25.0,
                rev_yoy_pct=18.0,
                gross_margin_pct=28.0,
                debt_ratio=35.0,
            )
        )
    for j in range(2):
        cands.append(
            SevenTrackCandidateInput(
                ticker=f"00080{j}.SZ",
                name=f"消费{j}",
                industry="食品饮料",
                mv_yi=150.0,
                price=20.0,
                high_52w=35.0,
                low_52w=18.0,
                pe_ttm=14.0,
                pb=2.5,
                pe_pct_5y=0.18,
                pb_pct_5y=0.20,
                dv_ttm_pct=4.5,
                roic_pct=18.0,
                ocf_to_ni=1.2,
                ocf_yield_pct=9.0,
                dedt_yoy_pct=20.0,
                rev_yoy_pct=15.0,
                gross_margin_pct=45.0,
                debt_ratio=28.0,
            )
        )

    res = run_weekly_screen(
        cands,
        as_of="2026-12-22",
        out_dir=tmp_path,
        max_per_macro=2,
        enforce_cyclical_guardrail=True,
    )
    featured = res["featured_new"]
    featured_tickers = {r["ticker"] for r in featured}
    # The 2 PB=3.5 cyclicals (600104.SH, 600105.SH) must be excluded by V3 guardrail
    assert "600104.SH" not in featured_tickers
    assert "600105.SH" not in featured_tickers
    # Industrial metals in featured_new must be capped at max_per_macro=2
    metals_cnt = sum(1 for r in featured if "MACRO_INDUSTRIAL_METALS" in (r.get("macro_buckets") or []))
    assert metals_cnt <= 2


# ---------------------------------------------------------------------------
# P0-4b: Wired Tushare governance/trading features drop degraded_ratio < 20%
# ---------------------------------------------------------------------------
def test_p0_4b_wired_governance_features_recover_risk_monitor():
    from equity_valuation_risk.core.ledger import GovernanceSnapshot

    periods = [_make_period(2023), _make_period(2024), _make_period(2025)]
    led = _make_ledger(periods=periods)
    led.market_data.adv_20d = 5e8
    led.market_data.float_market_cap = 1.6e9
    led.market_data.price_return_5d = -0.01
    led.governance = GovernanceSnapshot(
        pledge_ratio_pct=5.0,
        lockup_unlock_90d_pct=0.0,
        lockup_unlock_adv_multiple=0.0,
        days_to_next_unlock=999,
        lockup_data_verified=True,
        major_holder_reduction_pct=0.0,
        reduction_pressure_days=0.0,
        holdertrade_data_verified=True,
        controller_stability_gap=0.25,
        top10_holder_turnover_4q=0.20,
        institutional_holder_ratio_change_4q=0.01,
    )
    rm = run_ledger_risk_monitor(led, rule_profile="fundamental")
    assert rm["evaluated_rules_count"] == 21
    assert rm["degraded_count"] == 4
    assert rm["degraded_ratio"] < 0.25
    assert rm["gate_action"] == "PASS"

    # Low controller stability gap (<= 0.05) triggers SHH_STRUCT_001 -> WATCH
    led.governance.controller_stability_gap = 0.0025
    rm_watch = run_ledger_risk_monitor(led, rule_profile="fundamental")
    assert "SHH_STRUCT_001" in rm_watch["triggered_rule_ids"]
    assert rm_watch["gate_action"] == "WATCH"
