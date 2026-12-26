"""Persistent human/agent case inputs loader and P3/P4 wiring helpers.

Loads optional per-case JSON contracts without introducing any LLM or network coupling:
- ``<case>/inputs/qualitative_facts.json`` (verified footnote/governance facts)
- ``<case>/inputs/assumptions.json`` (versioned 3-scenario operating assumptions,
  stress shocks, optional prior baseline, and pre-disclosure locked forecasts)
"""

from __future__ import annotations

from equity_valuation_risk.common.numerics import (
    infer_period_slot,
    normalize_period_tag,
    period_sort_key,
)

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from equity_valuation_risk.common.numerics import finite_float, norm_ymd, safe_int
from equity_valuation_risk.core.forecast import (
    ForecastAssumption,
    ScenarioForecastInput,
    SegmentDriverYear,
    SegmentForecastInput,
    run_three_scenario_forecast,
)
from equity_valuation_risk.core.valuation_attribution import (
    StressShock,
    compute_valuation_attribution,
    run_stress_tests,
)
from equity_valuation_risk.research.monitoring import extract_period_metric
from equity_valuation_risk.research.review import LockedForecastComparison


def _read_optional_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise TypeError(f"Expected JSON object in {path}, got {type(data).__name__}")
    return data


def load_case_qualitative_facts(
    case_dir: str | Path,
    *,
    override_path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Load verified qualitative facts from override path or standardized case inputs."""
    if override_path is not None:
        return _read_optional_json_dict(Path(override_path))
    root = Path(case_dir)
    for cand in (root / "inputs" / "qualitative_facts.json", root / "qualitative_facts.json"):
        loaded = _read_optional_json_dict(cand)
        if loaded is not None:
            return loaded
    return None


def load_case_assumptions(
    case_dir: str | Path,
    *,
    override_path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Load versioned operating assumptions from override path or standardized case inputs."""
    if override_path is not None:
        return _read_optional_json_dict(Path(override_path))
    root = Path(case_dir)
    for cand in (root / "inputs" / "assumptions.json", root / "assumptions.json"):
        loaded = _read_optional_json_dict(cand)
        if loaded is not None:
            return loaded
    return None


def _parse_int_float_map(raw: Any) -> dict[int, float]:
    if not isinstance(raw, Mapping):
        return {}
    out: dict[int, float] = {}
    for k, v in raw.items():
        num = finite_float(v)
        if num is None:
            continue
        yr = safe_int(k, 0)
        if yr > 0:
            out[yr] = num
    return out


def _serialize_int_float_map(mapping: Mapping[int, float]) -> dict[str, float]:
    return {str(int(k)): float(v) for k, v in sorted(mapping.items())}


def _parse_assumption(raw: Mapping[str, Any]) -> ForecastAssumption:
    val = finite_float(raw.get("value"))
    if val is None:
        raise ValueError(f"Invalid finite value in ForecastAssumption: {raw.get('value')!r}")
    return ForecastAssumption(
        assumption_id=str(raw["assumption_id"]),
        metric=str(raw["metric"]),
        scope=str(raw.get("scope", "consolidated")),
        period=str(raw.get("period", "")),
        scenario=str(raw.get("scenario", "base")),
        value=val,
        unit=str(raw.get("unit", "")),
        source_type=str(raw.get("source_type", "researcher_confirmed")),
        rationale=str(raw.get("rationale", "")),
        author=str(raw.get("author", "researcher")),
        confirmed_at=(
            str(raw["confirmed_at"]) if raw.get("confirmed_at") is not None else None
        ),
        version=safe_int(raw.get("version"), 1),
        is_confirmed=bool(raw.get("is_confirmed", False)),
    )


def parse_scenario_forecast_input(raw: Mapping[str, Any]) -> ScenarioForecastInput:
    """Parse a JSON mapping into ``core.forecast.ScenarioForecastInput``."""
    raw_segments = raw.get("segments") or ()
    segments: list[SegmentForecastInput] = []
    for seg in raw_segments:
        if not isinstance(seg, Mapping):
            continue
        drivers: list[SegmentDriverYear] = []
        for drv in seg.get("drivers") or ():
            if not isinstance(drv, Mapping):
                continue
            drivers.append(
                SegmentDriverYear(
                    year=safe_int(drv["year"], 0),
                    volume=finite_float(drv.get("volume")),
                    asp=finite_float(drv.get("asp")),
                    unit_cost=finite_float(drv.get("unit_cost")),
                    revenue_growth_fallback=finite_float(drv.get("revenue_growth_fallback")),
                    gross_margin_fallback=finite_float(drv.get("gross_margin_fallback")),
                    capacity=finite_float(drv.get("capacity")),
                )
            )
        segments.append(
            SegmentForecastInput(
                segment_id=str(seg["segment_id"]),
                name=str(seg.get("name", seg["segment_id"])),
                base_revenue=finite_float(seg.get("base_revenue"), 0.0) or 0.0,
                base_gross_margin=finite_float(seg.get("base_gross_margin"), 0.0) or 0.0,
                drivers=tuple(drivers),
            )
        )

    assumptions = tuple(
        _parse_assumption(item)
        for item in (raw.get("assumptions") or ())
        if isinstance(item, Mapping)
    )
    return ScenarioForecastInput(
        scenario=str(raw.get("scenario", "base")),
        base_year=safe_int(raw.get("base_year"), 0),
        segments=tuple(segments),
        opex_ratio_by_year=_parse_int_float_map(raw.get("opex_ratio_by_year")),
        tax_rate=finite_float(raw.get("tax_rate"), 0.25) or 0.0,
        da_ratio_of_revenue=finite_float(raw.get("da_ratio_of_revenue"), 0.0) or 0.0,
        total_capex_by_year=_parse_int_float_map(raw.get("total_capex_by_year")),
        nwc_ratio_of_revenue=finite_float(raw.get("nwc_ratio_of_revenue"), 0.0) or 0.0,
        base_nwc=finite_float(raw.get("base_nwc"), 0.0) or 0.0,
        base_net_debt=finite_float(raw.get("base_net_debt"), 0.0) or 0.0,
        diluted_shares=finite_float(raw.get("diluted_shares"), 0.0) or 0.0,
        wacc=finite_float(raw.get("wacc"), 0.0) or 0.0,
        terminal_growth=finite_float(raw.get("terminal_growth"), 0.0) or 0.0,
        intersegment_elimination_by_year=_parse_int_float_map(
            raw.get("intersegment_elimination_by_year")
        ),
        unallocated_revenue_by_year=_parse_int_float_map(raw.get("unallocated_revenue_by_year")),
        minority_interest=finite_float(raw.get("minority_interest"), 0.0) or 0.0,
        non_operating_assets=finite_float(raw.get("non_operating_assets"), 0.0) or 0.0,
        assumptions=assumptions,
    )


def serialize_scenario_forecast_input(spec: ScenarioForecastInput) -> dict[str, Any]:
    """Losslessly serialize ``ScenarioForecastInput`` to RFC-8259 JSON-safe dict."""
    return {
        "scenario": spec.scenario,
        "base_year": spec.base_year,
        "segments": [
            {
                "segment_id": seg.segment_id,
                "name": seg.name,
                "base_revenue": seg.base_revenue,
                "base_gross_margin": seg.base_gross_margin,
                "drivers": [
                    {
                        "year": drv.year,
                        "volume": drv.volume,
                        "asp": drv.asp,
                        "unit_cost": drv.unit_cost,
                        "revenue_growth_fallback": drv.revenue_growth_fallback,
                        "gross_margin_fallback": drv.gross_margin_fallback,
                        "capacity": drv.capacity,
                    }
                    for drv in seg.drivers
                ],
            }
            for seg in spec.segments
        ],
        "opex_ratio_by_year": _serialize_int_float_map(spec.opex_ratio_by_year),
        "tax_rate": spec.tax_rate,
        "da_ratio_of_revenue": spec.da_ratio_of_revenue,
        "total_capex_by_year": _serialize_int_float_map(spec.total_capex_by_year),
        "nwc_ratio_of_revenue": spec.nwc_ratio_of_revenue,
        "base_nwc": spec.base_nwc,
        "base_net_debt": spec.base_net_debt,
        "diluted_shares": spec.diluted_shares,
        "wacc": spec.wacc,
        "terminal_growth": spec.terminal_growth,
        "intersegment_elimination_by_year": _serialize_int_float_map(
            spec.intersegment_elimination_by_year
        ),
        "unallocated_revenue_by_year": _serialize_int_float_map(spec.unallocated_revenue_by_year),
        "minority_interest": spec.minority_interest,
        "non_operating_assets": spec.non_operating_assets,
        "assumptions": [a.to_dict() for a in spec.assumptions],
    }


def parse_stress_shocks(raw_shocks: Sequence[Mapping[str, Any]]) -> list[StressShock]:
    """Parse stress shock dicts into ``StressShock`` records."""
    out: list[StressShock] = []
    for item in raw_shocks:
        if not isinstance(item, Mapping):
            continue
        out.append(
            StressShock(
                shock_id=str(item["shock_id"]),
                name=str(item.get("name", item["shock_id"])),
                volume_shock_pct=finite_float(item.get("volume_shock_pct"), 0.0) or 0.0,
                unit_cost_shock_pct=finite_float(item.get("unit_cost_shock_pct"), 0.0) or 0.0,
                nwc_ratio_delta=finite_float(item.get("nwc_ratio_delta"), 0.0) or 0.0,
                wacc_delta=finite_float(item.get("wacc_delta"), 0.0) or 0.0,
                refinancing_blocked=bool(item.get("refinancing_blocked", False)),
                source_note=str(item.get("source_note", "researcher_stress_assumption")),
            )
        )
    return out


def _default_stress_shocks() -> list[StressShock]:
    return [
        StressShock(
            shock_id="volume_down_15pct",
            name="销量下降 15%",
            volume_shock_pct=-0.15,
            source_note="evr_default_standard_shock",
        ),
        StressShock(
            shock_id="unit_cost_up_8pct",
            name="单位成本上升 8%",
            unit_cost_shock_pct=0.08,
            source_note="evr_default_standard_shock",
        ),
    ]


def _pit_periods_from_ledger(ledger: Mapping[str, Any], decision_at: str) -> list[dict[str, Any]]:
    eff_cut = norm_ymd(decision_at) if decision_at else ""
    out: list[dict[str, Any]] = []
    for p in ledger.get("periods") or ():
        if not isinstance(p, Mapping):
            continue
        pub_raw = str(p.get("known_at") or p.get("published_date") or "").strip()
        if eff_cut:
            cmp_key = norm_ymd(pub_raw) if pub_raw else norm_ymd(normalize_period_tag(p.get("report_period")))
            if not cmp_key or cmp_key > eff_cut:
                continue
        out.append(dict(p))
    out.sort(key=lambda x: period_sort_key(x.get("report_period")))
    return out


def build_locked_forecast_comparisons(
    locked_specs: Sequence[Mapping[str, Any]],
    ledger: Mapping[str, Any],
    *,
    decision_at: str,
) -> list[LockedForecastComparison]:
    """Compare locked pre-disclosure forecasts against PIT actuals from a ledger."""
    periods = _pit_periods_from_ledger(ledger, decision_at)
    by_period: dict[str, dict[str, Any]] = {}
    by_year_slot: dict[tuple[int, str], dict[str, Any]] = {}
    for p in periods:
        rp = str(p.get("report_period") or "").strip()
        if not rp:
            continue
        norm_rp = normalize_period_tag(rp)
        by_period[rp] = p
        if norm_rp:
            by_period[norm_rp] = p
        slot = infer_period_slot(p.get("period_type"), rp)
        if len(norm_rp) >= 4 and norm_rp[:4].isdigit() and slot != "UNKNOWN":
            by_year_slot[(int(norm_rp[:4]), slot)] = p

    out: list[LockedForecastComparison] = []
    for spec in locked_specs:
        if not isinstance(spec, Mapping):
            continue
        rp = str(spec.get("report_period") or "").strip()
        metric = str(spec.get("metric") or "").strip()
        if not rp or not metric:
            continue
        actual = finite_float(spec.get("actual_value"))
        if actual is None:
            norm_spec_rp = normalize_period_tag(rp)
            period_row = by_period.get(rp) or by_period.get(norm_spec_rp)
            if period_row is None:
                continue
            slot = infer_period_slot(period_row.get("period_type"), period_row.get("report_period"))
            yr = int(norm_spec_rp[:4]) if len(norm_spec_rp) >= 4 and norm_spec_rp[:4].isdigit() else None
            prev_row = by_year_slot.get((yr - 1, slot)) if (yr is not None and slot != "UNKNOWN") else None
            actual = extract_period_metric(period_row, prev_row, metric)
            if actual is None:
                continue

        pre_g = finite_float(spec.get("pre_guidance_forecast"))
        pre_o = finite_float(spec.get("pre_official_forecast"))
        g_range_raw = spec.get("guidance_range")
        g_range: tuple[float, float] | None = None
        if isinstance(g_range_raw, (list, tuple)) and len(g_range_raw) == 2:
            lo = finite_float(g_range_raw[0])
            hi = finite_float(g_range_raw[1])
            if lo is not None and hi is not None and lo <= hi:
                g_range = (lo, hi)

        out.append(
            LockedForecastComparison(
                report_period=rp,
                metric=metric,
                pre_guidance_forecast=pre_g,
                pre_official_forecast=pre_o,
                actual_value=actual,
                guidance_range=g_range,
            )
        )
    return out


def _extract_scenarios_list(raw_scenarios: Any) -> list[ScenarioForecastInput]:
    parsed: list[ScenarioForecastInput] = []
    if isinstance(raw_scenarios, Mapping):
        for name, item in raw_scenarios.items():
            if not isinstance(item, Mapping):
                continue
            merged = dict(item)
            merged.setdefault("scenario", str(name))
            parsed.append(parse_scenario_forecast_input(merged))
    elif isinstance(raw_scenarios, Sequence) and not isinstance(raw_scenarios, (str, bytes)):
        for item in raw_scenarios:
            if isinstance(item, Mapping):
                parsed.append(parse_scenario_forecast_input(item))
    return parsed


def _latest_liquidity(ledger: Mapping[str, Any], decision_at: str) -> tuple[float, float]:
    periods = _pit_periods_from_ledger(ledger, decision_at)
    if not periods:
        return (0.0, 0.0)
    latest = periods[-1]
    cash = finite_float(latest.get("cash_and_equivalents_end"))
    if cash is None:
        monetary = finite_float(latest.get("monetary_funds"), 0.0) or 0.0
        restricted = finite_float(latest.get("restricted_cash"), 0.0) or 0.0
        cash = max(0.0, monetary - restricted)
    st_debt = (finite_float(latest.get("short_term_debt"), 0.0) or 0.0) + (
        finite_float(latest.get("noncurrent_liab_1y"), 0.0) or 0.0
    )
    return (max(0.0, cash), max(0.0, st_debt))


def evaluate_case_assumptions(
    assumptions_doc: Mapping[str, Any],
    ledger: Mapping[str, Any],
    *,
    decision_at: str,
    previous_snapshot: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate persisted case assumptions into forecast, stress tests, attribution & comparisons."""
    warnings: list[str] = []
    assumptions_version = str(assumptions_doc.get("version") or "v1")
    archetype = str(ledger.get("archetype") or "INDUSTRIAL")

    forecast_bundle: dict[str, Any] | None = None
    stress_test_results: list[dict[str, Any]] | None = None
    valuation_attribution: dict[str, Any] | None = None
    base_spec: ScenarioForecastInput | None = None

    raw_scenarios = assumptions_doc.get("scenarios")
    if raw_scenarios:
        scenario_specs = _extract_scenarios_list(raw_scenarios)
        if scenario_specs:
            forecast_bundle = run_three_scenario_forecast(scenario_specs, archetype=archetype)
            for sc in scenario_specs:
                if sc.scenario.strip().lower() == "base":
                    base_spec = sc
                    break
            if base_spec is None:
                base_spec = scenario_specs[0]
            forecast_bundle["base_scenario_input"] = serialize_scenario_forecast_input(base_spec)

    if base_spec is not None:
        raw_shocks = assumptions_doc.get("stress_shocks")
        shocks: list[StressShock] = []
        if isinstance(raw_shocks, Sequence) and not isinstance(raw_shocks, (str, bytes)):
            shocks = parse_stress_shocks(raw_shocks)
        elif bool(assumptions_doc.get("run_default_stress", False)):
            shocks = _default_stress_shocks()
        if shocks:
            cash, st_debt = _latest_liquidity(ledger, decision_at)
            try:
                outcomes = run_stress_tests(
                    base_spec,
                    shocks,
                    unrestricted_cash=cash,
                    short_term_debt=st_debt,
                    archetype=archetype,
                )
                stress_test_results = [o.to_dict() for o in outcomes]
            except (TypeError, ValueError) as exc:
                warnings.append(f"Stress test evaluation skipped: {exc}")

        prior_spec: ScenarioForecastInput | None = None
        if isinstance(assumptions_doc.get("prior_base_scenario"), Mapping):
            try:
                prior_spec = parse_scenario_forecast_input(assumptions_doc["prior_base_scenario"])
            except (KeyError, TypeError, ValueError) as exc:
                warnings.append(f"Invalid prior_base_scenario: {exc}")
        elif isinstance(previous_snapshot, Mapping):
            prev_fc = (
                (previous_snapshot.get("modules") or {})
                .get("forecast", {})
                .get("metrics", {})
            )
            prev_base_raw = prev_fc.get("base_scenario_input") if isinstance(prev_fc, Mapping) else None
            if isinstance(prev_base_raw, Mapping):
                try:
                    prior_spec = parse_scenario_forecast_input(prev_base_raw)
                except (KeyError, TypeError, ValueError) as exc:
                    warnings.append(f"Could not parse previous snapshot base_scenario_input: {exc}")

        if prior_spec is not None:
            prior_price: float | None = None
            if isinstance(previous_snapshot, Mapping):
                prev_exp = (previous_snapshot.get("verdict") or {}).get("expectations") or {}
                prior_price = finite_float(prev_exp.get("current_price"))
            curr_mkt = ledger.get("market_data") or {}
            curr_price = finite_float(curr_mkt.get("price")) if isinstance(curr_mkt, Mapping) else None
            try:
                attr = compute_valuation_attribution(
                    prior_spec,
                    base_spec,
                    prior_price=prior_price,
                    current_price=curr_price,
                    archetype=archetype,
                )
                valuation_attribution = attr.to_dict()
            except ValueError as exc:
                warnings.append(f"Valuation attribution skipped: {exc}")

    locked_specs = assumptions_doc.get("locked_forecasts") or ()
    forecast_comparisons = (
        build_locked_forecast_comparisons(locked_specs, ledger, decision_at=decision_at)
        if isinstance(locked_specs, Sequence) and not isinstance(locked_specs, (str, bytes))
        else []
    )

    return {
        "assumptions_version": assumptions_version,
        "forecast_bundle": forecast_bundle,
        "valuation_attribution": valuation_attribution,
        "stress_test_results": stress_test_results,
        "forecast_comparisons": forecast_comparisons,
        "warnings": warnings,
    }


__all__ = [
    "build_locked_forecast_comparisons",
    "evaluate_case_assumptions",
    "load_case_assumptions",
    "load_case_qualitative_facts",
    "parse_scenario_forecast_input",
    "parse_stress_shocks",
    "serialize_scenario_forecast_input",
]
