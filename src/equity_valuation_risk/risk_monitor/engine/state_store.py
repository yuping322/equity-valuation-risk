#!/usr/bin/env python3
"""SQLite-backed alert lifecycle state machine with debounce, 4 trigger actions, and sustain-day tracking."""

from __future__ import annotations

from datetime import date as _dt_date

from equity_valuation_risk.common.numerics import strict_json_dumps
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from .evaluator import SEVERITY_RANK, RuleEvalResult

_DURATION_RE = re.compile(r"^\s*(\d+)\s*([smhd])\s*$", re.IGNORECASE)


def parse_duration_seconds(text: str | None) -> int:
    if not text:
        return 0
    m = _DURATION_RE.match(text)
    if not m:
        return 0
    val = int(m.group(1))
    unit = m.group(2).lower()
    mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    return val * mult


class AlertState(str, Enum):
    NONE = "NONE"
    NEW = "NEW"
    WATCHING = "WATCHING"
    ACTIVE = "ACTIVE"
    ESCALATED = "ESCALATED"
    SUPPRESSED = "SUPPRESSED"
    RESOLVED = "RESOLVED"


@dataclass
class StateTransition:
    security_id: str
    rule_id: str
    prev_state: str
    new_state: str
    severity: str
    should_notify: bool
    reason: str
    debounced: bool = False


class AlertStateStore:
    """Persists alert states, sustain-condition streaks, and audit history in SQLite."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self._in_tx = False
        self.conn.execute("PRAGMA busy_timeout = 5000;")
        if self.db_path != ":memory:":
            self.conn.execute("PRAGMA journal_mode=WAL;")
            self.conn.execute("PRAGMA synchronous=NORMAL;")
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS alert_states (
                security_id TEXT NOT NULL,
                rule_id TEXT NOT NULL,
                state TEXT NOT NULL,
                severity TEXT NOT NULL,
                last_triggered_at TEXT,
                last_notified_at TEXT,
                updated_at TEXT NOT NULL,
                suppress_until TEXT,
                payload_json TEXT,
                PRIMARY KEY (security_id, rule_id)
            );

            CREATE TABLE IF NOT EXISTS sustain_streaks (
                security_id TEXT NOT NULL,
                rule_id TEXT NOT NULL,
                condition_key TEXT NOT NULL,
                streak_days INTEGER NOT NULL,
                last_as_of_date TEXT NOT NULL,
                PRIMARY KEY (security_id, rule_id, condition_key)
            );

            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                security_id TEXT NOT NULL,
                rule_id TEXT NOT NULL,
                action TEXT NOT NULL,
                prev_state TEXT NOT NULL,
                new_state TEXT NOT NULL,
                severity TEXT NOT NULL,
                debounced INTEGER NOT NULL,
                reason TEXT
            );
            """
        )
        self.conn.commit()

    def _maybe_commit(self) -> None:
        if not self._in_tx:
            self.conn.commit()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Batch multiple SQLite state/sustain writes into a single commit."""
        if self._in_tx:
            yield
            return
        self._in_tx = True
        try:
            yield
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        finally:
            self._in_tx = False

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> AlertStateStore:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def record_sustain_check(
        self,
        security_id: str,
        rule_id: str,
        condition_key: str,
        as_of_date: str,
        met_today: bool,
    ) -> int:
        """Track consecutive evaluation dates where an invalidation condition holds."""
        row = self.conn.execute(
            """
            SELECT streak_days, last_as_of_date FROM sustain_streaks
            WHERE security_id = ? AND rule_id = ? AND condition_key = ?
            """,
            (security_id, rule_id, condition_key),
        ).fetchone()

        if not met_today:
            self.conn.execute(
                """
                DELETE FROM sustain_streaks
                WHERE security_id = ? AND rule_id = ? AND condition_key = ?
                """,
                (security_id, rule_id, condition_key),
            )
            self._maybe_commit()
            return 0

        cur_s = str(as_of_date or "")[:10]
        if row is None:
            new_streak = 1
        elif str(row["last_as_of_date"] or "")[:10] == cur_s:
            new_streak = int(row["streak_days"])
        else:
            prev_s = str(row["last_as_of_date"] or "")[:10]
            try:
                delta_days = (_dt_date.fromisoformat(cur_s) - _dt_date.fromisoformat(prev_s)).days
            except ValueError:
                # Fail-closed on corrupt date: do not artificially inflate streak
                return int(row["streak_days"])
            if delta_days <= 0:
                # Same-day or stale/out-of-order replay: do not inflate streak or overwrite newer date
                return int(row["streak_days"])
            elif delta_days > 14:
                # Non-consecutive gap (> 2 calendar weeks): restart streak
                new_streak = 1
            else:
                new_streak = int(row["streak_days"]) + 1

        self.conn.execute(
            """
            INSERT INTO sustain_streaks (security_id, rule_id, condition_key, streak_days, last_as_of_date)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(security_id, rule_id, condition_key)
            DO UPDATE SET streak_days = excluded.streak_days, last_as_of_date = excluded.last_as_of_date
            """,
            (security_id, rule_id, condition_key, new_streak, cur_s),
        )
        self._maybe_commit()
        return new_streak

    def get_state(self, security_id: str, rule_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM alert_states WHERE security_id = ? AND rule_id = ?",
            (security_id, rule_id),
        ).fetchone()
        return dict(row) if row else None

    def apply_evaluation(
        self,
        eval_result: RuleEvalResult,
        trigger_action: str = "recompute",
        debounce: str | None = None,
        now: datetime | None = None,
    ) -> StateTransition:
        """Apply a rule evaluation + event trigger action to the alert state machine."""
        from equity_valuation_risk.common.numerics import ensure_utc

        now_dt = ensure_utc(now)
        now_iso = now_dt.isoformat()
        debounce_sec = parse_duration_seconds(debounce)

        existing = self.get_state(eval_result.security_id, eval_result.rule_id)
        prev_state = existing["state"] if existing else AlertState.NONE.value
        prev_sev = existing["severity"] if existing else "info"
        last_notified_at = existing["last_notified_at"] if existing else None

        # Explicit suppress action
        if trigger_action == "suppress":
            return self._commit_transition(
                eval_result=eval_result,
                action="suppress",
                prev_state=prev_state,
                new_state=AlertState.SUPPRESSED.value,
                severity=eval_result.severity,
                should_notify=False,
                debounced=False,
                reason="事件触发 suppress 动作，告警已抑制",
                now_iso=now_iso,
                last_notified_at=last_notified_at,
            )

        # Explicit open_watch action when not yet triggered
        if trigger_action == "open_watch" and not eval_result.triggered:
            new_state = (
                prev_state
                if prev_state in {AlertState.ACTIVE.value, AlertState.ESCALATED.value}
                else AlertState.WATCHING.value
            )
            should_notify = prev_state == AlertState.NONE.value
            return self._commit_transition(
                eval_result=eval_result,
                action="open_watch",
                prev_state=prev_state,
                new_state=new_state,
                severity="medium",
                should_notify=should_notify,
                debounced=False,
                reason="事件触发 open_watch，纳入重点观察池",
                now_iso=now_iso,
                last_notified_at=now_iso if should_notify else last_notified_at,
            )

        # Check suppress_until expiry before evaluating transitions
        if prev_state == AlertState.SUPPRESSED.value and existing and existing.get("suppress_until"):
            sup_raw = str(existing["suppress_until"]).strip()
            if sup_raw:
                try:
                    sup_dt = datetime.fromisoformat(sup_raw.replace("Z", "+00:00"))
                    if sup_dt.tzinfo is None:
                        sup_dt = sup_dt.replace(tzinfo=timezone.utc)
                    if now_dt >= sup_dt:
                        prev_state = AlertState.ACTIVE.value
                except ValueError:
                    pass

        # Not triggered: check invalidation for previously active (or suppressed) alerts
        if not eval_result.triggered:
            if prev_state in {
                AlertState.NEW.value,
                AlertState.ACTIVE.value,
                AlertState.ESCALATED.value,
                AlertState.WATCHING.value,
                AlertState.SUPPRESSED.value,
            } and eval_result.invalidation_met:
                return self._commit_transition(
                    eval_result=eval_result,
                    action=trigger_action,
                    prev_state=prev_state,
                    new_state=AlertState.RESOLVED.value,
                    severity="low",
                    should_notify=True,
                    debounced=False,
                    reason=eval_result.invalidation_reason or "风险解除条件满足",
                    now_iso=now_iso,
                    last_notified_at=now_iso,
                )
            return StateTransition(
                security_id=eval_result.security_id,
                rule_id=eval_result.rule_id,
                prev_state=prev_state,
                new_state=prev_state,
                severity=prev_sev,
                should_notify=False,
                reason="未触发且未满足解除条件，保持原状态",
            )

        # Triggered path
        curr_rank = SEVERITY_RANK.get(eval_result.severity, 0)
        prev_rank = SEVERITY_RANK.get(prev_sev, 0)

        # Escalate if trigger_action == "escalate" or severity increased (including escaping SUPPRESSED)
        if prev_state in {
            AlertState.NEW.value,
            AlertState.ACTIVE.value,
            AlertState.WATCHING.value,
            AlertState.ESCALATED.value,
            AlertState.SUPPRESSED.value,
        } and (trigger_action == "escalate" or curr_rank > prev_rank):
            eff_sev = eval_result.severity if curr_rank >= prev_rank else prev_sev
            if trigger_action == "escalate" and curr_rank <= prev_rank and eff_sev != "critical":
                # Bump severity one notch from the higher of prev/current on explicit escalate
                next_map = {"info": "low", "low": "medium", "medium": "high", "high": "critical"}
                eff_sev = next_map.get(eff_sev, eff_sev)
            return self._commit_transition(
                eval_result=eval_result,
                action=trigger_action,
                prev_state=prev_state,
                new_state=AlertState.ESCALATED.value,
                severity=eff_sev,
                should_notify=True,
                debounced=False,
                reason=f"风险升级 ({prev_sev} -> {eff_sev})",
                now_iso=now_iso,
                last_notified_at=now_iso,
            )

        # Brand new trigger (or re-triggered after RESOLVED)
        if prev_state in {AlertState.NONE.value, AlertState.RESOLVED.value, AlertState.WATCHING.value}:
            return self._commit_transition(
                eval_result=eval_result,
                action=trigger_action,
                prev_state=prev_state,
                new_state=AlertState.NEW.value,
                severity=eval_result.severity,
                should_notify=True,
                debounced=False,
                reason="首次触发风险告警",
                now_iso=now_iso,
                last_notified_at=now_iso,
            )

        # Suppressed stays suppressed unless escalated above
        if prev_state == AlertState.SUPPRESSED.value:
            return StateTransition(
                security_id=eval_result.security_id,
                rule_id=eval_result.rule_id,
                prev_state=prev_state,
                new_state=AlertState.SUPPRESSED.value,
                severity=eval_result.severity,
                should_notify=False,
                reason="告警处于 SUPPRESSED 抑制状态",
            )

        # Already NEW / ACTIVE / ESCALATED at same or lower severity -> check debounce
        debounced = False
        if debounce_sec > 0 and last_notified_at:
            try:
                prev_dt = datetime.fromisoformat(last_notified_at)
                if prev_dt.tzinfo is None:
                    prev_dt = prev_dt.replace(tzinfo=timezone.utc)
                elapsed = (now_dt - prev_dt).total_seconds()
                if elapsed < debounce_sec:
                    debounced = True
            except ValueError:
                debounced = False

        should_notify = not debounced
        return self._commit_transition(
            eval_result=eval_result,
            action=trigger_action,
            prev_state=prev_state,
            new_state=AlertState.ACTIVE.value,
            severity=eval_result.severity,
            should_notify=should_notify,
            debounced=debounced,
            reason="去抖窗口内抑制重复推送" if debounced else "持续活跃告警刷新",
            now_iso=now_iso,
            last_notified_at=now_iso if should_notify else last_notified_at,
        )

    def _commit_transition(
        self,
        eval_result: RuleEvalResult,
        action: str,
        prev_state: str,
        new_state: str,
        severity: str,
        should_notify: bool,
        debounced: bool,
        reason: str,
        now_iso: str,
        last_notified_at: str | None,
    ) -> StateTransition:
        payload = strict_json_dumps(eval_result.to_alert_dict(), ensure_ascii=False)
        self.conn.execute(
            """
            INSERT INTO alert_states (
                security_id, rule_id, state, severity,
                last_triggered_at, last_notified_at, updated_at, payload_json, suppress_until
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(security_id, rule_id)
            DO UPDATE SET
                state = excluded.state,
                severity = excluded.severity,
                last_triggered_at = COALESCE(excluded.last_triggered_at, alert_states.last_triggered_at),
                last_notified_at = excluded.last_notified_at,
                updated_at = excluded.updated_at,
                payload_json = excluded.payload_json,
                suppress_until = CASE
                    WHEN excluded.state = 'SUPPRESSED' THEN COALESCE(alert_states.suppress_until, excluded.suppress_until)
                    ELSE NULL
                END
            """,
            (
                eval_result.security_id,
                eval_result.rule_id,
                new_state,
                severity,
                now_iso if eval_result.triggered else None,
                last_notified_at,
                now_iso,
                payload,
                None,
            ),
        )
        self.conn.execute(
            """
            INSERT INTO audit_log (ts, security_id, rule_id, action, prev_state, new_state, severity, debounced, reason)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now_iso,
                eval_result.security_id,
                eval_result.rule_id,
                action,
                prev_state,
                new_state,
                severity,
                1 if debounced else 0,
                reason,
            ),
        )
        self._maybe_commit()
        return StateTransition(
            security_id=eval_result.security_id,
            rule_id=eval_result.rule_id,
            prev_state=prev_state,
            new_state=new_state,
            severity=severity,
            should_notify=should_notify,
            reason=reason,
            debounced=debounced,
        )
