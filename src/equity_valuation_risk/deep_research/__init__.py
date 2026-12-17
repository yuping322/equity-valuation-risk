"""Subjective deep research workbench (FQE, CPE, QA, Red-Team, and unified EVR orchestration)."""

from __future__ import annotations

from equity_valuation_risk.deep_research.bridge import (
    ledger_to_fqe_facts,
    run_research_workbench,
)
from equity_valuation_risk.deep_research.case import (
    ResearchCase,
    init_case,
    load_manifest,
    record_module_status,
    resolve_case_dir,
)
from equity_valuation_risk.deep_research.cpe import scaffold_cpe, seed_cpe_from_ledgers
from equity_valuation_risk.deep_research.fqe import evaluate_fqe, run_fqe
from equity_valuation_risk.deep_research.ic_portfolio_ranker import (
    ICRankedCandidate,
    evaluate_case_for_ic,
    rank_ic_portfolio,
)
from equity_valuation_risk.deep_research.qa import run_qa
from equity_valuation_risk.deep_research.quarterly_drift import (
    QuarterlyDriftAlert,
    QuarterlyPoint,
    detect_quarterly_drift,
    extract_quarterly_drift_from_ledger,
)
from equity_valuation_risk.deep_research.red_team import (
    MANDATORY_RED_TEAM_DIMENSIONS,
    RedTeamChallenge,
    RedTeamMemo,
    evaluate_red_team_gate,
)
from equity_valuation_risk.deep_research.source_authority import (
    SourceAuditResult,
    SourceAuthorityTier,
    SourceClassification,
    audit_case_sources,
    classify_source_url,
)

__all__ = [
    "MANDATORY_RED_TEAM_DIMENSIONS",
    "ICRankedCandidate",
    "QuarterlyDriftAlert",
    "QuarterlyPoint",
    "RedTeamChallenge",
    "RedTeamMemo",
    "ResearchCase",
    "SourceAuditResult",
    "SourceAuthorityTier",
    "SourceClassification",
    "audit_case_sources",
    "classify_source_url",
    "detect_quarterly_drift",
    "evaluate_case_for_ic",
    "evaluate_fqe",
    "evaluate_red_team_gate",
    "extract_quarterly_drift_from_ledger",
    "init_case",
    "ledger_to_fqe_facts",
    "load_manifest",
    "rank_ic_portfolio",
    "record_module_status",
    "resolve_case_dir",
    "run_fqe",
    "run_qa",
    "run_research_workbench",
    "scaffold_cpe",
    "seed_cpe_from_ledgers",
]
