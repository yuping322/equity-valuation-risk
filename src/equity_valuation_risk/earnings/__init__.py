"""Earnings expectation-gap research engine for subjective fundamental analysis."""

from __future__ import annotations

from equity_valuation_risk.earnings.application.daily_pipeline import (
    DailyEarningsGapPipeline,
)
from equity_valuation_risk.earnings.application.oos_backtester import OOSBacktester
from equity_valuation_risk.earnings.domain.forensics_adapter import ForensicsAdapter
from equity_valuation_risk.earnings.domain.gates import FailureModeGates, GateConfig
from equity_valuation_risk.earnings.domain.models import (
    EarningsEventSnapshot,
    EvaluationOutcome,
    GateAction,
    GateResult,
    RejectedEvent,
    ScoredCandidate,
)
from equity_valuation_risk.earnings.domain.scorer import ExpectationGapScorer
from equity_valuation_risk.earnings.storage.lixinger_provider import (
    LixingerEarningsProvider,
)
from equity_valuation_risk.earnings.storage.local_file_provider import (
    LocalFileProvider,
    load_snapshots_from_file,
)
from equity_valuation_risk.earnings.storage.snapshot_store import SnapshotStore

__all__ = [
    "DailyEarningsGapPipeline",
    "EarningsEventSnapshot",
    "EvaluationOutcome",
    "ExpectationGapScorer",
    "FailureModeGates",
    "ForensicsAdapter",
    "GateAction",
    "GateConfig",
    "GateResult",
    "LixingerEarningsProvider",
    "LocalFileProvider",
    "OOSBacktester",
    "RejectedEvent",
    "ScoredCandidate",
    "SnapshotStore",
    "load_snapshots_from_file",
]
