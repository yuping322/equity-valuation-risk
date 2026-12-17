"""P1 acceptance tests: footnote evidence traceability, override-not-stack, and anti-double-deduction."""

from __future__ import annotations

import pytest

from equity_valuation_risk.agent_bridge.facts_schema import (
    AccountingFootnoteFact,
    SourceTier,
    validate_fact_bundle,
)
from equity_valuation_risk.core.ledger import (
    CanonicalFinancialLedger,
    FinancialPeriod,
    GovernanceSnapshot,
    MarketSnapshot,
)
from equity_valuation_risk.core.pipeline import evaluate_ledger
from equity_valuation_risk.presentation.markdown_report import render_verdict_markdown


def _base_ledger() -> CanonicalFinancialLedger:
    return CanonicalFinancialLedger(
        instrument_id="CN:600888",
        symbol="600888.SH",
        name="Demo Precision Mfg",
        as_of="2025-05-01",
        periods=[
            FinancialPeriod(
                report_period="2024FY",
                published_date="2025-04-20",
                known_at="2025-04-20",
                revenue=1000.0,
                operating_profit=200.0,
                net_profit_parent=150.0,
                deducted_net_profit=130.0,
                ocf=160.0,
                capex=30.0,
                da=25.0,
                monetary_funds=500.0,
                cash_and_equivalents_end=350.0,
                interest_income=2.0,  # 0.4% yield + elevated ST debt -> heuristic cash penalty = 150
                short_term_debt=200.0,
                noncurrent_liab_1y=0.0,
                long_term_debt=50.0,
                accounts_receivable=400.0,
                inventory=120.0,
                goodwill=0.0,
                total_assets=1400.0,
                total_liabilities=600.0,
                parent_equity=800.0,
                non_recurring_gain=20.0,
            ),
        ],
        market_data=MarketSnapshot(
            as_of="2025-05-01",
            price=12.0,
            shares_outstanding=100.0,
            market_cap=1200.0,
            risk_free_rate_10y=0.022,
        ),
        governance=GovernanceSnapshot(),
    )


def test_p1_cash_ar_non_recurring_traceability_and_no_double_deduction() -> None:
    """Verify all 3 P1 footnote slots: traceable to locator, override-not-stack, and duplicate-proof."""
    bundle = validate_fact_bundle(
        {
            "instrument_id": "CN:600888",
            "decision_at": "2025-05-01T16:00:00+08:00",
            "accounting_facts": [
                # 1. Restricted cash (duplicated intentionally to prove zero double deduction)
                AccountingFootnoteFact(
                    fact_type="restricted_cash_confirmed",
                    amount_cny=120.0,
                    published_at="2025-04-20T18:00:00+08:00",
                    known_at="2025-04-20T18:05:00+08:00",
                    source_tier=SourceTier.OFFICIAL_FILING,
                    source_url="https://www.cninfo.com.cn/finalpage/2025-04-20/123456.pdf",
                    evidence_quote="受限货币资金合计120元，系银行承兑汇票保证金。",
                    evidence_id="ev-cash-2024fy-01",
                    locator="2024年报/附注七(1) 货币资金/使用受限明细表",
                    period_end="2024-12-31",
                ),
                AccountingFootnoteFact(
                    fact_type="restricted_cash_confirmed",
                    amount_cny=120.0,
                    published_at="2025-04-20T18:00:00+08:00",
                    known_at="2025-04-20T18:05:00+08:00",
                    source_tier=SourceTier.OFFICIAL_FILING,
                    source_url="https://www.cninfo.com.cn/finalpage/2025-04-20/123456.pdf",
                    evidence_quote="受限货币资金合计120元，系银行承兑汇票保证金。",
                    evidence_id="ev-cash-2024fy-01",
                    locator="2024年报/附注七(1) 货币资金/使用受限明细表",
                    period_end="2024-12-31",
                ),
                # 2. AR impairment: gross 80, already provisioned 50 -> uncovered loss = 30 only
                AccountingFootnoteFact(
                    fact_type="ar_impairment_confirmed",
                    amount_cny=80.0,
                    already_provisioned_amount=50.0,
                    published_at="2025-04-20T18:00:00+08:00",
                    known_at="2025-04-20T18:05:00+08:00",
                    source_tier=SourceTier.OFFICIAL_FILING,
                    source_url="https://www.cninfo.com.cn/finalpage/2025-04-20/123456.pdf",
                    evidence_quote="单项计提坏账客户应收80元，已计提准备50元。",
                    evidence_id="ev-ar-2024fy-01",
                    locator="2024年报/附注七(5) 应收账款/单项计提坏账准备",
                    period_end="2024-12-31",
                ),
                # 3. Non-recurring gain: official verified 25 replaces ledger baseline 20 (NOT 20 + 25 = 45)
                AccountingFootnoteFact(
                    fact_type="government_subsidy_non_recurring",
                    amount_cny=25.0,
                    published_at="2025-04-20T18:00:00+08:00",
                    known_at="2025-04-20T18:05:00+08:00",
                    source_tier=SourceTier.OFFICIAL_FILING,
                    source_url="https://www.cninfo.com.cn/finalpage/2025-04-20/123456.pdf",
                    evidence_quote="计入当期损益的政府补助25元。",
                    evidence_id="ev-nr-2024fy-01",
                    locator="2024年报/非经常性损益项目及金额",
                    period_end="2024-12-31",
                ),
                # 4. Media rumor MUST NOT affect accounting adjustments
                AccountingFootnoteFact(
                    fact_type="restricted_cash_confirmed",
                    amount_cny=999.0,
                    published_at="2025-04-21T10:00:00+08:00",
                    known_at="2025-04-21T10:05:00+08:00",
                    source_tier=SourceTier.TIER1_FINANCIAL_MEDIA,
                    source_url="https://news.example.com/rumor",
                    evidence_quote="传闻存在大额资金受限。",
                    evidence_id="ev-media-rumor-01",
                ),
            ],
            "event_facts": [],
        },
        decision_at="2025-05-01T16:00:00+08:00",
    )

    verdict = evaluate_ledger(_base_ledger(), qualitative_facts=bundle.to_dict(), decision_at="2025-05-01")
    by_slot = {a.slot: a for a in verdict.normalized.adjustments}

    # 1. Restricted cash: 500 - 120 = 380 (NOT 500 - 240; heuristic 150 replaced and preserved)
    cash_adj = by_slot["cash_restriction"]
    assert cash_adj.source == "official_filing"
    assert cash_adj.overridden_heuristic is True
    assert cash_adj.adjustment_amount == pytest.approx(-120.0)
    assert cash_adj.clean_value == pytest.approx(380.0)
    assert cash_adj.replaced_amount == pytest.approx(150.0)
    assert "ev-cash-2024fy-01" in cash_adj.evidence_refs
    assert "附注七(1)" in cash_adj.evidence_locators[0]

    # 2. AR uncovered impairment: 80 - 50 = 30 deducted from tangible equity (800 - 30 = 770)
    ar_adj = by_slot["tangible_equity_asset_haircut"]
    assert ar_adj.source == "official_filing"
    assert ar_adj.overridden_heuristic is True
    assert ar_adj.adjustment_amount == pytest.approx(-30.0)
    assert ar_adj.clean_value == pytest.approx(770.0)
    assert "ev-ar-2024fy-01" in ar_adj.evidence_refs
    assert "附注七(5)" in ar_adj.evidence_locators[0]

    # 3. Non-recurring override: 200 - 25 = 175 (replaced ledger baseline 20 without stacking)
    nr_adj = by_slot["op_non_recurring_strip"]
    assert nr_adj.source == "official_filing"
    assert nr_adj.overridden_heuristic is True
    assert nr_adj.adjustment_amount == pytest.approx(-25.0)
    assert nr_adj.clean_value == pytest.approx(175.0)
    assert nr_adj.replaced_amount == pytest.approx(20.0)
    assert "ev-nr-2024fy-01" in nr_adj.evidence_refs

    # 4. Markdown report includes traceable evidence refs & locators
    md = render_verdict_markdown(verdict)
    assert "ev-cash-2024fy-01" in md
    assert "附注七(1)" in md
    assert "replaced=150.00" in md
