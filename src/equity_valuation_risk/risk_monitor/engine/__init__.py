"""Risk Signal Engine core runtime package."""

from .registry import FeatureRegistry, FeatureSpec, FeatureValue
from .security_normalizer import SecurityInfo, normalize_security
from .evaluator import (
    RuleEvalResult,
    RuleEvaluator,
    SafeExpressionEvaluator,
    extract_expression_variables,
    parse_invalidation_condition,
)
from .state_store import AlertState, AlertStateStore, parse_duration_seconds
from .portfolio_agg import PortfolioAggregator, PortfolioHolding

__all__ = [
    "FeatureRegistry",
    "FeatureSpec",
    "FeatureValue",
    "SecurityInfo",
    "normalize_security",
    "RuleEvalResult",
    "RuleEvaluator",
    "SafeExpressionEvaluator",
    "extract_expression_variables",
    "parse_invalidation_condition",
    "AlertState",
    "AlertStateStore",
    "parse_duration_seconds",
    "PortfolioAggregator",
    "PortfolioHolding",
]
