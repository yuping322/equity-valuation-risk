"""Pure deterministic dividend sustainability and capital allocation anti-trap rules.

Standard-library only module (zero external or I/O dependencies).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from equity_valuation_risk.common.numerics import safe_float, safe_int


def _safe_div(num: float | None, den: float | None) -> float | None:
    if num is None or den is None or den == 0.0:
        return None
    val = num / den
    return val if math.isfinite(val) else None


@dataclass(frozen=True)
class AnnualCapitalFlowPoint:
    """Single fiscal-year capital allocation and balance-sheet resilience snapshot."""

    fiscal_year: int
    operating_cash_flow: float | None
    capex: float | None  # Positive cash outflow convention
    cash_dividends_paid: float | None
    net_profit_parent: float | None
    total_debt: float | None
    short_term_debt: float | None
    cash_and_equivalents: float | None
    shares_outstanding: float | None
    buyback_amount: float | None = None
    equity_financing_amount: float | None = None

    @property
    def free_cash_flow(self) -> float | None:
        if self.operating_cash_flow is None or self.capex is None:
            return None
        return self.operating_cash_flow - self.capex


@dataclass(frozen=True)
class CapitalAllocationAlert:
    """Transparent hard-warning alert emitted by dividend quality checks."""

    code: str
    severity: str
    message: str
    evidence: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "evidence": self.evidence,
        }


@dataclass(frozen=True)
class DividendQualityReport:
    """Structured capital allocation and dividend sustainability assessment."""

    years_evaluated: tuple[int, ...]
    latest_fcf: float | None
    latest_fcf_dividend_coverage: float | None
    cumulative_3y_fcf_dividend_coverage: float | None
    latest_payout_ratio: float | None
    consecutive_dividend_years: int
    latest_cash_to_short_debt: float | None
    share_dilution_rate: float | None
    alerts: tuple[CapitalAllocationAlert, ...]
    notes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "years_evaluated": list(self.years_evaluated),
            "latest_fcf": self.latest_fcf,
            "latest_fcf_dividend_coverage": self.latest_fcf_dividend_coverage,
            "cumulative_3y_fcf_dividend_coverage": self.cumulative_3y_fcf_dividend_coverage,
            "latest_payout_ratio": self.latest_payout_ratio,
            "consecutive_dividend_years": self.consecutive_dividend_years,
            "latest_cash_to_short_debt": self.latest_cash_to_short_debt,
            "share_dilution_rate": self.share_dilution_rate,
            "alerts": [a.to_dict() for a in self.alerts],
            "notes": list(self.notes),
        }


def evaluate_dividend_quality(
    points: Sequence[AnnualCapitalFlowPoint],
    *,
    rules: dict[str, Any] | None = None,
) -> DividendQualityReport:
    """Evaluate dividend sustainability and capital allocation anti-trap rules."""
    cfg = rules or {}
    min_3y_cov = safe_float(cfg.get("min_3y_fcf_dividend_coverage"), 1.0)
    min_payout_trigger = safe_float(cfg.get("min_payout_ratio_trigger"), 0.50)
    neg_fcf_streak_req = safe_int(cfg.get("consecutive_negative_fcf_years"), 2)
    min_prior_streak = safe_int(cfg.get("min_prior_streak_years"), 3)
    cut_drop_threshold = safe_float(cfg.get("cut_drop_threshold"), 0.40)

    ordered = sorted(points, key=lambda p: p.fiscal_year)
    if not ordered:
        return DividendQualityReport(
            years_evaluated=(),
            latest_fcf=None,
            latest_fcf_dividend_coverage=None,
            cumulative_3y_fcf_dividend_coverage=None,
            latest_payout_ratio=None,
            consecutive_dividend_years=0,
            latest_cash_to_short_debt=None,
            share_dilution_rate=None,
            alerts=(),
            notes=("No fiscal year observations provided.",),
        )

    latest = ordered[-1]
    notes: list[str] = []
    alerts: list[CapitalAllocationAlert] = []

    latest_fcf = latest.free_cash_flow
    latest_fcf_cov = (
        _safe_div(latest_fcf, latest.cash_dividends_paid)
        if latest.cash_dividends_paid is not None and latest.cash_dividends_paid > 0
        else None
    )

    if latest.net_profit_parent is not None and latest.net_profit_parent <= 0:
        latest_payout = None
        notes.append("Latest net_profit_parent is non-positive; payout ratio suppressed to avoid distortion.")
    else:
        latest_payout = _safe_div(latest.cash_dividends_paid, latest.net_profit_parent)

    # Consecutive dividend years counting backward from latest
    streak = 0
    for pt in reversed(ordered):
        if pt.cash_dividends_paid is not None and pt.cash_dividends_paid > 0:
            streak += 1
        else:
            break

    # 3-year cumulative FCF / dividends
    recent_3 = ordered[-3:]
    cum_3y_cov: float | None = None
    if len(recent_3) >= 2 and all(p.free_cash_flow is not None and p.cash_dividends_paid is not None for p in recent_3):
        sum_fcf = sum(safe_float(p.free_cash_flow, 0.0) for p in recent_3)
        sum_div = sum(safe_float(p.cash_dividends_paid, 0.0) for p in recent_3)
        if sum_div > 0:
            cum_3y_cov = _safe_div(sum_fcf, sum_div)

    latest_cash_short = (
        _safe_div(latest.cash_and_equivalents, latest.short_term_debt)
        if latest.short_term_debt is not None and latest.short_term_debt > 0
        else None
    )

    share_dilution_rate: float | None = None
    if len(ordered) >= 2 and ordered[0].shares_outstanding and latest.shares_outstanding:
        share_dilution_rate = _safe_div(
            latest.shares_outstanding - ordered[0].shares_outstanding,
            ordered[0].shares_outstanding,
        )

    # Rule 1: Weak 3Y cumulative FCF dividend coverage alongside high payout
    if (
        cum_3y_cov is not None
        and cum_3y_cov < min_3y_cov
        and latest_payout is not None
        and latest_payout > min_payout_trigger
    ):
        alerts.append(
            CapitalAllocationAlert(
                code="weak_fcf_dividend_coverage",
                severity="high",
                message="3Y cumulative FCF fails to cover cash dividends despite elevated payout ratio.",
                evidence={
                    "cumulative_3y_fcf_dividend_coverage": round(cum_3y_cov, 4),
                    "latest_payout_ratio": round(latest_payout, 4),
                },
            )
        )

    # Rule 2: Financing-funded dividend trap
    if len(ordered) >= neg_fcf_streak_req:
        tail = ordered[-neg_fcf_streak_req:]
        all_neg_fcf_with_div = all(
            p.free_cash_flow is not None
            and p.free_cash_flow < 0
            and p.cash_dividends_paid is not None
            and p.cash_dividends_paid > 0
            for p in tail
        )
        debt_increased = (
            tail[0].total_debt is not None
            and tail[-1].total_debt is not None
            and tail[-1].total_debt > tail[0].total_debt
        )
        if all_neg_fcf_with_div and debt_increased:
            alerts.append(
                CapitalAllocationAlert(
                    code="financing_funded_dividend",
                    severity="critical",
                    message="Cash dividends sustained across consecutive negative-FCF years while total debt increased.",
                    evidence={
                        "window_years": [p.fiscal_year for p in tail],
                        "fcf_series": [p.free_cash_flow for p in tail],
                        "debt_start": tail[0].total_debt,
                        "debt_end": tail[-1].total_debt,
                    },
                )
            )

    # Rule 3: Sharp dividend cut (>40% YoY) after 3+ year streak
    if len(ordered) >= min_prior_streak + 1:
        prior = ordered[:-1]
        prior_streak = 0
        for pt in reversed(prior):
            if pt.cash_dividends_paid is not None and pt.cash_dividends_paid > 0:
                prior_streak += 1
            else:
                break
        prev_div = prior[-1].cash_dividends_paid
        curr_div = latest.cash_dividends_paid
        if prior_streak >= min_prior_streak and prev_div and prev_div > 0 and curr_div is not None:
            drop_pct = (prev_div - curr_div) / prev_div
            if drop_pct > cut_drop_threshold:
                alerts.append(
                    CapitalAllocationAlert(
                        code="sharp_dividend_cut",
                        severity="medium",
                        message="Sharp single-year dividend cut following a multi-year uninterrupted dividend streak.",
                        evidence={
                            "prior_streak_years": prior_streak,
                            "prior_dividend": prev_div,
                            "latest_dividend": curr_div,
                            "drop_pct": round(drop_pct, 4),
                        },
                    )
                )

    # Rule 4: Short-term debt pressure diverging from sticky dividends
    if len(ordered) >= 2:
        prev = ordered[-2]
        prev_cash_short = (
            _safe_div(prev.cash_and_equivalents, prev.short_term_debt)
            if prev.short_term_debt is not None and prev.short_term_debt > 0
            else None
        )
        div_sticky = (
            prev.cash_dividends_paid is not None
            and latest.cash_dividends_paid is not None
            and latest.cash_dividends_paid >= prev.cash_dividends_paid > 0
        )
        if (
            latest_cash_short is not None
            and prev_cash_short is not None
            and latest_cash_short < 1.0
            and latest_cash_short < prev_cash_short
            and div_sticky
        ):
            alerts.append(
                CapitalAllocationAlert(
                    code="short_debt_dividend_divergence",
                    severity="high",
                    message="Cash-to-short-term-debt buffer deteriorated below 1.0x while cash dividends did not contract.",
                    evidence={
                        "prior_cash_to_short_debt": round(prev_cash_short, 4),
                        "latest_cash_to_short_debt": round(latest_cash_short, 4),
                        "latest_dividend": latest.cash_dividends_paid,
                    },
                )
            )

    return DividendQualityReport(
        years_evaluated=tuple(p.fiscal_year for p in ordered),
        latest_fcf=latest_fcf,
        latest_fcf_dividend_coverage=latest_fcf_cov,
        cumulative_3y_fcf_dividend_coverage=cum_3y_cov,
        latest_payout_ratio=latest_payout,
        consecutive_dividend_years=streak,
        latest_cash_to_short_debt=latest_cash_short,
        share_dilution_rate=share_dilution_rate,
        alerts=tuple(alerts),
        notes=tuple(notes),
    )


__all__ = [
    "AnnualCapitalFlowPoint",
    "CapitalAllocationAlert",
    "DividendQualityReport",
    "evaluate_dividend_quality",
]
