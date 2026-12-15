from __future__ import annotations

from datetime import date

from equity_valuation_risk.earnings.domain.gates import GateConfig
from equity_valuation_risk.earnings.domain.models import (
    EvaluationOutcome,
    ScoredCandidate,
)
from equity_valuation_risk.earnings.domain.scorer import ExpectationGapScorer
from equity_valuation_risk.earnings.storage.providers import MarketDataProvider
from equity_valuation_risk.earnings.storage.snapshot_store import SnapshotStore


class DailyEarningsGapPipeline:
    def __init__(
        self,
        provider: MarketDataProvider,
        store: SnapshotStore,
        top_n: int = 10,
        mode: str = "full",
        gate_config: GateConfig | None = None,
    ):
        self.provider = provider
        self.store = store
        self.mode = mode
        self.scorer = ExpectationGapScorer(
            enable_forensics=True,
            gate_config=gate_config,
            mode=mode,
        )
        self.top_n = top_n

    def run_full(self, trade_date: date) -> EvaluationOutcome:
        """运行完整日度流水线并返回含 vetoed/below_threshold 的全量评估结果。"""
        events = self.provider.fetch_daily_events(trade_date)
        if not events:
            return EvaluationOutcome()
        self.store.save_daily_snapshots(trade_date, events)
        outcome = self.scorer.evaluate_all(events)
        top_candidates = outcome.passed[: self.top_n]
        self.store.save_daily_signals(
            trade_date,
            top_candidates,
            vetoed=outcome.vetoed,
            below_threshold=outcome.below_threshold,
            mode=self.mode,
        )
        return EvaluationOutcome(
            passed=top_candidates,
            vetoed=outcome.vetoed,
            below_threshold=outcome.below_threshold,
        )

    def run(self, trade_date: date) -> list[ScoredCandidate]:
        """兼容历史接口：返回通过门禁的 Top N 候选列表。"""
        return self.run_full(trade_date).passed
