from __future__ import annotations

from dataclasses import asdict
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd

from equity_valuation_risk.common.paths import default_state_dir
from equity_valuation_risk.earnings.domain.models import (
    EarningsEventSnapshot,
    RejectedEvent,
    ScoredCandidate,
)


class SnapshotStore:
    def __init__(self, base_dir: str | Path | None = None):
        self.base_dir = Path(base_dir) if base_dir is not None else default_state_dir() / "earnings_snapshots"
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def save_daily_snapshots(self, trade_date: date, events: list[EarningsEventSnapshot]) -> Path:
        rows = [asdict(e) for e in events]
        df = pd.DataFrame(rows)
        parquet_path = self.base_dir / f"events_{trade_date.isoformat()}.parquet"
        import os

        try:
            tmp_pq = parquet_path.with_suffix(".parquet.tmp")
            df.to_parquet(tmp_pq, index=False)
            os.replace(tmp_pq, parquet_path)
            return parquet_path
        except ImportError:
            csv_path = self.base_dir / f"events_{trade_date.isoformat()}.csv"
            tmp_csv = csv_path.with_suffix(".csv.tmp")
            df.to_csv(tmp_csv, index=False, encoding="utf-8-sig")
            os.replace(tmp_csv, csv_path)
            return csv_path

    def save_daily_signals(
        self,
        trade_date: date,
        candidates: list[ScoredCandidate],
        vetoed: list[RejectedEvent] | None = None,
        below_threshold: list[RejectedEvent] | None = None,
        mode: str = "fundamental",
    ) -> Path:
        out_path = self.base_dir / f"signals_{trade_date.isoformat()}.json"
        payload = {
            "trade_date": trade_date.isoformat(),
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "mode": mode,
            "count": len(candidates),
            "vetoed_count": len(vetoed or []),
            "below_threshold_count": len(below_threshold or []),
            "candidates": [
                {
                    "stock_code": c.snapshot.stock_code,
                    "stock_name": c.snapshot.stock_name,
                    "report_period": c.snapshot.report_period,
                    "final_score": c.final_score,
                    "gap_magnitude": round(c.gap_magnitude_raw, 4),
                    "forensics_score": c.forensics_score,
                    "weight_cap": c.weight_cap,
                    "gate_action": c.gate_result.action.value,
                    "gate_reasons": c.gate_result.reasons,
                    "risk_tags": c.gate_result.risk_tags,
                    "details": c.details,
                }
                for c in candidates
            ],
            "vetoed": [
                {
                    "stock_code": v.snapshot.stock_code,
                    "stock_name": v.snapshot.stock_name,
                    "stage": v.stage,
                    "gap_magnitude": round(v.gap_magnitude_raw, 4),
                    "gate_action": v.gate_result.action.value,
                    "gate_reasons": v.gate_result.reasons,
                    "risk_tags": v.gate_result.risk_tags,
                }
                for v in (vetoed or [])
            ],
            "below_threshold": [
                {
                    "stock_code": b.snapshot.stock_code,
                    "stock_name": b.snapshot.stock_name,
                    "gap_magnitude": round(b.gap_magnitude_raw, 4),
                    "forensics_score": b.forensics_score,
                    "gate_action": b.gate_result.action.value,
                }
                for b in (below_threshold or [])
            ],
        }
        from equity_valuation_risk.common.numerics import atomic_write_json
        atomic_write_json(out_path, payload, ensure_ascii=False, indent=2)
        return out_path
