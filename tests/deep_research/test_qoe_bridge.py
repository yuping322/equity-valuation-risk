"""Comprehensive tests for P1.2 automated 7-step QoE bridge & 4 accounting fixes."""

from __future__ import annotations

import json
import math
from typing import Any

import pytest

from equity_valuation_risk.core.ledger import (
    AccountingArchetype,
    CanonicalFinancialLedger,
    FinancialPeriod,
    MarketSnapshot,
)
from equity_valuation_risk.deep_research.fqe import (
    _apply_adjustments_to_net_income,
    _build_adjustments,
)
from equity_valuation_risk.deep_research.qoe_bridge import (
    QoEBridgeResult,
    build_automated_qoe_bridge,
)


def _make_period(
    year: int,
    *,
    extras: dict[str, Any] | None = None,
    **kwargs: Any,
) -> FinancialPeriod:
    defaults: dict[str, Any] = {
        "report_period": f"{year}-12-31",
        "published_date": f"{year + 1}-03-31",
        "known_at": f"{year + 1}-03-31",
        "revenue": 10_000.0,
        "operating_profit": 2_000.0,
        "net_profit_parent": 1_500.0,
        "deducted_net_profit": 1_500.0,
        "ocf": 1_800.0,
        "capex": 400.0,
        "da": 350.0,
        "monetary_funds": 3_000.0,
        "cash_and_equivalents_end": 2_900.0,
        "interest_expense": 100.0,
        "short_term_debt": 200.0,
        "noncurrent_liab_1y": 100.0,
        "long_term_debt": 700.0,
        "bonds_payable": 0.0,
        "lease_liabilities": 150.0,
        "accounts_receivable": 1_000.0,
        "inventory": 800.0,
        "goodwill": 0.0,
        "total_assets": 15_000.0,
        "total_liabilities": 5_000.0,
        "parent_equity": 10_000.0,
        "capitalized_rd": 0.0,
        "total_rd": 500.0,
    }
    defaults.update(kwargs)
    period = FinancialPeriod(**defaults)
    for k, v in (extras or {}).items():
        setattr(period, k, v)
    return period


def _make_ledger(
    periods: list[FinancialPeriod],
    *,
    symbol: str = "TEST.US",
    name: str = "Test Corp",
    market: str = "US",
    as_of: str = "2026-12-16",
    archetype: AccountingArchetype = AccountingArchetype.INDUSTRIAL,
    market_cap: float = 50_000.0,
    extra_attrs: dict[str, Any] | None = None,
) -> CanonicalFinancialLedger:
    ledger = CanonicalFinancialLedger(
        instrument_id=symbol,
        symbol=symbol,
        name=name,
        market=market,
        as_of=as_of,
        archetype=archetype,
        periods=periods,
        market_data=MarketSnapshot(
            as_of=as_of,
            price=100.0,
            shares_outstanding=market_cap / 100.0 if market_cap > 0 else 0.0,
            market_cap=market_cap,
        )
        if market_cap > 0
        else None,
    )
    for k, v in (extra_attrs or {}).items():
        setattr(ledger, k, v)
    return ledger


# ---------------------------------------------------------------------------
# Step 1: Non-recurring gain stripping
# ---------------------------------------------------------------------------


def test_step1_non_recurring_deducted_ni_and_fallback() -> None:
    # Case A: reported_ni - deducted_net_profit > 10% NI
    p_ded = _make_period(
        2025,
        net_profit_parent=1_000.0,
        deducted_net_profit=750.0,
    )
    res_a = build_automated_qoe_bridge(_make_ledger([p_ded], market="CN"))
    assert math.isclose(res_a.reported_net_income, 1_000.0)
    assert math.isclose(res_a.normalized_core_ni, 750.0)
    step1_adjs = [a for a in res_a.adjustments if a["sub_category"] == "non_recurring_gain_stripping"]
    assert len(step1_adjs) == 1
    assert step1_adjs[0]["direction"] == "subtract"
    assert math.isclose(step1_adjs[0]["amount"], 250.0)

    # Case B: deducted_net_profit == 0 -> fallback to non_recurring_gain + fair_value_change_gain
    p_fb = _make_period(
        2025,
        net_profit_parent=1_000.0,
        deducted_net_profit=0.0,
        non_recurring_gain=120.0,
        fair_value_change_gain=80.0,
    )
    res_b = build_automated_qoe_bridge(_make_ledger([p_fb], market="US"))
    assert math.isclose(res_b.normalized_core_ni, 800.0)

    # Case C: <= 10% NI should not trigger Step 1
    p_small = _make_period(
        2025,
        net_profit_parent=1_000.0,
        deducted_net_profit=920.0,
    )
    res_c = build_automated_qoe_bridge(_make_ledger([p_small], market="CN"))
    assert math.isclose(res_c.normalized_core_ni, 1_000.0)
    assert not any(a["sub_category"] == "non_recurring_gain_stripping" for a in res_c.adjustments)


# ---------------------------------------------------------------------------
# Step 2: FX gain/loss normalization (Fuyao Glass real-world case)
# ---------------------------------------------------------------------------


def test_step2_fuyao_glass_fx_loss_added_back() -> None:
    """Fuyao Glass: -1.067B FX loss (>5% pre-tax profit) should be added back after tax."""
    p2024 = _make_period(
        2024,
        revenue=39_250_000_000.0,
        operating_profit=8_800_000_000.0,
        net_profit_parent=7_500_000_000.0,
        deducted_net_profit=7_400_000_000.0,  # 1.3% diff -> Step 1 does not trigger
        extras={
            "pre_tax_profit": 8_800_000_000.0,
            "income_tax_expense": 1_320_000_000.0,  # 15% ETR
            "fx_gain_loss": -1_067_000_000.0,  # 12.1% of pre-tax profit
        },
    )
    ledger = _make_ledger(
        [p2024],
        symbol="600660.SH",
        name="福耀玻璃",
        market="CN",
        market_cap=150_000_000_000.0,
    )
    res = build_automated_qoe_bridge(ledger)
    fx_adjs = [a for a in res.adjustments if a["category"] == "fx_normalization"]
    assert len(fx_adjs) == 1
    assert fx_adjs[0]["direction"] == "add"
    expected_addback = 1_067_000_000.0 * (1.0 - 0.15)
    assert math.isclose(fx_adjs[0]["amount"], expected_addback, rel_tol=1e-6)
    assert math.isclose(res.normalized_core_ni, 7_500_000_000.0 + expected_addback, rel_tol=1e-6)


# ---------------------------------------------------------------------------
# Step 3: Excess R&D capitalization deduction
# ---------------------------------------------------------------------------


def test_step3_excess_rd_capitalization_peer_and_3y_mean() -> None:
    periods = [
        _make_period(2022, total_rd=1_000.0, capitalized_rd=100.0, extras={"effective_tax_rate": 0.20}),
        _make_period(2023, total_rd=1_000.0, capitalized_rd=100.0, extras={"effective_tax_rate": 0.20}),
        _make_period(2024, total_rd=1_000.0, capitalized_rd=100.0, extras={"effective_tax_rate": 0.20}),
        # 2025 jumps to 40% capitalized R&D (> 3Y mean 10% + 15% = 25% and > peer_p80 20%)
        _make_period(
            2025,
            net_profit_parent=2_000.0,
            deducted_net_profit=2_000.0,
            total_rd=1_000.0,
            capitalized_rd=400.0,
            extras={"effective_tax_rate": 0.20, "fx_gain_loss": 0.0},
        ),
    ]
    res = build_automated_qoe_bridge(
        _make_ledger(periods, market="CN"),
        peer_medians={"rd_cap_ratio_p80": 0.20},
    )
    rd_adjs = [a for a in res.adjustments if a["category"] == "rd_capitalization"]
    assert len(rd_adjs) == 1
    assert rd_adjs[0]["direction"] == "subtract"
    # Excess over tighter triggered benchmark (peer_p80=0.20): (0.40 - 0.20) * 1000 * (1 - 0.20) = 160
    assert math.isclose(rd_adjs[0]["amount"], 160.0, rel_tol=1e-6)
    assert math.isclose(res.normalized_core_ni, 1_840.0, rel_tol=1e-6)
    assert any(f["rule_id"] == "fq_qoe_rd_001" for f in res.red_flags)


# ---------------------------------------------------------------------------
# Step 4: AR / Inventory under-provisioning catch-up vs peer median
# ---------------------------------------------------------------------------


def test_step4_ar_and_inventory_under_provisioning_catchup() -> None:
    p2025 = _make_period(
        2025,
        net_profit_parent=2_000.0,
        deducted_net_profit=2_000.0,
        accounts_receivable=2_000.0,
        inventory=1_500.0,
        extras={
            "ar_provision_ratio": 0.02,
            "inventory_provision_ratio": 0.01,
            "effective_tax_rate": 0.25,
            "fx_gain_loss": 0.0,
        },
    )
    res = build_automated_qoe_bridge(
        _make_ledger([p2025], market="CN"),
        peer_medians={
            "ar_provision_ratio": 0.05,
            "inventory_provision_ratio": 0.04,
        },
    )
    prov_adjs = {a["sub_category"]: a for a in res.adjustments if a["category"] == "provisioning"}
    assert set(prov_adjs.keys()) == {"ar_under_provisioning", "inventory_under_provisioning"}
    # AR: (0.05 - 0.02) * 2000 * 0.75 = 45.0
    # Inv: (0.04 - 0.01) * 1500 * 0.75 = 33.75
    assert math.isclose(prov_adjs["ar_under_provisioning"]["amount"], 45.0, rel_tol=1e-6)
    assert math.isclose(prov_adjs["inventory_under_provisioning"]["amount"], 33.75, rel_tol=1e-6)
    assert math.isclose(res.normalized_core_ni, 2_000.0 - 45.0 - 33.75, rel_tol=1e-6)


# ---------------------------------------------------------------------------
# Step 5: US/HK Tech SBC deduction & fq_us_sbc_001 flag
# ---------------------------------------------------------------------------


def test_step5_sbc_deduction_and_flag() -> None:
    p_tech = _make_period(
        2025,
        revenue=10_000.0,
        ocf=3_000.0,
        capex=500.0,
        extras={"sbc_expense": 1_200.0},  # 12% of rev (>10%), 40% of OCF (>35%)
    )
    res = build_automated_qoe_bridge(_make_ledger([p_tech], symbol="SNOW.US", market="US"))
    assert math.isclose(res.true_fcf_ex_sbc, 3_000.0 - 500.0 - 1_200.0)
    sbc_flags = [f for f in res.red_flags if f["rule_id"] == "fq_us_sbc_001"]
    assert len(sbc_flags) == 1
    assert sbc_flags[0]["severity"] in {"medium", "high"}

    # Low SBC should not trigger fq_us_sbc_001
    p_low = _make_period(
        2025,
        revenue=10_000.0,
        ocf=3_000.0,
        capex=500.0,
        extras={"sbc_expense": 300.0},  # 3% rev, 10% OCF
    )
    res_low = build_automated_qoe_bridge(_make_ledger([p_low], symbol="MSFT.US", market="US"))
    assert math.isclose(res_low.true_fcf_ex_sbc, 2_200.0)
    assert not any(f["rule_id"] == "fq_us_sbc_001" for f in res_low.red_flags)


# ---------------------------------------------------------------------------
# Step 6: Maintenance CapEx & Owner Earnings
# ---------------------------------------------------------------------------


def test_step6_maintenance_capex_and_owner_earnings() -> None:
    periods = [
        _make_period(2023, accounts_receivable=1_000.0, inventory=500.0),
        _make_period(2024, accounts_receivable=1_100.0, inventory=550.0),
        _make_period(
            2025,
            net_profit_parent=2_000.0,
            deducted_net_profit=2_000.0,
            da=400.0,
            capex=900.0,  # growth + maintenance capex
            accounts_receivable=1_200.0,
            inventory=600.0,
            extras={"maintenance_capex": 450.0, "fx_gain_loss": 0.0},
        ),
    ]
    res = build_automated_qoe_bridge(_make_ledger(periods, market="US"))
    # NWC deltas: (1650-1500)=150, (1800-1650)=150 -> avg = 150
    assert math.isclose(res.maintenance_capex, 450.0)
    assert math.isclose(res.normalized_delta_nwc, 150.0)
    # true_owner_earnings = 2000 + 400 - 450 - 150 = 1800
    assert math.isclose(res.true_owner_earnings, 1_800.0)


# ---------------------------------------------------------------------------
# Step 7: One-off effective tax rate normalization (> 8 pct deviation from 3Y median)
# ---------------------------------------------------------------------------


def test_step7_one_off_etr_normalization() -> None:
    periods = [
        _make_period(2022, extras={"pre_tax_profit": 2_000.0, "income_tax_expense": 500.0}),  # 25%
        _make_period(2023, extras={"pre_tax_profit": 2_000.0, "income_tax_expense": 480.0}),  # 24%
        _make_period(2024, extras={"pre_tax_profit": 2_000.0, "income_tax_expense": 520.0}),  # 26%
        # 2025 one-off tax holiday drops ETR to 10% (-15% vs 25% median -> >8% deviation)
        _make_period(
            2025,
            net_profit_parent=1_800.0,
            deducted_net_profit=1_800.0,
            extras={
                "pre_tax_profit": 2_000.0,
                "income_tax_expense": 200.0,
                "fx_gain_loss": 0.0,
            },
        ),
    ]
    res = build_automated_qoe_bridge(_make_ledger(periods, market="CN"))
    etr_adjs = [a for a in res.adjustments if a["category"] == "tax_normalization"]
    assert len(etr_adjs) == 1
    assert etr_adjs[0]["direction"] == "subtract"
    # 2000 * (0.25 - 0.10) = 300
    assert math.isclose(etr_adjs[0]["amount"], 300.0, rel_tol=1e-6)
    assert math.isclose(res.normalized_core_ni, 1_500.0, rel_tol=1e-6)


# ---------------------------------------------------------------------------
# Fix A (ICE lesson): Exclude clearing_client_deposits & restricted_cash
# ---------------------------------------------------------------------------


def test_fix_a_ice_clearing_client_deposits_excluded() -> None:
    """ICE lesson: clearing member cash deposits (~$80B) must not inflate unrestricted cash."""
    p_ice = _make_period(
        2025,
        monetary_funds=82_500.0,  # includes $80B clearing member deposits + $1.5B restricted
        short_term_debt=2_000.0,
        noncurrent_liab_1y=1_000.0,
        long_term_debt=18_000.0,
        bonds_payable=0.0,
        lease_liabilities=400.0,
        extras={
            "clearing_client_deposits": 80_000.0,
            "restricted_cash": 1_500.0,
        },
    )
    ledger = _make_ledger(
        [p_ice],
        symbol="ICE.US",
        name="Intercontinental Exchange",
        market="US",
        extra_attrs={"sub_archetype": "FINANCIAL_INFRASTRUCTURE"},
    )
    res = build_automated_qoe_bridge(ledger)
    # Clean cash = 82500 - 80000 - 1500 = 1000
    assert math.isclose(res.clean_unrestricted_cash_adj, 1_000.0)
    # Financial debt ex lease = 2000 + 1000 + 18000 = 21000
    assert math.isclose(res.clean_financial_debt_ex_lease_abs, 21_000.0)
    # Net debt ex lease = 21000 - 1000 = 20000 (NOT -61500!)
    assert math.isclose(res.net_debt_ex_lease, 20_000.0)


# ---------------------------------------------------------------------------
# Fix B (ADBE / CRM lesson): Repurchase-adjusted goodwill evaluation
# ---------------------------------------------------------------------------


def test_fix_b_adbe_repurchase_adjusted_goodwill_no_false_positive() -> None:
    """ADBE lesson: heavy treasury stock shrinks book equity; triple-gate avoids false alarm."""
    periods = [
        _make_period(
            yr,
            ocf=8_000.0 + idx * 400.0,
            capex=300.0,
            goodwill=12_800.0,
            parent_equity=14_000.0,  # raw GW/Equity = 91.4% (>50%)
            extras={"cumulative_treasury_stock": 38_000.0},  # >30% equity
        )
        for idx, yr in enumerate((2021, 2022, 2023, 2024, 2025))
    ]
    ledger = _make_ledger(
        periods,
        symbol="ADBE.US",
        name="Adobe Inc.",
        market="US",
        market_cap=220_000.0,
    )
    res = build_automated_qoe_bridge(ledger)
    assert res.repurchase_adjusted_goodwill_mode is True
    gm = res.goodwill_eval_metrics
    assert gm["mode"] == "repurchase_adjusted"
    assert gm["raw_goodwill_to_equity"] > 0.80
    assert gm["gw_to_ev"] < 0.25
    assert gm["gw_to_adj_equity"] < 0.40
    assert gm["gw_to_5y_avg_fcf"] < 6.0
    assert gm["goodwill_risk_flagged"] is False
    assert not any(f["rule_id"] in {"fq_bs_004", "fq_bs_004_adj"} for f in res.red_flags)


def test_fix_b_crm_repurchase_adjusted_goodwill_flags_true_risk() -> None:
    """CRM-like serial acquirer breaching all 3 repurchase-adjusted gates triggers fq_bs_004_adj."""
    periods = [
        _make_period(
            yr,
            ocf=6_500.0,
            capex=500.0,  # 5Y avg FCF = 6,000
            goodwill=48_500.0,  # GW/5Y_FCF = 8.08x > 6.0
            parent_equity=55_000.0,
            extras={"share_repurchases": 8_000.0},  # 3Y buybacks = 24,000 > 30% of 55,000
        )
        for yr in (2021, 2022, 2023, 2024, 2025)
    ]
    # adj_equity = 55,000 + 24,000 = 79,000 -> GW/adj_equity = 48,500/79,000 = 61.4% > 40%
    # EV = 160,000 + net_debt (~-2,000) = 158,000 -> GW/EV = 30.7% > 25%
    ledger = _make_ledger(
        periods,
        symbol="CRM.US",
        name="Salesforce Inc.",
        market="US",
        market_cap=160_000.0,
    )
    res = build_automated_qoe_bridge(ledger)
    assert res.repurchase_adjusted_goodwill_mode is True
    gm = res.goodwill_eval_metrics
    assert gm["gw_to_ev"] > 0.25
    assert gm["gw_to_adj_equity"] > 0.40
    assert gm["gw_to_5y_avg_fcf"] > 6.0
    assert gm["goodwill_risk_flagged"] is True
    assert any(f["rule_id"] == "fq_bs_004_adj" for f in res.red_flags)


# ---------------------------------------------------------------------------
# Fix C (SHEL / VZ lesson): Ex-lease & ex-non-recourse ABS debt + coverage ratios
# ---------------------------------------------------------------------------


def test_fix_c_shel_and_vz_clean_debt_and_coverage() -> None:
    # SHEL: large operating lease liabilities excluded
    p_shel = _make_period(
        2025,
        operating_profit=30_000.0,
        da=22_000.0,  # EBITDA = 52,000
        interest_expense=3_000.0,
        monetary_funds=38_000.0,
        short_term_debt=5_000.0,
        noncurrent_liab_1y=3_000.0,
        long_term_debt=42_000.0,
        lease_liabilities=28_000.0,  # excluded
    )
    res_shel = build_automated_qoe_bridge(
        _make_ledger([p_shel], symbol="SHEL.US", name="Shell plc", market="US")
    )
    assert math.isclose(res_shel.clean_financial_debt_ex_lease_abs, 50_000.0)
    assert math.isclose(res_shel.net_debt_ex_lease, 12_000.0)
    assert math.isclose(res_shel.net_debt_ex_lease_to_ebitda or 0.0, 12_000.0 / 52_000.0, rel_tol=1e-6)
    assert math.isclose(res_shel.interest_coverage_ebit or 0.0, 10.0, rel_tol=1e-6)

    # VZ: exclude both tower lease liabilities AND non-recourse device ABS debt
    p_vz = _make_period(
        2025,
        operating_profit=29_000.0,
        da=18_000.0,  # EBITDA = 47,000
        interest_expense=6_500.0,
        monetary_funds=4_000.0,
        short_term_debt=10_000.0,
        noncurrent_liab_1y=5_000.0,
        long_term_debt=135_000.0,  # includes 22B non-recourse ABS debt
        lease_liabilities=25_000.0,  # excluded
        extras={"non_recourse_abs_debt": 22_000.0},
    )
    res_vz = build_automated_qoe_bridge(
        _make_ledger([p_vz], symbol="VZ.US", name="Verizon Communications", market="US")
    )
    # 150,000 - 22,000 = 128,000
    assert math.isclose(res_vz.clean_financial_debt_ex_lease_abs, 128_000.0)
    assert math.isclose(res_vz.net_debt_ex_lease, 124_000.0)
    assert math.isclose(res_vz.net_debt_ex_lease_to_ebitda or 0.0, 124_000.0 / 47_000.0, rel_tol=1e-6)
    assert math.isclose(res_vz.interest_coverage_ebit or 0.0, 29_000.0 / 6_500.0, rel_tol=1e-6)


# ---------------------------------------------------------------------------
# Fix D (CPIC lesson): Insurance OPAT anchoring
# ---------------------------------------------------------------------------


def test_fix_d_cpic_insurance_opat_anchoring() -> None:
    """CPIC lesson: anchor insurer core earnings on OPAT rather than volatile GAAP NI."""
    p_cpic = _make_period(
        2025,
        net_profit_parent=44_960.0,  # boosted by equity market rally (FVTPL)
        deducted_net_profit=44_500.0,
        extras={"operating_profit_after_tax_ins": 34_425.0},
    )
    ledger = _make_ledger(
        [p_cpic],
        symbol="601601.SH",
        name="中国太保",
        market="CN",
        archetype=AccountingArchetype.FINANCIAL,
    )
    res = build_automated_qoe_bridge(ledger)
    assert res.insurance_opat_anchored is True
    assert math.isclose(res.reported_net_income, 44_960.0)
    assert math.isclose(res.normalized_core_ni, 34_425.0)
    opat_adjs = [a for a in res.adjustments if a["category"] == "insurance_opat"]
    assert len(opat_adjs) == 1
    assert opat_adjs[0]["direction"] == "subtract"
    assert math.isclose(opat_adjs[0]["amount"], 44_960.0 - 34_425.0)


# ---------------------------------------------------------------------------
# Manual adjustment merge, FQE compatibility, PIT filtering & RFC-8259 JSON safety
# ---------------------------------------------------------------------------


def test_manual_adjustments_merge_and_fqe_schema_compatibility() -> None:
    p = _make_period(
        2025,
        net_profit_parent=1_000.0,
        deducted_net_profit=700.0,  # auto Step 1 subtracts 300
    )
    manual = [
        {
            "id": "adj_qoe_step1_non_recurring_2025-12-31",  # intentionally collides with auto ID
            "category": "manual",
            "direction": "subtract",
            "amount": 50.0,
            "reason": "One-time litigation settlement",
        },
        {
            "id": "adj_manual_gov_grant",
            "category": "manual",
            "direction": "add",
            "amount": 20.0,
            "reason": "Normalize temporary plant outage",
        },
    ]
    res = build_automated_qoe_bridge(
        _make_ledger([p], market="CN"),
        manual_adjustments=manual,
    )
    # Automated adjustment must not be overwritten; all 3 adjustments preserved with unique IDs
    assert len(res.adjustments) == 3
    ids = [a["id"] for a in res.adjustments]
    assert len(set(ids)) == 3
    assert math.isclose(res.normalized_core_ni, 1_000.0 - 300.0 - 50.0 + 20.0)

    # Verify strict compatibility with fqe.py _build_adjustments & _apply_adjustments_to_net_income
    fqe_payload = {
        "currency": res.currency,
        "unit": "raw",
        "periods": [{"period": res.period, "net_income": res.reported_net_income}],
        "one_off_adjustments": res.adjustments,
    }
    fqe_adjs = _build_adjustments(fqe_payload)
    fqe_ni = _apply_adjustments_to_net_income(res.reported_net_income, fqe_adjs)
    assert math.isclose(fqe_ni, res.normalized_core_ni, rel_tol=1e-6)


def test_pit_filtering_dict_input_and_rfc8259_json_safety() -> None:
    p2024 = _make_period(2024, net_profit_parent=1_000.0, deducted_net_profit=1_000.0)
    p2025 = _make_period(2025, net_profit_parent=9_999.0, deducted_net_profit=9_999.0)
    ledger_dict = _make_ledger([p2024, p2025], market="US").to_dict()
    # Inject optional extra fields and a NaN value on 2024 period
    ledger_dict["periods"][0]["sbc_expense"] = 250.0
    ledger_dict["periods"][0]["fx_gain_loss"] = float("nan")

    # decision_at = 2025-06-01 should include 2024 (known 2025-03-31) and exclude 2025 (known 2026-03-31)
    res = build_automated_qoe_bridge(ledger_dict, decision_at="2025-06-01")
    assert isinstance(res, QoEBridgeResult)
    assert res.period == "2024-12-31"
    assert math.isclose(res.reported_net_income, 1_000.0)
    assert math.isclose(res.true_fcf_ex_sbc, 1_800.0 - 400.0 - 250.0)

    # RFC-8259 strict JSON check (allow_nan=False raises ValueError on NaN/Inf)
    serialized = json.dumps(res.to_dict(), allow_nan=False)
    parsed = json.loads(serialized)
    assert parsed["period"] == "2024-12-31"

    # Empty PIT periods should raise ValueError
    with pytest.raises(ValueError, match="No PIT-eligible financial periods"):
        build_automated_qoe_bridge(ledger_dict, decision_at="2020-01-01")
