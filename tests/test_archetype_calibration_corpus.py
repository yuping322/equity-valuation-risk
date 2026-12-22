"""Offline five-archetype calibration benchmark & thesis-falsifier closed-loop tests.

Verifies clean separation across the 5 canonical equity research archetypes:
1. Fraud / distressed trap (high pledge + OCF/NI divergence + qualified audit -> VETO / Grade D)
2. Cyclical peak-earnings trap (commodity margin 2.5x 5Y median -> mid_cycle_dcf + peak warning + haircut)
3. High-SBC OCF-backed growth (low GAAP EBIT margin, strong OCF margin & growth -> growth preserved)
4. One-time non-cash impairment distortion (negative GAAP EBIT, healthy OCF & history -> anchored to mid-cycle)
5. High-quality compounder (high margin, OCF > NI, clean audit, low leverage -> PASS / Grade A/B)

Plus end-to-end verification of Pillar 4:
- ``research/monitoring.py`` Hard Falsifiers mounted inside ``recurring_runner.py`` ->
  ``snapshot_diff.py`` -> Markdown Section 6 change alert.
"""
from __future__ import annotations

import json
from pathlib import Path

from equity_valuation_risk.core.gate.engine import evaluate_gate
from equity_valuation_risk.core.ledger import (
    AuditOpinionType,
    CanonicalFinancialLedger,
    FinancialPeriod,
    GovernanceSnapshot,
    MarketDataSnapshot,
)
from equity_valuation_risk.deep_research.bridge import ledger_to_fqe_facts
from equity_valuation_risk.deep_research.fqe import evaluate_fqe
from equity_valuation_risk.deep_research.kill_switch import aggregate_kill_switch
from equity_valuation_risk.deep_research.recurring_runner import run_recurring_snapshot
from equity_valuation_risk.research.monitoring import (
    ThesisIndicator,
    ThesisRecord,
    save_thesis_ledger,
)
from equity_valuation_risk.valuation.adapters.data_builder import build_valuation_input
from equity_valuation_risk.valuation.core.model_router import (
    compute_mid_cycle_normalized_target,
    resolve_valuation_route,
)


def test_archetype_1_fraud_and_distress_trap_triggers_veto() -> None:
    """Archetype 1: High pledge + adverse/qualified audit + OCF/NI divergence must VETO."""
    periods = [
        FinancialPeriod(
            report_period=f"{yr}-12-31",
            published_date=f"{yr + 1}-04-15",
            known_at=f"{yr + 1}-04-15",
            revenue=1000.0 + i * 200.0,
            operating_profit=180.0 + i * 30.0,
            net_profit_parent=150.0 + i * 25.0,
            ocf=-80.0 - i * 20.0,
            accounts_receivable=400.0 + i * 250.0,
            monetary_funds=500.0,
            short_term_debt=600.0,
            long_term_debt=400.0,
            total_assets=2000.0,
            total_liabilities=1600.0,
            parent_equity=400.0,
            audit_opinion=AuditOpinionType.DISCLAIMER if yr == 2024 else AuditOpinionType.STANDARD_UNQUALIFIED,
        )
        for i, yr in enumerate((2022, 2023, 2024))
    ]
    ledger = CanonicalFinancialLedger(
        instrument_id="CN:000999",
        symbol="000999.SZ",
        name="FraudTrapCo",
        market="CN",
        as_of="2025-05-01",
        periods=periods,
        governance=GovernanceSnapshot(pledge_ratio_pct=78.0, auditor_changed_recently=True, is_st=True),
        market_data=MarketDataSnapshot(as_of="2025-05-01", price=5.0, shares_outstanding=100.0, market_cap=500.0),
    )
    quant_gate, _ = evaluate_gate(ledger)
    assert quant_gate.action.value == "VETO"

    facts = ledger_to_fqe_facts(ledger.to_dict(), decision_at="2025-05-01")
    facts["as_of_date"] = "2025-05-01"
    fqe_res = evaluate_fqe(facts)
    ks = aggregate_kill_switch(fqe_verdict=fqe_res.get("verdict"), evr_gate=quant_gate)
    assert ks["action"] == "VETO"


def test_archetype_2_cyclical_peak_earnings_triggers_mid_cycle_haircut() -> None:
    """Archetype 2: Commodity cyclical at 2.5x 5Y median margin routes to mid_cycle_dcf with haircut."""
    route = resolve_valuation_route({"industry": "煤炭开采", "name": "PeakCoalCo", "symbol": "601088.SH"})
    assert route.primary_model == "mid_cycle_dcf"

    mc = compute_mid_cycle_normalized_target(
        raw_target_price=50.0,
        current_margin=0.30,
        hist_margins=[0.10, 0.12, 0.11, 0.13, 0.30],
    )
    assert mc["applicable"] is True
    assert mc["peak_cycle_warning"] is True
    assert mc["peak_ratio"] >= 2.0
    assert mc["mid_cycle_target_price"] < 30.0


def test_archetype_3_high_sbc_ocf_backed_growth_not_crushed_as_distressed() -> None:
    """Archetype 3: SaaS/tech with low GAAP EBIT margin but >=20% OCF margin & high growth."""
    bundle = {
        "provider": "eastmoney_global",
        "symbol": "CRWD",
        "market": "US",
        "currency": "USD",
        "industry_name": "Application Software",
        "profile": {"name": "CloudSecCo", "total_shares": 250_000_000},
        "latest_candle": {"date": "2025-04-30", "close": 300.0},
        "fs_history": [
            {"date": "2022-12-31", "revenue": 1.5e9, "ebit": -0.05e9, "net_income": -0.04e9, "operating_cash_flow": 0.45e9, "capex": 0.08e9, "da": 0.06e9, "cash": 2.0e9, "long_term_debt": 0.7e9, "book_value": 1.2e9},
            {"date": "2023-12-31", "revenue": 2.2e9, "ebit": 0.02e9, "net_income": 0.05e9, "operating_cash_flow": 0.70e9, "capex": 0.10e9, "da": 0.08e9, "cash": 2.8e9, "long_term_debt": 0.7e9, "book_value": 1.8e9},
            {"date": "2024-12-31", "revenue": 3.1e9, "ebit": 0.08e9, "net_income": 0.12e9, "operating_cash_flow": 1.05e9, "capex": 0.12e9, "da": 0.10e9, "cash": 3.5e9, "long_term_debt": 0.7e9, "book_value": 2.5e9},
        ],
        "peers_raw": [],
    }
    val_in = build_valuation_input(bundle)
    notes = " ".join(val_in.get("source_notes") or [])
    assert "HIGH_SBC_OCF_BACKED_GROWTH" in notes
    assert val_in["assumptions"]["revenue_growth"][0] >= 0.06


def test_archetype_4_one_time_non_cash_impairment_reanchors_to_mid_cycle() -> None:
    """Archetype 4: Negative GAAP EBIT from one-time impairment while OCF & history stay healthy."""
    bundle = {
        "provider": "eastmoney_global",
        "symbol": "KHC",
        "market": "US",
        "currency": "USD",
        "industry_name": "Packaged Foods",
        "profile": {"name": "StapleFoodCo", "total_shares": 1_200_000_000},
        "latest_candle": {"date": "2025-04-30", "close": 32.0},
        "fs_history": [
            {"date": "2021-12-31", "revenue": 26.0e9, "ebit": 4.2e9, "net_income": 2.5e9, "operating_cash_flow": 4.0e9, "capex": 0.9e9, "da": 0.9e9, "cash": 2.0e9, "long_term_debt": 20.0e9, "book_value": 49.0e9},
            {"date": "2022-12-31", "revenue": 26.5e9, "ebit": 4.5e9, "net_income": 2.7e9, "operating_cash_flow": 4.1e9, "capex": 0.9e9, "da": 0.9e9, "cash": 1.8e9, "long_term_debt": 19.5e9, "book_value": 49.5e9},
            {"date": "2023-12-31", "revenue": 26.6e9, "ebit": 4.6e9, "net_income": 2.8e9, "operating_cash_flow": 4.2e9, "capex": 1.0e9, "da": 0.9e9, "cash": 1.7e9, "long_term_debt": 19.0e9, "book_value": 50.0e9},
            {"date": "2024-12-31", "revenue": 26.0e9, "ebit": -1.2e9, "net_income": -1.5e9, "operating_cash_flow": 3.9e9, "capex": 1.0e9, "da": 0.9e9, "cash": 1.6e9, "long_term_debt": 19.0e9, "book_value": 47.0e9},
        ],
        "peers_raw": [],
    }
    val_in = build_valuation_input(bundle)
    notes = " ".join(val_in.get("source_notes") or [])
    assert "IMPAIRMENT_OR_NON_CASH_EBIT_DISTORTION" in notes
    assert val_in["assumptions"]["ebit_margin"][0] >= 0.05


def test_archetype_5_quality_compounder_passes_cleanly() -> None:
    """Archetype 5: Steady high-margin, cash-generative compounder -> PASS + Grade A/B."""
    periods = [
        FinancialPeriod(
            report_period=f"{yr}-12-31",
            published_date=f"{yr + 1}-04-01",
            known_at=f"{yr + 1}-04-01",
            revenue=1000.0 * (1.12 ** i),
            gross_profit=720.0 * (1.12 ** i),
            operating_profit=450.0 * (1.12 ** i),
            net_profit_parent=350.0 * (1.12 ** i),
            deducted_net_profit=345.0 * (1.12 ** i),
            ocf=390.0 * (1.12 ** i),
            capex=40.0 * (1.12 ** i),
            accounts_receivable=20.0,
            inventory=120.0,
            monetary_funds=800.0 * (1.12 ** i),
            short_term_debt=0.0,
            long_term_debt=0.0,
            total_assets=1800.0 * (1.12 ** i),
            total_liabilities=300.0 * (1.12 ** i),
            parent_equity=1500.0 * (1.12 ** i),
            audit_opinion=AuditOpinionType.STANDARD_UNQUALIFIED,
        )
        for i, yr in enumerate((2021, 2022, 2023, 2024))
    ]
    ledger = CanonicalFinancialLedger(
        instrument_id="CN:600519",
        symbol="600519.SH",
        name="CompounderCo",
        market="CN",
        as_of="2025-05-01",
        periods=periods,
        governance=GovernanceSnapshot(pledge_ratio_pct=0.0, auditor_changed_recently=False, is_st=False),
        market_data=MarketDataSnapshot(as_of="2025-05-01", price=1500.0, shares_outstanding=12.56, market_cap=18840.0),
    )
    quant_gate, _ = evaluate_gate(ledger)
    assert quant_gate.action.value == "PASS"

    facts = ledger_to_fqe_facts(ledger.to_dict(), decision_at="2025-05-01")
    facts["as_of_date"] = "2025-05-01"
    fqe_res = evaluate_fqe(facts)
    grade = (fqe_res.get("verdict") or {}).get("verdict", {}).get("grade")
    assert grade in ("A", "B")


def test_pillar4_recurring_runner_evaluates_thesis_hard_falsifiers_end_to_end(tmp_path: Path) -> None:
    """Pillar 4 closed loop: thesis_ledger Hard Falsifier breach surfaces in snapshot, diff & Markdown."""
    case_dir = tmp_path / "cases" / "600519_SH"
    case_dir.mkdir(parents=True, exist_ok=True)
    snap_dir = tmp_path / "snapshots"

    # Ledger where gross_margin fell below 0.50 for 2 consecutive FYs (0.42 in 2023, 0.38 in 2024)
    ledger = CanonicalFinancialLedger(
        instrument_id="CN:600519",
        symbol="600519.SH",
        name="MoatTestCo",
        market="CN",
        as_of="2025-05-01",
        periods=[
            FinancialPeriod(
                report_period="2022-12-31", published_date="2023-04-01", known_at="2023-04-01",
                revenue=1000.0, gross_profit=600.0, operating_profit=350.0, net_profit_parent=280.0, ocf=300.0,
                monetary_funds=500.0, total_assets=1500.0, total_liabilities=300.0, parent_equity=1200.0,
                audit_opinion=AuditOpinionType.STANDARD_UNQUALIFIED,
            ),
            FinancialPeriod(
                report_period="2023-12-31", published_date="2024-04-01", known_at="2024-04-01",
                revenue=1050.0, gross_profit=441.0, operating_profit=250.0, net_profit_parent=200.0, ocf=210.0,
                monetary_funds=520.0, total_assets=1600.0, total_liabilities=320.0, parent_equity=1280.0,
                audit_opinion=AuditOpinionType.STANDARD_UNQUALIFIED,
            ),
            FinancialPeriod(
                report_period="2024-12-31", published_date="2025-04-01", known_at="2025-04-01",
                revenue=1100.0, gross_profit=418.0, operating_profit=220.0, net_profit_parent=180.0, ocf=190.0,
                monetary_funds=540.0, total_assets=1700.0, total_liabilities=340.0, parent_equity=1360.0,
                audit_opinion=AuditOpinionType.STANDARD_UNQUALIFIED,
            ),
        ],
        market_data=MarketDataSnapshot(as_of="2025-05-01", price=100.0, shares_outstanding=100.0, market_cap=10000.0),
    )
    (case_dir / "ledger.json").write_text(json.dumps(ledger.to_dict()), encoding="utf-8")

    # Mount a Hard Falsifier thesis_ledger.json: gross_margin >= 0.50 for 2 consecutive FYs
    thesis = ThesisRecord(
        thesis_id="th_moat_001",
        instrument_id="CN:600519",
        claim="Pricing power & gross margin >= 50%",
        owner="analyst",
        expires_at="2027-12-31",
        indicators=(
            ThesisIndicator(
                indicator_id="ind_gm_floor",
                metric="gross_margin",
                period_basis="FY",
                operator=">=",
                threshold=0.50,
                consecutive_periods_required=2,
                is_hard_falsifier=True,
            ),
        ),
    )
    save_thesis_ledger(case_dir, thesis)

    res = run_recurring_snapshot(
        ledger_dirs=[tmp_path / "cases"],
        snapshot_dir=snap_dir,
        as_of="2025-05-01",
        refresh_cn_interim=False,
        refresh_global_interim=False,
        refresh_live_prices=False,
    )
    assert res["total_stocks"] == 1
    falsifications = res["diff"]["thesis_falsifications"]
    assert len(falsifications) == 1
    assert falsifications[0]["symbol"] == "600519.SH"
    assert falsifications[0]["curr_thesis_state"] == "FALSIFIED_DOWNGRADE"
    assert any("ind_gm_floor" in t for t in falsifications[0]["thesis_triggers"])
    assert "## 6. 核心投资逻辑证伪与跟踪指标预警（1）" in res["diff_markdown"]
    assert "FALSIFIED_DOWNGRADE" in res["diff_markdown"]
