"""Markdown report renderer for FundamentalVerdict objects.

Decoupled from ``core/`` internals: consumes only a ``FundamentalVerdict``
instance (via ``.to_dict()`` or dataclass conversion) or its dictionary form.
"""

from __future__ import annotations

import math

import dataclasses
from typing import Any


def _to_mapping(obj: dict[str, Any] | Any) -> dict[str, Any]:
    """Normalize a FundamentalVerdict (or nested entry) into a plain dict."""
    if isinstance(obj, dict):
        return obj
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        result = to_dict()
        if isinstance(result, dict):
            return result
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    raise TypeError(
        f"Expected a dict, dataclass, or object with .to_dict(); got {type(obj).__name__}"
    )


def _first_present(sources: list[dict[str, Any]], keys: tuple[str, ...], default: Any = None) -> Any:
    """Return the first non-None value found across candidate dicts and keys."""
    for src in sources:
        if not isinstance(src, dict):
            continue
        for key in keys:
            if key in src and src[key] is not None:
                return src[key]
    return default


def _as_dict_or_empty(val: Any) -> dict[str, Any]:
    if val is None:
        return {}
    if isinstance(val, dict):
        return val
    try:
        return _to_mapping(val)
    except TypeError:
        return {}


def _as_str_list(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, str):
        return [val] if val.strip() else []
    if isinstance(val, (list, tuple, set)):
        return [str(item) for item in val if item is not None and str(item).strip()]
    return [str(val)]


def _escape_cell(text: Any) -> str:
    if text is None:
        return "N/A"
    s = str(text).replace("\r\n", " ").replace("\n", " ").replace("|", "\\|").strip()
    return s if s else "N/A"


def _fmt_num(val: Any, decimals: int = 2) -> str:
    if val is None or isinstance(val, bool):
        return "N/A"
    try:
        num = float(val)
        if not math.isfinite(num):
            return "N/A"
        return f"{num:,.{decimals}f}"
    except (TypeError, ValueError):
        return _escape_cell(val)


def _fmt_signed_num(val: Any, decimals: int = 2) -> str:
    if val is None or isinstance(val, bool):
        return "N/A"
    try:
        num = float(val)
        if not math.isfinite(num):
            return "N/A"
        return f"{num:+,.{decimals}f}"
    except (TypeError, ValueError):
        return _escape_cell(val)


def _fmt_pct(val: Any, decimals: int = 2) -> str:
    if val is None or isinstance(val, bool):
        return "N/A"
    try:
        num = float(val)
        if not math.isfinite(num):
            return "N/A"
        return f"{num * 100:.{decimals}f}%"
    except (TypeError, ValueError):
        return _escape_cell(val)


def _fmt_bool_or_str(val: Any) -> str:
    if val is None:
        return "No"
    if isinstance(val, bool):
        return "Yes" if val else "No"
    return _escape_cell(val)


def _extract_audit_entries(data: dict[str, Any]) -> list[dict[str, Any]]:
    accounting = _as_dict_or_empty(
        _first_present([data], ("normalized", "accounting", "forensic_accounting", "forensics"))
    )
    raw_entries = _first_present(
        [data, accounting],
        (
            "accounting_audit",
            "adjustment_audit",
            "adjustments",
            "audit_entries",
            "reconciliation",
            "reconciliation_waterfall",
            "forensic_adjustments",
        ),
        default=[],
    )
    if not isinstance(raw_entries, (list, tuple)):
        return []
    entries: list[dict[str, Any]] = []
    for item in raw_entries:
        try:
            entries.append(_to_mapping(item))
        except TypeError:
            continue
    return entries


def _format_wacc_band(data: dict[str, Any], val_sec: dict[str, Any]) -> str:
    # Support canonical FundamentalVerdict.expectations.clean_epv_band:
    # {"wacc_low": epv_at_low_wacc, "wacc_base": epv_base, "wacc_high": epv_at_high_wacc}
    canonical_band = _first_present([val_sec, data], ("clean_epv_band",))
    if isinstance(canonical_band, dict) and any(
        k in canonical_band for k in ("wacc_low", "wacc_base", "wacc_high")
    ):
        vals = [
            _first_present([canonical_band], ("wacc_high",)),
            _first_present([canonical_band], ("wacc_base",)),
            _first_present([canonical_band], ("wacc_low",)),
        ]
        lo_val, mid_val, hi_val = vals
        wacc_used = _first_present([val_sec, data], ("wacc_used",))
        if lo_val is not None and hi_val is not None:
            text = (
                f"{_fmt_num(lo_val)} / {_fmt_num(mid_val)} / {_fmt_num(hi_val)}"
                if mid_val is not None
                else f"{_fmt_num(lo_val)} – {_fmt_num(hi_val)}"
            )
            if wacc_used is not None:
                text += f" (WACC {_fmt_pct(wacc_used)} ± 1.00%)"
            return text

    band = _first_present(
        [val_sec, data],
        ("epv_wacc_band", "wacc_band", "clean_epv_wacc_band"),
    )
    if isinstance(band, dict):
        epv_low = _first_present([band], ("epv_low", "low", "floor_low", "min"))
        epv_mid = _first_present([band], ("epv_mid", "mid", "base", "median"))
        epv_high = _first_present([band], ("epv_high", "high", "floor_high", "max"))
        wacc_low = _first_present([band], ("wacc_low",))
        wacc_high = _first_present([band], ("wacc_high",))
        parts: list[str] = []
        if epv_low is not None or epv_high is not None:
            if epv_mid is not None:
                parts.append(
                    f"{_fmt_num(epv_low)} / {_fmt_num(epv_mid)} / {_fmt_num(epv_high)}"
                )
            else:
                parts.append(f"{_fmt_num(epv_low)} – {_fmt_num(epv_high)}")
        if wacc_low is not None and wacc_high is not None:
            parts.append(f"(WACC {_fmt_pct(wacc_low)} – {_fmt_pct(wacc_high)})")
        if parts:
            return " ".join(parts)
    elif isinstance(band, (list, tuple)) and len(band) >= 2:
        if len(band) == 3:
            return f"{_fmt_num(band[0])} / {_fmt_num(band[1])} / {_fmt_num(band[2])}"
        return f"{_fmt_num(band[0])} – {_fmt_num(band[-1])}"

    epv_low = _first_present([val_sec, data], ("epv_floor_low", "clean_epv_low", "epv_low"))
    epv_high = _first_present([val_sec, data], ("epv_floor_high", "clean_epv_high", "epv_high"))
    if epv_low is not None and epv_high is not None:
        return f"{_fmt_num(epv_low)} – {_fmt_num(epv_high)}"
    return "N/A"


def render_verdict_markdown(verdict: dict[str, Any] | Any) -> str:
    """Render a FundamentalVerdict (or its ``.to_dict()``) as structured Markdown.

    Sections rendered:
    1. Header (symbol, name, instrument_id, as_of, archetype, deterministic_hash)
    2. Survival & Governance Gate table (quant_only_gate vs augmented_gate,
       max_weight_cap, fragility_score, veto_reasons, combo_triggers)
    3. Forensic Accounting Reconciliation Waterfall table
    4. Expectations & Floor Valuation section
    """
    data = _to_mapping(verdict)

    # 1. Header metadata
    symbol = str(_first_present([data], ("symbol", "ticker"), default="UNKNOWN"))
    name = str(_first_present([data], ("name", "company_name"), default=""))
    instrument_id = str(
        _first_present([data], ("instrument_id", "security_id"), default=symbol)
    )
    as_of = str(_first_present([data], ("as_of", "as_of_date"), default="N/A"))
    archetype = str(
        _first_present([data], ("archetype", "company_archetype"), default="N/A")
    )
    det_hash = str(
        _first_present([data], ("deterministic_hash", "verdict_hash"), default="N/A")
    )

    title = f"# Fundamental Verdict: {symbol} — {name}" if name else f"# Fundamental Verdict: {symbol}"
    lines: list[str] = [
        title,
        "",
        "| Field | Value |",
        "| :--- | :--- |",
        f"| **Symbol** | `{_escape_cell(symbol)}` |",
        f"| **Name** | {_escape_cell(name) if name else 'N/A'} |",
        f"| **Instrument ID** | `{_escape_cell(instrument_id)}` |",
        f"| **As Of** | {_escape_cell(as_of)} |",
        f"| **Archetype** | {_escape_cell(archetype)} |",
        f"| **Deterministic Hash** | `{_escape_cell(det_hash)}` |",
    ]

    # 2. Survival & Governance Gate
    gate_sec = _as_dict_or_empty(
        _first_present([data], ("gate", "survival_gate", "governance_gate", "gates"))
    )
    aug_gate_obj = data.get("augmented_gate")
    quant_gate_obj = data.get("quant_only_gate")
    aug_gate_sec = _as_dict_or_empty(aug_gate_obj) if isinstance(aug_gate_obj, dict) else {}
    quant_gate_sec = _as_dict_or_empty(quant_gate_obj) if isinstance(quant_gate_obj, dict) else {}
    gate_sources = [aug_gate_sec, gate_sec, quant_gate_sec, data]

    raw_quant_gate = (
        quant_gate_sec.get("action")
        if quant_gate_sec
        else _first_present([gate_sec, data], ("quant_only_gate", "quant_only_action"), default="N/A")
    )
    quant_only_gate = str(raw_quant_gate if not isinstance(raw_quant_gate, dict) else raw_quant_gate.get("action", "N/A"))

    raw_aug_gate = (
        aug_gate_sec.get("action")
        if aug_gate_sec
        else _first_present(
            [gate_sec, data],
            ("augmented_gate", "gate_action", "final_gate", "action"),
            default="N/A",
        )
    )
    augmented_gate = str(raw_aug_gate if not isinstance(raw_aug_gate, dict) else raw_aug_gate.get("action", "N/A"))

    max_weight_cap = _first_present(gate_sources, ("max_weight_cap",))
    fragility_score = _first_present(gate_sources, ("fragility_score",))
    veto_reasons = _as_str_list(_first_present(gate_sources, ("veto_reasons",)))
    combo_triggers = _as_str_list(_first_present(gate_sources, ("combo_triggers",)))

    veto_text = ", ".join(veto_reasons) if veto_reasons else "None"
    combo_text = ", ".join(combo_triggers) if combo_triggers else "None"

    lines.extend(
        [
            "",
            "## Survival & Governance Gate",
            "",
            "| Quant-Only Gate | Augmented Gate | Max Weight Cap | Fragility Score |",
            "| :--- | :--- | ---: | ---: |",
            (
                f"| `{_escape_cell(quant_only_gate)}` | `{_escape_cell(augmented_gate)}` "
                f"| {_fmt_pct(max_weight_cap)} | {_fmt_num(fragility_score)} |"
            ),
            "",
            "| Governance Trigger | Details |",
            "| :--- | :--- |",
            f"| **Veto Reasons** | {_escape_cell(veto_text)} |",
            f"| **Combo Triggers** | {_escape_cell(combo_text)} |",
        ]
    )

    # 3. Forensic Accounting Reconciliation Waterfall
    entries = _extract_audit_entries(data)
    lines.extend(
        [
            "",
            "## Forensic Accounting Reconciliation Waterfall",
            "",
        ]
    )
    if entries:
        lines.extend(
            [
                "| Slot | Line Item | Raw Value | Adjustment | Clean Value | Source | Overridden Heuristic | Rationale |",
                "| :--- | :--- | ---: | ---: | ---: | :--- | :--- | :--- |",
            ]
        )
        for entry in entries:
            slot = _escape_cell(entry.get("slot"))
            line_item = _escape_cell(entry.get("line_item"))
            raw_val = _fmt_num(entry.get("raw_value"))
            adj_val = _fmt_signed_num(
                entry.get("adjustment_amount")
                if entry.get("adjustment_amount") is not None
                else entry.get("delta")
            )
            clean_val = _fmt_num(entry.get("clean_value"))
            source = _escape_cell(entry.get("source"))
            overridden = _fmt_bool_or_str(entry.get("overridden_heuristic"))
            raw_rationale = str(entry.get("rationale") or "")
            ev_refs = _as_str_list(entry.get("evidence_refs"))
            ev_locs = _as_str_list(entry.get("evidence_locators"))
            replaced_amt = entry.get("replaced_amount")
            trace_bits: list[str] = []
            if replaced_amt is not None:
                trace_bits.append(f"replaced={_fmt_num(replaced_amt)}")
            if ev_refs:
                trace_bits.append("refs=" + ",".join(ev_refs))
            if ev_locs:
                trace_bits.append("loc=" + ";".join(ev_locs))
            if trace_bits:
                raw_rationale = f"{raw_rationale} [{' | '.join(trace_bits)}]"
            rationale = _escape_cell(raw_rationale)
            lines.append(
                f"| {slot} | {line_item} | {raw_val} | {adj_val} | {clean_val} "
                f"| {source} | {overridden} | {rationale} |"
            )
    else:
        lines.append("_No forensic accounting adjustments recorded._")

    # 4. Expectations & Floor Valuation
    val_sec = _as_dict_or_empty(
        _first_present(
            [data],
            ("expectations", "valuation", "floor_valuation", "expectations_valuation"),
        )
    )
    val_sources = [val_sec, data]

    current_price = _first_present(val_sources, ("current_price", "price", "market_price"))
    clean_asset_floor = _first_present(
        val_sources,
        ("clean_asset_floor_per_share", "clean_asset_floor", "asset_floor", "nav_floor"),
    )
    clean_epv_floor = _first_present(
        val_sources,
        ("clean_epv_per_share", "clean_epv_floor", "epv_floor", "epv_mid"),
    )
    wacc_band_text = _format_wacc_band(data, val_sec)
    implied_fcf_cagr = _first_present(
        val_sources,
        ("implied_5y_fcf_cagr", "implied_revenue_cagr", "implied_fcf_cagr", "implied_growth", "g_implied"),
    )
    base_rate_prob = _first_present(
        val_sources,
        (
            "base_rate_probability",
            "base_rate_feasibility",
            "base_rate_prob",
            "p_g_ge_implied",
            "feasibility_probability",
        ),
    )
    regime_label = str(
        _first_present(val_sources, ("regime_label", "valuation_regime"), default="N/A")
    )

    lines.extend(
        [
            "",
            "## Expectations & Floor Valuation",
            "",
            "| Metric | Value |",
            "| :--- | :--- |",
        ]
    )
    if current_price is not None:
        lines.append(f"| **Current Price** | {_fmt_num(current_price)} |")
    lines.extend(
        [
            f"| **Clean Asset Floor** | {_fmt_num(clean_asset_floor)} |",
            f"| **Clean EPV Floor** | {_fmt_num(clean_epv_floor)} |",
            f"| **EPV WACC Band** | {_escape_cell(wacc_band_text)} |",
            f"| **Implied 5Y FCF CAGR** | {_fmt_pct(implied_fcf_cagr)} |",
            f"| **Base-Rate Feasibility P(g >= g_implied)** | {_fmt_pct(base_rate_prob, decimals=1)} |",
            f"| **Regime Label** | `{_escape_cell(regime_label)}` |",
        ]
    )

    # 5. Period Window, Warnings & Blocked Metrics (P0 Task 05 disclosure)
    lineage_sec = _as_dict_or_empty(data.get("data_lineage"))
    norm_sec = _as_dict_or_empty(data.get("normalized"))
    norm_win = _as_dict_or_empty(
        _first_present([norm_sec, lineage_sec], ("normalization_window",))
    )
    blocked_list = _as_str_list(
        _first_present([lineage_sec, val_sec, norm_win], ("blocked_metrics",))
    )
    warn_list = _as_str_list(
        _first_present([lineage_sec, norm_win], ("warnings",))
    )
    if norm_win or blocked_list or warn_list:
        fy_periods = _as_str_list(norm_win.get("fy_periods"))
        excluded_interim = _as_str_list(norm_win.get("excluded_interim_periods"))
        bs_period = norm_win.get("balance_sheet_period")
        ttm_op = norm_win.get("latest_ttm_operating_profit")
        ttm_end = norm_win.get("latest_ttm_period_end")
        ttm_text = (
            f"{_fmt_num(ttm_op)} (as of {_escape_cell(ttm_end)})"
            if ttm_op is not None
            else "N/A"
        )
        lines.extend(
            [
                "",
                "## Period Window & Data Quality",
                "",
                "| Field | Value |",
                "| :--- | :--- |",
                f"| **Balance Sheet Snapshot** | {_escape_cell(bs_period)} |",
                f"| **FY Normalization Window** | {_escape_cell(', '.join(fy_periods) if fy_periods else 'None')} |",
                f"| **Excluded Interim YTD Periods** | {_escape_cell(', '.join(excluded_interim) if excluded_interim else 'None')} |",
                f"| **Latest TTM Operating Profit** | {ttm_text} |",
                f"| **Blocked Metrics** | {_escape_cell(', '.join(blocked_list) if blocked_list else 'None')} |",
                f"| **Warnings** | {_escape_cell('; '.join(warn_list) if warn_list else 'None')} |",
            ]
        )

    return "\n".join(lines) + "\n"
