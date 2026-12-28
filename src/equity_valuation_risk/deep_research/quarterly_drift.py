"""P1.1 Dual-Track Quarterly/TTM Marginal Deterioration Engine.

Evaluates point-in-time (PIT) filtered financial ledgers across both A-share
cumulative YTD/FY reporting tracks and US/HK single-quarter reporting tracks by
reusing ``equity_valuation_risk.core.periods`` for all single-quarter and TTM
derivation math and ``equity_valuation_risk.research.gaps`` for explicit missing
data declarations.
"""

from __future__ import annotations

from equity_valuation_risk.common.numerics import parse_iso_date

import json
import math
from collections.abc import Mapping
from typing import Any

from equity_valuation_risk.core.ledger import (
    CanonicalFinancialLedger,
    parse_pit_timestamp,
)
from equity_valuation_risk.core.periods import (
    PeriodObservation,
    derive_single_quarters,
    derive_ttm,
    normalize_period_end,
)
from equity_valuation_risk.research.gaps import (
    DataGap,
    ModuleStatus,
    ResearchModuleResult,
)

_MODULE_NAME = "quarterly_drift"
_MODEL_VERSION = "1.0.0"

_CN_MARKETS: frozenset[str] = frozenset({"CN", "A_SHARE", "CN_A", "ASHARE", "SH", "SZ", "BJ"})

_QUARTER_END_MONTH_DAY: dict[int, tuple[int, int]] = {
    1: (3, 31),
    2: (6, 30),
    3: (9, 30),
    4: (12, 31),
}
_MONTH_TO_QUARTER: dict[int, int] = {3: 1, 6: 2, 9: 3, 12: 4}
_LEADING_DEMAND_FIELDS: tuple[str, ...] = (
    "contract_liabilities",
    "rpo_or_crpo",
    "crpo",
    "rpo",
    "deferred_revenue",
    "advance_receipts",
)


def _finite_or_none(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _opt_float(obj: Any, *names: str) -> float | None:
    """Defensively read the first finite float attribute among ``names``."""
    for name in names:
        val = getattr(obj, name, None)
        num = _finite_or_none(val)
        if num is not None:
            return num
    return None


def _safe_div(num: float | None, den: float | None) -> float | None:
    if num is None or den is None or den == 0.0:
        return None
    res = num / den
    return res if math.isfinite(res) else None


def _pct_change(curr: float | None, prev: float | None) -> float | None:
    if curr is None or prev is None or prev <= 0.0:
        return None
    res = (curr - prev) / prev
    return res if math.isfinite(res) else None


def _parse_quarter_end(period_end: str) -> tuple[int, int] | None:
    d = parse_iso_date(normalize_period_end(str(period_end)))
    if d is None:
        return None
    q = _MONTH_TO_QUARTER.get(d.month)
    if q is None:
        return None
    _, expected_day = _QUARTER_END_MONTH_DAY[q]
    if d.day != expected_day:
        return None
    return (d.year, q)


def _shift_quarter_end(period_end: str, delta_quarters: int) -> str | None:
    parsed = _parse_quarter_end(period_end)
    if parsed is None:
        return None
    year, q = parsed
    idx = (q - 1) + delta_quarters
    new_year = year + (idx // 4)
    new_q = (idx % 4) + 1
    m, d = _QUARTER_END_MONTH_DAY[new_q]
    return f"{new_year:04d}-{m:02d}-{d:02d}"


def _normalize_utc_iso(ts: str | None) -> str | None:
    if not ts:
        return None
    try:
        dt = parse_pit_timestamp(ts, end_of_day_if_date_only=False)
        return dt.isoformat().replace("+00:00", "Z")
    except ValueError:
        return None


def _infer_period_basis(period: Any, market: str) -> str:
    explicit = getattr(period, "basis", None) or getattr(period, "period_basis", None)
    if explicit is not None and str(explicit).strip():
        raw = str(explicit).strip().upper()
        if raw in {"SINGLE_QUARTER", "QUARTER", "Q"}:
            return "SQ"
        if raw in {"FULL_YEAR", "ANNUAL"}:
            return "FY"
        if raw in {"YEAR_TO_DATE", "CUMULATIVE"}:
            return "YTD"
        return raw

    parsed = _parse_quarter_end(getattr(period, "report_period", ""))
    if market in _CN_MARKETS:
        if parsed is not None and parsed[1] == 4:
            return "FY"
        return "YTD"
    return "SQ"


def _dedupe_periods_by_report_and_basis(periods: list[Any], market: str) -> list[tuple[Any, str]]:
    """Keep the latest PIT-visible revision per (report_period, basis)."""
    best: dict[tuple[str, str], tuple[str, int, Any]] = {}
    for idx, p in enumerate(periods):
        rp = normalize_period_end(str(getattr(p, "report_period", "") or ""))
        if not rp:
            continue
        basis = _infer_period_basis(p, market)
        known_iso = _normalize_utc_iso(getattr(p, "known_at", None)) or ""
        key = (rp, basis)
        prev = best.get(key)
        if prev is None or (known_iso, idx) > (prev[0], prev[1]):
            best[key] = (known_iso, idx, p)
    ordered = sorted(best.items(), key=lambda item: (item[0][0], item[0][1]))
    return [(val[2], key[1]) for key, val in ordered]


def _extract_gross_profit(period: Any) -> float | None:
    gp = _opt_float(period, "gross_profit")
    if gp is not None:
        return gp
    rev = _opt_float(period, "revenue")
    cogs = _opt_float(period, "cost_of_revenue", "cogs", "operating_cost")
    if rev is not None and cogs is not None:
        return rev - cogs
    gm = _opt_float(period, "gross_margin")
    if rev is not None and gm is not None:
        return rev * gm
    return None


def _extract_cogs(period: Any) -> float | None:
    cogs = _opt_float(period, "cost_of_revenue", "cogs", "operating_cost")
    if cogs is not None:
        return cogs
    rev = _opt_float(period, "revenue")
    gp = _opt_float(period, "gross_profit")
    if rev is not None and gp is not None:
        return rev - gp
    gm = _opt_float(period, "gross_margin")
    if rev is not None and gm is not None:
        return rev * (1.0 - gm)
    return None


def _extract_sga(period: Any) -> float | None:
    direct = _opt_float(period, "sga_expense", "sga")
    if direct is not None:
        return direct
    selling = _opt_float(period, "selling_expense", "sales_expense")
    admin = _opt_float(period, "admin_expense", "general_admin_expense")
    if selling is None and admin is None:
        return None
    return (selling or 0.0) + (admin or 0.0)


def _extract_impairment_components(period: Any) -> tuple[float | None, float | None]:
    credit = _opt_float(period, "credit_impairment_loss")
    asset = _opt_float(period, "asset_impairment_loss")
    return credit, asset


def _extract_leading_demand_pair(
    curr_period: Any | None,
    prev_period: Any | None,
) -> tuple[str | None, float | None, float | None]:
    """Match the same leading-demand field across current and YoY periods.

    Skips fields whose prior-year baseline is missing or ``<= 0`` so that a
    default ``contract_liabilities=0.0`` never masks a disclosed ``rpo_or_crpo``.
    """
    if curr_period is None or prev_period is None:
        return None, None, None
    for field_name in _LEADING_DEMAND_FIELDS:
        prev_val = _opt_float(prev_period, field_name)
        curr_val = _opt_float(curr_period, field_name)
        if prev_val is not None and prev_val > 0.0 and curr_val is not None:
            return field_name, curr_val, prev_val
    return None, None, None


def _build_flow_observations(
    period_entries: list[tuple[Any, str]],
    instrument_id: str,
) -> dict[str, list[PeriodObservation]]:
    """Build PeriodObservation lists for all flow metrics from PIT-visible periods."""
    obs_by_metric: dict[str, list[PeriodObservation]] = {
        "revenue": [],
        "gross_profit": [],
        "cogs": [],
        "operating_profit": [],
        "net_profit_parent": [],
        "ocf": [],
        "credit_impairment_loss": [],
        "asset_impairment_loss": [],
        "sga_expense": [],
    }

    for p, basis in period_entries:
        rp = normalize_period_end(str(getattr(p, "report_period", "")))
        known_iso = _normalize_utc_iso(getattr(p, "known_at", None))
        pub = str(getattr(p, "published_date", "") or "") or None
        credit_imp, asset_imp = _extract_impairment_components(p)
        metric_values: tuple[tuple[str, float | None], ...] = (
            ("revenue", _opt_float(p, "revenue")),
            ("gross_profit", _extract_gross_profit(p)),
            ("cogs", _extract_cogs(p)),
            ("operating_profit", _opt_float(p, "operating_profit")),
            ("net_profit_parent", _opt_float(p, "net_profit_parent")),
            ("ocf", _opt_float(p, "ocf")),
            ("credit_impairment_loss", credit_imp),
            ("asset_impairment_loss", asset_imp),
            ("sga_expense", _extract_sga(p)),
        )
        for metric, value in metric_values:
            if value is None:
                continue
            obs_by_metric[metric].append(
                PeriodObservation(
                    observation_id=f"{instrument_id}:{metric}:{rp}:{basis}",
                    instrument_id=instrument_id,
                    metric=metric,
                    scope="consolidated",
                    period_end=rp,
                    basis=basis,
                    value=value,
                    status="reported",
                    published_at=pub,
                    known_at=known_iso,
                    source_ref=f"ledger:{rp}:{basis}",
                )
            )

    return obs_by_metric


def _build_sq_map(observations: list[PeriodObservation]) -> dict[str, PeriodObservation]:
    """Combine directly reported SQ observations with YTD/FY-derived SQ observations."""
    sq_map: dict[str, PeriodObservation] = {}
    for obs in observations:
        if obs.basis == "SQ" and obs.value is not None:
            sq_map[obs.period_end] = obs
    for derived in derive_single_quarters(observations):
        if derived.value is not None and derived.period_end not in sq_map:
            sq_map[derived.period_end] = derived
    return sq_map


def _derive_ttm_value(
    observations: list[PeriodObservation],
    target_period_end: str,
    instrument_id: str,
    metric: str,
) -> float | None:
    if not observations or _parse_quarter_end(target_period_end) is None:
        return None
    ttm = derive_ttm(
        observations,
        target_period_end,
        instrument_id=instrument_id,
        metric=metric,
        scope="consolidated",
    )
    return _finite_or_none(ttm.value)


def _lookup_peer_p75(peer_percentiles: Mapping[str, float] | None, metric: str) -> float | None:
    if not peer_percentiles:
        return None
    candidates = (f"{metric}_p75", f"{metric}_75th", f"{metric}_75", metric)
    for key in candidates:
        if key in peer_percentiles:
            val = _finite_or_none(peer_percentiles[key])
            if val is not None:
                return val
    return None


def _compute_working_capital_days(
    period_ends: list[str],
    stock_by_pe: dict[str, float],
    flow_obs: list[PeriodObservation],
    sq_flow_map: dict[str, PeriodObservation],
    direct_days_by_pe: dict[str, float],
    instrument_id: str,
    metric_name: str,
) -> tuple[dict[str, float], str]:
    """Compute DSO or DIO series on a consistent basis (direct > TTM > annualized SQ)."""
    if all(pe in direct_days_by_pe for pe in period_ends):
        return {pe: direct_days_by_pe[pe] for pe in period_ends}, "direct"

    ttm_days: dict[str, float] = {}
    for pe in period_ends:
        stock = stock_by_pe.get(pe)
        ttm_flow = _derive_ttm_value(flow_obs, pe, instrument_id, metric_name)
        if stock is not None and ttm_flow is not None and ttm_flow > 0.0:
            ttm_days[pe] = stock / ttm_flow * 365.0
    if len(ttm_days) == len(period_ends):
        return ttm_days, "ttm"

    sq_days: dict[str, float] = {}
    for pe in period_ends:
        stock = stock_by_pe.get(pe)
        sq_obs = sq_flow_map.get(pe)
        if stock is not None and sq_obs is not None and sq_obs.value is not None and sq_obs.value > 0.0:
            sq_days[pe] = stock / (sq_obs.value * 4.0) * 365.0
    if len(sq_days) == len(period_ends):
        return sq_days, "sq_annualized"

    return ttm_days or sq_days, "partial"


def _compute_cumulative_3y_ocf_to_ni(
    latest_pe: str,
    sq_ocf_map: dict[str, PeriodObservation],
    sq_ni_map: dict[str, PeriodObservation],
    ocf_obs: list[PeriodObservation],
    ni_obs: list[PeriodObservation],
    instrument_id: str,
) -> float | None:
    """Compute cumulative 3-year OCF / NI from trailing 12 SQs or 3 FYs."""
    trailing_12 = [
        pe
        for offset in range(-11, 1)
        if (pe := _shift_quarter_end(latest_pe, offset)) is not None
    ]
    if len(trailing_12) == 12 and all(
        pe in sq_ocf_map and pe in sq_ni_map for pe in trailing_12
    ):
        ocf_vals = [float(v) for pe in trailing_12 if (v := sq_ocf_map[pe].value) is not None]
        ni_vals = [float(v) for pe in trailing_12 if (v := sq_ni_map[pe].value) is not None]
        total_ocf = sum(ocf_vals, 0.0)
        total_ni = sum(ni_vals, 0.0)
        if total_ni > 0.0:
            return _safe_div(total_ocf, total_ni)

    parsed = _parse_quarter_end(latest_pe)
    if parsed is None:
        return None
    latest_year, latest_q = parsed
    end_fy = latest_year if latest_q == 4 else latest_year - 1
    fy_ends = [f"{yr:04d}-12-31" for yr in (end_fy - 2, end_fy - 1, end_fy)]
    fy_ocfs = [_derive_ttm_value(ocf_obs, pe, instrument_id, "ocf") for pe in fy_ends]
    fy_nis = [_derive_ttm_value(ni_obs, pe, instrument_id, "net_profit_parent") for pe in fy_ends]
    if all(v is not None for v in fy_ocfs) and all(v is not None for v in fy_nis):
        total_ocf = sum([v for v in fy_ocfs if v is not None], 0.0)
        total_ni = sum([v for v in fy_nis if v is not None], 0.0)
        if total_ni > 0.0:
            return _safe_div(total_ocf, total_ni)
    return None


def _sanitize_rfc8259(value: Any) -> Any:
    """Recursively sanitize values for strict RFC-8259 JSON (no NaN/Inf)."""
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return 0.0 if value == 0.0 else round(value, 6)
    if isinstance(value, dict):
        return {str(k): _sanitize_rfc8259(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_rfc8259(v) for v in value]
    return value


def evaluate_quarterly_drift(
    ledger: CanonicalFinancialLedger,
    *,
    decision_at: str | None = None,
    peer_percentiles: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Run the P1.1 Dual-Track Quarterly/TTM Marginal Deterioration Engine.

    Args:
        ledger: Canonical financial ledger containing PIT-stamped financial periods.
        decision_at: Optional PIT cutoff timestamp (defaults to ``ledger.as_of``).
        peer_percentiles: Optional peer 75th-percentile thresholds for working-capital
            checks (e.g. ``{"dso_p75": 60.0, "dio_p75": 90.0}``).

    Returns:
        Strict RFC-8259 JSON-serializable dictionary containing ``status``,
        ``market``, ``single_quarter_count``, ``ttm_metrics``, ``red_flags``,
        ``data_gaps``, and ``summary``.
    """
    market = str(getattr(ledger, "market", "CN") or "CN").strip().upper()
    instrument_id = str(getattr(ledger, "instrument_id", "") or getattr(ledger, "symbol", "") or "UNKNOWN")
    eff_decision_at = decision_at if decision_at is not None else str(getattr(ledger, "as_of", "") or "")

    visible_periods = ledger.pit_periods(eff_decision_at) if eff_decision_at else []
    period_entries = _dedupe_periods_by_report_and_basis(visible_periods, market)

    data_gaps: list[DataGap] = []
    red_flags: list[dict[str, Any]] = []

    if not period_entries:
        gap = DataGap(
            gap_id="qtr_drift_no_pit_periods",
            module=_MODULE_NAME,
            missing_field="pit_periods",
            missing_reason="not_disclosed",
            blocked_metrics=("fq_qtr_001", "fq_qtr_002", "fq_qtr_003", "fq_qtr_004", "fq_qtr_005"),
            fallback_method="none",
            remediation="Provide PIT-stamped quarterly/YTD/FY financial periods with known_at <= decision_at.",
        )
        data_gaps.append(gap)
        mod_res = ResearchModuleResult(
            module=_MODULE_NAME,
            status=ModuleStatus.BLOCKED,
            metrics={"single_quarter_count": 0},
            gaps=tuple(data_gaps),
            model_version=_MODEL_VERSION,
        )
        return _finalize_payload(
            status=ModuleStatus.BLOCKED,
            market=market,
            decision_at=eff_decision_at,
            latest_period=None,
            single_quarter_count=0,
            ttm_metrics={},
            red_flags=[],
            data_gaps=data_gaps,
            summary="Blocked: no PIT-visible financial periods available for quarterly drift analysis.",
            module_result=mod_res,
        )

    # Index latest period object per report_period for point-in-time balance-sheet items
    period_by_pe: dict[str, Any] = {}
    for p, _basis in period_entries:
        period_by_pe[normalize_period_end(str(getattr(p, "report_period", "")))] = p

    obs_by_metric = _build_flow_observations(period_entries, instrument_id)
    sq_maps = {metric: _build_sq_map(obs_list) for metric, obs_list in obs_by_metric.items()}

    sq_rev_map = sq_maps["revenue"]
    sq_gp_map = sq_maps["gross_profit"]
    sq_cogs_map = sq_maps["cogs"]
    sq_op_map = sq_maps["operating_profit"]
    sq_ni_map = sq_maps["net_profit_parent"]
    sq_ocf_map = sq_maps["ocf"]
    sq_credit_imp_map = sq_maps["credit_impairment_loss"]
    sq_asset_imp_map = sq_maps["asset_impairment_loss"]
    sq_sga_map = sq_maps["sga_expense"]

    single_quarter_count = len(sq_rev_map)
    all_period_ends = sorted(period_by_pe.keys())
    latest_pe = max(sq_rev_map.keys()) if sq_rev_map else all_period_ends[-1]
    yoy_pe = _shift_quarter_end(latest_pe, -4)
    prev_pe = _shift_quarter_end(latest_pe, -1)
    prev2_pe = _shift_quarter_end(latest_pe, -2)

    # Derive TTM metrics at latest_pe via core.periods.derive_ttm
    ttm_revenue = _derive_ttm_value(obs_by_metric["revenue"], latest_pe, instrument_id, "revenue")
    ttm_gp = _derive_ttm_value(obs_by_metric["gross_profit"], latest_pe, instrument_id, "gross_profit")
    ttm_op = _derive_ttm_value(obs_by_metric["operating_profit"], latest_pe, instrument_id, "operating_profit")
    ttm_ni = _derive_ttm_value(obs_by_metric["net_profit_parent"], latest_pe, instrument_id, "net_profit_parent")
    ttm_ocf = _derive_ttm_value(obs_by_metric["ocf"], latest_pe, instrument_id, "ocf")
    ttm_gm = _safe_div(ttm_gp, ttm_revenue) if (ttm_revenue is not None and ttm_revenue > 0.0) else None
    ttm_ocf_to_ni = _safe_div(ttm_ocf, ttm_ni) if (ttm_ni is not None and ttm_ni > 0.0) else None

    # Prior FY OCF/NI via derive_ttm at (latest_year - 1)-12-31
    parsed_latest = _parse_quarter_end(latest_pe)
    prior_fy_pe = f"{parsed_latest[0] - 1:04d}-12-31" if parsed_latest is not None else None
    prior_fy_ocf = (
        _derive_ttm_value(obs_by_metric["ocf"], prior_fy_pe, instrument_id, "ocf")
        if prior_fy_pe
        else None
    )
    prior_fy_ni = (
        _derive_ttm_value(obs_by_metric["net_profit_parent"], prior_fy_pe, instrument_id, "net_profit_parent")
        if prior_fy_pe
        else None
    )
    prior_fy_ocf_to_ni = (
        _safe_div(prior_fy_ocf, prior_fy_ni)
        if (prior_fy_ni is not None and prior_fy_ni > 0.0)
        else None
    )

    cum_3y_ocf_to_ni = _compute_cumulative_3y_ocf_to_ni(
        latest_pe,
        sq_ocf_map,
        sq_ni_map,
        obs_by_metric["ocf"],
        obs_by_metric["net_profit_parent"],
        instrument_id,
    )

    # Single-quarter gross margin series
    sq_gm_map: dict[str, float] = {}
    for pe in sorted(sq_rev_map.keys()):
        rev_val = sq_rev_map[pe].value
        gp_obs = sq_gp_map.get(pe)
        if rev_val is not None and rev_val > 0.0 and gp_obs is not None and gp_obs.value is not None:
            gm = _safe_div(gp_obs.value, rev_val)
            if gm is not None:
                sq_gm_map[pe] = gm

    # Latest single-quarter revenue YoY (fallback to YTD YoY if SQ unavailable)
    latest_sq_rev = sq_rev_map[latest_pe].value if latest_pe in sq_rev_map else None
    yoy_sq_rev = sq_rev_map[yoy_pe].value if (yoy_pe and yoy_pe in sq_rev_map) else None
    sq_rev_yoy = _pct_change(latest_sq_rev, yoy_sq_rev)
    if sq_rev_yoy is None and yoy_pe and latest_pe in period_by_pe and yoy_pe in period_by_pe:
        sq_rev_yoy = _pct_change(
            _opt_float(period_by_pe[latest_pe], "revenue"),
            _opt_float(period_by_pe[yoy_pe], "revenue"),
        )

    rule_modes: dict[str, str] = {}

    # Helper to compute reported-basis gross margin for a given period_end
    def _period_gm(pe: str | None) -> float | None:
        if not pe:
            return None
        if pe in sq_gm_map:
            return sq_gm_map[pe]
        p_obj = period_by_pe.get(pe)
        if p_obj is None:
            return None
        rev = _opt_float(p_obj, "revenue")
        gp = _extract_gross_profit(p_obj)
        if rev is not None and rev > 0.0 and gp is not None:
            return _safe_div(gp, rev)
        return None

    # ------------------------------------------------------------------
    # Rule 1: fq_qtr_001 — Single-Quarter Gross Margin Breakdown (with YoY fallback)
    # ------------------------------------------------------------------
    latest_sq_gm = sq_gm_map.get(latest_pe)
    prior_gm_values = [sq_gm_map[pe] for pe in sorted(sq_gm_map.keys()) if pe < latest_pe][-12:]
    if latest_sq_gm is not None and len(prior_gm_values) >= 8:
        rule_modes["fq_qtr_001"] = "full_window"
        trailing_mean_gm = sum(prior_gm_values) / len(prior_gm_values)
        trailing_min_gm = min(prior_gm_values)
        gm_drop = trailing_mean_gm - latest_sq_gm
        if gm_drop > 0.03 and latest_sq_gm < trailing_min_gm:
            red_flags.append(
                {
                    "rule_id": "fq_qtr_001",
                    "severity": "high",
                    "title": "Single-Quarter Gross Margin Breakdown",
                    "description": (
                        f"{latest_pe} single-quarter gross margin ({latest_sq_gm:.2%}) dropped "
                        f"{gm_drop * 10000:.0f} bps below trailing {len(prior_gm_values)}Q mean "
                        f"({trailing_mean_gm:.2%}) and below trailing 3-year min ({trailing_min_gm:.2%})."
                    ),
                    "period": latest_pe,
                    "metrics": {
                        "latest_sq_gross_margin": latest_sq_gm,
                        "trailing_mean_gross_margin": trailing_mean_gm,
                        "trailing_min_gross_margin": trailing_min_gm,
                        "drop_bps": gm_drop * 10000.0,
                        "trailing_quarters_used": len(prior_gm_values),
                        "evaluation_mode": "full_window",
                    },
                }
            )
    else:
        curr_gm_fb = _period_gm(latest_pe)
        yoy_gm_fb = _period_gm(yoy_pe)
        if curr_gm_fb is not None and yoy_gm_fb is not None:
            rule_modes["fq_qtr_001"] = "yoy_fallback"
            gm_yoy_drop = yoy_gm_fb - curr_gm_fb
            if gm_yoy_drop > 0.05:
                sev = "high" if gm_yoy_drop > 0.08 else "medium"
                red_flags.append(
                    {
                        "rule_id": "fq_qtr_001",
                        "severity": sev,
                        "title": "Gross Margin YoY Breakdown (Short-Window Fallback)",
                        "description": (
                            f"{latest_pe} gross margin ({curr_gm_fb:.2%}) fell {gm_yoy_drop * 10000:.0f} bps "
                            f"YoY vs {yoy_pe} ({yoy_gm_fb:.2%}) under short-window YoY fallback."
                        ),
                        "period": latest_pe,
                        "metrics": {
                            "latest_gross_margin": curr_gm_fb,
                            "yoy_gross_margin": yoy_gm_fb,
                            "drop_bps": gm_yoy_drop * 10000.0,
                            "evaluation_mode": "yoy_fallback",
                        },
                    }
                )
        else:
            rule_modes["fq_qtr_001"] = "blocked"
            data_gaps.append(
                DataGap(
                    gap_id="qtr_drift_fq_qtr_001_gm_history",
                    module=_MODULE_NAME,
                    missing_field="gross_profit_or_8q_history",
                    missing_reason="not_disclosed",
                    blocked_metrics=("fq_qtr_001",),
                    fallback_method="none",
                    remediation=(
                        "Provide gross_profit (or cost_of_revenue/gross_margin) for at least "
                        "8 trailing single quarters or YoY comparable periods."
                    ),
                )
            )

    # ------------------------------------------------------------------
    # Rule 2: fq_qtr_002 — OCF/NI Cliff
    # ------------------------------------------------------------------
    q0_ocf = sq_ocf_map[latest_pe].value if latest_pe in sq_ocf_map else None
    q0_ni = sq_ni_map[latest_pe].value if latest_pe in sq_ni_map else None
    q1_ocf = sq_ocf_map[prev_pe].value if (prev_pe and prev_pe in sq_ocf_map) else None
    q1_ni = sq_ni_map[prev_pe].value if (prev_pe and prev_pe in sq_ni_map) else None

    if (
        ttm_ocf_to_ni is not None
        and prior_fy_ocf_to_ni is not None
        and all(v is not None for v in (q0_ocf, q0_ni, q1_ocf, q1_ni))
    ):
        rule_modes["fq_qtr_002"] = "full_window"
        assert q0_ocf is not None and q0_ni is not None and q1_ocf is not None and q1_ni is not None
        ocf_ni_drop = prior_fy_ocf_to_ni - ttm_ocf_to_ni
        two_q_pos_ni_neg_ocf = (q0_ni > 0.0 and q0_ocf < 0.0) and (q1_ni > 0.0 and q1_ocf < 0.0)
        if ocf_ni_drop > 0.40 and two_q_pos_ni_neg_ocf:
            red_flags.append(
                {
                    "rule_id": "fq_qtr_002",
                    "severity": "high",
                    "title": "OCF/NI Cliff",
                    "description": (
                        f"{latest_pe} TTM OCF/NI ({ttm_ocf_to_ni:.2f}) fell {ocf_ni_drop:.2f} "
                        f"below prior FY ({prior_fy_ocf_to_ni:.2f}) while the trailing 2 single "
                        f"quarters ({prev_pe}, {latest_pe}) posted positive net income with negative OCF."
                    ),
                    "period": latest_pe,
                    "metrics": {
                        "ttm_ocf_to_ni": ttm_ocf_to_ni,
                        "prior_fy_ocf_to_ni": prior_fy_ocf_to_ni,
                        "ocf_to_ni_drop": ocf_ni_drop,
                        "trailing_2q_ocf": [q1_ocf, q0_ocf],
                        "trailing_2q_ni": [q1_ni, q0_ni],
                        "evaluation_mode": "full_window",
                    },
                }
            )
    else:
        # Short-window YoY fallback using comparable reported periods (e.g., 2026Q3 YTD vs 2025Q3 YTD)
        curr_p = period_by_pe.get(latest_pe)
        yoy_p = period_by_pe.get(yoy_pe) if yoy_pe else None
        curr_ocf_fb = _opt_float(curr_p, "ocf") if curr_p is not None else None
        curr_ni_fb = _opt_float(curr_p, "net_profit_parent") if curr_p is not None else None
        yoy_ocf_fb = _opt_float(yoy_p, "ocf") if yoy_p is not None else None
        yoy_ni_fb = _opt_float(yoy_p, "net_profit_parent") if yoy_p is not None else None
        if (
            curr_ocf_fb is not None
            and curr_ni_fb is not None
            and yoy_ocf_fb is not None
            and yoy_ni_fb is not None
        ):
            rule_modes["fq_qtr_002"] = "yoy_fallback"
            curr_ratio = _safe_div(curr_ocf_fb, curr_ni_fb) if curr_ni_fb > 0.0 else None
            yoy_ratio = _safe_div(yoy_ocf_fb, yoy_ni_fb) if yoy_ni_fb > 0.0 else None
            if (
                curr_ni_fb > 0.0
                and curr_ocf_fb < 0.0
                and (
                    (yoy_ratio is not None and curr_ratio is not None and (yoy_ratio - curr_ratio) > 0.50)
                    or (yoy_ni_fb > 0.0 and yoy_ocf_fb < 0.0)
                )
            ):
                red_flags.append(
                    {
                        "rule_id": "fq_qtr_002",
                        "severity": "high",
                        "title": "OCF/NI Divergence Cliff (Short-Window YoY Fallback)",
                        "description": (
                            f"{latest_pe} posted positive net profit ({curr_ni_fb:.2f}) with negative OCF "
                            f"({curr_ocf_fb:.2f}) while cash conversion deteriorated vs {yoy_pe}."
                        ),
                        "period": latest_pe,
                        "metrics": {
                            "latest_ocf_to_ni": curr_ratio,
                            "yoy_ocf_to_ni": yoy_ratio,
                            "latest_ocf": curr_ocf_fb,
                            "latest_ni": curr_ni_fb,
                            "evaluation_mode": "yoy_fallback",
                        },
                    }
                )
        else:
            rule_modes["fq_qtr_002"] = "blocked"
            data_gaps.append(
                DataGap(
                    gap_id="qtr_drift_fq_qtr_002_ocf_ni",
                    module=_MODULE_NAME,
                    missing_field="ttm_and_prior_fy_ocf_ni",
                    missing_reason="not_disclosed",
                    blocked_metrics=("fq_qtr_002",),
                    fallback_method="none",
                    remediation=(
                        "Provide complete OCF and net_profit_parent history for TTM, prior FY, "
                        "or YoY comparable periods."
                    ),
                )
            )

    # ------------------------------------------------------------------
    # Rule 3: fq_qtr_003 — Leading Demand Stall / Contract Liabilities or cRPO Divergence
    # ------------------------------------------------------------------
    lead_field, lead_curr, lead_prev = _extract_leading_demand_pair(
        period_by_pe.get(latest_pe),
        period_by_pe.get(yoy_pe) if yoy_pe else None,
    )
    lead_yoy = _pct_change(lead_curr, lead_prev)

    if lead_yoy is None or sq_rev_yoy is None:
        rule_modes["fq_qtr_003"] = "blocked"
        data_gaps.append(
            DataGap(
                gap_id="qtr_drift_fq_qtr_003_leading_demand",
                module=_MODULE_NAME,
                missing_field="contract_liabilities_or_rpo_or_crpo",
                missing_reason="not_disclosed",
                blocked_metrics=("fq_qtr_003",),
                fallback_method="none",
                remediation=(
                    "Provide contract_liabilities (or rpo_or_crpo) and revenue for both "
                    "the latest quarter and the same quarter one year prior."
                ),
            )
        )
    else:
        rule_modes["fq_qtr_003"] = "full_window"
        scissors = sq_rev_yoy - lead_yoy
        if lead_yoy < -0.15 and sq_rev_yoy > 0.0 and scissors > 0.20:
            metric_label = lead_field or "contract_liabilities"
            red_flags.append(
                {
                    "rule_id": "fq_qtr_003",
                    "severity": "high",
                    "title": "Leading Demand Stall / Contract Liabilities Divergence",
                    "description": (
                        f"{latest_pe} {metric_label} YoY ({lead_yoy:.2%}) fell below -15% while "
                        f"revenue YoY remained positive ({sq_rev_yoy:.2%}), creating a "
                        f"{scissors * 100:.1f} pct divergence scissors."
                    ),
                    "period": latest_pe,
                    "metrics": {
                        "leading_indicator_field": metric_label,
                        "leading_indicator_yoy": lead_yoy,
                        "revenue_yoy": sq_rev_yoy,
                        "scissors": scissors,
                    },
                }
            )

    # ------------------------------------------------------------------
    # Rule 4: fq_qtr_004 — DSO / DIO Consecutive Deterioration + Active Restocking Discriminator
    # ------------------------------------------------------------------
    wc_needed = [pe for pe in (yoy_pe, prev2_pe, prev_pe, latest_pe) if pe is not None]
    ar_by_pe = {
        pe: val
        for pe, p in period_by_pe.items()
        if (val := _opt_float(p, "accounts_receivable")) is not None
    }
    inv_by_pe = {
        pe: val
        for pe, p in period_by_pe.items()
        if (val := _opt_float(p, "inventory")) is not None
    }
    direct_dso_by_pe = {
        pe: val
        for pe, p in period_by_pe.items()
        if (val := _opt_float(p, "dso")) is not None
    }
    direct_dio_by_pe = {
        pe: val
        for pe, p in period_by_pe.items()
        if (val := _opt_float(p, "dio")) is not None
    }

    dso_series: dict[str, float] = {}
    dso_basis = "unavailable"
    dio_series: dict[str, float] = {}
    dio_basis = "unavailable"
    if len(wc_needed) == 4:
        dso_series, dso_basis = _compute_working_capital_days(
            wc_needed,
            ar_by_pe,
            obs_by_metric["revenue"],
            sq_rev_map,
            direct_dso_by_pe,
            instrument_id,
            "revenue",
        )
        dio_series, dio_basis = _compute_working_capital_days(
            wc_needed,
            inv_by_pe,
            obs_by_metric["cogs"],
            sq_cogs_map,
            direct_dio_by_pe,
            instrument_id,
            "cogs",
        )

    dso_evaluable = len(wc_needed) == 4 and all(pe in dso_series for pe in wc_needed)
    dio_evaluable = len(wc_needed) == 4 and all(pe in dio_series for pe in wc_needed)

    def _yoy_wc_days(stock_map: dict[str, float], flow_key: str, pe: str | None) -> float | None:
        if not pe or pe not in stock_map or pe not in period_by_pe:
            return None
        parsed_pe = _parse_quarter_end(pe)
        if parsed_pe is None:
            return None
        stock_val = stock_map[pe]
        flow_val = (
            _opt_float(period_by_pe[pe], "revenue")
            if flow_key == "revenue"
            else _extract_cogs(period_by_pe[pe])
        )
        if flow_val is None or flow_val <= 0.0:
            return None
        basis = _infer_period_basis(period_by_pe[pe], market)
        scale = 4.0 / parsed_pe[1] if basis == "YTD" else (4.0 if basis == "SQ" else 1.0)
        return stock_val / (flow_val * scale) * 365.0

    if not dso_evaluable and not dio_evaluable:
        dso_curr_fb = _yoy_wc_days(ar_by_pe, "revenue", latest_pe)
        dso_yoy_fb = _yoy_wc_days(ar_by_pe, "revenue", yoy_pe)
        dio_curr_fb = _yoy_wc_days(inv_by_pe, "cogs", latest_pe)
        dio_yoy_fb = _yoy_wc_days(inv_by_pe, "cogs", yoy_pe)
        fb_dso_ok = dso_curr_fb is not None and dso_yoy_fb is not None
        fb_dio_ok = dio_curr_fb is not None and dio_yoy_fb is not None
        if fb_dso_ok or fb_dio_ok:
            rule_modes["fq_qtr_004"] = "yoy_fallback"
            if dso_curr_fb is not None:
                dso_series[latest_pe] = dso_curr_fb
            if dio_curr_fb is not None:
                dio_series[latest_pe] = dio_curr_fb
            peer_dso_p75 = _lookup_peer_p75(peer_percentiles, "dso")
            peer_dio_p75 = _lookup_peer_p75(peer_percentiles, "dio")
            dso_diff_fb = (dso_curr_fb - dso_yoy_fb) if (dso_curr_fb is not None and dso_yoy_fb is not None) else None
            dio_diff_fb = (dio_curr_fb - dio_yoy_fb) if (dio_curr_fb is not None and dio_yoy_fb is not None) else None
            trig_fb: list[str] = []
            max_diff_fb = 0.0
            if (
                dso_diff_fb is not None
                and dso_curr_fb is not None
                and dso_diff_fb > 25.0
                and (peer_dso_p75 is None or dso_curr_fb > peer_dso_p75)
            ):
                trig_fb.append("DSO")
                max_diff_fb = max(max_diff_fb, dso_diff_fb)
            if (
                dio_diff_fb is not None
                and dio_curr_fb is not None
                and dio_diff_fb > 25.0
                and (peer_dio_p75 is None or dio_curr_fb > peer_dio_p75)
            ):
                trig_fb.append("DIO")
                max_diff_fb = max(max_diff_fb, dio_diff_fb)
            if trig_fb:
                sev_fb = "high" if (len(trig_fb) == 2 or max_diff_fb > 45.0) else "medium"
                m_str = "/".join(trig_fb)
                red_flags.append(
                    {
                        "rule_id": "fq_qtr_004",
                        "severity": sev_fb,
                        "title": f"{m_str} YoY Deterioration (Short-Window Fallback)",
                        "description": (
                            f"{latest_pe} {m_str} expanded +{max_diff_fb:.1f} days YoY vs {yoy_pe} "
                            "under short-window YoY fallback."
                        ),
                        "period": latest_pe,
                        "expansion_working_capital": False,
                        "metrics": {
                            "triggered_metrics": trig_fb,
                            "dso_latest": dso_curr_fb,
                            "dso_yoy_diff_days": dso_diff_fb,
                            "dio_latest": dio_curr_fb,
                            "dio_yoy_diff_days": dio_diff_fb,
                            "evaluation_mode": "yoy_fallback",
                        },
                    }
                )
        else:
            rule_modes["fq_qtr_004"] = "blocked"
            data_gaps.append(
                DataGap(
                    gap_id="qtr_drift_fq_qtr_004_working_capital",
                    module=_MODULE_NAME,
                    missing_field="dso_and_dio_history",
                    missing_reason="not_disclosed",
                    blocked_metrics=("fq_qtr_004",),
                    fallback_method="none",
                    remediation=(
                        "Provide accounts_receivable, inventory, revenue, and cost_of_revenue "
                        "(or precomputed dso/dio) across the trailing 4 quarters or YoY periods."
                    ),
                )
            )
    else:
        rule_modes["fq_qtr_004"] = "full_window"
        assert yoy_pe is not None and prev2_pe is not None and prev_pe is not None
        peer_dso_p75 = _lookup_peer_p75(peer_percentiles, "dso")
        peer_dio_p75 = _lookup_peer_p75(peer_percentiles, "dio")

        dso_triggered = False
        dso_yoy_diff: float | None = None
        if dso_evaluable:
            dso_yoy_diff = dso_series[latest_pe] - dso_series[yoy_pe]
            dso_consec = dso_series[latest_pe] > dso_series[prev_pe] > dso_series[prev2_pe]
            dso_peer_ok = True if peer_dso_p75 is None else dso_series[latest_pe] > peer_dso_p75
            dso_triggered = dso_consec and dso_yoy_diff > 15.0 and dso_peer_ok

        dio_triggered = False
        dio_yoy_diff: float | None = None
        if dio_evaluable:
            dio_yoy_diff = dio_series[latest_pe] - dio_series[yoy_pe]
            dio_consec = dio_series[latest_pe] > dio_series[prev_pe] > dio_series[prev2_pe]
            dio_peer_ok = True if peer_dio_p75 is None else dio_series[latest_pe] > peer_dio_p75
            dio_triggered = dio_consec and dio_yoy_diff > 15.0 and dio_peer_ok

        if dso_triggered or dio_triggered:
            triggered_metrics: list[str] = []
            max_yoy_days = 0.0
            if dso_triggered and dso_yoy_diff is not None:
                triggered_metrics.append("DSO")
                max_yoy_days = max(max_yoy_days, dso_yoy_diff)
            if dio_triggered and dio_yoy_diff is not None:
                triggered_metrics.append("DIO")
                max_yoy_days = max(max_yoy_days, dio_yoy_diff)

            severity = "high" if (len(triggered_metrics) == 2 or max_yoy_days > 30.0) else "medium"
            expansion_working_capital = False

            # Anti-False-Positive Discriminator (CATL / DHI active restocking lesson)
            next_q_rev_yoy = (
                _opt_float(period_by_pe[latest_pe], "next_q_rev_yoy", "next_q_revenue_yoy")
                if latest_pe in period_by_pe
                else None
            )
            best_rev_yoy = max(
                (v for v in (sq_rev_yoy, next_q_rev_yoy) if v is not None),
                default=None,
            )
            yoy_sq_gm = sq_gm_map.get(yoy_pe)
            gm_yoy_diff = (
                (latest_sq_gm - yoy_sq_gm)
                if (latest_sq_gm is not None and yoy_sq_gm is not None)
                else None
            )

            if (
                best_rev_yoy is not None
                and best_rev_yoy >= 0.20
                and gm_yoy_diff is not None
                and gm_yoy_diff >= -0.015
                and cum_3y_ocf_to_ni is not None
                and cum_3y_ocf_to_ni >= 1.0
            ):
                severity = "info"
                expansion_working_capital = True

            metric_str = "/".join(triggered_metrics)
            desc = (
                f"{latest_pe} {metric_str} rose for 2 consecutive quarters QoQ with YoY expansion "
                f"of +{max_yoy_days:.1f} days."
            )
            if expansion_working_capital:
                desc += (
                    " Downgraded to info (expansion_working_capital=True): revenue YoY >= 20%, "
                    "gross margin YoY >= -1.5 pct, and cumulative 3Y OCF/NI >= 1.0."
                )

            red_flags.append(
                {
                    "rule_id": "fq_qtr_004",
                    "severity": severity,
                    "title": (
                        "Active Restocking / Expansion Working Capital"
                        if expansion_working_capital
                        else f"{metric_str} Consecutive Deterioration"
                    ),
                    "description": desc,
                    "period": latest_pe,
                    "expansion_working_capital": expansion_working_capital,
                    "metrics": {
                        "triggered_metrics": triggered_metrics,
                        "dso_latest": dso_series.get(latest_pe),
                        "dso_yoy_diff_days": dso_yoy_diff,
                        "dso_basis": dso_basis,
                        "dio_latest": dio_series.get(latest_pe),
                        "dio_yoy_diff_days": dio_yoy_diff,
                        "dio_basis": dio_basis,
                        "peer_dso_p75": peer_dso_p75,
                        "peer_dio_p75": peer_dio_p75,
                        "revenue_yoy": best_rev_yoy,
                        "gross_margin_yoy_diff": gm_yoy_diff,
                        "cum_3y_ocf_to_ni": cum_3y_ocf_to_ni,
                    },
                }
            )

    # ------------------------------------------------------------------
    # Rule 5: fq_qtr_005 — Single-Quarter Impairment Spike or Abnormal SG&A Compression
    # ------------------------------------------------------------------
    sq_op_latest = sq_op_map[latest_pe].value if latest_pe in sq_op_map else None
    has_impairment_data = (latest_pe in sq_credit_imp_map) or (latest_pe in sq_asset_imp_map)
    imp_ratio: float | None = None
    impairment_triggered = False
    if has_impairment_data and sq_op_latest is not None and abs(sq_op_latest) > 0.0:
        raw_credit = sq_credit_imp_map[latest_pe].value if latest_pe in sq_credit_imp_map else None
        credit_val = float(raw_credit) if raw_credit is not None else 0.0
        raw_asset = sq_asset_imp_map[latest_pe].value if latest_pe in sq_asset_imp_map else None
        asset_val = float(raw_asset) if raw_asset is not None else 0.0
        imp_ratio = _safe_div(credit_val + asset_val, abs(sq_op_latest))
        if imp_ratio is not None and imp_ratio > 0.30:
            impairment_triggered = True

    sq_sga_curr = sq_sga_map[latest_pe].value if latest_pe in sq_sga_map else None
    sq_sga_yoy = sq_sga_map[yoy_pe].value if (yoy_pe and yoy_pe in sq_sga_map) else None
    sga_ratio_curr = (
        _safe_div(sq_sga_curr, latest_sq_rev)
        if (latest_sq_rev is not None and latest_sq_rev > 0.0)
        else None
    )
    sga_ratio_yoy = (
        _safe_div(sq_sga_yoy, yoy_sq_rev)
        if (yoy_sq_rev is not None and yoy_sq_rev > 0.0)
        else None
    )
    sga_ratio_yoy_diff = (
        (sga_ratio_curr - sga_ratio_yoy)
        if (sga_ratio_curr is not None and sga_ratio_yoy is not None)
        else None
    )
    sga_evaluable = sga_ratio_yoy_diff is not None and sq_rev_yoy is not None
    sga_triggered = bool(
        sga_evaluable
        and sq_rev_yoy is not None
        and sga_ratio_yoy_diff is not None
        and sq_rev_yoy < 0.05
        and sga_ratio_yoy_diff < -0.025
    )

    if not has_impairment_data and not sga_evaluable:
        rule_modes["fq_qtr_005"] = "blocked"
        data_gaps.append(
            DataGap(
                gap_id="qtr_drift_fq_qtr_005_impairment_sga",
                module=_MODULE_NAME,
                missing_field="impairment_loss_and_sga_expense",
                missing_reason="not_disclosed",
                blocked_metrics=("fq_qtr_005",),
                fallback_method="none",
                remediation=(
                    "Provide credit_impairment_loss/asset_impairment_loss and/or "
                    "sga_expense (or selling_expense + admin_expense) for single-quarter checks."
                ),
            )
        )
    else:
        rule_modes["fq_qtr_005"] = "full_window"
    if (has_impairment_data or sga_evaluable) and (impairment_triggered or sga_triggered):
        reasons: list[str] = []
        if impairment_triggered and imp_ratio is not None:
            reasons.append(f"impairment/abs(op_profit)={imp_ratio:.2%} > 30%")
        if sga_triggered and sq_rev_yoy is not None and sga_ratio_yoy_diff is not None:
            reasons.append(
                f"rev_yoy={sq_rev_yoy:.2%} < 5% with SG&A ratio YoY diff={sga_ratio_yoy_diff:.2%} < -2.5%"
            )
        red_flags.append(
            {
                "rule_id": "fq_qtr_005",
                "severity": "medium",
                "title": "Single-Quarter Impairment Spike or Abnormal SG&A Compression",
                "description": f"{latest_pe} triggered fq_qtr_005: {'; '.join(reasons)}.",
                "period": latest_pe,
                "metrics": {
                    "impairment_to_abs_op_profit": imp_ratio,
                    "impairment_triggered": impairment_triggered,
                    "revenue_yoy": sq_rev_yoy,
                    "sga_ratio_latest": sga_ratio_curr,
                    "sga_ratio_yoy": sga_ratio_yoy,
                    "sga_ratio_yoy_diff": sga_ratio_yoy_diff,
                    "sga_compression_triggered": sga_triggered,
                },
            }
        )

    ttm_metrics: dict[str, Any] = {
        "latest_period": latest_pe,
        "revenue_ttm": ttm_revenue,
        "gross_profit_ttm": ttm_gp,
        "gross_margin_ttm": ttm_gm,
        "operating_profit_ttm": ttm_op,
        "net_profit_parent_ttm": ttm_ni,
        "ocf_ttm": ttm_ocf,
        "ocf_to_ni_ttm": ttm_ocf_to_ni,
        "prior_fy_ocf_to_ni": prior_fy_ocf_to_ni,
        "cum_3y_ocf_to_ni": cum_3y_ocf_to_ni,
        "latest_sq_gross_margin": latest_sq_gm,
        "latest_sq_revenue_yoy": sq_rev_yoy,
        "dso_latest": dso_series.get(latest_pe),
        "dio_latest": dio_series.get(latest_pe),
    }

    rules_full = sum(1 for m in rule_modes.values() if m == "full_window")
    rules_fb = sum(1 for m in rule_modes.values() if m == "yoy_fallback")
    rules_blocked = sum(1 for m in rule_modes.values() if m == "blocked")
    coverage: dict[str, Any] = {
        "rules_total": 5,
        "rules_evaluated": rules_full + rules_fb,
        "rules_full_window": rules_full,
        "rules_fallback": rules_fb,
        "rules_blocked": rules_blocked,
        "rule_modes": rule_modes,
    }

    if single_quarter_count == 0 and (rules_full + rules_fb) == 0:
        status = ModuleStatus.BLOCKED
    elif data_gaps:
        status = ModuleStatus.PARTIAL
    else:
        status = ModuleStatus.OK

    high_cnt = sum(1 for f in red_flags if f["severity"] == "high")
    med_cnt = sum(1 for f in red_flags if f["severity"] == "medium")
    info_cnt = sum(1 for f in red_flags if f["severity"] == "info")
    summary = (
        f"Quarterly drift ({market}, latest={latest_pe}, SQs={single_quarter_count}): "
        f"{high_cnt} high, {med_cnt} medium, {info_cnt} info flag(s); "
        f"{len(data_gaps)} data gap(s)."
    )

    mod_res = ResearchModuleResult(
        module=_MODULE_NAME,
        status=status,
        metrics=_sanitize_rfc8259(
            {
                "market": market,
                "single_quarter_count": single_quarter_count,
                "ttm_metrics": ttm_metrics,
                "red_flag_count": len(red_flags),
            }
        ),
        evidence_refs=tuple(f"ledger:{pe}" for pe in all_period_ends),
        gaps=tuple(data_gaps),
        model_version=_MODEL_VERSION,
    )

    return _finalize_payload(
        status=status,
        market=market,
        decision_at=eff_decision_at,
        latest_period=latest_pe,
        single_quarter_count=single_quarter_count,
        ttm_metrics=ttm_metrics,
        red_flags=red_flags,
        data_gaps=data_gaps,
        summary=summary,
        module_result=mod_res,
        coverage=coverage,
    )


def _finalize_payload(
    *,
    status: ModuleStatus,
    market: str,
    decision_at: str,
    latest_period: str | None,
    single_quarter_count: int,
    ttm_metrics: dict[str, Any],
    red_flags: list[dict[str, Any]],
    data_gaps: list[DataGap],
    summary: str,
    module_result: ResearchModuleResult,
    coverage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload = _sanitize_rfc8259(
        {
            "status": status.value,
            "market": market,
            "decision_at": decision_at,
            "latest_period": latest_period,
            "single_quarter_count": single_quarter_count,
            "ttm_metrics": ttm_metrics,
            "red_flags": red_flags,
            "data_gaps": [g.to_dict() for g in data_gaps],
            "coverage": coverage
            or {
                "rules_total": 5,
                "rules_evaluated": 0,
                "rules_full_window": 0,
                "rules_fallback": 0,
                "rules_blocked": 5,
                "rule_modes": {},
            },
            "summary": summary,
            "module_result": module_result.to_dict(),
        }
    )
    # Enforce strict RFC-8259 JSON serializability (no NaN / Infinity)
    json.dumps(payload, allow_nan=False)
    return payload


__all__ = [
    "evaluate_quarterly_drift",
]

# ==========================================================================
# Report-Audit Disjoint API (merged alongside v3.1)
# ==========================================================================

"""Single-quarter fundamental deterioration and drawdown drift detector.

Prevents annual-only or cumulative YTD summaries from masking recent single-quarter
margin compression, earnings deceleration, or severe price drawdowns.
"""


from collections.abc import Sequence
from dataclasses import dataclass, field

from equity_valuation_risk.core.ledger import FinancialPeriod


@dataclass(frozen=True)
class QuarterlyPoint:
    """Single-quarter fundamental snapshot used for drift detection."""

    period_end: str
    revenue: float | None = None
    gross_profit: float | None = None
    net_income: float | None = None
    gross_margin: float | None = None

    @property
    def resolved_gross_margin(self) -> float | None:
        if self.gross_margin is not None:
            return self.gross_margin
        if (
            self.gross_profit is not None
            and self.revenue is not None
            and self.revenue > 0
        ):
            return self.gross_profit / self.revenue
        return None


@dataclass(frozen=True)
class QuarterlyDriftAlert:
    """Structured alert raised when single-quarter fundamentals or price deteriorate sharply."""

    code: str
    severity: str  # "critical" | "high" | "medium"
    metric: str
    message: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "metric": self.metric,
            "message": self.message,
            "details": dict(self.details),
        }


def _prior_year_period_end(period_end: str) -> str | None:
    parts = str(period_end).strip().split("-")
    if len(parts) != 3:
        return None
    try:
        year = int(parts[0]) - 1
    except ValueError:
        return None
    return f"{year:04d}-{parts[1]}-{parts[2]}"


def _finite_float_or_none(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def detect_quarterly_drift(
    quarters: Sequence[QuarterlyPoint],
    *,
    ytd_net_income_yoy: float | None = None,
    current_price: float | None = None,
    high_52w: float | None = None,
    gm_lookback_quarters: int = 12,
    decel_gap_threshold: float = 0.15,
    drawdown_threshold: float = 0.35,
    margin_metric: str = "gross_margin",
) -> dict[str, Any]:
    """Evaluate single-quarter gross margin, profit deceleration vs YTD, and 52-week drawdown."""
    ytd_net_income_yoy = _finite_float_or_none(ytd_net_income_yoy)
    current_price = _finite_float_or_none(current_price)
    high_52w = _finite_float_or_none(high_52w)
    ordered = sorted(quarters, key=lambda q: q.period_end)
    alerts: list[QuarterlyDriftAlert] = []

    latest_period = ordered[-1].period_end if ordered else None
    latest_gm: float | None = None
    latest_sq_ni_yoy: float | None = None
    drawdown_pct: float | None = None

    if ordered:
        latest = ordered[-1]
        latest_gm = _finite_float_or_none(latest.resolved_gross_margin)

        # 1. Single-quarter gross margin at multi-year (up to 12Q / 3Y) low
        window = ordered[-gm_lookback_quarters:]
        gm_series = [
            (q.period_end, gm_v)
            for q in window
            if (gm_v := _finite_float_or_none(q.resolved_gross_margin)) is not None
        ]
        if latest_gm is not None and len(gm_series) >= 4:
            prior_gms = [gm for _, gm in gm_series[:-1]]
            min_prior_gm = min(prior_gms)
            if latest_gm < min_prior_gm:
                drop_bps = round((latest_gm - min_prior_gm) * 10000.0, 1)
                is_opm = margin_metric == "operating_margin"
                m_label = "operating margin" if is_opm else "gross margin"
                alerts.append(
                    QuarterlyDriftAlert(
                        code="SQ_OPERATING_MARGIN_3Y_LOW" if is_opm else "SQ_GROSS_MARGIN_3Y_LOW",
                        severity="high",
                        metric="single_quarter_operating_margin" if is_opm else "single_quarter_gross_margin",
                        message=(
                            f"Latest single-quarter ({latest.period_end}) {m_label} "
                            f"({latest_gm * 100:.2f}%) hit a {len(gm_series)}-quarter low "
                            f"(prior min {min_prior_gm * 100:.2f}%, {drop_bps:+.1f} bps)."
                        ),
                        details={
                            "period_end": latest.period_end,
                            "margin_metric": margin_metric,
                            "latest_margin": round(latest_gm, 6),
                            "prior_window_min_margin": round(min_prior_gm, 6),
                            "window_quarters": len(gm_series),
                        },
                    )
                )

        # 2. Single-quarter net income YoY decelerating > 15pct below cumulative YTD YoY
        by_period = {q.period_end: q for q in ordered}
        prior_yr_key = _prior_year_period_end(latest.period_end)
        prior_yr_q = by_period.get(prior_yr_key) if prior_yr_key else None
        latest_ni_f = _finite_float_or_none(latest.net_income)
        prior_ni_f = _finite_float_or_none(prior_yr_q.net_income) if prior_yr_q is not None else None
        if (
            latest_ni_f is not None
            and prior_ni_f is not None
            and prior_ni_f > 0
        ):
            latest_sq_ni_yoy = (latest_ni_f / prior_ni_f) - 1.0
            if ytd_net_income_yoy is not None:
                gap = ytd_net_income_yoy - latest_sq_ni_yoy
                if gap > decel_gap_threshold:
                    alerts.append(
                        QuarterlyDriftAlert(
                            code="SQ_PROFIT_DECEL_VS_YTD",
                            severity="high",
                            metric="single_quarter_net_income_yoy",
                            message=(
                                f"Single-quarter ({latest.period_end}) net income YoY "
                                f"({latest_sq_ni_yoy * 100:+.1f}%) decelerated {gap * 100:.1f} pct "
                                f"below cumulative YTD YoY ({ytd_net_income_yoy * 100:+.1f}%)."
                            ),
                            details={
                                "period_end": latest.period_end,
                                "sq_net_income_yoy": round(latest_sq_ni_yoy, 4),
                                "ytd_net_income_yoy": round(ytd_net_income_yoy, 4),
                                "deceleration_gap": round(gap, 4),
                            },
                        )
                    )

    # 3. Severe drawdown from 52-week high (> 35%)
    if (
        current_price is not None
        and high_52w is not None
        and high_52w > 0
        and current_price > 0
    ):
        drawdown_pct = (current_price / high_52w) - 1.0
        if drawdown_pct <= -drawdown_threshold:
            alerts.append(
                QuarterlyDriftAlert(
                    code="DRAWDOWN_FROM_52W_HIGH",
                    severity="high",
                    metric="price_drawdown_52w",
                    message=(
                        f"Current price ({current_price:.2f}) is down {abs(drawdown_pct) * 100:.1f}% "
                        f"from its 52-week high ({high_52w:.2f}), exceeding the "
                        f"{drawdown_threshold * 100:.0f}% drawdown audit threshold."
                    ),
                    details={
                        "current_price": round(current_price, 4),
                        "high_52w": round(high_52w, 4),
                        "drawdown_pct": round(drawdown_pct, 4),
                    },
                )
            )

    return {
        "latest_period": latest_period,
        "quarters_evaluated": len(ordered),
        "coverage_status": "OK" if ordered else "NO_QUARTERLY_DATA",
        "margin_metric": margin_metric,
        "latest_gross_margin": round(latest_gm, 6) if (latest_gm is not None and margin_metric == "gross_margin") else None,
        "latest_operating_margin": round(latest_gm, 6) if (latest_gm is not None and margin_metric == "operating_margin") else None,
        "latest_sq_net_income_yoy": round(latest_sq_ni_yoy, 4) if latest_sq_ni_yoy is not None else None,
        "ytd_net_income_yoy": round(ytd_net_income_yoy, 4) if ytd_net_income_yoy is not None else None,
        "drawdown_from_52w_high": round(drawdown_pct, 4) if drawdown_pct is not None else None,
        "alert_count": len(alerts),
        "has_high_severity_alert": any(a.severity in {"high", "critical"} for a in alerts),
        "alerts": [a.to_dict() for a in alerts],
    }


def _period_basis(report_period: str) -> str:
    report_period = normalize_period_end(report_period)
    if report_period.endswith("-03-31"):
        return "SQ"
    if report_period.endswith(("-06-30", "-09-30")):
        return "YTD"
    return "FY"


def _to_utc_timestamp(raw_date: str | None, fallback_period: str) -> str:
    text = str(raw_date or "").strip()
    if text:
        if "T" in text:
            return text if text.endswith("Z") or "+" in text else f"{text}Z"
        return f"{text[:10]}T00:00:00Z"
    return f"{fallback_period[:10]}T00:00:00Z"


def _periods_to_observations(
    instrument_id: str,
    periods: Sequence[FinancialPeriod],
    metric: str,
) -> list[PeriodObservation]:
    obs: list[PeriodObservation] = []
    for idx, p in enumerate(periods):
        if metric == "revenue":
            val: float | None = p.revenue
        elif metric == "gross_profit":
            val = p.operating_profit if p.revenue > 0 else None
        elif metric == "net_income":
            val = p.net_profit_parent
        else:
            val = None
        if val is None:
            continue
        norm_rp = normalize_period_end(p.report_period)
        basis = _period_basis(norm_rp)
        known = _to_utc_timestamp(p.known_at or p.published_date, norm_rp)
        obs.append(
            PeriodObservation(
                observation_id=f"{instrument_id}:{metric}:{norm_rp}:{idx}",
                instrument_id=instrument_id,
                metric=metric,
                scope="consolidated",
                period_end=norm_rp,
                basis=basis,
                value=float(val),
                status="reported",
                known_at=known,
            )
        )
    return obs


def extract_quarterly_drift_from_ledger(
    ledger: CanonicalFinancialLedger | dict[str, Any],
    *,
    decision_at: str | None = None,
    current_price: float | None = None,
    high_52w: float | None = None,
) -> dict[str, Any]:
    """Derive single-quarter metrics from a CanonicalFinancialLedger via core.periods and run drift detection."""
    canonical = (
        ledger
        if isinstance(ledger, CanonicalFinancialLedger)
        else CanonicalFinancialLedger.from_dict(ledger)
    )
    eff_as_of = decision_at or canonical.as_of or ""
    periods = (
        canonical.pit_periods(eff_as_of)
        if eff_as_of
        else sorted(canonical.periods, key=lambda p: normalize_period_end(p.report_period))
    )

    instrument_id = canonical.instrument_id or canonical.symbol or "UNKNOWN"
    rev_sq = derive_single_quarters(_periods_to_observations(instrument_id, periods, "revenue"))
    gp_sq = derive_single_quarters(_periods_to_observations(instrument_id, periods, "gross_profit"))
    ni_sq = derive_single_quarters(_periods_to_observations(instrument_id, periods, "net_income"))

    rev_map = {o.period_end: o.value for o in rev_sq if o.basis == "SQ" and o.value is not None}
    gp_map = {o.period_end: o.value for o in gp_sq if o.basis == "SQ" and o.value is not None}
    ni_map = {o.period_end: o.value for o in ni_sq if o.basis == "SQ" and o.value is not None}

    all_sq_periods = sorted(set(rev_map) | set(gp_map) | set(ni_map))
    q_points = [
        QuarterlyPoint(
            period_end=pe,
            revenue=rev_map.get(pe),
            gross_profit=gp_map.get(pe),
            net_income=ni_map.get(pe),
        )
        for pe in all_sq_periods
    ]

    # Infer latest YTD net income YoY if latest period is an interim YTD report (Q2 or Q3)
    ytd_ni_yoy: float | None = None
    if periods:
        latest_p = periods[-1]
        latest_norm = normalize_period_end(latest_p.report_period)
        if latest_norm.endswith(("-06-30", "-09-30")):
            prior_key = _prior_year_period_end(latest_norm)
            prior_p = next(
                (p for p in periods if normalize_period_end(p.report_period) == prior_key),
                None,
            )
            if prior_p is not None and prior_p.net_profit_parent > 0:
                ytd_ni_yoy = (latest_p.net_profit_parent / prior_p.net_profit_parent) - 1.0

    return detect_quarterly_drift(
        q_points,
        ytd_net_income_yoy=ytd_ni_yoy,
        current_price=current_price,
        high_52w=high_52w,
        margin_metric="operating_margin",
    )
