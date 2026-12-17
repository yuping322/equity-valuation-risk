"""Research orchestration, gap contracts, thesis monitoring, versioned snapshots, and event store."""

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
    evaluate_thesis_indicator,
)
from .review import (
    LockedForecastComparison,
    generate_review_checklist,
    render_one_page_summary_zh,
)
from .snapshot import (
    SCHEMA_VERSION,
    ResearchRequest,
    ResearchSnapshot,
    build_research_snapshot,
    compute_input_digest,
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
    "build_research_snapshot",
    "check_data_readiness",
    "compute_input_digest",
    "compute_run_key",
    "evaluate_thesis_indicator",
    "generate_review_checklist",
    "load_research_rules",
    "make_event_key",
    "render_one_page_summary_zh",
    "validate_data_gap",
    "write_snapshot_atomic",
]
