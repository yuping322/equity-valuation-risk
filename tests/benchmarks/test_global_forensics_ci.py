"""CI regression tests for the Global (CN/HK/US) PIT Blowup & Landmark-White Corpus."""

from __future__ import annotations

import json

from benchmarks.global_evaluator import (
    DEFAULT_GLOBAL_CORPUS_PATH,
    LANDMARK_WHITE_SYMBOLS,
    assert_global_ci_thresholds,
    evaluate_global_corpus,
)
from equity_valuation_risk.core.ledger import CanonicalFinancialLedger


def test_global_corpus_pit_integrity_and_coverage() -> None:
    assert DEFAULT_GLOBAL_CORPUS_PATH.exists()
    manifest = json.loads(DEFAULT_GLOBAL_CORPUS_PATH.read_text(encoding="utf-8"))
    cases = manifest["cases"]

    assert len(cases) == 60
    assert {c["market"] for c in cases} == {"CN", "HK", "US"}

    landmark_cases = [c for c in cases if c.get("is_landmark_white")]
    assert len(landmark_cases) == 8
    landmark_symbols = {
        c["snapshots"][0]["ledger"]["symbol"] for c in landmark_cases
    }
    assert landmark_symbols == LANDMARK_WHITE_SYMBOLS

    for case in cases:
        if case["label"] == "black":
            assert case["blowup_date"] is not None
            qs = [s["quarters_before_blowup"] for s in case["snapshots"]]
            assert qs == [4, 2, 1]
        for snap in case["snapshots"]:
            ledger = CanonicalFinancialLedger.from_dict(snap["ledger"])
            assert ledger.as_of == snap["as_of"]
            for period in ledger.periods:
                assert period.known_at <= snap["as_of"]
            if case["label"] == "black":
                assert snap["as_of"] < case["blowup_date"]


def test_global_forensics_ci_gates_pass() -> None:
    summary = evaluate_global_corpus()
    assert_global_ci_thresholds(summary)
    assert summary["counts"]["black"] == 36
    assert summary["counts"]["white"] == 24
    assert summary["landmark_white_veto_count"] == 0
