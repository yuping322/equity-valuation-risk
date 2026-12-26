"""Research orchestration, gap contracts, thesis monitoring, versioned snapshots, and event store."""

from .case_inputs import (
    build_locked_forecast_comparisons,
    evaluate_case_assumptions,
    load_case_assumptions,
    load_case_qualitative_facts,
)
from .event_store import (
    ProcessEventResult,
    ResearchEventStore,
    check_data_readiness,
    make_event_key,
)
from .gaps import (
    DataGap,
    ModuleStatus,
    ResearchModuleResult,
    load_research_rules,
    validate_data_gap,
)
from .monitoring import (
    IndicatorObservation,
    ObservationOutcome,
    ThesisEvaluationResult,
    ThesisIndicator,
    ThesisRecord,
    evaluate_thesis_against_ledger,
    evaluate_thesis_indicator,
    extract_observations_from_ledger,
    extract_period_metric,
    record_thesis_decision,
)
from .price_refresh import refresh_case_prices
from .review import (
    LockedForecastComparison,
    collect_review_checklist,
    generate_review_checklist,
    render_one_page_summary_zh,
    render_review_checklist_markdown,
)
from .snapshot import (
    SCHEMA_VERSION,
    ResearchRequest,
    ResearchSnapshot,
    build_research_snapshot,
    compute_input_digest,
    compute_restatement_diff,
    compute_run_key,
    write_snapshot_atomic,
)

__all__ = [
    "SCHEMA_VERSION",
    "DataGap",
    "IndicatorObservation",
    "LockedForecastComparison",
    "ModuleStatus",
    "ObservationOutcome",
    "ProcessEventResult",
    "ResearchEventStore",
    "ResearchModuleResult",
    "ResearchRequest",
    "ResearchSnapshot",
    "ThesisEvaluationResult",
    "ThesisIndicator",
    "ThesisRecord",
    "build_locked_forecast_comparisons",
    "build_research_snapshot",
    "check_data_readiness",
    "collect_review_checklist",
    "compute_input_digest",
    "compute_restatement_diff",
    "compute_run_key",
    "evaluate_case_assumptions",
    "evaluate_thesis_against_ledger",
    "evaluate_thesis_indicator",
    "extract_observations_from_ledger",
    "extract_period_metric",
    "generate_review_checklist",
    "load_case_assumptions",
    "load_case_qualitative_facts",
    "load_research_rules",
    "make_event_key",
    "record_thesis_decision",
    "refresh_case_prices",
    "render_one_page_summary_zh",
    "render_review_checklist_markdown",
    "validate_data_gap",
    "write_snapshot_atomic",
]
