"""Rule schema validation and semantic/AST/registry lint gates."""

from .lint_rules import main as lint_rules_main
from .validate_rules import main as validate_rules_main

__all__ = ["lint_rules_main", "validate_rules_main"]
