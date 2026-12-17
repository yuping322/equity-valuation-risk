"""Red-team hardening tests covering subtle P1–P5 edge cases and RFC-8259 JSON guarantees."""

from __future__ import annotations

import json

import pytest

from equity_valuation_risk.agent_bridge.facts_schema import (
    AccountingFootnoteFact,
    SourceTier,
    validate_fact_bundle,
)
from equity_valuation_risk.core.capital_allocation.commitment_tracker import (
    CommitmentObservation,
    ManagementCommitment,
    evaluate_management_commitments,
)
from equity_valuation_risk.core.forecast import (
    ScenarioForecastInput,
    SegmentDriverYear,
    SegmentForecastInput,
    run_scenario_forecast,
)
from equity_valuation_risk.core.ledger import (
    CanonicalFinancialLedger,
    FinancialPeriod,
    GovernanceSnapshot,
    MarketSnapshot,
)
from equity_valuation_risk.core.pipeline import evaluate_ledger
from equity_valuation_risk.core.quality import evaluate_quality_and_capital_allocation
from equity_valuation_risk.core.valuation_attribution import (
    StressShock,
    compute_valuation_attribution,
    run_stress_tests,
)
from equity_valuation_risk.presentation.markdown_report import render_verdict_markdown
from equity_valuation_risk.research.monitoring import (
    IndicatorObservation,
    ThesisIndicator,
    ThesisRecord,
    evaluate_thesis_indicator,
)
from equity_valuation_risk.research.review import (
    LockedForecastComparison,
    generate_review_checklist,
    render_one_page_summary_zh,
)
from equity_valuation_risk.research.snapshot import (
    ResearchRequest,
    build_research_snapshot,
)


def test_p1_multi_year_non_recurring_period_match_off_balance_dedup_and_no_double_escape() -> None:
    """Single-year official NR fact must replace only its matched FY; off-balance debt deduplicates; Markdown escapes once."""
    ledger = CanonicalFinancialLedger(
        instrument_id="CN:600777",
        symbol="600777.SH",
        name="MultiYear Mfg",
        as_of="2025-05-01",
        periods=[
            FinancialPeriod(
                report_period="2022FY",
                published_date="2023-04-20",
                known_at="2023-04-20",
                revenue=1000.0,
                gross_profit=350.0,
                operating_profit=200.0,
                net_profit_parent=150.0,
                ocf=160.0,
                capex=30.0,
                da=20.0,
                monetary_funds=300.0,
                cash_and_equivalents_end=300.0,
                parent_equity=800.0,
                non_recurring_gain=10.0,
            ),
            FinancialPeriod(
                report_period="2023FY",
                published_date="2024-04-20",
                known_at="2024-04-20",
                revenue=1000.0,
                cost_of_revenue=620.0,
                operating_profit=200.0,
                net_profit_parent=150.0,
                ocf=160.0,
                capex=30.0,
                da=20.0,
                monetary_funds=300.0,
                cash_and_equivalents_end=300.0,
                parent_equity=850.0,
                non_recurring_gain=15.0,
            ),
            FinancialPeriod(
                report_period="2024FY",
                published_date="2025-04-20",
                known_at="2025-04-20",
                revenue=1000.0,
                gross_profit=400.0,
                operating_profit=200.0,
                net_profit_parent=150.0,
                ocf=160.0,
                capex=30.0,
                da=20.0,
                monetary_funds=300.0,
                cash_and_equivalents_end=300.0,
                parent_equity=900.0,
                non_recurring_gain=20.0,
            ),
        ],
        market_data=MarketSnapshot(as_of="2025-05-01", price=10.0, shares_outstanding=100.0, market_cap=1000.0),
        governance=GovernanceSnapshot(),
    )

    bundle = validate_fact_bundle(
        {
            "instrument_id": "CN:600777",
            "decision_at": "2025-05-01T16:00:00+08:00",
            "accounting_facts": [
                AccountingFootnoteFact(
                    fact_type="government_subsidy_non_recurring",
                    amount_cny=25.0,
                    published_at="2025-04-20T18:00:00+08:00",
                    known_at="2025-04-20T18:05:00+08:00",
                    source_tier=SourceTier.OFFICIAL_FILING,
                    source_url="https://www.cninfo.com.cn/2024fy.pdf",
                    evidence_quote="政府补助|非经常项25元",
                    evidence_id="ev-nr-2024",
                    locator="2024年报/非经常性损益",
                    period_end="2024-12-31",
                ),
                # Duplicated off-balance guarantee
                AccountingFootnoteFact(
                    fact_type="off_balance_guarantee",
                    amount_cny=50.0,
                    published_at="2025-04-20T18:00:00+08:00",
                    known_at="2025-04-20T18:05:00+08:00",
                    source_tier=SourceTier.OFFICIAL_FILING,
                    source_url="https://www.cninfo.com.cn/2024fy.pdf",
                    evidence_quote="对外担保50元",
                    evidence_id="ev-guar-2024",
                    locator="2024年报/承诺及或有事项",
                    period_end="2024-12-31",
                ),
                AccountingFootnoteFact(
                    fact_type="off_balance_guarantee",
                    amount_cny=50.0,
                    published_at="2025-04-20T18:00:00+08:00",
                    known_at="2025-04-20T18:05:00+08:00",
                    source_tier=SourceTier.OFFICIAL_FILING,
                    source_url="https://www.cninfo.com.cn/2024fy.pdf",
                    evidence_quote="对外担保50元",
                    evidence_id="ev-guar-2024",
                    locator="2024年报/承诺及或有事项",
                    period_end="2024-12-31",
                ),
            ],
            "event_facts": [],
        },
        decision_at="2025-05-01T16:00:00+08:00",
    )

    verdict = evaluate_ledger(ledger, qualitative_facts=bundle.to_dict(), decision_at="2025-05-01")
    by_slot = {a.slot: a for a in verdict.normalized.adjustments}

    # (10 + 15 + 25) / 3 = 16.6667 (did NOT erase 2022FY=10 or 2023FY=15)
    assert by_slot["op_non_recurring_strip"].adjustment_amount == pytest.approx(-(10.0 + 15.0 + 25.0) / 3.0)
    # Off-balance guarantee deduplicated to 50 (not 100) with evidence traceability
    debt_adj = by_slot["debt_off_balance_guarantees"]
    assert debt_adj.adjustment_amount == pytest.approx(50.0)
    assert "ev-guar-2024" in debt_adj.evidence_refs
    assert "承诺及或有事项" in debt_adj.evidence_locators[0]

    # Markdown report must NOT double-escape pipes (no '\\|')
    md = render_verdict_markdown(verdict)
    assert "\\\\|" not in md

    # P2 gross_margin computed from gross_profit (2022FY, 2024FY) and cost_of_revenue (2023FY)
    q = evaluate_quality_and_capital_allocation(ledger, verdict.normalized, decision_at="2025-05-01")
    assert q.annual_series[0].gross_margin == pytest.approx(0.35)
    assert q.annual_series[1].gross_margin == pytest.approx(0.38)
    assert q.annual_series[2].gross_margin == pytest.approx(0.40)

    with pytest.raises(ValueError, match="tax_rate"):
        evaluate_quality_and_capital_allocation(ledger, verdict.normalized, tax_rate=1.2)


def test_p2_commitment_between_variance_and_validation() -> None:
    """`between` operator must report 0 variance inside range and signed excess outside range."""
    commitments = [
        ManagementCommitment("c1", 2022, "capex_ratio", "between", 0.05, target_upper=0.10),
        ManagementCommitment("c2", 2023, "capex_ratio", "between", 0.05, target_upper=0.10),
        ManagementCommitment("c3", 2024, "capex_ratio", "between", 0.05, target_upper=0.10),
    ]
    obs = [
        CommitmentObservation("c1", 0.08, "2022FY"),
        CommitmentObservation("c2", 0.14, "2023FY"),
        CommitmentObservation("c3", 0.03, "2024FY"),
    ]
    rep = evaluate_management_commitments(commitments, obs)
    by_id = {o.commitment_id: o for o in rep.outcomes}
    assert by_id["c1"].status == "met" and by_id["c1"].variance == pytest.approx(0.0)
    assert by_id["c2"].status == "missed" and by_id["c2"].variance == pytest.approx(0.04)
    assert by_id["c3"].status == "missed" and by_id["c3"].variance == pytest.approx(-0.02)
    assert "[0.05, 0.1]" in by_id["c1"].notes

    with pytest.raises(ValueError, match="target_upper >= target_value"):
        ManagementCommitment("bad", 2024, "x", "between", 0.20, target_upper=0.10)


def test_p3_nan_wacc_and_negative_terminal_fcff_safe_json() -> None:
    """NaN/non-positive WACC returns blocked finite JSON; negative terminal FCFF floors TV at 0."""
    seg_loss = SegmentForecastInput(
        segment_id="s1",
        name="LossSeg",
        base_revenue=100.0,
        base_gross_margin=0.10,
        drivers=(
            SegmentDriverYear(2025, volume=10.0, asp=10.0, unit_cost=12.0),
            SegmentDriverYear(2026, volume=10.0, asp=10.0, unit_cost=12.0),
        ),
    )
    bad_wacc = ScenarioForecastInput(
        scenario="base",
        base_year=2024,
        segments=(seg_loss,),
        opex_ratio_by_year={2025: 0.10, 2026: 0.10},
        tax_rate=0.25,
        da_ratio_of_revenue=0.05,
        total_capex_by_year={2025: 10.0, 2026: 10.0},
        nwc_ratio_of_revenue=0.10,
        base_nwc=10.0,
        base_net_debt=0.0,
        diluted_shares=10.0,
        wacc=float("nan"),
        terminal_growth=0.02,
    )
    out_bad = run_scenario_forecast(bad_wacc)
    assert out_bad.status == "blocked"
    # Strictly RFC-8259 JSON serializable
    json.dumps(out_bad.to_dict(), allow_nan=False)

    neg_cf = ScenarioForecastInput(
        scenario="bear",
        base_year=2024,
        segments=(seg_loss,),
        opex_ratio_by_year={2025: 0.10, 2026: 0.10},
        tax_rate=0.25,
        da_ratio_of_revenue=0.05,
        total_capex_by_year={2025: 20.0, 2026: 20.0},
        nwc_ratio_of_revenue=0.10,
        base_nwc=10.0,
        base_net_debt=0.0,
        diluted_shares=10.0,
        wacc=0.09,
        terminal_growth=0.02,
    )
    out_neg = run_scenario_forecast(neg_cf)
    assert out_neg.status == "ok"
    assert out_neg.terminal_value == pytest.approx(0.0)
    assert out_neg.terminal_value_share_pct is None
    assert any("terminal value floored at 0" in w for w in out_neg.warnings)


def test_p4_rolling_date_attribution_preserves_prior_opex_and_clamps_stress_volume() -> None:
    """Rolling forecast window [2025..2027] -> [2026..2028] must carry prior opex/capex so Step 2 & 3 stay 0 when unchanged."""
    prior = ScenarioForecastInput(
        scenario="base",
        base_year=2024,
        segments=(
            SegmentForecastInput(
                segment_id="core",
                name="Core",
                base_revenue=1000.0,
                base_gross_margin=0.40,
                drivers=(
                    SegmentDriverYear(2025, volume=100.0, asp=10.0, unit_cost=6.0),
                    SegmentDriverYear(2026, volume=110.0, asp=10.0, unit_cost=6.0),
                    SegmentDriverYear(2027, volume=120.0, asp=10.0, unit_cost=6.0),
                ),
            ),
        ),
        opex_ratio_by_year={2025: 0.15, 2026: 0.15, 2027: 0.15},
        tax_rate=0.25,
        da_ratio_of_revenue=0.05,
        total_capex_by_year={2025: 60.0, 2026: 60.0, 2027: 60.0},
        nwc_ratio_of_revenue=0.10,
        base_nwc=100.0,
        base_net_debt=50.0,
        diluted_shares=100.0,
        wacc=0.09,
        terminal_growth=0.025,
    )
    # Roll forward by 1 year with identical opex (0.15) and capex (60.0)
    current = ScenarioForecastInput(
        scenario="base",
        base_year=2025,
        segments=(
            SegmentForecastInput(
                segment_id="core",
                name="Core",
                base_revenue=1000.0,
                base_gross_margin=0.40,
                drivers=(
                    SegmentDriverYear(2026, volume=110.0, asp=10.0, unit_cost=6.0),
                    SegmentDriverYear(2027, volume=120.0, asp=10.0, unit_cost=6.0),
                    SegmentDriverYear(2028, volume=130.0, asp=10.0, unit_cost=6.0),
                ),
            ),
        ),
        opex_ratio_by_year={2026: 0.15, 2027: 0.15, 2028: 0.15},
        tax_rate=0.25,
        da_ratio_of_revenue=0.05,
        total_capex_by_year={2026: 60.0, 2027: 60.0, 2028: 60.0},
        nwc_ratio_of_revenue=0.10,
        base_nwc=110.0,
        base_net_debt=50.0,
        diluted_shares=100.0,
        wacc=0.09,
        terminal_growth=0.025,
    )

    attr = compute_valuation_attribution(prior, current)
    assert attr.reconciled is True
    assert abs(attr.unexplained_residual) < 1e-9
    by_step = {s.step_key: s for s in attr.steps}
    # Since opex_ratio and capex were unchanged on rolled-out 2028, Steps 2 & 3 must have ZERO phantom impact!
    assert by_step["operating_margin_assumption"].step_impact == pytest.approx(0.0)
    assert by_step["capex_and_nwc_assumption"].step_impact == pytest.approx(0.0)

    # Combined stress shock summing to -110% volume must clamp volume at 0 (no negative revenue)
    outcomes = run_stress_tests(
        current,
        [
            StressShock("v1", "Demand Drop 1", volume_shock_pct=-0.60),
            StressShock("v2", "Demand Drop 2", volume_shock_pct=-0.50),
        ],
        unrestricted_cash=100.0,
        short_term_debt=50.0,
        include_combined=True,
    )
    combined = next(o for o in outcomes if o.shock_id == "combined_stress")
    assert combined.year1_fcff is not None
    json.dumps([o.to_dict() for o in outcomes], allow_nan=False)


def test_p5_empty_expiry_not_expired_and_summary_surfaces_attribution_and_thesis() -> None:
    """Empty expires_at must not trigger false expiry; summary must display attribution, stress, and thesis flags."""
    no_exp = ThesisRecord(
        thesis_id="th-open",
        instrument_id="CN:600777",
        claim="Open-ended thesis",
        owner="Analyst",
        expires_at="",
    )
    chk = generate_review_checklist(as_of="2026-12-17", theses=[no_exp])
    assert chk["expired_theses"] == []

    with pytest.raises(ValueError, match="finite"):
        LockedForecastComparison("2025FY", "revenue", float("nan"), 100.0, 105.0)

    # Build snapshot with attribution + stress + thesis evaluation
    ledger = CanonicalFinancialLedger(
        instrument_id="CN:600777",
        symbol="600777.SH",
        name="SummaryTest",
        as_of="2025-05-01",
        periods=[
            FinancialPeriod(
                report_period="2024FY",
                published_date="2025-04-20",
                known_at="2025-04-20",
                revenue=1000.0,
                operating_profit=200.0,
                net_profit_parent=150.0,
                ocf=170.0,
                capex=40.0,
                da=30.0,
                monetary_funds=300.0,
                cash_and_equivalents_end=300.0,
                parent_equity=800.0,
            ),
        ],
        market_data=MarketSnapshot(as_of="2025-05-01", price=12.0, shares_outstanding=100.0, market_cap=1200.0),
        governance=GovernanceSnapshot(),
    )
    ind = ThesisIndicator("ind-1", "capex_ratio", "FY", "<=", 0.08, consecutive_periods_required=2)
    th_eval = evaluate_thesis_indicator(
        ind,
        [IndicatorObservation("2024-12-31", "FY", 0.13, "reported")],
    )
    snap = build_research_snapshot(
        ResearchRequest(instrument_id="CN:600777", decision_at="2025-05-01T16:00:00+08:00"),
        ledger,
        valuation_attribution={
            "prior_value_per_share": 20.0,
            "current_value_per_share": 18.0,
            "total_change": -2.0,
            "unexplained_residual": 0.0,
            "auto_publish_paused": False,
        },
        stress_test_results=[{"shock_id": "s1", "cash_gap": 45.0}],
        thesis_evaluations=[th_eval.to_dict()],
    )
    md = render_one_page_summary_zh(snap)
    assert "估值变化归因" in md
    assert "压力测试" in md
    assert "45.00" in md
    assert "投资逻辑监控" in md
    assert "ind-1" in md


def test_round2_stale_and_out_of_window_facts_not_applied() -> None:
    """Out-of-window NR fact and stale balance-sheet restricted cash fact must be skipped."""
    ledger = CanonicalFinancialLedger(
        instrument_id="CN:600778",
        symbol="600778.SH",
        name="StaleGuard Mfg",
        as_of="2025-05-01",
        periods=[
            FinancialPeriod(
                report_period="2024FY",
                published_date="2025-04-20",
                known_at="2025-04-20",
                revenue=1000.0,
                operating_profit=200.0,
                net_profit_parent=150.0,
                ocf=160.0,
                capex=30.0,
                da=20.0,
                monetary_funds=500.0,
                cash_and_equivalents_end=500.0,
                parent_equity=800.0,
                non_recurring_gain=12.0,
            ),
        ],
        market_data=MarketSnapshot(as_of="2025-05-01", price=10.0, shares_outstanding=100.0, market_cap=1000.0),
        governance=GovernanceSnapshot(),
    )
    bundle = validate_fact_bundle(
        {
            "instrument_id": "CN:600778",
            "decision_at": "2025-05-01T16:00:00+08:00",
            "accounting_facts": [
                # Stale 2022 restricted cash (must NOT apply to 2024-12-31 balance sheet)
                AccountingFootnoteFact(
                    fact_type="restricted_cash_confirmed",
                    amount_cny=300.0,
                    published_at="2023-04-20T18:00:00+08:00",
                    known_at="2023-04-20T18:05:00+08:00",
                    source_tier=SourceTier.OFFICIAL_FILING,
                    source_url="https://www.cninfo.com.cn/2022fy.pdf",
                    evidence_quote="2022年受限资金300元",
                    evidence_id="ev-cash-2022",
                    period_end="2022-12-31",
                ),
                # Out-of-window 2019 non-recurring gain (must NOT override 2024FY's 12.0)
                AccountingFootnoteFact(
                    fact_type="government_subsidy_non_recurring",
                    amount_cny=99.0,
                    published_at="2020-04-20T18:00:00+08:00",
                    known_at="2020-04-20T18:05:00+08:00",
                    source_tier=SourceTier.OFFICIAL_FILING,
                    source_url="https://www.cninfo.com.cn/2019fy.pdf",
                    evidence_quote="2019年政府补助99元",
                    evidence_id="ev-nr-2019",
                    period_end="2019-12-31",
                ),
            ],
            "event_facts": [],
        },
        decision_at="2025-05-01T16:00:00+08:00",
    )
    verdict = evaluate_ledger(ledger, qualitative_facts=bundle.to_dict(), decision_at="2025-05-01")
    by_slot = {a.slot: a for a in verdict.normalized.adjustments}
    assert by_slot["cash_restriction"].source != "official_filing"
    assert by_slot["cash_restriction"].clean_value == pytest.approx(500.0)
    assert by_slot["op_non_recurring_strip"].source == "ledger"
    assert by_slot["op_non_recurring_strip"].adjustment_amount == pytest.approx(-12.0)


def test_round2_interim_balance_sheet_alignment_and_forecast_snapshot_guards() -> None:
    """P2 resilience aligns ST debt with latest interim PIT period; P3/P5 guards enforce invariants."""
    ledger = CanonicalFinancialLedger(
        instrument_id="CN:600779",
        symbol="600779.SH",
        name="InterimAlign Mfg",
        as_of="2025-09-01",
        periods=[
            FinancialPeriod(
                report_period="2024FY",
                published_date="2025-04-20",
                known_at="2025-04-20",
                revenue=1000.0,
                operating_profit=200.0,
                net_profit_parent=150.0,
                ocf=170.0,
                capex=40.0,
                da=30.0,
                monetary_funds=300.0,
                cash_and_equivalents_end=300.0,
                short_term_debt=100.0,
                parent_equity=800.0,
            ),
            FinancialPeriod(
                report_period="2025H1",
                published_date="2025-08-25",
                known_at="2025-08-25",
                revenue=520.0,
                operating_profit=110.0,
                net_profit_parent=80.0,
                ocf=90.0,
                capex=20.0,
                da=15.0,
                monetary_funds=600.0,
                cash_and_equivalents_end=600.0,
                short_term_debt=400.0,
                parent_equity=880.0,
            ),
        ],
        market_data=MarketSnapshot(as_of="2025-09-01", price=12.0, shares_outstanding=100.0, market_cap=1200.0),
        governance=GovernanceSnapshot(),
    )
    verdict = evaluate_ledger(ledger, decision_at="2025-09-01")
    q = evaluate_quality_and_capital_allocation(ledger, verdict.normalized, decision_at="2025-09-01")
    assert q.resilience is not None
    # Short-term debt aligned to 2025H1 (400), matching 2025H1 clean cash (600) -> 1.5x
    assert q.resilience.short_term_debt_total == pytest.approx(400.0)
    assert q.resilience.cash_to_short_debt == pytest.approx(1.5)

    # Duplicate segment_id guard in P3
    seg = SegmentForecastInput("dup", "S1", 100.0, 0.30, (SegmentDriverYear(2025, 10.0, 10.0, 7.0),))
    dup_spec = ScenarioForecastInput(
        scenario="base",
        base_year=2024,
        segments=(seg, seg),
        opex_ratio_by_year={2025: 0.10},
        tax_rate=0.25,
        da_ratio_of_revenue=0.05,
        total_capex_by_year={2025: 10.0},
        nwc_ratio_of_revenue=0.10,
        base_nwc=10.0,
        base_net_debt=0.0,
        diluted_shares=10.0,
        wacc=0.09,
        terminal_growth=0.02,
    )
    with pytest.raises(ValueError, match="Duplicate segment_id"):
        run_scenario_forecast(dup_spec)

    # Snapshot forecast module status reflects blocked scenarios & summary sorts/filters investigations
    snap = build_research_snapshot(
        ResearchRequest(instrument_id="CN:600779", decision_at="2025-09-01T16:00:00+08:00"),
        ledger,
        forecast_bundle={"scenarios": {"base": {"status": "blocked"}}},
        investigations=[
            {"priority": "LOW", "title": "Low item", "status": "open"},
            {"priority": "HIGH", "title": "Closed high", "status": "closed"},
            {"priority": "CRITICAL", "title": "Critical item", "status": "open"},
        ],
    )
    assert snap.modules["forecast"]["status"] == "blocked"
    md = render_one_page_summary_zh(snap)
    assert "Closed high" not in md
    assert md.index("Critical item") < md.index("Low item")


def test_round3_strict_rfc8259_and_domain_invariants() -> None:
    """Fuzzer-discovered invariants: finite targets/drivers/anchors/guidance and non-negative volumes."""
    from equity_valuation_risk.core.forecast import ForecastAssumption
    from equity_valuation_risk.core.valuation_attribution import (
        build_valuation_anchor_summary,
    )

    with pytest.raises(ValueError, match="target_value"):
        ManagementCommitment("c_nan", 2025, "rev", ">=", float("nan"))
    with pytest.raises(ValueError, match="volume"):
        SegmentDriverYear(2025, volume=float("nan"), asp=10.0, unit_cost=6.0)
    with pytest.raises(ValueError, match="volume"):
        SegmentDriverYear(2025, volume=-5.0, asp=10.0, unit_cost=6.0)
    with pytest.raises(ValueError, match="base_revenue"):
        SegmentForecastInput("s1", "S1", float("nan"), 0.3, ())
    with pytest.raises(ValueError, match="value"):
        ForecastAssumption("a1", "m", "s", "2025", "base", float("inf"), "x", "auto_draft", "r", "u")
    with pytest.raises(ValueError, match="guidance_range"):
        LockedForecastComparison("2025FY", "rev", 100.0, 105.0, 110.0, guidance_range=(float("nan"), 120.0))
    with pytest.raises(ValueError, match="lower bound"):
        LockedForecastComparison("2025FY", "rev", 100.0, 105.0, 110.0, guidance_range=(130.0, 120.0))

    vas = build_valuation_anchor_summary(
        current_price=float("nan"),
        asset_floor_per_share=float("inf"),
        epv_per_share=10.0,
        dcf_bear_per_share=8.0,
        dcf_bull_per_share=16.0,
    )
    json.dumps(vas.to_dict(), allow_nan=False)
    assert vas.current_price is None
    assert vas.asset_floor_per_share is None
    assert "mos_vs_dcf_bear" in vas.margin_of_safety_by_anchor
    assert "mos_vs_dcf_bull" in vas.margin_of_safety_by_anchor
