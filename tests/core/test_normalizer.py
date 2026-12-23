from __future__ import annotations

import ast
from pathlib import Path

import pytest

from equity_valuation_risk.core.ledger import (
    AccountingArchetype,
    CanonicalFinancialLedger,
    FinancialPeriod,
)
from equity_valuation_risk.core.normalizer import normalize_ledger


def _make_period(
    report_period: str = "2024-12-31",
    published_date: str = "2025-04-20",
    known_at: str = "2025-04-20",
    **kwargs,
) -> FinancialPeriod:
    defaults = {
        "revenue": 1000.0,
        "operating_profit": 200.0,
        "net_profit_parent": 150.0,
        "deducted_net_profit": 140.0,
        "ocf": 180.0,
        "capex": 100.0,
        "da": 60.0,
        "monetary_funds": 500.0,
        "cash_and_equivalents_end": 500.0,
        "interest_income": 10.0,
        "interest_expense": 10.0,
        "short_term_debt": 50.0,
        "noncurrent_liab_1y": 20.0,
        "long_term_debt": 100.0,
        "bonds_payable": 30.0,
        "lease_liabilities": 25.0,
        "perpetual_bonds": 15.0,
        "accounts_receivable": 150.0,
        "contract_assets": 20.0,
        "other_receivables": 10.0,
        "prepayments": 15.0,
        "inventory": 100.0,
        "goodwill": 80.0,
        "total_assets": 2000.0,
        "total_liabilities": 800.0,
        "parent_equity": 1200.0,
        "capitalized_rd": 10.0,
        "total_rd": 100.0,
        "fair_value_change_gain": 0.0,
        "non_recurring_gain": 0.0,
    }
    defaults.update(kwargs)
    return FinancialPeriod(
        report_period=report_period,
        published_date=published_date,
        known_at=known_at,
        **defaults,
    )


def _make_ledger(
    periods: list[FinancialPeriod],
    archetype: AccountingArchetype = AccountingArchetype.INDUSTRIAL,
    as_of: str = "2025-05-01",
) -> CanonicalFinancialLedger:
    return CanonicalFinancialLedger(
        instrument_id="CN:600000",
        symbol="600000.SH",
        name="Test Industrial Co.",
        as_of=as_of,
        archetype=archetype,
        periods=periods,
    )


def _assert_audit_trail_invariants(adjustments) -> dict[str, object]:
    slots = [a.slot for a in adjustments]
    assert len(slots) == len(set(slots)), f"Duplicate audit slots detected: {slots}"
    for entry in adjustments:
        assert entry.slot
        assert entry.line_item
        assert entry.source
        assert entry.rationale
        assert entry.raw_value + entry.adjustment_amount == pytest.approx(
            entry.clean_value, abs=1e-6
        )
    return {a.slot: a for a in adjustments}


def test_zero_pollution_imports():
    """core/normalizer/ must only import Python stdlib and core.ledger / core.verdict."""
    normalizer_dir = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "equity_valuation_risk"
        / "core"
        / "normalizer"
    )
    forbidden = {
        "matplotlib",
        "mcp",
        "requests",
        "akshare",
        "agent_bridge",
        "presentation",
        "providers",
        "numpy",
        "pandas",
    }
    for py_file in normalizer_dir.glob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top not in forbidden, f"Forbidden import {alias.name} in {py_file.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                parts = set(node.module.split("."))
                assert not (parts & forbidden), f"Forbidden import {node.module} in {py_file.name}"


def test_financial_archetype_skipped_with_tangible_equity():
    """FINANCIAL archetype returns archetype_supported=False and populates clean_tangible_equity."""
    period = _make_period(parent_equity=5000.0, goodwill=350.0)
    ledger = _make_ledger([period], archetype=AccountingArchetype.FINANCIAL)

    result = normalize_ledger(ledger, decision_at="2025-05-01")

    assert result.archetype_supported is False
    assert (
        "Financial institution archetype: industrial net-debt/FCF normalization skipped"
        in result.notes
    )
    assert result.clean_tangible_equity == pytest.approx(4650.0)
    assert result.clean_unrestricted_cash == 0.0
    assert result.clean_debt == 0.0
    assert result.clean_net_debt == 0.0
    assert result.clean_nopat == 0.0
    assert result.clean_fcf == 0.0
    _assert_audit_trail_invariants(result.adjustments)


def test_time_deposit_cash_cow_not_over_penalized():
    """White sample with healthy implied yield (>=1.5%) and low ST debt retains full monetary_funds."""
    p1 = _make_period(
        report_period="2023-12-31",
        published_date="2024-04-20",
        known_at="2024-04-20",
        monetary_funds=1000.0,
        cash_and_equivalents_end=400.0,
        interest_income=22.0,
        short_term_debt=20.0,
        noncurrent_liab_1y=10.0,
    )
    p2 = _make_period(
        report_period="2024-12-31",
        published_date="2025-04-20",
        known_at="2025-04-20",
        monetary_funds=1200.0,
        cash_and_equivalents_end=450.0,  # >3m time deposits excluded from cash equivalents
        interest_income=24.2,  # 24.2 / 1100 = 2.2% >= 1.5%
        short_term_debt=30.0,
        noncurrent_liab_1y=10.0,  # ST debt / cash = 40 / 1200 = 3.3% < 20%
    )
    ledger = _make_ledger([p1, p2])

    result = normalize_ledger(ledger, decision_at="2025-05-01")

    assert result.archetype_supported is True
    assert result.clean_unrestricted_cash == pytest.approx(1200.0)
    by_slot = _assert_audit_trail_invariants(result.adjustments)
    cash_adj = by_slot["cash_restriction"]
    assert cash_adj.adjustment_amount == pytest.approx(0.0)
    assert cash_adj.overridden_heuristic is False
    assert cash_adj.source == "heuristic"


def test_cash_debt_paradox_heuristic_and_override_not_stack():
    """Cash-debt paradox caps cash at cash_and_equivalents_end; official filing overrides without stacking."""
    p1 = _make_period(
        report_period="2023-12-31",
        published_date="2024-04-20",
        known_at="2024-04-20",
        monetary_funds=1000.0,
        cash_and_equivalents_end=300.0,
        interest_income=4.0,
        short_term_debt=500.0,
        noncurrent_liab_1y=100.0,
    )
    p2 = _make_period(
        report_period="2024-12-31",
        published_date="2025-04-20",
        known_at="2025-04-20",
        monetary_funds=1000.0,
        cash_and_equivalents_end=350.0,
        interest_income=5.0,  # 0.5% < 1.2%
        short_term_debt=550.0,
        noncurrent_liab_1y=150.0,  # ST debt = 700 (70% of cash)
    )
    ledger = _make_ledger([p1, p2])

    # 1. Pure heuristic (no qualitative facts)
    res_heuristic = normalize_ledger(ledger, decision_at="2025-05-01")
    assert res_heuristic.clean_unrestricted_cash == pytest.approx(350.0)
    by_slot_h = _assert_audit_trail_invariants(res_heuristic.adjustments)
    assert by_slot_h["cash_restriction"].adjustment_amount == pytest.approx(-650.0)
    assert by_slot_h["cash_restriction"].overridden_heuristic is False

    # 2. Official footnote pledged deposit -> OVERRIDE-NOT-STACK (deducts 500, NOT 650+500)
    qual_facts = {
        "facts": [
            {
                "type": "related_party_pledged_deposit",
                "source_type": "official_filing",
                "amount": 500.0,
                "known_at": "2025-04-25",
                "rationale": "2024 Annual Report Note 7.1: 500M deposit pledged for controlling shareholder.",
            }
        ]
    }
    res_override = normalize_ledger(
        ledger, qualitative_facts=qual_facts, decision_at="2025-05-01"
    )
    assert res_override.clean_unrestricted_cash == pytest.approx(500.0)
    cash_entries = [a for a in res_override.adjustments if a.slot == "cash_restriction"]
    assert len(cash_entries) == 1
    assert cash_entries[0].adjustment_amount == pytest.approx(-500.0)
    assert cash_entries[0].overridden_heuristic is True
    assert cash_entries[0].source == "official_filing"
    _assert_audit_trail_invariants(res_override.adjustments)

    # 3. PIT guard: official fact with known_at > decision_at must be ignored
    res_pit = normalize_ledger(
        ledger, qualitative_facts=qual_facts, decision_at="2025-04-22"
    )
    assert res_pit.clean_unrestricted_cash == pytest.approx(350.0)
    by_slot_pit = _assert_audit_trail_invariants(res_pit.adjustments)
    assert by_slot_pit["cash_restriction"].overridden_heuristic is False

    # 4. Non-official rumor must NOT override heuristic
    rumor_facts = {
        "facts": [
            {
                "type": "related_party_pledged_deposit",
                "source_type": "media_rumor",
                "amount": 100.0,
                "known_at": "2025-04-25",
            }
        ]
    }
    res_rumor = normalize_ledger(
        ledger, qualitative_facts=rumor_facts, decision_at="2025-05-01"
    )
    assert res_rumor.clean_unrestricted_cash == pytest.approx(350.0)
    by_slot_r = _assert_audit_trail_invariants(res_rumor.adjustments)
    assert by_slot_r["cash_restriction"].overridden_heuristic is False


def test_clean_debt_and_off_balance_guarantees():
    """Clean Debt includes leases, perpetual bonds, and only PIT-eligible official off-balance debt."""
    p = _make_period(
        monetary_funds=400.0,
        cash_and_equivalents_end=400.0,
        interest_income=8.0,  # 2.0% yield
        short_term_debt=100.0,
        noncurrent_liab_1y=50.0,
        long_term_debt=200.0,
        bonds_payable=80.0,
        lease_liabilities=40.0,
        perpetual_bonds=60.0,
    )
    ledger = _make_ledger([p])
    qual_facts = {
        "facts": [
            {
                "type": "overdue_guarantee",
                "source": "official_filing",
                "amount": 120.0,
                "known_at": "2025-04-25",
                "rationale": "Overdue external guarantee disclosed in announcement.",
            },
            {
                "type": "off_balance_debt",
                "source": "official_filing",
                "amount": 30.0,
                "known_at": "2025-06-01",  # Future -> must be excluded
            },
            {
                "type": "off_balance_debt",
                "source": "forum_post",  # Non-official -> must be excluded
                "amount": 999.0,
                "known_at": "2025-04-10",
            },
        ]
    }

    result = normalize_ledger(
        ledger, qualitative_facts=qual_facts, decision_at="2025-05-01"
    )

    # 100 + 50 + 200 + 80 + 40 + 60 + 120 = 650
    assert result.clean_debt == pytest.approx(650.0)
    assert result.clean_net_debt == pytest.approx(650.0 - 400.0)
    by_slot = _assert_audit_trail_invariants(result.adjustments)
    assert by_slot["debt_lease_liabilities"].adjustment_amount == pytest.approx(40.0)
    assert by_slot["debt_perpetual_bonds"].adjustment_amount == pytest.approx(60.0)
    assert by_slot["debt_off_balance_guarantees"].adjustment_amount == pytest.approx(120.0)
    assert by_slot["debt_off_balance_guarantees"].source == "official_filing"


def test_nopat_fcf_roic_and_all_operating_adjustments():
    """Verify multi-period operating profit stripping, maintenance capex, WC drain, tangible equity, and ROIC."""
    p1 = _make_period(
        report_period="2022-12-31",
        published_date="2023-04-20",
        known_at="2023-04-20",
        revenue=1000.0,
        operating_profit=300.0,
        fair_value_change_gain=20.0,
        non_recurring_gain=10.0,
        capitalized_rd=35.0,  # total_rd=100, median_ratio=0.15 -> excess=20
        total_rd=100.0,
        capex=120.0,
        da=70.0,
        accounts_receivable=200.0,
        contract_assets=0.0,
        inventory=100.0,
        prepayments=0.0,
    )
    p2 = _make_period(
        report_period="2023-12-31",
        published_date="2024-04-20",
        known_at="2024-04-20",
        revenue=1000.0,  # 0% rev growth
        operating_profit=300.0,
        fair_value_change_gain=-10.0,  # Negative FV loss not added back
        non_recurring_gain=20.0,
        capitalized_rd=10.0,  # Below 15% cap -> excess=0
        total_rd=100.0,
        capex=100.0,
        da=80.0,
        # AR grows from 200 to 400 (100% growth vs 0% rev growth; AR/Rev = 40% > 35%)
        # expected_ar = 200, excess_ar = 200, shortfall = 200 * 0.25 = 50
        accounts_receivable=400.0,
        contract_assets=0.0,
        inventory=100.0,
        prepayments=0.0,
        monetary_funds=500.0,
        cash_and_equivalents_end=500.0,
        interest_income=10.0,
        short_term_debt=50.0,
        noncurrent_liab_1y=0.0,
        long_term_debt=150.0,
        bonds_payable=0.0,
        lease_liabilities=0.0,
        perpetual_bonds=0.0,
        parent_equity=1000.0,
        goodwill=100.0,
    )
    # Future period that must be excluded by PIT
    p_future = _make_period(
        report_period="2024-12-31",
        published_date="2025-04-20",
        known_at="2025-04-20",
        revenue=5000.0,
        operating_profit=2000.0,
    )
    ledger = _make_ledger([p1, p2, p_future], as_of="2024-05-01")

    result = normalize_ledger(
        ledger,
        decision_at="2024-05-01",
        industry_rd_cap_median_ratio=0.15,
        tax_rate=0.25,
    )

    by_slot = _assert_audit_trail_invariants(result.adjustments)

    # Averages across p1 and p2 (p_future excluded):
    # raw_op_avg = 300.0
    # fv_strip_avg = (20 + 0) / 2 = 10.0
    # nr_strip_avg = (10 + 20) / 2 = 15.0
    # excess_rd_avg = (20 + 0) / 2 = 10.0
    # ar_shortfall_avg = (0 + 50) / 2 = 25.0
    # clean_op = 300 - 10 - 15 - 10 - 25 = 240.0
    # clean_nopat = 240 * 0.75 = 180.0
    assert by_slot["op_fair_value_strip"].adjustment_amount == pytest.approx(-10.0)
    assert by_slot["op_non_recurring_strip"].adjustment_amount == pytest.approx(-15.0)
    assert by_slot["op_excess_rd_cap"].adjustment_amount == pytest.approx(-10.0)
    assert by_slot["op_ar_bad_debt_proxy"].adjustment_amount == pytest.approx(-25.0)
    assert result.clean_nopat == pytest.approx(180.0)

    # Maintenance capex: median_capex = 110.0, da_norm = 75.0
    # min(110, max(75, 110 * 0.7 = 77)) = 77.0
    assert result.maintenance_capex == pytest.approx(77.0)

    # Working capital drain: wc(p1)=300, wc(p2)=500 -> delta=200
    # clean_fcf = 180 + 75 - 77 - 200 = -22.0
    assert by_slot["working_capital_drain"].adjustment_amount == pytest.approx(-200.0)
    assert result.clean_fcf == pytest.approx(-22.0)

    # Tangible equity: 1000 - 100 (goodwill) - 50 (latest AR shortfall) = 850.0
    assert result.clean_tangible_equity == pytest.approx(850.0)

    # Clean cash = 500, Clean debt = 200 -> Clean Net Debt = -300
    # Clean Invested Capital = max(1.0, 850 + (-300)) = 550.0
    assert result.clean_net_debt == pytest.approx(-300.0)
    assert result.clean_invested_capital == pytest.approx(550.0)
    assert result.clean_roic == pytest.approx(180.0 / 550.0)


def test_missing_capex_defaults_to_da_and_negative_invested_capital_suppresses_roic():
    """Missing capex falls back to D&A, and negative invested capital suppresses Clean ROIC."""
    p = _make_period(
        capex=0.0,
        da=45.0,
        monetary_funds=1000.0,
        cash_and_equivalents_end=1000.0,
        interest_income=20.0,
        short_term_debt=0.0,
        noncurrent_liab_1y=0.0,
        long_term_debt=0.0,
        bonds_payable=0.0,
        lease_liabilities=0.0,
        perpetual_bonds=0.0,
        parent_equity=500.0,
        goodwill=100.0,  # tangible equity = 400, net debt = -1000 -> raw IC = -600 -> ROIC suppressed
    )
    ledger = _make_ledger([p])

    result = normalize_ledger(ledger, decision_at="2025-05-01")

    assert result.maintenance_capex == pytest.approx(45.0)
    assert result.clean_invested_capital == pytest.approx(-600.0)
    assert result.clean_roic is None
    assert result.clean_roic_status == "negative_or_near_zero_invested_capital"
    assert any("Clean ROIC suppressed" in note for note in result.notes)
    _assert_audit_trail_invariants(result.adjustments)


def test_near_zero_positive_invested_capital_suppresses_clean_roic_overflow():
    """Near-zero positive invested capital (< 2% of |tangible equity|) suppresses Clean ROIC overflow."""
    from equity_valuation_risk.core.verdict import NormalizedFinancials

    p = _make_period(
        operating_profit=160_000_000.0,
        net_profit_parent=125_707_584.88,
        deducted_net_profit=125_707_584.88,
        monetary_funds=1_899_999_999.0,
        cash_and_equivalents_end=1_899_999_999.0,
        interest_income=38_000_000.0,
        short_term_debt=0.0,
        noncurrent_liab_1y=0.0,
        long_term_debt=0.0,
        bonds_payable=0.0,
        lease_liabilities=0.0,
        perpetual_bonds=0.0,
        parent_equity=1_900_000_000.0,
        goodwill=0.0,  # raw IC = 1.0 (< 2% of 1.9B) -> must NOT yield ~12,570,758,488% ROIC
    )
    ledger = _make_ledger([p])

    result = normalize_ledger(ledger, decision_at="2025-05-01")

    assert result.clean_invested_capital == pytest.approx(1.0)
    assert result.clean_roic is None
    assert result.clean_roic_status == "negative_or_near_zero_invested_capital"
    assert any("Clean ROIC suppressed" in note for note in result.notes)
    roundtrip = NormalizedFinancials.from_dict(result.to_dict())
    assert roundtrip.clean_roic is None
    assert roundtrip.clean_roic_status == "negative_or_near_zero_invested_capital"
    _assert_audit_trail_invariants(result.adjustments)


def test_empty_pit_periods_handled_gracefully():
    """When no PIT periods are eligible as of decision_at, returns zeroed financials with a note."""
    p = _make_period(known_at="2025-04-20")
    ledger = _make_ledger([p], as_of="2024-01-01")

    result = normalize_ledger(ledger, decision_at="2024-01-01")

    assert result.archetype_supported is True
    assert result.clean_nopat == 0.0
    assert result.clean_fcf == 0.0
    assert result.adjustments == []
    assert result.notes


def test_anomalous_low_cash_yield_warning_below_0_8_pct():
    """Annualized cash yield < 0.8% emits an explicit governance/finance-company cash hoarding warning."""
    low_yield_period = _make_period(
        monetary_funds=8473.0,
        cash_and_equivalents_end=8473.0,
        interest_income=2.71,  # ~0.03% implied yield (e.g. group finance-company deposit)
        short_term_debt=100.0,
        noncurrent_liab_1y=0.0,
    )
    res_low = normalize_ledger(_make_ledger([low_yield_period]), decision_at="2025-05-01")
    assert any("Anomalous low cash yield" in n and "< 0.80%" in n for n in res_low.notes)
    cash_entry = next(a for a in res_low.adjustments if a.slot == "cash_restriction")
    assert "Anomalously low implied cash yield" in cash_entry.rationale

    healthy_period = _make_period(
        monetary_funds=500.0,
        cash_and_equivalents_end=500.0,
        interest_income=10.0,  # 2.0% implied yield
        short_term_debt=50.0,
        noncurrent_liab_1y=20.0,
    )
    res_ok = normalize_ledger(_make_ledger([healthy_period]), decision_at="2025-05-01")
    assert not any("Anomalous low cash yield" in n for n in res_ok.notes)


def test_interim_interest_income_omitted_falls_back_to_latest_annual_yield():
    """Interim period with omitted interest_income (0.0) falls back to latest annual yield."""
    fy24 = _make_period(
        report_period="2024-12-31",
        published_date="2025-03-31",
        known_at="2025-03-31",
        monetary_funds=39.42,
        cash_and_equivalents_end=38.55,
        interest_income=1.585,
        short_term_debt=15.21,
        noncurrent_liab_1y=0.0,
    )
    fy25 = _make_period(
        report_period="2025-12-31",
        published_date="2026-03-31",
        known_at="2026-03-31",
        monetary_funds=41.62,
        cash_and_equivalents_end=36.47,
        interest_income=1.665,
        short_term_debt=27.78,
        noncurrent_liab_1y=0.0,
    )
    q3_26 = _make_period(
        report_period="2026-09-30",
        published_date="2026-10-28",
        known_at="2026-10-28",
        monetary_funds=37.91,
        cash_and_equivalents_end=33.75,
        interest_income=0.0,  # Omitted on Q3 income statement face (e.g. Yangjie Tech 300373.SZ)
        short_term_debt=23.82,
        noncurrent_liab_1y=0.0,
    )
    res = normalize_ledger(_make_ledger([fy24, fy25, q3_26], as_of="2026-12-23"), decision_at="2026-12-23")
    assert any("interim_interest_income_omitted" in n and "2025-12-31" in n for n in res.notes)
    assert not any("Anomalous low cash yield" in n for n in res.notes)
    # Healthy annual yield (~4.11% >= 1.5%) retains full monetary_funds without false cash-debt paradox haircut
    assert res.clean_unrestricted_cash == pytest.approx(37.91)
