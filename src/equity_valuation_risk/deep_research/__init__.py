"""Subjective deep research workbench (FQE, CPE, QA, and unified EVR orchestration)."""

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
from equity_valuation_risk.deep_research.qa import run_qa

__all__ = [
    "ResearchCase",
    "evaluate_fqe",
    "init_case",
    "ledger_to_fqe_facts",
    "load_manifest",
    "record_module_status",
    "resolve_case_dir",
    "run_fqe",
    "run_qa",
    "run_research_workbench",
    "scaffold_cpe",
    "seed_cpe_from_ledgers",
]
