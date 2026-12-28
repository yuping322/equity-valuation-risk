#!/usr/bin/env python3
"""
Enhanced Markdown report sections appended to the base valuation report:
- Reverse DCF (Implied Growth & Implied WACC)
- 2D Sensitivity Matrices (WACC x Terminal Growth, Revenue Growth x EBIT Margin)
- Historical Valuation Percentile Anchor (5Y/10Y PE/PB/EV-EBITDA bands)
- Visual Chart Links (Football Field & Sensitivity Heatmap)
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional


def _fmt_pct(val: Optional[float]) -> str:
    return "N/A" if val is None else f"{float(val)*100:.2f}%"


def _fmt_num(val: Optional[float]) -> str:
    return "N/A" if val is None else f"{float(val):,.2f}"


def render_analytics_markdown(
    summary: Dict[str, Any],
    football_field_filename: Optional[str] = None,
    heatmap_filename: Optional[str] = None,
) -> str:
    """Render Markdown sections for Reverse DCF, Sensitivity Matrices, Historical Anchor, and Charts."""
    lines: List[str] = []

    # 1. Reverse DCF
    rev = summary.get("reverse_dcf") or {}
    if rev.get("status") == "OK":
        lines.extend([
            "",
            "## Reverse DCF (Implied Market Expectations)",
            f"- Current Price: {_fmt_num(rev.get('current_price'))}",
            f"- Base Avg Revenue Growth: {_fmt_pct(rev.get('base_avg_revenue_growth'))}",
            f"- Implied Revenue CAGR: {_fmt_pct(rev.get('implied_revenue_cagr'))} ({rev.get('implied_revenue_cagr_status')})",
            f"- Growth Gap (Implied - Base): {_fmt_pct(rev.get('growth_gap_vs_base'))}",
            f"- Base WACC: {_fmt_pct(rev.get('base_wacc'))}",
            f"- Implied WACC: {_fmt_pct(rev.get('implied_wacc'))} ({rev.get('implied_wacc_status')})",
            f"- Interpretation: {rev.get('interpretation', '')}",
        ])

    # 2. 2D Sensitivity Matrices
    sens = summary.get("sensitivity") or {}
    if sens.get("status") == "OK":
        wt = sens.get("wacc_vs_terminal_growth") or {}
        w_axis = wt.get("wacc_axis") or []
        g_axis = wt.get("terminal_growth_axis") or []
        prices = wt.get("prices") or []
        if w_axis and g_axis and prices:
            lines.extend(["", "## Sensitivity Matrix: WACC × Terminal Growth (Per Share)"])
            header = "| WACC \\ g | " + " | ".join(f"{g*100:.2f}%" for g in g_axis) + " |"
            sep = "| :--- | " + " | ".join("---:" for _ in g_axis) + " |"
            lines.extend([header, sep])
            for i, w in enumerate(w_axis):
                row_cells = [f"{p:.2f}" if p is not None else "N/A" for p in prices[i]]
                lines.append(f"| **{w*100:.2f}%** | " + " | ".join(row_cells) + " |")

        gm = sens.get("growth_vs_margin") or {}
        gs_axis = gm.get("growth_shift_axis") or []
        ms_axis = gm.get("margin_shift_axis") or []
        gm_prices = gm.get("prices") or []
        if gs_axis and ms_axis and gm_prices:
            lines.extend(["", "## Sensitivity Matrix: Revenue Growth Shift × EBIT Margin Shift (Per Share)"])
            header = "| Growth Δ \\ Margin Δ | " + " | ".join(f"{m*100:+.0f}pct" for m in ms_axis) + " |"
            sep = "| :--- | " + " | ".join("---:" for _ in ms_axis) + " |"
            lines.extend([header, sep])
            for i, g in enumerate(gs_axis):
                row_cells = [f"{p:.2f}" if p is not None else "N/A" for p in gm_prices[i]]
                lines.append(f"| **{g*100:+.0f}pct** | " + " | ".join(row_cells) + " |")

    # 3. Historical Valuation Percentile Anchor
    hist = summary.get("historical_anchor") or {}
    if hist.get("status") == "OK":
        comp_range = hist.get("composite_price_range") or {}
        lines.extend([
            "",
            f"## Historical Valuation Anchor ({hist.get('window_years', 5)}Y Percentile)",
            f"- Average Percentile: P{hist.get('avg_percentile')}" if hist.get("avg_percentile") is not None else "- Average Percentile: N/A",
            f"- Regime: {hist.get('regime', 'N/A')}",
            (
                f"- Composite Historical Price Band (P25 / P50 / P75): "
                f"{_fmt_num(comp_range.get('low_p25'))} / {_fmt_num(comp_range.get('mid_p50'))} / {_fmt_num(comp_range.get('high_p75'))}"
            ),
        ])
        if hist.get("cross_check_warning"):
            lines.append(f"- ⚠️ Cross-Check Warning: {hist['cross_check_warning']}")
        metrics = hist.get("metrics") or {}
        if any(k in metrics for k in ("pe_ttm", "pb", "ev_ebitda")):
            lines.extend([
                "",
                "| Metric | Current | Percentile | P25 | P50 | P75 | Implied P25–P75 Price |",
                "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
            ])
            for k in ("pe_ttm", "pb", "ev_ebitda"):
                m = metrics.get(k)
                if not isinstance(m, dict):
                    continue
                pct_s = f"P{m['percentile']:.0f}" if m.get("percentile") is not None else "N/A"
                band_s = f"{_fmt_num(m.get('implied_price_p25'))} – {_fmt_num(m.get('implied_price_p75'))}"
                lines.append(
                    f"| {k.upper()} | {_fmt_num(m.get('current'))} | {pct_s} | "
                    f"{_fmt_num(m.get('p25'))} | {_fmt_num(m.get('p50'))} | {_fmt_num(m.get('p75'))} | {band_s} |"
                )

    # 4. Charts
    if football_field_filename or heatmap_filename:
        lines.extend(["", "## Visual Charts"])
        if football_field_filename:
            lines.append(f"![Valuation Football Field]({football_field_filename})")
        if heatmap_filename:
            lines.append(f"![DCF Sensitivity Heatmap]({heatmap_filename})")

    return "\n".join(lines) + ("\n" if lines else "")
