"""Core deterministic 3-stage evaluation pipeline (M2).

Zero-pollution rule: imports ONLY from Python stdlib and
``equity_valuation_risk.core.*``. Never imports presentation, providers,
agent_bridge, exporters, benchmarks, matplotlib, requests, mcp, or akshare.
"""

from __future__ import annotations

from typing import Any

from equity_valuation_risk.core.expectations.base_rates import BaseRateTable
from equity_valuation_risk.core.expectations.engine import evaluate_expectations
from equity_valuation_risk.core.gate.engine import evaluate_gate
from equity_valuation_risk.core.ledger import CanonicalFinancialLedger, period_sort_key
from equity_valuation_risk.core.normalizer.engine import normalize_ledger
from equity_valuation_risk.core.verdict import FundamentalVerdict


def _ensure_ledger(ledger: CanonicalFinancialLedger | dict[str, Any]) -> CanonicalFinancialLedger:
    if isinstance(ledger, CanonicalFinancialLedger):
        return ledger
    if isinstance(ledger, dict):
        return CanonicalFinancialLedger.from_dict(ledger)
    raise TypeError(
        f"Expected CanonicalFinancialLedger or dict, got {type(ledger).__name__}"
    )


def evaluate_ledger(
    ledger: CanonicalFinancialLedger | dict[str, Any],
    qualitative_facts: dict[str, Any] | None = None,
    decision_at: str | None = None,
    base_rate_table: BaseRateTable | None = None,
    fixed_wacc: float | None = None,
) -> FundamentalVerdict:
    """Run the deterministic 3-stage fundamental evaluation pipeline.

    Stage 1: Risk & Forensics Gate (dual-track quant_only_gate vs augmented_gate).
    Stage 2: Forensic Accounting Normalization (clean cash/debt/NOPAT/FCF/ROIC).
    Stage 3: Expectations & Floor Valuation (Asset floor, EPV, Reverse DCF, Base Rate).
    """
    canonical = _ensure_ledger(ledger)
    eff_decision_at = decision_at or canonical.as_of

    # Stage 1: Gate (dual-track)
    quant_only_gate, augmented_gate = evaluate_gate(
        canonical,
        qualitative_facts=qualitative_facts,
        decision_at=eff_decision_at,
    )

    # Stage 2: Forensic Accounting Normalization
    normalized = normalize_ledger(
        canonical,
        qualitative_facts=qualitative_facts,
        decision_at=eff_decision_at,
    )

    # Stage 3: Expectations & Floor Valuation
    expectations = evaluate_expectations(
        canonical,
        normalized,
        augmented_gate,
        base_rate_table=base_rate_table,
        decision_at=eff_decision_at,
        fixed_wacc=fixed_wacc,
        allow_owner_earnings_fallback=True,
    )

    pit_periods = (
        canonical.pit_periods(eff_decision_at)
        if eff_decision_at
        else sorted(canonical.periods, key=lambda p: period_sort_key(p.report_period))
    )
    latest_report_period = pit_periods[-1].report_period if pit_periods else None

    blocked_metrics = list(normalized.normalization_window.get("blocked_metrics", []))
    for m in expectations.blocked_metrics:
        if m not in blocked_metrics:
            blocked_metrics.append(m)
    lineage_warnings = list(normalized.normalization_window.get("warnings", []))

    data_lineage: dict[str, Any] = {
        "as_of": canonical.as_of,
        "decision_at": eff_decision_at,
        "data_sources": list(canonical.data_sources),
        "period_count": len(pit_periods),
        "latest_report_period": latest_report_period,
        "has_qualitative_facts": bool(qualitative_facts),
        "normalization_window": dict(normalized.normalization_window),
        "blocked_metrics": blocked_metrics,
        "warnings": lineage_warnings,
    }

    archetype_str = (
        canonical.archetype.value
        if hasattr(canonical.archetype, "value")
        else str(canonical.archetype)
    )

    verdict = FundamentalVerdict(
        instrument_id=canonical.instrument_id,
        symbol=canonical.symbol,
        name=canonical.name,
        as_of=canonical.as_of,
        decision_at=eff_decision_at,
        archetype=archetype_str,
        quant_only_gate=quant_only_gate,
        augmented_gate=augmented_gate,
        normalized=normalized,
        expectations=expectations,
        data_lineage=data_lineage,
    )
    verdict.deterministic_hash = verdict.compute_hash()
    return verdict


def evaluate_batch(
    ledgers: list[CanonicalFinancialLedger | dict[str, Any]],
    facts_by_symbol: dict[str, dict[str, Any]] | None = None,
    decision_at: str | None = None,
    base_rate_table: BaseRateTable | None = None,
) -> list[FundamentalVerdict]:
    """Evaluate a batch of ledgers deterministically."""
    results: list[FundamentalVerdict] = []
    for item in ledgers:
        canonical = _ensure_ledger(item)
        facts: dict[str, Any] | None = None
        if facts_by_symbol is not None:
            facts = facts_by_symbol.get(canonical.symbol)
            if facts is None:
                facts = facts_by_symbol.get(canonical.instrument_id)
        verdict = evaluate_ledger(
            canonical,
            qualitative_facts=facts,
            decision_at=decision_at,
            base_rate_table=base_rate_table,
        )
        results.append(verdict)
    return results


def evaluate_with_provider(
    symbol: str,
    as_of: str,
    provider: Any,
    qualitative_facts: dict[str, Any] | None = None,
    decision_at: str | None = None,
) -> FundamentalVerdict:
    """Fetch a ledger via a duck-typed provider and run ``evaluate_ledger``.

    The provider must expose ``fetch_ledger(symbol, as_of)``. Duck-typing keeps
    ``core/pipeline.py`` decoupled from ``providers/`` and network libraries.
    """
    ledger = provider.fetch_ledger(symbol, as_of)
    return evaluate_ledger(
        ledger,
        qualitative_facts=qualitative_facts,
        decision_at=decision_at or as_of,
    )
