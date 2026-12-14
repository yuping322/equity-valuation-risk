#!/usr/bin/env python3
"""Fixture regression tests covering all 9 dimension fixtures + all 31 active rules (pos/neg/degraded)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from equity_valuation_risk.common.paths import (
    risk_monitor_fixtures_dir,
    risk_monitor_rules_dir,
    risk_monitor_templates_dir,
)
RULES_DIR = risk_monitor_rules_dir()
FIXTURES_DIR = risk_monitor_fixtures_dir()

import pytest


from equity_valuation_risk.risk_monitor.engine.evaluator import RuleEvaluator
from equity_valuation_risk.risk_monitor.engine.registry import FeatureRegistry


@pytest.fixture(scope="module")
def evaluator() -> RuleEvaluator:
    return RuleEvaluator(FeatureRegistry(risk_monitor_templates_dir() / "feature-registry.json"))


def _load_rules_by_id() -> dict[str, dict]:
    out = {}
    for rf in sorted(RULES_DIR.glob("*.json")):
        d = json.loads(rf.read_text(encoding="utf-8"))
        out[d["rule_id"]] = d
    return out


@pytest.mark.parametrize(
    "fixture_path",
    sorted(FIXTURES_DIR.glob("*/case-01.json")),
    ids=lambda p: p.parent.name,
)
def test_dimension_fixtures_match_expected_severity(
    evaluator: RuleEvaluator, fixture_path: Path
) -> None:
    fx = json.loads(fixture_path.read_text(encoding="utf-8"))
    dim = fx["dimension"]
    rule = json.loads((RULES_DIR / f"{dim}.json").read_text(encoding="utf-8"))
    inp = dict(fx["input"])
    sec_id = inp.pop("security_id")
    inp.pop("recent_event", None)

    res = evaluator.evaluate_rule(
        rule=rule,
        security_id=sec_id,
        as_of_date="2026-12-12",
        raw_features=inp,
    )
    assert res.triggered is True, f"{dim} fixture failed to trigger: {res}"
    assert res.status == "triggered"
    assert res.severity == fx["expected_output_summary"]["severity"]
    assert len(res.evidence_refs) > 0


# Positive trigger payloads for every one of the 31 active rules
ALL_31_POSITIVE_INPUTS: dict[str, tuple[dict, str]] = {
    "PLEDGE_001": ({"pledge_ratio_controller": 0.80, "distance_to_margin_call": 0.08}, "critical"),
    "PLEDGE_002": ({"pledge_ratio_controlling_shareholder": 0.65, "top1_holder_share_pct": 0.35, "avg_daily_turnover_20d": 0.01}, "critical"),
    "PLEDGE_003": ({"pledge_warning_announcement": True, "price_return_5d": -0.15}, "critical"),
    "GOODWILL_001": ({"goodwill_to_equity": 0.52, "profit_growth_yoy": -0.10}, "high"),
    "GOODWILL_002": ({"goodwill_to_equity": 0.55, "acquired_subsidiary_revenue_decline_yoy": -0.30, "cashflow_to_netprofit_ttm": 0.4}, "critical"),
    "GOODWILL_003": ({"auditor_changed": True, "impairment_test_disclosure_delay": True}, "high"),
    "LOCKUP_001": ({"days_to_unlock": 10, "unlock_value_to_adv20": 12.0}, "critical"),
    "LOCKUP_002": ({"unlock_ratio_90d": 0.45, "current_float_mktcap": 5e9, "avg_turnover_value_20d": 1e8}, "critical"),
    "LOCKUP_003": ({"pre_ipo_pe_unlocking": True, "block_trade_discount": -0.12}, "high"),
    "LIMIT_001": ({"down_limit_streak": 3, "turnover_ratio": 0.01}, "critical"),
    "LIMIT_002": ({"limit_up_open_board_count_5d": 3, "upper_shadow_ratio_5d": 0.08}, "high"),
    "LIMIT_003": ({"consecutive_limit_down_days": 3, "margin_balance_change_3d": -0.15}, "critical"),
    "LIQ_001": ({"order_value": 6e6, "adv20": 1e7}, "high"),
    "LIQ_002": ({"estimated_slippage_1pct_notional": 0.03, "top5_depth_amount": 2e6}, "high"),
    "LIQ_003": ({"open_auction_gap": -0.08, "open_auction_turnover_ratio": 0.005}, "high"),
    "MARGIN_001": ({"financing_balance_change_20d": 0.40, "price_return_20d": -0.08}, "high"),
    "MARGIN_002": ({"margin_balance_to_float_mktcap": 0.14, "turnover_ratio_5d": 0.22, "intraday_max_drawdown_5d": -0.10}, "critical"),
    "MARGIN_003": ({"financing_balance_change_10d": 0.30, "order_book_depth_drop_10d": -0.40}, "critical"),
    "SHH_RISK_001": ({"planned_reduction_ratio": 0.04, "reduction_pressure_days": 20}, "high"),
    "SHH_RISK_002": ({"major_holder_reduction_plan_ratio": 0.07, "free_float_ratio": 0.25}, "high"),
    "SHH_RISK_003": ({"controlling_holder_equity_frozen_ratio": 0.25, "legal_dispute_count_12m": 4}, "critical"),
    "SHH_STRUCT_001": ({"controller_stability_gap": 0.02}, "high"),
    "SHH_STRUCT_002": ({"top10_holder_turnover_4q": 0.55, "institutional_holder_ratio_change_4q": -0.12}, "high"),
    "SHH_STRUCT_003": ({"related_party_holding_increase": 0.12, "independent_director_resign": True}, "high"),
    "ST_001": ({"st_flag": True}, "critical"),
    "ST_002": ({"net_profit_negative_years": 2, "operating_revenue_below_threshold": True, "net_assets_negative": False}, "critical"),
    "ST_003": ({"exchange_inquiry_unresolved_days": 70, "major_violation_case": True}, "critical"),
    "CROSS_001": ({"unlock_value_to_adv20": 9.0, "pledge_ratio_controller": 0.75, "size_to_adv": 0.25}, "critical"),
    "CROSS_002": ({"pledge_ratio_controlling_shareholder": 0.50, "estimated_slippage_1pct_notional": 0.02, "consecutive_limit_down_days": 2}, "critical"),
    "CROSS_003": ({"top10_holder_turnover_4q": 0.40, "goodwill_to_equity": 0.50, "net_profit_negative_years": 3}, "critical"),
    "PORT_001": ({"portfolio_exposure_to_high_margin_names": 0.40, "portfolio_liquidity_days_to_exit": 9.0, "portfolio_limit_down_name_ratio": 0.15}, "critical"),
}


def test_all_31_rules_are_covered_and_trigger(evaluator: RuleEvaluator) -> None:
    rules = _load_rules_by_id()
    assert set(rules.keys()) == set(ALL_31_POSITIVE_INPUTS.keys())
    for rid, (payload, expected_sev) in ALL_31_POSITIVE_INPUTS.items():
        res = evaluator.evaluate_rule(rules[rid], "000001.SZ", "2026-12-12", payload)
        assert res.triggered is True, f"{rid} did not trigger"
        assert res.severity == expected_sev, f"{rid} expected {expected_sev}, got {res.severity}"


def test_alias_resolution_works_transparently(evaluator: RuleEvaluator) -> None:
    rules = _load_rules_by_id()
    # Pass canonical 'pledge_ratio_controller' into PLEDGE_002 which uses alias 'pledge_ratio_controlling_shareholder'
    res = evaluator.evaluate_rule(
        rules["PLEDGE_002"],
        "000001.SZ",
        "2026-12-12",
        {
            "pledge_ratio_controller": 0.65,
            "top1_holder_share_pct": 0.35,
            "avg_daily_turnover_20d": 0.01,
        },
    )
    assert res.triggered is True
    assert res.severity == "critical"


def test_missing_data_degrades_instead_of_false_positive(evaluator: RuleEvaluator) -> None:
    rules = _load_rules_by_id()
    res = evaluator.evaluate_rule(rules["PLEDGE_001"], "600519.SH", "2026-12-12", {})
    assert res.triggered is False
    assert res.status == "degraded"
    assert "pledge_ratio_controller" in res.missing_fields


def test_division_by_zero_degrades_safely(evaluator: RuleEvaluator) -> None:
    rules = _load_rules_by_id()
    res = evaluator.evaluate_rule(
        rules["LIQ_001"], "600519.SH", "2026-12-12", {"order_value": 1e6, "adv20": 0}
    )
    assert res.triggered is False
    assert res.status == "degraded"
    assert "Division by zero" in res.degraded_reason
