#!/usr/bin/env python3
"""Semantic & AST lint checks for risk rules against feature-registry.json."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
import sys

from equity_valuation_risk.common.paths import risk_monitor_rules_dir, risk_monitor_templates_dir
from equity_valuation_risk.risk_monitor.engine.evaluator import (
    extract_expression_variables,
    parse_invalidation_condition,
)
from equity_valuation_risk.risk_monitor.engine.registry import FeatureRegistry


def is_valid_iso_date(value: str) -> bool:
    try:
        date.fromisoformat(value)
        return True
    except Exception:
        return False


def lint_rule(rule_path: Path, rule: dict, registry: FeatureRegistry) -> list[str]:
    errors: list[str] = []
    logic = rule.get("logic", {})
    trigger_mode = logic.get("trigger_mode")
    event_triggers = rule.get("event_triggers")
    invalidation_conditions = rule.get("invalidation_conditions")
    ownership = rule.get("ownership", {})

    if trigger_mode in {"event", "hybrid"}:
        if not isinstance(event_triggers, list) or len(event_triggers) == 0:
            errors.append("logic.trigger_mode is event/hybrid but event_triggers is empty")

    if not isinstance(invalidation_conditions, list) or len(invalidation_conditions) == 0:
        errors.append("invalidation_conditions must be a non-empty array")

    created_at = ownership.get("created_at")
    if not isinstance(created_at, str) or not is_valid_iso_date(created_at):
        errors.append("ownership.created_at must be a valid ISO date (YYYY-MM-DD)")

    # 1. All inputs_required must exist in feature-registry.json
    declared_inputs = {inp["name"] for inp in rule.get("inputs_required", [])}
    for name in sorted(declared_inputs):
        if not registry.is_registered(name):
            errors.append(f"inputs_required '{name}' is not registered in templates/feature-registry.json")

    # 2. AST validate logic.expression and verify every referenced variable is declared
    expr = logic.get("expression", "")
    referenced_vars: set[str] = set()
    try:
        expr_vars = extract_expression_variables(expr)
        referenced_vars.update(expr_vars)
        undeclared = sorted(expr_vars - declared_inputs)
        if undeclared:
            errors.append(f"logic.expression references undeclared inputs: {', '.join(undeclared)}")
    except ValueError as exc:
        errors.append(f"logic.expression AST error: {exc}")

    # 3. AST validate severity.mapping conditions
    for idx, item in enumerate(rule.get("severity", {}).get("mapping", [])):
        cond = item.get("condition", "")
        try:
            cond_vars = extract_expression_variables(cond)
            referenced_vars.update(cond_vars)
            undeclared = sorted(cond_vars - declared_inputs)
            if undeclared:
                errors.append(
                    f"severity.mapping[{idx}].condition references undeclared inputs: {', '.join(undeclared)}"
                )
        except ValueError as exc:
            errors.append(f"severity.mapping[{idx}].condition AST error: {exc}")

    # 4. Check for unused inputs_required
    unused = sorted(declared_inputs - referenced_vars)
    if unused:
        errors.append(f"inputs_required declared but unused in expression/severity: {', '.join(unused)}")

    # 5. AST validate expression-based invalidation_conditions
    if isinstance(invalidation_conditions, list):
        for idx, raw_cond in enumerate(invalidation_conditions):
            parsed = parse_invalidation_condition(raw_cond)
            if parsed["expr"]:
                try:
                    inv_vars = extract_expression_variables(parsed["expr"])
                    for v in sorted(inv_vars):
                        if not registry.is_registered(v):
                            errors.append(
                                f"invalidation_conditions[{idx}] references unregistered variable '{v}'"
                            )
                except ValueError as exc:
                    errors.append(f"invalidation_conditions[{idx}] AST error: {exc}")

    return errors


def main() -> int:
    rules_dir = risk_monitor_rules_dir()
    templates_dir = risk_monitor_templates_dir()
    registry = FeatureRegistry(templates_dir / "feature-registry.json")

    # Guard against duplicate matrix/schema files
    dup_matrix = templates_dir / "capability-matrix.json"
    if dup_matrix.exists():
        print(f"ERROR: duplicate capability-matrix.json detected at {dup_matrix}")
        return 1

    rule_files = sorted(rules_dir.glob("*.json"))
    if not rule_files:
        print(f"ERROR: no rule json files found in {rules_dir}")
        return 1

    failed = False
    print(f"Semantic & AST lint rules directory: {rules_dir}")
    for rule_file in rule_files:
        rule = json.loads(rule_file.read_text(encoding="utf-8"))
        errors = lint_rule(rule_file, rule, registry)
        if errors:
            failed = True
            print(f"[FAIL] {rule_file.name}")
            for msg in errors:
                print(f"  - {msg}")
        else:
            print(f"[PASS] {rule_file.name}")

    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
