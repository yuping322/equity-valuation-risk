"""Pure deterministic capital allocation and dividend sustainability rules."""

from __future__ import annotations

from equity_valuation_risk.core.capital_allocation.dividend_quality import (
    AnnualCapitalFlowPoint,
    CapitalAllocationAlert,
    DividendQualityReport,
    evaluate_dividend_quality,
)

__all__ = [
    "AnnualCapitalFlowPoint",
    "CapitalAllocationAlert",
    "DividendQualityReport",
    "evaluate_dividend_quality",
]
