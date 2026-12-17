"""Unit tests for v3 ledger schema extensions, HK semi-annual derivation, and fiscal quarter alignment."""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import pytest

from equity_valuation_risk.core.ledger import (
    AccountingArchetype,
    CanonicalFinancialLedger,
    FinancialPeriod,
    GovernanceSnapshot,
    MarketDataSnapshot,
    MarketSnapshot,
)
from equity_valuation_risk.core.periods import (
    PeriodObservation,
    align_fiscal_quarter_sequence,
    derive_hk_semiannual_periods,
)


def _obs(
    obs_id: str,
    period_end: str,
    basis: str,
    value: float | None,
    *,
    instrument_id: str = "HK:00700",
    metric: str = "revenue",
    known_at: str = "2026-04-30T23:59:59+08:00",
    revision: int = 1,
    scope: str = "consolidated",
    status: str = "reported",
    unit: str = "HKD",
) -> PeriodObservation:
    return PeriodObservation(
        observation_id=obs_id,
        instrument_id=instrument_id,
        metric=metric,
        scope=scope,
        period_end=period_end,
        basis=basis,
        value=value,
        unit=unit,
        status=status,
        known_at=known_at,
        revision=revision,
    )


def test_ledger_and_periods_are_pure_stdlib() -> None:
    core_dir = Path(__file__).resolve().parents[2] / "src" / "equity_valuation_risk" / "core"
    stdlib_names = sys.stdlib_module_names
    for fname in ("ledger.py", "periods.py"):
        tree = ast.parse((core_dir / fname).read_text(encoding="utf-8"), filename=fname)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top in stdlib_names, f"Non-stdlib import {alias.name} in {fname}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                assert top in stdlib_names, f"Non-stdlib import {node.module} in {fname}"


def test_accounting_archetype_v3_values_and_roundtrip() -> None:
    expected_new = {
        "FINANCIAL_INFRASTRUCTURE",
        "CYCLICAL_COMMODITY",
        "SAAS_CLOUD",
        "HOMEBUILDER",
        "BIOTECH_PRE_REVENUE",
    }
    actual_values = {member.value for member in AccountingArchetype}
    assert expected_new.issubset(actual_values)
    # Existing 5 values preserved
    assert {
        "INDUSTRIAL",
        "FINANCIAL",
        "REAL_ESTATE",
        "CONTRACT_HEAVY",
        "DEFENSE_SEASONAL",
    }.issubset(actual_values)

    for arch_name in expected_new:
        arch = AccountingArchetype(arch_name)
        ledger = CanonicalFinancialLedger(
            instrument_id=f"US:{arch_name}",
            symbol="TEST",
            name="Test Corp",
            market="US",
            as_of="2026-12-16",
            archetype=arch,
        )
        rehydrated = CanonicalFinancialLedger.from_dict(json.loads(json.dumps(ledger.to_dict())))
        assert rehydrated.archetype is arch


def test_financial_period_v3_defaults_coercion_and_roundtrip() -> None:
    # Backward-compatible legacy dict without any v3 keys
    legacy = {
        "report_period": "2024-12-31",
        "published_date": "2025-03-20",
        "known_at": "2025-03-21",
        "revenue": 5000.0,
    }
    p_legacy = FinancialPeriod.from_dict(legacy)
    assert p_legacy.period_type == "FY"
    assert p_legacy.fiscal_year_end_month == 12
    assert p_legacy.gross_profit is None
    assert p_legacy.cost_of_revenue is None
    assert p_legacy.sga_expense is None
    assert p_legacy.rpo_or_crpo is None
    assert p_legacy.operating_profit_after_tax_ins is None
    assert p_legacy.diluted_shares is None
    assert p_legacy.effective_tax_rate is None
    assert p_legacy.overseas_revenue_ratio is None
    assert p_legacy.credit_impairment_loss == 0.0
    assert p_legacy.sbc_expense == 0.0
    assert p_legacy.clearing_client_deposits == 0.0
    assert p_legacy.cash_dividend_paid == 0.0

    # Full v3 populated roundtrip
    p_full = FinancialPeriod(
        report_period="2025-01-26",
        published_date="2025-02-26",
        known_at="2025-02-26",
        revenue=130_497.0,
        period_type="FY",
        fiscal_year_end_month=1,
        gross_profit=97_858.0,
        cost_of_revenue=32_639.0,
        sga_expense=3_491.0,
        credit_impairment_loss=12.5,
        asset_impairment_loss=45.0,
        fx_gain_loss=-8.2,
        sbc_expense=4_737.0,
        share_repurchase_spend=33_706.0,
        cumulative_treasury_stock=45_000.0,
        clearing_client_deposits=1_200.0,
        restricted_cash=350.0,
        non_recourse_abs_debt=500.0,
        notes_payable=210.0,
        accounts_payable=6_310.0,
        cip=1_150.0,
        fixed_assets=6_283.0,
        contract_liabilities=1_890.0,
        rpo_or_crpo=24_500.0,
        minority_equity=120.0,
        minority_profit=18.5,
        operating_profit_after_tax_ins=4_200.0,
        cash_dividend_paid=834.0,
        diluted_shares=24_804.0,
        effective_tax_rate=0.133,
        overseas_revenue_ratio=0.53,
    )
    rehydrated = FinancialPeriod.from_dict(json.loads(json.dumps(p_full.to_dict())))
    assert rehydrated == p_full

    # Coercion edge cases: NaN/inf/bool/bad strings/out-of-range month
    p_coerced = FinancialPeriod(
        report_period="2025-12-31",
        published_date="2026-03-01",
        known_at="2026-03-01",
        period_type="  ",
        fiscal_year_end_month=99,
        gross_profit="nan",  # type: ignore[arg-type]
        cost_of_revenue=True,  # type: ignore[arg-type]
        sga_expense="123.5",  # type: ignore[arg-type]
        sbc_expense="inf",  # type: ignore[arg-type]
        rpo_or_crpo="bad",  # type: ignore[arg-type]
        diluted_shares="420.5",  # type: ignore[arg-type]
        effective_tax_rate=float("inf"),
        overseas_revenue_ratio="0.45",  # type: ignore[arg-type]
    )
    assert p_coerced.period_type == "FY"
    assert p_coerced.fiscal_year_end_month == 12
    assert p_coerced.gross_profit is None
    assert p_coerced.cost_of_revenue is None
    assert p_coerced.sga_expense == pytest.approx(123.5)
    assert p_coerced.sbc_expense == 0.0
    assert p_coerced.rpo_or_crpo is None
    assert p_coerced.diluted_shares == pytest.approx(420.5)
    assert p_coerced.effective_tax_rate is None
    assert p_coerced.overseas_revenue_ratio == pytest.approx(0.45)


def test_governance_snapshot_v3_fields_and_roundtrip() -> None:
    # Legacy dict without v3 fields
    g_legacy = GovernanceSnapshot.from_dict({"pledge_ratio_pct": 12.0, "is_st": False})
    assert g_legacy.cfo_turnover_count_24m == 0
    assert g_legacy.auditor_tier_downgrade is False
    assert g_legacy.related_party_txn_ratio_pct == 0.0
    assert g_legacy.ma_earnout_expiring_window is False
    assert g_legacy.rights_issue_or_consolidation_5y == 0
    assert g_legacy.sfc_high_concentration_flag is False
    assert g_legacy.sec_late_filing_or_icfr_weakness is False
    assert g_legacy.active_short_seller_report_unrebutted is False

    g_full = GovernanceSnapshot(
        cfo_turnover_count_24m=2,
        auditor_tier_downgrade=True,
        related_party_txn_ratio_pct=18.75,
        ma_earnout_expiring_window=True,
        rights_issue_or_consolidation_5y=3,
        sfc_high_concentration_flag=True,
        sec_late_filing_or_icfr_weakness=True,
        active_short_seller_report_unrebutted=True,
    )
    payload = g_full.to_dict()
    assert payload["cfo_turnover_count_24m"] == 2
    assert payload["sfc_high_concentration_flag"] is True
    assert payload["active_short_seller_report_unrebutted"] is True
    rehydrated = GovernanceSnapshot.from_dict(json.loads(json.dumps(payload)))
    assert rehydrated == g_full

    # Coercion checks
    g_coerced = GovernanceSnapshot(
        cfo_turnover_count_24m="3",  # type: ignore[arg-type]
        rights_issue_or_consolidation_5y=True,  # type: ignore[arg-type]
        related_party_txn_ratio_pct="nan",  # type: ignore[arg-type]
    )
    assert g_coerced.cfo_turnover_count_24m == 3
    assert g_coerced.rights_issue_or_consolidation_5y == 0
    assert g_coerced.related_party_txn_ratio_pct == 0.0


def test_market_snapshot_v3_fields_and_alias() -> None:
    assert MarketDataSnapshot is MarketSnapshot

    m_legacy = MarketSnapshot.from_dict(
        {"as_of": "2026-12-16", "price": 100.0, "shares_outstanding": 50.0, "market_cap": 5000.0}
    )
    assert m_legacy.guidance_next_fy_rev_growth is None
    assert m_legacy.guidance_next_fy_eps_growth is None
    assert m_legacy.loe_5y_revenue_at_risk_pct is None
    assert m_legacy.hist_pe_p50 is None
    assert m_legacy.hist_pe_p90 is None
    assert m_legacy.hist_pb_p50 is None
    assert m_legacy.hist_pb_p90 is None
    assert m_legacy.consensus_eps_next_fy is None
    assert m_legacy.consensus_target_price is None

    m_full = MarketDataSnapshot(
        as_of="2026-12-16",
        price=135.0,
        shares_outstanding=24_500.0,
        market_cap=3_307_500.0,
        guidance_next_fy_rev_growth=0.42,
        guidance_next_fy_eps_growth=0.48,
        loe_5y_revenue_at_risk_pct=15.5,
        hist_pe_p50=34.2,
        hist_pe_p90=62.5,
        hist_pb_p50=28.0,
        hist_pb_p90=51.0,
        consensus_eps_next_fy=4.35,
        consensus_target_price=165.0,
    )
    rehydrated = MarketSnapshot.from_dict(json.loads(json.dumps(m_full.to_dict())))
    assert rehydrated == m_full

    m_bad = MarketSnapshot(
        as_of="2026-12-16",
        price=10.0,
        shares_outstanding=100.0,
        market_cap=1000.0,
        guidance_next_fy_rev_growth="inf",  # type: ignore[arg-type]
        hist_pe_p50=False,  # type: ignore[arg-type]
        consensus_target_price="12.5",  # type: ignore[arg-type]
    )
    assert m_bad.guidance_next_fy_rev_growth is None
    assert m_bad.hist_pe_p50 is None
    assert m_bad.consensus_target_price == pytest.approx(12.5)


def test_derive_hk_semiannual_periods_basic_and_pit() -> None:
    observations = [
        _obs("h1-2024", "2024-06-30", "YTD", 320.0, known_at="2024-08-14T16:30:00+08:00"),
        _obs("fy-2024", "2024-12-31", "FY", 660.0, known_at="2025-03-19T16:30:00+08:00"),
        _obs("h1-2025", "2025-06-30", "H1", 355.0, known_at="2025-08-13T16:30:00+08:00"),
        _obs("fy-2025", "2025-12-31", "FY", 730.0, known_at="2026-03-18T16:30:00+08:00"),
        _obs("h1-2026", "2026-06-30", "YTD", 400.0, known_at="2026-08-12T16:30:00+08:00"),
        # Parent scope must remain isolated
        _obs("h1-2024-p", "2024-06-30", "YTD", 9999.0, scope="parent", known_at="2024-08-14T16:30:00+08:00"),
    ]

    # As of 2025-12-01: FY2025 and H1-2026 are not yet known
    res_2025 = [
        o for o in derive_hk_semiannual_periods(observations, decision_at="2025-12-01T00:00:00+08:00")
        if o.scope == "consolidated"
    ]
    assert [(o.period_end, o.basis, o.value) for o in res_2025] == [
        ("2024-06-30", "H1", pytest.approx(320.0)),
        ("2024-12-31", "H2", pytest.approx(340.0)),
        ("2025-06-30", "H1", pytest.approx(355.0)),
    ]
    h2_2024 = res_2025[1]
    assert h2_2024.period_start == "2024-07-01"
    assert h2_2024.derivation_path == "h2_from_fy_minus_h1"
    assert h2_2024.parent_ids == ("h1-2024", "fy-2024")
    assert h2_2024.known_at == "2025-03-19T08:30:00Z"

    # As of 2026-12-16: FY2025 H2 and H1-2026 are visible; H2-2026 is not fabricated
    res_2026 = [
        o for o in derive_hk_semiannual_periods(observations, decision_at="2026-12-16T00:00:00+08:00")
        if o.scope == "consolidated"
    ]
    assert [(o.period_end, o.basis, o.value) for o in res_2026] == [
        ("2024-06-30", "H1", pytest.approx(320.0)),
        ("2024-12-31", "H2", pytest.approx(340.0)),
        ("2025-06-30", "H1", pytest.approx(355.0)),
        ("2025-12-31", "H2", pytest.approx(375.0)),
        ("2026-06-30", "H1", pytest.approx(400.0)),
    ]


def test_derive_hk_semiannual_missing_h1_no_fabrication_and_non_dec_fye() -> None:
    # Missing H1 -> H2 must be not_disclosed, never FY / 2
    fy_only = [
        _obs("fy-2025", "2025-12-31", "FY", 500.0, known_at="2026-03-20T00:00:00Z"),
    ]
    res_missing = derive_hk_semiannual_periods(fy_only, decision_at="2026-04-01T00:00:00Z")
    assert len(res_missing) == 1
    assert res_missing[0].basis == "H2"
    assert res_missing[0].value is None
    assert res_missing[0].status == "not_disclosed"
    assert res_missing[0].derivation_path == "unavailable"

    # Non-Dec HK FYE (March 31, e.g., Alibaba 9988.HK)
    mar_fye = [
        _obs("h1-fy25", "2024-09-30", "YTD", 480.0, instrument_id="HK:09988", known_at="2024-11-15T00:00:00Z"),
        _obs("fy25", "2025-03-31", "FY", 1000.0, instrument_id="HK:09988", known_at="2025-05-15T00:00:00Z"),
    ]
    res_mar = derive_hk_semiannual_periods(mar_fye, decision_at="2025-06-01T00:00:00Z")
    assert [(o.period_start, o.period_end, o.basis, o.value) for o in res_mar] == [
        ("2024-04-01", "2024-09-30", "H1", pytest.approx(480.0)),
        ("2024-10-01", "2025-03-31", "H2", pytest.approx(520.0)),
    ]


def test_align_fiscal_quarter_sequence_nvda_jan_fye_and_spillover() -> None:
    # NVDA: FY ends late January (52/53-week calendar, including early-Feb spillover)
    nvda_obs = [
        _obs("q1-25", "2024-04-28", "SQ", 26.0, instrument_id="US:NVDA", known_at="2024-05-22T21:00:00Z", unit="USD"),
        _obs("q2-25", "2024-07-28", "SQ", 30.0, instrument_id="US:NVDA", known_at="2024-08-28T21:00:00Z", unit="USD"),
        _obs("q3-25", "2024-10-27", "SQ", 35.0, instrument_id="US:NVDA", known_at="2024-11-20T21:00:00Z", unit="USD"),
        _obs("q4-25", "2025-01-26", "SQ", 39.0, instrument_id="US:NVDA", known_at="2025-02-26T21:00:00Z", unit="USD"),
        _obs("q1-26", "2025-04-27", "SQ", 44.0, instrument_id="US:NVDA", known_at="2025-05-28T21:00:00Z", unit="USD"),
        _obs("q2-26", "2025-07-27", "SQ", 48.0, instrument_id="US:NVDA", known_at="2025-08-27T21:00:00Z", unit="USD"),
        _obs("q3-26", "2025-10-26", "SQ", 52.0, instrument_id="US:NVDA", known_at="2025-11-19T21:00:00Z", unit="USD"),
        # 53-week spillover into Feb 1 still maps to FY2026Q4
        _obs("q4-26", "2026-02-01", "SQ", 58.5, instrument_id="US:NVDA", known_at="2026-02-25T21:00:00Z", unit="USD"),
    ]
    seq = align_fiscal_quarter_sequence(
        nvda_obs,
        fiscal_year_end_month=1,
        decision_at="2026-03-01T00:00:00Z",
    )
    assert [row["fiscal_label"] for row in seq] == [
        "FY2025Q1", "FY2025Q2", "FY2025Q3", "FY2025Q4",
        "FY2026Q1", "FY2026Q2", "FY2026Q3", "FY2026Q4",
    ]
    fy26_q4 = seq[-1]
    assert fy26_q4["yoy_prior_period_end"] == "2025-01-26"
    assert fy26_q4["yoy_growth"] == pytest.approx((58.5 - 39.0) / 39.0)
    assert fy26_q4["qoq_prior_period_end"] == "2025-10-26"
    assert fy26_q4["qoq_growth"] == pytest.approx((58.5 - 52.0) / 52.0)


def test_align_fiscal_quarter_sequence_adbe_nov_and_aapl_sep_fye() -> None:
    # ADBE: November FYE
    adbe_obs = [
        _obs("adbe-q4-24", "2024-11-29", "SQ", 5.6, instrument_id="US:ADBE", known_at="2024-12-12T00:00:00Z", unit="USD"),
        _obs("adbe-q1-25", "2025-02-28", "SQ", 5.7, instrument_id="US:ADBE", known_at="2025-03-13T00:00:00Z", unit="USD"),
        _obs("adbe-q2-25", "2025-05-30", "SQ", 5.9, instrument_id="US:ADBE", known_at="2025-06-13T00:00:00Z", unit="USD"),
        _obs("adbe-q3-25", "2025-08-29", "SQ", 6.0, instrument_id="US:ADBE", known_at="2025-09-12T00:00:00Z", unit="USD"),
        # Q4 derived from FY - (Q1+Q2+Q3) = 24.0 - 17.6 = 6.4
        _obs("adbe-fy-25", "2025-11-28", "FY", 24.0, instrument_id="US:ADBE", known_at="2025-12-11T00:00:00Z", unit="USD"),
    ]
    adbe_seq = align_fiscal_quarter_sequence(
        adbe_obs,
        fiscal_year_end_month=11,
        decision_at="2025-12-20T00:00:00Z",
    )
    assert [row["fiscal_label"] for row in adbe_seq] == [
        "FY2024Q4", "FY2025Q1", "FY2025Q2", "FY2025Q3", "FY2025Q4",
    ]
    assert adbe_seq[-1]["value"] == pytest.approx(6.4)
    assert adbe_seq[-1]["observation"].derivation_path == "q4_from_fy_minus_3sq"
    assert adbe_seq[-1]["yoy_prior_period_end"] == "2024-11-29"
    assert adbe_seq[-1]["yoy_growth"] == pytest.approx((6.4 - 5.6) / 5.6)

    # AAPL / DHI: September FYE — December quarter is FY(Y+1)Q1, not Q4!
    aapl_obs = [
        _obs("aapl-q1-24", "2023-12-30", "SQ", 119.6, instrument_id="US:AAPL", known_at="2024-02-02T00:00:00Z", unit="USD"),
        _obs("aapl-q1-25", "2024-12-28", "SQ", 124.3, instrument_id="US:AAPL", known_at="2025-01-31T00:00:00Z", unit="USD"),
        # Future observation after decision_at must be excluded
        _obs("aapl-q2-25", "2025-03-29", "SQ", 95.4, instrument_id="US:AAPL", known_at="2025-05-02T00:00:00Z", unit="USD"),
    ]
    aapl_seq = align_fiscal_quarter_sequence(
        aapl_obs,
        fiscal_year_end_month=9,
        decision_at="2025-04-01T00:00:00Z",
    )
    assert [(r["fiscal_year"], r["fiscal_quarter"], r["fiscal_label"]) for r in aapl_seq] == [
        (2024, 1, "FY2024Q1"),
        (2025, 1, "FY2025Q1"),
    ]
    assert aapl_seq[1]["yoy_prior_period_end"] == "2023-12-30"
    assert aapl_seq[1]["yoy_growth"] == pytest.approx((124.3 - 119.6) / 119.6)


def test_align_fiscal_quarter_sequence_validation_and_ytd_derivation() -> None:
    with pytest.raises(ValueError, match="fiscal_year_end_month"):
        align_fiscal_quarter_sequence([], fiscal_year_end_month=0, decision_at="2026-01-01T00:00:00Z")
    with pytest.raises(ValueError, match="fiscal_year_end_month"):
        align_fiscal_quarter_sequence([], fiscal_year_end_month=13, decision_at="2026-01-01T00:00:00Z")
    with pytest.raises(ValueError, match="fiscal_year_end_month"):
        align_fiscal_quarter_sequence([], fiscal_year_end_month=True, decision_at="2026-01-01T00:00:00Z")  # type: ignore[arg-type]

    # YTD-only input for Sep FYE (DHI)
    dhi_ytd = [
        _obs("dhi-q1", "2024-12-31", "YTD", 8.0, instrument_id="US:DHI", known_at="2025-01-25T00:00:00Z", unit="USD"),
        _obs("dhi-q2", "2025-03-31", "YTD", 17.5, instrument_id="US:DHI", known_at="2025-04-25T00:00:00Z", unit="USD"),
        _obs("dhi-q3", "2025-06-30", "YTD", 27.0, instrument_id="US:DHI", known_at="2025-07-25T00:00:00Z", unit="USD"),
        _obs("dhi-fy", "2025-09-30", "FY", 38.0, instrument_id="US:DHI", known_at="2025-11-15T00:00:00Z", unit="USD"),
    ]
    dhi_seq = align_fiscal_quarter_sequence(
        dhi_ytd,
        fiscal_year_end_month=9,
        decision_at="2025-12-01T00:00:00Z",
    )
    assert [(r["fiscal_label"], r["value"]) for r in dhi_seq] == [
        ("FY2025Q1", pytest.approx(8.0)),
        ("FY2025Q2", pytest.approx(9.5)),
        ("FY2025Q3", pytest.approx(9.5)),
        ("FY2025Q4", pytest.approx(11.0)),
    ]
