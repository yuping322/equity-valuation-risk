"""P2.2 Three-Track Parallel Stock Selection Funnel.

Implements a deterministic, three-track parallel stock selection funnel that
separates Deep Value Inflection (Track A), Quality Compounders (Track B), and
Earnings Catalysts (Track C) behind an L1 kill-switch filter.

Design invariants:
- Reuses ``equity_valuation_risk.core.capital_allocation.dividend_quality`` when
  annual capital flow series are supplied (zero duplication of anti-trap logic).
- Consumes ``equity_valuation_risk.earnings.domain.scorer`` (``mode="fundamental"``)
  outputs (``ScoredCandidate`` / ``EvaluationOutcome``) for Track C without
  duplicating the expectation-gap scoring engine.
- Produces strictly deterministic, RFC-8259 compliant JSON-serializable payloads
  (no ``NaN`` / ``Infinity``).
"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from equity_valuation_risk.core.capital_allocation.dividend_quality import (
    AnnualCapitalFlowPoint,
    DividendQualityReport,
    evaluate_dividend_quality,
)
from equity_valuation_risk.earnings.domain.models import (
    EvaluationOutcome,
    GateAction,
    ScoredCandidate,
)

TRACK_DEEP_VALUE_INFLECTION = "DEEP_VALUE_INFLECTION"
TRACK_QUALITY_COMPOUNDER = "QUALITY_COMPOUNDER"
TRACK_EARNINGS_CATALYST = "EARNINGS_CATALYST"

ALL_TRACKS: tuple[str, str, str] = (
    TRACK_DEEP_VALUE_INFLECTION,
    TRACK_QUALITY_COMPOUNDER,
    TRACK_EARNINGS_CATALYST,
)

_FINANCIAL_SECTORS: frozenset[str] = frozenset(
    {
        "financial",
        "financials",
        "bank",
        "banks",
        "banking",
        "insurance",
        "brokerage",
        "capital markets",
        "exchange",
        "exchanges",
        "金融",
        "银行",
        "保险",
        "证券",
    }
)


def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _clamp(value: float, low: float, high: float) -> float:
    if isinstance(value, bool) or not math.isfinite(value):
        return low
    return max(low, min(high, value))


def _round_num(value: float | None, digits: int = 4) -> float | None:
    num = _finite_float(value)
    return round(num, digits) if num is not None else None


def _normalize_code(code: str) -> str:
    text = str(code or "").strip().upper()
    return text.split(".", 1)[0] if "." in text else text


def _is_financial_candidate(candidate: FunnelCandidateInput) -> bool:
    if candidate.is_financial:
        return True
    sector_norm = candidate.sector.strip().lower()
    return sector_norm in _FINANCIAL_SECTORS


def _sanitize_json(obj: Any) -> Any:
    """Recursively convert values into strictly RFC-8259 compliant JSON primitives."""
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if isinstance(obj, float):
        return round(obj, 6) if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {str(k): _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(v) for v in obj]
    return str(obj)


@dataclass(frozen=True)
class FunnelConfig:
    """Configuration and quota ratios for the P2.2 Three-Track Parallel Funnel."""

    track_a_ratio: float = 0.35
    track_b_ratio: float = 0.40
    track_c_ratio: float = 0.25
    target_total: int = 30

    # Track A (DEEP_VALUE_INFLECTION) thresholds
    track_a_min_upside: float = 0.30
    track_a_min_dividend_yield: float = 0.055
    track_a_min_fcf_dividend_coverage: float = 1.20

    # Track B (QUALITY_COMPOUNDER) thresholds
    track_b_min_roic_5y: float = 0.15
    track_b_min_roe_5y_financial: float = 0.12
    track_b_min_rev_cagr_5y: float = 0.08
    track_b_allowed_fqe_grades: tuple[str, ...] = ("A", "B")
    track_b_min_owner_earnings_conversion: float = 0.80
    allow_roe_proxy_for_roic: bool = True
    allow_pre_valuation_screen: bool = False

    # Track C (EARNINGS_CATALYST) thresholds
    track_c_min_earnings_gap_score: float = 65.0
    track_c_min_consensus_revision_3m: float = 0.0
    track_c_max_peg: float = 1.2
    track_c_min_upside: float = 0.10

    def __post_init__(self) -> None:
        if self.target_total < 0:
            raise ValueError(f"target_total must be >= 0, got {self.target_total}")
        ratios = (self.track_a_ratio, self.track_b_ratio, self.track_c_ratio)
        if any(not math.isfinite(r) or r < 0.0 for r in ratios):
            raise ValueError(f"Track ratios must be finite and >= 0, got {ratios}")
        if self.target_total > 0 and sum(ratios) <= 0.0:
            raise ValueError("At least one track ratio must be > 0 when target_total > 0")

    def compute_track_quotas(self) -> dict[str, int]:
        """Allocate integer per-track quotas summing exactly to ``target_total``.

        Uses Hamilton (largest-remainder) apportionment with deterministic
        tie-breaking by descending ratio and canonical track order.
        """
        if self.target_total == 0:
            return {track: 0 for track in ALL_TRACKS}

        raw_ratios = {
            TRACK_DEEP_VALUE_INFLECTION: self.track_a_ratio,
            TRACK_QUALITY_COMPOUNDER: self.track_b_ratio,
            TRACK_EARNINGS_CATALYST: self.track_c_ratio,
        }
        ratio_sum = sum(raw_ratios.values())
        exact = {t: (raw_ratios[t] / ratio_sum) * self.target_total for t in ALL_TRACKS}
        floors = {t: math.floor(exact[t]) for t in ALL_TRACKS}
        remainder = self.target_total - sum(floors.values())

        if remainder > 0:
            order = sorted(
                ALL_TRACKS,
                key=lambda t: (-(exact[t] - floors[t]), -raw_ratios[t], ALL_TRACKS.index(t)),
            )
            for track in order[:remainder]:
                floors[track] += 1

        return floors


@dataclass(frozen=True)
class FunnelCandidateInput:
    """Standardized candidate snapshot entering the three-track funnel."""

    ticker: str
    name: str = ""
    sector: str = ""
    is_financial: bool = False

    # Step 0 (L1 Filter)
    kill_switch_action: str = "PASS"
    kill_switch_reasons: tuple[str, ...] = ()

    # Track A (DEEP_VALUE_INFLECTION)
    peak_earnings_flag: bool = False
    forward_guidance_cliff: bool = False
    loe_cliff_warning: bool = False
    upside_to_prudent_target: float | None = None
    dividend_yield: float | None = None
    fcf_dividend_coverage: float | None = None
    capital_flows: tuple[AnnualCapitalFlowPoint, ...] | list[AnnualCapitalFlowPoint] | None = None
    dividend_quality_report: DividendQualityReport | None = None

    # Track B (QUALITY_COMPOUNDER)
    roic_5y_min: float | None = None
    roe_5y_min: float | None = None
    rev_cagr_5y: float | None = None
    fqe_grade: str | None = None
    owner_earnings_conversion: float | None = None
    implied_5y_fcf_cagr: float | None = None
    conservative_growth_cap: float | None = None

    # Track C (EARNINGS_CATALYST)
    earnings_gap_score: float | None = None
    consensus_revision_3m: float | None = None
    peg: float | None = None
    earnings_scored_candidate: ScoredCandidate | None = None

    metadata: dict[str, Any] = field(default_factory=dict)


def _resolve_dividend_quality(
    candidate: FunnelCandidateInput,
) -> tuple[float | None, DividendQualityReport | None]:
    """Reuse ``dividend_quality.evaluate_dividend_quality`` when flows are passed."""
    report = candidate.dividend_quality_report
    if report is None and candidate.capital_flows:
        report = evaluate_dividend_quality(candidate.capital_flows)

    coverage = _finite_float(candidate.fcf_dividend_coverage)
    if coverage is None and report is not None:
        if report.cumulative_3y_fcf_dividend_coverage is not None:
            coverage = _finite_float(report.cumulative_3y_fcf_dividend_coverage)
        elif report.latest_fcf_dividend_coverage is not None:
            coverage = _finite_float(report.latest_fcf_dividend_coverage)

    return coverage, report


def _index_earnings_outcome(
    outcome: EvaluationOutcome | None,
) -> tuple[dict[str, ScoredCandidate], set[str]]:
    """Index ``ExpectationGapScorer`` passed candidates and vetoed codes."""
    if outcome is None:
        return {}, set()

    passed_by_code: dict[str, ScoredCandidate] = {}
    for item in outcome.passed:
        raw = item.snapshot.stock_code.strip().upper()
        norm = _normalize_code(raw)
        passed_by_code.setdefault(raw, item)
        passed_by_code.setdefault(norm, item)

    vetoed_codes: set[str] = set()
    for rej in outcome.vetoed:
        raw = rej.snapshot.stock_code.strip().upper()
        vetoed_codes.add(raw)
        vetoed_codes.add(_normalize_code(raw))

    return passed_by_code, vetoed_codes


def _resolve_earnings_inputs(
    candidate: FunnelCandidateInput,
    passed_by_code: dict[str, ScoredCandidate],
    vetoed_codes: set[str],
) -> tuple[float | None, bool, str | None]:
    """Resolve Track C earnings gap score and gate status from scorer outputs."""
    scored = candidate.earnings_scored_candidate
    if scored is None and passed_by_code:
        raw = candidate.ticker.strip().upper()
        scored = passed_by_code.get(raw) or passed_by_code.get(_normalize_code(raw))

    raw_ticker = candidate.ticker.strip().upper()
    norm_ticker = _normalize_code(raw_ticker)
    earnings_vetoed = raw_ticker in vetoed_codes or norm_ticker in vetoed_codes

    scorer_mode: str | None = None
    if scored is not None:
        scorer_mode = str(scored.details.get("mode")) if scored.details.get("mode") is not None else None
        if scored.gate_result.action == GateAction.HARD_VETO:
            earnings_vetoed = True

    gap_score = _finite_float(candidate.earnings_gap_score)
    if gap_score is None and scored is not None:
        gap_score = _finite_float(scored.final_score)

    return gap_score, earnings_vetoed, scorer_mode


def _evaluate_track_a(
    candidate: FunnelCandidateInput,
    config: FunnelConfig,
    eff_fcf_coverage: float | None,
    div_report: DividendQualityReport | None,
) -> tuple[bool, float | None, list[str], dict[str, Any]]:
    """Evaluate Track A (DEEP_VALUE_INFLECTION)."""
    cliff_flags: list[str] = []
    if candidate.peak_earnings_flag:
        cliff_flags.append("peak_earnings_flag")
    if candidate.forward_guidance_cliff:
        cliff_flags.append("forward_guidance_cliff")
    if candidate.loe_cliff_warning:
        cliff_flags.append("loe_cliff_warning")

    upside = _finite_float(candidate.upside_to_prudent_target)
    div_yield = _finite_float(candidate.dividend_yield)

    has_critical_div_trap = bool(
        div_report is not None and any(a.severity == "critical" for a in div_report.alerts)
    )

    upside_ok = upside is not None and upside >= config.track_a_min_upside
    dividend_ok = (
        not has_critical_div_trap
        and div_yield is not None
        and div_yield >= config.track_a_min_dividend_yield
        and eff_fcf_coverage is not None
        and eff_fcf_coverage >= config.track_a_min_fcf_dividend_coverage
    )
    value_leg_ok = upside_ok or dividend_ok

    detail: dict[str, Any] = {
        "upside_to_prudent_target": _round_num(upside),
        "dividend_yield": _round_num(div_yield),
        "fcf_dividend_coverage": _round_num(eff_fcf_coverage),
        "upside_leg_passed": upside_ok,
        "dividend_leg_passed": dividend_ok,
        "critical_dividend_trap": has_critical_div_trap,
    }
    if div_report is not None:
        detail["dividend_quality"] = {
            "years_evaluated": list(div_report.years_evaluated),
            "consecutive_dividend_years": div_report.consecutive_dividend_years,
            "latest_fcf_dividend_coverage": _round_num(div_report.latest_fcf_dividend_coverage),
            "cumulative_3y_fcf_dividend_coverage": _round_num(
                div_report.cumulative_3y_fcf_dividend_coverage
            ),
            "alert_codes": [a.code for a in div_report.alerts],
        }

    if cliff_flags or not value_leg_ok:
        return False, None, cliff_flags, detail

    # Smooth concave scoring avoids flat 100.0 saturation plateaus that otherwise
    # cause alphabetical ticker tie-breaking among deep-value qualifiers.
    upside_score = 0.0
    if upside is not None:
        if upside >= config.track_a_min_upside:
            excess_u = max(0.0, upside - config.track_a_min_upside)
            upside_score = 52.0 + 33.0 * (excess_u / (excess_u + 0.65))
        else:
            upside_score = _clamp((upside / config.track_a_min_upside) * 52.0, 0.0, 52.0)

    div_score = 0.0
    if div_yield is not None and eff_fcf_coverage is not None and not has_critical_div_trap:
        if div_yield >= config.track_a_min_dividend_yield:
            excess_y = max(0.0, div_yield - config.track_a_min_dividend_yield)
            y_score = 52.0 + 33.0 * (excess_y / (excess_y + 0.04))
        else:
            y_score = _clamp((div_yield / config.track_a_min_dividend_yield) * 52.0, 0.0, 52.0)
        if eff_fcf_coverage >= config.track_a_min_fcf_dividend_coverage:
            excess_c = max(0.0, eff_fcf_coverage - config.track_a_min_fcf_dividend_coverage)
            c_score = 52.0 + 33.0 * (excess_c / (excess_c + 1.20))
        else:
            c_score = _clamp(
                (eff_fcf_coverage / config.track_a_min_fcf_dividend_coverage) * 52.0, 0.0, 52.0
            )
        div_score = 0.60 * y_score + 0.40 * c_score

    # Quality & value-trap discriminator (up to +12 pts) so high-ROIC cash cows
    # outrank declining value traps with identical discount headlines.
    roic_q = _finite_float(candidate.roic_5y_min)
    roe_q = _finite_float(candidate.roe_5y_min)
    prof_q = roic_q if roic_q is not None else roe_q
    conv_q = _finite_float(candidate.owner_earnings_conversion)
    rev_q = _finite_float(candidate.rev_cagr_5y)
    quality_bonus = 0.0
    if prof_q is not None:
        if prof_q > 0.0:
            quality_bonus += 6.0 * (prof_q / (prof_q + 0.12))
        else:
            quality_bonus -= 6.0
    if conv_q is not None:
        if conv_q >= 0.80:
            quality_bonus += 3.0 * _clamp((conv_q - 0.80) / 0.70, 0.0, 1.0)
        elif conv_q < 0.0:
            quality_bonus -= 4.0
    if rev_q is not None and rev_q < -0.10:
        quality_bonus -= 3.0 * _clamp((-rev_q - 0.10) / 0.30, 0.0, 1.0)

    synergy = 4.0 if (upside_ok and dividend_ok) else 0.0
    score = round(_clamp(max(upside_score, div_score) + synergy + quality_bonus, 0.0, 99.99), 4)
    return True, score, cliff_flags, detail


def _evaluate_track_b(
    candidate: FunnelCandidateInput,
    config: FunnelConfig,
) -> tuple[bool, float | None, dict[str, Any]]:
    """Evaluate Track B (QUALITY_COMPOUNDER). Does NOT require a deep DCF discount."""
    is_fin = _is_financial_candidate(candidate)
    roic = _finite_float(candidate.roic_5y_min)
    roe = _finite_float(candidate.roe_5y_min)
    rev_cagr = _finite_float(candidate.rev_cagr_5y)
    owner_conv = _finite_float(candidate.owner_earnings_conversion)
    implied_cagr = _finite_float(candidate.implied_5y_fcf_cagr)
    growth_cap = _finite_float(candidate.conservative_growth_cap)
    fqe_norm = candidate.fqe_grade.strip().upper() if candidate.fqe_grade else None

    roic_ok = roic is not None and roic >= config.track_b_min_roic_5y
    roe_fin_ok = is_fin and roe is not None and roe >= config.track_b_min_roe_5y_financial
    roe_proxy_ok = (
        (not is_fin)
        and config.allow_roe_proxy_for_roic
        and roic is None
        and roe is not None
        and roe >= config.track_b_min_roic_5y
    )
    profitability_ok = roic_ok or roe_fin_ok or roe_proxy_ok
    profitability_basis = (
        "roic_5y_min"
        if roic_ok
        else ("roe_5y_min_financial" if roe_fin_ok else ("roe_proxy" if roe_proxy_ok else "unmet"))
    )

    rev_ok = rev_cagr is not None and rev_cagr >= config.track_b_min_rev_cagr_5y
    allowed_grades = tuple(g.strip().upper() for g in config.track_b_allowed_fqe_grades)
    fqe_ok = fqe_norm is not None and fqe_norm in allowed_grades
    conv_ok = owner_conv is not None and owner_conv >= config.track_b_min_owner_earnings_conversion

    upside = _finite_float(candidate.upside_to_prudent_target)
    strict_val_cap_ok = (
        implied_cagr is not None and growth_cap is not None and implied_cagr <= growth_cap
    )
    pre_val_ok = (
        config.allow_pre_valuation_screen
        and implied_cagr is None
        and (upside is None or upside >= 0.0)
    )
    valuation_cap_ok = strict_val_cap_ok or pre_val_ok

    missing_reasons: list[str] = []
    if not profitability_ok:
        missing_reasons.append("missing_or_low_roic_roe")
    if not rev_ok:
        missing_reasons.append("missing_or_low_rev_cagr_5y")
    if not fqe_ok:
        missing_reasons.append("fqe_grade_not_allowed")
    if not conv_ok:
        missing_reasons.append("missing_or_low_owner_earnings_conversion")
    if not valuation_cap_ok:
        if implied_cagr is None:
            missing_reasons.append("missing_implied_5y_fcf_cagr")
        elif growth_cap is None:
            missing_reasons.append("missing_conservative_growth_cap")
        else:
            missing_reasons.append("implied_5y_fcf_cagr_exceeds_cap")

    detail: dict[str, Any] = {
        "is_financial": is_fin,
        "roic_5y_min": _round_num(roic),
        "roe_5y_min": _round_num(roe),
        "profitability_basis": profitability_basis,
        "rev_cagr_5y": _round_num(rev_cagr),
        "fqe_grade": fqe_norm,
        "owner_earnings_conversion": _round_num(owner_conv),
        "implied_5y_fcf_cagr": _round_num(implied_cagr),
        "conservative_growth_cap": _round_num(growth_cap),
        "pre_valuation_screen_used": pre_val_ok,
        "unmet_reasons": missing_reasons,
    }

    if not (profitability_ok and rev_ok and fqe_ok and conv_ok and valuation_cap_ok):
        return False, None, detail

    assert rev_cagr is not None
    assert owner_conv is not None

    if roic_ok and roic is not None:
        prof_score = 60.0 + 40.0 * _clamp(
            (roic - config.track_b_min_roic_5y) / config.track_b_min_roic_5y, 0.0, 1.0
        )
    elif roe_proxy_ok and roe is not None:
        prof_score = 60.0 + 40.0 * _clamp(
            (roe - config.track_b_min_roic_5y) / config.track_b_min_roic_5y, 0.0, 1.0
        )
    else:
        assert roe is not None
        prof_score = 60.0 + 40.0 * _clamp(
            (roe - config.track_b_min_roe_5y_financial) / config.track_b_min_roe_5y_financial,
            0.0,
            1.0,
        )

    growth_score = 60.0 + 40.0 * _clamp(
        (rev_cagr - config.track_b_min_rev_cagr_5y) / 0.16, 0.0, 1.0
    )
    fqe_score = 100.0 if fqe_norm == "A" else 75.0
    conv_score = 60.0 + 40.0 * _clamp(
        (owner_conv - config.track_b_min_owner_earnings_conversion) / 0.30, 0.0, 1.0
    )
    quality_score = 0.50 * fqe_score + 0.50 * conv_score

    if implied_cagr is not None and growth_cap is not None:
        headroom = growth_cap - implied_cagr
        headroom_score = 60.0 + 40.0 * _clamp(headroom / 0.08, 0.0, 1.0)
    else:
        headroom_score = 65.0 + 25.0 * _clamp((upside or 0.0) / 0.30, 0.0, 1.0)

    score = round(
        _clamp(
            0.30 * prof_score + 0.20 * growth_score + 0.25 * quality_score + 0.25 * headroom_score,
            0.0,
            100.0,
        ),
        4,
    )
    return True, score, detail


def _evaluate_track_c(
    candidate: FunnelCandidateInput,
    config: FunnelConfig,
    gap_score: float | None,
    earnings_vetoed: bool,
    scorer_mode: str | None,
) -> tuple[bool, float | None, dict[str, Any]]:
    """Evaluate Track C (EARNINGS_CATALYST)."""
    rev_3m = _finite_float(candidate.consensus_revision_3m)
    peg = _finite_float(candidate.peg)
    upside = _finite_float(candidate.upside_to_prudent_target)

    gap_ok = not earnings_vetoed and gap_score is not None and gap_score >= config.track_c_min_earnings_gap_score
    rev_ok = rev_3m is not None and rev_3m > config.track_c_min_consensus_revision_3m
    peg_ok = peg is not None and 0.0 < peg <= config.track_c_max_peg
    upside_ok = upside is not None and upside >= config.track_c_min_upside
    valuation_reasonable = peg_ok or upside_ok

    detail: dict[str, Any] = {
        "earnings_gap_score": _round_num(gap_score),
        "consensus_revision_3m": _round_num(rev_3m),
        "peg": _round_num(peg),
        "upside_to_prudent_target": _round_num(upside),
        "valuation_reasonable": valuation_reasonable,
        "earnings_vetoed": earnings_vetoed,
        "earnings_scorer_mode": scorer_mode,
    }

    if not (gap_ok and rev_ok and valuation_reasonable):
        return False, None, detail

    assert gap_score is not None
    assert rev_3m is not None

    gap_sub = _clamp(gap_score, 0.0, 100.0)
    rev_sub = 60.0 + 40.0 * _clamp(rev_3m / 0.20, 0.0, 1.0)

    val_candidates: list[float] = []
    if peg_ok and peg is not None:
        val_candidates.append(
            60.0 + 40.0 * _clamp((config.track_c_max_peg - peg) / 0.70, 0.0, 1.0)
        )
    if upside_ok and upside is not None:
        val_candidates.append(
            60.0 + 40.0 * _clamp((upside - config.track_c_min_upside) / 0.30, 0.0, 1.0)
        )
    val_sub = max(val_candidates) if val_candidates else 60.0

    score = round(_clamp(0.55 * gap_sub + 0.25 * rev_sub + 0.20 * val_sub, 0.0, 100.0), 4)
    return True, score, detail


def run_multi_track_funnel(
    candidates: Sequence[FunnelCandidateInput],
    *,
    config: FunnelConfig | None = None,
    earnings_outcome: EvaluationOutcome | None = None,
) -> dict[str, Any]:
    """Run the P2.2 Three-Track Parallel Stock Selection Funnel.

    Args:
        candidates: Candidate inputs to filter, classify, score, deduplicate,
            and select under per-track quotas.
        config: Optional ``FunnelConfig`` overriding default ratios/thresholds.
        earnings_outcome: Optional ``EvaluationOutcome`` from
            ``ExpectationGapScorer(mode="fundamental").evaluate_all(...)`` to
            supply Track C scores and gate vetoes by ticker.

    Returns:
        Deterministic RFC-8259 JSON-serializable dictionary with keys:
        ``selected``, ``by_track``, ``rejected_veto``,
        ``rejected_peak_or_cliff``, and ``quota_summary``.
    """
    cfg = config or FunnelConfig()
    quotas = cfg.compute_track_quotas()
    passed_by_code, vetoed_codes = _index_earnings_outcome(earnings_outcome)

    rejected_veto: list[dict[str, Any]] = []
    rejected_peak_or_cliff: list[dict[str, Any]] = []
    qualified_buckets: dict[str, list[dict[str, Any]]] = {t: [] for t in ALL_TRACKS}
    qualified_counts_all: dict[str, int] = {t: 0 for t in ALL_TRACKS}
    unqualified_count = 0
    unqualified_reason_counts: dict[str, int] = {}

    # Deterministic processing order by ticker for duplicate-safe reproducibility
    seen_tickers: set[str] = set()
    for candidate in candidates:
        ticker = candidate.ticker.strip()
        if not ticker:
            raise ValueError("FunnelCandidateInput.ticker must be a non-empty string")
        ticker_key = ticker.upper()
        if ticker_key in seen_tickers:
            raise ValueError(f"Duplicate candidate ticker in funnel input: {ticker}")
        seen_tickers.add(ticker_key)

        # Step 0 (L1 Filter): Hard VETO rejection
        if candidate.kill_switch_action.strip().upper() == "VETO":
            rejected_veto.append(
                {
                    "ticker": ticker,
                    "name": candidate.name,
                    "sector": candidate.sector,
                    "kill_switch_action": "VETO",
                    "reasons": list(candidate.kill_switch_reasons),
                }
            )
            continue

        # Evaluate Track A, Track B, Track C in parallel
        eff_fcf_cov, div_report = _resolve_dividend_quality(candidate)
        track_a_ok, track_a_score, cliff_flags, track_a_detail = _evaluate_track_a(
            candidate, cfg, eff_fcf_cov, div_report
        )
        track_b_ok, track_b_score, track_b_detail = _evaluate_track_b(candidate, cfg)

        gap_score, earnings_vetoed, scorer_mode = _resolve_earnings_inputs(
            candidate, passed_by_code, vetoed_codes
        )
        track_c_ok, track_c_score, track_c_detail = _evaluate_track_c(
            candidate, cfg, gap_score, earnings_vetoed, scorer_mode
        )

        if cliff_flags:
            rejected_peak_or_cliff.append(
                {
                    "ticker": ticker,
                    "name": candidate.name,
                    "sector": candidate.sector,
                    "blocked_track": TRACK_DEEP_VALUE_INFLECTION,
                    "triggered_flags": cliff_flags,
                    "would_pass_value_or_dividend_leg": bool(
                        track_a_detail["upside_leg_passed"] or track_a_detail["dividend_leg_passed"]
                    ),
                    "track_a_metrics": track_a_detail,
                }
            )

        track_scores: dict[str, float] = {}
        if track_a_ok and track_a_score is not None:
            track_scores[TRACK_DEEP_VALUE_INFLECTION] = track_a_score
            qualified_counts_all[TRACK_DEEP_VALUE_INFLECTION] += 1
        if track_b_ok and track_b_score is not None:
            track_scores[TRACK_QUALITY_COMPOUNDER] = track_b_score
            qualified_counts_all[TRACK_QUALITY_COMPOUNDER] += 1
        if track_c_ok and track_c_score is not None:
            track_scores[TRACK_EARNINGS_CATALYST] = track_c_score
            qualified_counts_all[TRACK_EARNINGS_CATALYST] += 1

        if not track_scores:
            unqualified_count += 1
            for reason in track_b_detail.get("unmet_reasons") or []:
                key = f"track_b:{reason}"
                unqualified_reason_counts[key] = unqualified_reason_counts.get(key, 0) + 1
            if not (track_a_detail["upside_leg_passed"] or track_a_detail["dividend_leg_passed"]):
                unqualified_reason_counts["track_a:below_upside_and_dividend"] = (
                    unqualified_reason_counts.get("track_a:below_upside_and_dividend", 0) + 1
                )
            if track_c_detail.get("earnings_gap_score") is None:
                unqualified_reason_counts["track_c:missing_earnings_gap_score"] = (
                    unqualified_reason_counts.get("track_c:missing_earnings_gap_score", 0) + 1
                )
            continue

        # Deduplicate multi-track qualifiers: assign primary track by highest normalized score
        ranked_tracks = sorted(
            track_scores.keys(),
            key=lambda t: (-track_scores[t], ALL_TRACKS.index(t)),
        )
        primary_track = ranked_tracks[0]
        primary_score = track_scores[primary_track]

        record: dict[str, Any] = {
            "ticker": ticker,
            "name": candidate.name,
            "sector": candidate.sector,
            "primary_track": primary_track,
            "primary_track_score": primary_score,
            "all_qualified_tracks": ranked_tracks,
            "track_scores": {t: track_scores[t] for t in ranked_tracks},
            "track_details": {
                TRACK_DEEP_VALUE_INFLECTION: track_a_detail,
                TRACK_QUALITY_COMPOUNDER: track_b_detail,
                TRACK_EARNINGS_CATALYST: track_c_detail,
            },
        }
        if candidate.metadata:
            record["metadata"] = dict(candidate.metadata)

        qualified_buckets[primary_track].append(record)

    # Sort rejections deterministically
    rejected_veto.sort(key=lambda r: r["ticker"])
    rejected_peak_or_cliff.sort(key=lambda r: r["ticker"])

    # Enforce per-track quotas deterministically
    by_track: dict[str, list[dict[str, Any]]] = {}
    selected: list[dict[str, Any]] = []
    per_track_summary: dict[str, dict[str, Any]] = {}

    ratios_map = {
        TRACK_DEEP_VALUE_INFLECTION: cfg.track_a_ratio,
        TRACK_QUALITY_COMPOUNDER: cfg.track_b_ratio,
        TRACK_EARNINGS_CATALYST: cfg.track_c_ratio,
    }

    for track in ALL_TRACKS:
        bucket = sorted(
            qualified_buckets[track],
            key=lambda r: (-float(r["primary_track_score"]), str(r["ticker"])),
        )
        quota = quotas[track]
        chosen = bucket[:quota]
        for rank_idx, item in enumerate(chosen, start=1):
            item["track_rank"] = rank_idx
        by_track[track] = chosen
        selected.extend(chosen)

        per_track_summary[track] = {
            "ratio": ratios_map[track],
            "quota": quota,
            "qualified_total": qualified_counts_all[track],
            "primary_assigned": len(bucket),
            "selected_count": len(chosen),
            "dropped_by_quota": max(0, len(bucket) - len(chosen)),
            "fill_rate": round(len(chosen) / quota, 4) if quota > 0 else 0.0,
        }

    selected.sort(
        key=lambda r: (
            ALL_TRACKS.index(str(r["primary_track"])),
            -float(r["primary_track_score"]),
            str(r["ticker"]),
        )
    )

    payload: dict[str, Any] = {
        "selected": selected,
        "by_track": by_track,
        "rejected_veto": rejected_veto,
        "rejected_peak_or_cliff": rejected_peak_or_cliff,
        "quota_summary": {
            "target_total": cfg.target_total,
            "total_input": len(candidates),
            "total_selected": len(selected),
            "total_rejected_veto": len(rejected_veto),
            "total_rejected_peak_or_cliff": len(rejected_peak_or_cliff),
            "total_unqualified": unqualified_count,
            "unqualified_reason_counts": dict(sorted(unqualified_reason_counts.items())),
            "tracks": per_track_summary,
        },
    }
    return _sanitize_json(payload)


def format_funnel_json(result: dict[str, Any]) -> str:
    """Serialize funnel output as deterministic RFC-8259 JSON."""
    return json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False, sort_keys=True) + "\n"


__all__ = [
    "ALL_TRACKS",
    "TRACK_DEEP_VALUE_INFLECTION",
    "TRACK_EARNINGS_CATALYST",
    "TRACK_QUALITY_COMPOUNDER",
    "FunnelCandidateInput",
    "FunnelConfig",
    "format_funnel_json",
    "run_multi_track_funnel",
]
