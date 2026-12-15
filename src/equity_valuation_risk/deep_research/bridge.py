"""Unified subjective research orchestrator and EVR-to-DeepResearch bridges.

``deep_research`` acts as the unified research workbench entry point while
preserving complete independence of every underlying EVR module (``core``,
``forensics``, ``risk_monitor``, ``valuation``, ``fqe``, ``cpe``, ``qa``).
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

from equity_valuation_risk.agent_bridge.dossier import generate_investigation_dossier
from equity_valuation_risk.core.ledger import (
    AuditOpinionType,
    CanonicalFinancialLedger,
    FinancialPeriod,
)
from equity_valuation_risk.core.pipeline import evaluate_ledger
from equity_valuation_risk.deep_research.case import (
    ResearchCase,
    init_case,
    record_module_status,
)
from equity_valuation_risk.deep_research.cpe import scaffold_cpe, seed_cpe_from_ledgers
from equity_valuation_risk.deep_research.fqe import run_fqe
from equity_valuation_risk.deep_research.qa import run_qa


def _ensure_ledger(obj: CanonicalFinancialLedger | dict[str, Any]) -> CanonicalFinancialLedger:
    if isinstance(obj, CanonicalFinancialLedger):
        return obj
    if isinstance(obj, dict):
        return CanonicalFinancialLedger.from_dict(obj)
    raise TypeError(f"Expected CanonicalFinancialLedger or dict, got {type(obj).__name__}")


def _map_audit_opinion(opinion: AuditOpinionType | str) -> str:
    val = opinion.value if isinstance(opinion, AuditOpinionType) else str(opinion)
    mapping = {
        "STANDARD_UNQUALIFIED": "unqualified",
        "UNQUALIFIED_WITH_EMPHASIS": "emphasis_of_matter",
        "QUALIFIED": "qualified",
        "ADVERSE": "adverse",
        "DISCLAIMER": "disclaimer",
    }
    return mapping.get(val.strip().upper(), "unqualified")


def _period_to_fqe_dict(period: FinancialPeriod) -> dict[str, Any]:
    cash_val = period.monetary_funds if period.monetary_funds else period.cash_and_equivalents_end
    st_debt = period.short_term_debt + period.noncurrent_liab_1y
    total_debt = (
        st_debt
        + period.long_term_debt
        + period.bonds_payable
        + period.lease_liabilities
    )
    return {
        "period": period.report_period,
        "revenue": period.revenue,
        "net_income": period.net_profit_parent,
        "operating_cash_flow": period.ocf,
        "capex": abs(period.capex),
        "cash": cash_val,
        "accounts_receivable": period.accounts_receivable,
        "inventory": period.inventory,
        "goodwill": period.goodwill,
        "total_debt": total_debt,
        "short_term_debt": st_debt,
        "equity": period.parent_equity,
        "total_assets": period.total_assets,
        "source": f"EVR CanonicalFinancialLedger (published {period.published_date or period.known_at})",
    }


def ledger_to_fqe_facts(
    ledger: CanonicalFinancialLedger | dict[str, Any],
    *,
    decision_at: str | None = None,
    currency: str = "CNY",
    unit: str = "raw",
    manual_adjustments: list[dict[str, Any]] | None = None,
    annual_only: bool = True,
) -> dict[str, Any]:
    """Convert an EVR ``CanonicalFinancialLedger`` into an FQE ``financial_facts.json`` payload."""
    canonical = _ensure_ledger(ledger)
    eff_as_of = decision_at or canonical.as_of or date.today().isoformat()
    periods = canonical.pit_periods(eff_as_of) if eff_as_of else sorted(
        canonical.periods, key=lambda p: p.report_period
    )
    if not periods:
        raise ValueError(
            f"No PIT-eligible financial periods found for {canonical.symbol} as of {eff_as_of}"
        )
    if annual_only:
        annual_periods = [p for p in periods if str(p.report_period).endswith("-12-31")]
        if len(annual_periods) >= 2:
            periods = annual_periods

    latest = periods[-1]
    gov = canonical.governance
    has_restatement = any(
        abs(p.restatement_net_profit_diff) > 0 or abs(p.restatement_equity_diff) > 0
        for p in periods[-5:]
    )
    has_inquiry = bool(gov.inquiry_letters or gov.regulatory_measures)
    pledge_flag = gov.pledge_ratio_pct >= 30.0 or gov.pledge_near_liquidation_pct > 0.0

    clean_ticker = canonical.symbol.split(".")[0].strip() if canonical.symbol else canonical.instrument_id
    return {
        "company": canonical.name or clean_ticker,
        "ticker": clean_ticker,
        "instrument_id": canonical.instrument_id,
        "as_of_date": eff_as_of,
        "currency": currency,
        "unit": unit,
        "source": ", ".join(canonical.data_sources) if canonical.data_sources else "EVR CanonicalFinancialLedger",
        "periods": [_period_to_fqe_dict(p) for p in periods],
        "governance": {
            "audit_opinion": _map_audit_opinion(latest.audit_opinion),
            "restatement_in_last_5y": has_restatement,
            "cfo_turnover_in_last_3y": False,
            "regulatory_inquiry_in_last_3y": has_inquiry,
            "related_party_transactions_flag": False,
            "equity_pledge_flag": pledge_flag,
        },
        "one_off_adjustments": list(manual_adjustments or []),
    }


def run_research_workbench(
    *,
    ticker: str | None = None,
    company_name: str = "",
    as_of_date: str | None = None,
    case_dir: str | Path | None = None,
    base_dir: str | Path | None = None,
    ledger: CanonicalFinancialLedger | dict[str, Any] | None = None,
    qualitative_facts: dict[str, Any] | None = None,
    fqe_input_path: str | Path | None = None,
    fqe_rules_path: str | Path | None = None,
    manual_adjustments: list[dict[str, Any]] | None = None,
    peer_ledgers: list[CanonicalFinancialLedger | dict[str, Any]] | None = None,
    run_evr_core: bool = True,
    run_fqe_engine: bool = True,
    init_cpe_scaffold: bool = False,
    run_qa_audit: bool = True,
    skip_cpe_in_qa: bool = False,
    render_memo: bool = False,
) -> dict[str, Any]:
    """Unified subjective research workbench entry point.

    Orchestrates independent modules into a single Research Case workspace while
    allowing each module to be toggled on or off independently.
    """
    canonical: CanonicalFinancialLedger | None = _ensure_ledger(ledger) if ledger is not None else None
    fqe_payload: dict[str, Any] | None = None
    if fqe_input_path is not None:
        fqe_payload = json.loads(Path(fqe_input_path).read_text(encoding="utf-8"))

    resolved_ticker = (
        ticker
        or (canonical.symbol if canonical is not None else None)
        or (fqe_payload.get("ticker") if isinstance(fqe_payload, dict) else None)
        or (fqe_payload.get("company") if isinstance(fqe_payload, dict) else None)
        or "unknown"
    )
    resolved_name = (
        company_name
        or (canonical.name if canonical is not None else "")
        or (str(fqe_payload.get("company") or "") if isinstance(fqe_payload, dict) else "")
        or str(resolved_ticker)
    )
    resolved_as_of = (
        as_of_date
        or (canonical.as_of if canonical is not None else None)
        or (str(fqe_payload.get("as_of_date") or "") if isinstance(fqe_payload, dict) else None)
        or date.today().isoformat()
    )

    case: ResearchCase = init_case(
        str(resolved_ticker),
        company_name=resolved_name,
        as_of_date=resolved_as_of,
        base_dir=base_dir,
        case_dir=case_dir,
    )

    results: dict[str, Any] = {
        "case_dir": str(case.root),
        "subject": {
            "ticker": str(resolved_ticker),
            "name": resolved_name,
            "as_of_date": resolved_as_of,
        },
        "modules": {},
    }

    # 1. Optional EVR deterministic 3-stage core pipeline + investigation dossier
    evr_verdict_dict: dict[str, Any] | None = None
    if canonical is not None and run_evr_core:
        case.evr_ledger_path.write_text(
            json.dumps(canonical.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        verdict = evaluate_ledger(
            canonical,
            qualitative_facts=qualitative_facts,
            decision_at=resolved_as_of,
        )
        evr_verdict_dict = verdict.to_dict()
        dossier = generate_investigation_dossier(canonical, verdict)

        case.evr_verdict_path.write_text(
            json.dumps(evr_verdict_dict, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        case.evr_dossier_path.write_text(
            json.dumps(dossier, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        record_module_status(
            case.root,
            "evr_core",
            status="completed",
            artifacts={
                "ledger": str(case.evr_ledger_path),
                "verdict": str(case.evr_verdict_path),
                "dossier": str(case.evr_dossier_path),
            },
            summary={
                "quant_gate": evr_verdict_dict.get("quant_only_gate", {}).get("action"),
                "augmented_gate": evr_verdict_dict.get("augmented_gate", {}).get("action"),
                "trigger_count": len(dossier.get("quantitative_triggers") or []),
            },
        )
        results["modules"]["evr_core"] = {
            "verdict": evr_verdict_dict,
            "dossier": dossier,
        }

    # 2. Optional FQE engine
    if run_fqe_engine:
        if fqe_payload is None and canonical is not None:
            fqe_payload = ledger_to_fqe_facts(
                canonical,
                decision_at=resolved_as_of,
                manual_adjustments=manual_adjustments,
            )
        if fqe_payload is not None:
            fqe_res = run_fqe(
                payload=fqe_payload,
                case_dir=case.root,
                rules_path=fqe_rules_path,
            )
            results["modules"]["fqe"] = fqe_res["verdict"]

    # 3. Optional CPE scaffolding or peer seeding
    if peer_ledgers and canonical is not None:
        seed_res = seed_cpe_from_ledgers(
            case.root,
            canonical,
            peer_ledgers,
            as_of_date=resolved_as_of,
        )
        results["modules"]["cpe"] = seed_res
    elif init_cpe_scaffold:
        paths = scaffold_cpe(
            case.root,
            ticker=str(resolved_ticker),
            company_name=resolved_name,
            as_of_date=resolved_as_of,
            overwrite=False,
        )
        results["modules"]["cpe"] = {k: str(v) for k, v in paths.items()}

    # 4. Optional Deep Research QA (automatically cross-checks EVR verdict if present)
    if run_qa_audit and case.fq_verdict_path.exists():
        qa_report = run_qa(
            case.root,
            skip_cpe=skip_cpe_in_qa,
            evr_verdict=evr_verdict_dict,
            write_report=True,
        )
        results["modules"]["qa"] = qa_report

    # 5. Optional IC Memo Markdown rendering
    if render_memo:
        from equity_valuation_risk.presentation.research_memo import render_case_memo

        memo_text = render_case_memo(case.root, out_path=case.ic_memo_path, write_file=True)
        record_module_status(
            case.root,
            "memo",
            status="completed",
            artifacts={"ic_memo": str(case.ic_memo_path)},
            summary={"char_count": len(memo_text)},
        )
        results["modules"]["memo"] = {
            "path": str(case.ic_memo_path),
            "char_count": len(memo_text),
        }

    return results
