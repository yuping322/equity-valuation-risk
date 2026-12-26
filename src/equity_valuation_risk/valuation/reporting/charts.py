#!/usr/bin/env python3
"""
Visualization generator for practical valuation reports (v2):
1. Football Field Valuation Range Chart (DCF Scenarios, Comps P25-P75, Historical P25-P75, Industry Model, Weighted Target vs Current Price)
2. 2D Sensitivity Heatmap (WACC x Terminal Growth)
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def _configure_matplotlib():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import font_manager

    for sc_candidate in (
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansSC-Regular.otf",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    ):
        if Path(sc_candidate).exists():
            try:
                font_manager.fontManager.addfont(sc_candidate)
            except Exception:
                pass

    preferred = [
        "Noto Sans CJK SC", "Noto Sans SC", "WenQuanYi Zen Hei",
        "WenQuanYi Micro Hei", "PingFang SC", "Microsoft YaHei", "SimHei",
        "Noto Sans CJK JP", "DejaVu Sans"
    ]
    available = {f.name for f in font_manager.fontManager.ttflist}
    for name in preferred:
        if name in available:
            plt.rcParams["font.sans-serif"] = [name, "DejaVu Sans"]
            break
    plt.rcParams["axes.unicode_minus"] = False
    return plt


def _collect_football_field_bars(summary: Dict[str, Any]) -> List[Tuple[str, float, float, Optional[float]]]:
    """
    Extract (label, low_price, high_price, mid_price) per-share valuation ranges from valuation_summary.json.
    """
    bars: List[Tuple[str, float, float, Optional[float]]] = []
    shares = (summary.get("bridge") or {}).get("Diluted Shares") or ((summary.get("normalized_inputs") or {}).get("shares") or {}).get("diluted")
    if not shares or float(shares) <= 0:
        return bars
    shares = float(shares)
    weights = summary.get("weights") or {}
    include_dcf = ("dcf" in weights) or (not weights)

    # 1. DCF Scenarios (Downside - Base - Upside) when DCF is active
    if include_dcf:
        dcf = summary.get("dcf", {})
        base_dcf_eq = dcf.get("equity_value")
        base_dcf_px = (float(base_dcf_eq) / shares) if base_dcf_eq is not None else None
        scens = summary.get("scenarios", {}) or {}
        down_eq = (scens.get("downside") or {}).get("equity_value")
        up_eq = (scens.get("upside") or {}).get("equity_value")
        if down_eq is not None and up_eq is not None:
            lo = min(float(down_eq), float(up_eq)) / shares
            hi = max(float(down_eq), float(up_eq)) / shares
            bars.append(("DCF Scenarios\n(Downside - Upside)", lo, hi, base_dcf_px))
        elif base_dcf_px is not None:
            if base_dcf_px > 0:
                bars.append(("DCF Base (+/-15%)", base_dcf_px * 0.85, base_dcf_px * 1.15, base_dcf_px))
            else:
                bars.append(("DCF Base (Distressed)", min(0.0, base_dcf_px), max(0.0, base_dcf_px), base_dcf_px))

        # 2. WACC x g Sensitivity Range
        sens = summary.get("sensitivity", {}) or {}
        wt = sens.get("wacc_vs_terminal_growth") or {}
        flat_prices = [
            p for row in (wt.get("prices") or []) for p in row
            if p is not None and p > 0
        ]
        if len(flat_prices) >= 2:
            bars.append(("DCF Sensitivity\n(WACC x g)", min(flat_prices), max(flat_prices), base_dcf_px))

    # 3. Comps (per multiple P25 - P75 from calc_comps items)
    comps = summary.get("comps", {}) or {}
    for item in (comps.get("items") or []):
        if not isinstance(item, dict):
            continue
        m_key = str(item.get("multiple", "COMP"))
        p25 = item.get("equity_p25")
        p75 = item.get("equity_p75")
        med = item.get("equity_median")
        if p25 is not None and p75 is not None and float(p75) > 0:
            lo = min(float(p25), float(p75)) / shares
            hi = max(float(p25), float(p75)) / shares
            mid = (float(med) / shares) if med is not None else None
            bars.append((f"Comps {m_key.upper()}\n(P25 - P75)", lo, hi, mid))

    # 4. Historical Percentile Anchor (P25 - P75)
    hist = summary.get("historical_anchor", {}) or {}
    comp_range = hist.get("composite_price_range") or {}
    if comp_range.get("low_p25") and comp_range.get("high_p75"):
        bars.append((
            f"Historical {hist.get('window_years', 5)}Y\n(P25 - P75)",
            float(comp_range["low_p25"]),
            float(comp_range["high_p75"]),
            float(comp_range["mid_p50"]) if comp_range.get("mid_p50") else None,
        ))

    # 5. Industry model (supports core/engine.py output schema: `type`, `value`, `details`, `industry_equity_value`)
    ind = summary.get("industry_model") or {}
    ind_type = ind.get("type") or ind.get("model_type") or "Custom"
    ind_eq = summary.get("industry_equity_value")
    if ind_eq is None:
        ind_eq = ind.get("equity_value") if ind.get("equity_value") is not None else ind.get("value")
    details = ind.get("details") or {}
    ind_lo = ind.get("equity_low")
    ind_hi = ind.get("equity_high")

    if ind_lo is None and ind_type == "financials":
        bv = details.get("book_value")
        pb_p25 = details.get("pb_p25")
        pb_p75 = details.get("pb_p75")
        ri_val = details.get("residual_income_value")
        cands = [v for v in [ri_val, (bv * pb_p25 if (bv and pb_p25) else None), (bv * pb_p75 if (bv and pb_p75) else None)] if v is not None]
        if len(cands) >= 2:
            ind_lo, ind_hi = min(cands), max(cands)

    if ind_lo is not None and ind_hi is not None:
        bars.append((
            f"Industry Model\n({ind_type})",
            min(float(ind_lo), float(ind_hi)) / shares,
            max(float(ind_lo), float(ind_hi)) / shares,
            (float(ind_eq) / shares) if ind_eq is not None else None,
        ))
    elif ind_eq is not None and float(ind_eq) > 0:
        px = float(ind_eq) / shares
        bars.append((f"Industry Model\n({ind_type})", px * 0.9, px * 1.1, px))

    return bars


def generate_football_field_chart(summary: Dict[str, Any], out_path: Path) -> Optional[Path]:
    """Generate a Football Field valuation comparison chart as PNG."""
    bars = _collect_football_field_bars(summary)
    if not bars:
        return None

    plt = _configure_matplotlib()
    meta = summary.get("meta", {})
    market_out = summary.get("market_outputs") or {}
    current_price = next(
        (v for v in (market_out.get("current_price"), (summary.get("market") or {}).get("current_price")) if v is not None),
        None,
    )
    target_price = next(
        (
            v
            for v in (
                market_out.get("target_price"),
                market_out.get("target_price_diluted"),
                market_out.get("target_price_basic"),
            )
            if v is not None
        ),
        None,
    )
    currency = meta.get("currency", "")
    company = meta.get("company", "Target Company")

    fig, ax = plt.subplots(figsize=(9.5, max(4.2, 0.85 * len(bars) + 1.6)), dpi=180)
    fig.patch.set_facecolor("#FFFFFF")
    ax.set_facecolor("#FAFBFD")

    y_positions = list(range(len(bars)))
    palette = ["#2563EB", "#3B82F6", "#0D9488", "#14B8A6", "#6366F1", "#8B5CF6", "#D97706"]

    all_x: List[float] = []
    for idx, (_label, lo, hi, mid) in enumerate(bars):
        color = palette[idx % len(palette)]
        width = max(0.01, hi - lo)
        ax.barh(idx, width, left=lo, height=0.46, color=color, alpha=0.82, edgecolor="#1E293B", linewidth=0.6)
        if mid is not None:
            ax.plot(mid, idx, marker="D", color="#FFFFFF", markeredgecolor="#0F172A", markersize=6.5, zorder=5)
        ax.text(lo, idx - 0.30, f"{lo:.2f}", ha="center", va="top", fontsize=8, color="#334155")
        ax.text(hi, idx - 0.30, f"{hi:.2f}", ha="center", va="top", fontsize=8, color="#334155")
        all_x.extend([lo, hi])

    if current_price is not None and float(current_price) > 0:
        cp = float(current_price)
        all_x.append(cp)
        ax.axvline(cp, color="#DC2626", linestyle="--", linewidth=1.8, zorder=6, label=f"Current Price: {cp:.2f}")

    if target_price is not None:
        tp = float(target_price)
        all_x.append(tp)
        ax.axvline(tp, color="#059669", linestyle="-", linewidth=1.6, zorder=6, label=f"Weighted Target: {tp:.2f}")

    ax.set_yticks(y_positions)
    ax.set_yticklabels([b[0] for b in bars], fontsize=9, color="#0F172A")
    ax.invert_yaxis()

    min_x_val = min(all_x)
    max_x_val = max(all_x)
    span = max(1.0, max_x_val - min_x_val)
    x_min = (min_x_val - 0.12 * span) if min_x_val < 0 else max(0.0, min_x_val - 0.12 * span)
    x_max = max_x_val + 0.14 * span
    ax.set_xlim(x_min, x_max)
    ax.set_xlabel(f"Implied Value Per Share ({currency})" if currency else "Implied Value Per Share", fontsize=9.5, color="#1E293B")
    ax.set_title(f"{company} - Valuation Football Field ({meta.get('valuation_date', '')})", fontsize=12, fontweight="bold", pad=14, color="#0F172A")
    ax.grid(axis="x", linestyle=":", alpha=0.55, color="#94A3B8")
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)

    if ax.get_legend_handles_labels()[0]:
        ax.legend(loc="lower right", frameon=True, facecolor="#FFFFFF", edgecolor="#CBD5E1", fontsize=8.5)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=180, bbox_inches="tight")
    plt.close(fig)
    return out_path


def generate_sensitivity_heatmap(summary: Dict[str, Any], out_path: Path) -> Optional[Path]:
    """Generate a WACC x Terminal Growth per-share valuation heatmap PNG."""
    ind_type = (summary.get("industry_model") or {}).get("type")
    weights = summary.get("weights") or {}
    if ind_type == "financials" or (weights and "dcf" not in weights):
        return None
    sens = summary.get("sensitivity") or {}
    wt = sens.get("wacc_vs_terminal_growth") or {}
    wacc_axis = wt.get("wacc_axis") or []
    tg_axis = wt.get("terminal_growth_axis") or []
    prices = wt.get("prices") or []
    if not wacc_axis or not tg_axis or not prices:
        return None

    import numpy as np
    plt = _configure_matplotlib()
    current_price = (summary.get("market_outputs") or {}).get("current_price") or (summary.get("market") or {}).get("current_price")

    def _to_finite_or_nan(v: Any) -> float:
        if v is None or isinstance(v, bool):
            return float("nan")
        try:
            fv = float(v)
        except (TypeError, ValueError):
            return float("nan")
        return fv if math.isfinite(fv) else float("nan")

    mat = np.array([[_to_finite_or_nan(v) for v in row] for row in prices], dtype=float)
    if not np.any(np.isfinite(mat)):
        return None

    fig, ax = plt.subplots(figsize=(7.5, 5.2), dpi=180)
    cmap = plt.cm.RdYlGn
    cp_val = _to_finite_or_nan(current_price)
    if math.isfinite(cp_val) and cp_val > 0:
        cp = cp_val
        span = max(cp * 0.1, abs(float(np.nanmax(mat)) - cp), abs(cp - float(np.nanmin(mat))))
        im = ax.imshow(mat, cmap=cmap, vmin=cp - span, vmax=cp + span, aspect="auto")
    else:
        im = ax.imshow(mat, cmap=cmap, aspect="auto")

    ax.set_xticks(range(len(tg_axis)))
    ax.set_xticklabels([f"{g*100:.2f}%" for g in tg_axis], fontsize=9)
    ax.set_yticks(range(len(wacc_axis)))
    ax.set_yticklabels([f"{w*100:.2f}%" for w in wacc_axis], fontsize=9)
    ax.set_xlabel("Terminal Growth Rate (g)", fontsize=9.5)
    ax.set_ylabel("WACC", fontsize=9.5)
    company = summary.get("meta", {}).get("company", "Target")
    title = f"{company} - DCF Sensitivity (Per Share)"
    if current_price:
        title += f" | Current: {float(current_price):.2f}"
    ax.set_title(title, fontsize=11, fontweight="bold", pad=10)

    for i in range(len(wacc_axis)):
        for j in range(len(tg_axis)):
            val = prices[i][j]
            txt = "N/A" if val is None else f"{val:.2f}"
            if val is not None and current_price and float(current_price) > 0:
                upside = (val / float(current_price) - 1.0) * 100
                txt += f"\n({upside:+.0f}%)"
            ax.text(j, i, txt, ha="center", va="center", fontsize=8, color="#0F172A", fontweight="medium")

    fig.colorbar(im, ax=ax, fraction=0.046, pad=0.04)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=180, bbox_inches="tight")
    plt.close(fig)
    return out_path
