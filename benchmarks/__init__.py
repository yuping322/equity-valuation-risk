"""Historical PIT blowup and value-trap benchmark corpus and CI calibration gate."""

from benchmarks.evaluator import assert_golden_ci_thresholds, evaluate_corpus

__all__ = [
    "assert_golden_ci_thresholds",
    "evaluate_corpus",
]
