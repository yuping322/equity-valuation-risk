"""Unit tests for Lixinger field dictionary, audit opinion mapping, and PIT-safe metric builder."""

from __future__ import annotations

import pytest

from equity_valuation_risk.providers.lixinger_field_dictionary import (
    AUDIT_OPINION_MAP,
    LIXINGER_NON_FINANCIAL_FIELDS,
    build_metrics_list,
    classify_audit_opinion,
)


def test_field_dictionary_contains_restoration_and_core_fields() -> None:
    expected = {
        "revenue",
        "operating_profit",
        "deducted_net_profit_parent",
        "rd_capitalized",
        "credit_impairment",
        "asset_impairment",
        "fv_change_income",
        "asset_disposal_income",
        "domestic_revenue",
        "overseas_revenue",
        "monetary_funds",
        "operating_cash_flow",
        "capex",
    }
    assert expected.issubset(LIXINGER_NON_FINANCIAL_FIELDS.keys())


def test_build_metrics_list_enforces_pit_and_granularity() -> None:
    res = build_metrics_list(["revenue", "operating_profit", "rd_capitalized"], "y", "t")
    assert res == ["y.ps.oi.t", "y.ps.op.t", "y.ps.crade.t"]

    with pytest.raises(ValueError, match="Restated calc_type"):
        build_metrics_list(["revenue"], "y", "t_r")

    assert build_metrics_list(["revenue"], "y", "t_r", allow_restated_tr=True) == ["y.ps.oi.t_r"]

    with pytest.raises(ValueError, match="cannot use calc_type='ttm'"):
        build_metrics_list(["monetary_funds"], "q", "ttm")

    with pytest.raises(KeyError):
        build_metrics_list(["unknown_metric"], "y", "t")


def test_audit_opinion_classification() -> None:
    assert len(AUDIT_OPINION_MAP) == 8
    normal = classify_audit_opinion("unqualified_opinion")
    assert normal is not None and not normal.is_abnormal
    abnormal = classify_audit_opinion("adverse_opinion")
    assert abnormal is not None and abnormal.is_abnormal and abnormal.severity == "critical"
    assert classify_audit_opinion(None) is None
