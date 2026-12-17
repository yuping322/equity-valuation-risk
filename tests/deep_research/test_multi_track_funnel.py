"""Comprehensive unit and integration tests for P2.2 multi_track_funnel."""

from __future__ import annotations

import json
from datetime import date, datetime

import pytest

from equity_valuation_risk.core.capital_allocation.dividend_quality import (
    AnnualCapitalFlowPoint,
)
from equity_valuation_risk.deep_research.multi_track_funnel import (
    TRACK_DEEP_VALUE_INFLECTION,
    TRACK_EARNINGS_CATALYST,
    TRACK_QUALITY_COMPOUNDER,
    FunnelCandidateInput,
    FunnelConfig,
    format_funnel_json,
    run_multi_track_funnel,
)
from equity_valuation_risk.earnings.domain.models import EarningsEventSnapshot
from equity_valuation_risk.earnings.domain.scorer import ExpectationGapScorer


def _healthy_dividend_flows() -> list[AnnualCapitalFlowPoint]:
    return [
        AnnualCapitalFlowPoint(
            fiscal_year=2023,
            operating_cash_flow=220.0,
            capex=40.0,
            cash_dividends_paid=100.0,
            net_profit_parent=160.0,
            total_debt=80.0,
            short_term_debt=20.0,
            cash_and_equivalents=120.0,
            shares_outstanding=100.0,
        ),
        AnnualCapitalFlowPoint(
            fiscal_year=2024,
            operating_cash_flow=240.0,
            capex=45.0,
            cash_dividends_paid=110.0,
            net_profit_parent=175.0,
            total_debt=75.0,
            short_term_debt=18.0,
            cash_and_equivalents=135.0,
            shares_outstanding=100.0,
        ),
        AnnualCapitalFlowPoint(
            fiscal_year=2025,
            operating_cash_flow=260.0,
            capex=50.0,
            cash_dividends_paid=120.0,
            net_profit_parent=190.0,
            total_debt=70.0,
            short_term_debt=15.0,
            cash_and_equivalents=150.0,
            shares_outstanding=100.0,
        ),
    ]


def _financing_trap_dividend_flows() -> list[AnnualCapitalFlowPoint]:
    return [
        AnnualCapitalFlowPoint(
            fiscal_year=2023,
            operating_cash_flow=60.0,
            capex=110.0,
            cash_dividends_paid=50.0,
            net_profit_parent=80.0,
            total_debt=200.0,
            short_term_debt=80.0,
            cash_and_equivalents=60.0,
            shares_outstanding=100.0,
        ),
        AnnualCapitalFlowPoint(
            fiscal_year=2024,
            operating_cash_flow=50.0,
            capex=120.0,
            cash_dividends_paid=50.0,
            net_profit_parent=75.0,
            total_debt=320.0,
            short_term_debt=110.0,
            cash_and_equivalents=50.0,
            shares_outstanding=100.0,
        ),
    ]


def test_step0_veto_rejection_blocks_all_tracks() -> None:
    vetoed = FunnelCandidateInput(
        ticker="600999.SH",
        name="FraudCo",
        kill_switch_action="VETO",
        kill_switch_reasons=("audit_qualified_opinion", "pledge_near_liquidation"),
        # Even with stellar Track A, B, and C metrics, L1 VETO must block it
        upside_to_prudent_target=0.80,
        roic_5y_min=0.25,
        rev_cagr_5y=0.20,
        fqe_grade="A",
        owner_earnings_conversion=1.05,
        implied_5y_fcf_cagr=0.05,
        conservative_growth_cap=0.15,
        earnings_gap_score=92.0,
        consensus_revision_3m=0.18,
        peg=0.6,
    )
    clean = FunnelCandidateInput(
        ticker="000333.SZ",
        name="Midea",
        upside_to_prudent_target=0.38,
    )

    result = run_multi_track_funnel([vetoed, clean])

    assert [r["ticker"] for r in result["rejected_veto"]] == ["600999.SH"]
    assert result["rejected_veto"][0]["reasons"] == [
        "audit_qualified_opinion",
        "pledge_near_liquidation",
    ]
    assert [r["ticker"] for r in result["selected"]] == ["000333.SZ"]
    assert result["quota_summary"]["total_rejected_veto"] == 1


def test_peak_earnings_oil_and_aluminum_and_cliffs_blocked_from_track_a() -> None:
    oil_peak = FunnelCandidateInput(
        ticker="600938.SH",
        name="PeakOilCo",
        sector="Energy",
        peak_earnings_flag=True,
        upside_to_prudent_target=0.65,
        dividend_yield=0.085,
        fcf_dividend_coverage=2.10,
    )
    aluminum_peak = FunnelCandidateInput(
        ticker="601600.SH",
        name="PeakAluminumCo",
        sector="Materials",
        peak_earnings_flag=True,
        upside_to_prudent_target=0.55,
    )
    guidance_cliff = FunnelCandidateInput(
        ticker="GUID.US",
        name="GuidanceCliffInc",
        forward_guidance_cliff=True,
        upside_to_prudent_target=0.45,
    )
    pharma_loe = FunnelCandidateInput(
        ticker="PHRM.US",
        name="PatentCliffPharma",
        loe_cliff_warning=True,
        dividend_yield=0.070,
        fcf_dividend_coverage=1.60,
    )
    valid_value = FunnelCandidateInput(
        ticker="VALU.HK",
        name="TrueInflectionCo",
        upside_to_prudent_target=0.35,
    )

    result = run_multi_track_funnel(
        [oil_peak, aluminum_peak, guidance_cliff, pharma_loe, valid_value]
    )

    track_a_tickers = [r["ticker"] for r in result["by_track"][TRACK_DEEP_VALUE_INFLECTION]]
    assert track_a_tickers == ["VALU.HK"]

    blocked = {r["ticker"]: r for r in result["rejected_peak_or_cliff"]}
    assert set(blocked.keys()) == {"600938.SH", "601600.SH", "GUID.US", "PHRM.US"}
    assert blocked["600938.SH"]["triggered_flags"] == ["peak_earnings_flag"]
    assert blocked["600938.SH"]["would_pass_value_or_dividend_leg"] is True
    assert blocked["601600.SH"]["triggered_flags"] == ["peak_earnings_flag"]
    assert blocked["GUID.US"]["triggered_flags"] == ["forward_guidance_cliff"]
    assert blocked["PHRM.US"]["triggered_flags"] == ["loe_cliff_warning"]


def test_track_a_reuses_dividend_quality_engine() -> None:
    healthy_div = FunnelCandidateInput(
        ticker="600900.SH",
        name="HealthyHydroDiv",
        upside_to_prudent_target=0.12,  # Below 30% upside, must qualify via dividend leg
        dividend_yield=0.062,
        capital_flows=_healthy_dividend_flows(),
    )
    trapped_div = FunnelCandidateInput(
        ticker="600888.SH",
        name="DebtFundedDivTrap",
        upside_to_prudent_target=0.10,
        dividend_yield=0.080,
        capital_flows=_financing_trap_dividend_flows(),
    )

    result = run_multi_track_funnel([healthy_div, trapped_div])

    track_a = result["by_track"][TRACK_DEEP_VALUE_INFLECTION]
    assert [r["ticker"] for r in track_a] == ["600900.SH"]
    div_detail = track_a[0]["track_details"][TRACK_DEEP_VALUE_INFLECTION]
    assert div_detail["dividend_leg_passed"] is True
    assert div_detail["fcf_dividend_coverage"] > 1.20
    assert div_detail["dividend_quality"]["consecutive_dividend_years"] == 3
    assert div_detail["dividend_quality"]["alert_codes"] == []

    # Trapped dividend payer must not enter Track A
    assert "600888.SH" not in [r["ticker"] for r in result["selected"]]


def test_quality_compounders_enter_track_b_without_deep_dcf_discount() -> None:
    catl = FunnelCandidateInput(
        ticker="300750.SZ",
        name="CATL",
        sector="Industrials",
        upside_to_prudent_target=0.08,  # Far below +50% deep discount
        roic_5y_min=0.19,
        rev_cagr_5y=0.22,
        fqe_grade="A",
        owner_earnings_conversion=0.95,
        implied_5y_fcf_cagr=0.11,
        conservative_growth_cap=0.15,
    )
    fuyao = FunnelCandidateInput(
        ticker="600660.SH",
        name="Fuyao Glass",
        sector="Auto Components",
        upside_to_prudent_target=0.02,  # Near fair value, no deep discount
        roic_5y_min=0.165,
        rev_cagr_5y=0.125,
        fqe_grade="A",
        owner_earnings_conversion=0.92,
        implied_5y_fcf_cagr=0.09,
        conservative_growth_cap=0.12,
    )
    ice = FunnelCandidateInput(
        ticker="ICE",
        name="Intercontinental Exchange",
        sector="Financials",
        is_financial=True,
        upside_to_prudent_target=None,  # No DCF upside needed for Track B
        roe_5y_min=0.135,  # Financial >= 0.12 ROE floor
        rev_cagr_5y=0.10,
        fqe_grade="B",
        owner_earnings_conversion=0.88,
        implied_5y_fcf_cagr=0.085,
        conservative_growth_cap=0.10,
    )
    overpriced_compounder = FunnelCandidateInput(
        ticker="OVER.US",
        name="TooExpensiveCompounder",
        roic_5y_min=0.22,
        rev_cagr_5y=0.14,
        fqe_grade="A",
        owner_earnings_conversion=0.95,
        implied_5y_fcf_cagr=0.21,  # Exceeds conservative_growth_cap
        conservative_growth_cap=0.14,
    )
    weak_fqe = FunnelCandidateInput(
        ticker="WEAK.SZ",
        name="WeakFQE",
        roic_5y_min=0.18,
        rev_cagr_5y=0.12,
        fqe_grade="C",
        owner_earnings_conversion=0.90,
        implied_5y_fcf_cagr=0.08,
        conservative_growth_cap=0.12,
    )
    missing_implied = FunnelCandidateInput(
        ticker="NOIMP.SZ",
        name="MissingImpliedCagr",
        roic_5y_min=0.18,
        rev_cagr_5y=0.12,
        fqe_grade="A",
        owner_earnings_conversion=0.90,
        implied_5y_fcf_cagr=None,
        conservative_growth_cap=0.12,
    )

    result = run_multi_track_funnel(
        [catl, fuyao, ice, overpriced_compounder, weak_fqe, missing_implied]
    )

    track_b_tickers = {r["ticker"] for r in result["by_track"][TRACK_QUALITY_COMPOUNDER]}
    assert track_b_tickers == {"300750.SZ", "600660.SH", "ICE"}
    assert len(result["by_track"][TRACK_DEEP_VALUE_INFLECTION]) == 0
    assert result["quota_summary"]["total_unqualified"] == 3


def test_track_c_earnings_catalyst_with_fundamental_scorer_integration() -> None:
    events = [
        EarningsEventSnapshot(
            stock_code="688012.SH",
            stock_name="AMEC",
            notice_datetime=datetime(2026, 4, 20, 18, 0, 0),
            t0_trade_date=date(2026, 4, 21),
            report_period="2026Q1",
            forecast_np_mid=65_000.0,
            forecast_np_yoy=0.58,
            forecast_deducted_np_yoy=0.55,
            forecast_deducted_np_mid=60_000.0,
            consensus_np=40_000.0,
            analyst_count=15,
            days_since_consensus_update=10,
            revision_up_diffusion=0.85,
            valuation_percentile=0.25,
            ttm_ocf_to_np=1.15,
            ar_yoy_minus_rev_yoy=-0.03,
            goodwill_to_equity=0.02,
            inventory_days_yoy=-0.04,
        ),
        EarningsEventSnapshot(
            stock_code="002475.SZ",
            stock_name="Luxshare",
            notice_datetime=datetime(2026, 4, 20, 18, 0, 0),
            t0_trade_date=date(2026, 4, 21),
            report_period="2026Q1",
            forecast_np_mid=310_000.0,
            forecast_np_yoy=0.36,
            forecast_deducted_np_yoy=0.35,
            forecast_deducted_np_mid=295_000.0,
            consensus_np=240_000.0,
            analyst_count=20,
            days_since_consensus_update=8,
            revision_up_diffusion=0.75,
            valuation_percentile=0.30,
            ttm_ocf_to_np=1.10,
            ar_yoy_minus_rev_yoy=0.01,
            goodwill_to_equity=0.05,
            inventory_days_yoy=0.02,
        ),
    ]

    scorer = ExpectationGapScorer(mode="fundamental")
    outcome = scorer.evaluate_all(events)
    assert len(outcome.passed) == 2
    assert all(c.details["mode"] == "fundamental" for c in outcome.passed)

    candidates = [
        # Uses earnings_outcome lookup by ticker; reasonable via PEG <= 1.2
        FunnelCandidateInput(
            ticker="688012.SH",
            name="AMEC",
            consensus_revision_3m=0.12,
            peg=0.95,
        ),
        # Uses direct ScoredCandidate attachment; reasonable via upside >= 0.10
        FunnelCandidateInput(
            ticker="002475.SZ",
            name="Luxshare",
            consensus_revision_3m=0.08,
            peg=1.50,
            upside_to_prudent_target=0.16,
            earnings_scored_candidate=next(
                c for c in outcome.passed if c.snapshot.stock_code == "002475.SZ"
            ),
        ),
        # Fails consensus_revision_3m > 0
        FunnelCandidateInput(
            ticker="REV0.SZ",
            name="FlatRevision",
            earnings_gap_score=80.0,
            consensus_revision_3m=0.0,
            peg=0.8,
        ),
        # Fails valuation_reasonable (PEG > 1.2 and upside < 0.10)
        FunnelCandidateInput(
            ticker="EXP0.SZ",
            name="ExpensiveCatalyst",
            earnings_gap_score=85.0,
            consensus_revision_3m=0.15,
            peg=1.8,
            upside_to_prudent_target=0.05,
        ),
    ]

    result = run_multi_track_funnel(candidates, earnings_outcome=outcome)

    track_c = result["by_track"][TRACK_EARNINGS_CATALYST]
    assert {r["ticker"] for r in track_c} == {"688012.SH", "002475.SZ"}
    for row in track_c:
        detail = row["track_details"][TRACK_EARNINGS_CATALYST]
        assert detail["earnings_scorer_mode"] == "fundamental"
        assert detail["earnings_gap_score"] >= 65.0
        assert detail["valuation_reasonable"] is True


def test_multi_track_deduplication_assigns_highest_score_and_records_all_tracks() -> None:
    hybrid = FunnelCandidateInput(
        ticker="HYBR.SZ",
        name="AllRounder",
        upside_to_prudent_target=0.31,  # Track A borderline (~60.8)
        roic_5y_min=0.32,               # Track B very strong (~95+)
        rev_cagr_5y=0.25,
        fqe_grade="A",
        owner_earnings_conversion=1.15,
        implied_5y_fcf_cagr=0.05,
        conservative_growth_cap=0.15,
        earnings_gap_score=70.0,        # Track C moderate (~72)
        consensus_revision_3m=0.05,
        peg=1.1,
    )

    result = run_multi_track_funnel([hybrid])

    assert len(result["selected"]) == 1
    row = result["selected"][0]
    assert row["ticker"] == "HYBR.SZ"
    assert row["primary_track"] == TRACK_QUALITY_COMPOUNDER
    assert set(row["all_qualified_tracks"]) == {
        TRACK_DEEP_VALUE_INFLECTION,
        TRACK_QUALITY_COMPOUNDER,
        TRACK_EARNINGS_CATALYST,
    }
    assert row["all_qualified_tracks"][0] == TRACK_QUALITY_COMPOUNDER
    assert len(result["by_track"][TRACK_QUALITY_COMPOUNDER]) == 1
    assert len(result["by_track"][TRACK_DEEP_VALUE_INFLECTION]) == 0
    assert len(result["by_track"][TRACK_EARNINGS_CATALYST]) == 0


def test_quota_enforcement_and_determinism_and_rfc8259_json() -> None:
    default_quotas = FunnelConfig().compute_track_quotas()
    assert default_quotas == {
        TRACK_DEEP_VALUE_INFLECTION: 11,
        TRACK_QUALITY_COMPOUNDER: 12,
        TRACK_EARNINGS_CATALYST: 7,
    }
    assert sum(default_quotas.values()) == 30

    cfg = FunnelConfig(track_a_ratio=0.35, track_b_ratio=0.40, track_c_ratio=0.25, target_total=10)
    assert cfg.compute_track_quotas() == {
        TRACK_DEEP_VALUE_INFLECTION: 4,
        TRACK_QUALITY_COMPOUNDER: 4,
        TRACK_EARNINGS_CATALYST: 2,
    }

    candidates: list[FunnelCandidateInput] = []
    for idx in range(8):
        candidates.append(
            FunnelCandidateInput(
                ticker=f"A{idx:02d}",
                upside_to_prudent_target=0.32 + idx * 0.05,
            )
        )
        candidates.append(
            FunnelCandidateInput(
                ticker=f"B{idx:02d}",
                roic_5y_min=0.16 + idx * 0.02,
                rev_cagr_5y=0.10 + idx * 0.01,
                fqe_grade="A",
                owner_earnings_conversion=0.90,
                implied_5y_fcf_cagr=0.08,
                conservative_growth_cap=0.14,
            )
        )
        candidates.append(
            FunnelCandidateInput(
                ticker=f"C{idx:02d}",
                earnings_gap_score=68.0 + idx * 3.0,
                consensus_revision_3m=0.04 + idx * 0.01,
                peg=1.0,
            )
        )

    # Also verify non-finite floats never break RFC-8259 serialization
    candidates.append(
        FunnelCandidateInput(
            ticker="NAN01",
            upside_to_prudent_target=float("nan"),
            dividend_yield=float("inf"),
        )
    )

    res_forward = run_multi_track_funnel(candidates, config=cfg)
    res_reversed = run_multi_track_funnel(list(reversed(candidates)), config=cfg)

    assert len(res_forward["by_track"][TRACK_DEEP_VALUE_INFLECTION]) == 4
    assert len(res_forward["by_track"][TRACK_QUALITY_COMPOUNDER]) == 4
    assert len(res_forward["by_track"][TRACK_EARNINGS_CATALYST]) == 2
    assert len(res_forward["selected"]) == 10

    # Top-scoring candidates selected in each track
    assert [r["ticker"] for r in res_forward["by_track"][TRACK_DEEP_VALUE_INFLECTION]] == [
        "A07",
        "A06",
        "A05",
        "A04",
    ]
    assert [r["ticker"] for r in res_forward["by_track"][TRACK_EARNINGS_CATALYST]] == [
        "C07",
        "C06",
    ]

    summary_tracks = res_forward["quota_summary"]["tracks"]
    assert summary_tracks[TRACK_DEEP_VALUE_INFLECTION]["dropped_by_quota"] == 4
    assert summary_tracks[TRACK_QUALITY_COMPOUNDER]["dropped_by_quota"] == 4
    assert summary_tracks[TRACK_EARNINGS_CATALYST]["dropped_by_quota"] == 6

    # Strictly deterministic regardless of input ordering, and RFC-8259 compliant
    json_forward = format_funnel_json(res_forward)
    json_reversed = format_funnel_json(res_reversed)
    assert json_forward == json_reversed
    parsed = json.loads(json_forward)
    assert parsed["quota_summary"]["total_selected"] == 10


def test_config_and_input_validation() -> None:
    with pytest.raises(ValueError, match="target_total"):
        FunnelConfig(target_total=-1)
    with pytest.raises(ValueError, match="ratio"):
        FunnelConfig(track_a_ratio=-0.1)
    with pytest.raises(ValueError, match="Duplicate"):
        run_multi_track_funnel(
            [
                FunnelCandidateInput(ticker="DUP.SZ", upside_to_prudent_target=0.40),
                FunnelCandidateInput(ticker="dup.sz", upside_to_prudent_target=0.45),
            ]
        )
