"""Lazy-matplotlib chart generators for FundamentalVerdict payloads.

Importing this module never imports ``matplotlib`` so environments without the
optional ``[charts]`` extra continue to work. A clear ``ImportError`` is raised
only when a plotting function is invoked without ``matplotlib`` installed.
"""

from __future__ import annotations

import math

from pathlib import Path
from typing import Any

from equity_valuation_risk.presentation.markdown_report import (
    _as_dict_or_empty,
    _extract_audit_entries,
    _first_present,
    _to_mapping,
)


def _import_matplotlib() -> Any:
    """Lazily import matplotlib (Agg backend) or raise a helpful ImportError."""
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError as exc:
        raise ImportError(
            "matplotlib is required to render presentation charts. "
            "Install the optional extra with: pip install 'equity-valuation-risk[charts]'"
        ) from exc
    return plt


def _safe_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError):
        return None


def _extract_wacc_band_bounds(
    data: dict[str, Any], val_sec: dict[str, Any]
) -> tuple[float | None, float | None, float | None]:
    """Return (epv_low, epv_mid, epv_high) from nested or flat verdict fields."""
    epv_low: float | None = None
    epv_mid: float | None = None
    epv_high: float | None = None

    canonical_band = _first_present([val_sec, data], ("clean_epv_band",))
    if isinstance(canonical_band, dict) and any(
        k in canonical_band for k in ("wacc_low", "wacc_base", "wacc_high")
    ):
        epv_low = _safe_float(_first_present([canonical_band], ("wacc_high",)))
        epv_mid = _safe_float(_first_present([canonical_band], ("wacc_base",)))
        epv_high = _safe_float(_first_present([canonical_band], ("wacc_low",)))

    band = _first_present([val_sec, data], ("epv_wacc_band", "wacc_band", "clean_epv_wacc_band"))
    if epv_low is None and epv_high is None and isinstance(band, dict):
        epv_low = _safe_float(_first_present([band], ("epv_low", "low", "floor_low", "min")))
        epv_mid = _safe_float(_first_present([band], ("epv_mid", "mid", "base", "median")))
        epv_high = _safe_float(_first_present([band], ("epv_high", "high", "floor_high", "max")))
    elif isinstance(band, (list, tuple)) and len(band) >= 2:
        epv_low = _safe_float(band[0])
        epv_high = _safe_float(band[-1])
        if len(band) == 3:
            epv_mid = _safe_float(band[1])

    if epv_mid is None:
        epv_mid = _safe_float(
            _first_present([val_sec, data], ("clean_epv_per_share", "clean_epv_floor", "epv_floor", "epv_mid"))
        )
    if epv_low is None:
        epv_low = _safe_float(
            _first_present([val_sec, data], ("epv_floor_low", "clean_epv_low", "epv_low"))
        )
    if epv_high is None:
        epv_high = _safe_float(
            _first_present([val_sec, data], ("epv_floor_high", "clean_epv_high", "epv_high"))
        )
    return epv_low, epv_mid, epv_high


def plot_accounting_bridge(
    verdict: dict[str, Any] | Any,
    output_path: Path | str,
) -> Path:
    """Plot a Reported vs. Clean forensic accounting reconciliation bridge chart.

    Parameters
    ----------
    verdict:
        A ``FundamentalVerdict`` instance (with ``.to_dict()``) or its dict form.
    output_path:
        Destination image path (e.g. ``Path("bridge.png")``).

    Returns
    -------
    Path
        The resolved path to the saved chart image.
    """
    plt = _import_matplotlib()
    data = _to_mapping(verdict)
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    symbol = str(_first_present([data], ("symbol", "ticker"), default="UNKNOWN"))
    name = str(_first_present([data], ("name", "company_name"), default=""))
    entries = _extract_audit_entries(data)

    title_prefix = f"{symbol} ({name})" if name else symbol

    if not entries:
        fig, ax = plt.subplots(figsize=(8, 4))
        ax.axis("off")
        ax.text(
            0.5,
            0.5,
            f"{title_prefix}\nNo forensic accounting adjustments recorded",
            ha="center",
            va="center",
            fontsize=11,
            color="#555555",
        )
        fig.savefig(out, dpi=150, bbox_inches="tight")
        plt.close(fig)
        return out

    labels: list[str] = []
    raw_vals: list[float] = []
    clean_vals: list[float] = []
    deltas: list[float] = []

    for entry in entries:
        slot = str(entry.get("slot") or "")
        item = str(entry.get("line_item") or slot or "Item")
        label = f"{item}\n[{slot}]" if slot and slot.lower() not in item.lower() else item
        raw_v = _safe_float(entry.get("raw_value"))
        clean_v = _safe_float(entry.get("clean_value"))
        adj_v = _safe_float(
            entry.get("adjustment_amount")
            if entry.get("adjustment_amount") is not None
            else entry.get("delta")
        )
        if raw_v is None and clean_v is not None and adj_v is not None:
            raw_v = clean_v - adj_v
        if clean_v is None and raw_v is not None and adj_v is not None:
            clean_v = raw_v + adj_v
        if adj_v is None and raw_v is not None and clean_v is not None:
            adj_v = clean_v - raw_v

        labels.append(label)
        raw_vals.append(raw_v if raw_v is not None else 0.0)
        clean_vals.append(clean_v if clean_v is not None else 0.0)
        deltas.append(adj_v if adj_v is not None else 0.0)

    n = len(labels)
    fig_width = max(8.5, 1.8 * n + 2.5)
    fig, (ax_top, ax_bot) = plt.subplots(
        2,
        1,
        figsize=(fig_width, 6.8),
        gridspec_kw={"height_ratios": [2.2, 1.2]},
        sharex=True,
    )

    x = list(range(n))
    width = 0.36

    bars_raw = ax_top.bar(
        [i - width / 2 for i in x],
        raw_vals,
        width=width,
        label="Reported (Raw)",
        color="#64748B",
        alpha=0.88,
    )
    bars_clean = ax_top.bar(
        [i + width / 2 for i in x],
        clean_vals,
        width=width,
        label="Clean (Adjusted)",
        color="#0F766E",
        alpha=0.92,
    )

    ax_top.axhline(0.0, color="#334155", linewidth=0.8)
    ax_top.set_ylabel("Value")
    ax_top.set_title(f"Forensic Accounting Bridge — {title_prefix}", fontweight="bold")
    ax_top.legend(loc="best", frameon=True)
    ax_top.grid(axis="y", linestyle="--", alpha=0.35)

    for bar in list(bars_raw) + list(bars_clean):
        h = bar.get_height()
        va = "bottom" if h >= 0 else "top"
        ax_top.annotate(
            f"{h:,.1f}",
            xy=(bar.get_x() + bar.get_width() / 2, h),
            xytext=(0, 3 if h >= 0 else -3),
            textcoords="offset points",
            ha="center",
            va=va,
            fontsize=8,
            color="#1E293B",
        )

    delta_colors = ["#16A34A" if d >= 0 else "#DC2626" for d in deltas]
    delta_bars = ax_bot.bar(x, deltas, width=0.5, color=delta_colors, alpha=0.88)
    ax_bot.axhline(0.0, color="#334155", linewidth=0.8)
    ax_bot.set_ylabel("Adjustment (Δ)")
    ax_bot.set_xticks(x)
    ax_bot.set_xticklabels(labels, rotation=15, ha="right", fontsize=8.5)
    ax_bot.grid(axis="y", linestyle="--", alpha=0.35)

    for bar, d in zip(delta_bars, deltas, strict=True):
        va = "bottom" if d >= 0 else "top"
        ax_bot.annotate(
            f"{d:+,.1f}",
            xy=(bar.get_x() + bar.get_width() / 2, d),
            xytext=(0, 3 if d >= 0 else -3),
            textcoords="offset points",
            ha="center",
            va=va,
            fontsize=8,
            fontweight="bold",
            color="#166534" if d >= 0 else "#991B1B",
        )

    fig.tight_layout()
    fig.savefig(out, dpi=150, bbox_inches="tight")
    plt.close(fig)
    return out


def plot_expectations_margin(
    verdict: dict[str, Any] | Any,
    output_path: Path | str,
) -> Path:
    """Plot EPV WACC band vs. current price and implied growth base-rate gauge.

    Parameters
    ----------
    verdict:
        A ``FundamentalVerdict`` instance (with ``.to_dict()``) or its dict form.
    output_path:
        Destination image path (e.g. ``Path("expectations.png")``).

    Returns
    -------
    Path
        The resolved path to the saved chart image.
    """
    plt = _import_matplotlib()
    data = _to_mapping(verdict)
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    symbol = str(_first_present([data], ("symbol", "ticker"), default="UNKNOWN"))
    name = str(_first_present([data], ("name", "company_name"), default=""))
    title_prefix = f"{symbol} ({name})" if name else symbol

    val_sec = _as_dict_or_empty(
        _first_present(
            [data],
            ("expectations", "valuation", "floor_valuation", "expectations_valuation"),
        )
    )
    val_sources = [val_sec, data]

    current_price = _safe_float(
        _first_present(val_sources, ("current_price", "price", "market_price"))
    )
    clean_asset_floor = _safe_float(
        _first_present(val_sources, ("clean_asset_floor_per_share", "clean_asset_floor", "asset_floor", "nav_floor"))
    )
    epv_low, epv_mid, epv_high = _extract_wacc_band_bounds(data, val_sec)
    implied_cagr = _safe_float(
        _first_present(
            val_sources,
            ("implied_5y_fcf_cagr", "implied_revenue_cagr", "implied_fcf_cagr", "implied_growth", "g_implied"),
        )
    )
    base_rate_prob = _safe_float(
        _first_present(
            val_sources,
            (
                "base_rate_probability",
                "base_rate_feasibility",
                "base_rate_prob",
                "p_g_ge_implied",
                "feasibility_probability",
            ),
        )
    )
    regime_label = str(
        _first_present(val_sources, ("regime_label", "valuation_regime"), default="N/A")
    )

    fig, (ax_val, ax_gauge) = plt.subplots(
        1, 2, figsize=(11.5, 4.6), gridspec_kw={"width_ratios": [1.35, 1.0]}
    )

    # Left panel: EPV WACC Band & Clean Asset Floor vs Current Price
    y_labels: list[str] = []
    y_pos: list[int] = []
    idx = 0

    if clean_asset_floor is not None:
        y_labels.append("Clean Asset Floor")
        y_pos.append(idx)
        ax_val.barh(idx, clean_asset_floor, height=0.4, color="#3B82F6", alpha=0.82)
        ax_val.annotate(
            f"{clean_asset_floor:,.2f}",
            xy=(clean_asset_floor, idx),
            xytext=(5, 0),
            textcoords="offset points",
            va="center",
            fontsize=8.5,
            fontweight="bold",
        )
        idx += 1

    if epv_low is not None and epv_high is not None:
        lo, hi = min(epv_low, epv_high), max(epv_low, epv_high)
        y_labels.append("Clean EPV Floor\n(WACC Band)")
        y_pos.append(idx)
        ax_val.barh(idx, hi - lo, left=lo, height=0.42, color="#14B8A6", alpha=0.72)
        ax_val.plot([lo, hi], [idx, idx], color="#0F766E", linewidth=2.0)
        if epv_mid is not None:
            ax_val.scatter(
                [epv_mid], [idx], color="#0F172A", s=55, zorder=5, label="EPV Mid"
            )
            ax_val.annotate(
                f"Mid {epv_mid:,.2f}\n[{lo:,.2f}, {hi:,.2f}]",
                xy=(hi, idx),
                xytext=(6, 0),
                textcoords="offset points",
                va="center",
                fontsize=8,
            )
        else:
            ax_val.annotate(
                f"[{lo:,.2f}, {hi:,.2f}]",
                xy=(hi, idx),
                xytext=(6, 0),
                textcoords="offset points",
                va="center",
                fontsize=8,
            )
        idx += 1
    elif epv_mid is not None:
        y_labels.append("Clean EPV Floor")
        y_pos.append(idx)
        ax_val.barh(idx, epv_mid, height=0.4, color="#14B8A6", alpha=0.82)
        ax_val.annotate(
            f"{epv_mid:,.2f}",
            xy=(epv_mid, idx),
            xytext=(5, 0),
            textcoords="offset points",
            va="center",
            fontsize=8.5,
            fontweight="bold",
        )
        idx += 1

    if current_price is not None:
        ax_val.axvline(
            current_price,
            color="#DC2626",
            linestyle="--",
            linewidth=2.0,
            label=f"Current Price ({current_price:,.2f})",
        )

    if y_pos:
        ax_val.set_yticks(y_pos)
        ax_val.set_yticklabels(y_labels, fontsize=9)
        ax_val.invert_yaxis()
    else:
        ax_val.text(0.5, 0.5, "No floor valuation data", ha="center", va="center")
        ax_val.set_yticks([])

    ax_val.set_xlabel("Value")
    ax_val.set_title("Floor Valuation & EPV WACC Band", fontweight="bold")
    ax_val.grid(axis="x", linestyle="--", alpha=0.35)
    if current_price is not None or epv_mid is not None:
        ax_val.legend(loc="best", fontsize=8)

    # Right panel: Implied Growth & Base-Rate Feasibility Gauge
    ax_gauge.set_xlim(0, 100)
    ax_gauge.set_ylim(-0.6, 1.2)
    ax_gauge.barh(0.3, 20, left=0, height=0.38, color="#FEE2E2", edgecolor="none")
    ax_gauge.barh(0.3, 30, left=20, height=0.38, color="#FEF3C7", edgecolor="none")
    ax_gauge.barh(0.3, 50, left=50, height=0.38, color="#DCFCE7", edgecolor="none")

    if base_rate_prob is not None:
        pct = max(0.0, min(100.0, base_rate_prob * 100.0))
        bar_color = "#DC2626" if pct < 20.0 else ("#D97706" if pct < 50.0 else "#16A34A")
        ax_gauge.barh(0.3, pct, left=0, height=0.22, color=bar_color, alpha=0.92)
        ax_gauge.axvline(pct, color="#0F172A", linewidth=1.8)
        prob_text = f"P(g >= g_implied) = {pct:.1f}%"
    else:
        prob_text = "P(g >= g_implied) = N/A"

    cagr_text = (
        f"Implied 5Y FCF CAGR: {implied_cagr * 100:.2f}%"
        if implied_cagr is not None
        else "Implied 5Y FCF CAGR: N/A"
    )
    ax_gauge.text(
        50,
        0.88,
        f"{prob_text}\n{cagr_text}",
        ha="center",
        va="center",
        fontsize=9.5,
        fontweight="bold",
        color="#0F172A",
    )
    ax_gauge.text(
        50,
        -0.25,
        f"Regime: {regime_label}",
        ha="center",
        va="center",
        fontsize=9.5,
        bbox={"boxstyle": "round,pad=0.35", "facecolor": "#F1F5F9", "edgecolor": "#94A3B8"},
    )
    ax_gauge.set_yticks([])
    ax_gauge.set_xlabel("Base-Rate Feasibility (%)")
    ax_gauge.set_title("Implied Growth Base-Rate Gauge", fontweight="bold")
    ax_gauge.grid(axis="x", linestyle="--", alpha=0.3)

    fig.suptitle(f"Expectations & Margin of Safety — {title_prefix}", fontweight="bold", y=1.02)
    fig.tight_layout()
    fig.savefig(out, dpi=150, bbox_inches="tight")
    plt.close(fig)
    return out
