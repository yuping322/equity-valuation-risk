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
from equity_valuation_risk.deep_research.seven_track_screener import (
    ALL_SEVEN_TRACKS,
    TRACK_A_DEEP_VALUE,
    TRACK_C2_GARP_GROWTH,
    TRACK_E_NET_CASH_FLOOR,
    TRACK_F_HIGH_RD_MOAT,
    TRACK_G_CASH_COW,
    TRACK_I_WC_KING,
    TRACK_J_FORTRESS_COMPOUNDER,
    SevenTrackCandidateInput,
    SevenTrackConfig,
    evaluate_evr_clean_base,
    format_seven_track_csv,
    format_seven_track_json,
    screen_seven_tracks,
)
from equity_valuation_risk.deep_research.source_authority import (
    SourceAuditResult,
    SourceAuthorityTier,
    SourceClassification,
    audit_case_sources,
    classify_source_url,
)

__all__ = [
    "ALL_SEVEN_TRACKS",
    "MANDATORY_RED_TEAM_DIMENSIONS",
    "TRACK_A_DEEP_VALUE",
    "TRACK_C2_GARP_GROWTH",
    "TRACK_E_NET_CASH_FLOOR",
    "TRACK_F_HIGH_RD_MOAT",
    "TRACK_G_CASH_COW",
    "TRACK_I_WC_KING",
    "TRACK_J_FORTRESS_COMPOUNDER",
    "ICRankedCandidate",
    "QuarterlyDriftAlert",
    "QuarterlyPoint",
    "RedTeamChallenge",
    "RedTeamMemo",
    "ResearchCase",
    "SevenTrackCandidateInput",
    "SevenTrackConfig",
    "SourceAuditResult",
    "SourceAuthorityTier",
    "SourceClassification",
    "audit_case_sources",
    "classify_source_url",
    "detect_quarterly_drift",
    "evaluate_case_for_ic",
    "evaluate_evr_clean_base",
    "evaluate_fqe",
    "evaluate_red_team_gate",
    "extract_quarterly_drift_from_ledger",
    "format_seven_track_csv",
    "format_seven_track_json",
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
    "screen_seven_tracks",
    "seed_cpe_from_ledgers",
]
