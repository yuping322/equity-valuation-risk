"""Pytest wrappers for Risk Monitor schema validation and semantic/AST lint gates."""

from __future__ import annotations

from equity_valuation_risk.risk_monitor.validation import lint_rules_main, validate_rules_main


def test_risk_rules_schema_validation_gate() -> None:
    assert validate_rules_main() == 0


def test_risk_rules_semantic_ast_lint_gate() -> None:
    assert lint_rules_main() == 0
