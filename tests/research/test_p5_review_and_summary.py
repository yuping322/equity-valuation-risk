"""P5 acceptance tests: pre-guidance vs pre-official forecast tracking, review checklist, and §7.1 Chinese summary."""

from __future__ import annotations

import json

from equity_valuation_risk.core.ledger import (
    CanonicalFinancialLedger,
    FinancialPeriod,
    GovernanceSnapshot,
    MarketSnapshot,
)
from equity_valuation_risk.research.monitoring import (
    IndicatorObservation,
    ObservationOutcome,
    ThesisIndicator,
    ThesisRecord,
    evaluate_thesis_indicator,
)
from equity_valuation_risk.research.review import (
    LockedForecastComparison,
    generate_review_checklist,
    render_one_page_summary_zh,
)
from equity_valuation_risk.research.snapshot import (
    ResearchRequest,
    build_research_snapshot,
)


def test_p5_pre_guidance_vs_pre_official_checklist_and_chinese_summary() -> None:
    """Verify §9.2 forecast separation, review checklist flagging, and §7.1 5-section Chinese summary."""
    # 1. Pre-guidance vs pre-official vs actual (§9.2)
    fc_comp = LockedForecastComparison(
        report_period="2025FY",
        metric="operating_profit",
        pre_guidance_forecast=150.0,
        pre_official_forecast=115.0,
        guidance_range=(110.0, 120.0),
        actual_value=112.0,
    )
    fc_dict = fc_comp.to_dict()
    assert fc_dict["pre_guidance_error"] == -38.0
    assert fc_dict["pre_official_error"] == -3.0

    # 2. Thesis monitoring + review checklist
    ind = ThesisIndicator("capex_ratio", "capex_to_revenue", "FY", "<=", 0.08, consecutive_periods_required=2)
    thesis = ThesisRecord(
        thesis_id="th-001",
        instrument_id="CN:600888",
        claim="扩产结束后连续两年资本开支占收入<=8%",
        owner="研究员A",
        expires_at="2026-04-30",
        indicators=(ind,),
    )
    ev = evaluate_thesis_indicator(
        ind,
        [
            IndicatorObservation("2024-12-31", "FY", 0.13),
            IndicatorObservation("2025-06-30", "H1", 0.14),
            IndicatorObservation("2025-12-31", "FY", 0.12),
        ],
    )
    assert ev.outcome == ObservationOutcome.FORCED_REVIEW

    checklist = generate_review_checklist(
        as_of="2026-05-01",
        theses=[thesis],
        evaluations=[ev],
        open_investigations=[{"priority": "HIGH", "title": "核查在建工程转固节奏", "owner": "研究员A", "due_at": "2026-05-10"}],
        forecast_comparisons=[fc_comp],
    )
    assert len(checklist["expired_theses"]) == 1
    assert len(checklist["flagged_indicators"]) == 1
    assert len(checklist["large_forecast_errors"]) == 1
    assert len(checklist["pending_investigations"]) == 1
    assert checklist["total_action_items"] == 4
    json.dumps(checklist, allow_nan=False)

    # 3. §7.1 one-page Chinese summary from ResearchSnapshot
    ledger = CanonicalFinancialLedger(
        instrument_id="CN:600888",
        symbol="600888.SH",
        name="示例制造",
        as_of="2026-05-01",
        periods=[
            FinancialPeriod(
                report_period="2025FY",
                published_date="2026-04-20",
                known_at="2026-04-20",
                revenue=1000.0,
                operating_profit=112.0,
                net_profit_parent=84.0,
                deducted_net_profit=84.0,
                ocf=95.0,
                capex=120.0,
                da=40.0,
                monetary_funds=200.0,
                cash_and_equivalents_end=200.0,
                interest_income=4.0,
                parent_equity=600.0,
                total_assets=900.0,
                total_liabilities=300.0,
            )
        ],
        market_data=MarketSnapshot(
            as_of="2026-05-01",
            price=10.0,
            shares_outstanding=100.0,
            market_cap=1000.0,
            risk_free_rate_10y=0.022,
        ),
        governance=GovernanceSnapshot(),
    )
    snap = build_research_snapshot(
        ResearchRequest(instrument_id="CN:600888", decision_at="2026-05-01T16:00:00+08:00"),
        ledger,
        investigations=[{"priority": "HIGH", "title": "核查在建工程转固节奏", "owner": "研究员A", "due_at": "2026-05-10"}],
        thesis_evaluations=[ev.to_dict()],
    )
    summary_zh = render_one_page_summary_zh(snap, forecast_comparisons=[fc_comp])
    for heading in (
        "## 1. 发生了什么",
        "## 2. 盈利是否可靠",
        "## 3. 价值如何变化",
        "## 4. 哪些假设需要修订",
        "## 5. 接下来查什么",
    ):
        assert heading in summary_zh
    assert "核查在建工程转固节奏" in summary_zh
    assert "预告前预测 150.00" in summary_zh
