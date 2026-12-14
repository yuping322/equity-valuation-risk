"""Smoke tests validating all bundled valuation example inputs end-to-end."""

from __future__ import annotations

from pathlib import Path

import pytest

from equity_valuation_risk.common.paths import valuation_examples_dir
from equity_valuation_risk.valuation.core.engine import load_input, run_valuation


@pytest.mark.parametrize(
    "filename",
    [
        "sample_input.json",
        "sample_input_resource.json",
        "sample_input_project_finance.json",
    ],
)
def test_bundled_sample_inputs_run_cleanly(filename: str, tmp_path: Path) -> None:
    sample_path = valuation_examples_dir() / filename
    assert sample_path.exists()
    data = load_input(sample_path)
    summary, _ = run_valuation(data, outdir=tmp_path, generate_charts=False)
    assert summary["qc_status"] in {"PASS", "PASS_WITH_WARNINGS", "PASS_WITH_ISSUES"}
    assert (tmp_path / "valuation_summary.json").exists()
