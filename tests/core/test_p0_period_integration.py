"""P0 Tasks 04-05 regression tests: period window separation, TTM, missing price, and report disclosure."""

from __future__ import annotations

import pytest

from equity_valuation_risk.core.ledger import (
    CanonicalFinancialLedger,
    FinancialPeriod,
    GovernanceSnapshot,
    MarketSnapshot,
)
from equity_valuation_risk.core.pipeline import evaluate_ledger
from equity_valuation_risk.core.verdict import FundamentalVerdict
from equity_valuation_risk.presentation.markdown_report import render_verdict_markdown


def _make_period(
    report_period: str,
    known_at: str,
    operating_profit: float,
    revenue: float = 500.0,
) -> FinancialPeriod:
    return FinancialPeriod(
        report_period=report_period,
        published_date=known_at[:10],
        known_at=known_at,
        revenue=revenue,
        operating_profit=operating_profit,
        net_profit_parent=operating_profit * 0.75,
        deducted_net_profit=operating_profit * 0.75,
        ocf=operating_profit * 0.80,
        capex=10.0,
        da=10.0,
        monetary_funds=100.0,
        cash_and_equivalents_end=100.0,
        interest_income=2.0,
        short_term_debt=0.0,
        noncurrent_liab_1y=0.0,
        long_term_debt=0.0,
        bonds_payable=0.0,
        lease_liabilities=0.0,
        perpetual_bonds=0.0,
        accounts_receivable=20.0,
        inventory=20.0,
        goodwill=0.0,
        total_assets=400.0,
        total_liabilities=100.0,
        parent_equity=300.0,
    )


def _make_ledger(
    periods: list[FinancialPeriod],
    *,
    price: float = 10.0,
    shares: float = 100.0,
    market_cap: float | None = None,
    rf_10y: float = 0.022,
    as_of: str = "2025-05-01",
) -> CanonicalFinancialLedger:
    mcap = (price * shares) if market_cap is None else market_cap
    return CanonicalFinancialLedger(
        instrument_id="CN:600001",
        symbol="600001.SH",
        name="Demo Mfg",
        as_of=as_of,
        periods=periods,
        market_data=MarketSnapshot(
            as_of=as_of,
            price=price,
            shares_outstanding=shares,
            market_cap=mcap,
            risk_free_rate_10y=rf_10y,
        ),
        governance=GovernanceSnapshot(),
    )


def test_design_doc_section_9_1_fy_vs_four_ytd_epv_equivalence() -> None:
    """Design doc §9.1: FY=100 vs 4 YTD [25, 50, 75, 100] must yield identical NOPAT and EPV."""
    fy_only = _make_ledger(
        [_make_period("2024FY", "2025-04-20", operating_profit=100.0)],
        rf_10y=0.022,
        shares=100.0,
    )
    # Zero net debt: set monetary_funds=0 so clean_net_debt == 0 exactly matching §9.1
    fy_only.periods[0].monetary_funds = 0.0
    fy_only.periods[0].cash_and_equivalents_end = 0.0

    four_ytd = _make_ledger(
        [
            _make_period("2024Q1", "2024-04-25", operating_profit=25.0),
            _make_period("2024H1", "2024-08-25", operating_profit=50.0),
            _make_period("2024Q3", "2024-10-25", operating_profit=75.0),
            _make_period("2024FY", "2025-04-20", operating_profit=100.0),
        ],
        rf_10y=0.022,
        shares=100.0,
    )
    for p in four_ytd.periods:
        p.monetary_funds = 0.0
        p.cash_and_equivalents_end = 0.0

    v_fy = evaluate_ledger(fy_only, decision_at="2025-05-01")
    v_ytd = evaluate_ledger(four_ytd, decision_at="2025-05-01")

    expected_nopat = 75.0
    expected_epv = 75.0 / 0.087 / 100.0

    assert v_fy.normalized.clean_nopat == pytest.approx(expected_nopat, rel=1e-12)
    assert v_ytd.normalized.clean_nopat == pytest.approx(expected_nopat, rel=1e-12)
    assert v_fy.expectations.clean_epv_per_share == pytest.approx(expected_epv, rel=1e-12)
    assert v_ytd.expectations.clean_epv_per_share == pytest.approx(expected_epv, rel=1e-12)

    win = v_ytd.normalized.normalization_window
    assert win["fy_periods"] == ["2024FY"]
    assert win["excluded_interim_periods"] == ["2024Q1", "2024H1", "2024Q3"]
    assert win["balance_sheet_period"] == "2024FY"


def test_ttm_derived_separately_without_polluting_fy_window() -> None:
    """Design doc §9.2: prior FY=100, prior H1=40, current H1=55 -> FY avg=100, TTM=115."""
    ledger = _make_ledger(
        [
            _make_period("2024H1", "2024-08-25", operating_profit=40.0),
            _make_period("2024FY", "2025-04-20", operating_profit=100.0),
            _make_period("2025H1", "2025-08-25", operating_profit=55.0),
        ],
        as_of="2025-09-01",
    )
    verdict = evaluate_ledger(ledger, decision_at="2025-09-01")
    win = verdict.normalized.normalization_window

    assert verdict.normalized.clean_nopat == pytest.approx(75.0, rel=1e-12)
    assert win["fy_periods"] == ["2024FY"]
    assert win["balance_sheet_period"] == "2025H1"
    assert win["latest_ttm_operating_profit"] == pytest.approx(115.0, rel=1e-12)
    assert win["latest_ttm_period_end"] == "2025-06-30"


def test_missing_price_preserves_intrinsic_epv_and_discloses_blocked_metrics() -> None:
    """Design doc §9.2: missing price still computes normalizer, Asset Floor, and EPV."""
    ledger = _make_ledger(
        [_make_period("2024FY", "2025-04-20", operating_profit=100.0)],
        price=0.0,
        market_cap=0.0,
        shares=100.0,
    )
    verdict = evaluate_ledger(ledger, decision_at="2025-05-01")

    assert verdict.normalized.clean_nopat == pytest.approx(75.0, rel=1e-12)
    assert verdict.expectations.clean_epv_per_share is not None
    assert verdict.expectations.clean_asset_floor_per_share is not None
    assert verdict.expectations.implied_5y_fcf_cagr is None
    assert verdict.expectations.margin_of_safety_pct is None
    assert verdict.expectations.regime_label == "PRICE_MISSING"
    assert "implied_5y_fcf_cagr" in verdict.expectations.blocked_metrics
    assert "margin_of_safety_pct" in verdict.expectations.blocked_metrics

    md = render_verdict_markdown(verdict)
    assert "## Period Window & Data Quality" in md
    assert "2024FY" in md
    assert "implied_5y_fcf_cagr" in md


def test_legacy_verdict_dict_roundtrip_without_new_optional_fields() -> None:
    """Old FundamentalVerdict JSON payloads without normalization_window/blocked_metrics stay compatible."""
    ledger = _make_ledger([_make_period("2024FY", "2025-04-20", operating_profit=100.0)])
    verdict = evaluate_ledger(ledger, decision_at="2025-05-01")
    legacy_dict = verdict.to_dict()
    legacy_dict["normalized"].pop("normalization_window", None)
    legacy_dict["expectations"].pop("blocked_metrics", None)

    restored = FundamentalVerdict.from_dict(legacy_dict)
    assert restored.normalized.normalization_window == {}
    assert restored.expectations.blocked_metrics == []
