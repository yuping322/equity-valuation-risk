"""Presentation layer for FundamentalVerdict reports and charts.

Consumes only serialized ``FundamentalVerdict`` payloads (or objects exposing
``.to_dict()``), keeping rendering decoupled from ``core/`` internals.
"""

from __future__ import annotations

from equity_valuation_risk.presentation.charts import (
    plot_accounting_bridge,
    plot_expectations_margin,
)
from equity_valuation_risk.presentation.markdown_report import (
    render_verdict_markdown,
)

__all__ = [
    "plot_accounting_bridge",
    "plot_expectations_margin",
    "render_verdict_markdown",
]
