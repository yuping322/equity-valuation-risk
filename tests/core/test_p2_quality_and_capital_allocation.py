"""P2 acceptance tests: multi-year ROIC, 3Y/5Y ROIIC, negative denominator, M&A flags, and commitments."""

from __future__ import annotations

import json

import pytest

from equity_valuation_risk.core.capital_allocation import (
    AnnualCapitalFlowPoint,
    CommitmentObservation,
    ManagementCommitment,
    evaluate_management_commitments,
)
from equity_valuation_risk.core.ledger import (
    AccountingArchetype,
    CanonicalFinancialLedger,
    FinancialPeriod,
    GovernanceSnapshot,
    MarketSnapshot,
)
from equity_valuation_risk.core.normalizer.engine import normalize_ledger
from equity_valuation_risk.core.quality import evaluate_quality_and_capital_allocation
from equity_valuation_risk.research.snapshot import (
    ResearchRequest,
    build_research_snapshot,
)


def _fy(
    year: int,
    *,
    revenue: float,
    op: float,
    np_parent: float,
    ocf: float,
    capex: float,
    da: float,
    cash: float,
    st_debt: float,
    lt_debt: float,
    equity: float,
    goodwill: float = 0.0,
    int_exp: float = 5.0,
) -> FinancialPeriod:
    return FinancialPeriod(
        report_period=f"{year}FY",
        published_date=f"{year + 1}-04-20",
        known_at=f"{year + 1}-04-20",
        revenue=revenue,
        operating_profit=op,
        net_profit_parent=np_parent,
        deducted_net_profit=np_parent,
        ocf=ocf,
        capex=capex,
        da=da,
        monetary_funds=cash,
        cash_and_equivalents_end=cash,
        interest_income=cash * 0.02,
        interest_expense=int_exp,
        short_term_debt=st_debt,
        long_term_debt=lt_debt,
        accounts_receivable=revenue * 0.10,
        inventory=revenue * 0.10,
        goodwill=goodwill,
        total_assets=equity + st_debt + lt_debt + 100.0,
        total_liabilities=st_debt + lt_debt + 100.0,
        parent_equity=equity,
    )


def _ledger(periods: list[FinancialPeriod], archetype: AccountingArchetype = AccountingArchetype.INDUSTRIAL) -> CanonicalFinancialLedger:
    return CanonicalFinancialLedger(
        instrument_id="CN:600999",
        symbol="600999.SH",
        name="Demo Quality Mfg",
        as_of="2026-05-01",
        archetype=archetype,
        periods=periods,
        market_data=MarketSnapshot(
            as_of="2026-05-01",
            price=20.0,
            shares_outstanding=100.0,
            market_cap=2000.0,
            risk_free_rate_10y=0.022,
        ),
        governance=GovernanceSnapshot(),
    )


def test_p2_multi_year_roic_3y_5y_roiic_and_ma_flag() -> None:
    """6-year FY series computes ROIC, 3Y/5Y ROIIC, resilience, and detects M&A goodwill jump."""
    periods = [
        _fy(2020, revenue=500, op=80, np_parent=60, ocf=70, capex=20, da=15, cash=100, st_debt=20, lt_debt=80, equity=300, goodwill=0),
        _fy(2021, revenue=600, op=100, np_parent=75, ocf=85, capex=25, da=18, cash=110, st_debt=20, lt_debt=90, equity=350, goodwill=0),
        _fy(2022, revenue=700, op=120, np_parent=90, ocf=100, capex=30, da=20, cash=120, st_debt=25, lt_debt=100, equity=420, goodwill=0),
        _fy(2023, revenue=850, op=140, np_parent=105, ocf=115, capex=35, da=22, cash=130, st_debt=30, lt_debt=130, equity=520, goodwill=120),  # M&A jump!
        _fy(2024, revenue=950, op=160, np_parent=120, ocf=130, capex=40, da=25, cash=140, st_debt=30, lt_debt=140, equity=580, goodwill=120),
        _fy(2025, revenue=1100, op=200, np_parent=150, ocf=170, capex=45, da=28, cash=160, st_debt=30, lt_debt=150, equity=660, goodwill=120),
    ]
    led = _ledger(periods)
    norm = normalize_ledger(led, decision_at="2026-05-01")
    report = evaluate_quality_and_capital_allocation(
        led,
        norm,
        decision_at="2026-05-01",
        capital_flow_points=[
            AnnualCapitalFlowPoint(2023, 115.0, 35.0, 40.0, 105.0, 160.0, 30.0, 130.0, 100.0),
            AnnualCapitalFlowPoint(2024, 130.0, 40.0, 45.0, 120.0, 170.0, 30.0, 140.0, 100.0),
            AnnualCapitalFlowPoint(2025, 170.0, 45.0, 50.0, 150.0, 180.0, 30.0, 160.0, 100.0),
        ],
    )

    assert report.applicable is True
    assert report.cycle_coverage_years == 6
    assert report.ma_impacted_years == (2023,)
    assert report.roiic_3y.status == "ok"
    assert report.roiic_3y.ma_affected is True
    assert report.roiic_5y.status == "ok"
    assert report.roiic_5y.roiic is not None and report.roiic_5y.roiic > 0.0
    assert report.resilience is not None
    assert report.resilience.interest_coverage_status == "ok"
    assert report.dividend_quality is not None
    json.dumps(report.to_dict(), allow_nan=False)


def test_p2_negative_denominator_negative_earnings_and_short_cycle() -> None:
    """Explicitly annotate negative denominator, negative earnings cash shortfall, and insufficient cycle."""
    periods = [
        # Cash > equity + debt -> negative invested capital; negative net profit -> cash shortfall
        _fy(2024, revenue=400, op=-20, np_parent=-30, ocf=-10, capex=25, da=10, cash=500, st_debt=10, lt_debt=0, equity=200),
        _fy(2025, revenue=420, op=10, np_parent=5, ocf=15, capex=20, da=10, cash=550, st_debt=10, lt_debt=0, equity=205),
    ]
    led = _ledger(periods)
    norm = normalize_ledger(led, decision_at="2026-05-01")
    report = evaluate_quality_and_capital_allocation(led, norm, decision_at="2026-05-01")

    pt_2024 = report.annual_series[0]
    assert pt_2024.roic is None
    assert pt_2024.roic_status == "negative_or_zero_denominator"
    assert pt_2024.ocf_to_net_profit is None
    assert pt_2024.cash_conversion_status == "negative_earnings"
    assert pt_2024.cash_shortfall == pytest.approx(-35.0)
    assert report.roiic_3y.status == "insufficient_cycle_coverage"
    assert report.roiic_5y.status == "insufficient_cycle_coverage"
    assert "roiic_3y" in report.blocked_metrics


def test_p2_financial_archetype_not_applicable_and_management_commitments() -> None:
    """Financial archetype is marked not applicable; management commitments detect consecutive misses."""
    fin_led = _ledger(
        [_fy(2025, revenue=1000, op=300, np_parent=220, ocf=250, capex=10, da=10, cash=500, st_debt=0, lt_debt=0, equity=1200)],
        archetype=AccountingArchetype.FINANCIAL,
    )
    fin_norm = normalize_ledger(fin_led, decision_at="2026-05-01")
    fin_report = evaluate_quality_and_capital_allocation(fin_led, fin_norm, decision_at="2026-05-01")
    assert fin_report.applicable is False

    commitments = [
        ManagementCommitment("c1", 2023, "revenue_growth", ">=", 0.15, source_ref="2022年报", locator="经营计划"),
        ManagementCommitment("c2", 2024, "capex_to_revenue", "<=", 0.08, source_ref="2023年报", locator="资本开支计划"),
        ManagementCommitment("c3", 2025, "capex_to_revenue", "<=", 0.08, source_ref="2024年报", locator="资本开支计划"),
        ManagementCommitment("c4", 2026, "gross_margin", ">=", 0.35, source_ref="2025年报", locator="经营目标"),
    ]
    observations = [
        CommitmentObservation("c1", 0.18, "2023FY", "reported"),
        CommitmentObservation("c2", 0.13, "2024FY", "reported"),
        CommitmentObservation("c3", 0.12, "2025FY", "reported"),
    ]
    track = evaluate_management_commitments(commitments, observations)
    assert track.met_count == 1
    assert track.missed_count == 2
    assert track.pending_count == 1
    assert track.consecutive_misses == 2
    assert track.fulfillment_rate == pytest.approx(1.0 / 3.0)
    assert any("consecutive missed commitments" in w for w in track.warnings)


def test_p2_wired_into_research_snapshot() -> None:
    """ResearchSnapshot automatically populates modules['quality_and_capital_allocation']."""
    led = _ledger([_fy(2024, revenue=500, op=100, np_parent=75, ocf=80, capex=20, da=15, cash=100, st_debt=10, lt_debt=20, equity=300)])
    req = ResearchRequest(instrument_id="CN:600999", decision_at="2026-05-01T16:00:00+08:00")
    snap = build_research_snapshot(req, led)
    assert "quality_and_capital_allocation" in snap.modules
    q_mod = snap.modules["quality_and_capital_allocation"]
    assert q_mod["metrics"]["cycle_coverage_years"] == 1
    json.dumps(snap.to_research_dict(), allow_nan=False)
