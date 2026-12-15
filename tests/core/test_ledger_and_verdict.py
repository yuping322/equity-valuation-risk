from __future__ import annotations

import ast
import json
from pathlib import Path

from equity_valuation_risk.core import (
    AccountingArchetype,
    AdjustmentAuditEntry,
    AuditOpinionType,
    CanonicalFinancialLedger,
    ExpectationsValuation,
    FinancialPeriod,
    FundamentalVerdict,
    GateAction,
    GateResult,
    GovernanceSnapshot,
    MarketSnapshot,
    NormalizedFinancials,
)


def _sample_period(
    report_period: str = "2024-12-31",
    published_date: str = "2025-04-20",
    known_at: str = "2025-04-21",
    audit_opinion: AuditOpinionType = AuditOpinionType.STANDARD_UNQUALIFIED,
) -> FinancialPeriod:
    return FinancialPeriod(
        report_period=report_period,
        published_date=published_date,
        known_at=known_at,
        revenue=10_000.0,
        operating_profit=1_800.0,
        net_profit_parent=1_400.0,
        deducted_net_profit=1_320.0,
        ocf=1_650.0,
        capex=450.0,
        da=300.0,
        monetary_funds=3_200.0,
        cash_and_equivalents_end=3_000.0,
        interest_income=55.0,
        interest_expense=40.0,
        short_term_debt=500.0,
        noncurrent_liab_1y=150.0,
        long_term_debt=700.0,
        bonds_payable=200.0,
        lease_liabilities=80.0,
        perpetual_bonds=0.0,
        accounts_receivable=950.0,
        contract_assets=120.0,
        other_receivables=45.0,
        prepayments=60.0,
        inventory=820.0,
        goodwill=110.0,
        total_assets=12_500.0,
        total_liabilities=4_800.0,
        parent_equity=7_700.0,
        capitalized_rd=30.0,
        total_rd=420.0,
        fair_value_change_gain=15.0,
        non_recurring_gain=80.0,
        top5_customer_ratio=0.28,
        top5_supplier_ratio=0.35,
        audit_opinion=audit_opinion,
        restatement_net_profit_diff=-12.5,
        restatement_equity_diff=-20.0,
        restatement_reason="Revenue cutoff adjustment",
    )


def _sample_verdict(
    *,
    data_lineage: dict | None = None,
    epv_band: dict[str, float] | None = None,
    deterministic_hash: str = "",
) -> FundamentalVerdict:
    quant_gate = GateResult(
        action=GateAction.WATCH,
        max_weight_cap=0.05,
        fragility_score=42.5,
        band="MODERATE",
        veto_reasons=[],
        warnings=["Receivables grew faster than revenue"],
        triggered_rules=["AR_GROWTH_SPIKE"],
        combo_triggers=[],
    )
    aug_gate = GateResult(
        action=GateAction.REDUCE,
        max_weight_cap=0.025,
        fragility_score=58.0,
        band="ELEVATED",
        veto_reasons=[],
        warnings=["Receivables grew faster than revenue", "Exchange inquiry letter"],
        triggered_rules=["AR_GROWTH_SPIKE", "INQUIRY_LETTER"],
        combo_triggers=["AR_PLUS_INQUIRY"],
    )
    normalized = NormalizedFinancials(
        clean_unrestricted_cash=2_900.0,
        clean_debt=1_630.0,
        clean_net_debt=-1_270.0,
        clean_nopat=1_350.0,
        clean_fcf=1_120.0,
        clean_invested_capital=6_430.0,
        clean_roic=0.21,
        clean_tangible_equity=7_590.0,
        maintenance_capex=310.0,
        adjustments=[
            AdjustmentAuditEntry(
                slot="cash",
                line_item="restricted_cash",
                raw_value=3_200.0,
                adjustment_amount=-300.0,
                clean_value=2_900.0,
                source="annual_report_note_1",
                rationale="Exclude restricted deposits",
                overridden_heuristic=True,
            )
        ],
        archetype_supported=True,
        notes=["Industrial archetype normalization applied"],
    )
    expectations = ExpectationsValuation(
        clean_asset_floor_per_share=12.4,
        clean_epv_per_share=24.8,
        clean_epv_band=epv_band if epv_band is not None else {"low": 21.0, "mid": 24.8, "high": 28.6},
        implied_5y_fcf_cagr=0.085,
        base_rate_probability=0.42,
        base_rate_sample_size=318,
        regime_label="REASONABLE_GROWTH",
        wacc_used=0.085,
        margin_of_safety_pct=0.15,
        notes=["Within historical base-rate distribution"],
    )
    return FundamentalVerdict(
        instrument_id="CN:600519",
        symbol="600519.SH",
        name="Example Industrial Co",
        as_of="2025-05-01",
        decision_at="2025-05-01T09:30:00+08:00",
        archetype=AccountingArchetype.INDUSTRIAL.value,
        quant_only_gate=quant_gate,
        augmented_gate=aug_gate,
        normalized=normalized,
        expectations=expectations,
        data_lineage=data_lineage
        if data_lineage is not None
        else {"source": "lixinger", "periods": ["2023-12-31", "2024-12-31"]},
        deterministic_hash=deterministic_hash,
    )


def test_zero_pollution_imports() -> None:
    forbidden = {
        "matplotlib",
        "mcp",
        "requests",
        "akshare",
        "presentation",
        "agent_bridge",
        "providers",
    }
    core_dir = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "equity_valuation_risk"
        / "core"
    )
    py_files = list(core_dir.glob("*.py"))
    assert py_files, "Expected Python files in core/"

    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top_pkg = alias.name.split(".")[0]
                    assert top_pkg not in forbidden, f"Forbidden import {alias.name} in {py_file.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                top_pkg = node.module.split(".")[0]
                assert top_pkg not in forbidden, f"Forbidden import {node.module} in {py_file.name}"


def test_ledger_roundtrip_serialization() -> None:
    period_1 = _sample_period(
        report_period="2023-12-31",
        published_date="2024-04-15",
        known_at="2024-04-16",
        audit_opinion=AuditOpinionType.UNQUALIFIED_WITH_EMPHASIS,
    )
    period_2 = _sample_period(
        report_period="2024-12-31",
        published_date="2025-04-20",
        known_at="2025-04-21",
        audit_opinion=AuditOpinionType.QUALIFIED,
    )
    gov = GovernanceSnapshot(
        pledge_ratio_pct=18.5,
        pledge_near_liquidation_pct=2.1,
        lockup_unlock_30d_pct=1.2,
        lockup_unlock_90d_pct=4.8,
        lockup_unlock_adv_multiple=3.5,
        major_holder_reduction_pct=1.0,
        inquiry_letters=[{"date": "2025-03-01", "topic": "Receivables"}],
        regulatory_measures=[{"date": "2025-02-10", "type": "Warning"}],
        auditor_changed_recently=True,
        is_st=False,
        delist_risk_flags=[],
        price_drawdown_60d_pct=-14.2,
    )
    market = MarketSnapshot(
        as_of="2025-05-01",
        price=21.5,
        shares_outstanding=600.0,
        market_cap=12_900.0,
        float_market_cap=10_500.0,
        pe_ttm=9.2,
        pb=1.68,
        ps_ttm=1.29,
        adv_20d=180.0,
        risk_free_rate_10y=0.022,
        sw_l3_industry="Special Equipment",
        sw_l3_code="850731",
    )
    ledger = CanonicalFinancialLedger(
        instrument_id="CN:600519",
        symbol="600519.SH",
        name="Example Industrial Co",
        market="CN",
        as_of="2025-05-01",
        archetype=AccountingArchetype.CONTRACT_HEAVY,
        periods=[period_1, period_2],
        governance=gov,
        market_data=market,
        data_sources=["lixinger", "cninfo"],
    )

    payload = ledger.to_dict()
    assert payload["archetype"] == "CONTRACT_HEAVY"
    assert payload["periods"][0]["audit_opinion"] == "UNQUALIFIED_WITH_EMPHASIS"

    encoded = json.dumps(payload)
    rehydrated = CanonicalFinancialLedger.from_dict(json.loads(encoded))

    assert rehydrated == ledger
    assert isinstance(rehydrated.archetype, AccountingArchetype)
    assert rehydrated.archetype is AccountingArchetype.CONTRACT_HEAVY
    assert isinstance(rehydrated.periods[0].audit_opinion, AuditOpinionType)
    assert rehydrated.periods[0].audit_opinion is AuditOpinionType.UNQUALIFIED_WITH_EMPHASIS
    assert rehydrated.periods[1].audit_opinion is AuditOpinionType.QUALIFIED


def test_pit_periods_strict_filtering_and_chronological_order() -> None:
    p_2022 = _sample_period(report_period="2022-12-31", published_date="2023-04-10", known_at="2023-04-10")
    p_2023 = _sample_period(report_period="2023-12-31", published_date="2024-04-15", known_at="2024-04-15")
    p_2024_q1 = _sample_period(report_period="2024-03-31", published_date="2024-04-30", known_at="2024-04-30")
    p_2024_fy = _sample_period(report_period="2024-12-31", published_date="2025-04-20", known_at="2025-04-20")
    p_unknown = _sample_period(report_period="2021-12-31", published_date="", known_at="")

    # Intentionally unsorted input
    ledger = CanonicalFinancialLedger(
        instrument_id="CN:000001",
        symbol="000001.SZ",
        name="PIT Test Corp",
        as_of="2024-04-30",
        periods=[p_2024_fy, p_2023, p_unknown, p_2024_q1, p_2022],
    )

    # Uses ledger.as_of = "2024-04-30": includes <= 2024-04-30, excludes 2025-04-20 and empty known_at
    pit_default = ledger.pit_periods()
    assert [p.report_period for p in pit_default] == ["2022-12-31", "2023-12-31", "2024-03-31"]

    # Explicit override before Q1 publication
    pit_earlier = ledger.pit_periods(as_of="2024-04-29")
    assert [p.report_period for p in pit_earlier] == ["2022-12-31", "2023-12-31"]

    # Explicit override after FY2024 publication
    pit_later = ledger.pit_periods(as_of="2025-05-01")
    assert [p.report_period for p in pit_later] == [
        "2022-12-31",
        "2023-12-31",
        "2024-03-31",
        "2024-12-31",
    ]

    # Empty effective as_of returns empty list (no look-ahead leak)
    ledger_no_as_of = CanonicalFinancialLedger(
        instrument_id="CN:000001",
        symbol="000001.SZ",
        name="PIT Test Corp",
        as_of="",
        periods=[p_2022, p_2023],
    )
    assert ledger_no_as_of.pit_periods() == []


def test_verdict_roundtrip_and_deterministic_hash() -> None:
    verdict_a = _sample_verdict(
        data_lineage={"source": "lixinger", "periods": ["2023-12-31", "2024-12-31"]},
        epv_band={"low": 21.0, "mid": 24.8, "high": 28.6},
        deterministic_hash="",
    )
    # Different key insertion order and different deterministic_hash value
    verdict_b = _sample_verdict(
        data_lineage={"periods": ["2023-12-31", "2024-12-31"], "source": "lixinger"},
        epv_band={"high": 28.6, "low": 21.0, "mid": 24.8},
        deterministic_hash="stale-hash-value",
    )

    hash_a = verdict_a.compute_hash()
    hash_b = verdict_b.compute_hash()

    assert len(hash_a) == 64
    assert hash_a == hash_b

    verdict_a.deterministic_hash = hash_a
    assert verdict_a.compute_hash() == hash_a

    # Round-trip through JSON
    raw_json = json.dumps(verdict_a.to_dict())
    rehydrated = FundamentalVerdict.from_dict(json.loads(raw_json))

    assert rehydrated == verdict_a
    assert isinstance(rehydrated.quant_only_gate.action, GateAction)
    assert rehydrated.quant_only_gate.action is GateAction.WATCH
    assert rehydrated.augmented_gate.action is GateAction.REDUCE
    assert rehydrated.compute_hash() == hash_a

    # Mutating a substantive field changes the hash
    rehydrated.expectations.wacc_used = 0.09
    assert rehydrated.compute_hash() != hash_a
