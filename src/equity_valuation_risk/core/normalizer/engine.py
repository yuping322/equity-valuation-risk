from __future__ import annotations

import math
import re
import statistics
from typing import Any

from equity_valuation_risk.common.numerics import finite_float, safe_float
from equity_valuation_risk.common.numerics import (
    infer_period_slot,
    is_annual_period_tag,
    period_annualize_factor,
    period_sort_key,
    select_prior_fy_period,
)
from equity_valuation_risk.core.ledger import (
    AccountingArchetype,
    CanonicalFinancialLedger,
    FinancialPeriod,
    is_pit_available,
)
from equity_valuation_risk.core.periods import (
    PeriodObservation,
    build_fy_normalization_window,
)
from equity_valuation_risk.core.verdict import (
    AdjustmentAuditEntry,
    NormalizedFinancials,
)

# Threshold constants for deterministic forensic heuristics
_ANOMALOUS_LOW_YIELD_THRESHOLD = 0.008
_LOW_YIELD_THRESHOLD = 0.012
_HEALTHY_YIELD_THRESHOLD = 0.015
_ELEVATED_ST_DEBT_TO_CASH = 0.30
_ELEVATED_ST_DEBT_TO_ASSETS = 0.15
_LOW_ST_DEBT_TO_CASH = 0.20

_AR_TO_REVENUE_THRESHOLD = 0.35
_AR_GROWTH_EXCESS_THRESHOLD = 0.15
_AR_BAD_DEBT_PROVISION_RATE = 0.25

_CASH_RESTRICTION_FACT_TYPES = frozenset({
    "related_party_pledged_deposit",
    "restricted_cash_confirmed",
    "restricted_cash",
})
_OFF_BALANCE_DEBT_FACT_TYPES = frozenset({
    "overdue_guarantee",
    "off_balance_debt",
    "off_balance_guarantee",
})
_ASSET_HAIRCUT_FACT_TYPES = frozenset({
    "excess_aging_ar",
    "excess_ar_aging",
    "ar_impairment_confirmed",
    "inventory_impairment_confirmed",
    "ar_inventory_haircut",
})
_NON_RECURRING_FACT_TYPES = frozenset({
    "non_recurring_gain_confirmed",
    "government_subsidy_non_recurring",
    "asset_disposal_gain",
    "non_recurring_item",
})
_NEAR_ZERO_IC_RATIO = 0.02  # raw IC < 2% of |tangible equity| -> suppress ROIC overflow
_P1_NORMALIZER_RULE_VERSION = "p1.normalizer.v1"


def _is_official_filing(fact: dict[str, Any]) -> bool:
    """Return True if the qualitative fact is backed by an official filing."""
    for key in ("source_type", "source_tier", "evidence_tier", "source"):
        val = fact.get(key)
        if isinstance(val, str) and val.strip().lower().startswith("official_filing"):
            return True
    return False


def _fact_known_at(fact: dict[str, Any]) -> str:
    for key in ("known_at", "published_date", "date"):
        val = fact.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _fact_type(fact: dict[str, Any]) -> str:
    for key in ("fact_type", "type", "category"):
        val = fact.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().lower()
    return ""


def _fact_amount(fact: dict[str, Any]) -> float:
    for key in ("amount", "amount_cny", "value"):
        val = fact.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            num = float(val)
            if math.isfinite(num):
                return max(0.0, num)
    return 0.0


def _fact_rationale(fact: dict[str, Any]) -> str:
    for key in ("rationale", "evidence_quote", "description", "note", "summary"):
        val = fact.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""




def _fact_already_provisioned(fact: dict[str, Any]) -> float:
    for key in ("already_provisioned_amount", "provisioned_amount", "existing_provision"):
        val = fact.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            num = float(val)
            if math.isfinite(num):
                return max(0.0, num)
    return 0.0


def _fact_net_unprovisioned_amount(fact: dict[str, Any]) -> float:
    """Return uncovered loss amount = max(0, gross_amount - already_provisioned_amount)."""
    return max(0.0, _fact_amount(fact) - _fact_already_provisioned(fact))


def _deduplicate_official_facts(facts: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Deduplicate official facts by evidence_id or economic signature to prevent double deduction."""
    seen_ids: set[str] = set()
    seen_sigs: set[tuple[str, str, float, str, str]] = set()
    unique: list[dict[str, Any]] = []
    dropped = 0
    for fact in facts:
        ev_id = str(fact.get("evidence_id") or "").strip()
        if ev_id:
            if ev_id in seen_ids:
                dropped += 1
                continue
            seen_ids.add(ev_id)
        sig = (
            _fact_type(fact),
            str(fact.get("period_end") or "").strip(),
            round(_fact_amount(fact), 2),
            str(fact.get("locator") or "").strip(),
            str(fact.get("source_url") or "").strip(),
        )
        if sig in seen_sigs:
            dropped += 1
            continue
        seen_sigs.add(sig)
        unique.append(fact)
    return unique, dropped


def _filter_latest_balance_sheet_facts(
    facts: list[dict[str, Any]],
    latest_period_end: str | None,
) -> tuple[list[dict[str, Any]], int]:
    """Exclude balance-sheet facts whose explicit period_end is strictly older than latest_period_end."""
    if not latest_period_end or not facts:
        return facts, 0
    kept: list[dict[str, Any]] = []
    skipped = 0
    for f in facts:
        f_pe = str(f.get("period_end") or "").strip()
        if f_pe and len(f_pe) >= 10 and f_pe[:10] < latest_period_end[:10]:
            skipped += 1
            continue
        kept.append(f)
    return kept, skipped


def _extract_evidence_trace(facts: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """Extract deduplicated evidence_refs and evidence_locators for audit traceability."""
    refs: list[str] = []
    locators: list[str] = []
    for fact in facts:
        ev_id = str(fact.get("evidence_id") or "").strip()
        src_url = str(fact.get("source_url") or "").strip()
        ref = ev_id or src_url
        if ref and ref not in refs:
            refs.append(ref)
        loc = str(fact.get("locator") or "").strip()
        if not loc:
            quote = str(fact.get("evidence_quote") or "").strip()
            if quote:
                loc = quote[:120]
        if loc and loc not in locators:
            locators.append(loc)
    return refs, locators


def _extract_official_facts(
    qualitative_facts: dict[str, Any] | None,
    allowed_types: frozenset[str],
    effective_as_of: str | None,
) -> list[dict[str, Any]]:
    """Extract PIT-eligible official_filing facts matching allowed_types."""
    if not qualitative_facts or not isinstance(qualitative_facts, dict):
        return []

    raw_items: list[dict[str, Any]] = []
    for container_key in ("facts", "accounting_facts", "items"):
        container = qualitative_facts.get(container_key)
        if isinstance(container, list):
            raw_items.extend(item for item in container if isinstance(item, dict))

    # Also support direct dict keyed by fact_type or a single fact dict
    if _fact_type(qualitative_facts) in allowed_types:
        raw_items.append(qualitative_facts)
    else:
        for key, val in qualitative_facts.items():
            if key.strip().lower() in allowed_types:
                if isinstance(val, dict):
                    merged = dict(val)
                    merged.setdefault("type", key)
                    raw_items.append(merged)
                elif isinstance(val, list):
                    for item in val:
                        if isinstance(item, dict):
                            merged = dict(item)
                            merged.setdefault("type", key)
                            raw_items.append(merged)

    eligible: list[dict[str, Any]] = []
    for fact in raw_items:
        if _fact_type(fact) not in allowed_types:
            continue
        if not _is_official_filing(fact):
            continue
        known_at = _fact_known_at(fact)
        if effective_as_of and known_at and not is_pit_available(known_at, effective_as_of):
            continue
        eligible.append(fact)
    return eligible


def _compute_ar_bad_debt_shortfall(
    prev: FinancialPeriod | None,
    curr: FinancialPeriod,
) -> float:
    """Compute receivable deterioration bad-debt shortfall proxy for one period."""
    if prev is None or curr.revenue <= 0.0:
        return 0.0
    ar_to_rev = curr.accounts_receivable / curr.revenue
    if ar_to_rev <= _AR_TO_REVENUE_THRESHOLD:
        return 0.0
    if curr.accounts_receivable <= prev.accounts_receivable:
        return 0.0

    if prev.accounts_receivable > 0.0:
        ar_growth = (curr.accounts_receivable - prev.accounts_receivable) / prev.accounts_receivable
    else:
        ar_growth = 1.0

    if prev.revenue > 0.0:
        rev_growth = (curr.revenue - prev.revenue) / prev.revenue
    else:
        rev_growth = 0.0

    if (ar_growth - rev_growth) <= _AR_GROWTH_EXCESS_THRESHOLD:
        return 0.0

    expected_ar = prev.accounts_receivable * (1.0 + max(0.0, rev_growth))
    excess_ar = max(0.0, curr.accounts_receivable - expected_ar)
    return excess_ar * _AR_BAD_DEBT_PROVISION_RATE



_PERIOD_LABEL_RE = re.compile(r"^(\d{4})(?:[-/]?(03-31|06-30|09-30|12-31)|[-/]?(Q1|H1|Q2|Q3|Q4|FY))?$", re.IGNORECASE)


def _infer_period_end_and_basis(report_period: str) -> tuple[str | None, str]:
    """Infer ``(YYYY-MM-DD period_end, basis)`` from canonical or legacy report_period labels."""
    text = str(report_period or "").strip().upper()
    m = _PERIOD_LABEL_RE.match(text)
    if not m:
        return None, "UNKNOWN"
    year = m.group(1)
    md = m.group(2)
    tag = m.group(3)
    if md == "12-31" or tag in (None, "FY", "Q4"):
        return f"{year}-12-31", "FY"
    if md == "03-31" or tag == "Q1":
        return f"{year}-03-31", "YTD"
    if md == "06-30" or tag in ("H1", "Q2"):
        return f"{year}-06-30", "YTD"
    if md == "09-30" or tag == "Q3":
        return f"{year}-09-30", "YTD"
    return None, "UNKNOWN"


def _to_tz_iso(ts: str | None, *, end_of_day: bool = False) -> str:
    """Normalize a date-only or ISO timestamp to timezone-aware UTC ISO-8601."""
    text = str(ts or "").strip()
    if not text:
        return "1970-01-01T00:00:00+00:00"
    if text.endswith(("Z", "z")):
        return text[:-1] + "+00:00"
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        return f"{text}T23:59:59+00:00" if end_of_day else f"{text}T00:00:00+00:00"
    if "+" in text[10:] or "-" in text[10:]:
        return text
    return f"{text}+00:00"


def _select_normalization_windows(
    periods: list[FinancialPeriod],
    instrument_id: str,
    effective_as_of: str | None,
) -> tuple[list[FinancialPeriod], dict[str, Any], list[str], FinancialPeriod]:
    """Separate point-in-time balance sheet, FY normalization window, and latest TTM.

    Fixes design-doc §2.2 gap #1 & §9.1 regression: interim YTD periods (Q1/H1/Q3)
    are never averaged together with complete FY periods.
    """
    notes: list[str] = []

    def _chrono_key(p: FinancialPeriod) -> tuple[str, str, str]:
        pe, _ = _infer_period_end_and_basis(p.report_period)
        return (pe or p.report_period, _to_tz_iso(p.known_at or p.published_date), p.report_period)

    ordered_periods = sorted(periods, key=_chrono_key)
    latest = ordered_periods[-1]

    fy_by_year: dict[str, FinancialPeriod] = {}
    interim_periods: list[FinancialPeriod] = []
    unknown_periods: list[FinancialPeriod] = []
    op_observations: list[PeriodObservation] = []
    fcf_observations: list[PeriodObservation] = []

    for idx, p in enumerate(ordered_periods):
        period_end, basis = _infer_period_end_and_basis(p.report_period)
        known_iso = _to_tz_iso(p.known_at or p.published_date, end_of_day=False)
        if period_end is not None and basis in {"FY", "YTD"}:
            year = period_end[:4]
            op_observations.append(
                PeriodObservation(
                    observation_id=f"ledger:{instrument_id}:{p.report_period}:{idx}",
                    instrument_id=instrument_id or "UNKNOWN",
                    metric="operating_profit",
                    scope="consolidated",
                    period_start=f"{year}-01-01",
                    period_end=period_end,
                    basis=basis,
                    value=float(p.operating_profit),
                    unit="CNY",
                    status="reported",
                    published_at=known_iso,
                    known_at=known_iso,
                    source_ref="canonical_ledger",
                    revision=idx + 1,
                )
            )
            fcf_observations.append(
                PeriodObservation(
                    observation_id=f"ledger:{instrument_id}:fcf:{p.report_period}:{idx}",
                    instrument_id=instrument_id or "UNKNOWN",
                    metric="fcf",
                    scope="consolidated",
                    period_start=f"{year}-01-01",
                    period_end=period_end,
                    basis=basis,
                    value=float(p.ocf) - abs(float(p.capex)),
                    unit="CNY",
                    status="reported",
                    published_at=known_iso,
                    known_at=known_iso,
                    source_ref="canonical_ledger",
                    revision=idx + 1,
                )
            )
            if basis == "FY":
                prev = fy_by_year.get(year)
                if prev is None or _to_tz_iso(prev.known_at or prev.published_date) <= known_iso:
                    fy_by_year[year] = p
            else:
                interim_periods.append(p)
        else:
            unknown_periods.append(p)

    # Derive verified FY window & independent TTM via core.periods
    decision_iso = (
        _to_tz_iso(effective_as_of, end_of_day=True)
        if effective_as_of
        else max(
            (_to_tz_iso(p.known_at or p.published_date, end_of_day=True) for p in periods),
            default="2999-12-31T23:59:59+00:00",
        )
    )
    periods_summary: dict[str, Any] = {}
    if op_observations:
        try:
            periods_summary = build_fy_normalization_window(
                op_observations,
                decision_at=decision_iso,
                max_years=5,
                scope="consolidated",
            )
        except ValueError:
            periods_summary = {}

    blocked_metrics: list[str] = []
    window_warnings: list[str] = list(periods_summary.get("warnings", []))

    if fy_by_year:
        selected_years = sorted(fy_by_year.keys())[-5:]
        flow_window = [fy_by_year[yr] for yr in selected_years]
        if interim_periods:
            notes.append(
                f"Separated FY normalization window ({len(flow_window)} FY period(s)) "
                f"from {len(interim_periods)} interim YTD period(s) to prevent YTD/FY mixing."
            )
    elif unknown_periods and not interim_periods:
        flow_window = ordered_periods[-5:]
        window_warnings.append(
            "Unrecognized period labels; fell back to chronological period window for normalization."
        )
    else:
        # Only interim YTD periods exist and zero FY periods exist: never average Q1/H1/Q3 together
        flow_window = [ordered_periods[-1]]
        blocked_metrics.extend(["annualized_clean_nopat", "annualized_clean_fcf"])
        msg = (
            f"No complete FY periods available (only {len(interim_periods)} interim YTD period(s)); "
            "annualized FY normalization is blocked and latest interim period is used as fallback."
        )
        window_warnings.append(msg)
        notes.append(msg)

    fcf_summary: dict[str, Any] = {}
    if fcf_observations:
        try:
            fcf_summary = build_fy_normalization_window(
                fcf_observations,
                decision_at=decision_iso,
                max_years=5,
                scope="consolidated",
            )
        except ValueError:
            fcf_summary = {}

    latest_ttm = periods_summary.get("latest_ttm")
    latest_ttm_fcf = fcf_summary.get("latest_ttm")
    window_meta: dict[str, Any] = {
        "balance_sheet_period": latest.report_period,
        "fy_periods": [p.report_period for p in flow_window],
        "fy_count": len(fy_by_year) if fy_by_year else 0,
        "excluded_interim_periods": [p.report_period for p in interim_periods],
        "latest_ttm_operating_profit": (
            latest_ttm.get("value") if isinstance(latest_ttm, dict) else None
        ),
        "latest_ttm_period_end": (
            latest_ttm.get("period_end") if isinstance(latest_ttm, dict) else None
        ),
        "latest_ttm_fcf": (
            latest_ttm_fcf.get("value") if isinstance(latest_ttm_fcf, dict) else None
        ),
        "latest_ttm_fcf_period_end": (
            latest_ttm_fcf.get("period_end") if isinstance(latest_ttm_fcf, dict) else None
        ),
        "blocked_metrics": blocked_metrics,
        "warnings": window_warnings,
    }
    return flow_window, window_meta, notes, latest


def normalize_ledger(
    ledger: CanonicalFinancialLedger,
    qualitative_facts: dict[str, Any] | None = None,
    decision_at: str | None = None,
    industry_rd_cap_median_ratio: float = 0.15,
    tax_rate: float = 0.25,
) -> NormalizedFinancials:
    """Normalize a CanonicalFinancialLedger with a line-by-line audit trail.

    Enforces PIT filtering via ``decision_at`` (falling back to ``ledger.as_of``),
    archetype routing for financial institutions, and the Override-Not-Stack rule
    for official-filing qualitative facts.
    """
    effective_as_of = decision_at if decision_at is not None else (ledger.as_of or None)
    if effective_as_of:
        periods = ledger.pit_periods(effective_as_of)
    else:
        periods = sorted(ledger.periods, key=lambda p: period_sort_key(p.report_period))

    # Archetype routing: financial institutions skip industrial net-debt/FCF normalization
    if ledger.archetype == AccountingArchetype.FINANCIAL:
        adjustments: list[AdjustmentAuditEntry] = []
        clean_tangible_equity = 0.0
        if periods:
            latest = periods[-1]
            goodwill = max(0.0, latest.goodwill)
            clean_tangible_equity = latest.parent_equity - goodwill
            adjustments.append(
                AdjustmentAuditEntry(
                    slot="tangible_equity_goodwill",
                    line_item="Clean Tangible Equity",
                    raw_value=latest.parent_equity,
                    adjustment_amount=-goodwill,
                    clean_value=clean_tangible_equity,
                    source="ledger",
                    rationale="Deducted goodwill from parent equity for financial institution tangible equity.",
                    overridden_heuristic=False,
                )
            )
        return NormalizedFinancials(
            clean_unrestricted_cash=0.0,
            clean_debt=0.0,
            clean_net_debt=0.0,
            clean_nopat=0.0,
            clean_fcf=0.0,
            clean_invested_capital=0.0,
            clean_roic=None,
            clean_roic_status="not_applicable",
            clean_tangible_equity=clean_tangible_equity,
            maintenance_capex=0.0,
            adjustments=adjustments,
            archetype_supported=False,
            notes=[
                "Financial institution archetype: industrial net-debt/FCF normalization skipped"
            ],
        )

    if not periods:
        return NormalizedFinancials(
            clean_unrestricted_cash=0.0,
            clean_debt=0.0,
            clean_net_debt=0.0,
            clean_nopat=0.0,
            clean_fcf=0.0,
            clean_invested_capital=0.0,
            clean_roic=None,
            clean_roic_status="not_applicable",
            clean_tangible_equity=0.0,
            maintenance_capex=0.0,
            adjustments=[],
            archetype_supported=True,
            notes=["No PIT financial periods available for normalization"],
        )

    window, normalization_window, window_notes, latest = _select_normalization_windows(
        periods,
        instrument_id=ledger.instrument_id or ledger.symbol,
        effective_as_of=effective_as_of,
    )
    adjustments = []
    notes: list[str] = list(window_notes)

    # ------------------------------------------------------------------
    # 1. Clean Unrestricted Cash (slot: "cash_restriction")
    # ------------------------------------------------------------------
    raw_cash = max(0.0, latest.monetary_funds)
    cash_equiv = max(0.0, latest.cash_and_equivalents_end)
    _chron_periods = sorted(periods, key=lambda p: period_sort_key(p.report_period))
    latest_rp = str(latest.report_period or "")
    latest_slot = infer_period_slot(
        getattr(latest, "period_type", ""),
        latest_rp,
        getattr(latest, "fiscal_year_end_month", 12),
    )
    is_interim_latest = latest_slot in {"Q1", "H1", "Q3"}
    if is_interim_latest:
        _beg_p = select_prior_fy_period(_chron_periods, latest) or (
            _chron_periods[-2] if len(_chron_periods) >= 2 else None
        )
    else:
        _beg_p = _chron_periods[-2] if len(_chron_periods) >= 2 else None
    if _beg_p is not None and max(0.0, _beg_p.monetary_funds) > 0.0:
        avg_monetary_funds = (max(0.0, _beg_p.monetary_funds) + raw_cash) / 2.0
    else:
        avg_monetary_funds = raw_cash
    yield_ann_factor = period_annualize_factor(
        getattr(latest, "period_type", ""),
        latest_rp,
        getattr(latest, "fiscal_year_end_month", 12),
    )
    annualized_interest_income = abs(latest.interest_income) * yield_ann_factor
    yield_avg_cash = avg_monetary_funds
    if is_interim_latest and annualized_interest_income == 0.0:
        annual_candidates = [
            p for p in _chron_periods[:-1]
            if is_annual_period_tag(
                getattr(p, "period_type", ""),
                p.report_period,
                getattr(p, "fiscal_year_end_month", 12),
            )
            and abs(p.interest_income) > 0.0
            and max(0.0, p.monetary_funds) > 0.0
        ]
        if annual_candidates:
            fy_p = annual_candidates[-1]
            fy_idx = _chron_periods.index(fy_p)
            prev_fy_candidates = [
                p for p in _chron_periods[:fy_idx]
                if is_annual_period_tag(
                    getattr(p, "period_type", ""),
                    p.report_period,
                    getattr(p, "fiscal_year_end_month", 12),
                )
                and max(0.0, p.monetary_funds) > 0.0
            ]
            fy_cash = max(0.0, fy_p.monetary_funds)
            yield_avg_cash = (
                (max(0.0, prev_fy_candidates[-1].monetary_funds) + fy_cash) / 2.0
                if prev_fy_candidates
                else fy_cash
            )
            annualized_interest_income = abs(fy_p.interest_income)
            implied_yield = (
                annualized_interest_income / yield_avg_cash if yield_avg_cash > 0.0 else 0.0
            )
            notes.append(
                f"interim_interest_income_omitted ({latest_rp}): fell back to latest annual "
                f"period {fy_p.report_period} implied cash yield ({implied_yield:.2%})."
            )
        else:
            implied_yield = 0.0
    else:
        implied_yield = (
            annualized_interest_income / yield_avg_cash if yield_avg_cash > 0.0 else 0.0
        )
    st_debt = max(0.0, latest.short_term_debt) + max(0.0, latest.noncurrent_liab_1y)
    st_debt_to_cash = (st_debt / raw_cash) if raw_cash > 0.0 else 0.0
    st_debt_to_assets = (
        (st_debt / latest.total_assets) if latest.total_assets > 0.0 else 0.0
    )

    st_debt_elevated = (
        st_debt_to_cash >= _ELEVATED_ST_DEBT_TO_CASH
        or st_debt_to_assets >= _ELEVATED_ST_DEBT_TO_ASSETS
    )
    st_debt_low = st_debt_to_cash < _LOW_ST_DEBT_TO_CASH

    # Determine heuristic cash penalty first
    finance_company_cash_surplus = (
        raw_cash > 0.0
        and cash_equiv > raw_cash * 1.10
        and not st_debt_elevated
        and (st_debt / cash_equiv) < _LOW_ST_DEBT_TO_CASH
    )
    if finance_company_cash_surplus:
        heuristic_clean_cash = cash_equiv
        heuristic_cash_penalty = raw_cash - cash_equiv
        heuristic_cash_rationale = (
            f"Finance-company / interbank deposit cash surplus detected "
            f"(cash_and_equivalents_end={cash_equiv:.2f} > monetary_funds={raw_cash:.2f}, "
            f"low ST debt {st_debt / cash_equiv:.1%}); adopted cash_and_equivalents_end as unrestricted cash base."
        )
        notes.append(
            f"finance_company_cash_surplus: cash_and_equivalents_end ({cash_equiv:.2f}) exceeds "
            f"monetary_funds ({raw_cash:.2f}) by {cash_equiv - raw_cash:.2f}; "
            f"verify group finance-company / interbank deposit footnote."
        )
    elif implied_yield < _LOW_YIELD_THRESHOLD and st_debt_elevated:
        heuristic_clean_cash = min(raw_cash, cash_equiv)
        heuristic_cash_penalty = raw_cash - heuristic_clean_cash
        heuristic_cash_rationale = (
            f"Cash-debt paradox detected (implied yield {implied_yield:.2%} < 1.2%, "
            f"ST debt/cash {st_debt_to_cash:.1%}); capped unrestricted cash at "
            f"min(monetary_funds, cash_and_equivalents_end)."
        )
    elif implied_yield >= _HEALTHY_YIELD_THRESHOLD and st_debt_low:
        heuristic_clean_cash = raw_cash
        heuristic_cash_penalty = 0.0
        heuristic_cash_rationale = (
            f"Healthy implied cash yield ({implied_yield:.2%} >= 1.5%) with low ST debt "
            f"({st_debt_to_cash:.1%} of cash); retained full monetary_funds (time-deposit cash cow)."
        )
    elif implied_yield >= _HEALTHY_YIELD_THRESHOLD:
        heuristic_clean_cash = raw_cash
        heuristic_cash_penalty = 0.0
        heuristic_cash_rationale = (
            f"Healthy implied cash yield ({implied_yield:.2%} >= 1.5%); "
            f"retained monetary_funds without heuristic restriction penalty."
        )
    else:
        gap = max(0.0, raw_cash - cash_equiv) if cash_equiv > 0.0 else 0.0
        heuristic_cash_penalty = gap * 0.5
        heuristic_clean_cash = raw_cash - heuristic_cash_penalty
        if raw_cash > 0.0 and avg_monetary_funds > 0.0 and implied_yield < _ANOMALOUS_LOW_YIELD_THRESHOLD:
            heuristic_cash_rationale = (
                f"Anomalously low implied cash yield ({implied_yield:.2%} < 0.80%) without severe ST debt stress; "
                f"verify group finance-company deposits or restricted cash; "
                f"applied conservative 50% haircut to monetary_funds vs cash_and_equivalents gap."
            )
        else:
            heuristic_cash_rationale = (
                f"Moderate implied cash yield ({implied_yield:.2%}) without severe ST debt stress; "
                f"applied conservative 50% haircut to monetary_funds vs cash_and_equivalents gap."
            )

    if (
        not finance_company_cash_surplus
        and raw_cash > 0.0
        and avg_monetary_funds > 0.0
        and implied_yield < _ANOMALOUS_LOW_YIELD_THRESHOLD
    ):
        notes.append(
            f"Anomalous low cash yield ({implied_yield:.2%} < 0.80%; "
            f"annualized_interest_income={annualized_interest_income:.2f}, avg_monetary_funds={avg_monetary_funds:.2f}): "
            f"verify group finance-company deposits, restricted/pledged cash, or idle cash governance risk."
        )

    # OVERRIDE-NOT-STACK RULE for official_filing cash restriction facts
    latest_period_end, _ = _infer_period_end_and_basis(latest.report_period)
    official_cash_facts_raw = _extract_official_facts(
        qualitative_facts, _CASH_RESTRICTION_FACT_TYPES, effective_as_of
    )
    official_cash_facts_curr, cash_stale = _filter_latest_balance_sheet_facts(
        official_cash_facts_raw, latest_period_end
    )
    if cash_stale:
        notes.append(f"Skipped {cash_stale} stale cash restriction fact(s) older than {latest_period_end}.")
    official_cash_facts, cash_dups = _deduplicate_official_facts(official_cash_facts_curr)
    if cash_dups:
        notes.append(f"Deduplicated {cash_dups} duplicate official cash restriction fact(s) to prevent double deduction.")
    if official_cash_facts:
        official_restricted = min(
            raw_cash, sum(_fact_amount(f) for f in official_cash_facts)
        )
        clean_unrestricted_cash = max(0.0, raw_cash - official_restricted)
        fact_notes = "; ".join(
            _fact_rationale(f) or _fact_type(f) for f in official_cash_facts
        )
        cash_refs, cash_locs = _extract_evidence_trace(official_cash_facts)
        adjustments.append(
            AdjustmentAuditEntry(
                slot="cash_restriction",
                line_item="Clean Unrestricted Cash",
                raw_value=raw_cash,
                adjustment_amount=-official_restricted,
                clean_value=clean_unrestricted_cash,
                source="official_filing",
                rationale=(
                    f"Official filing override (replaced heuristic penalty of "
                    f"{heuristic_cash_penalty:.2f}): {fact_notes}."
                ),
                overridden_heuristic=True,
                evidence_refs=cash_refs,
                evidence_locators=cash_locs,
                rule_version=_P1_NORMALIZER_RULE_VERSION,
                replaced_amount=heuristic_cash_penalty,
            )
        )
    else:
        clean_unrestricted_cash = heuristic_clean_cash
        adjustments.append(
            AdjustmentAuditEntry(
                slot="cash_restriction",
                line_item="Clean Unrestricted Cash",
                raw_value=raw_cash,
                adjustment_amount=-heuristic_cash_penalty,
                clean_value=clean_unrestricted_cash,
                source="heuristic",
                rationale=heuristic_cash_rationale,
                overridden_heuristic=False,
            )
        )

    # ------------------------------------------------------------------
    # 2. Clean Debt & Clean Net Debt
    # ------------------------------------------------------------------
    reported_debt = (
        max(0.0, latest.short_term_debt)
        + max(0.0, latest.noncurrent_liab_1y)
        + max(0.0, latest.long_term_debt)
        + max(0.0, latest.bonds_payable)
    )
    lease_liabilities = max(0.0, latest.lease_liabilities)
    perpetual_bonds = max(0.0, latest.perpetual_bonds)

    official_debt_raw = _extract_official_facts(
        qualitative_facts, _OFF_BALANCE_DEBT_FACT_TYPES, effective_as_of
    )
    official_debt_curr, debt_stale = _filter_latest_balance_sheet_facts(
        official_debt_raw, latest_period_end
    )
    if debt_stale:
        notes.append(f"Skipped {debt_stale} stale off-balance debt fact(s) older than {latest_period_end}.")
    official_debt_facts, debt_dups = _deduplicate_official_facts(official_debt_curr)
    if debt_dups:
        notes.append(f"Deduplicated {debt_dups} duplicate official off-balance debt fact(s) to prevent double counting.")
    verified_off_balance_guarantees = sum(_fact_amount(f) for f in official_debt_facts)
    debt_refs, debt_locs = _extract_evidence_trace(official_debt_facts)

    debt_after_lease = reported_debt + lease_liabilities
    adjustments.append(
        AdjustmentAuditEntry(
            slot="debt_lease_liabilities",
            line_item="Clean Debt",
            raw_value=reported_debt,
            adjustment_amount=lease_liabilities,
            clean_value=debt_after_lease,
            source="ledger",
            rationale="Added lease liabilities to interest-bearing debt.",
            overridden_heuristic=False,
        )
    )

    debt_after_perpetual = debt_after_lease + perpetual_bonds
    adjustments.append(
        AdjustmentAuditEntry(
            slot="debt_perpetual_bonds",
            line_item="Clean Debt",
            raw_value=debt_after_lease,
            adjustment_amount=perpetual_bonds,
            clean_value=debt_after_perpetual,
            source="ledger",
            rationale="Reclassified perpetual bonds as debt-like obligations.",
            overridden_heuristic=False,
        )
    )

    clean_debt = debt_after_perpetual + verified_off_balance_guarantees
    off_balance_rationale = (
        "Added verified off-balance guarantees/debt from official filings: "
        + "; ".join(_fact_rationale(f) or _fact_type(f) for f in official_debt_facts)
        if official_debt_facts
        else "No verified official-filing off-balance guarantees or debt."
    )
    adjustments.append(
        AdjustmentAuditEntry(
            slot="debt_off_balance_guarantees",
            line_item="Clean Debt",
            raw_value=debt_after_perpetual,
            adjustment_amount=verified_off_balance_guarantees,
            clean_value=clean_debt,
            source="official_filing" if official_debt_facts else "ledger",
            rationale=off_balance_rationale,
            overridden_heuristic=False,
            evidence_refs=debt_refs,
            evidence_locators=debt_locs,
            rule_version=_P1_NORMALIZER_RULE_VERSION if official_debt_facts else "",
        )
    )

    clean_net_debt = clean_debt - clean_unrestricted_cash

    # ------------------------------------------------------------------
    # 3. Clean Operating Profit, Clean NOPAT, Maintenance Capex, Clean FCF
    # ------------------------------------------------------------------
    fv_strips: list[float] = []
    nr_strips: list[float] = []
    excess_rds: list[float] = []
    ar_shortfalls: list[float] = []

    for idx, period in enumerate(window):
        fv_strips.append(max(0.0, period.fair_value_change_gain))
        nr_strips.append(max(0.0, period.non_recurring_gain))
        excess_rd = max(
            0.0, period.capitalized_rd - period.total_rd * industry_rd_cap_median_ratio
        )
        excess_rds.append(excess_rd)
        prev_period = window[idx - 1] if idx > 0 else None
        ar_shortfalls.append(_compute_ar_bad_debt_shortfall(prev_period, period))

    n_win = len(window)
    raw_op_avg = sum(p.operating_profit for p in window) / n_win
    fv_strip_avg = sum(fv_strips) / n_win
    nr_strip_avg = sum(nr_strips) / n_win
    excess_rd_avg = sum(excess_rds) / n_win
    ar_shortfall_avg = sum(ar_shortfalls) / n_win

    op_base = raw_op_avg
    if ledger.archetype == AccountingArchetype.CYCLICAL_COMMODITY and n_win >= 3:
        op_vals = [p.operating_profit for p in window]
        structural_expansion = (
            n_win >= 4
            and all(v > 0.0 for v in op_vals)
            and all(op_vals[i] >= op_vals[i - 1] * 0.95 for i in range(1, n_win))
            and op_vals[-1] >= op_vals[0] * 1.5
            and window[0].revenue > 0.0
            and window[-1].revenue >= window[0].revenue * 1.5
        )
        if structural_expansion:
            notes.append(
                "cyclical_structural_expansion: retained 5Y mean operating profit without extra "
                "median haircut due to sustained multi-year volume/revenue expansion."
            )
        else:
            op_median = statistics.median(op_vals)
            mid_cycle_op = min(raw_op_avg, op_median)
            latest_op = window[-1].operating_profit
            if latest_op > 0.0 and latest_op < mid_cycle_op * 0.75:
                mid_cycle_op = 0.5 * (mid_cycle_op + latest_op)
            if mid_cycle_op < raw_op_avg:
                op_base = mid_cycle_op
                adjustments.append(
                    AdjustmentAuditEntry(
                        slot="op_cyclical_mid_cycle_haircut",
                        line_item="Clean Operating Profit",
                        raw_value=raw_op_avg,
                        adjustment_amount=op_base - raw_op_avg,
                        clean_value=op_base,
                        source="heuristic",
                        rationale=(
                            f"Applied conservative mid-cycle baseline for CYCLICAL_COMMODITY "
                            f"across {n_win} PIT periods (mean={raw_op_avg:.2f}, median={op_median:.2f}, "
                            f"latest={latest_op:.2f} -> baseline={op_base:.2f}) to avoid capitalizing peak-cycle earnings."
                        ),
                        overridden_heuristic=False,
                    )
                )

    op_after_fv = op_base - fv_strip_avg
    adjustments.append(
        AdjustmentAuditEntry(
            slot="op_fair_value_strip",
            line_item="Clean Operating Profit",
            raw_value=op_base,
            adjustment_amount=-fv_strip_avg,
            clean_value=op_after_fv,
            source="ledger",
            rationale=(
                f"Stripped positive fair value change gains across {n_win} PIT period(s) as non-core."
            ),
            overridden_heuristic=False,
        )
    )

    official_nr_raw = _extract_official_facts(
        qualitative_facts, _NON_RECURRING_FACT_TYPES, effective_as_of
    )
    official_nr_facts, nr_dups = _deduplicate_official_facts(official_nr_raw)
    if nr_dups:
        notes.append(f"Deduplicated {nr_dups} duplicate official non-recurring fact(s) to prevent double deduction.")
    win_period_ends = [_infer_period_end_and_basis(p.report_period)[0] for p in window]
    overrides_by_idx: dict[int, float] = {}
    applied_nr_facts: list[dict[str, Any]] = []
    for f in official_nr_facts:
        f_pe = str(f.get("period_end") or "").strip()
        if f_pe:
            matched_idx: int | None = None
            for i, w_pe in enumerate(win_period_ends):
                if w_pe and w_pe == f_pe:
                    matched_idx = i
                    break
            if matched_idx is None:
                notes.append(f"Skipped out-of-window official non-recurring fact for period_end={f_pe}.")
                continue
            target_idx = matched_idx
        else:
            target_idx = n_win - 1
        overrides_by_idx[target_idx] = overrides_by_idx.get(target_idx, 0.0) + _fact_amount(f)
        applied_nr_facts.append(f)

    if applied_nr_facts:
        eff_nr_strips = [
            overrides_by_idx[i] if i in overrides_by_idx else nr_strips[i]
            for i in range(n_win)
        ]
        nr_override_val = sum(eff_nr_strips) / n_win
        op_after_nr = op_after_fv - nr_override_val
        nr_refs, nr_locs = _extract_evidence_trace(applied_nr_facts)
        nr_notes = "; ".join(_fact_rationale(f) or _fact_type(f) for f in applied_nr_facts)
        adjustments.append(
            AdjustmentAuditEntry(
                slot="op_non_recurring_strip",
                line_item="Clean Operating Profit",
                raw_value=op_after_fv,
                adjustment_amount=-nr_override_val,
                clean_value=op_after_nr,
                source="official_filing",
                rationale=(
                    f"Official filing non-recurring override (replaced ledger baseline {nr_strip_avg:.2f} "
                    f"without stacking): {nr_notes}."
                ),
                overridden_heuristic=True,
                evidence_refs=nr_refs,
                evidence_locators=nr_locs,
                rule_version=_P1_NORMALIZER_RULE_VERSION,
                replaced_amount=nr_strip_avg,
            )
        )
    else:
        op_after_nr = op_after_fv - nr_strip_avg
        adjustments.append(
            AdjustmentAuditEntry(
                slot="op_non_recurring_strip",
                line_item="Clean Operating Profit",
                raw_value=op_after_fv,
                adjustment_amount=-nr_strip_avg,
                clean_value=op_after_nr,
                source="ledger",
                rationale=(
                    f"Stripped non-recurring gains (subsidies/disposals) across {n_win} PIT period(s)."
                ),
                overridden_heuristic=False,
            )
        )

    op_after_rd = op_after_nr - excess_rd_avg
    adjustments.append(
        AdjustmentAuditEntry(
            slot="op_excess_rd_cap",
            line_item="Clean Operating Profit",
            raw_value=op_after_nr,
            adjustment_amount=-excess_rd_avg,
            clean_value=op_after_rd,
            source="heuristic",
            rationale=(
                f"Expensed excess R&D capitalization above industry median ratio "
                f"({industry_rd_cap_median_ratio:.1%})."
            ),
            overridden_heuristic=False,
        )
    )

    clean_operating_profit = op_after_rd - ar_shortfall_avg
    adjustments.append(
        AdjustmentAuditEntry(
            slot="op_ar_bad_debt_proxy",
            line_item="Clean Operating Profit",
            raw_value=op_after_rd,
            adjustment_amount=-ar_shortfall_avg,
            clean_value=clean_operating_profit,
            source="heuristic",
            rationale=(
                "Deducted bad-debt shortfall proxy where AR/Revenue > 35% and AR growth "
                "materially outpaced revenue growth."
                if ar_shortfall_avg > 0.0
                else "No abnormal receivable deterioration bad-debt shortfall triggered."
            ),
            overridden_heuristic=False,
        )
    )

    clean_nopat = clean_operating_profit * (1.0 - tax_rate)

    # Maintenance Capex
    da_norm = statistics.median([max(0.0, safe_float(p.da, 0.0)) for p in window])
    capex_values = [
        abs(v)
        for p in window
        if (v := finite_float(p.capex)) is not None and v != 0.0
    ]
    if capex_values:
        median_capex = statistics.median(capex_values)
        if da_norm > 0.0:
            capex_ratio_floor = min(median_capex * 0.7, da_norm * 1.25)
            maintenance_capex = min(median_capex, max(da_norm, capex_ratio_floor))
        else:
            maintenance_capex = min(median_capex, median_capex * 0.7)
        adjustments.append(
            AdjustmentAuditEntry(
                slot="maintenance_capex",
                line_item="Maintenance Capex",
                raw_value=median_capex,
                adjustment_amount=maintenance_capex - median_capex,
                clean_value=maintenance_capex,
                source="heuristic",
                rationale=(
                    f"Deterministic maintenance capex = min(median_capex={median_capex:.2f}, "
                    f"max(da={da_norm:.2f}, min(0.7*median_capex, 1.25*da)={min(median_capex * 0.7, da_norm * 1.25) if da_norm > 0.0 else median_capex * 0.7:.2f}))."
                ),
                overridden_heuristic=False,
            )
        )
    else:
        maintenance_capex = da_norm
        adjustments.append(
            AdjustmentAuditEntry(
                slot="maintenance_capex",
                line_item="Maintenance Capex",
                raw_value=0.0,
                adjustment_amount=maintenance_capex,
                clean_value=maintenance_capex,
                source="heuristic",
                rationale=(
                    f"Capex missing across window; defaulted maintenance capex to D&A ({da_norm:.2f})."
                ),
                overridden_heuristic=False,
            )
        )

    # Normalized Net Working Capital Drain (conservative: only positive expansion drains FCF)
    if len(window) >= 2:
        wc_levels = [
            (
                safe_float(p.accounts_receivable, 0.0)
                + safe_float(p.contract_assets, 0.0)
                + safe_float(p.inventory, 0.0)
                + safe_float(p.prepayments, 0.0)
            )
            - (
                safe_float(p.accounts_payable, 0.0)
                + safe_float(p.notes_payable, 0.0)
                + safe_float(p.contract_liabilities, 0.0)
            )
            for p in window
        ]
        wc_deltas = [
            wc_levels[i] - wc_levels[i - 1] for i in range(1, len(wc_levels))
        ]
        normalized_wc_drain = max(0.0, statistics.median(wc_deltas))
    else:
        normalized_wc_drain = 0.0

    fcf_before_wc = clean_nopat + da_norm - maintenance_capex
    clean_fcf = fcf_before_wc - normalized_wc_drain
    adjustments.append(
        AdjustmentAuditEntry(
            slot="working_capital_drain",
            line_item="Clean FCF",
            raw_value=fcf_before_wc,
            adjustment_amount=-normalized_wc_drain,
            clean_value=clean_fcf,
            source="heuristic",
            rationale=(
                "Deducted conservative median positive working capital expansion."
                if normalized_wc_drain > 0.0
                else "No recurring working capital cash drain detected."
            ),
            overridden_heuristic=False,
        )
    )

    # ------------------------------------------------------------------
    # 4. Clean Tangible Equity, Clean Invested Capital, Clean ROIC
    # ------------------------------------------------------------------
    raw_equity = latest.parent_equity
    goodwill = max(0.0, latest.goodwill)
    tangible_after_goodwill = raw_equity - goodwill
    adjustments.append(
        AdjustmentAuditEntry(
            slot="tangible_equity_goodwill",
            line_item="Clean Tangible Equity",
            raw_value=raw_equity,
            adjustment_amount=-goodwill,
            clean_value=tangible_after_goodwill,
            source="ledger",
            rationale="Deducted goodwill from parent equity.",
            overridden_heuristic=False,
        )
    )

    official_asset_raw = _extract_official_facts(
        qualitative_facts, _ASSET_HAIRCUT_FACT_TYPES, effective_as_of
    )
    official_asset_curr, asset_stale = _filter_latest_balance_sheet_facts(
        official_asset_raw, latest_period_end
    )
    if asset_stale:
        notes.append(f"Skipped {asset_stale} stale AR/inventory impairment fact(s) older than {latest_period_end}.")
    official_asset_facts, asset_dups = _deduplicate_official_facts(official_asset_curr)
    if asset_dups:
        notes.append(f"Deduplicated {asset_dups} duplicate official AR/inventory impairment fact(s).")
    latest_ar_shortfall = ar_shortfalls[-1]
    asset_refs: list[str] = []
    asset_locs: list[str] = []
    asset_rule_ver = ""
    asset_replaced: float | None = None
    if official_asset_facts:
        asset_haircut = sum(_fact_net_unprovisioned_amount(f) for f in official_asset_facts)
        asset_source = "official_filing"
        asset_override = True
        asset_refs, asset_locs = _extract_evidence_trace(official_asset_facts)
        asset_rule_ver = _P1_NORMALIZER_RULE_VERSION
        asset_replaced = latest_ar_shortfall
        asset_rationale = (
            "Official filing uncovered AR/inventory impairment haircut (replaced heuristic): "
            + "; ".join(_fact_rationale(f) or _fact_type(f) for f in official_asset_facts)
        )
    elif latest_ar_shortfall > 0.0:
        asset_haircut = latest_ar_shortfall
        asset_source = "heuristic"
        asset_override = False
        asset_rationale = (
            "Applied heuristic excess aging AR haircut to tangible equity."
        )
    else:
        asset_haircut = 0.0
        asset_source = "heuristic"
        asset_override = False
        asset_rationale = "No excess aging AR or inventory haircut required."

    clean_tangible_equity = tangible_after_goodwill - asset_haircut
    adjustments.append(
        AdjustmentAuditEntry(
            slot="tangible_equity_asset_haircut",
            line_item="Clean Tangible Equity",
            raw_value=tangible_after_goodwill,
            adjustment_amount=-asset_haircut,
            clean_value=clean_tangible_equity,
            source=asset_source,
            rationale=asset_rationale,
            overridden_heuristic=asset_override,
            evidence_refs=asset_refs,
            evidence_locators=asset_locs,
            rule_version=asset_rule_ver,
            replaced_amount=asset_replaced,
        )
    )

    raw_invested_capital = clean_tangible_equity + clean_net_debt
    clean_invested_capital = raw_invested_capital
    min_ic_denom = max(1.0, abs(clean_tangible_equity) * _NEAR_ZERO_IC_RATIO)
    if raw_invested_capital <= 0.0 or raw_invested_capital < min_ic_denom:
        clean_roic: float | None = None
        clean_roic_status = "negative_or_near_zero_invested_capital"
        notes.append(
            f"Clean invested capital ({raw_invested_capital:.2f}) is non-positive or near-zero "
            f"(threshold {min_ic_denom:.2f}); Clean ROIC suppressed to prevent denominator overflow."
        )
    else:
        clean_roic = clean_nopat / clean_invested_capital
        clean_roic_status = "ok"

    return NormalizedFinancials(
        clean_unrestricted_cash=clean_unrestricted_cash,
        clean_debt=clean_debt,
        clean_net_debt=clean_net_debt,
        clean_nopat=clean_nopat,
        clean_fcf=clean_fcf,
        clean_invested_capital=clean_invested_capital,
        clean_roic=clean_roic,
        clean_roic_status=clean_roic_status,
        clean_tangible_equity=clean_tangible_equity,
        maintenance_capex=maintenance_capex,
        adjustments=adjustments,
        archetype_supported=True,
        notes=notes,
        normalization_window=normalization_window,
    )
