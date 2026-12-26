"""SQLite-backed event store and offline replay orchestrator (P0 Task 06).

Implements ``docs/FUNDAMENTAL_RESEARCH_DESIGN.md`` (§6.1, §6.2, §7.3, §9.2):
- Idempotent event discovery & deduplication by ``event_key``
- Preliminary fast-comment snapshots never overwrite the official baseline pointer
- Structured data readiness check (new announcement + stale ledger -> ``waiting_data``)
- Optimistic version guard preventing late-arriving older periods from overwriting newer official snapshots
- Retry tracking with ``needs_manual_review`` escalation while preserving ``previous_snapshot_id``
- Deduplicated notification records in SQLite transaction alongside snapshot index
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import sqlite3
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from equity_valuation_risk.core.ledger import is_pit_available
from equity_valuation_risk.research.snapshot import (
    ResearchRequest,
    ResearchSnapshot,
    build_research_snapshot,
    write_snapshot_atomic,
)
from equity_valuation_risk.common.numerics import safe_int, safe_float


def _canonical_hash(payload: Any) -> str:
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


_VOLATILE_EVENT_KEY_FIELDS = frozenset({"price_context", "tier"})


def make_event_key(
    instrument_id: str,
    source: str,
    announcement_id: str,
    revision: int = 1,
    payload: dict[str, Any] | None = None,
) -> str:
    """Build deterministic deduplication key for a disclosure event (§6.1)."""
    stable_payload = {
        k: v for k, v in (payload or {}).items()
        if k not in _VOLATILE_EVENT_KEY_FIELDS
    }
    material = {
        "instrument_id": str(instrument_id).strip(),
        "source": str(source).strip().lower(),
        "announcement_id": str(announcement_id).strip(),
        "revision": int(revision),
        "content_hash": _canonical_hash(stable_payload)[:16],
    }
    return f"evt_{_canonical_hash(material)[:24]}"


def _period_sort_key(report_period: str) -> tuple[int, int, int]:
    text = str(report_period or "").strip().upper()
    if len(text) < 4 or not text[:4].isdigit():
        return (0, 0, 0)
    year = int(text[:4])
    rest = text[4:].lstrip("-/")
    order = {
        "Q1": (3, 31),
        "03-31": (3, 31),
        "H1": (6, 30),
        "Q2": (6, 30),
        "06-30": (6, 30),
        "Q3": (9, 30),
        "09-30": (9, 30),
        "FY": (12, 31),
        "Q4": (12, 31),
        "12-31": (12, 31),
        "": (12, 31),
    }
    if rest in order:
        m, d = order[rest]
        return (year, m, d)
    # Support arbitrary non-calendar-year fiscal period dates like YYYY-05-31 or YYYY-08-31
    parts = rest.split("-")
    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
        m, d = int(parts[0]), int(parts[1])
        if 1 <= m <= 12 and 1 <= d <= 31:
            return (year, m, d)
    return (0, 0, 0)


def check_data_readiness(
    ledger: dict[str, Any] | None,
    expected_period: str,
    decision_at: str,
    *,
    require_restatement: bool = False,
) -> tuple[bool, list[str]]:
    """Verify whether structured ledger data is ready for an announced report period (§6.1)."""
    if not ledger or not isinstance(ledger, dict):
        return False, ["Structured ledger is unavailable."]

    periods = ledger.get("periods")
    if not isinstance(periods, list) or not periods:
        return False, ["Structured ledger contains no financial periods."]

    expected_norm = _period_sort_key(expected_period)
    if expected_norm == (0, 0, 0):
        return False, [f"Invalid expected_period format: {expected_period!r}."]
    matched: list[dict[str, Any]] = []
    for p in periods:
        if not isinstance(p, dict):
            continue
        rp = str(p.get("report_period", "")).strip()
        if not rp:
            continue
        if _period_sort_key(rp) != expected_norm:
            continue
        known_at = str(p.get("known_at") or p.get("published_date") or "").strip()
        if known_at and not is_pit_available(known_at, decision_at):
            continue
        matched.append(p)

    if not matched:
        return False, [
            f"Expected period {expected_period!r} not yet present in PIT-visible ledger at {decision_at}."
        ]

    if require_restatement:
        has_restatement = any(
            abs(safe_float(p.get("restatement_net_profit_diff"), 0.0)) > 0.0
            or abs(safe_float(p.get("restatement_equity_diff"), 0.0)) > 0.0
            or bool(str(p.get("restatement_reason") or "").strip())
            for p in matched
        )
        if not has_restatement:
            return False, [
                f"Restatement for {expected_period!r} announced, but structured ledger has no restatement revision yet."
            ]

    return True, []


@dataclass(frozen=True)
class ProcessEventResult:
    """Structured outcome of processing one queued research event."""

    event_key: str
    status: str
    snapshot_id: str | None
    is_latest_official: bool
    notification_created: bool
    reasons: tuple[str, ...] = ()


class ResearchEventStore:
    """SQLite-backed event index, snapshot registry, and offline replay engine."""

    def __init__(self, research_root: str | Path) -> None:
        self.research_root = Path(research_root)
        self.research_root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.research_root / "index.sqlite"
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS events (
                    event_key TEXT PRIMARY KEY,
                    instrument_id TEXT NOT NULL,
                    source TEXT NOT NULL,
                    announcement_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    report_period TEXT NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 1,
                    published_at TEXT NOT NULL,
                    ingested_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    baseline_snapshot_id TEXT,
                    snapshot_id TEXT,
                    payload_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS snapshots (
                    snapshot_id TEXT PRIMARY KEY,
                    instrument_id TEXT NOT NULL,
                    decision_at TEXT NOT NULL,
                    report_period TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    status TEXT NOT NULL,
                    previous_snapshot_id TEXT,
                    event_key TEXT,
                    run_key TEXT NOT NULL,
                    input_digest TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    snapshot_dir TEXT NOT NULL,
                    is_latest_official INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS notifications (
                    notification_id TEXT PRIMARY KEY,
                    event_key TEXT NOT NULL,
                    instrument_id TEXT NOT NULL,
                    snapshot_id TEXT NOT NULL,
                    change_digest TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    UNIQUE(instrument_id, change_digest)
                );
                """
            )

    def ingest_event(
        self,
        *,
        instrument_id: str,
        source: str,
        announcement_id: str,
        event_type: str,
        report_period: str,
        published_at: str,
        ingested_at: str,
        payload: dict[str, Any] | None = None,
        revision: int = 1,
    ) -> tuple[str, bool]:
        """Idempotently record a discovered event. Returns ``(event_key, is_duplicate)``."""
        event_key = make_event_key(
            instrument_id=instrument_id,
            source=source,
            announcement_id=announcement_id,
            revision=revision,
            payload=payload,
        )
        payload_json = json.dumps(payload or {}, ensure_ascii=False, sort_keys=True, allow_nan=False)
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT event_key FROM events WHERE event_key = ?",
                (event_key,),
            ).fetchone()
            if existing is not None:
                return event_key, True
            conn.execute(
                """
                INSERT INTO events (
                    event_key, instrument_id, source, announcement_id, event_type,
                    report_period, revision, published_at, ingested_at, status,
                    retry_count, last_error, baseline_snapshot_id, snapshot_id, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'discovered', 0, '', NULL, NULL, ?)
                """,
                (
                    event_key,
                    instrument_id,
                    source,
                    announcement_id,
                    event_type,
                    report_period,
                    int(revision),
                    published_at,
                    ingested_at,
                    payload_json,
                ),
            )
        return event_key, False

    def get_latest_official_snapshot_row(self, instrument_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM snapshots
                WHERE instrument_id = ? AND is_latest_official = 1
                LIMIT 1
                """,
                (instrument_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def load_snapshot_payload(self, snapshot_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT snapshot_dir FROM snapshots WHERE snapshot_id = ?",
                (snapshot_id,),
            ).fetchone()
            if row is None:
                return None
            research_file = Path(row["snapshot_dir"]) / "research.json"
            if not research_file.exists():
                return None
            return json.loads(research_file.read_text(encoding="utf-8"))

    def register_snapshot(
        self,
        snapshot: ResearchSnapshot,
        *,
        report_period: str,
        promote_official: bool,
        event_key: str | None = None,
    ) -> tuple[Path, bool]:
        """Atomically write snapshot files and commit index + pointer + notification in SQLite."""
        snap_dir = write_snapshot_atomic(self.research_root, snapshot)
        notification_created = False
        change_digest = _canonical_hash(
            {
                "instrument_id": snapshot.instrument_id,
                "report_period": report_period,
                "status": snapshot.status,
                "content_hash": snapshot.content_hash,
            }
        )[:24]

        with self._connect() as conn:
            if promote_official:
                conn.execute(
                    "UPDATE snapshots SET is_latest_official = 0 WHERE instrument_id = ?",
                    (snapshot.instrument_id,),
                )
            conn.execute(
                """
                INSERT OR REPLACE INTO snapshots (
                    snapshot_id, instrument_id, decision_at, report_period, mode, status,
                    previous_snapshot_id, event_key, run_key, input_digest, content_hash,
                    snapshot_dir, is_latest_official
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    snapshot.snapshot_id,
                    snapshot.instrument_id,
                    snapshot.decision_at,
                    report_period,
                    snapshot.mode,
                    snapshot.status,
                    snapshot.previous_snapshot_id,
                    event_key or snapshot.event_key,
                    snapshot.run_key,
                    snapshot.input_digest,
                    snapshot.content_hash,
                    str(snap_dir),
                    1 if promote_official else 0,
                ),
            )
            if promote_official:
                notif_id = f"notif_{change_digest}"
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO notifications (
                        notification_id, event_key, instrument_id, snapshot_id, change_digest, status
                    ) VALUES (?, ?, ?, ?, ?, 'pending')
                    """,
                    (
                        notif_id,
                        event_key or snapshot.event_key or "",
                        snapshot.instrument_id,
                        snapshot.snapshot_id,
                        change_digest,
                    ),
                )
                notification_created = cur.rowcount > 0
        return snap_dir, notification_created

    def process_event(
        self,
        event_key: str,
        *,
        ledger: dict[str, Any] | None,
        decision_at: str,
        qualitative_facts: dict[str, Any] | None = None,
        mode: str = "full",
        max_retries: int = 3,
        forecast_bundle: dict[str, Any] | None = None,
        valuation_attribution: dict[str, Any] | None = None,
        stress_test_results: Sequence[dict[str, Any]] | None = None,
        thesis_evaluations: Sequence[dict[str, Any]] | None = None,
        investigations: list[dict[str, Any]] | None = None,
        restatement_diff: dict[str, Any] | None = None,
        assumptions_version: str = "v1",
        fixed_wacc: float | None = None,
    ) -> ProcessEventResult:
        """Process one event through preliminary / readiness / official / backfill / retry states."""
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM events WHERE event_key = ?", (event_key,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown event_key: {event_key!r}")
            ev = dict(row)

        instrument_id = ev["instrument_id"]
        report_period = ev["report_period"]
        event_type = ev["event_type"]
        latest_official = self.get_latest_official_snapshot_row(instrument_id)
        baseline_id = ev.get("baseline_snapshot_id") or (
            latest_official["snapshot_id"] if latest_official else None
        )
        prev_payload = self.load_snapshot_payload(baseline_id) if baseline_id else None

        # Lock baseline_snapshot_id on first processing attempt so retries never lose it
        if baseline_id and not ev.get("baseline_snapshot_id"):
            with self._connect() as conn:
                conn.execute(
                    "UPDATE events SET baseline_snapshot_id = ? WHERE event_key = ?",
                    (baseline_id, event_key),
                )

        # Preliminary-only events (e.g. earnings forecast / fast comment) never overwrite official baseline
        if mode == "preliminary" or event_type == "earnings_forecast":
            if ledger is None:
                with self._connect() as conn:
                    conn.execute(
                        "UPDATE events SET status = 'waiting_data' WHERE event_key = ?",
                        (event_key,),
                    )
                return ProcessEventResult(
                    event_key=event_key,
                    status="waiting_data",
                    snapshot_id=None,
                    is_latest_official=False,
                    notification_created=False,
                    reasons=("No baseline ledger available for preliminary fast comment.",),
                )
            req = ResearchRequest(
                instrument_id=instrument_id,
                decision_at=decision_at,
                mode="preliminary",
                assumptions_version=assumptions_version,
                previous_snapshot_id=baseline_id,
                fixed_wacc=fixed_wacc,
            )
            snap = build_research_snapshot(
                req,
                ledger,
                qualitative_facts=qualitative_facts,
                previous_snapshot=prev_payload,
                event_key=event_key,
                status="preliminary",
                investigations=investigations,
                forecast_bundle=forecast_bundle,
                valuation_attribution=valuation_attribution,
                stress_test_results=stress_test_results,
                thesis_evaluations=thesis_evaluations,
                restatement_diff=restatement_diff,
            )
            self.register_snapshot(snap, report_period=report_period, promote_official=False, event_key=event_key)
            with self._connect() as conn:
                conn.execute(
                    "UPDATE events SET status = 'preliminary_done', snapshot_id = ? WHERE event_key = ?",
                    (snap.snapshot_id, event_key),
                )
            return ProcessEventResult(
                event_key=event_key,
                status="preliminary_done",
                snapshot_id=snap.snapshot_id,
                is_latest_official=False,
                notification_created=False,
            )

        # Check structured data readiness before official recomputation
        if mode != "price_refresh":
            ready, reasons = check_data_readiness(
                ledger,
                expected_period=report_period,
                decision_at=decision_at,
                require_restatement=(event_type == "restatement"),
            )
            if not ready:
                with self._connect() as conn:
                    conn.execute(
                        "UPDATE events SET status = 'waiting_data' WHERE event_key = ?",
                        (event_key,),
                    )
                return ProcessEventResult(
                    event_key=event_key,
                    status="waiting_data",
                    snapshot_id=None,
                    is_latest_official=False,
                    notification_created=False,
                    reasons=tuple(reasons),
                )

        try:
            if ledger is None:
                raise ValueError(f"Structured ledger is required for mode={mode!r}.")
            # Guard against late-arriving older event overwriting a newer official snapshot (§6.2)
            is_older_late_event = (
                latest_official is not None
                and mode != "price_refresh"
                and _period_sort_key(report_period) < _period_sort_key(latest_official["report_period"])
            )
            snap_status = "backfill" if is_older_late_event else "official"
            promote_official = not is_older_late_event

            req = ResearchRequest(
                instrument_id=instrument_id,
                decision_at=decision_at,
                mode=mode,
                assumptions_version=assumptions_version,
                previous_snapshot_id=baseline_id,
                fixed_wacc=fixed_wacc,
            )
            snap = build_research_snapshot(
                req,
                ledger,
                qualitative_facts=qualitative_facts,
                previous_snapshot=prev_payload,
                event_key=event_key,
                status=snap_status,
                investigations=investigations,
                forecast_bundle=forecast_bundle,
                valuation_attribution=valuation_attribution,
                stress_test_results=stress_test_results,
                thesis_evaluations=thesis_evaluations,
                restatement_diff=restatement_diff,
            )
            _, notif_created = self.register_snapshot(
                snap,
                report_period=report_period,
                promote_official=promote_official,
                event_key=event_key,
            )
            with self._connect() as conn:
                conn.execute(
                    "UPDATE events SET status = 'official_done', snapshot_id = ?, last_error = '' WHERE event_key = ?",
                    (snap.snapshot_id, event_key),
                )
            return ProcessEventResult(
                event_key=event_key,
                status="official_done",
                snapshot_id=snap.snapshot_id,
                is_latest_official=promote_official,
                notification_created=notif_created,
            )
        except Exception as exc:  # noqa: BLE001
            next_retry = safe_int(ev.get("retry_count"), 0) + 1
            next_status = "needs_manual_review" if next_retry >= max_retries else "failed"
            with self._connect() as conn:
                conn.execute(
                    "UPDATE events SET status = ?, retry_count = ?, last_error = ? WHERE event_key = ?",
                    (next_status, next_retry, str(exc), event_key),
                )
            return ProcessEventResult(
                event_key=event_key,
                status=next_status,
                snapshot_id=None,
                is_latest_official=False,
                notification_created=False,
                reasons=(str(exc),),
            )

    def list_events(self, instrument_id: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if instrument_id:
                rows = conn.execute(
                    "SELECT * FROM events WHERE instrument_id = ? ORDER BY ingested_at, event_key",
                    (instrument_id,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM events ORDER BY ingested_at, event_key").fetchall()
            return [dict(r) for r in rows]

    def list_notifications(self, instrument_id: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if instrument_id:
                rows = conn.execute(
                    "SELECT * FROM notifications WHERE instrument_id = ? ORDER BY notification_id",
                    (instrument_id,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM notifications ORDER BY notification_id").fetchall()
            return [dict(r) for r in rows]


__all__ = [
    "ProcessEventResult",
    "ResearchEventStore",
    "check_data_readiness",
    "make_event_key",
]
