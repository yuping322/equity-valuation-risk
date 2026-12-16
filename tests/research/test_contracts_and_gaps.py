"""Unit tests for JSON Schema contracts, DataGap declarations, and versioned research rules."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, ValidationError

from equity_valuation_risk.research.gaps import (
    DataGap,
    ModuleStatus,
    ResearchModuleResult,
    load_research_rules,
    validate_data_gap,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_all_contracts_are_valid_draft_2020_12_schemas() -> None:
    schema_paths = [
        REPO_ROOT / "contracts/schemas/data_gap.schema.json",
        REPO_ROOT / "contracts/schemas/monitoring_checklist.schema.json",
        REPO_ROOT / "contracts/rules/research_rules.schema.json",
    ]
    for path in schema_paths:
        schema = json.loads(path.read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(schema)


def test_data_gap_validation_and_module_result() -> None:
    gap = DataGap(
        gap_id="operating_forecast.unit_volume",
        module="operating_forecast",
        missing_field="operating_data.sales_volume",
        missing_reason="not_disclosed",
        blocked_metrics=("segment_volume_price_model",),
        fallback_method="fallback_to_revenue_growth_assumption",
        remediation="Manual extraction from annual report MD&A",
    )
    validate_data_gap(gap)

    res = ResearchModuleResult(
        module="operating_forecast",
        status=ModuleStatus.PARTIAL,
        metrics={"revenue_growth_fallback": 0.12},
        gaps=(gap,),
    )
    encoded = json.dumps(res.to_dict(), allow_nan=False)
    assert '"status": "partial"' in encoded

    with pytest.raises(ValidationError):
        validate_data_gap({"gap_id": "bad", "missing_reason": "invalid_enum"})


def test_load_research_rules_v1() -> None:
    rules = load_research_rules("v1.0.0")
    assert rules["version"] == "v1.0.0"
    ids = {r["id"] for r in rules["rules"]}
    assert "financing_funded_dividend_trap" in ids
    assert "fy_normalization_min_years" in ids
