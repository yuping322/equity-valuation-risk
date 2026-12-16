"""Unit tests for pure deterministic dividend sustainability anti-trap rules."""

from __future__ import annotations

import json

from equity_valuation_risk.core.capital_allocation.dividend_quality import (
    AnnualCapitalFlowPoint,
    evaluate_dividend_quality,
)


def test_healthy_cash_cow_emits_zero_alerts() -> None:
    points = [
        AnnualCapitalFlowPoint(2023, 120.0, 20.0, 40.0, 90.0, 30.0, 10.0, 80.0, 100.0),
        AnnualCapitalFlowPoint(2024, 130.0, 20.0, 45.0, 100.0, 25.0, 10.0, 95.0, 100.0),
        AnnualCapitalFlowPoint(2025, 140.0, 20.0, 50.0, 110.0, 20.0, 10.0, 110.0, 98.0),
    ]
    report = evaluate_dividend_quality(points)
    assert report.alerts == ()
    assert report.consecutive_dividend_years == 3
    assert report.cumulative_3y_fcf_dividend_coverage is not None
    assert report.cumulative_3y_fcf_dividend_coverage > 2.0
    json.dumps(report.to_dict(), allow_nan=False)


def test_financing_funded_dividend_and_short_debt_divergence_alerts() -> None:
    points = [
        AnnualCapitalFlowPoint(2023, 50.0, 80.0, 30.0, 40.0, 100.0, 50.0, 60.0, 100.0),
        AnnualCapitalFlowPoint(2024, 40.0, 90.0, 30.0, 35.0, 150.0, 80.0, 50.0, 100.0),
        AnnualCapitalFlowPoint(2025, 30.0, 90.0, 30.0, 30.0, 210.0, 100.0, 40.0, 100.0),
    ]
    report = evaluate_dividend_quality(points)
    codes = {a.code for a in report.alerts}
    assert "financing_funded_dividend" in codes
    assert "weak_fcf_dividend_coverage" in codes
    assert "short_debt_dividend_divergence" in codes


def test_sharp_dividend_cut_after_streak() -> None:
    points = [
        AnnualCapitalFlowPoint(2022, 100.0, 20.0, 50.0, 80.0, 20.0, 10.0, 50.0, 100.0),
        AnnualCapitalFlowPoint(2023, 100.0, 20.0, 50.0, 80.0, 20.0, 10.0, 50.0, 100.0),
        AnnualCapitalFlowPoint(2024, 100.0, 20.0, 50.0, 80.0, 20.0, 10.0, 50.0, 100.0),
        AnnualCapitalFlowPoint(2025, 60.0, 20.0, 20.0, 40.0, 20.0, 10.0, 50.0, 100.0),
    ]
    report = evaluate_dividend_quality(points)
    assert any(a.code == "sharp_dividend_cut" for a in report.alerts)
