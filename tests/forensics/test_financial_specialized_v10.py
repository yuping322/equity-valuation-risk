"""Unit tests for v10 Specialized Financial Sector Forensics (BANK, BROKER, INSURER)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from equity_valuation_risk.forensics.adapters.financial_fetcher import (
    _extract_specialized_fields,
    assemble_forensics_input,
)
from equity_valuation_risk.forensics.engine.gate import build_forensics_gate
from equity_valuation_risk.forensics.engine.scoring import (
    classify_financial_subtype,
    compute_fragility_score,
)


SCHEMA_PATH = (
    Path(__file__).resolve().parents[2]
    / "src/equity_valuation_risk/forensics/contracts/forensics-gate.schema.json"
)


def _validate_gate_against_schema(gate: dict) -> None:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    for req in schema["required"]:
        assert req in gate, f"Missing required key: {req}"
    assert gate["forensics_scope"] in schema["properties"]["forensics_scope"]["enum"]
    assert gate["sector_profile"] in schema["properties"]["sector_profile"]["enum"]
    assert gate["gate_action"] in schema["properties"]["gate_action"]["enum"]
    if "financial_subtype" in gate:
        assert gate["financial_subtype"] in schema["properties"]["financial_subtype"]["enum"]
    try:
        import jsonschema  # type: ignore

        jsonschema.validate(instance=gate, schema=schema)
    except ImportError:
        pass


def test_classify_financial_subtype_routing():
    assert classify_financial_subtype("金融-银行-股份制与城商行", "招商银行") == "BANK"
    assert classify_financial_subtype("金融-银行-股份制与城商行", "平安银行") == "BANK"
    # "非银行金融" contains "银行" as a substring — must NOT misclassify as BANK
    assert classify_financial_subtype("金融-非银行金融-证券", "中信证券") == "BROKER"
    assert classify_financial_subtype("金融-非银行金融-保险", "中国平安") == "INSURER"
    assert classify_financial_subtype("金融-非银行金融-保险", "中国人寿") == "INSURER"
    assert classify_financial_subtype("金融-非银行金融-多元金融", "中油资本") == "FINANCIAL"
    assert classify_financial_subtype("食品饮料-白酒", "贵州茅台") is None

    # fsType and provider hints
    assert classify_financial_subtype("", "", fs_type="bank") == "BANK"
    assert classify_financial_subtype("", "", fs_type="securities") == "BROKER"
    assert classify_financial_subtype("", "", fs_type="insurance") == "INSURER"
    assert classify_financial_subtype("", "", fs_type="other_financial") == "FINANCIAL"
    assert classify_financial_subtype("", "", provider="eastmoney_emweb_ctype_3") == "BANK"
    assert classify_financial_subtype("", "", provider="eastmoney_emweb_ctype_1") == "BROKER"
    assert classify_financial_subtype("", "", provider="eastmoney_emweb_ctype_2") == "INSURER"


def test_bank_specialized_healthy_vs_stressed():
    healthy_bank = {
        "symbol": "600036.SH",
        "name": "招商银行",
        "industry_name": "金融-银行-股份制与城商行",
        "signals": {
            "net_income_ltm": 150e9,
            "revenue_growth_yoy_pct": 5.3,
            "net_income_growth_yoy_pct": 2.4,
            "goodwill_to_equity_pct": 0.7,
            "equity_to_assets_pct": 10.04,
            "bank_impairment_to_ppop_pct": 23.3,
            "bank_interbank_liab_pct": 11.1,
            "bank_loan_to_deposit_pct": 69.6,
            "bank_nii_growth_yoy_pct": 5.8,
            "st_delist_risk_score": 0.0,
        },
    }
    pts_h, sc_h, det_h = compute_fragility_score(healthy_bank)
    gate_h = build_forensics_gate(healthy_bank, sc_h, det_h)
    _validate_gate_against_schema(gate_h)
    assert gate_h["forensics_scope"] == "FINANCIAL_SPECIALIZED"
    assert gate_h["financial_subtype"] == "BANK"
    assert gate_h["gate_action"] == "PASS"
    assert sc_h < 15.0
    assert pts_h["bank_impairment_ppop_risk"] == 0.0
    assert pts_h["bank_interbank_reliance_risk"] == 0.0
    assert pts_h["bank_capital_buffer_risk"] == 0.0
    assert pts_h["bank_ldr_or_nii_risk"] == 0.0

    stressed_bank = {
        "symbol": "601999.SH",
        "name": "某压力城商行",
        "industry_name": "金融-银行-城商行",
        "signals": {
            "net_income_ltm": 2e9,
            "revenue_growth_yoy_pct": -14.0,
            "net_income_growth_yoy_pct": -42.0,
            "goodwill_to_equity_pct": 0.0,
            "equity_to_assets_pct": 4.9,
            "bank_impairment_to_ppop_pct": 72.0,
            "bank_interbank_liab_pct": 42.0,
            "bank_loan_to_deposit_pct": 108.0,
            "bank_nii_growth_yoy_pct": -14.0,
            "st_delist_risk_score": 0.0,
        },
    }
    pts_s, sc_s, det_s = compute_fragility_score(stressed_bank)
    gate_s = build_forensics_gate(stressed_bank, sc_s, det_s)
    _validate_gate_against_schema(gate_s)
    assert gate_s["forensics_scope"] == "FINANCIAL_SPECIALIZED"
    assert pts_s["bank_impairment_ppop_risk"] == pytest.approx(90.0)
    assert pts_s["bank_interbank_reliance_risk"] == pytest.approx(60.0)
    assert pts_s["bank_capital_buffer_risk"] == pytest.approx(64.0)
    assert pts_s["bank_ldr_or_nii_risk"] == pytest.approx(60.0)
    assert sc_s >= 40.0
    assert gate_s["gate_action"] in ("WATCH", "REDUCE")


def test_broker_specialized_healthy_vs_stressed():
    healthy_broker = {
        "symbol": "600030.SH",
        "name": "中信证券",
        "industry_name": "金融-非银行金融-证券",
        "signals": {
            "net_income_ltm": 31e9,
            "revenue_growth_yoy_pct": 18.6,
            "net_income_growth_yoy_pct": 32.7,
            "goodwill_to_equity_pct": 2.3,
            "broker_prop_to_equity": 2.98,
            "broker_adjusted_leverage": 4.73,
            "st_delist_risk_score": 0.0,
        },
    }
    pts_h, sc_h, det_h = compute_fragility_score(healthy_broker)
    gate_h = build_forensics_gate(healthy_broker, sc_h, det_h)
    _validate_gate_against_schema(gate_h)
    assert gate_h["forensics_scope"] == "FINANCIAL_SPECIALIZED"
    assert gate_h["financial_subtype"] == "BROKER"
    assert gate_h["gate_action"] == "PASS"
    assert sc_h < 15.0
    assert pts_h["broker_prop_trading_risk"] == 0.0
    assert pts_h["broker_leverage_risk"] == 0.0

    stressed_broker = {
        "symbol": "600999.SH",
        "name": "某激进券商",
        "industry_name": "金融-非银行金融-证券",
        "signals": {
            "net_income_ltm": 0.5e9,
            "revenue_growth_yoy_pct": -30.0,
            "net_income_growth_yoy_pct": -60.0,
            "goodwill_to_equity_pct": 10.0,
            "broker_prop_to_equity": 5.2,
            "broker_adjusted_leverage": 7.1,
            "st_delist_risk_score": 0.0,
        },
    }
    pts_s, sc_s, det_s = compute_fragility_score(stressed_broker)
    gate_s = build_forensics_gate(stressed_broker, sc_s, det_s)
    _validate_gate_against_schema(gate_s)
    assert gate_s["forensics_scope"] == "FINANCIAL_SPECIALIZED"
    assert pts_s["broker_prop_trading_risk"] == pytest.approx(68.0)
    assert pts_s["broker_leverage_risk"] == pytest.approx(70.0)
    assert pts_s["financial_profit_drop_risk"] == pytest.approx(87.5)
    assert sc_s >= 50.0
    assert gate_s["gate_action"] in ("WATCH", "REDUCE")


def test_insurer_specialized_healthy_vs_stressed():
    healthy_insurer = {
        "symbol": "601318.SH",
        "name": "中国平安",
        "industry_name": "金融-非银行金融-保险",
        "signals": {
            "net_income_ltm": 120e9,
            "revenue_growth_yoy_pct": -5.0,
            "net_income_growth_yoy_pct": -10.0,
            "equity_to_assets_pct": 7.22,
            "st_delist_risk_score": 0.0,
        },
    }
    pts_h, sc_h, det_h = compute_fragility_score(healthy_insurer)
    gate_h = build_forensics_gate(healthy_insurer, sc_h, det_h)
    _validate_gate_against_schema(gate_h)
    assert gate_h["forensics_scope"] == "FINANCIAL_SPECIALIZED"
    assert gate_h["financial_subtype"] == "INSURER"
    assert gate_h["gate_action"] == "PASS"
    assert sc_h < 15.0
    assert pts_h["insurer_equity_buffer_risk"] == 0.0

    stressed_insurer = {
        "symbol": "601998.SH",
        "name": "某薄资本险企",
        "industry_name": "金融-非银行金融-保险",
        "signals": {
            "net_income_ltm": 1.0e9,
            "revenue_growth_yoy_pct": -32.0,
            "net_income_growth_yoy_pct": -58.0,
            "equity_to_assets_pct": 3.2,
            "st_delist_risk_score": 0.0,
        },
    }
    pts_s, sc_s, det_s = compute_fragility_score(stressed_insurer)
    gate_s = build_forensics_gate(stressed_insurer, sc_s, det_s)
    _validate_gate_against_schema(gate_s)
    assert gate_s["forensics_scope"] == "FINANCIAL_SPECIALIZED"
    assert pts_s["insurer_equity_buffer_risk"] == pytest.approx(72.0)
    assert pts_s["financial_profit_drop_risk"] == pytest.approx(82.5)
    assert sc_s >= 50.0
    assert gate_s["gate_action"] in ("WATCH", "REDUCE")


def test_financial_limited_fallback_when_specialized_fields_absent():
    limited_payload = {
        "symbol": "600036.SH",
        "name": "招商银行",
        "industry_name": "金融-银行-股份制银行",
        "signals": {
            "net_income_ltm": 146e9,
            "revenue_growth_yoy_pct": -15.0,
            "st_delist_risk_score": 0.0,
        },
    }
    _, sc, det = compute_fragility_score(limited_payload)
    gate = build_forensics_gate(limited_payload, sc, det)
    _validate_gate_against_schema(gate)
    assert gate["forensics_scope"] == "FINANCIAL_LIMITED"


def test_assemble_forensics_input_bank_and_broker_bundles():
    bank_raw = {
        "LOAN_ADVANCE": 7191e9,
        "ACCEPT_DEPOSIT": 10336e9,
        "IOFI_DEPOSIT": 1025e9,
        "BORROW_FUND": 295e9,
        "SELL_REPO_FINASSET": 57e9,
        "INTEREST_NI": 169e9,
        "INTEREST_NI_YOY": 5.8,
        "CREDIT_IMPAIRMENT_LOSS": 42e9,
        "OPERATE_PROFIT": 138e9,
        "PARENT_NETPROFIT_YOY": 2.4,
    }
    spec = _extract_specialized_fields(bank_raw)
    assert spec["loan_advance"] == 7191e9
    assert spec["interbank_liab"] == pytest.approx(1377e9)
    assert spec["credit_impairment_loss"] == 42e9

    bank_bundle = {
        "provider": "eastmoney_datacenter_bank",
        "code": "600036",
        "secucode": "600036.SH",
        "name": "招商银行",
        "industry_name": "金融-银行-股份制与城商行",
        "fs_rows": [
            {
                "date": "2025-12-31",
                "revenue": 330e9,
                "revenue_yoy": 5.0,
                "net_income": 148e9,
                "net_income_yoy": 2.4,
                "operate_profit": 180e9,
                "credit_impairment_loss": 55e9,
                "loan_advance": 7191e9,
                "accept_deposit": 10336e9,
                "interbank_liab": 1377e9,
                "net_interest_income": 215e9,
                "net_interest_income_yoy": 5.8,
                "total_assets": 13760e9,
                "total_liabilities": 12370e9,
                "total_parent_equity": 1382e9,
                "goodwill": 10e9,
            }
        ],
    }
    payload = assemble_forensics_input(bank_bundle, as_of_date="2026-12-14", compute_trend=False)
    assert payload["financial_subtype"] == "BANK"
    assert payload["signals"]["bank_impairment_to_ppop_pct"] == pytest.approx(23.4, abs=0.1)
    assert payload["signals"]["bank_interbank_liab_pct"] == pytest.approx(11.13, abs=0.1)
    assert payload["signals"]["bank_loan_to_deposit_pct"] == pytest.approx(69.57, abs=0.1)
    assert payload["signals"]["equity_to_assets_pct"] == pytest.approx(10.04, abs=0.1)

    pts, sc, det = compute_fragility_score(payload)
    gate = build_forensics_gate(payload, sc, det)
    _validate_gate_against_schema(gate)
    assert gate["forensics_scope"] == "FINANCIAL_SPECIALIZED"
    assert gate["gate_action"] == "PASS"

    # Broker bundle assembly with client deposit deduction
    broker_bundle = {
        "provider": "eastmoney_datacenter_broker",
        "code": "600030",
        "secucode": "600030.SH",
        "name": "中信证券",
        "industry_name": "金融-非银行金融-证券",
        "fs_rows": [
            {
                "date": "2025-12-31",
                "revenue": 66e9,
                "revenue_yoy": 18.6,
                "net_income": 31e9,
                "net_income_yoy": 32.7,
                "total_assets": 2350e9,
                "total_liabilities": 1976e9,
                "total_parent_equity": 367e9,
                "agent_trade_security": 612e9,
                "fin_investment_assets": 1096e9,
                "goodwill": 8.4e9,
            }
        ],
    }
    b_payload = assemble_forensics_input(broker_bundle, as_of_date="2026-12-14", compute_trend=False)
    assert b_payload["financial_subtype"] == "BROKER"
    assert b_payload["signals"]["broker_prop_to_equity"] == pytest.approx(2.986, abs=0.01)
    assert b_payload["signals"]["broker_adjusted_leverage"] == pytest.approx(4.736, abs=0.01)
    _, b_sc, b_det = compute_fragility_score(b_payload)
    b_gate = build_forensics_gate(b_payload, b_sc, b_det)
    _validate_gate_against_schema(b_gate)
    assert b_gate["forensics_scope"] == "FINANCIAL_SPECIALIZED"
    assert b_gate["gate_action"] == "PASS"
