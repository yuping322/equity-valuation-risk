"""Unit tests for M2 Stage 3 Expectations & Floor Valuation Engine."""

from __future__ import annotations

import ast
import itertools
from pathlib import Path

import pytest

from equity_valuation_risk.core.expectations import (
    BaseRateDistribution,
    BaseRateTable,
    compute_transparent_wacc,
    evaluate_expectations,
    forward_dcf_enterprise_value,
    solve_implied_fcf_cagr,
)
from equity_valuation_risk.core.ledger import (
    AccountingArchetype,
    CanonicalFinancialLedger,
    FinancialPeriod,
    MarketSnapshot,
)
from equity_valuation_risk.core.verdict import (
    GateAction,
    GateResult,
    NormalizedFinancials,
)


def _make_gate(action: GateAction = GateAction.PASS) -> GateResult:
    return GateResult(
        action=action,
        max_weight_cap=0.10 if action == GateAction.PASS else 0.0,
        fragility_score=10.0 if action == GateAction.PASS else 80.0,
        band="LOW" if action == GateAction.PASS else "HIGH",
        veto_reasons=["Audit qualified"] if action == GateAction.VETO else [],
        warnings=[],
        triggered_rules=[],
        combo_triggers=[],
    )


def _make_normalized(
    *,
    clean_unrestricted_cash: float = 500.0,
    clean_debt: float = 0.0,
    clean_net_debt: float = -500.0,
    clean_nopat: float = 200.0,
    clean_fcf: float = 180.0,
    clean_tangible_equity: float = 1500.0,
    archetype_supported: bool = True,
) -> NormalizedFinancials:
    return NormalizedFinancials(
        clean_unrestricted_cash=clean_unrestricted_cash,
        clean_debt=clean_debt,
        clean_net_debt=clean_net_debt,
        clean_nopat=clean_nopat,
        clean_fcf=clean_fcf,
        clean_invested_capital=1200.0,
        clean_roic=clean_nopat / 1200.0,
        clean_tangible_equity=clean_tangible_equity,
        maintenance_capex=40.0,
        adjustments=[],
        archetype_supported=archetype_supported,
    )


def _make_ledger(
    *,
    price: float = 20.0,
    shares_outstanding: float = 100.0,
    market_cap: float | None = None,
    pe_ttm: float | None = 18.0,
    pb: float | None = 2.5,
    rf_10y: float = 0.025,
    sw_l3_industry: str = "白酒",
    archetype: AccountingArchetype = AccountingArchetype.INDUSTRIAL,
    include_market_data: bool = True,
    periods: list[FinancialPeriod] | None = None,
) -> CanonicalFinancialLedger:
    mcap = price * shares_outstanding if market_cap is None else market_cap
    market = (
        MarketSnapshot(
            as_of="2025-05-01",
            price=price,
            shares_outstanding=shares_outstanding,
            market_cap=mcap,
            pe_ttm=pe_ttm,
            pb=pb,
            risk_free_rate_10y=rf_10y,
            sw_l3_industry=sw_l3_industry,
            sw_l3_code="801125",
        )
        if include_market_data
        else None
    )
    default_periods = [
        FinancialPeriod(
            report_period="2023-12-31",
            published_date="2024-04-20",
            known_at="2024-04-20",
            revenue=1000.0,
            accounts_receivable=100.0,
            inventory=100.0,
        ),
        FinancialPeriod(
            report_period="2024-12-31",
            published_date="2025-04-20",
            known_at="2025-04-20",
            revenue=1200.0,
            accounts_receivable=200.0,
            inventory=220.0,  # prior ratio = 10%, expected = 120, excess = 100
        ),
    ]
    return CanonicalFinancialLedger(
        instrument_id="CN:600519",
        symbol="600519",
        name="Test Liquor Co",
        as_of="2025-05-01",
        archetype=archetype,
        periods=default_periods if periods is None else periods,
        market_data=market,
    )


def test_zero_pollution_imports() -> None:
    """Verify core/expectations/ only imports stdlib and core.ledger/core.verdict."""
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
    pkg_dir = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "equity_valuation_risk"
        / "core"
        / "expectations"
    )
    py_files = list(pkg_dir.glob("*.py"))
    assert len(py_files) >= 3

    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    assert root not in forbidden, f"Forbidden import {alias.name} in {path.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                parts = set(node.module.split("."))
                assert not (parts & forbidden), f"Forbidden import {node.module} in {path.name}"


def test_epv_calculation_and_wacc_sensitivity_band() -> None:
    """Verify Clean EPV per share, WACC band ordering, Asset Floor, and Margin of Safety."""
    ledger = _make_ledger(price=20.0, shares_outstanding=100.0, rf_10y=0.025)
    normalized = _make_normalized(
        clean_debt=0.0,
        clean_net_debt=-500.0,
        clean_nopat=200.0,
        clean_fcf=180.0,
        clean_tangible_equity=1500.0,
    )
    result = evaluate_expectations(ledger, normalized, _make_gate(GateAction.PASS), erp=0.065)

    # Unlevered WACC = 0.025 + 0.065 = 0.09
    assert result.wacc_used == pytest.approx(0.09, abs=1e-9)

    expected_epv_base = ((200.0 / 0.09) - (-500.0)) / 100.0
    expected_epv_low = ((200.0 / 0.08) - (-500.0)) / 100.0
    expected_epv_high = ((200.0 / 0.10) - (-500.0)) / 100.0

    assert result.clean_epv_per_share == pytest.approx(expected_epv_base, rel=1e-9)
    assert result.clean_epv_band["wacc_low"] == pytest.approx(expected_epv_low, rel=1e-9)
    assert result.clean_epv_band["wacc_base"] == pytest.approx(expected_epv_base, rel=1e-9)
    assert result.clean_epv_band["wacc_high"] == pytest.approx(expected_epv_high, rel=1e-9)
    assert result.clean_epv_band["wacc_low"] > result.clean_epv_band["wacc_base"] > result.clean_epv_band["wacc_high"]

    # Margin of safety = (epv - price) / epv
    expected_mos = (expected_epv_base - 20.0) / expected_epv_base
    assert result.margin_of_safety_pct == pytest.approx(expected_mos, rel=1e-9)

    # Asset floor = (1500 - 0.15 * 200 - 0.20 * 100) / 100 = (1500 - 30 - 20) / 100 = 14.5
    assert result.clean_asset_floor_per_share == pytest.approx(14.5, rel=1e-9)
    assert any("Asset floor:" in note for note in result.notes)


def test_wacc_clamping_bounds() -> None:
    """Verify transparent WACC stays within [0.06, 0.14]."""
    wacc_low, _ = compute_transparent_wacc(rf_10y=0.005, erp=0.02)
    wacc_high, _ = compute_transparent_wacc(rf_10y=0.08, erp=0.10)
    assert wacc_low == pytest.approx(0.06)
    assert wacc_high == pytest.approx(0.14)


@pytest.mark.parametrize("target_cagr", [-0.15, 0.0, 0.08, 0.22, 0.45])
def test_reverse_dcf_bisection_accuracy(target_cagr: float) -> None:
    """Verify Reverse DCF bisection recovers implied 5Y FCF CAGR within 1e-4 EV error."""
    base_fcf = 150.0
    wacc = 0.09
    fade_years = 5
    terminal_growth = 0.02

    true_ev = forward_dcf_enterprise_value(
        base_fcf=base_fcf,
        growth_rate=target_cagr,
        wacc=wacc,
        fade_years=fade_years,
        terminal_growth=terminal_growth,
    )
    solved_g, note = solve_implied_fcf_cagr(
        target_ev=true_ev,
        base_fcf=base_fcf,
        wacc=wacc,
        fade_years=fade_years,
        terminal_growth=terminal_growth,
    )
    assert note is None
    assert solved_g is not None
    assert solved_g == pytest.approx(target_cagr, abs=1e-6)

    reconstructed_ev = forward_dcf_enterprise_value(
        base_fcf=base_fcf,
        growth_rate=solved_g,
        wacc=wacc,
        fade_years=fade_years,
        terminal_growth=terminal_growth,
    )
    assert abs(reconstructed_ev - true_ev) <= 1e-4


def test_reverse_dcf_non_positive_fcf_handled_gracefully() -> None:
    """Verify clean_fcf <= 0 returns None with explanatory note."""
    ledger = _make_ledger(price=20.0, shares_outstanding=100.0)
    normalized = _make_normalized(clean_fcf=-25.0)
    result = evaluate_expectations(ledger, normalized, _make_gate(GateAction.PASS))

    assert result.implied_5y_fcf_cagr is None
    assert result.base_rate_probability is None
    assert any("clean_fcf" in note for note in result.notes)


def test_base_rate_monotonicity_and_custom_registration() -> None:
    """Verify P(g >= g_implied) is monotonically non-increasing across all sectors and custom data."""
    table = BaseRateTable()
    grid = [-0.45, -0.25, -0.10, 0.0, 0.05, 0.10, 0.20, 0.35, 0.60, 0.80]

    for industry in [
        "白酒",
        "半导体",
        "化学制药",
        "通用设备",
        "煤炭",
        "电力",
        "未知行业",
    ]:
        probs = []
        sample_sizes = set()
        for g in grid:
            prob, sample_size = table.feasibility_probability(g, industry)
            assert 0.0 <= prob <= 1.0
            assert sample_size > 0
            probs.append(prob)
            sample_sizes.add(sample_size)
        assert len(sample_sizes) == 1
        for prev_p, next_p in itertools.pairwise(probs):
            assert prev_p >= next_p, f"Non-monotonic base rate for {industry}: {probs}"

    # Verify custom historical cross-section registration
    custom_samples = [-0.10, -0.02, 0.03, 0.06, 0.09, 0.12, 0.18, 0.25]
    dist = table.register_samples(
        sector_key="custom_ai_infra",
        display_name="Custom AI Infrastructure",
        samples=custom_samples,
        aliases=("ai_infra", "算力"),
    )
    assert isinstance(dist, BaseRateDistribution)
    prob_low, n_low = table.feasibility_probability(-0.05, "算力")
    prob_high, n_high = table.feasibility_probability(0.20, "算力")
    assert n_low == n_high == len(custom_samples)
    assert prob_low > prob_high


def test_regime_high_conviction_mos() -> None:
    """Low implied growth (high base-rate feasibility >= 0.70) + PASS gate -> HIGH_CONVICTION_MOS."""
    # Price=15, shares=100 => mcap=1500, net_debt=-500 => EV=1000.
    # With clean_fcf=150, wacc=0.09, EV at g=0% is ~2183, so EV=1000 implies negative CAGR (~ -15%),
    # giving base_rate_probability > 0.90.
    ledger = _make_ledger(price=15.0, shares_outstanding=100.0, pe_ttm=20.0, pb=2.2)
    normalized = _make_normalized(clean_net_debt=-500.0, clean_nopat=200.0, clean_fcf=150.0)
    result = evaluate_expectations(ledger, normalized, _make_gate(GateAction.PASS))

    assert result.base_rate_probability is not None
    assert result.base_rate_probability >= 0.70
    assert result.regime_label == "HIGH_CONVICTION_MOS"


def test_regime_expectation_crowded() -> None:
    """Very high implied growth (base_rate_probability <= 0.15) -> EXPECTATION_CROWDED."""
    # Price=80, shares=100 => mcap=8000, net_debt=0 => EV=8000.
    # With clean_fcf=100, wacc=0.09, required 5Y CAGR is well above 30%, so base_rate_probability <= 0.15.
    ledger = _make_ledger(price=80.0, shares_outstanding=100.0, pe_ttm=55.0, pb=8.0, sw_l3_industry="白酒")
    normalized = _make_normalized(clean_net_debt=0.0, clean_nopat=120.0, clean_fcf=100.0)
    result = evaluate_expectations(ledger, normalized, _make_gate(GateAction.PASS))

    assert result.implied_5y_fcf_cagr is not None
    assert result.base_rate_probability is not None
    assert result.base_rate_probability <= 0.15
    assert result.regime_label == "EXPECTATION_CROWDED"


def test_regime_value_trap_variants() -> None:
    """Verify VALUE_TRAP triggers on cheap multiples + REDUCE/weak EPV, or any VETO."""
    # Case 1: Low PE (<= 15) + REDUCE gate
    ledger_cheap = _make_ledger(price=12.0, shares_outstanding=100.0, pe_ttm=10.0, pb=1.2)
    normalized = _make_normalized(clean_net_debt=0.0, clean_nopat=150.0, clean_fcf=120.0)
    res_reduce = evaluate_expectations(ledger_cheap, normalized, _make_gate(GateAction.REDUCE))
    assert res_reduce.regime_label == "VALUE_TRAP"

    # Case 2: Low PB (<= 1.5) + weak EPV (< 0.6 * price) even with PASS gate
    ledger_weak_epv = _make_ledger(price=20.0, shares_outstanding=100.0, pe_ttm=25.0, pb=1.1)
    normalized_weak = _make_normalized(clean_net_debt=200.0, clean_nopat=80.0, clean_fcf=60.0)
    res_weak = evaluate_expectations(ledger_weak_epv, normalized_weak, _make_gate(GateAction.PASS))
    assert res_weak.clean_epv_per_share is not None
    assert res_weak.clean_epv_per_share < 20.0 * 0.6
    assert res_weak.regime_label == "VALUE_TRAP"

    # Case 3: Expensive multiple + VETO gate -> still VALUE_TRAP
    ledger_veto = _make_ledger(price=50.0, shares_outstanding=100.0, pe_ttm=40.0, pb=5.0)
    res_veto = evaluate_expectations(ledger_veto, normalized, _make_gate(GateAction.VETO))
    assert res_veto.regime_label == "VALUE_TRAP"


def test_regime_fair() -> None:
    """Moderate implied growth (0.15 < P < 0.70) + PASS gate -> FAIR."""
    # Target g = 0.08 (median for Consumer & Liquor => P = 0.50)
    wacc = 0.09
    clean_fcf = 100.0
    ev = forward_dcf_enterprise_value(clean_fcf, 0.08, wacc, 5, 0.02)
    price = ev / 100.0
    ledger = _make_ledger(
        price=price,
        shares_outstanding=100.0,
        pe_ttm=25.0,
        pb=3.5,
        rf_10y=0.025,
        sw_l3_industry="白酒",
    )
    normalized = _make_normalized(clean_debt=0.0, clean_net_debt=0.0, clean_nopat=120.0, clean_fcf=clean_fcf)
    result = evaluate_expectations(ledger, normalized, _make_gate(GateAction.PASS), erp=0.065)

    assert result.base_rate_probability == pytest.approx(0.50, abs=1e-3)
    assert result.regime_label == "FAIR"


def test_regime_unsupported() -> None:
    """Verify UNSUPPORTED for unsupported archetype, missing market_data, or non-positive shares."""
    # Unsupported archetype
    ledger_fin = _make_ledger(archetype=AccountingArchetype.FINANCIAL)
    norm_unsup = _make_normalized(archetype_supported=False)
    res_arch = evaluate_expectations(ledger_fin, norm_unsup, _make_gate(GateAction.PASS))
    assert res_arch.regime_label == "UNSUPPORTED"
    assert res_arch.clean_epv_per_share is None
    assert res_arch.clean_epv_band == {}

    # Missing market_data
    ledger_no_mkt = _make_ledger(include_market_data=False)
    res_no_mkt = evaluate_expectations(ledger_no_mkt, _make_normalized(), _make_gate(GateAction.PASS))
    assert res_no_mkt.regime_label == "UNSUPPORTED"

    # Non-positive shares
    ledger_zero_shares = _make_ledger(shares_outstanding=0.0)
    res_zero_sh = evaluate_expectations(ledger_zero_shares, _make_normalized(), _make_gate(GateAction.PASS))
    assert res_zero_sh.regime_label == "UNSUPPORTED"
