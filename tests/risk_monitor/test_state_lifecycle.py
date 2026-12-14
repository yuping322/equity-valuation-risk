#!/usr/bin/env python3
"""Unit tests for AlertStateStore lifecycle: 6 states, 4 trigger actions, debounce, and sustain-days."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from equity_valuation_risk.common.paths import (
    risk_monitor_fixtures_dir,
    risk_monitor_rules_dir,
    risk_monitor_templates_dir,
)
RULES_DIR = risk_monitor_rules_dir()
FIXTURES_DIR = risk_monitor_fixtures_dir()


from equity_valuation_risk.risk_monitor.engine.evaluator import RuleEvaluator
from equity_valuation_risk.risk_monitor.engine.registry import FeatureRegistry
from equity_valuation_risk.risk_monitor.engine.state_store import AlertState, AlertStateStore


def test_full_lifecycle_new_debounce_escalate_and_sustain_resolve() -> None:
    store = AlertStateStore(":memory:")
    evaluator = RuleEvaluator(FeatureRegistry(risk_monitor_templates_dir() / "feature-registry.json"))
    rule = json.loads((RULES_DIR / "equity-pledge-risk-monitor.json").read_text(encoding="utf-8"))

    t0 = datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc)

    # 1. First trigger -> NEW (high), notify=True
    r1 = evaluator.evaluate_rule(
        rule, "000001.SZ", "2026-12-01",
        {"pledge_ratio_controller": 0.78, "distance_to_margin_call": 0.15},
        sustain_checker=store.record_sustain_check,
    )
    tr1 = store.apply_evaluation(r1, trigger_action="recompute", debounce="4h", now=t0)
    assert tr1.new_state == AlertState.NEW.value
    assert tr1.should_notify is True
    assert tr1.debounced is False

    # 2. Repeat 1 hour later at same severity -> ACTIVE, debounced=True, notify=False
    tr2 = store.apply_evaluation(
        r1, trigger_action="recompute", debounce="4h", now=t0 + timedelta(hours=1)
    )
    assert tr2.new_state == AlertState.ACTIVE.value
    assert tr2.debounced is True
    assert tr2.should_notify is False

    # 3. Escalate to critical -> ESCALATED, ignores debounce, notify=True
    r3 = evaluator.evaluate_rule(
        rule, "000001.SZ", "2026-12-01",
        {"pledge_ratio_controller": 0.80, "distance_to_margin_call": 0.05},
        sustain_checker=store.record_sustain_check,
    )
    tr3 = store.apply_evaluation(
        r3, trigger_action="recompute", debounce="4h", now=t0 + timedelta(hours=2)
    )
    assert tr3.new_state == AlertState.ESCALATED.value
    assert tr3.severity == "critical"
    assert tr3.should_notify is True

    # 4. Invalidation with sustain window ('distance_to_margin_call > 0.4 for 10d')
    # Days 1..9 should NOT resolve yet; Day 10 resolves!
    for day in range(1, 11):
        dstr = f"2026-12-{day + 1:02d}"
        r_clear = evaluator.evaluate_rule(
            rule, "000001.SZ", dstr,
            {"pledge_ratio_controller": 0.60, "distance_to_margin_call": 0.45},
            sustain_checker=store.record_sustain_check,
        )
        tr_c = store.apply_evaluation(r_clear, trigger_action="recompute", now=t0 + timedelta(days=day))
        if day < 10:
            assert tr_c.new_state == AlertState.ESCALATED.value
        else:
            assert tr_c.new_state == AlertState.RESOLVED.value
            assert tr_c.should_notify is True

    store.close()


def test_open_watch_and_suppress_actions() -> None:
    store = AlertStateStore(":memory:")
    evaluator = RuleEvaluator(FeatureRegistry(risk_monitor_templates_dir() / "feature-registry.json"))
    rule = json.loads((RULES_DIR / "shareholder-risk-check.json").read_text(encoding="utf-8"))

    # Not triggered, but event asks open_watch -> WATCHING
    r_clear = evaluator.evaluate_rule(
        rule, "600519.SH", "2026-12-12",
        {"planned_reduction_ratio": 0.005, "reduction_pressure_days": 5},
    )
    tr_watch = store.apply_evaluation(r_clear, trigger_action="open_watch")
    assert tr_watch.new_state == AlertState.WATCHING.value
    assert tr_watch.should_notify is True

    # Suppress action -> SUPPRESSED
    tr_sup = store.apply_evaluation(r_clear, trigger_action="suppress")
    assert tr_sup.new_state == AlertState.SUPPRESSED.value
    assert tr_sup.should_notify is False

    # Subsequent event flag invalidation resolves active alert
    r_trig = evaluator.evaluate_rule(
        rule, "000858.SZ", "2026-12-12",
        {"planned_reduction_ratio": 0.04, "reduction_pressure_days": 20},
    )
    store.apply_evaluation(r_trig, trigger_action="recompute")
    r_cancel = evaluator.evaluate_rule(
        rule, "000858.SZ", "2026-12-13",
        {"planned_reduction_ratio": 0.0, "reduction_pressure_days": 0},
        event_flags={"reduction_plan_cancelled"},
    )
    tr_res = store.apply_evaluation(r_cancel, trigger_action="recompute")
    assert tr_res.new_state == AlertState.RESOLVED.value

    store.close()
