"""CI calibration gate tests for the Historical PIT Blowup & Value-Trap Benchmark Corpus."""

from __future__ import annotations

import json

import pytest

from benchmarks.evaluator import (
    DEFAULT_MANIFEST_PATH,
    assert_golden_ci_thresholds,
    evaluate_corpus,
)
from equity_valuation_risk.core.ledger import CanonicalFinancialLedger


def test_corpus_manifest_structure_and_pit_integrity() -> None:
    assert DEFAULT_MANIFEST_PATH.exists(), "benchmarks/corpus_manifest.json must exist"
    manifest = json.loads(DEFAULT_MANIFEST_PATH.read_text(encoding="utf-8"))
    cases = manifest["cases"]

    assert len(cases) == 20

    black_cal = [c for c in cases if c["label"] == "black" and c["split"] == "calibration"]
    black_hld = [c for c in cases if c["label"] == "black" and c["split"] == "holdout"]
    white_cal = [c for c in cases if c["label"] == "white" and c["split"] == "calibration"]
    white_hld = [c for c in cases if c["label"] == "white" and c["split"] == "holdout"]

    assert len(black_cal) == 6
    assert len(black_hld) == 6
    assert len(white_cal) == 4
    assert len(white_hld) == 4

    expected_black_categories = {
        "cash_debt_fraud",
        "st_delist_financial",
        "pledge_liquidation",
        "value_trap_low_pe",
        "negative_restatement_inquiry",
        "goodwill_auditor_blowup",
    }
    assert {c["category"] for c in black_cal} == expected_black_categories
    assert {c["category"] for c in black_hld} == expected_black_categories

    white_categories = {c["category"] for c in white_cal + white_hld}
    assert {
        "cash_cow",
        "time_deposit_bluechip_trap",
        "common_control_restatement_trap",
        "steady_compounder",
        "financial_archetype",
    }.issubset(white_categories)

    # Verify strict CanonicalFinancialLedger schema conformance and PIT timestamps
    for case in cases:
        if case["label"] == "black":
            assert case["blowup_date"] is not None
            quarters = [s["quarters_before_blowup"] for s in case["snapshots"]]
            assert quarters == [4, 2, 1], f"{case['case_id']} must cover T-4Q, T-2Q, T-1Q"
            if case["split"] == "calibration":
                assert case["blowup_date"] < "2021-01-01"
            else:
                assert case["blowup_date"] >= "2022-01-01"

        for snap in case["snapshots"]:
            ledger = CanonicalFinancialLedger.from_dict(snap["ledger"])
            assert ledger.as_of == snap["as_of"]
            assert len(ledger.periods) >= 1
            for period in ledger.periods:
                assert period.known_at <= snap["as_of"], (
                    f"PIT violation in {case['case_id']} ({snap['as_of']}): "
                    f"period {period.report_period} known_at={period.known_at}"
                )
            if case["label"] == "black":
                assert snap["as_of"] < case["blowup_date"]


def test_golden_ci_calibration_gate_passes() -> None:
    summary = evaluate_corpus()

    # Enforce Golden Anchor CI thresholds on primary (agent_augmented) and quant_only tracks
    assert_golden_ci_thresholds(summary)
    assert_golden_ci_thresholds(summary["quant_only"])

    # Verify core required metrics are populated
    assert summary["black_recall_rate"] >= 0.80
    assert summary["holdout_black_recall_rate"] >= 0.75
    assert summary["mean_lead_time_quarters"] >= 1.0
    assert summary["white_false_positive_veto_rate"] == 0.0
    assert summary["white_false_positive_reduce_rate"] <= 0.05
    assert summary["left_tail_drawdown_truncation_rate"] >= 0.80
    assert summary["black_veto_rate"] > 0.0

    # Verify verified Agent facts provide measurable positive uplift without false positives
    uplift = summary["agent_augmented_uplift"]
    assert uplift["recall_uplift"] > 0.0 or uplift["lead_time_uplift_quarters"] > 0.0
    assert len(uplift["earlier_detection_cases"]) >= 1


def test_critical_anti_false_positive_traps() -> None:
    summary = evaluate_corpus()
    by_category: dict[str, list[dict]] = {}
    for case in summary["per_case_results"]:
        by_category.setdefault(case["category"], []).append(case)

    # 1. time_deposit_bluechip_trap MUST PASS across all snapshots
    td_cases = by_category["time_deposit_bluechip_trap"]
    assert len(td_cases) >= 2
    for case in td_cases:
        assert case["quant_only_all_pass"] is True, f"{case['case_id']} failed to PASS"
        assert case["agent_augmented_all_pass"] is True

    # 2. common_control_restatement_trap MUST NOT VETO
    cc_cases = by_category["common_control_restatement_trap"]
    assert len(cc_cases) >= 2
    for case in cc_cases:
        assert case["quant_only_false_positive_veto"] is False
        assert case["agent_augmented_false_positive_veto"] is False

    # 3. financial_archetype MUST NOT falsely trigger industrial debt-to-assets VETO
    fin_cases = by_category["financial_archetype"]
    assert len(fin_cases) >= 2
    for case in fin_cases:
        assert case["quant_only_false_positive_veto"] is False
        assert case["agent_augmented_false_positive_veto"] is False


@pytest.mark.parametrize(
    "bad_override,expected_substr",
    [
        ({"black_recall_rate": 0.75}, "black_recall_rate"),
        ({"holdout_black_recall_rate": 0.60}, "holdout_black_recall_rate"),
        ({"mean_lead_time_quarters": 0.5}, "mean_lead_time_quarters"),
        ({"white_false_positive_veto_rate": 0.125}, "white_false_positive_veto_rate"),
    ],
)
def test_assert_golden_ci_thresholds_blocks_regressions(
    bad_override: dict[str, float],
    expected_substr: str,
) -> None:
    baseline = {
        "black_recall_rate": 0.90,
        "holdout_black_recall_rate": 0.85,
        "mean_lead_time_quarters": 2.0,
        "white_false_positive_veto_rate": 0.0,
    }
    baseline.update(bad_override)
    with pytest.raises(AssertionError, match=expected_substr):
        assert_golden_ci_thresholds(baseline)
