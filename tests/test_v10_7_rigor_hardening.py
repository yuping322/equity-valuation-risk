"""v10.7 rigor hardening regression tests covering all 5 institutional audit fixes."""

from __future__ import annotations

import json
from pathlib import Path

from equity_valuation_risk.core.gate.engine import evaluate_gate
from equity_valuation_risk.core.ledger import (
    AccountingArchetype,
    CanonicalFinancialLedger,
    FinancialPeriod,
)
from equity_valuation_risk.core.pipeline import evaluate_ledger
from equity_valuation_risk.deep_research.bridge import ledger_to_fqe_facts
from equity_valuation_risk.deep_research.fqe import run_fqe
from equity_valuation_risk.presentation.research_memo import render_research_memo
from equity_valuation_risk.valuation.adapters.data_builder import build_valuation_input


def test_catl_q3_single_quarter_ocf_cliff_and_wc_surge_penalize_cash_quality(tmp_path: Path) -> None:
    """Reproduces CATL 2026Q3: cumulative 9M OCF stays positive (616B), but Q3 standalone OCF=14B vs NI=212B."""
    ledger = CanonicalFinancialLedger(
        instrument_id="300750.SZ",
        symbol="300750.SZ",
        name="宁德时代",
        as_of="2026-12-16",
        archetype=AccountingArchetype.INDUSTRIAL,
        periods=[
            FinancialPeriod(
                report_period="2024-12-31",
                published_date="2025-03-15",
                known_at="2025-03-15",
                revenue=3620e8,
                net_profit_parent=507e8,
                ocf=969e8,
                capex=310e8,
                monetary_funds=2800e8,
                accounts_receivable=640e8,
                inventory=600e8,
                total_assets=7500e8,
                parent_equity=2400e8,
            ),
            FinancialPeriod(
                report_period="2025-12-31",
                published_date="2026-03-15",
                known_at="2026-03-15",
                revenue=4237.02e8,
                net_profit_parent=722.01e8,
                ocf=1332.20e8,
                capex=350e8,
                monetary_funds=3200e8,
                accounts_receivable=764.03e8,
                inventory=945.26e8,
                total_assets=8600e8,
                parent_equity=2900e8,
            ),
            FinancialPeriod(
                report_period="2026-06-30",
                published_date="2026-08-25",
                known_at="2026-08-25",
                revenue=2769.17e8,
                net_profit_parent=432.84e8,
                ocf=602.17e8,
                capex=180e8,
                monetary_funds=3100e8,
                accounts_receivable=884.18e8,
                inventory=1308.19e8,
                total_assets=9000e8,
                parent_equity=3100e8,
            ),
            FinancialPeriod(
                report_period="2026-09-30",
                published_date="2026-10-25",
                known_at="2026-10-25",
                revenue=4421.37e8,
                net_profit_parent=645.30e8,
                ocf=616.25e8,
                capex=270e8,
                monetary_funds=3050e8,
                accounts_receivable=1129.12e8,
                inventory=1447.70e8,
                total_assets=9500e8,
                parent_equity=3300e8,
            ),
        ],
    )
    facts = ledger_to_fqe_facts(ledger, decision_at="2026-12-16")
    assert "latest_single_quarter" in facts
    sq = facts["latest_single_quarter"]
    assert sq["period"] == "2026Q3"
    assert abs(sq["operating_cash_flow"] - 14.08e8) < 1e6
    assert facts["latest_interim_period"]["ar_vs_fy_pct"] > 45.0
    assert facts["latest_interim_period"]["inv_vs_fy_pct"] > 50.0

    res = run_fqe(payload=facts, case_dir=tmp_path / "case_catl")
    rf_rules = {r["rule_id"] for r in res["red_flags"]["red_flags"]}
    assert "fq_interim_002" in rf_rules
    assert "fq_interim_003" in rf_rules
    # Cash quality MUST be penalized below 1.00 (capped <= 0.65)
    assert res["verdict"]["scores"]["cash_quality"] <= 0.65


def test_financial_bank_gate_caps_weight_and_memo_hides_industrial_roic() -> None:
    """Banks must NOT get 100% max_weight_cap or print 0.0% ROIC/FCF as industrial pass."""
    bank_ledger = CanonicalFinancialLedger(
        instrument_id="601658.SH",
        symbol="601658.SH",
        name="邮储银行",
        as_of="2026-05-01",
        archetype=AccountingArchetype.FINANCIAL,
        periods=[
            FinancialPeriod(
                report_period="2025-12-31",
                published_date="2026-03-30",
                known_at="2026-03-30",
                revenue=3450e8,
                net_profit_parent=865e8,
                ocf=1200e8,
                total_assets=170000e8,
                total_liabilities=160000e8,
                parent_equity=10000e8,
            )
        ],
    )
    q_gate, a_gate = evaluate_gate(bank_ledger, decision_at="2026-05-01")
    assert q_gate.max_weight_cap <= 0.05
    assert a_gate.max_weight_cap <= 0.05
    assert any("FINANCIAL_LIMITED_SCOPE" in w for w in q_gate.warnings)

    verdict = evaluate_ledger(bank_ledger, decision_at="2026-05-01").to_dict()
    memo = render_research_memo(evr_verdict=verdict)
    assert "基本面研究工作底稿（Model Draft）" in memo
    assert "金融分型不适用" in memo
    assert "| Clean ROIC |" not in memo


def test_cyclical_peak_triggers_trough_25th_percentile_stress() -> None:
    """Peak-cycle aluminum/commodity margin must be pulled down by trough 25th-pct stress."""
    bundle = {
        "provider": "akshare",
        "symbol": "000807.SZ",
        "name": "云铝股份",
        "market": "CN",
        "currency": "CNY",
        "industry_name": "有色金属-铝",
        "current_price": 15.0,
        "shares": 34.68e8,
        "market_cap": 520.2e8,
        "fs_history": [
            {"date": "2021-12-31", "revenue": 400e8, "ebit": 32e8, "net_income": 25e8, "ocf": 40e8, "capex": 15e8, "total_assets": 400e8, "total_liabilities": 200e8, "book_value": 200e8, "cash": 50e8, "short_debt": 20e8, "long_debt": 50e8},
            {"date": "2022-12-31", "revenue": 450e8, "ebit": 45e8, "net_income": 35e8, "ocf": 55e8, "capex": 16e8, "total_assets": 420e8, "total_liabilities": 190e8, "book_value": 230e8, "cash": 60e8, "short_debt": 15e8, "long_debt": 40e8},
            {"date": "2023-12-31", "revenue": 430e8, "ebit": 43e8, "net_income": 39e8, "ocf": 52e8, "capex": 14e8, "total_assets": 430e8, "total_liabilities": 170e8, "book_value": 260e8, "cash": 70e8, "short_debt": 10e8, "long_debt": 30e8},
            {"date": "2024-12-31", "revenue": 540e8, "ebit": 65e8, "net_income": 50e8, "ocf": 70e8, "capex": 18e8, "total_assets": 460e8, "total_liabilities": 150e8, "book_value": 310e8, "cash": 90e8, "short_debt": 8e8, "long_debt": 20e8},
            {"date": "2025-12-31", "revenue": 650e8, "ebit": 145e8, "net_income": 116e8, "ocf": 135e8, "capex": 20e8, "total_assets": 520e8, "total_liabilities": 130e8, "book_value": 390e8, "cash": 150e8, "short_debt": 5e8, "long_debt": 10e8},
        ],
    }
    val_in = build_valuation_input(bundle)
    m_sched = val_in["assumptions"]["ebit_margin"]
    # LTM EBIT margin is 145/650 = 22.3%; trough stress must compress terminal margin well below 15%
    assert m_sched[-1] < 0.14
    notes = " ".join(val_in.get("source_notes") or [])
    assert "历史25分位低谷压测" in notes


def test_memo_formats_2dec_valuation_range_and_flags_secondary_media_sources() -> None:
    memo = render_research_memo(
        subject={"ticker": "300750.SZ", "name": "宁德时代", "as_of_date": "2026-12-16"},
        valuation_summary={
            "market_outputs": {
                "current_price": 206.16,
                "target_price": 473.73082180551256,
                "upside": 1.2979,
                "currency": "CNY",
            }
        },
        fq_verdict={"source": "新浪财经 / 格隆汇"},
    )
    assert "473.73082180551256" not in memo
    assert "`473.73`" in memo
    assert "None%" not in memo
    assert "敏感性估值区间（Bear / Base / Bull）" in memo
    assert "高敏感度提示" in memo
    assert "二级转载信源警示" in memo
