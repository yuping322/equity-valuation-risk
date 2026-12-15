"""Presentation layer for FundamentalVerdict reports, IC research memos, and charts.

Consumes only serialized payloads (or objects exposing ``.to_dict()``), keeping
rendering decoupled from ``core/`` internals.
"""

from __future__ import annotations

from equity_valuation_risk.presentation.charts import (
    plot_accounting_bridge,
    plot_expectations_margin,
)
from equity_valuation_risk.presentation.markdown_report import (
    render_verdict_markdown,
)
from equity_valuation_risk.presentation.research_memo import (
    render_case_memo,
    render_research_memo,
)

__all__ = [
    "plot_accounting_bridge",
    "plot_expectations_margin",
    "render_case_memo",
    "render_research_memo",
    "render_verdict_markdown",
]
