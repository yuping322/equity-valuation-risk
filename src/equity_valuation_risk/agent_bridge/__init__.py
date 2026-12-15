"""Agent Bridge for InvestigationDossier, PIT-guarded QualitativeFactBundle, and MCP tools."""

from __future__ import annotations

from equity_valuation_risk.agent_bridge.dossier import (
    DOSSIER_SCHEMA_VERSION,
    generate_investigation_dossier,
)
from equity_valuation_risk.agent_bridge.facts_schema import (
    QUALITATIVE_FACT_BUNDLE_SCHEMA,
    SCHEMA_VERSION,
    AccountingFootnoteFact,
    EventFact,
    FactValidationError,
    PITViolationError,
    QualitativeFactBundle,
    SourceTier,
    validate_fact_bundle,
)
from equity_valuation_risk.agent_bridge.mcp_tools import (
    FPE_RESTRICTIONS_SCHEMA_VERSION,
    evr_evaluate_stock,
    evr_export_fpe_restrictions,
    evr_generate_dossier,
    evr_init_research_case,
    evr_render_research_memo,
    evr_run_fqe,
    evr_run_research_qa,
    evr_run_research_workbench,
    evr_submit_facts_and_reevaluate,
    risk_monitor_event_update,
    risk_monitor_scan,
)

__all__ = [
    "DOSSIER_SCHEMA_VERSION",
    "FPE_RESTRICTIONS_SCHEMA_VERSION",
    "QUALITATIVE_FACT_BUNDLE_SCHEMA",
    "SCHEMA_VERSION",
    "AccountingFootnoteFact",
    "EventFact",
    "FactValidationError",
    "PITViolationError",
    "QualitativeFactBundle",
    "SourceTier",
    "evr_evaluate_stock",
    "evr_export_fpe_restrictions",
    "evr_generate_dossier",
    "evr_init_research_case",
    "evr_render_research_memo",
    "evr_run_fqe",
    "evr_run_research_qa",
    "evr_run_research_workbench",
    "evr_submit_facts_and_reevaluate",
    "generate_investigation_dossier",
    "risk_monitor_event_update",
    "risk_monitor_scan",
    "validate_fact_bundle",
]
